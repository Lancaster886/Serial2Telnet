use std::{
    fs,
    io::{self, Write},
    path::PathBuf,
    time::SystemTime,
};
pub(crate) fn program_directory() -> io::Result<PathBuf> {
    let mut path = std::env::current_exe()?;
    if !path.pop() {
        return Err(io::Error::other("找不到程序所在目录"));
    }
    Ok(path)
}

pub(crate) fn settings_path() -> io::Result<PathBuf> {
    let path = program_directory()?.join("Serial2Telnet.ron");
    // eframe logs save errors in the background. Check writability up front so
    // a portable copy in a read-only location cannot silently lose settings.
    let mut options = fs::OpenOptions::new();
    options.read(true).write(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let result = match options.create_new(true).open(&path) {
        Ok(mut file) => file.write_all(b"{}\n"),
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {
            options.create_new(false).open(&path).map(drop)
        }
        Err(e) => Err(e),
    };
    result.map_err(|e| {
        io::Error::new(
            e.kind(),
            format!(
                "无法读写配置文件 {}：{e}。请将程序解压到可写目录。",
                path.display()
            ),
        )
    })?;
    Ok(path)
}

fn directory() -> io::Result<PathBuf> {
    let dir = program_directory()?.join("logs");
    fs::create_dir_all(&dir)?;
    Ok(dir)
}
pub(crate) fn log(message: &str) {
    let Ok(dir) = directory() else { return };
    let path = dir.join("serial-telnet.log");
    if fs::metadata(&path).is_ok_and(|m| m.len() > 2 * 1024 * 1024) {
        let _ = fs::rename(&path, dir.join("serial-telnet.previous.log"));
    }
    if let Ok(mut f) = fs::OpenOptions::new().create(true).append(true).open(path) {
        let time = SystemTime::now()
            .duration_since(SystemTime::UNIX_EPOCH)
            .unwrap_or_default()
            .as_secs();
        let _ = writeln!(f, "{time} {message}");
    }
}
pub(crate) fn open_logs() -> io::Result<()> {
    let dir = directory()?;
    std::process::Command::new(if cfg!(windows) {
        "explorer.exe"
    } else {
        "xdg-open"
    })
    .arg(dir)
    .spawn()?;
    Ok(())
}
