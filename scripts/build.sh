#!/usr/bin/env bash
set -euo pipefail

PKG_VERSION="${PKG_VERSION:-0.1.17}"
TARGET_ARCH="aarch64"
IMAGE="vllm-router:${PKG_VERSION}"
REPO_ROOT="$(pwd)"
WORK="${REPO_ROOT}/work"
DIST="${REPO_ROOT}/dist"
OUT_NAME="vllm-router-${PKG_VERSION}"
OUT="${WORK}/${OUT_NAME}"
ARCHIVE="${DIST}/${OUT_NAME}-docker-${TARGET_ARCH}.tar.zst"

if [ "$(uname -m)" != "${TARGET_ARCH}" ]; then
  echo "ERROR: must build on ${TARGET_ARCH}, got $(uname -m)" >&2
  exit 1
fi

echo "=== environment ==="
docker version
df -h
mkdir -p "${WORK}" "${DIST}"
rm -rf "${OUT}" "${ARCHIVE}" "${ARCHIVE}.sha256"

echo "=== build image ${IMAGE} ==="
docker build \
  --build-arg "VLLM_ROUTER_VERSION=${PKG_VERSION}" \
  -t "${IMAGE}" \
  -f Dockerfile \
  .

echo "=== smoke check imports ==="
docker run --rm --entrypoint python "${IMAGE}" \
  -c "import vllm_router, vllm_router_rs; print('vllm-router', vllm_router.__version__)"
docker run --rm --entrypoint vllm-router "${IMAGE}" --help >/dev/null

echo "=== smoke check entrypoint and health ==="
SMOKE_DIR="${WORK}/smoke-worker"
rm -rf "${SMOKE_DIR}"
mkdir -p "${SMOKE_DIR}"
: > "${SMOKE_DIR}/health"
python3 -m http.server 18900 --bind 127.0.0.1 --directory "${SMOKE_DIR}" \
  > "${WORK}/smoke-worker.log" 2>&1 &
SMOKE_PID=$!
cleanup() {
  kill "${SMOKE_PID}" 2>/dev/null || true
  docker rm -f vllm-router-smoke >/dev/null 2>&1 || true
}
trap cleanup EXIT
sleep 1
docker run -d --name vllm-router-smoke --network host \
  -e ROUTER_WORKERS=http://127.0.0.1:18900 \
  -e ROUTER_PORT=30120 \
  -e PROMETHEUS_PORT=29000 \
  -e INTRA_NODE_DATA_PARALLEL_SIZE=8 \
  -e WORKER_STARTUP_TIMEOUT_SECS=15 \
  "${IMAGE}" >/dev/null
healthy=0
for _ in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:30120/health >/dev/null 2>&1; then
    healthy=1
    break
  fi
  sleep 1
done
docker logs vllm-router-smoke 2>&1 || true
if [ "${healthy}" != "1" ]; then
  echo "ERROR: smoke health check failed" >&2
  exit 1
fi
cleanup
trap - EXIT

echo "=== fetch source ==="
curl -fsSL --retry 3 -o "${WORK}/vllm_router-${PKG_VERSION}.tar.gz" \
  "https://files.pythonhosted.org/packages/source/v/vllm-router/vllm_router-${PKG_VERSION}.tar.gz"

echo "=== package ==="
mkdir -p "${OUT}/images" "${OUT}/src" "${OUT}/patches"
tar -xzf "${WORK}/vllm_router-${PKG_VERSION}.tar.gz" -C "${OUT}/src" --strip-components=1
install -m 0644 Dockerfile "${OUT}/src/Dockerfile"
mkdir -p "${OUT}/src/packaging"
install -m 0755 packaging/run-vllm-router.sh "${OUT}/src/packaging/run-vllm-router.sh"
cp packaging/docker-compose.yml "${OUT}/docker-compose.yml"
cp packaging/vllm-router.env.example "${OUT}/.env.example"
cp docs/deployment.md "${OUT}/部署说明-${PKG_VERSION}.md"
cp packaging/patches/*.patch "${OUT}/patches/"
docker run --rm --entrypoint python "${IMAGE}" -m pip freeze > "${OUT}/requirements.lock"

echo "=== save image ==="
docker save -o "${OUT}/images/vllm-router_${PKG_VERSION}_linux_arm64.tar" "${IMAGE}"
docker image inspect --format '{{.Id}}' "${IMAGE}" > "${OUT}/images/image-id.txt"
sha256sum "${OUT}/images/vllm-router_${PKG_VERSION}_linux_arm64.tar" \
  > "${OUT}/images/vllm-router_${PKG_VERSION}_linux_arm64.tar.sha256"

echo "=== verify package contents ==="
if tar -C "${WORK}" -cf - "${OUT_NAME}" | tar -tf - | grep -E '(^|/)\.env$|(^|/)data(/|$)'; then
  echo "ERROR: package must not contain .env or data/" >&2
  exit 1
fi
for required in docker-compose.yml .env.example "部署说明-${PKG_VERSION}.md" \
  "images/vllm-router_${PKG_VERSION}_linux_arm64.tar" \
  "patches/serve-enable-scale-out.patch" requirements.lock src/Cargo.toml; do
  if [ ! -e "${OUT}/${required}" ]; then
    echo "ERROR: package missing ${required}" >&2
    exit 1
  fi
done

echo "=== archive ==="
tar -C "${WORK}" -cf - "${OUT_NAME}" | zstd -T0 -o "${ARCHIVE}"
sha256sum "${ARCHIVE}" > "${ARCHIVE}.sha256"
ls -lh "${ARCHIVE}"
cat "${ARCHIVE}.sha256"
