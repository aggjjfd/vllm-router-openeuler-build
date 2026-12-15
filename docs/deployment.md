# vllm-router 0.1.17 Docker 离线部署说明

适用形态：单台已启用 Mooncake 的 vLLM-Ascend 0.30.0 节点，节点内以 DP8 运行 vLLM（单入口 `8900`），vLLM 与 Mooncake master 继续由 systemd 管理；vllm-router 作为本机独立 Docker 容器监听 `30120`，替代旧的 `a2-standalone-proxy.service`，使用 `cache_aware` 策略，不部署 Mooncake Conductor sidecar。全程 HTTP，启动与运行不访问互联网，镜像内已含 Python 运行时、`vllm-router==0.1.17` 与全部依赖。

## 1. 组件与端口

| 组件 | 运行方式 | 端口 | 说明 |
| --- | --- | --- | --- |
| vLLM Router | Docker 容器 `vllm-router` | `30120/tcp` | 对外统一入口，经 `.env` 的 `ROUTER_PORT` 控制；`cache_aware` 路由 |
| vLLM Router 指标 | 同一容器 | `127.0.0.1:29000/tcp` | Prometheus `/metrics`，仅宿主机回环 |
| vLLM-Ascend 0.30.0 | 宿主机 `a2-vllm.service` | `127.0.0.1:8900` | 本机单入口，DP8 时由 router 用 `X-data-parallel-rank` 头定向 |
| Mooncake master | 宿主机 `a2-mooncake-master.service` | `50088` | 单机前缀缓存控制面，配置保持不变 |
| 旧统一代理 | 宿主机 systemd | `30120` | 部署前停用 `a2-standalone-proxy.service` |

容器使用 `network_mode: host`，因此容器内可直接访问宿主机 `127.0.0.1:8900`，无需 Docker 网桥或额外 hosts 配置。router 启动时会等待至少一个 worker 健康，最长等待 `WORKER_STARTUP_TIMEOUT_SECS`（默认 3600 秒）；vLLM 冷启动约 30 分钟，期间 router 容器保持运行，vLLM 就绪后自动开始转发。router 与 vLLM、Mooncake 的进程生命周期相互独立：vLLM 重启只会让 router 将 worker 标记为不健康并在健康检查间隔后恢复；router 容器重启不影响 vLLM 与 Mooncake。

`cache_aware` 依赖 worker 的 `/v1/chat/completions/render` 端点。vLLM-Ascend 0.30.0 必须给 `vllm serve` 增加 `--enable-scale-out`（见 3.5）；缺少该参数时 router 仍可转发，但会退化为纯最小负载路由并记录 `preparation_unavailable`。

## 2. 包内内容与目录布局

部署包文件名 `vllm-router-0.1.17-docker-aarch64.tar.zst`，包内顶层目录 `vllm-router-0.1.17/`。放到部署根下固定的应用目录 `/opt/vllm-router/`（绝对路径可按现场调整，目录名需保留 `vllm-router`）：

```text
/opt/vllm-router/
├── vllm-router-0.1.17-docker-aarch64.tar.zst
├── deploy/
│   ├── docker-compose.yml
│   ├── .env.example
│   ├── .env                                 # 首次部署从 .env.example 复制
│   ├── 部署说明-0.1.17.md
│   ├── images/
│   │   ├── vllm-router_0.1.17_linux_arm64.tar
│   │   └── image-id.txt
│   ├── src/                                 # vllm-router 0.1.17 源码、Dockerfile、启动脚本
│   ├── patches/serve-enable-scale-out.patch
│   └── requirements.lock
├── data/                                    # router 无状态，当前无挂载；按约定保留
└── backups/
```

`.env` 与 `data/` 不在发布包内，升级覆盖解压 `deploy/` 时天然保留。`docker-compose.yml` 顶层写死 `name: vllm-router`，不设置 `container_name`，不声明 `build:`。

## 3. 首次部署

以下命令在目标机执行。除特别标注 `sudo` 外，均以具备 docker 权限的部署用户执行。

