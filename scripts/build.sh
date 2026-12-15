#!/usr/bin/env bash
set -euo pipefail

PKG_VERSION="${PKG_VERSION:-0.1.0}"
TARGET_ARCH="aarch64"
IMAGE="vllm-prefix-proxy:${PKG_VERSION}"
REPO_ROOT="$(pwd)"
WORK="${REPO_ROOT}/work"
DIST="${REPO_ROOT}/dist"
OUT_NAME="vllm-prefix-proxy-${PKG_VERSION}"
OUT="${WORK}/${OUT_NAME}"
ARCHIVE="${DIST}/${OUT_NAME}.tar.zst"
WHEEL="prefix_probe/dist/a2_prefix_probe-0.1.0-py3-none-any.whl"

if [ "$(uname -m)" != "${TARGET_ARCH}" ]; then
  echo "ERROR: must build on ${TARGET_ARCH}, got $(uname -m)" >&2
  exit 1
fi

if [ ! -f "${WHEEL}" ]; then
  echo "ERROR: missing probe wheel ${WHEEL}" >&2
  exit 1
fi

python3 - "${WHEEL}" <<'PY'
import sys
import zipfile

wheel = sys.argv[1]
with zipfile.ZipFile(wheel) as archive:
    entry_points = archive.read("a2_prefix_probe-0.1.0.dist-info/entry_points.txt").decode()
for group in ("vllm.general_plugins", "vllm.endpoint_plugins"):
    if group not in entry_points or "a2_prefix_probe" not in entry_points:
        raise SystemExit(f"ERROR: wheel missing entry point {group}")
PY

echo "=== environment ==="
docker version
df -h
mkdir -p "${WORK}" "${DIST}"
rm -rf "${OUT}" "${ARCHIVE}" "${ARCHIVE}.sha256"

echo "=== build image ${IMAGE} ==="
docker build -t "${IMAGE}" -f Dockerfile .

echo "=== smoke check import ==="
docker run --rm --entrypoint python "${IMAGE}" \
  -c "import sys; sys.path.insert(0, '/app'); import app; print('proxy import ok', app.PROBE_PATH)"

echo "=== smoke check health and routing ==="
cat > "${WORK}/smoke_backend.py" <<'PY'
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return None

    def _send(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"status": "ok"})
        else:
            self._send(404, {})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        if self.path == "/plugins/a2_prefix_probe/probe":
            self._send(200, {
                "prompt_tokens": 1000,
                "gpu_hits": [
                    {"rank": 0, "tokens": 0},
                    {"rank": 1, "tokens": 512},
                ],
                "pool": {
                    "total_tokens": 0,
                    "memory_tokens": 0,
                    "disk_tokens": 0,
                    "queried_tokens": 0,
                    "tier_supported": True,
                    "reason": "miss",
                },
            })
        else:
            rank = self.headers.get("X-Data-Parallel-Rank")
            self._send(200, {"rank": rank})


ThreadingHTTPServer(("127.0.0.1", 18901), Handler).serve_forever()
PY
cat > "${WORK}/smoke_check.py" <<'PY'
import json
import time
import urllib.request

for _ in range(30):
    try:
        with urllib.request.urlopen("http://127.0.0.1:18920/health", timeout=2) as response:
            if response.status == 200:
                break
    except Exception:
        time.sleep(1)
else:
    raise SystemExit("ERROR: proxy health check did not become ready")

request = urllib.request.Request(
    "http://127.0.0.1:18920/v1/chat/completions",
    data=json.dumps({"model": "smoke", "messages": [{"role": "user", "content": "hi"}]}).encode(),
    headers={"Content-Type": "application/json"},
    method="POST",
)
with urllib.request.urlopen(request, timeout=5) as response:
    payload = json.loads(response.read())
    rank_header = response.headers.get("X-Prefix-Proxy-Rank")
if payload.get("rank") != "1" or rank_header != "1":
    raise SystemExit(f"ERROR: unexpected smoke response {payload!r}, header={rank_header!r}")
print("smoke ok")
PY
python3 "${WORK}/smoke_backend.py" > "${WORK}/smoke-backend.log" 2>&1 &
SMOKE_BACKEND_PID=$!
cleanup() {
  kill "${SMOKE_BACKEND_PID}" 2>/dev/null || true
  docker rm -f vllm-prefix-proxy-smoke >/dev/null 2>&1 || true
}
trap cleanup EXIT
sleep 1
docker run -d --name vllm-prefix-proxy-smoke --network host \
  -e PROXY_PORT=18920 \
  -e BACKEND_URL=http://127.0.0.1:18901 \
  -e LOG_LEVEL=info \
  "${IMAGE}" >/dev/null
