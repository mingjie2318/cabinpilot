#!/usr/bin/env bash
# 断点恢复演示：两种崩溃时机，验证「不重复副作用 + 能继续做完」。
#
#   1. after-result：工具执行完、结果已落库后被杀 → 恢复时直接复用结果
#   2. after-intent：intent 已落库、还没执行就被杀 → 恢复时幂等重放
#
# 用真实 C++ 网关计数，证明网关侧收到的命令数正好等于「逻辑上该执行的次数」。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

PY=".venv/bin/python"
BIN="gateway/build/cabinpilot-gateway"
SOCK="/tmp/cp-recover.sock"
LOG="/tmp/cp-recover-gateway.log"

[ -x "$BIN" ] || make -s gateway

"$BIN" --socket "$SOCK" --verbose > /dev/null 2>"$LOG" &
GW_PID=$!
cleanup() {
  kill "$GW_PID" 2>/dev/null || true
  wait "$GW_PID" 2>/dev/null || true
}
trap cleanup EXIT
for _ in $(seq 1 100); do [ -S "$SOCK" ] && break; sleep 0.05; done
: >"$LOG"

echo "▶ C++ 网关 PID=${GW_PID} socket=${SOCK}"
FAIL=0

for MODE in after-result after-intent; do
  DB="/tmp/cp-recover-$(date +%s%N)-$MODE.db"
  echo
  echo "================ 场景：${MODE} ================"
  OUT="$("$PY" scripts/recovery_demo.py run --db "$DB" --socket "$SOCK" \
        --crash-after 1 --crash-mode "$MODE" 2>/dev/null || true)"
  RUN_ID="$(printf '%s\n' "$OUT" | sed -n 's/^RUN_ID=//p' | head -1)"
  if [ -z "$RUN_ID" ]; then
    echo "✘ 没拿到 RUN_ID，输出：$OUT"
    FAIL=1
    continue
  fi
  echo "  进程 1 在 ${MODE} 处被 kill -9（run_id=${RUN_ID}），库里的状态："
  "$PY" - "$DB" "$RUN_ID" <<'PYEOF'
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
row = conn.execute("SELECT status, state FROM runs WHERE run_id = ?", (sys.argv[2],)).fetchone()
calls = conn.execute(
    "SELECT tool, status, (finished_at IS NULL) AS in_flight FROM tool_calls WHERE run_id = ? ORDER BY started_at",
    (sys.argv[2],),
).fetchall()
print(f"    run.status={row[0]} state={row[1]}")
for tool, status, in_flight in calls:
    print(f"    tool_calls: {tool:<20} status={status:<8} in_flight={bool(in_flight)}")
PYEOF

  echo "  → 进程 2 从 checkpoint 恢复："
  "$PY" scripts/recovery_demo.py resume --db "$DB" --socket "$SOCK" \
        --run-id "$RUN_ID" --force
done

echo
echo "================ 网关侧实际执行次数 ================"
SET_AC=$(grep -c '"cmd":"set_ac"' "$LOG" || true)
SET_FAN=$(grep -c '"cmd":"set_fan"' "$LOG" || true)
echo "  set_ac  : $SET_AC 次（两个场景各 1 次，说明恢复没有重复副作用）"
echo "  set_fan : $SET_FAN 次"

if [ "$SET_AC" != "2" ] || [ "$SET_FAN" != "2" ]; then
  echo "✘ 副作用次数不对：期望各 2 次"
  FAIL=1
else
  echo "✔ 通过：崩溃恢复没有重复执行，且任务都做完了"
fi
exit "$FAIL"
