#!/usr/bin/env bash
# ============================================================================
# dwMovieVoiceMaker 预验证 —— RVC 降级方案环境（独立 env，与 Seed-VC 环境隔离）
#
# 为什么必须独立 env：Seed-VC 锁 transformers==4.46.3，RVC 需 transformers>=4.49,<4.50，
# 二者不可共存。
#
# 只装**推理**所需依赖（不装训练用的 tensorboard / matplotlib / scikit-learn /
# torchfcpe —— rmvpe 音高提取无需额外包）。
# ============================================================================
set -euo pipefail

ROOT=/home/public/cazat/dwMovieVoiceMaker
ENVS=$ROOT/envs
RVCENV=$ENVS/rvc310
PIP=$RVCENV/bin/pip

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
export PIP_CACHE_DIR="$ROOT/preflight/.pip-cache"
mkdir -p "$PIP_CACHE_DIR" "$ENVS"

echo "=== [1/3] 创建 Python 3.10 conda env ==="
if [ -x "$RVCENV/bin/python" ]; then
  echo "已存在，跳过：$RVCENV"
else
  "$CONDA" create -y -p "$RVCENV" --override-channels -c "$CF_CHANNEL" python=3.10 pip
fi
"$RVCENV/bin/python" -V

echo "=== [2/3] 安装 torch 2.4.0 CPU（不装 torchvision，避免 pillow 源码编译）==="
"$PIP" install --cache-dir "$PIP_CACHE_DIR" \
  --index-url https://download.pytorch.org/whl/cpu \
  "torch==2.4.0+cpu" "torchaudio==2.4.0+cpu"

echo "=== [3/3] 安装 RVC 推理依赖（清华镜像）==="
# --only-binary=:all: 必需：av（PyAV）新版只提供 manylinux_2_28 wheel，glibc 2.17 上
# pip 会回退到 sdist 并因找不到 libavformat/libavcodec 的 pkg-config 而失败。
# 加上该开关后 pip 回溯到 av 14.2.0（有 manylinux_2_17 wheel），实测可用。
"$PIP" install --cache-dir "$PIP_CACHE_DIR" --only-binary=:all: \
  -i https://pypi.tuna.tsinghua.edu.cn/simple \
  "numpy==1.26.4" \
  "scipy==1.13.1" \
  "librosa==0.10.2" \
  "soundfile==0.12.1" \
  "transformers==4.49.0" \
  "faiss-cpu>=1.8.0" \
  "praat-parselmouth>=0.4.5" \
  "ffmpeg-python>=0.2.0" \
  "av>=12.0.0" \
  "huggingface-hub>=0.28.1" \
  "tqdm"

echo "=== 自检 ==="
"$RVCENV/bin/python" - <<'PY'
import torch, torchaudio, numpy, scipy, librosa, transformers, soundfile
import faiss, parselmouth, av, ffmpeg
print('torch       ', torch.__version__)
print('transformers', transformers.__version__)
print('numpy       ', numpy.__version__)
print('faiss       ', faiss.__version__)
print('av          ', av.__version__)
PY

echo "=== 完成：$RVCENV ==="
echo "注意：RVC 的 load_audio 走 ffmpeg-python，需把 $ROOT/envs/ffmpeg/bin 加入 PATH"
