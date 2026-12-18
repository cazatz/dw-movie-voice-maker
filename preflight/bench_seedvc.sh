#!/usr/bin/env bash
# ============================================================================
# dwMovieVoiceMaker 预验证 —— Seed-VC CPU 基准测试
#
# 矩阵：扩散步数 {30,10,4} × 参考音频长度 {3,10,25}s，固定 16 线程。
# 另跑线程数 {16,8,4} 对比（用最快配置）。
# 输出：preflight/out/bench_*.json
# ============================================================================
set -euo pipefail

ROOT=/home/public/cazat/dwMovieVoiceMaker
PY=$ROOT/envs/py310/bin/python
SVC=$ROOT/preflight/seedvc_offline.py
SEEDVC_DIR=$ROOT/preflight/Seed-VC
MODELS=$ROOT/models/seedvc
TD=$ROOT/preflight/testdata
OUT=$ROOT/preflight/out
REF=$TD/a23_ref_670s.wav
SRC=$TD/source_10s.wav

mkdir -p "$OUT"
cd "$ROOT/preflight"

# ---- 生成矩阵 manifest ----
"$PY" - <<'PY'
import json, os
ROOT = '/home/public/cazat/dwMovieVoiceMaker'
TD = ROOT + '/preflight/testdata'
OUT = ROOT + '/preflight/out'
jobs = []
# 预热（丢弃结果）：触发懒加载 / 算子首次编译
jobs.append({'source': TD + '/source_10s.wav', 'reference': TD + '/a23_ref_670s.wav',
             'output': OUT + '/warmup.wav', 'steps': 4, 'cfg_rate': 0.7, 'ref_len': 3.0,
             'note': 'warmup'})
for steps in (30, 10, 4):
    for ref_len in (3.0, 10.0, 25.0):
        jobs.append({
            'source': TD + '/source_10s.wav',
            'reference': TD + '/a23_ref_670s.wav',
            'output': '%s/vc_s%02d_r%02d.wav' % (OUT, steps, int(ref_len)),
            'steps': steps, 'cfg_rate': 0.7, 'ref_len': ref_len,
        })
json.dump(jobs, open(OUT + '/manifest_matrix.json', 'w'), ensure_ascii=False, indent=2)
print('manifest_matrix.json: %d jobs' % len(jobs))

# 线程对比 manifest（最快配置：steps=10, ref=3s）
tjobs = []
for th in (16, 8, 4):
    tjobs.append({'source': TD + '/source_10s.wav',
                  'reference': TD + '/a23_ref_670s.wav',
                  'output': '%s/vc_th%02d.wav' % (OUT, th),
                  'steps': 10, 'cfg_rate': 0.7, 'ref_len': 3.0})
json.dump(tjobs, open(OUT + '/manifest_threads.json', 'w'), ensure_ascii=False, indent=2)
print('manifest_threads.json: %d jobs' % len(tjobs))
PY

echo "=== [A] 步数 × 参考长度 矩阵（16 线程）==="
"$PY" "$SVC" \
  --seedvc-dir "$SEEDVC_DIR" --models-dir "$MODELS" \
  --batch-manifest "$OUT/manifest_matrix.json" \
  --threads 16 --device cpu \
  --report "$OUT/bench_matrix.json" 2>&1 | tee "$OUT/bench_matrix.log"

echo
echo "=== [B] 线程数对比（steps=10, ref=3s）==="
for TH in 16 8 4; do
  "$PY" "$SVC" \
    --seedvc-dir "$SEEDVC_DIR" --models-dir "$MODELS" \
    --source "$SRC" --reference "$REF" --output "$OUT/vc_th${TH}.wav" \
    --steps 10 --cfg-rate 0.7 --max-prompt-length 3.0 \
    --threads "$TH" --device cpu \
    --report "$OUT/bench_th${TH}.json" 2>&1 | tee -a "$OUT/bench_threads.log"
done

echo "=== 完成 ==="
ls -la "$OUT"/*.json