if ! python3 "${WORK}/smoke_check.py"; then
  echo "=== smoke container status ===" >&2
  docker ps -a >&2 || true
  echo "=== smoke container logs ===" >&2
  docker logs vllm-prefix-proxy-smoke >&2 2>&1 || true
  echo "=== smoke backend log ===" >&2
  cat "${WORK}/smoke-backend.log" >&2 || true
  exit 1
fi
docker logs vllm-prefix-proxy-smoke 2>&1 || true
cleanup
trap - EXIT

echo "=== package ==="
mkdir -p "${OUT}/images" "${OUT}/src/proxy" "${OUT}/src/prefix_probe/a2_prefix_probe" "${OUT}/src/prefix_probe/dist"
install -m 0644 Dockerfile "${OUT}/src/Dockerfile"
install -m 0644 proxy/app.py "${OUT}/src/proxy/app.py"
install -m 0644 prefix_probe/pyproject.toml "${OUT}/src/prefix_probe/pyproject.toml"
install -m 0755 prefix_probe/install.sh "${OUT}/src/prefix_probe/install.sh"
install -m 0644 prefix_probe/a2_prefix_probe/*.py "${OUT}/src/prefix_probe/a2_prefix_probe/"
install -m 0644 "${WHEEL}" "${OUT}/src/prefix_probe/dist/"
install -m 0644 docker-compose.yml "${OUT}/docker-compose.yml"
install -m 0644 .env.example "${OUT}/.env.example"
install -m 0644 docs/deployment.md "${OUT}/部署说明-${PKG_VERSION}.md"
docker run --rm --entrypoint python "${IMAGE}" -m pip freeze > "${WORK}/requirements.lock"
install -m 0644 "${WORK}/requirements.lock" "${OUT}/requirements.lock"

echo "=== validate compose ==="
docker compose -f "${OUT}/docker-compose.yml" --project-directory "${OUT}" \
  --env-file "${OUT}/.env.example" config > "${WORK}/compose-config.yml"
grep -q '^name: vllm-prefix-proxy$' "${WORK}/compose-config.yml"
grep -q "vllm-prefix-proxy:${PKG_VERSION}" "${WORK}/compose-config.yml"
if grep -Eq 'build:|container_name:|pull_policy:' "${OUT}/docker-compose.yml"; then
  echo "ERROR: compose contains forbidden directives" >&2
  exit 1
fi

echo "=== save image ==="
docker save -o "${OUT}/images/vllm-prefix-proxy_${PKG_VERSION}_linux_arm64.tar" "${IMAGE}"
docker image inspect --format '{{.Id}}' "${IMAGE}" > "${OUT}/images/image-id.txt"
(
  cd "${OUT}/images"
  sha256sum "vllm-prefix-proxy_${PKG_VERSION}_linux_arm64.tar" \
    > "vllm-prefix-proxy_${PKG_VERSION}_linux_arm64.tar.sha256"
)

echo "=== verify package contents ==="
if tar -C "${WORK}" -cf - "${OUT_NAME}" | tar -tf - | grep -E '(^|/)\.env$|(^|/)data(/|$)'; then
  echo "ERROR: package must not contain .env or data/" >&2
  exit 1
fi
for required in docker-compose.yml .env.example "部署说明-${PKG_VERSION}.md" requirements.lock \
  "images/vllm-prefix-proxy_${PKG_VERSION}_linux_arm64.tar" \
  "images/vllm-prefix-proxy_${PKG_VERSION}_linux_arm64.tar.sha256" \
  images/image-id.txt src/Dockerfile src/proxy/app.py \
  src/prefix_probe/install.sh src/prefix_probe/pyproject.toml \
  "src/prefix_probe/dist/a2_prefix_probe-0.1.0-py3-none-any.whl"; do
  if [ ! -e "${OUT}/${required}" ]; then
    echo "ERROR: package missing ${required}" >&2
    exit 1
  fi
done
for source_file in prefix_probe/a2_prefix_probe/*.py; do
  base="$(basename "${source_file}")"
  cmp "${source_file}" "${OUT}/src/prefix_probe/a2_prefix_probe/${base}"
done

echo "=== archive ==="
tar -C "${WORK}" -cf - "${OUT_NAME}" | zstd -T0 -o "${ARCHIVE}"
(
  cd "${DIST}"
  sha256sum "${OUT_NAME}.tar.zst" > "${OUT_NAME}.tar.zst.sha256"
)
ls -lh "${ARCHIVE}"
cat "${ARCHIVE}.sha256"
