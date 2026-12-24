#!/usr/bin/env python3
"""Tests for clone-time runtime bootstrap (no real credentials or network)."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "deploy" / "debian12" / "bootstrap_runtime.py"
SPEC = importlib.util.spec_from_file_location("bootstrap_runtime", MODULE_PATH)
assert SPEC and SPEC.loader
bootstrap_mod = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = bootstrap_mod
SPEC.loader.exec_module(bootstrap_mod)

TOKEN = "test-jwt-one-AAAAAAAAAAAAAAAA"
TOKEN2 = "test-jwt-two-BBBBBBBBBBBBBBBB"
TOKEN3 = "test-jwt-three-CCCCCCCCCCCCCCCC"
CLIENT_KEY = "test-client-key-0123456789abcdef"
OTHER_KEY = "another-client-key-fedcba9876543210"


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="freepi-bootstrap-test-")
        self.root = Path(self._tmp.name)
        (self.root / ".env.example").write_text(
            "# template\nFREEPI_TOKEN=\nBRIDGE_API_KEY=\nPORT=8787\n"
            "FREEPI_BASE_URL=https://api.freepi.ai\nFREEPI_AUTO_AD=1\n"
            "FREEPI_AUTO_UPDATE=off\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def run_bootstrap(self, env, **kwargs):
        return bootstrap_mod.bootstrap(self.root, env, **kwargs)

    def test_fresh_single_token_creates_private_runtime_files(self):
        result = self.run_bootstrap({"FREEPI_TOKEN": TOKEN, "BRIDGE_API_KEY": CLIENT_KEY})
        self.assertEqual(result["env_state"], "created")
        self.assertEqual(result["tokens_state"], "created")
        self.assertEqual(result["token_origin"], "FREEPI_TOKEN")
        self.assertEqual(result["key_origin"], "supplied")
        self.assertEqual(result["tokens_count"], 1)
        env = bootstrap_mod._read_env(self.root / ".env")
        self.assertEqual(env["FREEPI_TOKEN"], TOKEN)
        self.assertEqual(env["BRIDGE_API_KEY"], CLIENT_KEY)
        self.assertEqual(env["FREEPI_AUTO_UPDATE"], "off")
        pool = json.loads((self.root / "tokens.json").read_text(encoding="utf-8"))
        self.assertEqual(pool, {"active": 0, "tokens": [TOKEN], "cooldown": {}})
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE((self.root / ".env").stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE((self.root / "tokens.json").stat().st_mode), 0o600)

    def test_missing_api_key_is_generated_strong_and_not_printed(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = bootstrap_mod.bootstrap(self.root, {"FREEPI_TOKEN": TOKEN}, interactive=False)
        key = bootstrap_mod._read_env(self.root / ".env")["BRIDGE_API_KEY"]
        self.assertTrue(result["generated_key"])
        self.assertGreaterEqual(len(key), 32)
        self.assertRegex(key, bootstrap_mod.API_KEY_RE)
        self.assertNotIn(key, output.getvalue())
        self.assertNotIn(TOKEN, output.getvalue())

    def test_noninteractive_without_any_jwt_fails_without_writing(self):
        with self.assertRaisesRegex(bootstrap_mod.BootstrapError, "no FreePi JWT"):
            self.run_bootstrap({}, interactive=False)
        self.assertFalse((self.root / ".env").exists())
        self.assertFalse((self.root / "tokens.json").exists())

    def test_interactive_input_uses_hidden_prompt_callable(self):
        prompts = []

        def fake_secret(prompt):
            prompts.append(prompt)
            return TOKEN2

        result = self.run_bootstrap({}, interactive=True, ask_secret=fake_secret)
        self.assertEqual(len(prompts), 1)
        self.assertEqual(result["token_origin"], "interactive input")
        self.assertEqual(bootstrap_mod._read_env(self.root / ".env")["FREEPI_TOKEN"], TOKEN2)

    def test_token_file_and_plain_pool_file(self):
        token_file = self.root / "one.jwt"
        token_file.write_text(TOKEN + "\n", encoding="utf-8")
        result = self.run_bootstrap({"FREEPI_TOKEN_FILE": str(token_file)}, interactive=False)
        self.assertEqual(result["token_origin"], "FREEPI_TOKEN_FILE")
        self.assertEqual(result["tokens_count"], 1)

        with tempfile.TemporaryDirectory() as other:
            other_root = Path(other)
            (other_root / ".env.example").write_text("PORT=8787\n", encoding="utf-8")
            pool_file = other_root / "tokens.txt"
            pool_file.write_text("# pool\n" + TOKEN + "\n" + TOKEN2 + "\n" + TOKEN3 + "\n", encoding="utf-8")
            result = bootstrap_mod.bootstrap(other_root, {"FREEPI_TOKENS_FILE": str(pool_file)}, interactive=False)
            self.assertEqual(result["tokens_count"], 3)
            self.assertEqual(result["token_origin"], "token pool active account")
            self.assertEqual(bootstrap_mod._read_env(other_root / ".env")["FREEPI_TOKEN"], TOKEN)
            pool = json.loads((other_root / "tokens.json").read_text(encoding="utf-8"))
            self.assertEqual(pool["tokens"], [TOKEN, TOKEN2, TOKEN3])

    def test_existing_pool_json_keeps_active_and_cooldown(self):
        source = self.root / "source-pool.json"
        source.write_text(json.dumps({"active": 1, "tokens": [TOKEN, TOKEN2, TOKEN3], "cooldown": {"0": 123456}}), encoding="utf-8")
        result = self.run_bootstrap({"FREEPI_TOKENS_FILE": str(source), "BRIDGE_API_KEY": CLIENT_KEY}, interactive=False)
        self.assertEqual(result["active"], 2)
        self.assertEqual(bootstrap_mod._read_env(self.root / ".env")["FREEPI_TOKEN"], TOKEN2)
        pool = json.loads((self.root / "tokens.json").read_text(encoding="utf-8"))
        self.assertEqual(pool["active"], 1)
        self.assertEqual(pool["cooldown"], {"0": 123456})

    def test_rerun_preserves_existing_secrets_and_runtime_files(self):
        self.run_bootstrap({"FREEPI_TOKEN": TOKEN, "BRIDGE_API_KEY": CLIENT_KEY}, interactive=False)
        env_before = (self.root / ".env").read_bytes()
        tokens_before = (self.root / "tokens.json").read_bytes()
        result = self.run_bootstrap({"FREEPI_TOKEN": TOKEN2, "BRIDGE_API_KEY": OTHER_KEY}, interactive=False)
        self.assertEqual(result["env_state"], "preserved")
        self.assertEqual(result["tokens_state"], "preserved")
        self.assertEqual((self.root / ".env").read_bytes(), env_before)
        self.assertEqual((self.root / "tokens.json").read_bytes(), tokens_before)

    def test_existing_pool_only_selects_active_token_for_new_env(self):
        (self.root / "tokens.json").write_text(json.dumps({"tokens": [TOKEN, TOKEN2], "active": 1}), encoding="utf-8")
        result = self.run_bootstrap({}, interactive=False)
        self.assertEqual(bootstrap_mod._read_env(self.root / ".env")["FREEPI_TOKEN"], TOKEN2)
        self.assertEqual(result["tokens_state"], "preserved")

    def test_existing_env_only_creates_matching_single_token_pool(self):
        (self.root / ".env").write_text(f"FREEPI_TOKEN={TOKEN}\nBRIDGE_API_KEY={CLIENT_KEY}\nPORT=8797\n", encoding="utf-8")
        result = self.run_bootstrap({}, interactive=False)
        self.assertEqual(result["tokens_state"], "created")
        self.assertEqual(result["env_state"], "preserved")
        pool = json.loads((self.root / "tokens.json").read_text(encoding="utf-8"))
        self.assertEqual(pool["tokens"], [TOKEN])

    def test_invalid_inputs_fail_before_creating_files(self):
        cases = [
            ({"FREEPI_TOKEN": "short"}, "invalid format"),
            ({"FREEPI_TOKEN": TOKEN, "BRIDGE_API_KEY": "bad key"}, "BRIDGE_API_KEY"),
            ({"FREEPI_TOKENS_FILE": str(self.root / "missing")}, "cannot read"),
        ]
        for env, pattern in cases:
            with self.subTest(pattern=pattern):
                with self.assertRaisesRegex(bootstrap_mod.BootstrapError, pattern):
                    self.run_bootstrap(env, interactive=False)
                self.assertFalse((self.root / ".env").exists())
                self.assertFalse((self.root / "tokens.json").exists())

    def test_conflicting_explicit_token_and_pool_fail_without_leaking_token(self):
        pool_file = self.root / "pool.json"
        pool_file.write_text(json.dumps({"active": 0, "tokens": [TOKEN, TOKEN2]}), encoding="utf-8")
        with self.assertRaises(bootstrap_mod.BootstrapError) as caught:
            self.run_bootstrap({"FREEPI_TOKENS_FILE": str(pool_file), "FREEPI_TOKEN": TOKEN2}, interactive=False)
        self.assertIn("differs", str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))

    def test_invalid_existing_tokens_file_is_not_overwritten(self):
        original = '{"tokens": ["broken"]}'
        (self.root / "tokens.json").write_text(original, encoding="utf-8")
        with self.assertRaisesRegex(bootstrap_mod.BootstrapError, "refusing to overwrite"):
            self.run_bootstrap({"FREEPI_TOKEN": TOKEN}, interactive=False)
        self.assertEqual((self.root / "tokens.json").read_text(encoding="utf-8"), original)

    def test_main_reports_summary_without_secret_values(self):
        old_env = os.environ.copy()
        try:
            os.environ.clear()
            os.environ.update({"FREEPI_TOKEN": TOKEN, "BRIDGE_API_KEY": CLIENT_KEY})
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = bootstrap_mod.main(["--root", str(self.root)])
        finally:
            os.environ.clear()
            os.environ.update(old_env)
        self.assertEqual(code, 0)
        self.assertIn("tokens.json created: 1 token(s), active #1", output.getvalue())
        self.assertNotIn(TOKEN, output.getvalue())
        self.assertNotIn(CLIENT_KEY, output.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
