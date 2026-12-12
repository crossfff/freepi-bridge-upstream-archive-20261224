use std::fs;
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

fn recorded_pid(dir: &std::path::Path) -> Option<u64> {
    let text = fs::read_to_string(dir.join("state.json")).ok()?;
    let marker = "\"pid\":";
    let start = text.find(marker)? + marker.len();
    let digits: String = text[start..].chars().take_while(|c| c.is_ascii_digit()).collect();
    digits.parse().ok()
}

fn wait_exit(mut child: Child) -> (bool, String) {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        match child.try_wait() {
            Ok(Some(_)) => {
                let output = child.wait_with_output().unwrap();
                return (output.status.success(), String::from_utf8_lossy(&output.stdout).to_string());
            }
            Ok(None) if Instant::now() < deadline => {
                std::thread::sleep(Duration::from_millis(50));
            }
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return (false, String::new());
            }
        }
    }
}

#[test]
fn foreground_start_does_not_orphan_the_running_daemon() {
    let bin = env!("CARGO_BIN_EXE_freepi-bridge");
    let dir =
        std::env::temp_dir().join(format!("freepi-bridge-start-test-{}", std::process::id()));
    let _ = fs::remove_dir_all(&dir);
    let port = std::net::TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port()
        .to_string();
    let envs = |cmd: &mut Command| {
        cmd.env("FREEPI_BRIDGE_DIR", &dir)
            .env("FREEPI_BRIDGE_NO_AUTO_UPDATE", "1")
            .env("FREEPI_AUTO_AD", "0")
            .env_remove("BRIDGE_API_KEY")
            .env_remove("FREEPI_TOKEN")
            .env_remove("FREEPI_BRIDGE_INSECURE");
    };

    let mut daemon = {
        let mut cmd = Command::new(bin);
        envs(cmd.args(["start", "--port", &port]));
        cmd.stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null());
        cmd.spawn().unwrap()
    };
    let daemon_pid = daemon.id();
    let deadline = Instant::now() + Duration::from_secs(10);
    while recorded_pid(&dir) != Some(daemon_pid as u64) && Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(50));
    }
    let recorded_before = recorded_pid(&dir);

    let second = {
        let mut cmd = Command::new(bin);
        envs(cmd.args(["start", "--port", &port]));
        cmd.stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
        cmd.spawn().unwrap()
    };
    let (second_ok, stdout) = wait_exit(second);
    let state_after = recorded_pid(&dir);

    let stopped = {
        let mut cmd = Command::new(bin);
        envs(cmd.args(["stop"]));
        cmd.output().unwrap()
    };
    let daemon_exit = daemon.try_wait().unwrap().is_some();
    if !daemon_exit {
        let _ = daemon.kill();
        let _ = daemon.wait();
    }
    let _ = fs::remove_dir_all(&dir);

    assert_eq!(recorded_before, Some(daemon_pid as u64), "the first daemon recorded its pid");
    assert!(second_ok, "foreground start failed: {stdout}");
    assert!(stdout.contains("already running"), "{stdout}");
    assert_eq!(state_after, Some(daemon_pid as u64), "the running daemon keeps its state file");
    assert!(stopped.status.success(), "stop failed");
}