### 3.1 前置检查

```bash
docker version
docker compose version
systemctl is-enabled docker
ss -lntp | grep -E ':(30120|29000|8900)\b'
systemctl status a2-standalone-proxy --no-pager || true
systemctl status a2-vllm-router --no-pager || true
```

要求 Docker 支持 `docker compose`（Compose v2），`systemctl is-enabled docker` 为 `enabled`（否则执行 `sudo systemctl enable --now docker`）。`30120` 当前应无监听；若旧 `a2-standalone-proxy` 或旧 systemd 版 `a2-vllm-router` 正在占用，先执行 3.6。`8900` 应为本机 vLLM。

### 3.2 建立目录并解压

```bash
sudo install -d -o "$USER" -g "$(id -gn)" -m 0755 /opt/vllm-router/{deploy,data,backups}
cd /opt/vllm-router
# 将 vllm-router-0.1.17-docker-aarch64.tar.zst 放到本目录后执行：
zstd -dc vllm-router-0.1.17-docker-aarch64.tar.zst | tar -xf - --strip-components=1 -C deploy/
ls -la deploy
```

### 3.3 导入镜像并记录镜像 ID

```bash
docker load -i /opt/vllm-router/deploy/images/vllm-router_0.1.17_linux_arm64.tar
docker image inspect --format '{{.Id}}' vllm-router:0.1.17 | tee /opt/vllm-router/backups/image-id-0.1.17.txt
```

`image-id.txt` 记录的是打包机上的镜像 ID，可用于核对 load 结果；后续升级记录旧 ID、回滚时也要核对。

### 3.4 配置 `.env`

```bash
cd /opt/vllm-router/deploy
cp .env.example .env
```

按现场修改 `.env`，DP8 形态保持默认的 `ROUTER_WORKERS="http://127.0.0.1:8900"` 与 `INTRA_NODE_DATA_PARALLEL_SIZE=8`。`.env` 的值会被 Compose 二次插值，密码或 key 中的字面 `$` 必须写成 `$$`。其余变量说明见第 6 节。检查解析结果：

```bash
docker compose config
```

输出顶层 `name: vllm-router`，`image` 为 `vllm-router:0.1.17`，`network_mode: host`。

按容器内固定 UID 1501 对齐数据目录（router 当前不挂载 `data/`，保留目录约定与权限）：

```bash
sudo chown -R 1501:1501 /opt/vllm-router/data
```

### 3.5 调整 vLLM-Ascend 与 Mooncake 启动配置（宿主机）

Mooncake 不需要改动：不启用 `--enable_kv_events`，不部署 Conductor，`a2-mooncake-master.service` 与 `runtime/mooncake.env` 保持原样；vLLM 继续通过 `AscendStoreConnector` 以 `kv_both` 使用本机 Mooncake。

vLLM-Ascend 只需给 `serve/serve.sh` 的 `vllm serve` 增加 `--enable-scale-out`，补丁随包提供：

```bash
cd ~/works/deepseek-v4-flash-atlas-a2
git apply --check /opt/vllm-router/deploy/patches/serve-enable-scale-out.patch && git apply /opt/vllm-router/deploy/patches/serve-enable-scale-out.patch
bash scripts/sync.sh --dry
bash scripts/sync.sh
sudo systemctl restart a2-vllm.service
```

若补丁已应用，`git apply --check` 会失败，跳过即可。重启后确认 `curl -fsS http://127.0.0.1:8900/health` 返回 200（冷启动约 28–30 分钟）。

DP8 说明：本机 vLLM 以 `A2_DP_SIZE=8`、`A2_TP_SIZE=1` 启动时，入口仍是 `127.0.0.1:8900`。router 侧的 `INTRA_NODE_DATA_PARALLEL_SIZE` 必须与 `--data-parallel-size` 一致（DP8 填 `8`），router 会把单个 worker URL 展开成 8 个 DP rank，并在转发请求时附加 `X-data-parallel-rank` 头，由 vLLM 的 OpenAI 入口定向到对应 rank，`cache_aware` 按 rank 维护前缀树。DP 数变化时两边同步修改；不启用 DP 感知时 router 设为 `1`，仍可正常转发。

