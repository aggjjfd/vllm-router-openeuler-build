# vllm-prefix-proxy 0.1.0 离线部署说明

适用形态：单台已启用 Mooncake 的 vLLM-Ascend 节点，vLLM 与 vllm-ascend 固定 0.30.0，Mooncake 为 0.3.13.post1；单机 standalone 服务，不涉及 PD 分离或 prefill/decode 角色；DP8/TP1，vLLM API 入口 `127.0.0.1:8900`，代理对外监听 `0.0.0.0:30120`。代理与 vLLM 探针插件全程 HTTP，启动与运行不访问互联网；镜像内已含 Python 运行时、依赖与代理源码。

代理根据 vLLM 三层前缀缓存状态分流：读取每个 DP rank 的 GPU 本地前缀命中与 Mooncake 池的全局前缀命中，对命中请求优先定向到命中的 rank，对短请求或未命中请求按最小负载均衡，对已知前缀之外的增量超过上限的冷长请求返回 413。前缀真值由 vLLM 官方插件机制提供：`a2_prefix_probe` 同时注册 `vllm.general_plugins`（在 EngineCore 安装 utility 方法）与 `vllm.endpoint_plugins`（在 API server 注册 `/plugins/a2_prefix_probe/probe` 路由），通过 `VLLM_PLUGINS` 显式放行，不依赖 Mooncake KV 事件流。

## 1. 组件与端口

| 组件 | 运行方式 | 端口 | 说明 |
| --- | --- | --- | --- |
| vllm-prefix-proxy | Docker 容器，compose project `vllm-prefix-proxy` | `0.0.0.0:30120/tcp` | 对外统一入口；经 `.env` 的 `PROXY_PORT` 控制 |
| vLLM-Ascend 0.30.0 | 宿主机 systemd `a2-vllm.service` | `127.0.0.1:8900/tcp` | 单机 standalone，DP8/TP1 共享端口 |
| Mooncake master | 宿主机 systemd `a2-mooncake-master.service` | `127.0.0.1:50088/tcp` | 单机前缀缓存控制面，配置不变 |
| a2_prefix_probe | 安装在 vLLM 的 `.venv-030` 中 | 无独立端口 | 随 vLLM API server 暴露探测路由 |

代理容器使用 `network_mode: host`，可直接访问宿主机回环上的 vLLM。代理容器、vLLM systemd 服务与 Mooncake systemd 服务三者生命周期互不连携：重启代理不影响 vLLM 与 Mooncake；重启 vLLM 或 Mooncake 时代理照常运行，`/health` 在后端未就绪时返回 503，后端恢复后自动转发。

## 2. 包内容与目录布局

发布包文件名 `vllm-prefix-proxy-0.1.0.tar.zst`，包内顶层封装目录 `vllm-prefix-proxy-0.1.0/`，包含镜像 tar、compose、`.env.example`、部署说明、代理与探针插件源码、已构建的探针 wheel、镜像 ID 与校验和。部署到项目根 `/opt/vllm-prefix-proxy/`（部署根可调整，项目根目录名必须含 `vllm-prefix-proxy`）：

```text
/opt/vllm-prefix-proxy/
├── vllm-prefix-proxy-0.1.0.tar.zst
├── deploy/
│   ├── docker-compose.yml
│   ├── .env.example
│   ├── .env                                 # 首次部署从 .env.example 复制
│   ├── 部署说明-0.1.0.md
│   ├── requirements.lock
│   ├── images/
│   │   ├── vllm-prefix-proxy_0.1.0_linux_arm64.tar
│   │   ├── vllm-prefix-proxy_0.1.0_linux_arm64.tar.sha256
│   │   └── image-id.txt
│   └── src/
│       ├── Dockerfile
│       ├── proxy/app.py
│       └── prefix_probe/
│           ├── install.sh
│           ├── pyproject.toml
│           ├── a2_prefix_probe/{__init__.py,engine.py,endpoint.py}
│           └── dist/a2_prefix_probe-0.1.0-py3-none-any.whl
├── data/                                    # 代理无状态，按约定保留
└── backups/
```

`.env` 与 `data/` 不在发布包内，向既有 `deploy/` 覆盖解压时天然保留。`docker-compose.yml` 顶层写死 `name: vllm-prefix-proxy`，不写 `container_name`，不含 `build:` 与 `pull_policy:`。

