use super::*;
use crate::dav::{Object, Store};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use bridge_core::SerialOperation;
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeSet,
    fs,
    io::{Read, Seek, Write},
    path::Path,
};
mod xmodem;

#[derive(Deserialize, Serialize, JsonSchema, Clone, Copy, PartialEq)]
#[serde(rename_all = "snake_case")]
enum Direction {
    ToBoard,
    FromBoard,
}

#[derive(Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub(super) struct TransferArgs {
    pub session_id: String,
    direction: Direction,
    remote_path: String,
    local_path: String,
    #[serde(default)]
    overwrite: bool,
    max_bytes: Option<usize>,
}

fn err(s: impl Into<String>) -> io::Error {
    io::Error::other(s.into())
}
fn q(s: &str) -> String {
    format!("'{}'", s.replace('\'', "'\\''"))
}

struct Board<'a> {
    session: &'a Session,
    cursor: tokio::sync::MutexGuard<'a, u64>,
    operation: SerialOperation<'a>,
    safe: bool,
    scripts: BTreeSet<String>,
    tools: BTreeSet<String>,
}
impl<'a> Board<'a> {
    fn new(session: &'a Session) -> Option<Self> {
        Some(Self {
            session,
            cursor: session.cursor.try_lock().ok()?,
            operation: session.bridge.try_operation()?,
            safe: true,
            tools: BTreeSet::new(),
            scripts: BTreeSet::new(),
        })
    }
    async fn shell(&mut self, cmd: &str) -> io::Result<(u8, String)> {
        // Keep individual lines short enough for BusyBox line editors, even when
        // quoting a long filename or an HTTP Authorization header.
        if cmd.len() > 475 {
            let script = format!("/tmp/stb-cmd-{}", Uuid::new_v4().simple());
            self.scripts.insert(script.clone());
            self.checked_line(&format!("umask 077; set -C; : > {script}"))
                .await?;
            let result = async {
                for chars in cmd.chars().collect::<Vec<_>>().chunks(64) {
                    self.checked_line(&format!(
                        "printf %s {} >> {script}",
                        q(&chars.iter().collect::<String>())
                    ))
                    .await?;
                }
                self.line(&format!("sh {script}")).await
            }
            .await;
            if self.safe {
                self.checked_line(&format!("rm -f {script}")).await?;
                self.scripts.remove(&script);
            }
            return result;
        }
        self.line(cmd).await
    }
    async fn checked_line(&mut self, cmd: &str) -> io::Result<()> {
        let (status, _) = self.line(cmd).await?;
        if status != 0 {
            return Err(err(format!("device_command_failed ({status})")));
        }
        Ok(())
    }
    async fn line(&mut self, cmd: &str) -> io::Result<(u8, String)> {
        let id = Uuid::new_v4().simple().to_string();
        let start = self.session.bridge.status().rx_bytes;
        let updates = self.session.bridge.rx_updates();
        let line = format!(
            "printf '\\nSTB_%s\\n' {id}; ( {cmd} ); printf '\\n__MCP_%s:%d\\n' {id} \"$?\""
        );
        let data = encode(self.session, &line, Mode::Text, self.session.newline).map_err(err)?;
        if matches!(self.session.newline, Newline::None) {
            return Err(err("posix requires a command newline"));
        }
        let record = CommandRecord::new(id.clone(), start);
        *self.session.command.lock().unwrap() = Some(record.clone());
        self.safe = false;
        self.operation.write(data, &self.session.access).await?;
        let wait = Wait::new(None, 90_000, None).map_err(err)?;
        let (out, reason, _) = wait
            .collect(self.session, start, updates, None, Some(&record))
            .await;
        *self.cursor = out.start + out.bytes.len().min(wait.max_bytes) as u64;
        if reason != "shell_exit" {
            return Err(err(format!(
                "device_command_uncertain ({reason}); do not retry"
            )));
        }
        self.safe = true;
        if out.start != start || out.bytes.len() > wait.max_bytes {
            return Err(err("device_output_incomplete"));
        }
        let text = self
            .session
            .encoding
            .decode(&out.bytes)
            .replace("\r\n", "\n");
        let (code, _) = record
            .marker(&text)
            .ok_or_else(|| err("device_output_incomplete"))?;
        let body = text
            .split_once(&format!("\nSTB_{id}\n"))
            .and_then(|(_, s)| s.split_once(&format!("\n__MCP_{id}:")))
            .ok_or_else(|| err("device_output_incomplete"))?
            .0;
        Ok((code, body.to_owned()))
    }
    async fn checked(&mut self, cmd: &str) -> io::Result<String> {
        let (code, body) = self.shell(cmd).await?;
        if code != 0 {
            return Err(err(format!("device_command_failed ({code})")));
        }
        Ok(body)
    }
    async fn probe(&mut self) -> io::Result<()> {
        let out=self.checked("for t in curl wget nc timeout mkfifo mknod rx sx rb sb rz sz base64 sha256sum md5sum wc dd stty; do if command -v $t >/dev/null 2>&1; then echo $t; fi; done").await?;
        self.tools = out.split_whitespace().map(str::to_owned).collect();
        Ok(())
    }
    async fn metadata(&mut self, path: &str) -> io::Result<(usize, String, String)> {
        let alg = if self.tools.contains("sha256sum") {
            "sha256"
        } else if self.tools.contains("md5sum") {
            "md5"
        } else {
            return Err(err("missing_checksum_tool"));
        };
        let out = self
            .checked(&format!(
                "test -f {path} && wc -c < {path} && {alg}sum < {path}"
            ))
            .await?;
        let mut words = out.split_whitespace();
        let size = words
            .next()
            .and_then(|s| s.parse().ok())
            .ok_or_else(|| err("invalid_device_size"))?;
        let hash = words
            .next()
            .filter(|s| {
                s.len() == if alg == "md5" { 32 } else { 64 }
                    && s.bytes().all(|b| b.is_ascii_hexdigit())
            })
            .ok_or_else(|| err("invalid_device_checksum"))?;
        Ok((size, alg.into(), hash.to_ascii_lowercase()))
    }
    async fn http(
        &mut self,
        obj: &Object<'_>,
        path: &str,
        upload: bool,
        scratch: &str,
    ) -> io::Result<bool> {
        let header = q(&format!(
            "Authorization: Basic {}",
            STANDARD.encode(format!(
                "{}:{}",
                obj.endpoint.username, obj.endpoint.password
            ))
        ));
        let url = q(&obj.url);
        let cmd = if self.tools.contains("curl") {
            format!(
                "curl -fsS --connect-timeout 8 --max-time 60 -H {header} {} {path} {url}",
                if upload { "-T" } else { "-o" }
            )
        } else if !upload && self.tools.contains("wget") {
            format!("wget -q -T 30 --header {header} -O {path} {url}")
        } else if upload && obj.url.starts_with("http://") && self.tools.contains("nc") {
            let uri = url::Url::parse(&obj.url).map_err(io::Error::other)?;
            let host = uri.host_str().ok_or_else(|| err("invalid WebDAV host"))?;
            let port = uri.port_or_known_default().unwrap_or(80);
            let fifo = q(&format!("{scratch}/fifo"));
            let reply = q(&format!("{scratch}/reply"));
            let create = if self.tools.contains("mkfifo") {
                format!("mkfifo {fifo}")
            } else if self.tools.contains("mknod") {
                format!("mknod {fifo} p")
            } else {
                return Ok(false);
            };
            let target = q(uri.path());
            let authority = q(&format!("{host}:{port}"));
            let host = q(host);
            format!(
                "{create} || exit 1; nc -w 15 {host} {port} < {fifo} > {reply} & p=$!; exec 3> {fifo}; n=$(wc -c < {path}); printf 'PUT %s HTTP/1.1\\r\\nHost: %s\\r\\n%s\\r\\nContent-Length: %d\\r\\nConnection: close\\r\\n\\r\\n' {target} {authority} {header} \"$n\" >&3; cat {path} >&3; wait \"$p\"; exec 3>&-; rm -f {fifo}; IFS=' ' read -r proto status rest < {reply}; case $status in 200|201|204) true;; *) false;; esac"
            )
        } else {
            return Ok(false);
        };
        Ok(self.shell(&cmd).await?.0 == 0)
    }
}

