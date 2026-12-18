# -*- coding: utf-8 -*-
"""音频后处理与本地 Seed-VC（CV 可选项）调用。

CV 硬约束（来自预验证实测）：
  * 参考音频一律截到 3 秒（max_prompt_length = 3.0）
  * CPU 强制 fp32（seedvc_offline.py 内部按 device 条件转换）
  * 每进程 torch.set_num_threads(threads)，并发进程数不超过 [cv].concurrency
"""
from __future__ import annotations

import json
import os
import subprocess
import uuid

import numpy as np

from .. import config
from ..errors import ApiError


def trim_silence(arr, sr, threshold_db=-45.0, pad_ms=30):
    if arr.size == 0:
        return arr
    thr = 10 ** (threshold_db / 20.0)
    win = max(1, int(sr * 0.01))
    n = len(arr) // win
    if n == 0:
        return arr
    rms = np.sqrt(np.mean(arr[:n * win].reshape(n, win) ** 2, axis=1))
    idx = np.where(rms > thr)[0]
    if idx.size == 0:
        return arr
    start = max(0, int(idx[0] * win - pad_ms * sr / 1000.0))
    end = min(len(arr), int((idx[-1] + 1) * win + pad_ms * sr / 1000.0))
    return arr[start:end]


def normalize_peak(arr, target_dbfs=-3.0):
    if arr.size == 0:
        return arr
    peak = float(np.max(np.abs(arr)))
    if peak <= 1e-9:
        return arr
    target = 10 ** (target_dbfs / 20.0)
    return (arr * (target / peak)).astype(np.float32)


def postprocess_tts(arr, sr):
    """去首尾静音 + 峰值归一化 -3 dBFS。"""
    return normalize_peak(trim_silence(arr, sr), -3.0)


def postprocess_cv(arr, sr):
    """CV 只归一化，**不去首尾静音**（保持与原视频 1:1 时间对齐）。"""
    return normalize_peak(arr, -3.0)


# ---------------------------------------------------------------------------
# Seed-VC
# ---------------------------------------------------------------------------


def seedvc_ready(cfg=None):
    cfg = cfg or config.CONFIG.get()
    p = cfg.get("paths") or {}
    need = {
        "vc_python": p.get("vc_python"),
        "seedvc_dir": p.get("seedvc_dir"),
        "seedvc_script": p.get("seedvc_script"),
        "models_dir": p.get("models_dir"),
    }
    for k, v in need.items():
        if not v or not os.path.exists(v):
            return False, "本地变声服务未部署（缺少 %s）" % k
    # H10：参考音频来自音色条目（不再依赖废弃的 [cv].reference）。
    # 至少一个启用条目有可读参考音频，CV 才算就绪。
    from .. import db, voices
    has_ref = False
    for r in db.q("SELECT ref_audio_path FROM voices "
                  "WHERE deleted_at IS NULL AND enabled=1"):
        rp = voices.ref_abs_path(r)
        if rp and os.path.isfile(rp):
            has_ref = True
            break
    if not has_ref:
        return False, "没有可用的参考音频（请登记带参考音频的音色条目）"
    return True, None


def resolve_reference(cfg=None):
    cfg = cfg or config.CONFIG.get()
    ref = cfg["cv"].get("reference")
    if not ref:
        return None
    return ref if os.path.isabs(ref) else os.path.join(config.INSTANCE_DIR, ref)


def run_seedvc_batch(jobs, cfg=None, progress_cb=None, timeout=None):
    """jobs: [{'source','reference','output'}]。返回 seedvc_offline 的 report dict。"""
    cfg = cfg or config.CONFIG.get()
    p = cfg.get("paths") or {}
    cv = cfg["cv"]
    ok, reason = seedvc_ready(cfg)
    if not ok:
        raise ApiError(503, "SERVICE_BUSY", reason)

    tmpdir = os.path.join(config.DATA_DIR, "tmp")
    os.makedirs(tmpdir, exist_ok=True)
    manifest = os.path.join(tmpdir, "seedvc_%s.json" % uuid.uuid4().hex[:10])
    report = manifest + ".report.json"
    with open(manifest, "w", encoding="utf-8") as f:
        json.dump(jobs, f, ensure_ascii=False)

    cmd = [
        p["vc_python"], p["seedvc_script"],
        "--seedvc-dir", p["seedvc_dir"],
        "--models-dir", p["models_dir"],
        "--batch-manifest", manifest,
        "--steps", str(int(cv.get("diffusion_steps") or 10)),
        "--cfg-rate", str(float(cv.get("inference_cfg_rate") or 0.7)),
        "--max-prompt-length", str(float(cv.get("max_prompt_length_s") or 3.0)),
        "--threads", str(int(cv.get("threads") or 4)),
        "--device", "cpu",
        "--report", report,
    ]
    env = dict(os.environ)
    env["OMP_NUM_THREADS"] = str(int(cv.get("threads") or 4))
    env["MKL_NUM_THREADS"] = str(int(cv.get("threads") or 4))
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                env=env)
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").rstrip()
            if progress_cb and line:
                progress_cb(line)
        proc.wait(timeout=timeout or float(cv.get("timeout_s") or 120) * max(1, len(jobs)) + 300)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise ApiError(500, "INTERNAL_ERROR", "本地变声超时")
    finally:
        try:
            os.remove(manifest)
        except OSError:
            pass
    if proc.returncode != 0:
        raise ApiError(500, "INTERNAL_ERROR", "本地变声失败（退出码 %s）" % proc.returncode)
    data = {}
    if os.path.isfile(report):
        with open(report, "r", encoding="utf-8") as f:
            data = json.load(f)
        try:
            os.remove(report)
        except OSError:
            pass
    return data