## 3. 首次部署

以下命令在目标机以具备 docker 权限的部署用户执行；标注 `sudo` 的命令需要提权。旧 systemd 代理 `a2-standalone-proxy.service` 或旧 `vllm-router` 容器若存在，先按 3.6 停用，避免占用 `30120`。

### 3.1 前置检查

```bash
docker version
docker compose version
systemctl is-enabled docker
ss -lntp | grep -E ':(30120|8900|50088)\b'
```

`systemctl is-enabled docker` 必须为 `enabled`，否则执行 `sudo systemctl enable --now docker`，否则宿主机重启后容器不会自动启动。确认 `30120` 无监听，`8900` 属于本机 vLLM，`50088` 属于本机 Mooncake master。

### 3.2 建立目录并解压

```bash
sudo install -d -o "$USER" -g "$(id -gn)" -m 0755 /opt/vllm-prefix-proxy/{deploy,data,backups}
cd /opt/vllm-prefix-proxy
# 将 vllm-prefix-proxy-0.1.0.tar.zst 放到本目录后执行：
zstd -dc vllm-prefix-proxy-0.1.0.tar.zst | tar -xf - --strip-components=1 -C deploy/
ls -la deploy
```

### 3.3 宿主机 systemd、vLLM-Ascend 与 Mooncake 配置

固定版本：`.venv-030` 中 vLLM 与 vllm-ascend 均为 0.30.0，Mooncake 为 0.3.13.post1：

```bash
cd /home/user1/works/deepseek-v4-flash-atlas-a2
.venv-030/bin/python -c "import vllm, vllm_ascend; print(vllm.__version__, vllm_ascend.__version__)"
```

Mooncake master 不需要改动：继续使用 `a2-mooncake-master.service` 与 `serve/mooncake-master.sh`，不要启用 `ENABLE_KV_EVENTS`、不要部署 Mooncake Conductor sidecar；探针直接查询 `AscendStoreConnector` 调度器进程已持有的 Mooncake store client（`batch_is_exist` 与 `batch_get_replica_desc`），与 KV 事件无关。单机服务保持 `A2_PD_ROLE` 未设置（默认 standalone），`serve.sh` 中 Mooncake 使用 `AscendStoreConnector`、`kv_both`、`backend=mooncake`。

安装探针插件到 `.venv-030`（`install.sh` 手动解开 wheel 并校验 `vllm.general_plugins` 与 `vllm.endpoint_plugins` 两组 entry point，不依赖 pip 与外网）：

```bash
cd /home/user1/works/deepseek-v4-flash-atlas-a2
A2_VENV="$PWD/.venv-030" bash /opt/vllm-prefix-proxy/deploy/src/prefix_probe/install.sh \
  /opt/vllm-prefix-proxy/deploy/src/prefix_probe/dist/a2_prefix_probe-0.1.0-py3-none-any.whl
```

确认 `serve/serve.sh` 的 `VLLM_PLUGINS` 已包含 `a2_prefix_probe`；若没有，把该项追加到原有逗号分隔列表中，例如：

```bash
export VLLM_PLUGINS=ascend,ascend_model,ascend_model_loader,catlass_mxfp4,a2_prefix_probe
```

vLLM 单机 DP8 通过 systemd drop-in 设置并行度，不改 `serve.sh` 的 DP4 默认值：

```bash
sudo mkdir -p /etc/systemd/system/a2-vllm.service.d
sudo tee /etc/systemd/system/a2-vllm.service.d/proxy-dp8.conf >/dev/null <<'EOF'
[Service]
Environment=A2_DP_SIZE=8
Environment=A2_TP_SIZE=1
Environment=HOST=127.0.0.1
Environment=PORT=8900
Environment=VLLM_ENGINE_READY_TIMEOUT_S=3600
EOF
sudo systemctl daemon-reload
sudo systemctl restart a2-vllm.service
```

`a2-vllm.service` 保持 `MODEL_PATH`、`MOONCAKE_ENABLE=1`、`GPU_MEM_UTIL`、`VLLM_USE_V2_MODEL_RUNNER=1`、DSpark=7、`--block-size 32` 等现有配置；单机服务不设置 `A2_PD_ROLE`。vLLM 冷启动约 30 分钟，期间代理容器可先启动并保持 `starting` 状态。重启后用下面的命令确认探针路由已加载（返回 JSON，`probe_ms` 为探测耗时）：

