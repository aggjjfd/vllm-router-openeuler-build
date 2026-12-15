#!/usr/bin/env bash
set -euo pipefail

read -r -a workers <<< "${ROUTER_WORKERS:-http://127.0.0.1:8900}"
if [ "${#workers[@]}" -lt 1 ]; then
  echo "ROUTER_WORKERS is empty" >&2
  exit 1
fi

args=(
  --host "${ROUTER_HOST:-0.0.0.0}"
  --port "${ROUTER_PORT:-30120}"
  --policy cache_aware
  --worker-urls "${workers[@]}"
  --intra-node-data-parallel-size "${INTRA_NODE_DATA_PARALLEL_SIZE:-8}"
  --cache-threshold "${CACHE_THRESHOLD:-0.3}"
  --balance-abs-threshold "${BALANCE_ABS_THRESHOLD:-64}"
  --balance-rel-threshold "${BALANCE_REL_THRESHOLD:-1.5}"
  --eviction-interval-secs "${EVICTION_INTERVAL_SECS:-120}"
  --request-timeout-secs "${REQUEST_TIMEOUT_SECS:-1800}"
  --worker-startup-timeout-secs "${WORKER_STARTUP_TIMEOUT_SECS:-3600}"
  --health-check-interval-secs "${HEALTH_CHECK_INTERVAL_SECS:-60}"
  --prometheus-host "${PROMETHEUS_HOST:-127.0.0.1}"
  --prometheus-port "${PROMETHEUS_PORT:-29000}"
  --log-level "${LOG_LEVEL:-info}"
)

if [ -n "${ROUTER_API_KEY:-}" ]; then
  args+=(--api-key "${ROUTER_API_KEY}")
fi

exec vllm-router "${args[@]}"
