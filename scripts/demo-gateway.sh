#!/usr/bin/env bash
# 演示「Runtime 换 transport」：同一套 Runtime/Policy/工具，车控走真实 C++ 进程边界。
# 用法: bash scripts/demo-gateway.sh [额外 CLI 参数]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

SOCK="${SOCK:-/tmp/cabinpilot.sock}"
BIN="gateway/build/cabinpilot-gateway"
LOG="${LOG:-/tmp/cabinpilot-gateway.log}"

if [ ! -x "$BIN" ]; then
  echo "先编译网关: make gateway" >&2
  exit 1
fi

"$BIN" --socket "$SOCK" --verbose > /dev/null 2>"$LOG" &
PID=$!
cleanup() {
  kill "$PID" 2>/dev/null || true
  wait "$PID" 2>/dev/null || true
}
trap cleanup EXIT

for _ in $(seq 1 100); do
  [ -S "$SOCK" ] && break
  sleep 0.05
done
if [ ! -S "$SOCK" ]; then
  echo "网关未启动，日志见 $LOG" >&2
  exit 1
fi

echo "▶ C++ 网关 PID=${PID} socket=${SOCK}（审计日志 ${LOG}）" >&2
.venv/bin/python -m cabinpilot.cli --demo --gateway unix "$@"
