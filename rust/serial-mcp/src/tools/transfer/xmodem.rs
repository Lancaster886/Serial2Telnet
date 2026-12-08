use super::*;
use std::collections::VecDeque;

pub(super) async fn command(b: &mut Board<'_>, send: bool) -> io::Result<Option<String>> {
    let candidates = if send {
        ["rx", "rz", "rb"]
    } else {
        ["sx", "sz", "sb"]
    };
    for (i, name) in candidates.into_iter().enumerate() {
        if !b.tools.contains(name) {
            continue;
        }
        if i == 0 {
            return Ok(Some(name.into()));
        }
        let (_, help) = b.shell(&format!("{name} --help 2>&1")).await?;
        if help.lines().any(|line| {
            line.to_ascii_lowercase().contains("xmodem")
                && (line.contains("-X") || line.contains("--xmodem"))
        }) {
            return Ok(Some(format!("{name} -X")));
        }
    }
    Ok(None)
}

struct Wire<'a, 's> {
    board: &'a Board<'s>,
    cursor: u64,
    buf: VecDeque<u8>,
}
impl Wire<'_, '_> {
    async fn byte(&mut self) -> io::Result<u8> {
        let s = self.board.session;
        if let Some(b) = self.buf.pop_front() {
            return Ok(b);
        }
        let mut updates = s.bridge.rx_updates();
        let result = time::timeout(Duration::from_secs(10), async {
            loop {
                let out = s.bridge.output_since(self.cursor);
                if out.start != self.cursor {
                    return Err(err("xmodem_history_overflow"));
                }
                self.cursor = out.end;
                self.buf.extend(out.bytes);
                if let Some(b) = self.buf.pop_front() {
                    return Ok(b);
                }
                tokio::select! {
                    _=s.access.cancellation().cancelled()=>return Err(err("cancelled")),
                    _=s.bridge.cancellation().cancelled()=>return Err(err("disconnected")),
                    r=updates.changed()=>r.map_err(io::Error::other)?,
                }
            }
        })
        .await;
        result.map_err(|_| err("xmodem_timeout"))?
    }
    async fn send(&self, bytes: &[u8]) -> io::Result<()> {
        self.board
            .operation
            .write(bytes.to_vec(), &self.board.session.access)
            .await?;
        Ok(())
    }
    async fn upload(&mut self, data: &mut fs::File, size: usize) -> io::Result<()> {
        let crc = time::timeout(Duration::from_secs(30), async {
            loop {
                match self.byte().await? {
                    b'C' => break Ok::<_, io::Error>(true),
                    21 => break Ok(false),
                    24 => break Err(err("xmodem_cancelled")),
                    _ => (),
                }
            }
        })
        .await
        .map_err(|_| err("xmodem_no_handshake"))??;
        for i in 0..size.div_ceil(128) {
            let seq = (i as u8).wrapping_add(1);
            let mut packet = vec![1, seq, !seq];
            packet.resize(131, 26);
            let len = (size - i * 128).min(128);
            data.read_exact(&mut packet[3..3 + len])?;
            if crc {
                packet.extend(crc16(&packet[3..]).to_be_bytes());
            } else {
                packet.push(packet[3..].iter().fold(0u8, |a, b| a.wrapping_add(*b)));
            }
            for retry in 0..10 {
                self.send(&packet).await?;
                match self.byte().await? {
                    6 => break,
                    21 if retry < 9 => continue,
                    _ => return Err(err("xmodem_block_not_acknowledged")),
                }
            }
        }
        self.send(&[4]).await?;
        let mut ack = self.byte().await?;
        if ack == 21 {
            self.send(&[4]).await?;
            ack = self.byte().await?;
        }
        if ack != 6 {
            return Err(err("xmodem_eot_not_acknowledged"));
        }
        Ok(())
    }
    async fn download(&mut self, data: &mut fs::File, size: usize) -> io::Result<()> {
        self.send(b"C").await?;
        let mut next = 1u8;
        let mut written = 0;
        let mut retries = 0;
        loop {
            let len = match self.byte().await? {
                1 => 128,
                2 => 1024,
                4 if written == size => {
                    self.send(&[6]).await?;
                    return Ok(());
                }
                _ => return Err(err("xmodem_invalid_packet")),
            };
            let seq = self.byte().await?;
            let inv = self.byte().await?;
            let mut chunk = Vec::with_capacity(len);
            for _ in 0..len {
                chunk.push(self.byte().await?);
            }
            let check = u16::from_be_bytes([self.byte().await?, self.byte().await?]);
            if seq != !inv || check != crc16(&chunk) {
                retries += 1;
                if retries > 10 {
                    return Err(err("xmodem_retry_limit"));
                }
                self.send(&[21]).await?;
                continue;
            }
            if seq == next && written < size {
                let count = len.min(size - written);
                data.write_all(&chunk[..count])?;
                written += count;
                next = next.wrapping_add(1);
            } else if seq != next.wrapping_sub(1) {
                return Err(err("xmodem_sequence_error"));
            }
            retries = 0;
            self.send(&[6]).await?;
        }
    }
}

fn crc16(bytes: &[u8]) -> u16 {
    let mut v = 0u16;
    for &b in bytes {
        v ^= u16::from(b) << 8;
        for _ in 0..8 {
            v = if v & 0x8000 != 0 {
                (v << 1) ^ 0x1021
            } else {
                v << 1
            };
        }
    }
    v
}

pub(super) async fn transfer(
    board: &mut Board<'_>,
    cmd: &str,
    path: &str,
    upload: bool,
    data: &mut fs::File,
    size: usize,
) -> io::Result<()> {
    let id = Uuid::new_v4().simple().to_string();
    let s = board.session;
    let start = s.bridge.status().rx_bytes;
    let line =
        format!("printf '\\nSTB_%s\\n' {id}; {cmd} {path}; printf '\\n__MCP_%s:%d\\n' {id} \"$?\"");
    let bytes = encode(s, &line, Mode::Text, s.newline).map_err(err)?;
    *s.command.lock().unwrap() = Some(CommandRecord::new(id.clone(), start));
    board.safe = false;
    board.operation.write(bytes, &s.access).await?;
    let mut wire = Wire {
        board,
        cursor: start,
        buf: VecDeque::new(),
    };
    let marker = format!("STB_{id}");
    let mut line = Vec::new();
    for count in 0..8192 {
        let b = wire.byte().await?;
        if b == b'\n' {
            if line.strip_suffix(b"\r").unwrap_or(&line) == marker.as_bytes() {
                break;
            }
            line.clear();
        } else {
            line.push(b);
        }
        if count == 8191 {
            return Err(err("xmodem_start_marker_missing"));
        }
    }
    if upload {
        wire.upload(data, size).await?;
    } else {
        wire.download(data, size).await?;
    }
    let record = CommandRecord::new(id, wire.cursor - wire.buf.len() as u64);
    let wait = Wait::new(None, 10_000, None).map_err(err)?;
    let (out, reason, _) = wait
        .collect(s, record.start, s.bridge.rx_updates(), None, Some(&record))
        .await;
    *board.cursor = out.end;
    if reason != "shell_exit" {
        return Err(err("xmodem_exit_uncertain"));
    }
    board.safe = true;
    if record
        .marker(&s.encoding.decode(&out.bytes))
        .map(|(code, _)| code)
        != Some(0)
    {
        return Err(err("xmodem_device_error"));
    }
    if upload {
        board
            .checked(&format!(
                "dd if={path} of={path}.trim bs=1 count={size} 2>/dev/null && mv {path}.trim {path}"
            ))
            .await?;
    }
    Ok(())
}
