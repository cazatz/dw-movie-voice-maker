#!/usr/bin/env bash
# ============================================================================
# dwMovieVoiceMaker 预验证 —— 服务器环境一键重建脚本（Python 3.10 + Seed-VC 依赖）
#
# 用法（在服务器上执行，或经 ssh 传入）：
#   bash setup_env.sh
#
# 约束：不使用 sudo；全部落在 /home/public/cazat/dwMovieVoiceMaker/ 下；
#       不触碰 /home/public/miniconda3/envs 下的他人环境。
#
# 关键决策（实测依据见 预验证报告.md）：
#   * Python 3.10（3.13 无 numpy==1.26.4 的 cp313 wheel）
#   * torch 2.4.0+cpu（≤2.6.0；2.7.1/2.8.0 的 cp310 wheel 是 manylinux_2_28，
#     服务器 glibc 2.17 装不上）
#   * CPU 版走 download.pytorch.org/whl/cpu，避免 PyPI 默认构建拉入 ~2.5GB nvidia-*
# ============================================================================
set -euo pipefail

ROOT=/home/public/cazat/dwMovieVoiceMaker
ENVS=$ROOT/envs
PY310=$ENVS/py310
PIP=$PY310/bin/pip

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

mkdir -p "$ROOT"/{preflight,envs,instances,data,logs,models,bin}

echo "=== [1/4] 创建 Python 3.10 conda env ==="
if [ -x "$PY310/bin/python" ]; then
  echo "已存在，跳过：$PY310"
else
  "$CONDA" create -y -p "$PY310" --override-channels -c "$CF_CHANNEL" python=3.10 pip
fi
"$PY310/bin/python" -V

echo "=== [2/4] 安装 torch 2.4.0 CPU ==="
# 注意：**不要装 torchvision**。它会拉入 pillow，而 download.pytorch.org/whl/cpu 索引里
# 只有 pillow 的 sdist，pip 会在 CentOS 7 上现场编译（缺 libjpeg/zlib 头文件，耗时且易失败）。
# Seed-VC tiny 路径（modules/ + inference.py）不 import torchvision，实测无需。
export PIP_CACHE_DIR="$ROOT/preflight/.pip-cache"
mkdir -p "$PIP_CACHE_DIR"
"$PIP" install --cache-dir "$PIP_CACHE_DIR" \
  --index-url https://download.pytorch.org/whl/cpu \
  "torch==2.4.0+cpu" "torchaudio==2.4.0+cpu"

echo "=== [3/4] 安装 Seed-VC 依赖（清华镜像） ==="
# 分两步，原因（实测踩坑，见 预验证报告.md §6）：
#   服务器 glibc 2.17。numba / llvmlite / soxr / pillow 的最新版只提供
#   manylinux_2_28 wheel，pip 会在 2.17 上回退到 sdist 现场编译（缺 gcc C99 / libjpeg
#   头文件，必失败）。加上 --only-binary=:all: 后 pip 会自动回溯到仍有
#   manylinux_2_17 wheel 的旧版本（numba 0.67.0 / llvmlite 0.49.0 / soxr 0.5.0.post1 /
#   pillow 12.2.0），正是当前服务器上跑通的组合。
#   但 argbind / antlr4-python3-runtime / randomname **只有 sdist**，必须先普通安装，
#   否则 --only-binary=:all: 会直接报「找不到匹配的发行版」。
"$PIP" install --cache-dir "$PIP_CACHE_DIR" \
  -i https://pypi.tuna.tsinghua.edu.cn/simple \
  "argbind>=0.3.7" \
  "antlr4-python3-runtime==4.9.3" \
  "randomname"

"$PIP" install --cache-dir "$PIP_CACHE_DIR" --only-binary=:all: \
  -i https://pypi.tuna.tsinghua.edu.cn/simple \
  "numpy==1.26.4" \
  "scipy==1.13.1" \
  "librosa==0.10.2" \
  "soundfile==0.12.1" \
  "transformers==4.46.3" \
  "munch==4.0.0" \
  "einops==0.8.0" \
  "descript-audio-codec==1.0.0" \
  "hydra-core==1.3.2" \
  "pyyaml" \
  "python-dotenv" \
  "huggingface-hub>=0.28.1" \
  "tqdm"

echo "=== [4/4] 自检 ==="
"$PY310/bin/python" - <<'PY'
import torch, torchaudio, numpy, scipy, librosa, transformers, soundfile
import dac.nn.quantize  # noqa: F401  length_regulator 硬依赖
print('torch      ', torch.__version__, '| cuda_available =', torch.cuda.is_available())
print('torchaudio ', torchaudio.__version__)
print('numpy      ', numpy.__version__)
print('scipy      ', scipy.__version__)
print('librosa    ', librosa.__version__)
print('transformers', transformers.__version__)
print('threads    ', torch.get_num_threads())
PY

echo "=== 完成：$PY310 ==="
