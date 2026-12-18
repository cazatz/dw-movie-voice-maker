#!/usr/bin/env bash
# ============================================================================
# dwMovieVoiceMaker 预验证 —— ffmpeg 硬字幕烧录 + 音轨替换 端到端验证
#
# 验证项：
#   1. ffmpeg 二进制在 CentOS 7 (glibc 2.17) 上可运行
#   2. ass 滤镜（libass）可用
#   3. 中文字幕烧录后不出现方块（tofu）
#   4. 用新音轨替换原音轨并封装为 MP4
# ============================================================================
set -euo pipefail

ROOT=/home/public/cazat/dwMovieVoiceMaker
FF=$ROOT/envs/ffmpeg/bin/ffmpeg
FP=$ROOT/envs/ffmpeg/bin/ffprobe
TD=$ROOT/preflight/testdata
OUT=$ROOT/preflight/out
PY=$ROOT/envs/py310/bin/python

mkdir -p "$OUT"
cd "$TD"

echo "=== [0] 字体检查 ==="
fc-list :lang=zh family 2>/dev/null | sort -u | head -20
echo "--- Noto Sans CJK SC 是否存在 ---"
fc-match "Noto Sans CJK SC" 2>/dev/null || echo "(fc-match 不可用)"

echo "=== [1] 生成 5 秒测试底片（含原音轨） ==="
"$FF" -hide_banner -loglevel error -y \
  -f lavfi -i "testsrc2=size=1280x720:rate=25:duration=5" \
  -f lavfi -i "sine=frequency=440:duration=5:sample_rate=44100" \
  -c:v libx264 -preset veryfast -pix_fmt yuv420p \
  -c:a aac -b:a 128k "$OUT/base.mp4"
"$FP" -hide_banner -loglevel error -show_entries stream=codec_type,codec_name,width,height,duration \
  -of default=nw=1 "$OUT/base.mp4"

echo "=== [2] 准备替换音轨（配音，5 秒） ==="
# 用 ffmpeg 自身裁切，不依赖 py310 环境（预验证阶段两环境解耦）
"$FF" -hide_banner -loglevel error -y \
  -i "$TD/source_10s.wav" -t 5 -ac 1 -ar 44100 "$OUT/voice_5s.wav"
"$FP" -hide_banner -loglevel error -show_entries stream=codec_name,sample_rate,channels,duration \
  -of default=nw=1 "$OUT/voice_5s.wav"

echo "=== [3] 烧录 ASS 硬字幕 + 替换音轨 → MP4 ==="
# ass 滤镜的路径需转义；此处用相对路径（cwd = testdata）规避
"$FF" -hide_banner -loglevel warning -y \
  -i "$OUT/base.mp4" -i "$OUT/voice_5s.wav" \
  -map 0:v:0 -map 1:a:0 \
  -vf "ass=test_zh.ass" \
  -c:v libx264 -preset veryfast -crf 20 -pix_fmt yuv420p \
  -c:a aac -b:a 192k -ar 44100 \
  -movflags +faststart -shortest \
  "$OUT/burned.mp4"

echo "=== [4] 产物校验 ==="
"$FP" -hide_banner -loglevel error \
  -show_entries stream=index,codec_type,codec_name,width,height,sample_rate,channels,duration \
  -of default=nw=1 "$OUT/burned.mp4"
echo "--- 原音轨已移除（应只有 1 条 audio 流，且来自 voice_5s.wav）---"
"$FP" -hide_banner -loglevel error -select_streams a -show_entries stream=index,codec_name -of csv=p=0 "$OUT/burned.mp4"

echo "=== [5] 抽帧供人工核对中文渲染 ==="
for t in 1.0 3.5; do
  "$FF" -hide_banner -loglevel error -y -ss "$t" -i "$OUT/burned.mp4" \
    -frames:v 1 "$OUT/frame_${t}s.png"
  echo "抽帧: $OUT/frame_${t}s.png"
done

echo "=== 完成 ==="
ls -la "$OUT"
