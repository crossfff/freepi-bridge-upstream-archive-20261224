#!/usr/bin/env python3
"""Initialize FreePi runtime secrets for a fresh clone or preserve an existing install.

This helper writes only ignored runtime files: ``.env`` and ``tokens.json``.
It never prints token values. On a fresh clone, provide an official FreePi CLI
JWT interactively, through ``FREEPI_TOKEN``/``FREEPI_TOKEN_FILE``, or provide a
one-token-per-line / FreePi pool JSON file through ``FREEPI_TOKENS_FILE``.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import secrets
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

TOKEN_RE = re.compile(r"^[A-Za-z0-9_.~+/=-]{16,16384}$")
API_KEY_RE = re.compile(r"^[A-Za-z0-9_.~+/=-]{8,4096}$")
DEFAULT_BASE_URL = "https://api.freepi.ai"


class BootstrapError(RuntimeError):
    """Invalid or missing deployment input."""


def _read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        out[key.strip()] = value
    return out


def _replace_env(text: str, values: Mapping[str, str]) -> str:
    lines = text.splitlines()
    replaced = {key: False for key in values}
    out: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0] if "=" in line and not line.startswith("#") else ""
        if key in values:
            if not replaced[key]:
                out.append(f"{key}={values[key]}")
                replaced[key] = True
            # Collapse duplicate active assignments to one canonical line.
            continue
        out.append(line)
    for key, value in values.items():
        if not replaced[key]:
            out.append(f"{key}={value}")
    return "\n".join(out) + "\n"


def _atomic_write(path: Path, text: str, mode: int = 0o600) -> None:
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
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _validate_token(token: str, label: str = "token") -> str:
    token = token.strip()
    if not TOKEN_RE.fullmatch(token):
        raise BootstrapError(f"{label} is empty or has an invalid format")
    return token


def _read_first_line(path: Path, label: str) -> str:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise BootstrapError(f"cannot read {label}: {exc}") from exc
    for raw in text.splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            return line
    raise BootstrapError(f"{label} contains no usable value")


def _parse_pool(text: str, label: str) -> tuple[dict[str, Any], str]:
    """Return (pool_state, source_kind). Accept FreePi pool JSON or plain JWT lines."""
    stripped = text.strip()
    if not stripped:
        raise BootstrapError(f"{label} is empty")
    if stripped.startswith(("{", "[")):
        try:
            loaded = json.loads(stripped)
        except ValueError as exc:
            raise BootstrapError(f"{label} is not valid JSON") from exc
        if isinstance(loaded, dict):
            raw_tokens = loaded.get("tokens")
            active = loaded.get("active", 0)
            cooldown = loaded.get("cooldown", {})
        elif isinstance(loaded, list):
            raw_tokens, active, cooldown = loaded, 0, {}
        else:
            raise BootstrapError(f"{label} must be a token list or pool object")
        if not isinstance(raw_tokens, list) or not raw_tokens:
            raise BootstrapError(f"{label} needs a non-empty tokens array")
        tokens = [_validate_token(value, f"{label} token#{idx + 1}") if isinstance(value, str) else "" for idx, value in enumerate(raw_tokens)]
        if not all(tokens):
            raise BootstrapError(f"{label} contains non-string tokens")
        try:
            active_idx = int(active) % len(tokens)
        except (TypeError, ValueError) as exc:
            raise BootstrapError(f"{label} active must be an integer index") from exc
        if not isinstance(cooldown, dict):
            cooldown = {}
        return {"active": active_idx, "tokens": tokens, "cooldown": cooldown}, "pool"
    lines = [line.strip() for line in stripped.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    if not lines:
        raise BootstrapError(f"{label} contains no usable tokens")
    tokens = [_validate_token(line, f"{label} line#{idx + 1}") for idx, line in enumerate(lines)]
    return {"active": 0, "tokens": tokens, "cooldown": {}}, "plain"


def _load_existing_pool(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BootstrapError(f"existing {path.name} is unreadable/invalid; refusing to overwrite it") from exc
    if not isinstance(loaded, dict) or not isinstance(loaded.get("tokens"), list) or not loaded["tokens"]:
        raise BootstrapError(f"existing {path.name} has no usable tokens; refusing to overwrite it")
    if not all(isinstance(token, str) and TOKEN_RE.fullmatch(token) for token in loaded["tokens"]):
        raise BootstrapError(f"existing {path.name} contains an invalid token; refusing to overwrite it")
    try:
        loaded["active"] = int(loaded.get("active", 0)) % len(loaded["tokens"])
    except (TypeError, ValueError) as exc:
        raise BootstrapError(f"existing {path.name} has an invalid active index") from exc
    if not isinstance(loaded.get("cooldown", {}), dict):
        loaded["cooldown"] = {}
    return loaded


def bootstrap(
    root: Path,
    env: Mapping[str, str],
    *,
    interactive: bool | None = None,
    ask_secret: Callable[[str], str] = getpass.getpass,
) -> dict[str, Any]:
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    env_path = root / ".env"
    tokens_path = root / "tokens.json"
    existing_env_text = env_path.read_text(encoding="utf-8") if env_path.exists() else None
    existing_env = _read_env(env_path) if existing_env_text is not None else {}
    existing_pool = _load_existing_pool(tokens_path)

    pool = existing_pool
    pool_source: str | None = None
    explicit_env_token = (env.get("FREEPI_TOKEN") or "").strip()
    if explicit_env_token:
        explicit_env_token = _validate_token(explicit_env_token, "FREEPI_TOKEN")
    token_file = (env.get("FREEPI_TOKEN_FILE") or "").strip()
    tokens_file = (env.get("FREEPI_TOKENS_FILE") or "").strip()

    if pool is None and tokens_file:
        try:
            raw_pool = Path(tokens_file).read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise BootstrapError(f"cannot read FREEPI_TOKENS_FILE: {exc}") from exc
        pool, pool_source = _parse_pool(raw_pool, "FREEPI_TOKENS_FILE")

    env_token = existing_env.get("FREEPI_TOKEN", "").strip()
    if env_token:
        env_token = _validate_token(env_token, "existing .env FREEPI_TOKEN")
    token_origin = "existing .env" if env_token else ""

    if not env_token and pool is not None:
        env_token = pool["tokens"][pool["active"]]
        token_origin = "token pool active account"
    if not env_token and token_file:
        env_token = _validate_token(_read_first_line(Path(token_file), "FREEPI_TOKEN_FILE"), "FREEPI_TOKEN_FILE")
        token_origin = "FREEPI_TOKEN_FILE"
    if not env_token and explicit_env_token:
        env_token = explicit_env_token
        token_origin = "FREEPI_TOKEN"
    if not env_token:
        can_prompt = sys.stdin.isatty() if interactive is None else interactive
        if not can_prompt:
            raise BootstrapError(
                "no FreePi JWT configured. Re-run interactively, or provide "
                "FREEPI_TOKEN_FILE / FREEPI_TOKENS_FILE / FREEPI_TOKEN"
            )
        try:
            env_token = _validate_token(ask_secret("FreePi JWT (hidden, not echoed): "), "interactive JWT")
        except (EOFError, KeyboardInterrupt) as exc:
            raise BootstrapError("JWT prompt was cancelled") from exc
        token_origin = "interactive input"

    if pool is None:
        pool = {"active": 0, "tokens": [env_token], "cooldown": {}}
        pool_source = "single token"
    elif pool_source in ("pool", "plain") and explicit_env_token and explicit_env_token != pool["tokens"][pool["active"]]:
        raise BootstrapError("FREEPI_TOKEN differs from the active token in FREEPI_TOKENS_FILE; provide only one source")

    existing_key = existing_env.get("BRIDGE_API_KEY", "").strip()
    generated_key = False
    if existing_key:
        if not API_KEY_RE.fullmatch(existing_key):
            raise BootstrapError("existing .env BRIDGE_API_KEY has an invalid format")
        bridge_key = existing_key
        key_origin = "existing .env"
    else:
        supplied_key = (env.get("BRIDGE_API_KEY") or "").strip()
        key_file = (env.get("BRIDGE_API_KEY_FILE") or "").strip()
        if not supplied_key and key_file:
            supplied_key = _read_first_line(Path(key_file), "BRIDGE_API_KEY_FILE").strip()
        if supplied_key:
            if not API_KEY_RE.fullmatch(supplied_key):
                raise BootstrapError("BRIDGE_API_KEY must be at least 8 URL-safe characters")
            bridge_key = supplied_key
            key_origin = "supplied"
        else:
            bridge_key = secrets.token_urlsafe(32)
            generated_key = True
            key_origin = "generated"

    if existing_env_text is None:
        template = root / ".env.example"
        base_text = template.read_text(encoding="utf-8") if template.exists() else ""
        if not base_text:
            base_text = (
                "# FreePi bridge runtime configuration (mode 0600)\n"
                f"FREEPI_BASE_URL={DEFAULT_BASE_URL}\nPORT=8787\n"
                "FREEPI_AUTO_AD=1\nFREEPI_AD_REFRESH_SECS=600\nFREEPI_AUTO_UPDATE=off\n"
            )
        updates = {"FREEPI_TOKEN": env_token, "BRIDGE_API_KEY": bridge_key}
        if not _read_env_text(base_text).get("PORT"):
            updates["PORT"] = "8787"
        env_text = _replace_env(base_text, updates)
        env_state = "created"
    else:
        updates = {}
        if not existing_env.get("FREEPI_TOKEN", "").strip():
            updates["FREEPI_TOKEN"] = env_token
        if not existing_key:
            updates["BRIDGE_API_KEY"] = bridge_key
        if not existing_env.get("PORT", "").strip():
            updates["PORT"] = "8787"
        if updates:
            env_text = _replace_env(existing_env_text, updates)
            env_state = "updated missing fields"
        else:
            env_text = existing_env_text
            env_state = "preserved"

    if env_text != existing_env_text or existing_env_text is None:
        _atomic_write(env_path, env_text, 0o600)
    else:
        os.chmod(env_path, 0o600)

    tokens_state = "preserved"
    if existing_pool is None:
        _atomic_write(tokens_path, json.dumps(pool, ensure_ascii=False, indent=1) + "\n", 0o600)
        tokens_state = "created"
    else:
        os.chmod(tokens_path, 0o600)

    return {
        "env_state": env_state,
        "tokens_state": tokens_state,
        "tokens_count": len(pool["tokens"]),
        "active": int(pool["active"]) + 1,
        "token_origin": token_origin,
        "key_origin": key_origin,
        "generated_key": generated_key,
        "env_path": env_path,
        "tokens_path": tokens_path,
    }


def _read_env_text(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = value.strip().strip("'\"")
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Initialize FreePi .env and tokens.json without echoing secrets")
    parser.add_argument("--root", type=Path, default=Path("/opt/freepi-bridge"))
    args = parser.parse_args(argv)
    try:
        result = bootstrap(args.root, os.environ)
    except (BootstrapError, OSError) as exc:
        print(f"[bootstrap] ERROR: {exc}", file=sys.stderr)
        return 1
    print(
        f"[bootstrap] .env {result['env_state']}; BRIDGE_API_KEY {result['key_origin']}; "
        f"JWT from {result['token_origin']}"
    )
    print(f"[bootstrap] tokens.json {result['tokens_state']}: {result['tokens_count']} token(s), active #{result['active']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
