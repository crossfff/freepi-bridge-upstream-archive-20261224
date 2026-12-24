# FreePi bridge — Debian 12 / Linux 部署手册

仓库：<https://github.com/crossfff/freepi-bridge>

目标：Debian 12 bookworm（amd64/arm64）；其他带 systemd 与 Docker Compose v2 的现代 Linux 也可用。

固定安装目录：`/opt/freepi-bridge`。宿主机只需要 Git、Python 3.11+、Docker Engine 与 Compose v2；Rust 编译在 Docker 多阶段构建内完成。

## 1. 直接拉取部署

```bash
sudo apt-get update && sudo apt-get install -y git
sudo git clone https://github.com/crossfff/freepi-bridge.git /opt/freepi-bridge
cd /opt/freepi-bridge
sudo bash deploy/debian12/install.sh
```

全新机器若还没有 Docker / Compose v2，先运行仓库自带助手：

```bash
cd /opt/freepi-bridge
sudo bash deploy/debian12/install-docker.sh
```

该助手只面向 Debian 12，使用 Docker 官方 apt 仓库安装 `docker-ce`、`docker-ce-cli`、`containerd.io`、`docker-buildx-plugin`、`docker-compose-plugin`，并启用 `docker.service`。已有 Docker 可跳过。

### 首次安装会发生什么

1. 校验 root、Python ≥3.11、Docker daemon、Compose v2、systemd。
2. 从当前 checkout 初始化 `/opt/freepi-bridge`（若已直接 clone 到该路径则原地使用）。
3. 执行 `deploy/debian12/bootstrap_runtime.py`：
   - 没有 `.env` 时从 `.env.example` 创建，默认 `PORT=8787`；
   - 没有 FreePi CLI JWT 时，在交互终端里隐藏输入并提示 `FreePi JWT (not echoed)`；
   - 未提供 `BRIDGE_API_KEY` 时用加密随机数生成 43 字符 URL-safe key；
   - 没有 `tokens.json` 时创建单账号池 `{"active":0,"tokens":[...],"cooldown":{}}`；
   - `.env`、`tokens.json` 均以 `0600` 原子写入，终端不打印任何密钥值。
4. 创建 `data/`，属主设为镜像内 UID/GID `1001:1001`，权限 `0700`。
5. 运行 Python 语法检查和仓库内单元测试（不访问上游）。
6. `docker compose up -d --build`，轮询 `http://127.0.0.1:${PORT}/health`。
7. 安装并启用 `freepi-rotate.timer`（开机后 2 分钟首次、之后每 10 分钟）。
8. 已有 `.env`、`tokens.json`、`data/`、通知状态和日志在重跑安装器时保留，不覆盖生产凭据。

### 自动化 / 多账号初始化

JWT 必须来自一次正常的官方 CLI 登录（`npx free-pi-cli@latest`），不要提交到 Git。可用方式：

```bash
# 单 JWT + 自备客户端 key，文件权限应为 0600
sudo env FREEPI_TOKEN_FILE=/root/freepi.jwt BRIDGE_API_KEY_FILE=/root/freepi-client.key \
  bash /opt/freepi-bridge/deploy/debian12/install.sh

# 多账号：JSON 池（tokens/active/cooldown，同 rotate_freepi.py 的 tokens.json）
# 或纯文本每行一个 JWT。只提供 FREEPI_TOKENS_FILE 时会自动取 active 对应的 JWT 写入 .env。
sudo env FREEPI_TOKENS_FILE=/root/freepi-pool.json \
  bash /opt/freepi-bridge/deploy/debian12/install.sh
```

也可直接调用初始化器：

```bash
sudo python3 /opt/freepi-bridge/deploy/debian12/bootstrap_runtime.py --root /opt/freepi-bridge
```

优先级：已经存在的非空 `.env`/`tokens.json` 永远保留；只有缺失或对应字段为空才补齐。已有池但缺 `.env` 时取池中 active JWT；已有 `.env` 但缺池时建立单账号池。`FREEPI_TOKEN` 与 `FREEPI_TOKENS_FILE` 同时提供但值不一致会直接报错，避免写错 active。

## 2. 配置你的客户端

```bash
# 只在需要配置客户端时于自己的终端查看；不要把输出写入公开日志
sudo sed -n 's/^BRIDGE_API_KEY=//p' /opt/freepi-bridge/.env
```

