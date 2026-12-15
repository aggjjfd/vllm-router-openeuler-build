# vllm-prefix-proxy

单机 vLLM-Ascend 0.30.0（DP8）前缀感知代理与探测插件，按 intranet-deploy 规则构建离线 Docker 部署包。代理根据 vLLM 的 GPU 前缀命中与 Mooncake 池命中做 rank 亲和、最小负载均衡与冷长请求拒绝；前缀真值由 vLLM 官方插件入口 `vllm.general_plugins` + `vllm.endpoint_plugins` 提供的 `a2_prefix_probe` 暴露。

构建：`make release`（需在 aarch64 且可用 docker 的机器上执行，或使用 GitHub Actions `build-vllm-prefix-proxy-docker`）。

部署说明见 [docs/deployment.md](docs/deployment.md)。
