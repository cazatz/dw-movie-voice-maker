#!/usr/bin/env bash
# ============================================================================
# setup_miniforge.sh —— 用户态安装 Miniforge（去 Anaconda 化合规改造）
#
# 背景：公司在网络层屏蔽 anaconda.com 相关流量，并将扫描删除服务器上的
#       anaconda / Miniconda。本项目运行时只用 instance/envs/*/bin/python，
#       不经过 conda；conda 仅在「重建环境」时需要，故改为本项目自有的
#       Miniforge（conda-forge 发行版，默认不含 defaults 渠道）。
#
# 用法（服务器上执行，无 sudo）：
#   bash sourseDim/scripts/setup_miniforge.sh
#   DWMV_CONDA_FORGE_MIRROR=https://mirrors.tuna.tsinghua.edu.cn/anaconda/cloud/conda-forge/ \
#     bash sourseDim/scripts/setup_miniforge.sh      # conda.anaconda.org 也被屏蔽时
#
# 约束：
#   * 只写 $BASE/instance/tools/miniforge3（本项目目录），不动共享的
#     /home/public/miniconda3 与他人环境；不写 ~/.condarc、不跑 conda init。
#   * 下载源默认清华镜像（GitHub Release 资产域在本服务器实测不可达）。
#   * 已存在则跳过安装，只补齐渠道配置（幂等）。
# ============================================================================
set -euo pipefail

BASE="${DWMV_BASE:-/home/public/cazat/dwMovieVoiceMaker}"
TOOLS="$BASE/instance/tools"
MF="$TOOLS/miniforge3"
CONDA="$MF/bin/conda"
RC="$MF/.condarc"
URL="${DWMV_MINIFORGE_URL:-https://mirrors.tuna.tsinghua.edu.cn/github-release/conda-forge/miniforge/LatestRelease/Miniforge3-Linux-x86_64.sh}"
MIRROR="${DWMV_CONDA_FORGE_MIRROR:-}"

echo "== Miniforge 用户态安装 =="
echo "BASE   = $BASE"
echo "PREFIX = $MF"

mkdir -p "$TOOLS"

# ---- 1) 安装（已存在则跳过）----
if [ -x "$CONDA" ]; then
  echo "[SKIP] 已存在：$CONDA（$("$CONDA" --version 2>/dev/null || echo '版本未知')）"
else
  TMPD="$(mktemp -d "$TOOLS/.mf-install.XXXXXX")"
  trap 'rm -rf "$TMPD"' EXIT
  echo "-- 下载安装器（清华镜像）--"
  echo "   $URL"
  curl -fL --connect-timeout 15 --max-time 600 --retry 2 -o "$TMPD/miniforge.sh" "$URL"
  SIZE="$(stat -c %s "$TMPD/miniforge.sh" 2>/dev/null || echo 0)"
  if [ "${SIZE:-0}" -lt 10000000 ]; then
    echo "[FAIL] 安装器大小异常（${SIZE} 字节），疑似镜像返回错误页；未执行安装" >&2
    exit 1
  fi
  echo "-- 静默安装（bash -b -p，不用 sudo、不改 shell 启动脚本）--"
  bash "$TMPD/miniforge.sh" -b -p "$MF"
  rm -rf "$TMPD"
  trap - EXIT
fi

if [ ! -x "$CONDA" ]; then
  echo "[FAIL] 安装后仍无 $CONDA" >&2
  exit 1
fi

# ---- 2) 渠道配置：只写本前缀的 .condarc，仅 conda-forge ----
# 镜像开关：把 channel_alias 指向镜像父路径，使 `-c conda-forge` 解析到镜像，
# 流量全程走 tuna，不访问 anaconda 域名。
if [ -n "$MIRROR" ]; then
  ALIAS="${MIRROR%/}"
  ALIAS="${ALIAS%/conda-forge}"
  echo "-- 使用 conda-forge 镜像：$MIRROR"
  "$CONDA" config --file "$RC" --set channel_alias "$ALIAS"
else
  "$CONDA" config --file "$RC" --remove channel_alias 2>/dev/null || true
fi
"$CONDA" config --file "$RC" --remove channels defaults 2>/dev/null || true
"$CONDA" config --file "$RC" --remove channels conda-forge 2>/dev/null || true
"$CONDA" config --file "$RC" --add channels conda-forge
"$CONDA" config --file "$RC" --set channel_priority strict
"$CONDA" config --file "$RC" --set show_channel_urls true
"$CONDA" config --file "$RC" --set always_yes true

echo "-- 生效渠道配置（$RC）--"
"$CONDA" config --file "$RC" --show channels channel_alias channel_priority 2>/dev/null || true

# ---- 3) 验证 ----
echo "-- 验证 --"
"$CONDA" --version
"$CONDA" config --file "$RC" --show-sources 2>/dev/null | head -20 || true

# 渠道可达性探测（只读、失败不阻断安装结论）
if [ -n "$MIRROR" ]; then
  PROBE_URL="${MIRROR%/}/noarch/repodata.json"
else
  PROBE_URL="https://conda.anaconda.org/conda-forge/noarch/repodata.json"
fi
CODE="$(curl -s -o /dev/null -w '%{http_code}' --connect-timeout 10 --max-time 20 -r 0-1023 "$PROBE_URL" || echo 000)"
echo "渠道探测 $PROBE_URL -> HTTP $CODE"
if [ "$CODE" != "200" ] && [ "$CODE" != "206" ]; then
  echo "[WARN] 渠道不可达（HTTP $CODE）。若 anaconda 域名被屏蔽，请改用镜像重跑："
  echo "       DWMV_CONDA_FORGE_MIRROR=https://mirrors.tuna.tsinghua.edu.cn/anaconda/cloud/conda-forge/ bash $0"
fi

echo "== 完成：$CONDA =="
echo "后续：重建环境时 preflight/setup_*.sh 会优先使用该 conda；"
echo "      所有 create/install 均带 --override-channels -c conda-forge（杜绝 defaults）。"
echo "      现有 instance/envs/{web,ffmpeg,vc} 无需重建，运行时不依赖 conda。"