- Base URL：`http://127.0.0.1:8787/v1`；若 `.env` 写了别的 `PORT`（旧归档常见 `8797`），使用该端口。
- API key：`.env` 的 `BRIDGE_API_KEY`。
- 模型：`particle`、`deepseek-v4.1-flash`、`glm-5.3-flash`，或从本机 `/v1/models` 读取实时列表。

```bash
export BRIDGE_API_KEY="$(sudo sed -n 's/^BRIDGE_API_KEY=//p' /opt/freepi-bridge/.env)"
PORT="$(sudo sed -n 's/^PORT=//p' /opt/freepi-bridge/.env | tail -n1)"; PORT="${PORT:-8787}"

curl -fsS "http://127.0.0.1:${PORT}/health"
curl -fsS -H "Authorization: Bearer ${BRIDGE_API_KEY}" "http://127.0.0.1:${PORT}/v1/models"

curl -fsS "http://127.0.0.1:${PORT}/v1/chat/completions" \
  -H 'Content-Type: application/json' \
  -H "Authorization: Bearer ${BRIDGE_API_KEY}" \
  -d '{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"Reply with OK"}],"stream":false,"max_tokens":24}'
```

`/v1/models` 和 `/v1/chat/completions` 的认证都是 `BRIDGE_API_KEY`，不是 FreePi JWT。Bridge 只监听宿主 loopback 映射；不要把该端口暴露到公网。

## 3. HTTP 426「unofficial Freepi client」如何处理

上游会在推理请求上检查客户端版本。实测直接向 `https://api.freepi.ai/v1/chat/completions` 发送：

| 发出的请求特征 | 上游结果 |
|---|---|
| 只有 `Authorization`（或带 session 但没有 client version） | HTTP 426 `upgrade_required`，提示非官方客户端 / 去拿 API key |
| `x-client-version: 0.6.27`（低于当前 min） | HTTP 426，提示客户端版本过低 |
| `x-client-version: 0.6.45`（当前 `/client-version.latest`） | HTTP 200，真实 completion |
| 经过本仓库 `freepi-bridge v0.2.6` 实际二进制 | `/v1/models` 200；`deepseek-v4.1-flash` 非流式返回 `OK`；`particle` SSE 流式 200 |

本仓库 Rust bridge 在 `src/bridge.rs` 里从 `GET /client-version` 读取 `latest` 并写到上游 `x-client-version`，chat 请求还带 `x-session-id`、`x-turn-id`；获取版本失败时用 `FALLBACK_VERSION="0.6.28"`。本 fork 另加 426 兼容重试：首次收到含 `upgrade_required` 的 426 时强制清掉 60 秒元数据缓存、重新读取版本；若版本变化则用新版本重发同一 completion 一次，仍失败才把上游响应交给客户端。对应 Rust 单测 `upgrade_required_refreshes_client_version_and_retries_once`。所以：

1. **客户端应连本机 bridge**，而不是 `api.freepi.ai`。截图中的 426 是上游发给直接调用或缺少兼容头的工具的；只改额度轮换器不会修它。
2. 若经过 bridge 仍见 426：先 `docker compose logs --tail 100 freepi-bridge`；补丁版已自动刷新并重试一次，持续失败时 `docker compose restart freepi-bridge`、更新本仓库并重建镜像（不要继续长期跑旧 v0.2.6），确认 Debian 时钟同步、`FREEPI_BASE_URL` 没被错误地改成别的地址。上游若提高最低版本，更新本仓库并重建镜像。
3. 若某个工具必须**绕过 bridge 直接调用**，使用上游提示的官方路径：在 FreePi dashboard 申请该工具专用的 API key，Base URL 用 `https://inference.freepi.ai/api/v1`。它和本 bridge 使用的 CLI JWT 不是同一种凭据；本仓库不会把 JWT 伪装成该 API key。

## 4. 多账号 JWT 故障转移

`rotate_freepi.py` 由 systemd oneshot 执行，默认根目录 `/opt/freepi-bridge`，Python 3.11 标准库，无 pip 依赖。

