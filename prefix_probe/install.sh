#!/usr/bin/env bash
# 把 a2-prefix-probe wheel 装入 vLLM 运行时，并校验 vLLM 插件入口点。
set -euo pipefail

if [[ $# -ne 1 ]]; then
    printf '用法：%s <a2_prefix_probe-*.whl>\n' "$0" >&2
    exit 2
fi

a2_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
a2_venv="${A2_VENV:-$a2_root/.venv-030}"
a2_python="$a2_venv/bin/python"
wheel="$1"

[[ -x "$a2_python" ]] || { printf '\033[31m[安装]\033[0m 找不到 vLLM 运行时：%s\n' "$a2_python" >&2; exit 1; }
[[ -f "$wheel" ]] || { printf '\033[31m[安装]\033[0m 找不到 wheel：%s\n' "$wheel" >&2; exit 1; }

"$a2_python" - "$wheel" <<'PY'
import importlib.metadata
import pathlib
import shutil
import site
import sys
import zipfile

wheel = pathlib.Path(sys.argv[1])
site_dir = pathlib.Path(site.getsitepackages()[0])
for pattern in ("a2_prefix_probe", "a2_prefix_probe-*.dist-info"):
    for path in site_dir.glob(pattern):
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
with zipfile.ZipFile(wheel) as archive:
    for name in archive.namelist():
        if name.startswith("a2_prefix_probe/") or name.startswith("a2_prefix_probe-"):
            archive.extract(name, site_dir)

general = {ep.name for ep in importlib.metadata.entry_points(group="vllm.general_plugins")}
endpoint = {ep.name for ep in importlib.metadata.entry_points(group="vllm.endpoint_plugins")}
if "a2_prefix_probe" not in general or "a2_prefix_probe" not in endpoint:
    raise SystemExit(f"vLLM 插件入口点安装失败：general={general} endpoint={endpoint}")
print("a2_prefix_probe 插件已安装，entry points 校验通过")
PY

printf '\033[32m[安装]\033[0m a2-prefix-probe 已装入 %s；确认 serve.sh 的 VLLM_PLUGINS 含 a2_prefix_probe 后重启 vLLM。\n' "$a2_venv"
