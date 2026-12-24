#!/usr/bin/env python3
"""FreePi JWT failover supervisor for Debian 12 (Python 3.11+, stdlib only).

The upstream bridge loads FREEPI_TOKEN once at process start. This supervisor
probes the active account, fails over when it is invalid or out of spendable
USD budget, recreates the Compose service, verifies local health, and only then
commits the new active account. A failed recreate is rolled back.
"""
from __future__ import annotations

import json
import http.client
import math
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

DEFAULT_ROOT = Path("/opt/freepi-bridge")
DEFAULT_BASE_URL = "https://api.freepi.ai"
USD_EPSILON = 1e-6


class RotateError(RuntimeError):
    """A configuration or state error that should stop the current run."""


class LockBusy(RotateError):
    """Another supervisor process owns the rotation lock."""


@dataclass(frozen=True)
class Settings:
    root: Path = DEFAULT_ROOT
    api_url: str = DEFAULT_BASE_URL + "/me"
    health_url: str = "http://127.0.0.1:8787/health"
    compose_cmd: list[str] | None = None
    probe_timeout: float = 20.0
    probe_retries: int = 3
    retry_delay: float = 2.0
    compose_timeout: float = 180.0
    health_timeout: float = 60.0
    health_interval: float = 1.0

    @property
    def tokens_path(self) -> Path:
        return self.root / "tokens.json"

    @property
    def env_path(self) -> Path:
        return self.root / ".env"

    @property
    def log_path(self) -> Path:
        return self.root / "rotate.log"

    @property
    def pending_path(self) -> Path:
        return self.root / "pending-notify.txt"

    @property
    def notify_state_path(self) -> Path:
        return self.root / "notify-state.json"

    @property
    def lock_path(self) -> Path:
        return self.root / ".rotate.lock"