1. 读取 active JWT，`GET ${FREEPI_BASE_URL}/me`（从 `.env` 取 base）。
2. 401/403 → `invalid`；余额耗尽 → `exhausted`；2xx → `ok`；其它 5xx/429/超时/DNS/非法 JSON/缺字段 → `unknown`。
3. `unknown` 做 `FREEPI_PROBE_RETRIES=3` 次指数退避（默认延迟 2s、4s）；仍失败则保留 active 并退出 0，不切号。
4. **额度以 `remaining_usd_today` 为准**。`remaining_usd_today` 可大于 `cap_usd_today`，因为 bonus/premium 已折算进可支配 USD；`remaining_credits_today` 只是 daily 展示桶，可能为 0 而仍有 bonus。旧实现用 `credits<=0` 判耗尽会提前切走可用账号。新实现同时把 `credit_usd`、`bonus_wallet_credits` 作为保底；只有 USD 字段整体缺失才退回 credits。
5. 从下一把开始环形探测；未到 cooldown 恢复时间的候选跳过；候选耗尽写 `refill_at`。
6. 选中健康候选后执行事务：
   - 原子替换 `.env` 的 `FREEPI_TOKEN`（保留其它配置/注释）；
   - `docker compose up -d --force-recreate`，检查返回码、超时、可执行文件是否存在；错误输出先脱敏 token 与 bridge key；
   - 轮询本机 `/health` 最长 `FREEPI_HEALTH_TIMEOUT=60s`；
   - 成功才写 `tokens.json.active`、清理过期 cooldown、清失败状态并入队切换通知；
   - 任一失败恢复旧 `.env`，尝试重建旧容器并探活，active 不变，退出 1。
7. 全部不可用时只入队一次告警；健康 active 自动恢复时会清除 `unavailable/switch_failed` 并通知一次。
8. `tokens.json`、通知状态、`.env` 用同目录临时文件＋`fsync`＋`os.replace`；rotate 与 `--report` 共用 `.rotate.lock`；通知队列按行去重。
9. `--dry-run` 真只读：不改 tokens/env/通知/容器。`--report` 只排空待推送队列，空则静默。

### 可调变量

写在 `/etc/systemd/system/freepi-rotate.service.d/override.conf` 的 `[Service]` `Environment=`，或手工运行时 export：

| 变量 | 默认 | 含义 |
|---|---|---|
| `FREEPI_ROTATE_DIR` | `/opt/freepi-bridge` | 状态/配置根；脚本路径仍由 unit 指定 |
| `FREEPI_BASE_URL` | `.env` 或 `https://api.freepi.ai` | 上游 API base |
| `FREEPI_ROTATE_API_URL` | 未设 | 完整覆盖 `/me` URL（测试镜像） |
| `FREEPI_ROTATE_HEALTH_URL` | `http://127.0.0.1:${PORT}/health` | 本地健康检查 URL |
| `FREEPI_COMPOSE_CMD` | 自动探测 `docker compose` → `docker-compose` | 自定义 Compose 可执行命令 |
| `FREEPI_PROBE_TIMEOUT` / `FREEPI_PROBE_RETRIES` / `FREEPI_PROBE_RETRY_DELAY` | `20` / `3` / `2` | 探测超时秒、总尝试、首退避秒 |
| `FREEPI_COMPOSE_TIMEOUT` | `180` | Compose 超时秒 |
| `FREEPI_HEALTH_TIMEOUT` / `FREEPI_HEALTH_INTERVAL` | `60` / `1` | 重建后探活总时长/间隔秒 |

Docker 运行时变量在 `.env`，Compose 传给容器：`FREEPI_TOKEN`、`BRIDGE_API_KEY`、`FREEPI_BASE_URL`、`FREEPI_AUTO_AD`、`FREEPI_AD_REFRESH_SECS`、`FREEPI_BRIDGE_INSECURE`、`FREEPI_AUTO_UPDATE`、`TZ`。Compose 默认 `FREEPI_AUTO_UPDATE=off`：容器二进制由镜像管理，不在只读根内自更新。

## 5. 验证与运维

```bash
cd /opt/freepi-bridge
sudo docker compose ps
sudo docker compose logs --tail 100 freepi-bridge
sudo python3 rotate_freepi.py --dry-run
sudo systemctl start freepi-rotate.service
systemctl status freepi-rotate.service --no-pager
systemctl list-timers freepi-rotate.timer --all --no-pager
journalctl -u freepi-rotate.service -n 80 --no-pager
stat -c '%a %U:%G %n' rotate_freepi.py .env tokens.json data data/config.env 2>/dev/null || true
```

- 健康时 `rotate.log` 可能长时间不追加，这是正常；判断 timer 是否运行看 `systemctl list-timers`。
- `rotate.log` 用宿主机本地时区；`refill_at` 是 UTC，比较前 `date -u`。
- API key 查看：`sudo sed -n 's/^BRIDGE_API_KEY=//p' /opt/freepi-bridge/.env`，只在私有终端执行。

