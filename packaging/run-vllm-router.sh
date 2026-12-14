#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
bin="${root}/vllm-router"

read -r -a workers <<< "${ROUTER_WORKERS:-http://127.0.0.1:8900 http://68.246.84.190:8900}"
if [ "${#workers[@]}" -lt 1 ]; then
  echo "ROUTER_WORKERS is empty" >&2
  exit 1
fi

args=(
  --host "${ROUTER_HOST:-0.0.0.0}"
  --port "${ROUTER_PORT:-30120}"
  --policy cache_aware
  --worker-urls "${workers[@]}"
  --cache-threshold "${CACHE_THRESHOLD:-0.3}"
  --balance-abs-threshold "${BALANCE_ABS_THRESHOLD:-64}"
  --balance-rel-threshold "${BALANCE_REL_THRESHOLD:-1.5}"
  --prefix-preparation-timeout-ms "${PREFIX_PREPARATION_TIMEOUT_MS:-2000}"
  --eviction-interval "${EVICTION_INTERVAL_SECS:-120}"
  --prometheus-host "${PROMETHEUS_HOST:-127.0.0.1}"
  --prometheus-port "${PROMETHEUS_PORT:-29000}"
  --health-check-interval-secs "${HEALTH_CHECK_INTERVAL_SECS:-60}"
)

if [ -n "${ROUTER_API_KEY:-}" ]; then
  args+=(--api-key "${ROUTER_API_KEY}")
fi
if [ -n "${SESSION_AFFINITY:-}" ]; then
  args+=(--session-affinity "${SESSION_AFFINITY}")
fi
if [ -n "${SESSION_AFFINITY_TTL_SECS:-}" ]; then
  args+=(--session-affinity-ttl-secs "${SESSION_AFFINITY_TTL_SECS}")
fi

export RUST_LOG="${RUST_LOG:-info}"
exec "${bin}" "${args[@]}"
