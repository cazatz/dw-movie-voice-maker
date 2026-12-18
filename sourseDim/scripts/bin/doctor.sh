#!/usr/bin/env bash
# ============================================================================
# doctor.sh —— 环境检查（不启动任何服务）
# 退出码：0 = 可启动；非 0 = 有阻断项
# ============================================================================
set -uo pipefail
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=./_common.sh
. "$SELF_DIR/_common.sh"

BLOCK=0
say "== dwMovieVoiceMaker 环境检查 =="
say "BASE=$BASE"
say "PY=$PY"

# a. 目录存在且可写
for d in "$DATA" "$LOGS" "$RUN" "$DATA/db" "$DATA/workspaces" "$DATA/trash"; do
  if [ -d "$d" ] && [ -w "$d" ]; then
    ok "目录可写：$d"
  else
    err "目录缺失或不可写：$d"; BLOCK=1
  fi
done

# b. 密钥文件权限与长度（只查长度）
if [ -f "$SECRETS" ]; then
  PERM="$(stat -c %a "$SECRETS" 2>/dev/null || echo '?')"
  LEN="$(secret_len)"
  if [ "$PERM" = "600" ]; then ok "secrets.env 权限=600"; else err "secrets.env 权限=$PERM（应为 600）"; BLOCK=1; fi
  if [ "${LEN:-0}" -gt 0 ]; then ok "secrets.env 已注入 API Key（长度 $LEN，不打印）"; else err "secrets.env 中没有 API Key"; BLOCK=1; fi
else
  err "缺少 $SECRETS"; BLOCK=1
fi

# c. Web 运行库
if "$PY" -c 'import fastapi, uvicorn, httpx, numpy, pydantic, multipart' 2>/dev/null; then
  ok "Python 依赖齐备（fastapi/uvicorn/httpx/numpy/pydantic/multipart）"
else
  err "Python 依赖缺失（需 fastapi uvicorn httpx numpy pydantic python-multipart）"; BLOCK=1
fi

# 源码可导入
if (cd "$SRC" && "$PY" -c 'from backend.app import main' 2>/dev/null); then
  ok "后端源码可导入：$SRC/backend"
else
  err "后端源码导入失败：$SRC/backend"; BLOCK=1
fi

# d. ffmpeg 含 ass/subtitles 滤镜与 libx264/aac 编码器
FFMPEG="$(toml_get paths.ffmpeg '')"
[ -z "$FFMPEG" ] && FFMPEG="$(command -v ffmpeg || true)"
if [ -n "$FFMPEG" ] && [ -x "$FFMPEG" ]; then
  # 注意：不用 grep -q（pipefail 下提前关管道会让 ffmpeg 收 SIGPIPE 误判失败）
  if "$FFMPEG" -hide_banner -filters 2>/dev/null | grep -E ' (ass|subtitles) ' >/dev/null; then
    ok "ffmpeg 含 ass/subtitles 滤镜：$FFMPEG"
  else
    err "ffmpeg 缺少 ass/subtitles 滤镜（字幕无法烧录）：$FFMPEG"; BLOCK=1
  fi
  if "$FFMPEG" -hide_banner -encoders 2>/dev/null | grep -E 'libx264' >/dev/null && \
     "$FFMPEG" -hide_banner -encoders 2>/dev/null | grep -E ' aac ' >/dev/null; then
    ok "ffmpeg 含 libx264 / aac 编码器"
  else
    err "ffmpeg 缺少 libx264 或 aac 编码器"; BLOCK=1
  fi
else
  err "ffmpeg 不可执行（[paths].ffmpeg 或 PATH）"; BLOCK=1
fi

