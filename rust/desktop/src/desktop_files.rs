use std::{
    fs,
    io::{self, Write},
    path::PathBuf,
    time::SystemTime,
};
fn directory() -> io::Result<PathBuf> {
    let dir = eframe::storage_dir("serial-telnet-bridge-rust")
        .ok_or_else(|| io::Error::other("找不到用户数据目录"))?
        .join("logs");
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
