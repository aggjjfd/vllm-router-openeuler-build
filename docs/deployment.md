# vLLM Router cache_aware 部署说明（0.1.18）

适用系统：OpenEuler 22.03 LTS SP4 aarch64。部署形态：A/B 两台独立 vLLM-Ascend 0.30.0 实例（每台 8900），只在 A 机运行 `vllm-router`，对外保持 30120 入口，按 `cache_aware` 策略在前缀命中与最小负载之间分流；不使用 Conductor sidecar，不依赖 Mooncake KV 事件。

## 1. 组件与端口

| 组件 | 进程 | 端口 | 说明 |
| --- | --- | --- | --- |
| vLLM Router HTTP | `vllm-router`（仅 A） | `30120/tcp` | 对外统一入口，仅 HTTP |
| vLLM Router 指标 | `vllm-router`（仅 A） | `127.0.0.1:29000/tcp` | Prometheus `/metrics` |
| vLLM A | `a2-vllm.service` | `0.0.0.0:8900` | A 本机 worker |
| vLLM B | `a2-vllm.service` | `0.0.0.0:8900` | B 只允许 A 直连访问 8900 |

路由器与 worker 间走普通 HTTP；启动后不访问互联网。`cache_aware` 需要 worker 提供 tokenize/render 能力，vLLM-Ascend 0.30.0 必须加 `--enable-scale-out`，否则 router 记 `preparation_unavailable` 并退化为纯最小负载路由。

## 2. 目录布局

```text
/opt/vllm-router/                                  # 项目根（可换，同步改 unit 路径）
├── vllm-router-0.1.18-openeuler-22.03-sp4-aarch64.tar.zst
├── deploy/
│   ├── vllm-router
│   ├── *.so*                                      # 随包运行时库，RPATH=$ORIGIN
│   ├── run-vllm-router.sh
│   ├── vllm-router.env.example
│   ├── a2-vllm-router.service
│   ├── patches/serve-enable-scale-out.patch
│   ├── src/                                        # vllm-router 0.1.18 源码（含 Cargo.lock）
│   ├── LICENSE
│   └── 部署说明-0.1.18.md
├── data/
└── backups/
```

`deploy/` 归 root 所有、服务用户只读；用户配置 `deploy/vllm-router.env` 不进发布包，升级覆盖解压时保留。

## 3. 首次部署

以下在 A 机执行（B 机不需要部署 router）。

1. 建立固定 UID 用户（示例 1501，可换未占用值但全局统一）与目录：

```bash
sudo groupadd -g 1501 vllm-router
sudo useradd -u 1501 -g 1501 -r -s /sbin/nologin -d /opt/vllm-router vllm-router
sudo install -d -m 0755 /opt/vllm-router/{deploy,data,backups}
sudo chown -R 1501:1501 /opt/vllm-router/data
```

2. 将发布包放到项目根并解压到 `deploy/`：

```bash
cd /opt/vllm-router
zstd -dc vllm-router-0.1.18-openeuler-22.03-sp4-aarch64.tar.zst \
  | tar -xf - --strip-components=1 -C deploy/
```

3. 安装 systemd unit：

```bash
sudo install -m 0644 deploy/a2-vllm-router.service /etc/systemd/system/a2-vllm-router.service
```

4. 生成并填写 `vllm-router.env`：

```bash
cd /opt/vllm-router/deploy
cp vllm-router.env.example vllm-router.env
# 至少修改 ROUTER_WORKERS 中的 B 地址
```

关键变量（其余见 `vllm-router.env.example`）：

- `ROUTER_WORKERS`：空格分隔的 worker URL，A 本机 + B 直连地址，例如 `http://127.0.0.1:8900 http://68.246.84.190:8900`。
- `ROUTER_PORT`：默认 `30120`，替换旧 `a2-standalone-proxy` 的入口端口。
- `PREFIX_PREPARATION_TIMEOUT_MS`：默认 `2000`，繁忙时 render/tokenize 准备 token 的超时。
- `ROUTER_API_KEY`：仅当 worker 要求 Bearer 鉴权且 router 的探测请求需要鉴权时填写。
- `SESSION_AFFINITY`：默认关闭；需要硬粘性时设为 `hard`，客户端需使用 `X-Session-ID`、`session_id` 或 `session_params.session_id`。

5. 给 vLLM worker 打开 render 端点（本机仓修改，再同步到 A/B）：

