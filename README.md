<div align="center">

# freepi-bridge

**An OpenAI-compatible HTTP API for a FreePi account.**<br>
A single Rust binary, no runtime and no extra services.

![version](https://img.shields.io/badge/version-0.2.6-blue)
![msrv](https://img.shields.io/badge/msrv-1.89%2B-orange)
![license](https://img.shields.io/badge/license-GPL--3.0--only-blue)
[![downloads](https://img.shields.io/github/downloads/ihsan-ramadhan/freepi-bridge/total?label=downloads)](https://github.com/ihsan-ramadhan/freepi-bridge/releases)

</div>

## Debian 12 / Linux one-command deploy from this fork

This repository can be cloned directly onto a Debian 12 host and installed with one command.
Runtime secrets stay on the server: they are prompted for hidden or supplied through files,
written with mode `0600`, and ignored by Git.

```bash
sudo apt-get update && sudo apt-get install -y git
sudo git clone https://github.com/crossfff/freepi-bridge.git /opt/freepi-bridge
cd /opt/freepi-bridge
sudo bash deploy/debian12/install.sh
```

If Docker is not installed yet, run `sudo bash deploy/debian12/install-docker.sh` first.
On a fresh clone the installer prompts for a FreePi CLI JWT (input hidden), generates a random
`BRIDGE_API_KEY` when needed, creates the private multi-account pool, builds the container,
waits for health and enables a systemd timer. No credentials are printed or committed.

Then point any OpenAI-compatible client at the **local bridge**, not directly at FreePi:

- Base URL: `http://127.0.0.1:8787/v1` (or the `PORT` in `/opt/freepi-bridge/.env`)
- API key: the generated `BRIDGE_API_KEY` in `/opt/freepi-bridge/.env`
- Model: `particle`, `deepseek-v4.1-flash`, or any id returned by the local `/v1/models`

```bash
sudo sed -n 's/^BRIDGE_API_KEY=//p' /opt/freepi-bridge/.env   # reveal only on your own terminal
```

See [DEPLOY_DEBIAN12.md](DEPLOY_DEBIAN12.md) for unattended token provisioning, multi-account
rotation, verification, updates, rollback and troubleshooting. The upstream binary documentation follows.

Language: English | [Indonesia](README.id.md)

FreePi's API only accepts its own client and needs an ad impression before free
completions work. The bridge handles both and forwards requests to
`api.freepi.ai`, so any OpenAI-compatible app (opencode, pi, omp, 9router, etc) can use your FreePi account.

FreePi is a separate account. Sign-up is a GitHub login, and the bridge spends
that account's quota instead of creating one, so [Token](#token) has to happen
once on some machine.

## Quick start

1. **Install** (see [Install](#install))
2. **Sign in to FreePi once**: `npx free-pi-cli@latest` (needs Node.js 22.15+).
   Sign in with GitHub and quit. The token is saved and reused. No Node.js here?
   Use [Docker](#docker), or run the CLI once on another machine and copy
   `~/.free-pi/agent/credentials.json` over.
3. **Start the bridge**:
   ```sh
   freepi-bridge start --bg
   freepi-bridge doctor     # should report everything OK
   ```
4. **Point your app at it**:
   - Base URL: `http://127.0.0.1:8787/v1`
   - API key: your `BRIDGE_API_KEY` if you set one, otherwise any placeholder
   - Model: any id from `freepi-bridge models`, or from
     [freepi.ai/models](https://freepi.ai/models) which also shows quotas

Test it:

```sh
curl http://127.0.0.1:8787/v1/chat/completions \
  -H 'content-type: application/json' \
  -d '{"model":"particle","messages":[{"role":"user","content":"hi"}]}'
```

> **Windows PowerShell 5.1:** `curl` is an alias for `Invoke-WebRequest`.
> Use `curl.exe`, or:
> ```powershell
> Invoke-RestMethod http://127.0.0.1:8787/v1/chat/completions -Method Post `
>   -ContentType 'application/json' `
>   -Body '{"model":"particle","messages":[{"role":"user","content":"hi"}]}'
> ```

## Install

Linux, macOS, or WSL2:

```sh
curl -fsSL https://raw.githubusercontent.com/ihsan-ramadhan/freepi-bridge/main/install.sh | sh
```

Windows 10 or newer, in PowerShell 5.1 or later:

```powershell
irm https://raw.githubusercontent.com/ihsan-ramadhan/freepi-bridge/main/install.ps1 | iex
```

From source, with a Rust toolchain:

```sh
cargo install --path .
```

Container: see [Docker](#docker).

| Installed with | Lands in |
| --- | --- |
| `install.sh` | `~/.local/bin` |
| `install.ps1` | `%LOCALAPPDATA%\Programs\freepi-bridge`, added to your PATH |
| `cargo install --path .` | `~/.cargo/bin` |

Supported: Linux x86_64/aarch64, macOS 11+ (Intel and Apple Silicon), Windows
x86_64 (arm64 runs the x64 build under emulation). No Rust toolchain needed for
the installers. Restart your terminal after installing so the new PATH applies.

Installer options: `--version v0.2.1` (pin a release), `--system` (install to
`/usr/local/bin`), `PREFIX=/opt/x`, `--from-source`. PowerShell: `-Version`,
`-Prefix`, `-FromSource`, `-NoPath`. Piping into `iex` leaves no room for
arguments, so set `$env:FREEPI_BRIDGE_VERSION`, `$env:FREEPI_BRIDGE_PREFIX` and
friends instead.

## Token

The bridge spends your FreePi account, so it needs your JWT, looked up in this order:

1. `FREEPI_TOKEN` environment variable
2. `~/.free-pi/agent/credentials.json` (written by `npx free-pi-cli@latest`)
3. a `Bearer` JWT sent by the client (only when `BRIDGE_API_KEY` is unset)

On a machine without Node or a browser (container, CI, server), sign in on
another machine and pass the token: `FREEPI_TOKEN=eyJ... freepi-bridge start --bg`.
If the token expires, run `npx free-pi-cli@latest` again.

## Ads

Free completions return `403 ads_required` until the account reports an ad
impression. By default the bridge reports one automatically every 10 minutes
(`FREEPI_AUTO_AD=on`), so it works on headless hosts. This claims ads nobody saw
and can get the account reviewed.

If you can keep a browser open, set `FREEPI_AUTO_AD=off` and open the page printed
by `freepi-bridge ads`. Buying credits on the account also removes the requirement.

Hitting `403 ads_required` while a browser is open usually means the page was not
counted: hidden tabs and minimized windows never report an impression. Keep
`/ads` visible, then confirm a report landed:

```sh
freepi-bridge logs | grep 'ad impression'
```

## Commands

| Command | Does |
| --- | --- |
| `start [--bg] [--port N] [--bind H] [--insecure]` | run in the foreground, or detached with `--bg` |
| `stop`, `restart` | control the daemon |
| `status`, `logs [-f]` | inspect it |
| `models` | list available models |
| `usage` | today's credits, lane and token spend |
| `reset [--yes]` | free a session slot held by a crashed client |
| `doctor` | check token, upstream, bridge, bind, update; reports autostart only when the unit is installed but not running |
| `token`, `ads` | print the JWT in use / the ad page URL |
| `config [--init] [--set KEY=VALUE]` | show, create, or change one setting in `config.env`; `--set` validates the value and rewrites only that line |
| `autostart [--enable \| --disable] [--json]` | run at login and after reboot (systemd user unit, LaunchAgent, or Scheduled Task) |
| `update [--check] [--tag TAG]` | install the latest (or a pinned) release |

Exit code is `0` on success, `1` on error. Add `--json` to `status`, `models`,
`usage` and `doctor` for scripts.

## Configuration

Set variables in the environment or in `~/.freepi-bridge/config.env`
(`KEY=VALUE`, one per line). The environment wins. Run `freepi-bridge restart`
after editing.

| Variable | Default | Effect |
| --- | --- | --- |
| `FREEPI_TOKEN` | unset | account JWT |
| `BRIDGE_API_KEY` | unset | key clients must send; also protects `/ads` |
| `HOST`, `PORT` | `127.0.0.1`, `8787` | listen address |
| `FREEPI_AUTO_AD` | `on` | auto-report ads; `off` to disable |
| `FREEPI_AD_REFRESH_SECS` | `600` | seconds between reports (min 30) |
| `FREEPI_MAX_INFLIGHT` | `1` | completions sent upstream at once; `0` removes the gate |
| `FREEPI_QUEUE_WAIT_SECS` | `30` | how long a second request waits for the slot before answering `429` |
| `FREEPI_AUTO_UPDATE` | `on` | `on` installs a newer release and restarts the daemon, `off` never checks, `notify` only prints. At runtime an unrecognised value only notifies; `config --set` rejects typos instead. Most commands (not `--health`, `--token`, `--version`, `help`, `update`) check GitHub at most once a minute (ETag + 60 s cache); read-only commands (`status`, `models`, `usage`, `ads`, `token`, `config`, `logs`, `autostart`, `stop`, `doctor`) only notify. All three autostart backends set `FREEPI_BRIDGE_NO_AUTO_UPDATE=1` so the daemon never replaces itself mid-flight |
| `FREEPI_BRIDGE_DIR` | `~/.freepi-bridge` | state and log directory |

Every boolean setting (`FREEPI_AUTO_AD`, `FREEPI_BRIDGE_INSECURE`, `FREEPI_AUTO_UPDATE`)
speaks the same words: `on`/`off`, plus `true`/`false`, `yes`/`no` and `1`/`0` for
compatibility. `config --set` rejects anything else; at runtime an unrecognised
value turns the feature off, except auto-update, which falls back to notify only.
| `FREEPI_CREDENTIALS` | `~/.free-pi/agent/credentials.json` | token file the bridge reads |
| `FREEPI_BASE_URL` | `https://api.freepi.ai` | upstream API base; point it at a mirror or a test server |
| `FREEPI_BRIDGE_DOWNLOAD_BASE` | unset | mirror for release downloads in `update` |
| `FREEPI_BRIDGE_INSECURE` | unset | `on` equals `--insecure` |
| `FREEPI_BRIDGE_NO_AUTO_UPDATE` | unset | any value disables self-update entirely; set by the autostart units |
| `TZ` | `UTC` | timezone sent with ad requests |

FreePi serves one completion per account at a time. The bridge therefore holds a
slot and lets a second request wait for it instead of failing straight away, up to
`FREEPI_QUEUE_WAIT_SECS`. A request that gives up waiting answers `429` with
`Retry-After`. Set `FREEPI_QUEUE_WAIT_SECS=0` to fail fast, or
`FREEPI_MAX_INFLIGHT=0` to send every request upstream unchanged.

Binding to a non-loopback address (`--bind 0.0.0.0`) requires `BRIDGE_API_KEY`
unless you pass `--insecure`.

## Docker

```sh
docker build -t freepi-bridge .
docker run -d --name freepi-bridge -p 8787:7860 \
  -e FREEPI_TOKEN=... -e BRIDGE_API_KEY=... freepi-bridge
```

Or: `cp .env.example .env`, fill in both values, then
`docker compose up -d --build`. The container runs as non-root on port 7860 and
has a `/health` check. Mount `/home/bridge/.freepi-bridge` to keep state across
rebuilds.

`-e BRIDGE_API_KEY=...` is not optional here: the image binds `0.0.0.0:7860`, and
the bridge exits on a non-loopback bind without a key. The port map is `8787:7860`
because 8787 is the bridge default outside the container.

## Update and uninstall

Self-update is on by default: every command checks for a newer release and
installs it. Turn it off with `FREEPI_AUTO_UPDATE=off`, or ask for notices only
with `notify`. Autostart units opt out so the daemon is not replaced under a
running process.

```sh
freepi-bridge update         # latest release; --check to only look
freepi-bridge autostart --enable   # at login and after reboot
```

`update` verifies the release SHA-256 and refuses a release that publishes none.

| | Linux / macOS | Windows |
| --- | --- | --- |
| Uninstall | `freepi-bridge stop`<br>`rm ~/.local/bin/freepi-bridge`<br>`rm -rf ~/.freepi-bridge` | `.\install.ps1 -Uninstall` (add `-KeepState` to keep logs/config) |

Installed with `--system` or `PREFIX`? Delete the binary from there instead.
`~/.free-pi` belongs to the official FreePi CLI and is never touched.

## Troubleshooting

| Problem | Fix |
| --- | --- |
| `freepi-bridge: command not found` | restart the terminal; check `~/.local/bin` is in PATH |
| `401` | no token found: run `freepi-bridge token`, if empty see [Token](#token) |
| `403 ads_required` | see [Ads](#ads); `FREEPI_AUTO_AD=on` clears it without a browser |
| `403` with a browser open | the page was not counted; keep `/ads` visible and check `freepi-bridge logs \| grep 'ad impression'` |
| `409 concurrent_session` | the account already holds its four CLI session slots; the bridge calls `/session/reset` and retries once. A retry that still fails means another machine holds the slot, so run `freepi-bridge reset` once the other client is closed |
| `409 model_at_capacity` | that model is busy upstream. The bridge reports an ad, retries it once, then retries on the server's `default_model` and renames the reply back to the model you asked for, so the call still succeeds |
| `429 concurrent` | the account serves one request at a time and the bridge waited `FREEPI_QUEUE_WAIT_SECS` without getting the slot; another client keeps holding it, so raise the wait or give the second agent its own account |
| `429 hourly_ceiling` | hourly cap reached, wait for the reset. Ads cannot be skipped, and the cap is per account |
| `429 premium_allowance` | premium quota spent; switch to a model that reports `"free": true` in `freepi-bridge models --json`, since an id ending in `-flash` does not make a model free |
| `image_input_not_allowed` | the request carried an image part and the free path takes text only. Send text, or drop the image from the model's `input` capabilities in the client config |
| `reward_required` | that model is reward-only; pick another one from `freepi-bridge models --json` |
| `context_ceiling` | the conversation is past the model's context limit; compact the session or start a new one |
| `daily_cap`, `rolling_cap`, `global_cap` | free credits or the shared daily budget is spent; wait for the refill or retry after `Retry-After` |
| `upgrade_required` | upstream raised its minimum client version; the bridge follows `/client-version`, so restart it (`freepi-bridge restart`) and retry |
| `413` request too large | the bridge rejects bodies over 16 MB before sending; downscale or remove images from the context |
| `502 upstream_error` (overloaded) | the free model is busy upstream; the bridge retries once automatically, and a second failure passes through, so wait a minute and retry from the client |
| anything else | `freepi-bridge doctor`, then `freepi-bridge logs` |

## Endpoints

`GET /v1/models` · `POST /v1/chat/completions` (SSE streaming) ·
`GET /ads` · `GET /health`

## Development

```sh
cargo test
cargo build --release
```

MSRV is Rust 1.89. CI runs on stable and 1.89.

## License

GPL-3.0-only. See [LICENSE](LICENSE).

## Fork additions for Linux operations

The Rust bridge remains version `v0.2.6`, with a focused HTTP 426 compatibility
retry added to `src/bridge.rs` (it refreshes the client version and retries once).
This fork also adds an external multi-account JWT failover supervisor and
self-contained Debian 12 deployment files.

- `rotate_freepi.py`: Python 3.11+ standard-library supervisor. Uses
  `remaining_usd_today` as the quota authority (bonus credits stay spendable even
  when the daily credits counter reads zero), retries transient upstream errors,
  recreates only through `docker compose` with return-code checks, and commits
  the pool only after local health verification. Failed recreates roll back to
  the previous `.env`/container; state writes are atomic and serialized by a lock.
- `deploy/debian12/install.sh`: clone-time initializer plus installer. Existing
  `.env`, `tokens.json`, `data/`, notifications and logs are preserved on upgrade.
- `deploy/debian12/bootstrap_runtime.py`: creates mode-`0600` `.env` and
  `tokens.json` without echoing secrets. Supports hidden prompt, single-token
  file, multi-token pool JSON, or environment variables for automation.
- `deploy/debian12/systemd/`: real split `freepi-rotate.service` and `.timer`.
- `Dockerfile` / `docker-compose.yml`: bookworm build/runtime, noninteractive
  tzdata install, bounded container logs, and in-container auto-update disabled.

Tests do not use real credentials or the network:

```sh
python3 -m unittest discover -s tests -p 'test_*.py' -v
bash -n deploy/debian12/install.sh deploy/debian12/install-docker.sh
```

### HTTP 426 `upgrade_required` / unofficial-client rejection

FreePi's upstream checks the `x-client-version` header on inference calls. A tool
that calls `https://api.freepi.ai/v1/chat/completions` directly without the CLI's
compatibility headers receives HTTP 426 (`upgrade_required`) with an
"unofficial Freepi client" message. The upstream bridge already reads the live
latest version from `/client-version` (fallback `0.6.28`) and adds
`x-client-version`, `x-session-id`, and `x-turn-id` when it calls upstream; tested
`v0.2.6` completed both non-streaming and streaming requests. This fork also
refreshes `/client-version` and retries the same completion once when upstream
returns 426 `upgrade_required`, covering a stale 60-second version cache; the
behavior has a dedicated Rust regression test.

If you encounter 426:

1. Point the client at the local bridge (`http://127.0.0.1:<PORT>/v1`) with
   `BRIDGE_API_KEY`; do not send the FreePi JWT or raw upstream URL from your tool.
2. Confirm `curl -fsS http://127.0.0.1:<PORT>/health`. The patched bridge retries
   once after refreshing its cached client version; if 426 persists, restart the
   container, update/rebuild it, and ensure the system clock is correct.
3. For a direct non-bridge integration, use the official API-key path described
   by the upstream error: obtain a key in the FreePi dashboard and use
   `https://inference.freepi.ai/api/v1`. That key is different from the CLI JWT
   consumed by this bridge.