### 3.6 停旧代理并启动 router

```bash
sudo systemctl disable --now a2-standalone-proxy.service
sudo systemctl disable --now a2-vllm-router.service 2>/dev/null || true
cd /opt/vllm-router/deploy
docker compose up -d --remove-orphans
docker compose ps
```

`a2-vllm-router.service` 只用于清理旧 systemd 版部署；没有该 unit 时该命令无副作用。

### 3.7 验证

```bash
docker compose ps
docker compose logs --tail=100 router
curl -fsS http://127.0.0.1:30120/health
curl -fsS http://127.0.0.1:29000/metrics | grep -E 'vllm_router_(active_workers|prefix_routing_decisions_total|kv_routing_inputs_total)'
```

vLLM 未就绪时 router 会持续等待 worker，`/health` 应先能响应；等 `8900/health` 通过后，发几组相同前缀请求，确认 `vllm_router_kv_routing_inputs_total{transport="http",result="render"}` 与 `vllm_router_prefix_routing_decisions_total{policy="cache_aware",outcome="prefix_hit"}` 增长。出现 `preparation_unavailable`、`render_unavailable` 说明 `--enable-scale-out` 未生效或 vLLM 尚未就绪。

## 4. 同机 docker 容器共存检查

首次部署与每次升级前执行，任一项不符即停止：

```bash
docker ps -a
cd /opt/vllm-router/deploy
docker compose config | grep -E '^name:'
docker compose config | grep -E 'image:'
ss -lntp | grep -E ':(30120|29000|8900)\b'
ls -ld /opt/vllm-router/{deploy,data,backups}
```

确认 `docker ps -a` 中没有其他项目的同名容器、没有本项目遗留的孤儿容器；`docker compose config` 的 `name` 为 `vllm-router`；后端 vLLM 与 Mooncake 不发布端口到 `0.0.0.0`（vLLM 按现有配置监听本机 8900）；`data/` 位于 `/opt/vllm-router/` 下且未被其他项目占用；`30120` 无其他进程监听。

## 5. 备份、升级与回滚

### 5.1 备份与恢复

升级前在 `deploy/` 内执行备份，产物落在 `../backups/`：

```bash
cd /opt/vllm-router/deploy
sudo tar -C .. -cf - data deploy/.env | zstd -o ../backups/vllm-router.bak.0.1.17.$(date +%Y%m%d).tar.zst
```

恢复时从指定备份文件还原 `data/` 与 `.env`：

```bash
cd /opt/vllm-router/deploy
zstd -dc ../backups/vllm-router.bak.0.1.17.<日期>.tar.zst | sudo tar -C .. -xf -
```

包内没有 PostgreSQL/MySQL/Redis 等有状态组件，不存在主版本迁移与逻辑转储问题；router 的镜像 tar 单文件约数百 MB，验证新版稳定后再删除上一版镜像 tar。

### 5.2 升级

固定顺序：共存检查（第 4 节）→ 备份（5.1）→ 把新包放到项目根并解压覆盖 `deploy/` → 按新版 changelog 补齐 `.env` → `docker load` 新镜像 → 核对镜像 ID → `docker compose up -d --remove-orphans`。

```bash
cd /opt/vllm-router
zstd -dc vllm-router-<新版本>-docker-aarch64.tar.zst | tar -xf - --strip-components=1 -C deploy/
cd deploy
# 按新版变更日志修改 .env，例如 APP_IMAGE=vllm-router:<新版本>
docker load -i images/vllm-router_<新版本>_linux_arm64.tar
docker image inspect --format '{{.Id}}' "$(grep '^APP_IMAGE=' .env | cut -d= -f2)"
docker compose up -d --remove-orphans
docker compose ps
```

核对 `docker image inspect` 输出与新版 `images/image-id.txt` 一致。`.env` 与 `data/` 不会被覆盖解压改写；按 changelog 只补新增变量、删除废弃变量。

