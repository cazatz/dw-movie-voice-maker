#!/usr/bin/env bash
# ============================================================================
# dwMovieVoiceMaker —— 公共函数（被 doctor/start/stop/status/logs 共同 source）
# 全部用户态，不依赖 sudo。
# ============================================================================

BASE="${DWMV_BASE:-/home/public/cazat/dwMovieVoiceMaker}"
SRC="$BASE/sourseDim"
INST="$BASE/instance"
CONF="$INST/conf"
RUN="$INST/runtime"
LOGS="$INST/logs"
APP_TOML="$CONF/app.toml"
SECRETS="$CONF/secrets.env"
DATA="$INST/data"
PORT_FILE="$RUN/port"

# ---- 选 Python：优先专用 env，回落系统 python3（只读使用，不装包）----
if [ -x "$INST/envs/web/bin/python" ]; then
  PY="$INST/envs/web/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PY="$(command -v python3)"
else
  PY="$(command -v python)"
fi

# ---- 颜色（有 tty 才用）----
if [ -t 1 ]; then
  C_OK=$'\033[32m'; C_WARN=$'\033[33m'; C_ERR=$'\033[31m'; C_OFF=$'\033[0m'
else
  C_OK=''; C_WARN=''; C_ERR=''; C_OFF=''
fi

say()  { printf '%s\n' "$*"; }
ok()   { printf '%s[ OK ]%s %s\n' "$C_OK" "$C_OFF" "$*"; }
warn() { printf '%s[WARN]%s %s\n' "$C_WARN" "$C_OFF" "$*"; }
err()  { printf '%s[FAIL]%s %s\n' "$C_ERR" "$C_OFF" "$*"; }

# ---- 读 app.toml（点号路径），缺失回落默认值 ----
toml_get() {
  local key="$1"; local def="${2:-}"
  "$PY" - "$APP_TOML" "$key" "$def" <<'PY' 2>/dev/null || printf '%s' "$def"
import sys, tomllib
path, key, default = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    d = tomllib.load(open(path, 'rb'))
except Exception:
    print(default, end=''); raise SystemExit(0)
cur = d
for part in key.split('.'):
    if isinstance(cur, dict) and part in cur:
        cur = cur[part]
    else:
        print(default, end=''); raise SystemExit(0)
if isinstance(cur, bool):
    print('true' if cur else 'false', end='')
elif isinstance(cur, (list, dict)):
    import json
    print(json.dumps(cur, ensure_ascii=False), end='')
else:
    print(cur, end='')
PY
}

# ---- 端口占用探测（不依赖 /dev/tcp）----
port_busy() {
  "$PY" - "$1" <<'PY'
import socket, sys
p = int(sys.argv[1])
s = socket.socket()
s.settimeout(0.8)
try:
    s.connect(("127.0.0.1", p))
    print("busy", end='')
except Exception:
    print("free", end='')
finally:
    s.close()
PY
}

# ---- 进程存活 ----
pid_alive() {
  local pid="$1"
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

read_pid() {
  local f="$1"
  [ -f "$f" ] && cat "$f" 2>/dev/null || true
}

# ---- secrets.env：只读长度，绝不打印内容 ----
secret_len() {
  "$PY" - "$SECRETS" <<'PY'
import sys
try:
    v = ''
    for line in open(sys.argv[1], encoding='utf-8'):
        line = line.strip()
        if line.startswith('DWMV_QWEN_API_KEY=') or line.startswith('QWEN_API='):
            v = line.split('=', 1)[1].strip().strip('"').strip("'")
    print(len(v), end='')
except Exception:
    print('0', end='')
PY
}

# ---- 健康检查（不打印密钥）----
health_json() {
  local port="$1"
  curl -fsS --max-time 5 "http://127.0.0.1:${port}/api/v1/health" 2>/dev/null || true
}

health_ok() {
  local port="$1"
  local body
  body="$(health_json "$port")"
  [ -n "$body" ] && printf '%s' "$body" | "$PY" -c 'import json,sys
try:
    d = json.load(sys.stdin)
    print("ok" if d.get("status") in ("ok", "degraded") else "bad", end="")
except Exception:
    print("bad", end="")'
}

# ---- 生效端口：优先 runtime/port，其次 app.toml ----
effective_port() {
  if [ -f "$PORT_FILE" ]; then
    cat "$PORT_FILE" 2>/dev/null && return 0
  fi
  toml_get server.port 47613
}