# e/k. CV 可选项（不阻断）
CV_ENABLED="$(toml_get cv.enabled false)"
if [ "$CV_ENABLED" = "true" ]; then
  VC_PY="$(toml_get paths.vc_python '')"
  SEEDVC_DIR="$(toml_get paths.seedvc_dir '')"
  SEEDVC_SCRIPT="$(toml_get paths.seedvc_script '')"
  MODELS="$(toml_get paths.models_dir '')"
  REF_REL="$(toml_get cv.reference '')"
  REF="$REF_REL"; case "$REF" in /*) ;; *) REF="$INST/$REF_REL";; esac
  for pair in "vc_python:$VC_PY" "seedvc_dir:$SEEDVC_DIR" "seedvc_script:$SEEDVC_SCRIPT" "models_dir:$MODELS"; do
    k="${pair%%:*}"; v="${pair#*:}"
    if [ -n "$v" ] && [ -e "$v" ]; then ok "CV 路径就绪 $k=$v"; else warn "CV 路径缺失 $k=$v（CV 入口将置灰，不影响默认配音）"; fi
  done
  if [ -n "$MODELS" ]; then
    for f in DiT_uvit_tat_xlsr_ema.pth hift.pt campplus_cn_common.bin \
             config_dit_mel_seed_uvit_xlsr_tiny.yml \
             wav2vec2-xls-r-300m/pytorch_model.bin; do
      if [ -s "$MODELS/$f" ]; then ok "权重存在：$f"; else warn "权重缺失或为空：$f"; fi
    done
  fi
  if [ -f "$REF" ]; then ok "参考音频：$REF"; else warn "参考音频缺失：$REF（CV 入口将置灰）"; fi
  if [ -n "$VC_PY" ] && [ -x "$VC_PY" ]; then
    TV="$("$VC_PY" -c 'import torch;print(torch.__version__)' 2>/dev/null || echo '?')"
    ok "VC 环境 torch=$TV"
  fi
else
  say "CV 未启用（[cv].enabled=false），跳过 CV 检查"
fi

# m. base_url 白名单
BU="$(toml_get aliyun.base_url 'https://dashscope.aliyuncs.com')"
case "$BU" in
  https://dashscope.aliyuncs.com|https://dashscope-intl.aliyuncs.com)
    ok "aliyun.base_url 在白名单内：$BU" ;;
  *) err "aliyun.base_url 不在白名单内：$BU（只允许官方两个域名）"; BLOCK=1 ;;
esac

# o. SSE
SSE="$(toml_get tts.use_sse true)"
if [ "$SSE" = "true" ]; then ok "[tts].use_sse=true"; else warn "[tts].use_sse=false（非 SSE 需二次 GET 明文 OSS URL，并需额外放行出网主机）"; fi

# j. 音色与 a23 标注
VOICE="$(toml_get tts.voice '')"
VKIND="$(toml_get tts.voice_kind 'preset')"
if [ "$VKIND" = "cloned" ]; then
  warn "音色 $VOICE（cloned 云端复刻，需 voice-enrollment 开通；未开通时 TTS 该音色会失败，不静默换音色）"
else
  warn "音色 $VOICE 为预置音色（preset）—— **当前配音不是 a23**"
fi

# g. 端口
P1="$(toml_get server.port 47613)"
P2="$(toml_get server.fallback_port 47614)"
for p in "$P1" "$P2"; do
  if [ "$(port_busy "$p")" = "busy" ]; then warn "端口 $p 已被占用"; else ok "端口 $p 空闲"; fi
done

# h. 磁盘
AVAIL_GB="$(df -Pk "$INST" 2>/dev/null | awk 'NR==2{printf "%d", $4/1048576}')"
if [ -n "$AVAIL_GB" ] && [ "$AVAIL_GB" -ge 20 ]; then
  ok "实例目录可用空间 ${AVAIL_GB} GB"
else
  err "实例目录可用空间不足 20 GB（当前 ${AVAIL_GB:-?} GB）"; BLOCK=1
fi

# 字体（libass 会静默回退，界面下拉只列实有字体）
NFONT="$("$PY" -c "
import sys
sys.path.insert(0, '$SRC')
from backend.app.services import fonts
print(len(fonts.list_fonts()['items']))
" 2>/dev/null || echo 0)"
if [ "${NFONT:-0}" -gt 0 ]; then ok "系统字体 $NFONT 个（字幕字体下拉只列实有字体）"; else warn "未检出中文字体，字幕可能回退"; fi

say
if [ "$BLOCK" -eq 0 ]; then
  say "结果：${C_OK}通过，可执行 start.sh${C_OFF}"
  exit 0
fi
say "结果：${C_ERR}存在阻断项，请先修复${C_OFF}"
exit 1