pub(super) async fn probe(session: &Session, dav: &Store) -> CallToolResult {
    let Some(mut board) = Board::new(session) else {
        return busy();
    };
    if let Err(e) = board.probe().await {
        return failure("probe_failed", e);
    }
    CallToolResult::structured(
        json!({"tools":board.tools,"base64":board.tools.contains("base64"),"serial_tools":board.tools.iter().filter(|s| matches!(s.as_str(),"rx"|"sx"|"rb"|"sb"|"rz"|"sz")).collect::<Vec<_>>(),"webdav":dav.endpoints.iter().map(|e|&e.url).collect::<Vec<_>>() }),
    )
}

pub(super) async fn run(session: &Session, dav: &Store, args: TransferArgs) -> CallToolResult {
    let limit = args.max_bytes.unwrap_or(64 << 20);
    let remote = &args.remote_path;
    if !(1..=1 << 30).contains(&limit)
        || !remote.starts_with('/')
        || remote.ends_with('/')
        || remote.contains(['\0', '\r', '\n'])
        || matches!(remote.rsplit('/').next(), Some("." | ".."))
    {
        return failure(
            "invalid_argument",
            "invalid size limit or absolute remote file path",
        );
    }
    let local = Path::new(&args.local_path);
    if args.direction == Direction::ToBoard
        && !local
            .metadata()
            .is_ok_and(|m| m.is_file() && m.len() <= limit as u64)
    {
        return failure(
            "invalid_argument",
            "local source missing or exceeds max_bytes",
        );
    }
    if args.direction == Direction::FromBoard
        && !local
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or(Path::new("."))
            .is_dir()
    {
        return failure("invalid_argument", "local destination parent is missing");
    }
    if args.direction == Direction::FromBoard && !args.overwrite && local.exists() {
        return failure("destination_exists", "local file already exists");
    }
    let Some(mut board) = Board::new(session) else {
        return busy();
    };
    let parent = if args.direction == Direction::ToBoard {
        remote.rsplit_once('/').unwrap().0
    } else {
        "/tmp"
    };
    let id = Uuid::new_v4().simple().to_string();
    let dir = format!("{parent}/.stb-{id}");
    let mut report = Report::default();
    let result = transfer(&mut board, dav, &args, &dir, limit, &mut report).await;
    let dir_clean = !report.created
        || board.safe && board.checked(&format!("rm -rf {}", q(&dir))).await.is_ok();
    let cleaned = dir_clean && board.scripts.is_empty() && board.safe;
    let mut result = result.unwrap_or_else(|e| json!({"success":false,"error":e.to_string()}));
    result.as_object_mut().unwrap().extend(report.details);
    result["transfer_id"] = json!(id);
    result["direction"] = json!(args.direction);
    result["local_path"] = json!(std::path::absolute(local).unwrap_or_else(|_| local.to_owned()));
    result["remote_path"] = json!(remote);
    result["tools"] = json!(board.tools);
    if !board.safe {
        result["command_id"] = json!(session.command.lock().unwrap().as_ref().map(|c| &c.id));
        result["guidance"] =
            json!("Read remaining output; do not retry the write or send cleanup blindly.");
    }
    result["attempts"] = json!(report.attempts);
    result["cleanup_pending"] =
        json!(!cleaned || report.cleanup.iter().any(|item| item["deleted"] == false));
    result["cleanup"] = json!(report.cleanup);
    result["device_temp_cleaned"] = json!(cleaned);
    if !cleaned {
        let mut paths = board.scripts;
        if !dir_clean {
            paths.insert(dir);
        }
        result["device_temp_paths"] = json!(paths);
    }
    CallToolResult::structured(result)
}

