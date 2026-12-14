#!/usr/bin/env bash
set -euo pipefail

VLLM_ROUTER_COMMIT="${VLLM_ROUTER_COMMIT:?VLLM_ROUTER_COMMIT is required}"
PKG_VERSION="${PKG_VERSION:-0.1.18}"
TARGET_ARCH="aarch64"
REPO_ROOT="$(pwd)"
WORK="${REPO_ROOT}/work"
OUT_ROOT="${REPO_ROOT}/dist"
OUT_NAME="vllm-router-${PKG_VERSION}-openeuler-22.03-sp4-${TARGET_ARCH}"
OUT="${OUT_ROOT}/${OUT_NAME}"

echo "=== toolchain ==="
if ! command -v cargo >/dev/null 2>&1; then
  curl -fsSL --retry 3 https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain stable
  # shellcheck disable=SC1091
  source "$HOME/.cargo/env"
fi
cargo --version
rustc --version
cmake --version | head -1
protoc --version

mkdir -p "${WORK}"
echo "=== fetch vllm-router ${VLLM_ROUTER_COMMIT} ==="
rm -rf "${WORK}/router"
mkdir -p "${WORK}/router"
curl -fsSL --retry 3 -o "${WORK}/router.tar.gz" \
  "https://codeload.github.com/vllm-project/router/tar.gz/${VLLM_ROUTER_COMMIT}"
tar -xzf "${WORK}/router.tar.gz" -C "${WORK}/router" --strip-components=1

echo "=== build vllm-router ==="
cd "${WORK}/router"
export CARGO_NET_GIT_FETCH_WITH_CLI=true
cargo build --release --locked --bin vllm-router -j"$(nproc)"
"${WORK}/router/target/release/vllm-router" --version

echo "=== package ==="
rm -rf "${OUT}" "${OUT_ROOT}/${OUT_NAME}.tar.zst"
mkdir -p "${OUT}/src" "${OUT}/patches"
install -m 0755 "${WORK}/router/target/release/vllm-router" "${OUT}/vllm-router"
cp -a "${WORK}/router/." "${OUT}/src/"
rm -rf "${OUT}/src/.git" "${OUT}/src/target"
cp "${REPO_ROOT}/packaging/run-vllm-router.sh" "${OUT}/run-vllm-router.sh"
chmod 0755 "${OUT}/run-vllm-router.sh"
cp "${REPO_ROOT}/packaging/vllm-router.env.example" "${OUT}/vllm-router.env.example"
cp "${REPO_ROOT}/packaging/vllm-router.service" "${OUT}/a2-vllm-router.service"
cp "${REPO_ROOT}/packaging/patches/." "${OUT}/patches/"
cp "${REPO_ROOT}/docs/deployment.md" "${OUT}/部署说明-${PKG_VERSION}.md"
cp "${WORK}/router/LICENSE" "${OUT}/"

declare -A copied=()
is_system_lib() {
  case "$(basename "$1")" in
    libc.so.*|libm.so.*|libdl.so.*|libpthread.so.*|librt.so.*|libresolv.so.*|libutil.so.*|libnss_*.so.*|ld-linux*.so.*|linux-vdso.so.*)
      return 0 ;;
    *)
      return 1 ;;
  esac
}

copy_deps() {
  local f="$1"
  while IFS= read -r line; do
    local dep=""
    if [[ "$line" == *"=>"* ]]; then
      dep="${line#*=> }"
    else
      dep="${line}"
    fi
    dep="${dep%% (*}"
    dep="${dep%% *}"
    [[ "${dep}" == /* ]] || continue
    [[ -f "${dep}" ]] || continue
    if is_system_lib "${dep}"; then
      continue
    fi
    local base
    base="$(basename "${dep}")"
    if [[ -n "${copied[${base}]:-}" ]]; then
      continue
    fi
    copied["${base}"]=1
    cp -L "${dep}" "${OUT}/${base}"
    copy_deps "${dep}"
  done < <(ldd "${f}" 2>/dev/null || true)
}

copy_deps "${OUT}/vllm-router"

echo "=== swap in OpenEuler 22.03 SP4 gcc-toolset-12 C++ runtime ==="
OE_LIB_ROOT="${WORK}/oe-libs"
mkdir -p "${OE_LIB_ROOT}/extract"
for pkg in gcc-toolset-12-libstdc++-12.3.1-18.oe2203sp4 gcc-toolset-12-libgcc-12.3.1-18.oe2203sp4; do
  curl -fsSL --retry 3 -o "${OE_LIB_ROOT}/${pkg}.${TARGET_ARCH}.rpm" \
    "https://repo.openeuler.org/openEuler-22.03-LTS-SP4/EPOL/main/${TARGET_ARCH}/Packages/${pkg}.${TARGET_ARCH}.rpm"
done
(
  cd "${OE_LIB_ROOT}/extract"
  bsdtar -xf "../gcc-toolset-12-libstdc++-12.3.1-18.oe2203sp4.${TARGET_ARCH}.rpm"
  bsdtar -xf "../gcc-toolset-12-libgcc-12.3.1-18.oe2203sp4.${TARGET_ARCH}.rpm"
)
OE_LIBDIR="${OE_LIB_ROOT}/extract/opt/openEuler/gcc-toolset-12/root/usr/lib64"
if [ -f "${OUT}/libstdc++.so.6" ] || [ -f "${OUT}/libgcc_s.so.1" ]; then
  cp -L "${OE_LIBDIR}/libstdc++.so.6" "${OUT}/libstdc++.so.6"
  cp -L "${OE_LIBDIR}/libgcc_s.so.1" "${OUT}/libgcc_s.so.1"
fi

echo "=== patch rpath to \$ORIGIN ==="
while IFS= read -r f; do
  if file -b "${f}" | grep -q '^ELF'; then
    patchelf --set-rpath '$ORIGIN' --force-rpath "${f}"
  fi
done < <(find "${OUT}" -maxdepth 1 -type f)

echo "=== verify runtime linkage ==="
ldd "${OUT}/vllm-router"
if ldd "${OUT}/vllm-router" | grep -q 'not found'; then
  echo "unresolved shared library dependency" >&2
  exit 1
fi
readelf -d "${OUT}/vllm-router" | grep -E 'RPATH|RUNPATH' || true

echo "=== glibc symbol versions in bundle ==="
for f in "${OUT}/vllm-router" "${OUT}"/*.so*; do
  [ -f "${f}" ] || continue
  case "$(basename "${f}")" in
    libc.so.*|libm.so.*|ld-linux*) continue ;;
  esac
  maxver="$(objdump -T "${f}" 2>/dev/null | grep -o 'GLIBC_[0-9][0-9.]*' | sort -Vu | tail -n1 || true)"
  printf '%-55s %s\n' "$(basename "${f}")" "${maxver:-none}"
  if [ -n "${maxver}" ] && [ "$(printf '%s\n' GLIBC_2.34 "${maxver}" | sort -V | tail -n1)" != "GLIBC_2.34" ]; then
    echo "ERROR: $(basename "${f}") requires ${maxver} > OpenEuler 22.03 SP4 glibc 2.34" >&2
    exit 1
  fi
done

echo "=== smoke run ==="
(cd "${OUT}" && env -u LD_LIBRARY_PATH ./vllm-router --version)

echo "=== archive ==="
tar -C "${OUT_ROOT}" -cf - "${OUT_NAME}" | zstd -T0 -o "${OUT_ROOT}/${OUT_NAME}.tar.zst"
ls -lh "${OUT_ROOT}/${OUT_NAME}.tar.zst"