```bash
curl -fsS -X POST http://127.0.0.1:8900/plugins/a2_prefix_probe/probe \
  -H 'Content-Type: application/json' \
  -d '{"token_ids":[1,2,3]}'
curl -fsS http://127.0.0.1:8900/health
```

探针接受 `messages`、`prompt`、`input` 或 `token_ids`，按 vLLM 实际渲染与块哈希计算并并发查询全部 DP rank；返回 `gpu_hits`（各 rank 的本地 GPU 命中 token 数）与 `pool`（Mooncake 池 `total_tokens`、`memory_tokens`、`disk_tokens`、`queried_tokens`、`tier_supported`、`reason`）。生产 DP8 下只需向 `8900` 发一次探测，返回内包含 8 个 rank 的结果。短于一个 hash block 的请求返回 `gpu_hits` 为 0 且 `pool.reason` 为 `no_full_block`，属正常。前缀块哈希使用 vLLM 默认 `sha256`，探针从 EngineCore 读取实际 `none_hash_seed`，不需要额外设置 `PYTHONHASHSEED`。

### 3.4 导入镜像并核对镜像 ID

```bash
docker load -i /opt/vllm-prefix-proxy/deploy/images/vllm-prefix-proxy_0.1.0_linux_arm64.tar
docker image inspect --format '{{.Id}}' vllm-prefix-proxy:0.1.0 | tee /opt/vllm-prefix-proxy/backups/image-id-0.1.0.txt
cat /opt/vllm-prefix-proxy/deploy/images/image-id.txt
```

两处镜像 ID 必须一致；`docker load` 遇到同名同 tag 会静默覆盖旧镜像，升级与回滚前都要按第 6 节核对。

### 3.5 配置 `.env`

```bash
cd /opt/vllm-prefix-proxy/deploy
cp .env.example .env
```

按现场修改 `.env`；DP8 单机形态保持默认 `BACKEND_URL=http://127.0.0.1:8900` 与 `PROXY_PORT=30120`。`.env` 的值会被 Compose 二次插值，任何字面 `$` 必须写成 `$$`。变量含义见第 5 节。检查解析结果：

```bash
docker compose config
```

输出顶层 `name: vllm-prefix-proxy`，`image` 为 `vllm-prefix-proxy:0.1.0`，容器以 `1501:1501` 运行并使用 host 网络。按容器内固定 UID 1501 对齐数据目录（代理无状态，不挂载该目录，按约定保留）：

```bash
sudo chown -R 1501:1501 /opt/vllm-prefix-proxy/data
```

### 3.6 停旧代理并启动

若机器上有旧 `a2-standalone-proxy.service` 或旧的 `vllm-router` compose project，先停掉以释放 `30120` 并避免旧容器残留：

```bash
sudo systemctl disable --now a2-standalone-proxy.service 2>/dev/null || true
sudo systemctl disable --now a2-vllm-router.service 2>/dev/null || true
# 若曾按旧文档部署过 vllm-router，在旧 deploy 目录执行：
# (cd /opt/vllm-router/deploy && docker compose down --remove-orphans)
```

启动本项目：

```bash
cd /opt/vllm-prefix-proxy/deploy
docker compose up -d --remove-orphans
docker compose ps
```

### 3.7 验证

```bash
docker compose ps
docker compose logs --tail=100 proxy
curl -i http://127.0.0.1:30120/health
```

vLLM 就绪前 `/health` 返回 503 且 `status` 为 `starting`，就绪后返回 200 且 `status` 为 `healthy`。随后发送请求验证代理转发与路由：

```bash
curl -fsS -X POST http://127.0.0.1:30120/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"deepseek-v4-flash","messages":[{"role":"user","content":"你好"}]}'
```

响应头中的 `X-Prefix-Proxy-Rank` 为代理定向的 DP rank（探测失败或无需亲和时不出现），`X-Prefix-Proxy-Known-Tokens` 为已知前缀 token 数；超过 `COLD_PROMPT_MISS_TOKENS` 的冷长请求返回 413，错误类型为 `cold_prefix_miss`。代理日志为中文彩色行，记录 `[路由]`、`[拒绝]`、`[探测失败]`、`[完成]`。

## 4. 同机 docker 容器共存检查

首次部署与每次升级前执行，任一项不符即停止：

