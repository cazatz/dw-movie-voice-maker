# -*- coding: utf-8 -*-
"""ffmpeg / ffprobe 封装、WAV 读写、峰值与静音分片。"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import wave

import numpy as np

from .. import config
from ..errors import ApiError

# ---------------------------------------------------------------------------
# 可执行文件解析
# ---------------------------------------------------------------------------


def ffmpeg_bin():
    cfg = config.CONFIG.get()
    p = (cfg.get("paths") or {}).get("ffmpeg")
    if p and os.path.isfile(p):
        return p
    env = os.environ.get("DWMV_FFMPEG")
    if env and os.path.isfile(env):
        return env
    return shutil.which("ffmpeg") or "ffmpeg"


def ffprobe_bin():
    cfg = config.CONFIG.get()
    p = (cfg.get("paths") or {}).get("ffprobe")
    if p and os.path.isfile(p):
        return p
    env = os.environ.get("DWMV_FFPROBE")
    if env and os.path.isfile(env):
        return env
    return shutil.which("ffprobe") or "ffprobe"


def run(cmd, timeout=1800, capture=True):
    """同步执行子进程。返回 (returncode, stdout_bytes, stderr_text)。"""
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE if capture else None,
                           stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ApiError(500, "INTERNAL_ERROR", "媒体处理超时")
    except FileNotFoundError:
        raise ApiError(500, "INTERNAL_ERROR", "找不到可执行文件：%s" % cmd[0])
    return p.returncode, (p.stdout or b""), (p.stderr or b"").decode("utf-8", "replace")


def ffprobe_json(path):
    rc, out, err = run([ffprobe_bin(), "-v", "error", "-print_format", "json",
                        "-show_format", "-show_streams", path], timeout=120)
    if rc != 0:
        raise ApiError(422, "VALIDATION_ERROR", "无法解析媒体文件：%s" % err.strip()[:200])
    try:
        return json.loads(out.decode("utf-8", "replace"))
    except Exception:
        raise ApiError(422, "VALIDATION_ERROR", "无法解析媒体文件")


def parse_fps(rate):
    try:
        a, b = str(rate).split("/")
        a, b = float(a), float(b)
        return round(a / b, 3) if b else 0.0
    except Exception:
        return 0.0


def probe_media(path):
    info = ffprobe_json(path)
    vstreams = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
    astreams = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
    fmt = info.get("format", {})
    duration_ms = 0
    try:
        duration_ms = int(round(float(fmt.get("duration") or 0) * 1000))
    except Exception:
        duration_ms = 0
    width = height = 0
    fps = 0.0
    vcodec = None
    if vstreams:
        v = vstreams[0]
        width = int(v.get("width") or 0)
        height = int(v.get("height") or 0)
        fps = parse_fps(v.get("avg_frame_rate") or v.get("r_frame_rate") or "0/1")
        vcodec = v.get("codec_name")
    tracks = [{"index": i, "codec": s.get("codec_name"),
               "sample_rate": s.get("sample_rate"), "channels": s.get("channels")}
              for i, s in enumerate(astreams)]
    return {
        "duration_ms": duration_ms,
        "width": width,
        "height": height,
        "fps": fps,
        "has_audio": bool(astreams),
        "audio_tracks": tracks,
        "video_codec": vcodec,
        "format_name": fmt.get("format_name"),
        "size_bytes": int(fmt.get("size") or 0),
    }


# ---------------------------------------------------------------------------
# WAV 读写
# ---------------------------------------------------------------------------


def write_wav(path, samples, sr):
    """samples: float32/float64 一维或二维 (n, ch)，范围 [-1, 1]。"""
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    arr = np.asarray(samples, dtype=np.float64)
    if arr.ndim == 1:
        arr = arr[:, None]
    arr = np.clip(arr, -1.0, 1.0)
    pcm = (arr * 32767.0).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(pcm.shape[1])
        w.setsampwidth(2)
        w.setframerate(int(sr))
        w.writeframes(pcm.tobytes())


def read_wav(path):
    """返回 (float32 一维单声道数组, sample_rate)。多声道取均值。"""
    with wave.open(path, "rb") as w:
        nch = w.getnchannels()
        sw = w.getsampwidth()
        sr = w.getframerate()
        raw = w.readframes(w.getnframes())
    if sw == 2:
        data = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif sw == 1:
        data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sw == 4:
        data = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    else:
        raise ApiError(500, "INTERNAL_ERROR", "不支持的 WAV 位宽：%d" % sw)
    if nch > 1:
        data = data.reshape(-1, nch).mean(axis=1)
    return data, sr


def decode_to_mono(path, sr, timeout=600):
    """用 ffmpeg 把任意音频解码成指定采样率单声道 float32。"""
    rc, out, err = run([ffmpeg_bin(), "-v", "error", "-i", path, "-vn",
                        "-ac", "1", "-ar", str(int(sr)), "-f", "f32le", "-"],
                       timeout=timeout)
    if rc != 0:
        raise ApiError(500, "INTERNAL_ERROR", "音频解码失败：%s" % err.strip()[:200])
    return np.frombuffer(out, dtype="<f4").copy()


def wav_duration_ms(path):
    try:
        with wave.open(path, "rb") as w:
            return int(round(w.getnframes() * 1000.0 / float(w.getframerate())))
    except Exception:
        return 0


# ---------------------------------------------------------------------------
# 峰值（波形）
# ---------------------------------------------------------------------------


def compute_peaks(wav_path, peaks_per_second=100):
    data, sr = read_wav(wav_path)
    total = len(data)
    win = max(1, int(sr / float(peaks_per_second)))
    n = int(np.ceil(total / float(win)))
    out = np.zeros(n * 2, dtype=np.int8)
    for i in range(n):
        seg = data[i * win:(i + 1) * win]
        if seg.size == 0:
            continue
        mn = float(seg.min())
        mx = float(seg.max())
        out[2 * i] = int(max(-127, min(127, round(mn * 127))))
        out[2 * i + 1] = int(max(-127, min(127, round(mx * 127))))
    return {
        "encoding": "i8-minmax-base64",
        "peaks_per_second": peaks_per_second,
        "peak_count": n,
        "duration_ms": int(round(total * 1000.0 / sr)) if sr else 0,
        "data": base64.b64encode(out.tobytes()).decode("ascii"),
    }


# ---------------------------------------------------------------------------
# 静音检测与分片（filetrans 降级 / 长音频兜底用）
# ---------------------------------------------------------------------------


def detect_silences(data, sr, min_ms=400):
    """返回 [(start_ms, end_ms)]：连续 >= min_ms 且 RMS < max(全片RMS*5%, -50dBFS)。"""
    frame = max(1, int(sr * 0.02))
    n = int(np.ceil(len(data) / float(frame)))
    if n == 0:
        return []
    rms = np.zeros(n)
    for i in range(n):
        seg = data[i * frame:(i + 1) * frame]
        rms[i] = float(np.sqrt(np.mean(seg ** 2))) if seg.size else 0.0
    global_rms = float(np.sqrt(np.mean(data ** 2))) if len(data) else 0.0
    thr = max(global_rms * 0.05, 10 ** (-50.0 / 20.0))
    sil = rms < thr
    out = []
    i = 0
    while i < n:
        if sil[i]:
            j = i
            while j < n and sil[j]:
                j += 1
            start_ms = int(i * frame * 1000.0 / sr)
            end_ms = int(min(len(data), j * frame) * 1000.0 / sr)
            if end_ms - start_ms >= min_ms:
                out.append((start_ms, end_ms))
            i = j
        else:
            i += 1
    return out


def plan_chunks(duration_ms, silences, target_s=270, min_s=180, hard_overlap_ms=500):
    """贪心切分：在 [起点+min_s, 起点+target_s] 内找最长静音段，取其中点为切点。

    返回 [{'start_ms','end_ms','warning'}]。
    """
    chunks = []
    start = 0
    warnings = []
    while start < duration_ms:
        if duration_ms - start <= target_s * 1000:
            chunks.append({"start_ms": start, "end_ms": duration_ms, "warning": None})
            break
        lo = start + min_s * 1000
        hi = start + target_s * 1000
        best = None
        for (s, e) in silences:
            if e <= lo or s >= hi:
                continue
            s2, e2 = max(s, lo), min(e, hi)
            if best is None or (e2 - s2) > (best[1] - best[0]):
                best = (s2, e2)
        if best is not None:
            cut = (best[0] + best[1]) // 2
            chunks.append({"start_ms": start, "end_ms": cut, "warning": None})
            start = cut
        else:
            cut = hi
            chunks.append({"start_ms": start, "end_ms": cut,
                           "warning": "未找到静音段，硬切并重叠 %dms" % hard_overlap_ms})
            warnings.append(chunks[-1]["warning"])
            start = cut - hard_overlap_ms
    return chunks, warnings
