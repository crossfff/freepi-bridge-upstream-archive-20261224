#!/usr/bin/env python3
"""Regression tests for rotate_freepi.py. Run: python -m unittest discover -s tests -p 'test_*.py' -v"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("rotate_freepi", ROOT / "rotate_freepi.py")
assert SPEC and SPEC.loader
rotate = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = rotate
SPEC.loader.exec_module(rotate)

NOW = 1_798_000_000
REFILL = "2026-12-25T00:00:00.000Z"
REFILL_EP = int(datetime(2026, 12, 25, tzinfo=timezone.utc).timestamp())
HEALTH = "http://127.0.0.1:8797/health"
API = "https://fixture.invalid/me"


class FakeResponse:
    def __init__(self, status: int = 200, payload=None):
        self.status = status
        self._body = json.dumps(payload if payload is not None else {"ok": True}).encode()

    def getcode(self) -> int:
        return self.status

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code: int, url: str = API) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, "fixture error", {}, io.BytesIO(b""))


def account(handle: str, *, usd=..., credits=..., **extra):
    payload = {"handle": handle, "refill_at": REFILL}
    if usd is not ...:
        payload["remaining_usd_today"] = usd
    if credits is not ...:
        payload["remaining_credits_today"] = credits
    payload.update(extra)
    return payload


class Router:
    """Minimal urllib opener with per-token responses and a health route."""

    def __init__(self, accounts=None, *, health=True):
        self.accounts = accounts or {}
        self.health = health
        self.calls: list[str] = []
        self.health_calls = 0

    def __call__(self, request, timeout=None):
        url = request.full_url
        self.calls.append(url)
        if url == HEALTH:
            self.health_calls += 1
            if callable(self.health):
                return self.health(request)
            if self.health is True:
                return FakeResponse(200, {"ok": True, "version": "0.2.6"})
            if self.health is False:
                return FakeResponse(503, {"ok": False})
            return self.health(request)
        if url != API:
            raise AssertionError(f"unexpected URL {url}")
        auth = request.get_header("Authorization") or request.headers.get("Authorization") or ""
        token = auth.removeprefix("Bearer ")
        if token not in self.accounts:
            raise AssertionError(f"unexpected token {token!r}")
        value = self.accounts[token]
        if isinstance(value, list):
            if not value:
                raise AssertionError(f"no scripted response left for {token}")
            value = value.pop(0)
        if isinstance(value, urllib.error.HTTPError):
            raise value
        if isinstance(value, BaseException):
            raise value
        return FakeResponse(200, value)


class Runner:
    def __init__(self, rc=0, stderr="", stdout=""):
        self.rc = rc
        self.stderr = stderr
        self.stdout = stdout
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, command, **kwargs):
        self.calls.append((list(command), kwargs))
        rc = self.rc(command) if callable(self.rc) else self.rc
        err = self.stderr(command) if callable(self.stderr) else self.stderr
        out = self.stdout(command) if callable(self.stdout) else self.stdout
        return subprocess.CompletedProcess(command, rc, out, err)

    @property
    def up_calls(self):
        return [call for call in self.calls if "up" in call[0]]


class RotateFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="freepi-rotate-test-")
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def write_pool(self, tokens, active=0, cooldown=None):
        state = {"active": active, "tokens": tokens, "cooldown": cooldown or {}}
        (self.root / "tokens.json").write_text(json.dumps(state, indent=1), encoding="utf-8")
        return state

    def write_env(self, text="FREEPI_TOKEN=tok-a\nBRIDGE_API_KEY=bridge-secret\nPORT=8797\nTZ=Asia/Shanghai\n"):
        (self.root / ".env").write_text(text, encoding="utf-8")
        return text

    def write_state(self, state):
        (self.root / "notify-state.json").write_text(json.dumps(state), encoding="utf-8")

    def read_json(self, name):
        return json.loads((self.root / name).read_text(encoding="utf-8"))

    def make(self, opener, runner=None, *, retries=1, health_timeout=0):
        settings = rotate.Settings(
            root=self.root,
            api_url=API,
            health_url=HEALTH,
            compose_cmd=["docker", "compose"],
            probe_timeout=0.1,
            probe_retries=retries,
            retry_delay=0,
            compose_timeout=5,
            health_timeout=health_timeout,
            health_interval=0,
        )
        return rotate.Rotator(
            settings,
            opener=opener,
            runner=runner or Runner(),
            sleeper=lambda _: None,
            clock=lambda: NOW,
            monotonic=lambda: 0.0,
        )

    @staticmethod
    def quiet_run(rotator, **kwargs):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = rotator.run(**kwargs)
        return code, output.getvalue()


class ClassificationTests(unittest.TestCase):
    def test_bonus_is_spendable_even_when_daily_counter_is_zero(self):
        result = rotate.classify_account(account(
            "with-bonus", usd=0.238191, credits=0, credit_usd=0, bonus_wallet_credits=1139,
        ))
        self.assertEqual(result.state, "ok")
        self.assertEqual(result.refill_ep, REFILL_EP)
        self.assertIn("bonus=1139", result.info)

    def test_usd_is_authoritative_over_stale_daily_counter(self):
        result = rotate.classify_account(account(
            "usd-zero", usd=0, credits=4000, credit_usd=0, bonus_wallet_credits=0,
        ))
        self.assertEqual(result.state, "exhausted")

    def test_purchased_credit_is_not_ignored(self):
        result = rotate.classify_account(account(
            "paid", usd=0, credits=0, credit_usd=0.1, bonus_wallet_credits=0,
        ))
        self.assertEqual(result.state, "ok")

    def test_bonus_alias_and_missing_usd_fallback(self):
        result = rotate.classify_account(account(
            "legacy", credits=0, credit_usd=0, bonus_credits=250,
        ))
        self.assertEqual(result.state, "ok")
        exhausted = rotate.classify_account(account(
            "legacy-empty", credits=0, credit_usd=0, bonus_credits=0,
        ))
        self.assertEqual(exhausted.state, "exhausted")

    def test_missing_quota_is_unknown_not_healthy(self):
        result = rotate.classify_account(account("shape-changed"))
        self.assertEqual(result.state, "unknown")

    def test_refill_timestamp_parsing(self):
        self.assertEqual(rotate.parse_refill("2026-12-25T00:00:00.000Z"), REFILL_EP)
        self.assertEqual(rotate.parse_refill("2026-12-25T08:00:00+08:00"), REFILL_EP)
        self.assertIsNone(rotate.parse_refill("not-a-date"))
        self.assertIsNone(rotate.parse_refill(None))

    def test_nan_is_not_a_valid_balance(self):
        self.assertEqual(rotate.classify_account(account("nan", usd=float("nan"), credits=4000)).state, "unknown")


class ProbeTests(RotateFixture):
    def test_http_status_mapping(self):
        for code, expected in ((401, "invalid"), (403, "invalid"), (429, "unknown"), (502, "unknown")):
            with self.subTest(code=code):
                rotator = self.make(lambda req, timeout=None, code=code: (_ for _ in ()).throw(http_error(code)))
                self.assertEqual(rotator.probe_once("tok-a").state, expected)

    def test_only_unknown_is_retried(self):
        calls = []

        def opener(request, timeout=None):
            calls.append(request.full_url)
            raise urllib.error.URLError("temporary timeout")

        rotator = self.make(opener, retries=3)
        result = rotator.probe("tok-a")
        self.assertEqual(result.state, "unknown")
        self.assertEqual(len(calls), 3)

        opener = Router({"tok-a": [http_error(401), account("should-not-be-used", usd=1, credits=1)]})
        rotator = self.make(opener, retries=3)
        self.assertEqual(rotator.probe("tok-a").state, "invalid")
        self.assertEqual(len(opener.calls), 1)

    def test_502_keeps_active_account_and_never_calls_compose(self):
        self.write_pool(["tok-a", "tok-b"])
        original_env = self.write_env()
        original_pool = (self.root / "tokens.json").read_bytes()
        runner = Runner()
        opener = Router({"tok-a": [http_error(502), http_error(502), http_error(502)], "tok-b": account("b", usd=0.4, credits=4000)})
        rotator = self.make(opener, runner, retries=3)
        code, _ = self.quiet_run(rotator)
        self.assertEqual(code, 0)
        self.assertEqual(runner.calls, [])
        self.assertEqual((self.root / ".env").read_text(encoding="utf-8"), original_env)
        self.assertEqual((self.root / "tokens.json").read_bytes(), original_pool)
        self.assertFalse((self.root / "pending-notify.txt").exists())
        self.assertIn("暂时不可达", (self.root / "rotate.log").read_text(encoding="utf-8"))
        self.assertEqual(len(opener.calls), 3)


class FailoverTests(RotateFixture):
    def test_switch_uses_compose_plugin_and_commits_after_health(self):
        self.write_pool(["tok-a", "tok-b"], cooldown={"1": NOW - 100, "9": NOW + 500})
        original_env = self.write_env()
        runner = Runner()
        accounts = {
            "tok-a": account("a", usd=0, credits=0, credit_usd=0, bonus_wallet_credits=0),
            "tok-b": account("b", usd=0.4, credits=4000, credit_usd=0, bonus_wallet_credits=0),
        }
        opener = Router(accounts)
        rotator = self.make(opener, runner)
        code, _ = self.quiet_run(rotator)
        self.assertEqual(code, 0)
        self.assertEqual(len(runner.up_calls), 1)
        command, kwargs = runner.up_calls[0]
        self.assertEqual(command, ["docker", "compose", "up", "-d", "--force-recreate"])
        self.assertEqual(kwargs["cwd"], str(self.root))
        env_text = (self.root / ".env").read_text(encoding="utf-8")
        self.assertIn("FREEPI_TOKEN=tok-b\n", env_text)
        self.assertIn("BRIDGE_API_KEY=bridge-secret\n", env_text)
        self.assertIn("PORT=8797\n", env_text)
        pool = self.read_json("tokens.json")
        self.assertEqual(pool["active"], 1)
        self.assertEqual(pool["cooldown"], {"0": REFILL_EP})
        self.assertEqual(opener.health_calls, 1)
        ns = self.read_json("notify-state.json")
        self.assertFalse(ns["unavailable"])
        pending = (self.root / "pending-notify.txt").read_text(encoding="utf-8")
        self.assertIn("已切换到 token#2", pending)
        self.assertIn("token#2",pending)
        self.assertNotIn("tok-b", pending)
        self.assertNotIn("tok-b", (self.root / "rotate.log").read_text(encoding="utf-8"))
        self.assertNotIn("BRIDGE_API_KEY", env_text.split("FREEPI_TOKEN=tok-b\n", 1)[1].split("BRIDGE_API_KEY=bridge-secret", 1)[0])

    def test_compose_failure_rolls_back_env_and_preserves_active(self):
        self.write_pool(["tok-a", "tok-b"])
        original_env = self.write_env()
        runner = Runner(rc=1, stderr=lambda cmd: "daemon rejected tok-b and bridge-secret")
        accounts = {
            "tok-a": account("a", usd=0, credits=0, credit_usd=0, bonus_wallet_credits=0),
            "tok-b": account("b", usd=0.4, credits=4000),
        }
        opener = Router(accounts)
        rotator = self.make(opener, runner)
        code, _ = self.quiet_run(rotator)
        self.assertEqual(code, 1)
        self.assertEqual(len(runner.up_calls), 2)  # apply failure, then restore old container
        self.assertEqual((self.root / ".env").read_text(encoding="utf-8"), original_env)
        pool = self.read_json("tokens.json")
        self.assertEqual(pool["active"], 0)
        self.assertEqual(pool["cooldown"], {"0": REFILL_EP})
        self.assertTrue(self.read_json("notify-state.json")["switch_failed"])
        pending = (self.root / "pending-notify.txt").read_text(encoding="utf-8")
        self.assertIn("自动切换到 token#2 失败", pending)
        self.assertNotIn("tok-b", pending)
        self.assertNotIn("bridge-secret", pending)
        self.assertNotIn("tok-b", (self.root / "rotate.log").read_text(encoding="utf-8"))

    def test_successful_recreate_but_unhealthy_times_out_and_rolls_back(self):
        self.write_pool(["tok-a", "tok-b"])
        original_env = self.write_env()
        runner = Runner(rc=0)
        opener = Router({
            "tok-a": account("a", usd=0, credits=0, credit_usd=0, bonus_wallet_credits=0),
            "tok-b": account("b", usd=0.4, credits=4000),
        }, health=False)
        rotator = self.make(opener, runner, health_timeout=0)
        code, _ = self.quiet_run(rotator)
        self.assertEqual(code, 1)
        self.assertEqual(len(runner.up_calls), 2)
        self.assertEqual(opener.health_calls, 2)  # one check for new attempt, one for restored attempt
        self.assertEqual((self.root / ".env").read_text(encoding="utf-8"), original_env)
        self.assertEqual(self.read_json("tokens.json")["active"], 0)
        pending = (self.root / "pending-notify.txt").read_text(encoding="utf-8")
        self.assertIn("did not become healthy", pending)
        self.assertIn("rollback incomplete: previous container did not become healthy", pending)

    def test_healthy_active_clears_unavailable_state_once(self):
        self.write_pool(["tok-a", "tok-b"])
        self.write_env()
        self.write_state({"unavailable": True, "since": NOW - 500})
        runner = Runner()
        opener = Router({"tok-a": account("a", usd=0.4, credits=4000)})
        rotator = self.make(opener, runner)
        code, _ = self.quiet_run(rotator)
        self.assertEqual(code, 0)
        self.assertEqual(runner.calls, [])
        ns = self.read_json("notify-state.json")
        self.assertFalse(ns["unavailable"])
        self.assertEqual(ns["recovered_at"], NOW)
        self.assertIn("已恢复可用", (self.root / "pending-notify.txt").read_text(encoding="utf-8"))
        pending_before = (self.root / "pending-notify.txt").read_text(encoding="utf-8")
        code, _ = self.quiet_run(rotator)
        self.assertEqual(code, 0)
        self.assertEqual((self.root / "pending-notify.txt").read_text(encoding="utf-8"), pending_before)

    def test_bonus_account_is_not_rotated_even_if_daily_counter_is_zero(self):
        self.write_pool(["tok-a", "tok-b"])
        original_env = self.write_env()
        self.write_state({"unavailable": True, "since": NOW - 500})
        runner = Runner()
        opener = Router({"tok-a": account(
            "a", usd=0.238191, credits=0, credit_usd=0, bonus_wallet_credits=1139,
        )})
        rotator = self.make(opener, runner)
        code, _ = self.quiet_run(rotator)
        self.assertEqual(code, 0)
        self.assertEqual(runner.calls, [])
        self.assertEqual((self.root / ".env").read_text(encoding="utf-8"), original_env)
        self.assertEqual(self.read_json("tokens.json")["active"], 0)
        self.assertIn("bonus=1139", (self.root / "pending-notify.txt").read_text(encoding="utf-8"))

    def test_dry_run_never_mutates_pool_env_or_writes_notifications(self):
        self.write_pool(["tok-a", "tok-b"], cooldown={"5": NOW - 1})
        self.write_env()
        pool_before = (self.root / "tokens.json").read_bytes()
        env_before = (self.root / ".env").read_bytes()
        runner = Runner()
        opener = Router({
            "tok-a": account("a", usd=0, credits=0, credit_usd=0, bonus_wallet_credits=0),
            "tok-b": account("b", usd=0.4, credits=4000),
        })
        rotator = self.make(opener, runner)
        code, output = self.quiet_run(rotator, dry_run=True)
        self.assertEqual(code, 0)
        self.assertIn("DRY-RUN: 将切换到 token#2", output)
        self.assertEqual(runner.calls, [])
        self.assertEqual((self.root / "tokens.json").read_bytes(), pool_before)
        self.assertEqual((self.root / ".env").read_bytes(), env_before)
        self.assertFalse((self.root / "pending-notify.txt").exists())
        self.assertFalse((self.root / "notify-state.json").exists())

    def test_dry_run_on_healthy_account_is_read_only_and_reports_ok(self):
        self.write_pool(["tok-a"])
        self.write_env()
        before = (self.root / "tokens.json").read_bytes()
        rotator = self.make(Router({"tok-a": account("a", usd=0.4, credits=4000)}))
        code, output = self.quiet_run(rotator, dry_run=True)
        self.assertEqual(code, 0)
        self.assertIn("当前 token#1 正常", output)
        self.assertEqual((self.root / "tokens.json").read_bytes(), before)

    def test_all_unavailable_notifies_once_across_runs(self):
        self.write_pool(["tok-a", "tok-b"])
        self.write_env()
        accounts = {
            "tok-a": account("a", usd=0, credits=0, credit_usd=0, bonus_wallet_credits=0),
            "tok-b": account("b", usd=0, credits=0, credit_usd=0, bonus_wallet_credits=0),
        }
        runner = Runner()
        rotator = self.make(Router(accounts), runner)
        code, _ = self.quiet_run(rotator)
        self.assertEqual(code, 1)
        self.assertEqual(runner.calls, [])
        pending = (self.root / "pending-notify.txt").read_text(encoding="utf-8")
        self.assertEqual(pending.count("全部 JWT 不可用"), 1)
        ns = self.read_json("notify-state.json")
        self.assertTrue(ns["unavailable"])
        self.assertEqual(ns["since"], NOW)
        pool = self.read_json("tokens.json")
        self.assertEqual(pool["active"], 0)
        self.assertEqual(pool["cooldown"], {"0": REFILL_EP, "1": REFILL_EP})

        drained = io.StringIO()
        with contextlib.redirect_stdout(drained):
            self.assertEqual(rotator.report(), 0)
        self.assertEqual(drained.getvalue().count("全部 JWT 不可用"), 1)
        self.assertFalse((self.root / "pending-notify.txt").exists())

        code, _ = self.quiet_run(rotator)
        self.assertEqual(code, 1)
        self.assertFalse((self.root / "pending-notify.txt").exists())
        self.assertIn("本轮不重复推送", (self.root / "rotate.log").read_text(encoding="utf-8"))

    def test_unknown_candidate_is_skipped_for_next_healthy_account(self):
        self.write_pool(["tok-a", "tok-b", "tok-c"])
        self.write_env()
        opener = Router({
            "tok-a": account("a", usd=0, credits=0, credit_usd=0, bonus_wallet_credits=0),
            "tok-b": [http_error(502), http_error(502)],
            "tok-c": account("c", usd=0.4, credits=4000),
        })
        runner = Runner()
        rotator = self.make(opener, runner, retries=2)
        code, _ = self.quiet_run(rotator)
        self.assertEqual(code, 0)
        self.assertEqual(self.read_json("tokens.json")["active"], 2)
        self.assertEqual(len(runner.up_calls), 1)
        self.assertEqual(opener.calls.count(API), 4)  # active a once, b twice, c once

    def test_simulated_exhaustion_uses_the_real_failover_path(self):
        self.write_pool(["tok-a", "tok-b"])
        self.write_env()
        opener = Router({
            "tok-a": account("a", usd=0.4, credits=4000),
            "tok-b": account("b", usd=0.4, credits=4000),
        })
        runner = Runner()
        rotator = self.make(opener, runner)
        code, _ = self.quiet_run(rotator, simulate_exhausted=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.read_json("tokens.json")["active"], 1)
        self.assertEqual(len(runner.up_calls), 1)


class FileAndSettingsTests(RotateFixture):
    def test_report_drains_queue_once(self):
        self.write_env()
        (self.root / "pending-notify.txt").write_text("first\nsecond\n", encoding="utf-8")
        rotator = self.make(Router())
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(rotator.report(), 0)
            self.assertEqual(rotator.report(), 0)
        self.assertEqual(output.getvalue(), "first\nsecond\n")
        self.assertFalse((self.root / "pending-notify.txt").exists())

    def test_report_skips_when_rotation_holds_lock(self):
        self.write_env()
        pending = self.root / "pending-notify.txt"
        pending.write_text("queued\n", encoding="utf-8")
        rotator = self.make(Router())
        with rotate.FileLock(self.root / ".rotate.lock"):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(rotator.report(), 0)
            self.assertEqual(output.getvalue(), "")
        self.assertEqual(pending.read_text(encoding="utf-8"), "queued\n")

    def test_atomic_write_is_private_on_posix(self):
        path = self.root / "secret.json"
        rotate.atomic_write(path, "{}\n", 0o600)
        self.assertEqual(path.read_text(encoding="utf-8"), "{}\n")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(list(self.root.glob(".*.tmp")), [])

    def test_render_env_requires_safe_token_and_preserves_other_lines(self):
        rendered = rotate.render_env_token("# cfg\nA=1\nFREEPI_TOKEN=old\nB=2\n", "new.jwt.value")
        self.assertEqual(rendered, "# cfg\nA=1\nFREEPI_TOKEN=new.jwt.value\nB=2\n")
        with self.assertRaises(rotate.RotateError):
            rotate.render_env_token("FREEPI_TOKEN=old\n", "bad\ntoken")

    def test_settings_read_dotenv_and_environment_override(self):
        env_file = self.root / ".env"
        env_file.write_text("PORT=8797\nFREEPI_BASE_URL=https://mirror.example/api/\n", encoding="utf-8")
        cfg = rotate.settings_from_env(root=self.root, env={})
        self.assertEqual(cfg.api_url, "https://mirror.example/api/me")
        self.assertEqual(cfg.health_url, "http://127.0.0.1:8797/health")
        cfg = rotate.settings_from_env(root=self.root, env={
            "PORT": "9999",
            "FREEPI_BASE_URL": "https://override.example",
            "FREEPI_COMPOSE_CMD": "docker compose --env-file custom.env",
            "FREEPI_PROBE_RETRIES": "5",
        })
        self.assertEqual(cfg.api_url, "https://override.example/me")
        self.assertEqual(cfg.health_url, "http://127.0.0.1:9999/health")
        self.assertEqual(cfg.compose_cmd, ["docker", "compose", "--env-file", "custom.env"])
        self.assertEqual(cfg.probe_retries, 5)

    def test_compose_autodetection_prefers_plugin_then_legacy_binary(self):
        settings = rotate.Settings(root=self.root, compose_cmd=None)
        runner = Runner(rc=lambda cmd: 0 if cmd[-1] == "version" else 0)
        rotator = rotate.Rotator(settings, runner=runner, which=lambda name: "/usr/bin/" + name)
        self.assertEqual(rotator._compose(), ["docker", "compose"])

        legacy_runner = Runner(rc=lambda cmd: 1 if cmd[:2] == ["docker", "compose"] else 0)
        rotator = rotate.Rotator(settings, runner=legacy_runner, which=lambda name: "/usr/bin/" + name)
        self.assertEqual(rotator._compose(), ["docker-compose"])

    def test_missing_compose_is_a_clean_failure_not_a_traceback(self):
        self.write_pool(["tok-a", "tok-b"])
        original_env = self.write_env()
        settings = rotate.Settings(root=self.root, api_url=API, health_url=HEALTH, compose_cmd=None, probe_retries=1)
        opener = Router({
            "tok-a": account("a", usd=0, credits=0, credit_usd=0, bonus_wallet_credits=0),
            "tok-b": account("b", usd=0.4, credits=4000),
        })
        rotator = rotate.Rotator(settings, opener=opener, which=lambda name: None)
        code, _ = self.quiet_run(rotator)
        self.assertEqual(code, 1)
        self.assertEqual((self.root / ".env").read_text(encoding="utf-8"), original_env)
        self.assertEqual(self.read_json("tokens.json")["active"], 0)
        self.assertIn("Docker Compose not found", (self.root / "pending-notify.txt").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