```bash
docker ps -a
cd /opt/vllm-prefix-proxy/deploy
docker compose config | grep -E '^(name:|  image:|    image:)'
ss -lntp | grep -E ':(30120|8900|50088)\b'
ls -ld /opt/vllm-prefix-proxy/{deploy,data,backups}
```

确认 `docker ps -a` 中没有其他项目的同名容器、没有本项目遗留的孤儿容器，也没有仍占用 `30120` 的旧 `vllm-router` 容器；`docker compose config` 的 `name` 为 `vllm-prefix-proxy`；vLLM 与 Mooncake 为宿主机 systemd 服务，未把后端端口发布到 `0.0.0.0`（vLLM 监听 `127.0.0.1:8900`，Mooncake 监听 `127.0.0.1:50088`）；`data/` 位于 `/opt/vllm-prefix-proxy/` 下。

## 5. `.env` 变量说明

| 变量 | 默认值 | 内网推荐值 | 说明 |
| --- | --- | --- | --- |
| `APP_IMAGE` | `vllm-prefix-proxy:0.1.0` | 同默认 | 镜像名与不可变版本 tag；升级/回滚改这一行并核对镜像 ID |
| `PROXY_HOST` | `0.0.0.0` | `0.0.0.0` | 对外监听地址 |
| `PROXY_PORT` | `30120` | `30120` | 对外监听端口 |
| `BACKEND_URL` | `http://127.0.0.1:8900` | 同默认 | 本机 vLLM API 入口，DP8 下 8 个 API server 共享该端口 |
| `PROBE_PATH` | `/plugins/a2_prefix_probe/probe` | 同默认 | 探针路由路径 |
| `PROBE_TIMEOUT_SECS` | `2` | `2` | 单次探测超时秒数；超时或失败时透传，不加 rank 头 |
| `COLD_PROMPT_MISS_TOKENS` | `50000` | `50000` | 冷长请求准入上限；`prompt_tokens - known_tokens` 超过该值返回 413 |
| `SHORT_PROMPT_TOKENS` | `4096` | `4096` | 不超过该长度的请求不做 GPU rank 亲和，直接最小负载均衡 |
| `AFFINITY_MIN_HIT_TOKENS` | `256` | `256` | 短请求的 GPU 命中达到该 token 数时仍做亲和 |
| `LOG_LEVEL` | `info` | `info` | 日志级别：`debug` / `info` / `warning` / `error` |

## 6. 备份、升级与回滚

### 6.1 备份与恢复

升级前在 `deploy/` 内执行备份，产物落在 `../backups/`，文件名含版本号与日期：

```bash
cd /opt/vllm-prefix-proxy/deploy
tar -C .. -cf - data deploy/.env | zstd -o ../backups/data.bak.0.1.0.$(date +%Y%m%d).tar.zst
```

恢复时从指定备份文件还原 `data/` 与 `.env`：

```bash
cd /opt/vllm-prefix-proxy/deploy
zstd -dc ../backups/data.bak.0.1.0.<日期>.tar.zst | sudo tar -C .. -xf -
```

### 6.2 数据库大版本变更

包内没有 PostgreSQL、MySQL、Redis 等有状态组件，不存在数据库主版本迁移与逻辑转储问题。代理本身无状态，vLLM 与 Mooncake 的持久数据由宿主机现有服务管理。

### 6.3 变更日志（0.1.0）

0.1.0 为全新交付形态，替换旧 `vllm-router` 部署；compose project 名由 `vllm-router` 改为 `vllm-prefix-proxy`，服务名由 `router` 改为 `proxy`，镜像名由 `vllm-router` 改为 `vllm-prefix-proxy`。升级前必须先停掉旧 `vllm-router` project，否则旧容器会继续占用 `30120`。

新增 `.env` 变量（格式、默认值与推荐值见第 5 节）：`APP_IMAGE`、`PROXY_HOST`、`PROXY_PORT`、`BACKEND_URL`、`PROBE_PATH`、`PROBE_TIMEOUT_SECS`、`COLD_PROMPT_MISS_TOKENS`、`SHORT_PROMPT_TOKENS`、`AFFINITY_MIN_HIT_TOKENS`、`LOG_LEVEL`。