### 5.3 回滚

把旧版本发布包放回项目根，解压覆盖 `deploy/`（compose 与镜像 tar 随旧包恢复），将 `.env` 的 `APP_IMAGE` 指回旧版本，核对镜像 ID 确实是旧镜像后恢复备份并重启：

```bash
cd /opt/vllm-router
zstd -dc vllm-router-<旧版本>-docker-aarch64.tar.zst | tar -xf - --strip-components=1 -C deploy/
cd deploy
# 修改 .env：APP_IMAGE=vllm-router:<旧版本>
docker image inspect --format '{{.Id}}' vllm-router:<旧版本>
zstd -dc ../backups/vllm-router.bak.<旧版本>.<日期>.tar.zst | sudo tar -C .. -xf -
docker compose up -d --remove-orphans
```

若旧镜像已被清理，先从旧包的 `images/` 目录 `docker load`，再核对镜像 ID。回滚 vLLM 侧 `--enable-scale-out` 补丁时，同步改 `serve/serve.sh` 并按仓同步纪律重启 `a2-vllm.service`；Mooncake 配置无需回滚。

### 5.4 备份与镜像清理

升级验证通过（`/health` 正常、指标有 `cache_aware` 计数、请求正常）后，由用户决定删除旧备份与旧镜像：

```bash
ls -lh /opt/vllm-router/backups/
rm /opt/vllm-router/deploy/images/vllm-router_<旧版本>_linux_arm64.tar
docker rmi vllm-router:<旧版本>
```

删除 tag 不影响运行中的容器，但旧镜像失去名字后无法回滚，必须确认新版本稳定且旧版本发布包已归档后再执行。

## 6. 变更日志（0.1.17 基线）

本包为 Docker 化后的首个基线版本，替换旧的 systemd `a2-standalone-proxy.service`，不再使用 `DUAL_NODES`、`PROXY_HOST`、`PROXY_PORT`、`MAX_INFLIGHT_PER_NODE`、`COLD_PROMPT_MISS_TOKENS` 等旧代理变量；旧 unit 需按 3.6 停用。

`.env` 变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `APP_IMAGE` | `vllm-router:0.1.17` | compose 引用的镜像名与版本，升级/回滚改这一行 |
| `ROUTER_HOST` | `0.0.0.0` | router 监听地址 |
| `ROUTER_PORT` | `30120` | 对外端口，沿用旧代理端口 |
| `ROUTER_WORKERS` | `http://127.0.0.1:8900` | 本机 vLLM worker URL，空格分隔 |
| `INTRA_NODE_DATA_PARALLEL_SIZE` | `8` | 本机 vLLM DP 数，与 `--data-parallel-size` 一致 |
| `CACHE_THRESHOLD` | `0.3` | 前缀命中阈值 |
| `BALANCE_ABS_THRESHOLD` | `64` | 负载绝对差阈值 |
| `BALANCE_REL_THRESHOLD` | `1.5` | 负载相对比阈值 |
| `EVICTION_INTERVAL_SECS` | `120` | 前缀树清理间隔（秒） |
| `REQUEST_TIMEOUT_SECS` | `1800` | 单请求超时（秒） |
| `WORKER_STARTUP_TIMEOUT_SECS` | `3600` | 启动等待 worker 健康的上限（秒） |
| `HEALTH_CHECK_INTERVAL_SECS` | `60` | 运行期 worker 健康检查间隔（秒） |
| `PROMETHEUS_HOST` | `127.0.0.1` | 指标监听地址 |
| `PROMETHEUS_PORT` | `29000` | 指标端口 |
| `LOG_LEVEL` | `info` | `debug` / `info` / `warning` / `error` / `critical` |
| `ROUTER_API_KEY` | 空 | 可选，worker 要求 Bearer 鉴权时填写 |

挂载点：仅 `/etc/localtime:ro`；无数据卷挂载。端口：`30120`、`127.0.0.1:29000`。服务名：`router`（compose project `vllm-router`）。无有状态组件。
