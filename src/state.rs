use std::fs;
use std::io;
use std::path::PathBuf;
use std::process::Command;
use std::time::Duration;

use serde_json::{json, Value};

pub(crate) fn env_nonempty(key: &str) -> Option<String> {
    std::env::var(key).ok().filter(|value| !value.is_empty())
}

pub(crate) const DEFAULT_PORT: u16 = 8787;
pub(crate) const SPACE_PORT: u16 = 7860;

#[derive(Debug)]
pub(crate) struct DaemonState {
    pub pid: u32,
    pub host: String,
    pub port: u16,
}

pub(crate) fn home_dir() -> PathBuf {
    std::env::var("HOME")
        .ok()
        .filter(|value| !value.is_empty())
        .or_else(|| std::env::var("USERPROFILE").ok().filter(|value| !value.is_empty()))
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("."))
}

pub(crate) fn state_dir() -> PathBuf {
    match std::env::var("FREEPI_BRIDGE_DIR").ok().filter(|v| !v.is_empty()) {
        Some(dir) => PathBuf::from(dir),
        None => home_dir().join(".freepi-bridge"),
    }
}

pub(crate) fn state_path() -> PathBuf {
    state_dir().join("state.json")
}

pub(crate) fn log_path() -> PathBuf {
    state_dir().join("bridge.log")
}

pub(crate) fn read_state() -> Option<DaemonState> {
    let raw = fs::read_to_string(state_path()).ok()?;
    let parsed: Value = serde_json::from_str(&raw).ok()?;
    Some(DaemonState {
        pid: parsed.get("pid")?.as_u64()? as u32,
        host: parsed.get("host")?.as_str()?.to_string(),
        port: parsed.get("port")?.as_u64()? as u16,
    })
}

pub(crate) fn write_state(pid: u32, host: &str, port: u16) -> io::Result<()> {
    fs::create_dir_all(state_dir())?;
    fs::write(state_path(), json!({ "pid": pid, "host": host, "port": port }).to_string())
}

pub(crate) fn clear_state() {
    let _ = fs::remove_file(state_path());
}

#[cfg(unix)]
pub(crate) fn pid_alive(pid: u32) -> bool {
    let alive = Command::new("kill")
        .arg("-0")
        .arg(pid.to_string())
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .status()
        .map(|status| status.success())
        .unwrap_or(false);
    if !alive {
        return false;
    }
    #[cfg(target_os = "linux")]
    if let Ok(stat) = fs::read_to_string(format!("/proc/{pid}/stat")) {
        if let Some(close) = stat.rfind(')') {
            if stat[close + 1..].trim_start().starts_with('Z') {
                return false;
            }
        }
    }
    #[cfg(target_os = "linux")]
    if let Ok(exe) = fs::read_link(format!("/proc/{pid}/exe")) {
        return exe.to_string_lossy().contains("freepi-bridge");
    }
    true
}

#[cfg(windows)]
pub(crate) fn pid_alive(pid: u32) -> bool {
    let Ok(output) = Command::new("tasklist")
        .args(["/FI", &format!("PID eq {pid}"), "/FO", "CSV", "/NH"])
        .output()
    else {
        return false;
    };
    if !output.status.success() {
        return false;
    }
    tasklist_matches(&String::from_utf8_lossy(&output.stdout), pid)
}

#[cfg(any(windows, test))]
fn tasklist_matches(output: &str, pid: u32) -> bool {
    let expected = pid.to_string();
    output.lines().any(|line| {
        let mut fields = line.split(',');
        let image = fields
            .next()
            .unwrap_or_default()
            .trim()
            .trim_matches('"')
            .to_ascii_lowercase();
        let field_pid = fields.next().unwrap_or_default().trim().trim_matches('"');
        image.contains("freepi-bridge") && field_pid == expected
    })
}

#[cfg(unix)]
pub(crate) fn terminate(pid: u32) -> bool {
    Command::new("kill")
        .arg("-TERM")
        .arg(pid.to_string())
        .status()
        .map(|status| status.success())
        .unwrap_or(false)
}

#[cfg(windows)]
pub(crate) fn terminate(pid: u32) -> bool {
    Command::new("taskkill")
        .args(["/PID", &pid.to_string(), "/T"])
        .status()
        .map(|status| status.success())
        .unwrap_or(false)
}

#[cfg(unix)]
pub(crate) fn force_kill(pid: u32) -> bool {
    Command::new("kill")
        .arg("-KILL")
        .arg(pid.to_string())
        .status()
        .map(|status| status.success())
        .unwrap_or(false)
}

#[cfg(windows)]
pub(crate) fn force_kill(pid: u32) -> bool {
    Command::new("taskkill")
        .args(["/PID", &pid.to_string(), "/T", "/F"])
        .status()
        .map(|status| status.success())
        .unwrap_or(false)
}

pub(crate) fn terminate_recorded(pid: u32) -> bool {
    if !pid_alive(pid) {
        clear_state();
        return true;
    }
    terminate(pid);
    for _ in 0..50 {
        if !pid_alive(pid) {
            clear_state();
            return true;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    force_kill(pid);
    for _ in 0..20 {
        if !pid_alive(pid) {
            clear_state();
            return true;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    false
}

pub(crate) fn is_loopback(host: &str) -> bool {
    matches!(host, "127.0.0.1" | "localhost" | "::1" | "[::1]")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tasklist_match_requires_the_bridge_image() {
        let window = "\"freepi-bridge.exe\",\"4242\",\"Console\",\"1\",\"8,192 K\"";
        assert!(tasklist_matches(window, 4242));
        assert!(!tasklist_matches(window, 99));
        let other = "\"chrome.exe\",\"4242\",\"Console\",\"1\",\"8,192 K\"";
        assert!(!tasklist_matches(other, 4242), "a recycled pid on another program is not the daemon");
        assert!(!tasklist_matches("INFO: No tasks are running", 4242));
    }
}