```bash
cd ~/works/deepseek-v4-flash-atlas-a2
git apply /opt/vllm-router/deploy/patches/serve-enable-scale-out.patch
# 提交后按仓库同步纪律推送
bash scripts/sync.sh --dry
bash scripts/sync.sh
```

同步后重启 A、B 的 `a2-vllm.service`（冷启动约 28–30 分钟，错开重启，等 `/health` 通过）。这一步只是给 `vllm serve` 增加 `--enable-scale-out`，不需要改 Mooncake、哈希算法或 KV 事件配置。

6. 停用旧代理并启动 router（仅 A）：

```bash
sudo systemctl disable --now a2-standalone-proxy.service
sudo systemctl daemon-reload
sudo systemctl enable --now a2-vllm-router.service
```

7. 验证：

```bash
systemctl status a2-vllm-router --no-pager
journalctl -u a2-vllm-router -n 100 --no-pager
curl -fsS http://127.0.0.1:30120/health
curl -fsS http://127.0.0.1:29000/metrics | grep -E 'vllm_router_(active_workers|prefix_routing_decisions_total|kv_routing_inputs_total)'
```

先等 A、B 的 `8900/health` 都通过，再看 router 日志/指标。发几组相同前缀请求后确认 `vllm_router_kv_routing_inputs_total{transport="http",result="render"}` 增长（出现 `missing_tokens`、`preparation_unavailable`、`render_unavailable` 说明 worker 的 render 未生效或超时），并确认 `vllm_router_prefix_routing_decisions_total{policy="cache_aware",outcome="prefix_hit"}` 有计数。

## 4. 同机共存检查（首次部署与升级前）

```bash
systemctl list-units --all --type=service | grep -E 'a2-vllm-router|a2-standalone-proxy'
ss -lntp | grep -E ':(30120|29000|8900)\b'
ls -ld /opt/vllm-router/{deploy,data,backups}
```

`a2-vllm-router` 与旧 `a2-standalone-proxy` 不能同时占用 30120；确认旧代理已禁用且无残留进程。B 不跑 router，保留原有防火墙规则即可。

## 5. 备份、升级与回滚

升级前在 `deploy/` 内备份配置：

```bash
mkdir -p ../backups
(cd .. && tar -cf - data deploy/vllm-router.env) \
  | zstd -o ../backups/vllm-router.bak.0.1.18.$(date +%Y%m%d).tar.zst
```

升级固定顺序：共存检查 → 备份 → 停服务 → 解压新包覆盖 `deploy/`（不删 `vllm-router.env`）→ 对照新版 `vllm-router.env.example` 补变量 → 若 unit 有变化重新 install → `daemon-reload` → `start` → 验证 `/health` 与指标。

回滚：停服务，解压旧版本包覆盖 `deploy/`，恢复升级前的 `vllm-router.env` 与需要时的 `data/`，重新安装旧 unit，`daemon-reload` 后启动验证。若需要退回自定义代理：停用 `a2-vllm-router`，重新启用 `a2-standalone-proxy`。

## 6. 变更日志（v1 基线）

`vllm-router.env` 变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `ROUTER_HOST` / `ROUTER_PORT` | `0.0.0.0` / `30120` | 对外监听地址与端口 |
| `ROUTER_WORKERS` | 本机 + B 地址 | 空格分隔的后端 worker URL |
| `ROUTER_API_KEY` | 空 | 可选，router 探测 worker 的 Bearer key |
| `CACHE_THRESHOLD` | `0.3` | 前缀命中率阈值 |
| `BALANCE_ABS_THRESHOLD` | `64` | 负载绝对差阈值 |
| `BALANCE_REL_THRESHOLD` | `1.5` | 负载相对比阈值 |
| `PREFIX_PREPARATION_TIMEOUT_MS` | `2000` | render/tokenize 准备超时（毫秒） |
| `EVICTION_INTERVAL_SECS` | `120` | 近似前缀树清理间隔 |
| `SESSION_AFFINITY` | 空（关闭） | `hard` 开启硬会话粘性 |
| `SESSION_AFFINITY_TTL_SECS` | `7200` | 硬粘性空闲过期秒数 |
| `PROMETHEUS_HOST` / `PROMETHEUS_PORT` | `127.0.0.1` / `29000` | 指标监听 |
| `HEALTH_CHECK_INTERVAL_SECS` | `60` | worker 健康检查间隔 |
| `RUST_LOG` | `info` | 日志级别 |

不再需要 Conductor、Mooncake master 的 `--enable_kv_events` 参数和 vLLM 的 `--kv-events-config`；不要混用旧 KV 事件配置做依赖。
