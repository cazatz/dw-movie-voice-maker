#!/usr/bin/env bash
# ============================================================================
# logs.sh —— 查看/跟随日志
# 用法：logs.sh [web|worker] [-f] [行数]
# ============================================================================
set -uo pipefail
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=./_common.sh
. "$SELF_DIR/_common.sh"

WHICH="${1:-web}"
FOLLOW=0
LINES=80
shift || true
while [ $# -gt 0 ]; do
  case "$1" in
    -f|--follow) FOLLOW=1 ;;
    *) LINES="$1" ;;
  esac
  shift
done

case "$WHICH" in
  web)    F="$LOGS/web.log" ;;
  worker) F="$LOGS/worker.log" ;;
  *) err "未知日志：$WHICH（可选 web / worker）"; exit 1 ;;
esac

if [ ! -f "$F" ]; then
  warn "日志不存在：$F"
  exit 0
fi

say "== $F =="
if [ "$FOLLOW" -eq 1 ]; then
  tail -n "$LINES" -f "$F"
else
  tail -n "$LINES" "$F"
fi
