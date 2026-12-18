#!/usr/bin/env bash
# ============================================================================
# dwMovieVoiceMaker 预验证 —— ffmpeg（conda-forge，含 libass）安装脚本
#
# 为什么不用静态包：GitHub Release 资产域 objects.githubusercontent.com 在本服务器
# 不可达（curl 000），BtbN / johnvansickle 的静态 ffmpeg 拉不下来。
# conda-forge 的 ffmpeg 9.1.0 构建 gpl_h6e227b7_101 同时满足：
#   * 依赖 __glibc >=2.17,<3.0.a0   → CentOS 7 (glibc 2.17) 可用
#   * 依赖 libass >=0.17.5           → 支持 ASS 硬字幕烧录（subtitles/ass 滤镜）
#   * 依赖列表中无 __cuda            → 不拉入数 GB CUDA 库
#
# 装到独立 env 前缀，不污染 base 与他人环境。
# ============================================================================
set -euo pipefail

ROOT=/home/public/cazat/dwMovieVoiceMaker
FFENV=$ROOT/envs/ffmpeg

# ---- conda 选择（去 Anaconda 化）：优先本项目用户态 Miniforge，回落共享 miniconda3 ----
MF_CONDA=$ROOT/instance/tools/miniforge3/bin/conda
if [ -x "$MF_CONDA" ]; then
  CONDA=$MF_CONDA
else
  CONDA=/home/public/miniconda3/bin/conda
  echo "[WARN] 未找到 $MF_CONDA，回落共享 /home/public/miniconda3/bin/conda。"
  echo "[WARN] 公司已屏蔽 anaconda.com 流量并将清理 Miniconda：建议先执行 bash $ROOT/sourseDim/scripts/setup_miniforge.sh"
fi
# 渠道：只用 conda-forge，--override-channels 杜绝 defaults；
# 若 conda.anaconda.org 也被屏蔽，用 DWMV_CONDA_FORGE_MIRROR 指向清华镜像。
CF_CHANNEL="${DWMV_CONDA_FORGE_MIRROR:-conda-forge}"

mkdir -p "$ROOT"/{envs,bin}

echo "=== 安装 ffmpeg 9.1.0 (gpl_h6e227b7_101) ==="
if [ -x "$FFENV/bin/ffmpeg" ]; then
  echo "已存在，跳过：$FFENV"
else
  "$CONDA" create -y -p "$FFENV" --override-channels -c "$CF_CHANNEL" \
    "ffmpeg=9.1.0=gpl_h6e227b7_101"
fi

echo "=== 校验 ==="
"$FFENV/bin/ffmpeg" -hide_banner -version | head -3
echo "--- libass / 字幕滤镜 ---"
"$FFENV/bin/ffmpeg" -hide_banner -filters 2>/dev/null | grep -E ' (ass|subtitles|drawtext) ' || echo "!! 未找到 ass/subtitles 滤镜"
echo "--- ffprobe ---"
"$FFENV/bin/ffprobe" -hide_banner -version | head -1

echo "=== 完成：$FFENV ==="
echo "ffmpeg  = $FFENV/bin/ffmpeg"
echo "ffprobe = $FFENV/bin/ffprobe"