def _env_number(env: Mapping[str, str], key: str, default: float, minimum: float = 0.0) -> float:
    raw = env.get(key, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= minimum else default


def _read_dotenv(path: Path) -> dict[str, str]:
    """Read the small KEY=VALUE subset used by Compose; never execute it."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    out: dict[str, str] = {}
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            out[key] = value
    return out


def settings_from_env(root: str | os.PathLike[str] | None = None, env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    base_root = Path(root or env.get("FREEPI_ROTATE_DIR") or DEFAULT_ROOT)
    dotenv = _read_dotenv(base_root / ".env")

    def value(key: str, default: str = "") -> str:
        return (env.get(key) or dotenv.get(key) or default).strip()

    base_url = value("FREEPI_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    api_url = env.get("FREEPI_ROTATE_API_URL", "").strip() or (base_url + "/me")
    health_override = env.get("FREEPI_ROTATE_HEALTH_URL", "").strip()
    if health_override:
        health_url = health_override
    else:
        try:
            port = int(value("PORT", "8787"))
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            port = 8787
        health_url = f"http://127.0.0.1:{port}/health"
    compose_cmd = shlex.split(env.get("FREEPI_COMPOSE_CMD", "").strip()) or None
    return Settings(
        root=base_root,
        api_url=api_url,
        health_url=health_url,
        compose_cmd=compose_cmd,
        probe_timeout=_env_number(env, "FREEPI_PROBE_TIMEOUT", 20.0, 0.1),
        probe_retries=max(1, int(_env_number(env, "FREEPI_PROBE_RETRIES", 3, 1))),
        retry_delay=_env_number(env, "FREEPI_PROBE_RETRY_DELAY", 2.0),
        compose_timeout=_env_number(env, "FREEPI_COMPOSE_TIMEOUT", 180.0, 1.0),
        health_timeout=_env_number(env, "FREEPI_HEALTH_TIMEOUT", 60.0),
        health_interval=_env_number(env, "FREEPI_HEALTH_INTERVAL", 1.0),
    )


def parse_refill(value: Any) -> int | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp())
    except (ValueError, OverflowError, OSError):
        return None


def _decimal(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _fmt(number: float | None) -> str:
    if number is None:
        return "None"
    if number == int(number):
        return str(int(number))
    return format(number, ".6f").rstrip("0").rstrip(".")


@dataclass(frozen=True)
class ProbeResult:
    state: str  # ok | invalid | exhausted | unknown
    info: str
    refill_ep: int | None = None


def classify_account(payload: Any) -> ProbeResult:
    """Classify quota using USD as authority.

    ``remaining_usd_today`` is the spendable total and may exceed the daily cap
    because it includes bonus/premium credits. ``remaining_credits_today`` is a
    display counter for the daily bucket and can be zero while bonus USD is
    still spendable. Treating that counter as a hard gate rotates away paid
    capacity; the old script did exactly that.
    """
    if not isinstance(payload, dict):
        return ProbeResult("unknown", "account response is not a JSON object")
    handle = str(payload.get("handle") or "?")
    for field_name in (
        "remaining_usd_today",
        "credit_usd",
        "remaining_credits_today",
        "bonus_wallet_credits",
        "bonus_credits",
    ):
        raw_number = payload.get(field_name)
        if raw_number is not None and _decimal(raw_number) is None:
            return ProbeResult("unknown", f"{handle} invalid numeric field {field_name}")
    refill_ep = parse_refill(payload.get("refill_at"))
    usd = _decimal(payload.get("remaining_usd_today"))
    credit_usd = _decimal(payload.get("credit_usd"))
    credits = _decimal(payload.get("remaining_credits_today"))
    bonus = _decimal(payload.get("bonus_wallet_credits"))
    if bonus is None:
        bonus = _decimal(payload.get("bonus_credits"))

    info = f"{handle} usd={_fmt(usd)} credits={_fmt(credits)}"
    if bonus is not None and bonus > 0:
        info += f" bonus={_fmt(bonus)}"

    if usd is not None:
        # Bonus USD is already folded into remaining_usd_today by the API;
        # checking the wallet counters as well only protects against a transient
        # stale aggregate. Never use the daily credits counter to override USD.
        has_usd = usd > USD_EPSILON or (credit_usd is not None and credit_usd > USD_EPSILON)
        has_bonus = bonus is not None and bonus > 0
        state = "ok" if (has_usd or has_bonus) else "exhausted"
        return ProbeResult(state, info, refill_ep)

    # Compatibility with an older/minimal payload without the USD aggregate.
    if credits is not None:
        has_daily = credits > 0
        has_credit = credit_usd is not None and credit_usd > USD_EPSILON
        has_bonus = bonus is not None and bonus > 0
        state = "ok" if (has_daily or has_credit or has_bonus) else "exhausted"
        return ProbeResult(state, info, refill_ep)

    return ProbeResult("unknown", f"{info} (response has no remaining quota field)", refill_ep)


class FileLock:
    """Small cross-platform advisory lock (flock on POSIX, msvcrt on Windows)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.fd: int | None = None

    def __enter__(self) -> "FileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise LockBusy("another rotation process is running") from exc
            else:
                import fcntl

                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise LockBusy("another rotation process is running") from exc
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.fd is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(self.fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                import fcntl

                fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)
            self.fd = None


def atomic_write(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        if os.name != "nt":
            try:
                dir_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def render_env_token(old_text: str, token: str) -> str:
    if not token or any(ch in token for ch in "\r\n\0"):
        raise RotateError("refusing to write an empty or multi-line FREEPI_TOKEN")
    lines = old_text.splitlines()
    out: list[str] = []
    replaced = False
    for line in lines:
        if line.startswith("FREEPI_TOKEN="):
            out.append("FREEPI_TOKEN=" + token)
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append("FREEPI_TOKEN=" + token)
    return "\n".join(out) + "\n"


class Rotator:
    def __init__(
        self,
        settings: Settings,
        *,
        opener: Callable[..., Any] = urllib.request.urlopen,
        runner: Callable[..., Any] = subprocess.run,
        sleeper: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        which: Callable[[str], str | None] = shutil.which,
    ) -> None:
        self.settings = settings
        self.root = settings.root
        self.opener = opener
        self.runner = runner
        self.sleeper = sleeper
        self.clock = clock
        self.monotonic = monotonic
        self.which = which
        self._compose_cache: list[str] | None = settings.compose_cmd

    # ---------- I/O and notification ----------

    def log(self, message: str) -> None:
        line = time.strftime("%Y-%m-%d %H:%M:%S") + " " + message
        self.root.mkdir(parents=True, exist_ok=True)
        with self.settings.log_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line + "\n")
            handle.flush()
        print(line, flush=True)

    def _notify_state(self) -> dict[str, Any]:
        try:
            loaded = json.loads(self.settings.notify_state_path.read_text(encoding="utf-8"))
            return loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_notify_state(self, state: Mapping[str, Any]) -> None:
        atomic_write(self.settings.notify_state_path, json.dumps(state, ensure_ascii=False, indent=1) + "\n", 0o600)

    def notify(self, message: str) -> bool:
        lines: list[str] = []
        try:
            lines = self.settings.pending_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            pass
        if message in lines:
            return False
        path = self.settings.pending_path
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(message + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return True

    def report(self) -> int:
        try:
            with FileLock(self.settings.lock_path):
                try:
                    text = self.settings.pending_path.read_text(encoding="utf-8")
                except FileNotFoundError:
                    return 0
                self.settings.pending_path.unlink(missing_ok=True)
        except LockBusy:
            return 0
        if text.strip():
            print(text.strip())
        return 0

    # ---------- Account probes ----------

    def probe_once(self, token: str) -> ProbeResult:
        request = urllib.request.Request(
            self.settings.api_url,
            headers={
                "Authorization": "Bearer " + token,
                "Accept": "application/json",
                "User-Agent": "freepi-rotate/2",
            },
            method="GET",
        )
        try:
            with self.opener(request, timeout=self.settings.probe_timeout) as response:
                status = getattr(response, "status", None) or response.getcode()
                raw = response.read()
            if not 200 <= int(status) < 300:
                return ProbeResult("unknown", f"http {status}")
            try:
                payload = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
            except (ValueError, UnicodeDecodeError):
                return ProbeResult("unknown", "invalid JSON from account endpoint")
            return classify_account(payload)
        except urllib.error.HTTPError as exc:
            try:
                exc.close()
            except Exception:
                pass
            if exc.code in (401, 403):
                return ProbeResult("invalid", f"http {exc.code}")
            return ProbeResult("unknown", f"http {exc.code}")
        except urllib.error.URLError as exc:
            return ProbeResult("unknown", f"network: {exc.reason}")
        except (TimeoutError, OSError, http.client.HTTPException) as exc:
            return ProbeResult("unknown", f"network: {exc}")

    def probe(self, token: str) -> ProbeResult:
        attempts = max(1, self.settings.probe_retries)
        result = ProbeResult("unknown", "probe was not attempted")
        for attempt in range(attempts):
            result = self.probe_once(token)
            if result.state != "unknown" or attempt + 1 >= attempts:
                return result
            delay = self.settings.retry_delay * (2**attempt)
            if delay > 0:
                self.sleeper(delay)
        return result

    # ---------- State, Compose and health ----------

    def _load_tokens(self) -> dict[str, Any]:
        try:
            state = json.loads(self.settings.tokens_path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise RotateError(f"token pool not found: {self.settings.tokens_path}") from exc
        except (OSError, ValueError) as exc:
            raise RotateError(f"cannot read token pool {self.settings.tokens_path}: {exc}") from exc
        tokens = state.get("tokens") if isinstance(state, dict) else None
        if not isinstance(tokens, list) or not tokens or not all(isinstance(token, str) and token for token in tokens):
            raise RotateError("tokens.json must contain a non-empty tokens array")
        try:
            state["active"] = int(state.get("active", 0)) % len(tokens)
        except (TypeError, ValueError) as exc:
            raise RotateError("tokens.json active must be an integer index") from exc
        if not isinstance(state.get("cooldown", {}), dict):
            state["cooldown"] = {}
        else:
            state.setdefault("cooldown", {})
        return state

    def _save_tokens(self, state: Mapping[str, Any]) -> None:
        atomic_write(self.settings.tokens_path, json.dumps(state, ensure_ascii=False, indent=1) + "\n", 0o600)

    @staticmethod
    def _active_cooldowns(cooldown: Mapping[str, Any], now: int, count: int) -> dict[str, int]:
        clean: dict[str, int] = {}
        for key, raw in cooldown.items():
            try:
                idx = int(key)
                until = int(raw)
            except (TypeError, ValueError):
                continue
            if 0 <= idx < count and until > now:
                clean[str(idx)] = until
        return clean

    def _compose(self) -> list[str]:
        if self._compose_cache:
            return self._compose_cache
        if self.which("docker"):
            try:
                probe = self.runner(
                    ["docker", "compose", "version"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                )
                if probe.returncode == 0:
                    self._compose_cache = ["docker", "compose"]
                    return self._compose_cache
            except (OSError, subprocess.SubprocessError):
                pass
        if self.which("docker-compose"):
            self._compose_cache = ["docker-compose"]
            return self._compose_cache
        raise RotateError("Docker Compose not found; install docker-compose-plugin (Debian 12) or set FREEPI_COMPOSE_CMD")

    def _redact(self, text: str, tokens: Iterable[str]) -> str:
        for token in tokens:
            if token:
                text = text.replace(token, "<redacted>")
        return text

    def _compose_up(self, tokens: Iterable[str]) -> str | None:
        secrets = list(tokens)
        env_file = _read_dotenv(self.settings.env_path)
        for key in ("FREEPI_TOKEN", "BRIDGE_API_KEY"):
            if env_file.get(key):
                secrets.append(env_file[key])
        try:
            command = self._compose() + ["up", "-d", "--force-recreate"]
            completed = self.runner(
                command,
                cwd=str(self.root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.settings.compose_timeout,
            )
        except RotateError as exc:
            return str(exc)
        except FileNotFoundError as exc:
            return f"Docker Compose executable not found: {exc.filename}"
        except subprocess.TimeoutExpired:
            return f"Docker Compose timed out after {self.settings.compose_timeout:g}s"
        except OSError as exc:
            return f"cannot run Docker Compose: {exc}"
        if completed.returncode != 0:
            detail = ((completed.stderr or "") + "\n" + (completed.stdout or "")).strip()
            detail = " ".join(self._redact(detail, secrets).split())[-600:]
            return f"Docker Compose exited {completed.returncode}: {detail or 'no diagnostic output'}"
        return None

    def _healthy_once(self) -> bool:
        request = urllib.request.Request(
            self.settings.health_url,
            headers={"Accept": "application/json", "User-Agent": "freepi-rotate/2"},
            method="GET",
        )
        try:
            with self.opener(request, timeout=min(3.0, max(0.5, self.settings.health_timeout or 0.5))) as response:
                status = getattr(response, "status", None) or response.getcode()
                payload = json.loads(response.read().decode("utf-8"))
            return 200 <= int(status) < 300 and isinstance(payload, dict) and payload.get("ok") is True
        except Exception:
            return False

    def _wait_healthy(self) -> bool:
        deadline = self.monotonic() + max(0.0, self.settings.health_timeout)
        while True:
            if self._healthy_once():
                return True
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                return False
            self.sleeper(min(max(0.0, self.settings.health_interval), remaining))

    def _switch_container(self, old_env: str, new_token: str, tokens: Sequence[str]) -> tuple[bool, str]:
        """Apply env, recreate, and verify. Restore the old env/container on failure."""
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            atomic_write(self.settings.env_path, render_env_token(old_env, new_token), 0o600)
        except (OSError, RotateError) as exc:
            return False, f"cannot update .env: {exc}"

        compose_error = self._compose_up(tokens)
        health_error: str | None = None
        if compose_error is None and not self._wait_healthy():
            health_error = f"bridge did not become healthy at {self.settings.health_url} within {self.settings.health_timeout:g}s"

        if compose_error is None and health_error is None:
            return True, ""

        failure = compose_error or health_error or "unknown recreate failure"
        # Roll back both the file and (when the daemon survived) the container.
        rollback_error: str | None = None
        try:
            atomic_write(self.settings.env_path, old_env, 0o600)
        except OSError as exc:
            rollback_error = f"cannot restore .env: {exc}"
        rollback_error = self._compose_up(tokens) or rollback_error
        if rollback_error is None and not self._wait_healthy():
            rollback_error = "previous container did not become healthy"
        if rollback_error:
            failure += f"; rollback incomplete: {rollback_error}"
        else:
            failure += "; .env and previous container restored"
        return False, failure

    # ---------- Main reconciliation cycle ----------

    def run(self, *, dry_run: bool = False, simulate_exhausted: bool = False) -> int:
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            lock = FileLock(self.settings.lock_path)
            lock.__enter__()
        except LockBusy:
            self.log("另一个轮换进程正在运行，跳过本轮")
            return 0
        try:
            return self._run_locked(dry_run=dry_run, simulate_exhausted=simulate_exhausted)
        finally:
            lock.__exit__(None, None, None)

    def _run_locked(self, *, dry_run: bool, simulate_exhausted: bool) -> int:
        state = self._load_tokens()
        tokens: list[str] = state["tokens"]
        count = len(tokens)
        index = int(state.get("active", 0)) % count
        cooldown = {str(k): v for k, v in state.get("cooldown", {}).items()}
        now = int(self.clock())

        current = self.probe(tokens[index])
        if simulate_exhausted and not dry_run:
            current = ProbeResult("exhausted", "SIMULATED usd=0 credits=0", now + 3600)

        reason: str | None = None
        if current.state == "invalid":
            reason = f"token 失效({current.info})"
        elif current.state == "exhausted":
            reason = f"额度耗尽({current.info})"
        elif current.state == "unknown":
            self.log(f"上游暂时不可达，保留当前账号并跳过本轮: {current.info}")
            return 0

        if reason is None:
            if dry_run:
                print(f"当前 token#{index + 1} 正常（{current.info}）")
                return 0
            ns = self._notify_state()
            if ns.get("unavailable") or ns.get("switch_failed"):
                was_unavailable = bool(ns.get("unavailable"))
                ns.pop("switch_failed", None)
                ns["unavailable"] = False
                ns["recovered_at"] = now
                self._save_notify_state(ns)
                prefix = "✅ FreePi token 已恢复可用" if was_unavailable else "✅ FreePi 轮换已恢复正常"
                self.notify(f"{prefix}（{current.info}）")
            return 0

        self.log(f"当前 token#{index + 1} {reason}，开始轮换")
        if current.refill_ep is not None and current.refill_ep > now:
            cooldown[str(index)] = current.refill_ep
        else:
            cooldown.pop(str(index), None)

        chosen: tuple[int, ProbeResult] | None = None
        for offset in range(1, count):
            candidate = (index + offset) % count
            try:
                cool_until = int(cooldown.get(str(candidate), 0))
            except (TypeError, ValueError):
                cool_until = 0
            if cool_until > now:
                self.log(f"  token#{candidate + 1} 冷却中（{time.strftime('%m-%d %H:%M', time.localtime(cool_until))} 恢复），跳过")
                continue
            probed = self.probe(tokens[candidate])
            self.log(f"  探测 token#{candidate + 1}: {probed.state} ({probed.info})")
            if probed.state == "ok":
                chosen = (candidate, probed)
                break
            if probed.state == "exhausted" and probed.refill_ep is not None and probed.refill_ep > now:
                cooldown[str(candidate)] = probed.refill_ep

        cooldown = self._active_cooldowns(cooldown, now, count)
        if chosen is None:
            message = "⚠️ FreePi 全部 JWT 不可用（失效或额度耗尽），需要新 JWT"
            self.log(message)
            if dry_run:
                print("DRY-RUN: " + message)
                return 1
            state["cooldown"] = cooldown
            self._save_tokens(state)
            ns = self._notify_state()
            if ns.get("unavailable"):
                since = int(ns.get("since", now) or now)
                self.log("  已于 %s 通知过，本轮不重复推送" % time.strftime("%m-%d %H:%M", time.localtime(since)))
            else:
                ns["unavailable"] = True
                ns["since"] = now
                self._save_notify_state(ns)
                self.notify(message)
            return 1

        target, target_info = chosen
        if dry_run:
            print(f"DRY-RUN: 将切换到 token#{target + 1} ({target_info.info})")
            return 0

        cooldown.pop(str(target), None)
        try:
            old_env = self.settings.env_path.read_text(encoding="utf-8")
        except OSError as exc:
            self.log(f"无法读取 {self.settings.env_path}: {exc}；本轮不切换")
            return 1

        ok, error = self._switch_container(old_env, tokens[target], tokens)
        if not ok:
            self.log(f"切换到 token#{target + 1} 失败：{error}")
            old_state = dict(state)
            old_state["active"] = index
            old_state["cooldown"] = cooldown
            try:
                self._save_tokens(old_state)
            except OSError as exc:
                self.log(f"  保存冷却状态失败：{exc}")
            ns = self._notify_state()
            if not ns.get("switch_failed"):
                ns["switch_failed"] = True
                self._save_notify_state(ns)
                self.notify(f"⚠️ FreePi 自动切换到 token#{target + 1} 失败：{error}")
            return 1

        new_state = dict(state)
        new_state["active"] = target
        new_state["cooldown"] = cooldown
        try:
            self._save_tokens(new_state)
        except OSError as exc:
            self.log(f"容器已切换但保存 tokens.json 失败：{exc}；请人工核对 active={target}")
            return 1
        ns = self._notify_state()
        was_unavailable = bool(ns.get("unavailable"))
        ns["unavailable"] = False
        ns.pop("switch_failed", None)
        if was_unavailable:
            ns["recovered_at"] = now
        self._save_notify_state(ns)
        self.log(f"已切换到 token#{target + 1}（{target_info.info}），容器健康=True")
        self.notify(f"🔁 FreePi 已切换到 token#{target + 1}（{target_info.info}）原因: {reason}，容器健康=True")
        return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    settings = settings_from_env()
    rotator = Rotator(settings)
    if "--report" in args:
        try:
            return rotator.report()
        except OSError as exc:
            print(f"cannot drain notification queue: {exc}", file=sys.stderr)
            return 1
    try:
        return rotator.run(dry_run="--dry-run" in args, simulate_exhausted="--simulate-exhausted" in args)
    except (RotateError, OSError, ValueError) as exc:
        try:
            rotator.log(f"轮换中止: {exc}")
        except OSError:
            print(f"rotation aborted: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
