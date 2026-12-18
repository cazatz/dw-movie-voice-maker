#!/usr/bin/env bash
# ============================================================================
# status.sh —— 进程状态、端口监听、磁盘占用、最近错误
# ============================================================================
set -uo pipefail
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=./_common.sh
. "$SELF_DIR/_common.sh"

say "== dwMovieVoiceMaker 状态 =="

WEB_PID="$(read_pid "$RUN/web.pid")"
WRK_PID="$(read_pid "$RUN/worker.pid")"
PORT="$(effective_port)"

if pid_alive "$WEB_PID"; then ok "web    运行中 pid=$WEB_PID"; else warn "web    未运行"; fi
if pid_alive "$WRK_PID"; then ok "worker 运行中 pid=$WRK_PID"; else warn "worker 未运行"; fi

if [ -n "$PORT" ]; then
  if [ "$(port_busy "$PORT")" = "busy" ]; then ok "端口 $PORT 已在监听"; else warn "端口 $PORT 未监听"; fi
fi

if [ -n "$PORT" ] && [ "$(health_ok "$PORT")" = "ok" ]; then
  say "-- /api/v1/health --"
  health_json "$PORT" | "$PY" -c 'import json,sys
d = json.load(sys.stdin)
print(json.dumps(d, ensure_ascii=False, indent=2))' 2>/dev/null || true
else
  warn "健康检查不可用"
fi

say "-- 磁盘 --"
df -h "$INST" 2>/dev/null | tail -2 || true
if [ -d "$DATA" ]; then
  du -sh "$DATA" 2>/dev/null || true
fi

say "-- 最近错误（web.log 尾部含 ERROR/Traceback 的行）--"
if [ -f "$LOGS/web.log" ]; then
  grep -nE "ERROR|Traceback|unhandled" "$LOGS/web.log" 2>/dev/null | tail -5 || say "（无）"
else
  say "（无日志）"
fi
say "-- 最近错误（worker.log）--"
if [ -f "$LOGS/worker.log" ]; then
  grep -nE "ERROR|Traceback|crashed" "$LOGS/worker.log" 2>/dev/null | tail -5 || say "（无）"
else
  say "（无日志）"
fi

say "-- 队列 --"
if [ -f "$DATA/db/app.db" ]; then
  "$PY" - "$DATA/db/app.db" <<'PY' 2>/dev/null || true
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
try:
    rows = c.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status").fetchall()
    print("  " + "  ".join("%s=%d" % (s, n) for s, n in rows) if rows else "  （空）")
except Exception as e:
    print("  读取失败：%s" % e)
PY
else
  say "  （数据库尚未创建）"
fi
