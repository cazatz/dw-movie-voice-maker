#!/usr/bin/env bash
# ============================================================================
# dwMovieVoiceMaker 预验证 —— 一条命令重建服务器环境
#
#   bash setup_all.sh              # ffmpeg + py310(Seed-VC) + 权重
#   bash setup_all.sh --with-rvc   # 额外重建 rvc310（RVC 降级方案，本次结论不需要）
#
# 覆盖范围：Python 3.10 env + 依赖 + Seed-VC 权重 + ffmpeg（含 libass）。
# **不含第三方源码树**（Seed-VC / RVC 的 modules、configs、assets）：本网络下
# github.com 仓库页 git clone 会退化成要账号（实测 fatal: could not read Username），
# objects.githubusercontent.com 也不可达，故源码由本地 vc3/third_party 拷贝，
# 见 预验证报告.md §4「源码树与资产」。脚本会在结尾检查并给出缺失清单。
#
# 约束：不用 sudo；全部落在 /home/public/cazat/dwMovieVoiceMaker/ 下；
#       不触碰 /home/public/miniconda3/envs 下他人环境；不占用 47613 以外端口。
#       conda 优先用本项目 Miniforge（sourseDim/scripts/setup_miniforge.sh 安装），
#       渠道恒为 --override-channels -c conda-forge，不走 defaults / anaconda 默认渠道。
# ============================================================================
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT=/home/public/cazat/dwMovieVoiceMaker
ENVS=$ROOT/envs
PY310=$ENVS/py310
RVCENV=$ENVS/rvc310
FFENV=$ENVS/ffmpeg
MODELS=$ROOT/models/seedvc

# ---- conda 选择（去 Anaconda 化）：优先本项目用户态 Miniforge，回落共享 miniconda3 ----
# 子脚本（setup_ffmpeg / setup_env / setup_rvc_env）各自做同样选择；此处统一提示一次。
MF_CONDA=$ROOT/instance/tools/miniforge3/bin/conda
if [ -x "$MF_CONDA" ]; then
  CONDA=$MF_CONDA
else
  CONDA=/home/public/miniconda3/bin/conda
  echo "[WARN] 未找到 $MF_CONDA，回落共享 /home/public/miniconda3/bin/conda。"
  echo "[WARN] 公司已屏蔽 anaconda.com 流量并将清理 Miniconda：建议先执行 bash $ROOT/sourseDim/scripts/setup_miniforge.sh"
fi
# 渠道：只用 conda-forge，--override-channels 杜绝 defaults；
# 若 conda.anaconda.org 也被屏蔽，用 DWMV_CONDA_FORGE_MIRROR 指向清华镜像（子脚本继承该变量）。
CF_CHANNEL="${DWMV_CONDA_FORGE_MIRROR:-conda-forge}"

WITH_RVC=0
for a in "$@"; do
  case "$a" in
    --with-rvc) WITH_RVC=1 ;;
    *) echo "未知参数: $a" >&2; exit 2 ;;
  esac
done

mkdir -p "$ROOT"/{preflight,envs,instances,data,logs,models,bin}

echo "############ [0/4] conda 合规（去 Anaconda 化） ############"
echo "conda   = $CONDA"
echo "channel = --override-channels -c $CF_CHANNEL"
if [ -x "$ROOT/sourseDim/scripts/bin/conda_audit.sh" ]; then
  echo "提示：部署前缀残留审计见 bash $ROOT/sourseDim/scripts/bin/conda_audit.sh（--fix 才写）"
fi

echo "############ [1/4] ffmpeg（含 libass） ############"
bash "$HERE/setup_ffmpeg.sh"

echo "############ [2/4] Python 3.10 + Seed-VC 依赖 ############"
bash "$HERE/setup_env.sh"

echo "############ [3/4] Seed-VC 权重（hf-mirror） ############"
"$PY310/bin/python" "$HERE/fetch_weights.py" --models-dir "$MODELS"

if [ "$WITH_RVC" = "1" ]; then
  echo "############ [3b/4] RVC 独立 env ############"
  bash "$HERE/setup_rvc_env.sh"
fi

echo "############ [4/4] 收尾自检 ############"
echo "--- 目录骨架 ---"
for d in sourseDim instances data logs models bin preflight envs; do
  p="$ROOT/$d"
  if [ -d "$p" ]; then echo "  OK   $p"; else echo "  --   $p（未创建）"; fi
done

echo "--- 第三方源码树 / 资产（本脚本不下载，需从本地 vc3/third_party 拷贝）---"
miss=0
for p in \
  "$ROOT/preflight/Seed-VC/modules" \
  "$ROOT/preflight/Seed-VC/configs" \
  "$ROOT/preflight/Seed-VC/hf_utils.py" ; do
  if [ -e "$p" ]; then echo "  OK   $p"; else echo "  缺失 $p"; miss=1; fi
done
if [ "$WITH_RVC" = "1" ]; then
  for p in \
    "$ROOT/preflight/rvc/infer" \
    "$ROOT/preflight/rvc/assets/hubert_base" \
    "$ROOT/preflight/rvc/assets/rmvpe/rmvpe.pt" \
    "$ROOT/preflight/rvc_model/model.pth" ; do
    if [ -e "$p" ]; then echo "  OK   $p"; else echo "  缺失 $p"; miss=1; fi
  done
fi

echo "--- 端口占用（47613 为本系统预留）---"
for port in 47613 47614 47615; do
  if (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then
    echo "  !! 端口 $port 已被占用"; exec 3<&- 3>&-
  else
    echo "  OK   端口 $port 空闲"
  fi
done

echo
echo "=== 完成 ==="
echo "py310   = $PY310/bin/python"
echo "ffmpeg  = $FFENV/bin/ffmpeg   （RVC 的 load_audio 依赖它，需加入 PATH）"
echo "权重    = $MODELS"
if [ "$miss" = "1" ]; then
  echo "注意：上方有缺失的第三方源码/资产，见 预验证报告.md §4。"
fi
