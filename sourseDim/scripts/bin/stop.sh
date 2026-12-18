#!/usr/bin/env bash
# ============================================================================
# stop.sh —— 优雅停止（先 Web，再 Worker；20 秒超时后 SIGKILL）
# ============================================================================
set -uo pipefail
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=./_common.sh
. "$SELF_DIR/_common.sh"

say "== dwMovieVoiceMaker 停止 =="

stop_one() {
  local name="$1" file="$2"
  local pid
  pid="$(read_pid "$file")"
  if ! pid_alive "$pid"; then
    say "$name: 未运行"
    rm -f "$file"
    return 0
  fi
  say "$name: 发送 SIGTERM 给 pid=$pid"
  kill -TERM "$pid" 2>/dev/null || true
  local i=0
  while [ "$i" -lt 20 ]; do
    if ! pid_alive "$pid"; then break; fi
    sleep 1; i=$((i + 1))
  done
  if pid_alive "$pid"; then
    warn "$name: 20 秒未退出，SIGKILL"
    kill -KILL "$pid" 2>/dev/null || true
    sleep 1
  fi
  if pid_alive "$pid"; then
    err "$name: 仍存活（pid=$pid）"
  else
    ok "$name: 已停止"
    rm -f "$file"
  fi
}

stop_one web    "$RUN/web.pid"
stop_one worker "$RUN/worker.pid"

# 兜底清扫：仅匹配本项目专属命令行（其他用户用 app.main:app，不含 backend. 前缀），
# 防止历史版本 PID 记录偏差导致的残留进程。
pkill -TERM -f 'uvicorn backend.app.main:app' 2>/dev/null || true
pkill -TERM -f 'backend.app.worker' 2>/dev/null || true

rm -f "$PORT_FILE"

# 清理超过 24 小时的临时文件
if [ -d "$DATA/workspaces" ]; then
  find "$DATA/workspaces" -type f -path '*/tmp/*' -mmin +1440 -delete 2>/dev/null || true
  find "$DATA/tmp" -type f -mmin +1440 -delete 2>/dev/null || true
  say "已清理超过 24 小时的临时文件"
fi

say
say "最终状态："
bash "$SELF_DIR/status.sh" || true