从旧 `vllm-router` 部署迁移时，以下旧变量已废弃，必须在 `.env` 中删除对应行：`ROUTER_HOST`、`ROUTER_PORT`、`ROUTER_WORKERS`、`INTRA_NODE_DATA_PARALLEL_SIZE`、`CACHE_THRESHOLD`、`BALANCE_ABS_THRESHOLD`、`BALANCE_REL_THRESHOLD`、`EVICTION_INTERVAL_SECS`、`REQUEST_TIMEOUT_SECS`、`WORKER_STARTUP_TIMEOUT_SECS`、`HEALTH_CHECK_INTERVAL_SECS`、`PROMETHEUS_HOST`、`PROMETHEUS_PORT`、`ROUTER_API_KEY`。旧的 `--enable-scale-out` 补丁不再需要，vLLM 侧改为安装 `a2_prefix_probe` wheel 并在 `VLLM_PLUGINS` 中包含 `a2_prefix_probe`。挂载点与端口无变化；新增探针插件无宿主机端口；无有状态组件主版本变化。

### 6.4 升级

固定顺序：共存检查（第 4 节）→ 备份（6.1）→ 把新包放到项目根并解压覆盖 `deploy/` → 按新版 changelog 补齐 `.env` 并删除废弃变量 → 安装新版探针 wheel 并按需重启 vLLM（插件有变更时）→ `docker load` 新镜像 → 核对镜像 ID → `docker compose up -d --remove-orphans`。验证通过后再删除上一版的镜像 tar，先删后 load 会在 load 失败时失去旧包。

```bash
cd /opt/vllm-prefix-proxy
zstd -dc vllm-prefix-proxy-<新版本>.tar.zst | tar -xf - --strip-components=1 -C deploy/
cd deploy
# 按新版变更日志修改 .env（APP_IMAGE=vllm-prefix-proxy:<新版本> 及新增变量）
docker load -i images/vllm-prefix-proxy_<新版本>_linux_arm64.tar
docker image inspect --format '{{.Id}}' "$(grep '^APP_IMAGE=' .env | cut -d= -f2)"
docker compose up -d --remove-orphans
docker compose ps
```

核对 `docker image inspect` 输出与新版 `images/image-id.txt` 一致。`.env` 与 `data/` 不会被覆盖解压改写，按 changelog 只补新增变量、删除废弃变量。

若新版包含探针插件变更，在 vLLM 侧执行新版 `deploy/src/prefix_probe/install.sh` 安装新版 wheel 后重启 `a2-vllm.service`；`serve/serve.sh` 的 `VLLM_PLUGINS` 保持包含 `a2_prefix_probe`。

### 6.5 回滚

把旧版本发布包放回项目根，解压覆盖 `deploy/`（compose 与镜像 tar 随旧包恢复），将 `.env` 的 `APP_IMAGE` 指回旧版本并删除新版新增的变量，核对镜像 ID 确实是旧镜像后恢复备份并重启：

```bash
cd /opt/vllm-prefix-proxy
zstd -dc vllm-prefix-proxy-<旧版本>.tar.zst | tar -xf - --strip-components=1 -C deploy/
cd deploy
# 修改 .env：APP_IMAGE=vllm-prefix-proxy:<旧版本>，并按旧版 changelog 删除新版新增变量
docker image inspect --format '{{.Id}}' "$(grep '^APP_IMAGE=' .env | cut -d= -f2)"
zstd -dc ../backups/data.bak.<旧版本>.<日期>.tar.zst | sudo tar -C .. -xf -
docker compose up -d --remove-orphans
docker compose ps
```

若回滚同时回退探针插件，在 vLLM 侧用旧版 `src/prefix_probe/install.sh` 重新安装旧 wheel 后重启 `a2-vllm.service`。包内无有状态组件主版本变更，回滚不需要逻辑转储恢复。

### 6.6 备份清理

升级验证通过后，由用户决定是否删除旧备份包与旧镜像。删除 tag 后旧镜像失去名字，回滚将无从 load；确认新版本稳定且旧版本 tar 包已归档后再执行：

```bash
ls -lh /opt/vllm-prefix-proxy/backups/
rm -f /opt/vllm-prefix-proxy/backups/data.bak.<旧版本>.<日期>.tar.zst
docker rmi vllm-prefix-proxy:<旧版本>
rm -f /opt/vllm-prefix-proxy/deploy/images/vllm-prefix-proxy_<旧版本>_linux_arm64.tar*
```