#[derive(Default)]
struct Report {
    created: bool,
    attempts: Vec<Value>,
    cleanup: Vec<Value>,
    details: serde_json::Map<String, Value>,
}

async fn transfer(
    board: &mut Board<'_>,
    dav: &Store,
    args: &TransferArgs,
    dir: &str,
    limit: usize,
    report: &mut Report,
) -> io::Result<Value> {
    board.probe().await?;
    dav.cleanup(false).await?;
    let remote = q(&args.remote_path);
    let upload = args.direction == Direction::ToBoard;
    if upload
        && !args.overwrite
        && board
            .shell(&format!("test -e {remote} || test -L {remote}"))
            .await?
            .0
            == 0
    {
        return Err(err("destination_exists"));
    }
    let local = Path::new(&args.local_path);
    let temp = if upload {
        None
    } else {
        Some(tempfile::NamedTempFile::new_in(
            local
                .parent()
                .filter(|p| !p.as_os_str().is_empty())
                .unwrap_or(Path::new(".")),
        )?)
    };
    let mut file = match &temp {
        Some(t) => t.reopen()?,
        None => fs::File::open(local)?,
    };
    let (size, alg, hash) = if upload {
        let metadata = file.metadata()?;
        if !metadata.is_file() || metadata.len() > limit as u64 {
            return Err(err("invalid file or size limit exceeded"));
        }
        let alg = if board.tools.contains("sha256sum") {
            "sha256"
        } else if board.tools.contains("md5sum") {
            "md5"
        } else {
            return Err(err("missing_checksum_tool"));
        };
        (
            metadata.len() as usize,
            alg.to_owned(),
            digest(&mut file, alg, metadata.len() as usize)?,
        )
    } else {
        board.metadata(&remote).await?
    };
    if size > limit {
        return Err(err("source_exceeds_max_bytes"));
    }
    report.details.insert("bytes".into(), json!(size));
    report
        .details
        .insert("checksum_algorithm".into(), json!(alg));
    report.details.insert("checksum".into(), json!(hash));
    board
        .checked(&format!("umask 077; mkdir {}", q(dir)))
        .await?;
    report.created = true;
    let stage = q(&format!("{dir}/payload"));
    let path = if upload { &stage } else { &remote };
    let probe = q(&format!("{dir}/probe"));
    let mut transport = None;
    let mut host_reachable = false;
    let mut board_reachable = false;
    for (index, ep) in dav.endpoints.iter().enumerate() {
        let obj = dav.reserve(ep)?;
        let token = Uuid::new_v4().simple().to_string();
        let mut status = "unavailable";
        let attempt = async {
            obj.put(token.clone(), token.len() as u64).await?;
            host_reachable = true;
            status = "board_unreachable";
            if !board.http(&obj, &probe, false, dir).await?
                || board.checked(&format!("cat {probe}")).await? != token
            {
                return Err(err("board_unreachable"));
            }
            board_reachable = true;
            report
                .attempts
                .push(json!({"server":index+1,"endpoint":ep.url,"status":"ready"}));
            status = "transfer_failed";
            file.rewind()?;
            if upload {
                obj.put(tokio::fs::File::from_std(file.try_clone()?), size as u64)
                    .await?;
                if !board.http(&obj, path, false, dir).await? {
                    return Err(err("board_download_failed"));
                }
                if board.metadata(path).await? != (size, alg.clone(), hash.clone()) {
                    return Err(err("checksum_mismatch"));
                }
            } else {
                file.set_len(0)?;
                if !board.http(&obj, path, true, dir).await? {
                    return Err(err("board_upload_failed"));
                }
                obj.get(&mut file, size).await?;
                if digest(&mut file, &alg, size)? != hash {
                    return Err(err("checksum_mismatch"));
                }
            }
            Ok::<_, io::Error>(())
        }
        .await;
        let name = obj.url.rsplit('/').next().unwrap_or_default().to_string();
        if !board.safe {
            report.cleanup.push(json!({"name":name,"deleted":false}));
            return Err(err("device_command_uncertain"));
        }
        let deleted = obj.finish().await;
        report.cleanup.push(json!({"name":name,"deleted":deleted}));
        if let Err(error) = attempt {
            report.attempts.push(json!({"server":index+1,"endpoint":ep.url,"status":status,"error":error.to_string()}));
        } else {
            report.details.insert("endpoint".into(), json!(ep.url));
            transport = Some("webdav");
            break;
        }
    }
    let transport = match transport {
        Some(transport) => transport,
        None if !dav.endpoints.is_empty() && (!host_reachable || board_reachable) => {
            return Err(err("webdav_unavailable"));
        }
        None => {
            report.details.insert(
                "fallback_reason".into(),
                json!("board_cannot_access_webdav"),
            );
            file.rewind()?;
            let kind = if let Some(cmd) = xmodem::command(board, upload).await? {
                report.details.insert("transport".into(), json!("xmodem"));
                xmodem::transfer(board, &cmd, path, upload, &mut file, size).await?;
                "xmodem"
            } else {
                let detected: Vec<_> = board
                    .tools
                    .iter()
                    .filter(|s| matches!(s.as_str(), "rz" | "sz" | "rb" | "sb"))
                    .collect();
                if !detected.is_empty() {
                    report.details.insert("detected".into(), json!(detected));
                    report
                        .details
                        .insert("supported".into(), json!(["rx/sx or lrzsz -X (XMODEM)"]));
                    return Err(err("serial_protocol_not_supported"));
                }
                report.details.insert("transport".into(), json!("base64"));
                serial_base64(board, path, upload, &mut file, size).await?;
                "base64"
            };
            let verified = if upload {
                board.metadata(path).await? == (size, alg.clone(), hash.clone())
            } else {
                digest(&mut file, &alg, size)? == hash
            };
            if !verified {
                return Err(err("checksum_mismatch"));
            }
            kind
        }
    };
    if board.session.access.cancellation().is_cancelled()
        || board.session.bridge.cancellation().is_cancelled()
    {
        return Err(err("cancelled"));
    }
    if let Some(tmp) = temp {
        file.sync_all()?;
        drop(file);
        if args.overwrite {
            tmp.persist(local)?;
        } else {
            tmp.persist_noclobber(local)?;
        }
    } else {
        let publish = if args.overwrite { "mv -f" } else { "ln" };
        board
            .checked(&format!("test ! -d {remote} && {publish} {stage} {remote}"))
            .await?;
    }
    Ok(
        json!({"success":true,"verified":true,"bytes":size,"transport":transport,"checksum_algorithm":alg,"checksum":hash}),
    )
}