## 6. 从 Git 更新

```bash
sudo systemctl stop freepi-rotate.timer
cd /opt/freepi-bridge
sudo git pull --ff-only
sudo bash deploy/debian12/install.sh
sudo systemctl start freepi-rotate.timer
```

安装器在相同路径且已有代码时不会覆盖运行时凭据/状态。若需回滚：`sudo git log --oneline -10`，`sudo git checkout <previous-commit>`，重跑安装器重建镜像，之后想继续更新可 `sudo git switch main`。不要删除 `data/` 或提交 `.env`、`tokens.json`、日志。

手动备份（包含密钥，保持 `0600`）：

```bash
sudo install -d -m 0700 /var/backups/freepi
sudo tar -C /opt -czf /var/backups/freepi/freepi-bridge-$(date +%Y%m%d-%H%M%S).tgz freepi-bridge
```

## 7. 排错速查

| 报错 | 原因 | 处理 |
|---|---|---|
| `no FreePi JWT configured` | 非交互运行且没给 token 源 | 交互重跑，或传 `FREEPI_TOKEN_FILE` / `FREEPI_TOKENS_FILE` |
| `FREEPI_TOKEN differs from active token...` | 同时给出互相矛盾的 token 与池 | 只保留一种来源；已有文件优先保留 |
| `Docker Compose not found` | 未装 Compose v2 插件或 `FREEPI_COMPOSE_CMD` 错 | `docker compose version`；必要时运行 `install-docker.sh` |
| `Docker Compose exited 1: ...` | daemon/配置/拉镜像/端口错误；已自动回滚 | 看脱敏后的日志；手工 `docker compose config -q`、`docker compose up -d --build`、`docker compose logs` |
| `did not become healthy ...` | Compose 成功但容器未在 timeout 内就绪；已还原旧 env 并尝试恢复旧容器 | `docker compose ps/logs`；确认 `data/` 属主 1001、端口占用、镜像成功构建 |
| `全部 JWT 不可用` | 所有池成员 invalid 或可支配 USD ≤0 | 不要盲目换 token；逐账号查官方 CLI `/usage` 或 `/me/stats`，真耗尽/401/403 才补新 JWT |
| 日志只出现 `上游暂时不可达 ... 502` | 上游瞬时故障，未切号 | 对照官方 CLI `/status`；偶发正常，持续查 DNS/出口/系统时间 |
| HTTP 426 unofficial client | 客户端直连上游或兼容头版本过期 | 见第 3 节；客户端改连本机 bridge |
| `401 Invalid bridge API key` | 客户端拿 FreePi JWT 或空值当 bridge key | 用 `.env` 的 `BRIDGE_API_KEY` |
| `403 ads_required` | 账号尚未完成 ad impression | `docker compose logs | grep 'ad impression'`；确认 `FREEPI_AUTO_AD`、刷新间隔 ≥30s |
| `409 concurrent_session` | 同账号被另一 CLI 占会话槽 | bridge 会自动 `/session/reset` 重试；仍冲突先关闭另一端 |
| `429 hourly_ceiling/daily_cap/rolling_cap/global_cap/premium_allowance` | 真限流/配额 | 等 refill/Retry-After，选可用模型，增加池账号 |
| `upgrade_required` 伴随低版本号 | 上游提高了 min，bridge 缓存 stale | `docker compose restart freepi-bridge`；若仍低，更新仓库并重建镜像 |

## 8. 测试与验证边界

仓库 CI 在 Ubuntu Linux 上运行 Rust `cargo test --locked`、Python supervisor/bootstrap 测试、Bash 语法检查和 Docker 镜像构建/健康冒烟。Python 测试全部用 mock/临时目录/公开哑元值，不使用真实 JWT，也不访问 FreePi。

本地开发验证：

```bash
python3 -m unittest discover -s tests -p 'test_*.py' -v
bash -n deploy/debian12/install.sh deploy/debian12/install-docker.sh
docker build -t freepi-bridge:local .
```

上游协议验证使用真实的官方 CLI JWT 调用上游并检查响应；这些值不在仓库中。发布前实际二进制已验证 `/v1/models`、非流式与 SSE completion，以及 426 的触发条件（缺少或低于最低版本的 `x-client-version`）。
