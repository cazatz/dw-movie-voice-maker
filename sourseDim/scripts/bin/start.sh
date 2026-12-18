#!/usr/bin/env bash
# ============================================================================
# start.sh —— 预检 → 启动 Worker → 启动 Web → 等健康检查 → 打印访问地址
# 全用户态，不依赖 sudo；端口 47613 被占用时自动切 47614，都被占用则报错退出。
# ============================================================================
set -uo pipefail
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=./_common.sh
. "$SELF_DIR/_common.sh"

say "== dwMovieVoiceMaker 启动 =="

# 1) 预检（失败即退出，不启动任何服务）
if ! bash "$SELF_DIR/doctor.sh"; then
  err "预检未通过，未启动任何服务"
  exit 1
fi

# 2) 已有进程在跑 → 提示并退出；只有一边存活 → 先清理再整体重启（M16）
WEB_PID="$(read_pid "$RUN/web.pid")"
WRK_PID="$(read_pid "$RUN/worker.pid")"
if pid_alive "$WEB_PID" && pid_alive "$WRK_PID"; then
  warn "服务已在运行（web=$WEB_PID worker=$WRK_PID），不重复启动"
  say "访问地址：http://${DWMV_HOST_HINT:-127.0.0.1}:$(effective_port)/"
  exit 0
elif pid_alive "$WEB_PID" || pid_alive "$WRK_PID"; then
  warn "检测到单边存活（web=$WEB_PID worker=$WRK_PID）：先清理残留进程，再整体重启"
  bash "$SELF_DIR/stop.sh" >/dev/null 2>&1 || true
  sleep 2
fi

# 3) 端口选择
P1="$(toml_get server.port 47613)"
P2="$(toml_get server.fallback_port 47614)"
if [ "$(port_busy "$P1")" = "free" ]; then
  PORT="$P1"
elif [ "$(port_busy "$P2")" = "free" ]; then
  warn "端口 $P1 被占用，改用备用端口 $P2"
  PORT="$P2"
else
  err "端口 $P1 与 $P2 都被占用，拒绝启动（不影响服务器上其他服务）"
  exit 2
fi
HOST="$(toml_get server.host '0.0.0.0')"

# 4) 启动期上游自检（TTS 极短探测；DWMV_SKIP_UPSTREAM_CHECK=1 可跳过）
if [ "${DWMV_SKIP_UPSTREAM_CHECK:-0}" != "1" ]; then
  say "-- 启动期上游自检（TTS 极短探测）--"
  PROBE="$(cd "$SRC" && "$PY" - <<'PY' 2>&1
import asyncio, json, sys
import httpx
from backend.app import config
from backend.app.services import aliyun

async def main():
    async with httpx.AsyncClient(timeout=httpx.Timeout(35.0)) as c:
        r = await aliyun.admin_test_target(c, "tts")
    print(json.dumps({"ok": r.get("ok"), "category": r.get("category"),
                      "http": r.get("http_status"), "hint": r.get("hint")},
                     ensure_ascii=False))

asyncio.run(main())
PY
)"
  printf '%s\n' "$PROBE" | tail -1
  if printf '%s' "$PROBE" | grep '"ok": true' >/dev/null; then
    ok "上游 TTS 探测通过"
  else
    CAT="$(printf '%s' "$PROBE" | "$PY" -c 'import json,sys
s=sys.stdin.read().strip().splitlines()[-1] if sys.stdin else ""
try:
    print(json.loads(s).get("category") or "UNKNOWN", end="")
except Exception:
    print("UNKNOWN", end="")' 2>/dev/null)"
    case "$CAT" in
      KEY_INVALID|UPSTREAM_AUTH_FAILED)
        err "API Key 无效或不属于该区域：请确认 [aliyun].region=cn（不打印 Key）"
        exit 3 ;;
      VOICE_NOT_REGISTERED)
        # voice-enrollment 403 / 音色未注册只提示，不拒绝启动，也不静默换音色
        warn "[tts].voice 未注册或复刻未开通（403）：服务照常启动；TTS 直出该音色可能失败，a23 请走 mode=cv + a23 音色条目" ;;
      *)
        warn "上游自检未通过（category=$CAT），服务仍会启动，但配音可能不可用" ;;
    esac
  fi
else
  warn "已跳过启动期上游自检（DWMV_SKIP_UPSTREAM_CHECK=1）"
fi

mkdir -p "$RUN" "$LOGS"

# 5) 启动 Worker
say "-- 启动 Worker --"
(cd "$SRC" && nohup "$PY" -m backend.app.worker >>"$LOGS/worker.log" 2>&1 &)
sleep 1
# $! 记到的是包装子 shell（比真实 python 小 1），改用 pgrep 取最新真实进程
WRK_PID="$(pgrep -n -f 'backend.app.worker' || true)"
printf '%s' "$WRK_PID" >"$RUN/worker.pid"
say "worker pid=$WRK_PID  日志=$LOGS/worker.log"

# 6) 启动 Web
say "-- 启动 Web --"
(cd "$SRC" && nohup "$PY" -m uvicorn backend.app.main:app \
   --host "$HOST" --port "$PORT" --no-access-log >>"$LOGS/web.log" 2>&1 &)
sleep 1
WEB_PID="$(pgrep -n -f "uvicorn backend.app.main:app.*--port $PORT" || true)"
printf '%s' "$WEB_PID" >"$RUN/web.pid"
printf '%s' "$PORT" >"$PORT_FILE"
say "web pid=$WEB_PID  port=$PORT  日志=$LOGS/web.log"

# 7) 等健康检查
say "-- 等待健康检查（最长 30 秒）--"
HEALTHY=0
for _ in $(seq 1 30); do
  if [ "$(health_ok "$PORT")" = "ok" ]; then HEALTHY=1; break; fi
  sleep 1
done
if [ "$HEALTHY" -ne 1 ]; then
  err "健康检查未通过，请查看 $LOGS/web.log"
  tail -20 "$LOGS/web.log" 2>/dev/null || true
  exit 5
fi
ok "健康检查通过"

# 8) 打印摘要
VOICE="$(toml_get tts.voice '')"
VKIND="$(toml_get tts.voice_kind 'preset')"
CV_ENABLED="$(toml_get cv.enabled false)"
say
say "==================== 启动完成 ===================="
say "访问地址   : http://${DWMV_HOST_HINT:-127.0.0.1}:${PORT}/"
say "健康检查   : http://127.0.0.1:${PORT}/api/v1/health"
say "接口文档   : http://127.0.0.1:${PORT}/api/v1/docs"
say "进程       : web=$WEB_PID worker=$WRK_PID"
say "日志       : $LOGS/web.log  $LOGS/worker.log"
if [ "$VKIND" = "cloned" ]; then
  say "当前音色   : $VOICE（cloned，产出 a23）"
else
  warn "当前音色   : $VOICE（preset 预置音色）—— **不是 a23**，界面会逐句明示"
fi
if [ "$CV_ENABLED" = "true" ]; then
  say "按句 CV    : 已启用（仅未改动的 ASR 句可用；可用性见 /api/v1/health 的 cv_available）"
else
  say "按句 CV    : 未启用"
fi
say "停止       : bash $SELF_DIR/stop.sh"
say "================================================="
exit 0
