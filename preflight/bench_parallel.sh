#!/usr/bin/env bash
# ============================================================================
# dwMovieVoiceMaker 预验证 —— Seed-VC 并发吞吐基准
#
# 问题：单进程 8 线程 RTF=1.40，但 16 线程反而 RTF=3.01（双路 NUMA 跨 socket 抖动）。
# 生产关心的是**总吞吐**：能否开多个 VC worker 并行跑？
#
# 测法：N 个进程 × T 线程同时转换同一段 10s 音频，量总墙钟 → 吞吐 = N*10/wall。
# ============================================================================
set -euo pipefail

ROOT=/home/public/cazat/dwMovieVoiceMaker
PY=$ROOT/envs/py310/bin/python
SVC=$ROOT/preflight/seedvc_offline.py
OUT=$ROOT/preflight/out
SRC=$ROOT/preflight/testdata/source_10s.wav
REF=$ROOT/preflight/testdata/a23_ref_670s.wav

cd "$ROOT/preflight"
mkdir -p "$OUT"

run_cfg () {
  local N=$1 T=$2 STEPS=$3 REFLEN=$4
  local TAG="p${N}_t${T}_s${STEPS}_r${REFLEN}"
  local START=$(date +%s.%N)
  local PIDS=()
  for i in $(seq 1 "$N"); do
    "$PY" "$SVC" \
      --seedvc-dir "$ROOT/preflight/Seed-VC" --models-dir "$ROOT/models/seedvc" \
      --source "$SRC" --reference "$REF" \
      --output "$OUT/par_${TAG}_$i.wav" \
      --steps "$STEPS" --cfg-rate 0.7 --max-prompt-length "$REFLEN" \
      --threads "$T" --device cpu \
      --report "$OUT/par_${TAG}_$i.json" > "$OUT/par_${TAG}_$i.log" 2>&1 &
    PIDS+=($!)
  done
  for p in "${PIDS[@]}"; do wait "$p"; done
  local END=$(date +%s.%N)
  local WALL=$(echo "$END - $START" | bc)
  local THROUGHPUT=$(echo "scale=3; $N * 10 / $WALL" | bc)
  local PERPROC=$(echo "scale=3; $WALL / $N" | bc)
  printf '%-22s N=%d T=%-2d steps=%-2d ref=%-4s wall=%7.2fs  单进程均摊=%6.2fs  总吞吐=%6.3f x实时\n' \
    "$TAG" "$N" "$T" "$STEPS" "$REFLEN" "$WALL" "$PERPROC" "$THROUGHPUT"
}

echo "=== Seed-VC 并发吞吐（每进程各自加载模型，含 ~5s 加载开销）==="
echo "--- 基线：单进程 ---"
run_cfg 1 8  10 3
run_cfg 1 16 10 3
echo "--- 并发 ---"
run_cfg 2 8  10 3
run_cfg 2 4  10 3
run_cfg 4 4  10 3
echo "--- 最低质量档（steps=4）---"
run_cfg 1 8  4 3
run_cfg 2 8  4 3

echo "=== 完成 ==="
