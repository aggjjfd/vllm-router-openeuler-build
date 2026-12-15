# vllm-router-docker-build

使用 PyPI 官方 `vllm-router==0.1.17` Python 包构建 aarch64 Docker 镜像，并按 intranet-deploy 规则打包成离线部署包（镜像 tar、compose、`.env.example`、源码、部署说明、`--enable-scale-out` 补丁）。

构建：`make release`（需在 aarch64 且可用 docker 的机器上执行，或使用 GitHub Actions `build-vllm-router-docker`）。

部署说明见 [docs/deployment.md](docs/deployment.md)。
