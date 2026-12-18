#!/usr/bin/env bash
# ============================================================================
# dwMovieVoiceMaker 预验证 —— 生成可试听样本（本地拉回后人工判听）
#
# 产物（服务器）：preflight/out/audition/
#   src_XX.wav          源句（TTS 原始输出，非 a23 音色）
#   seedvc_s10_XX.wav   Seed-VC 10 步 / 3s 参考 / 8 线程（推荐配置）
#   seedvc_s04_XX.wav   Seed-VC  4 步 / 3s 参考 / 8 线程（快速模式）
#   rvc_XX.wav          RVC smoke_kx 模型（**非 a23**，仅供对照 RVC 推理链路）
#
# 用法：bash make_audition.sh
# ============================================================================
set -euo pipefail

ROOT=/home/public/cazat/dwMovieVoiceMaker
PF=$ROOT/preflight
PY=$ROOT/envs/py310/bin/python
RVCPY=$ROOT/envs/rvc310/bin/python
export PATH=$ROOT/envs/ffmpeg/bin:$PATH

cd "$PF"
mkdir -p out/audition

IDS="00 01 02"

# --- 清单 ---
"$PY" - <<'PY'
import json, os
pf = '/home/public/cazat/dwMovieVoiceMaker/preflight'
ids = ['00', '01', '02']
jobs = []
for tag, steps in (('s10', 10), ('s04', 4)):
    for i in ids:
        jobs.append({
            'source': os.path.join(pf, 'out', 'clip_%s.wav' % i),
            'reference': os.path.join(pf, 'testdata', 'a23_ref_670s.wav'),
            'output': os.path.join(pf, 'out', 'audition', 'seedvc_%s_%s.wav' % (tag, i)),
            'steps': steps,
        })
json.dump(jobs, open(os.path.join(pf, 'out', 'audition', 'manifest.json'), 'w'),
          ensure_ascii=False, indent=2)
print('manifest jobs =', len(jobs))
PY

echo "=== Seed-VC（8 线程，3s 参考）==="
"$PY" seedvc_offline.py \
  --seedvc-dir ./Seed-VC \
  --models-dir "$ROOT/models/seedvc" \
  --batch-manifest ./out/audition/manifest.json \
  --steps 10 --cfg-rate 0.7 --max-prompt-length 3.0 \
  --threads 8 --device cpu \
  --report ./out/audition/seedvc.json

echo "=== RVC（smoke_kx，非 a23）==="
SRC=""; OUT=""
for i in $IDS; do
  SRC="${SRC}./out/clip_${i}.wav,"
  OUT="${OUT}./out/audition/rvc_${i}.wav,"
done
SRC=${SRC%,}; OUT=${OUT%,}
"$RVCPY" rvc_offline.py \
  --rvc-dir ./rvc --weight-root ./rvc_model --model-name model.pth \
  --index ./rvc_model/smoke_kx.index --index-rate 0.5 \
  --sources "$SRC" --outputs "$OUT" \
  --f0-method rmvpe --threads 8 --device cpu --repeat 1 \
  --report ./out/audition/rvc.json

echo "=== 源句拷贝 ==="
for i in $IDS; do cp "./out/clip_${i}.wav" "./out/audition/src_${i}.wav"; done

ls -l out/audition