fn digest(file: &mut fs::File, alg: &str, size: usize) -> io::Result<String> {
    fn hash<D: Digest + Default>(file: &mut fs::File, size: usize) -> io::Result<String> {
        let mut h = D::default();
        let mut buf = [0u8; 65536];
        let mut remaining = size;
        if file.metadata()?.len() != size as u64 {
            return Err(err("size_mismatch"));
        }
        file.rewind()?;
        while remaining > 0 {
            let count = remaining.min(buf.len());
            file.read_exact(&mut buf[..count])?;
            h.update(&buf[..count]);
            remaining -= count;
        }
        Ok(h.finalize().iter().map(|b| format!("{b:02x}")).collect())
    }
    if alg == "md5" {
        hash::<md5::Md5>(file, size)
    } else {
        hash::<Sha256>(file, size)
    }
}

async fn serial_base64(
    board: &mut Board<'_>,
    path: &str,
    upload: bool,
    file: &mut fs::File,
    size: usize,
) -> io::Result<()> {
    if !board.tools.contains("base64") || !board.tools.contains("dd") {
        return Err(err("base64_or_dd_missing"));
    }
    if upload {
        board.checked(&format!(": > {path}")).await?;
        let mut buf = [0; 180];
        for i in 0..size.div_ceil(buf.len()) {
            let count = (size - i * buf.len()).min(buf.len());
            file.read_exact(&mut buf[..count])?;
            board
                .checked(&format!(
                    "printf %s {} | base64 -d >> {path}",
                    STANDARD.encode(&buf[..count])
                ))
                .await?;
        }
    } else {
        file.set_len(0)?;
        for block in 0..size.div_ceil(3072) {
            let out = board
                .checked(&format!(
                    "dd if={path} bs=3072 skip={block} count=1 2>/dev/null | base64"
                ))
                .await?;
            let chunk = STANDARD
                .decode(out.split_whitespace().collect::<String>())
                .map_err(io::Error::other)?;
            if chunk.len() != (size - block * 3072).min(3072) {
                return Err(err("incomplete_serial_block"));
            }
            file.write_all(&chunk)?;
        }
    }
    Ok(())
}
