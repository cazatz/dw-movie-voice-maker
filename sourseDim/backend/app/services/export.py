# -*- coding: utf-8 -*-
"""导出：ASS 生成、numpy 拼装音轨、ffmpeg 烧录编码。

严格按 `selected_source` 取用音频；缺失即 422，**严禁回退冒充**。
"""
from __future__ import annotations

import os
import re
import subprocess

import numpy as np

from ..errors import ApiError
from . import fonts as fonts_svc
from .media import decode_to_mono, ffmpeg_bin, write_wav

DEFAULT_STYLE = {
    "font_family": "WenQuanYi Micro Hei",
    "font_size": 48,
    "bold": False,
    "italic": False,
    "underline": False,
    "strikeout": False,
    "primary_color": "#FFFFFF",
    "primary_opacity": 100,
    "outline_color": "#000000",
    "outline_opacity": 100,
    "outline_width": 2.0,
    "shadow_color": "#000000",
    "shadow_opacity": 50,
    "shadow_width": 0.0,
    "border_style": 1,
    "back_color": "#000000",
    "back_opacity": 50,
    "alignment": 2,
    "margin_l": 40,
    "margin_r": 40,
    "margin_v": 40,
    "spacing": 0.0,
    "scale_x": 100,
    "scale_y": 100,
    "max_line_chars": 0,
}

STYLE_RANGES = {
    "font_size": (1, 500),
    "primary_opacity": (0, 100),
    "outline_opacity": (0, 100),
    "outline_width": (0, 10),
    "shadow_opacity": (0, 100),
    "shadow_width": (0, 10),
    "back_opacity": (0, 100),
    "alignment": (1, 9),
    "margin_l": (0, 2000),
    "margin_r": (0, 2000),
    "margin_v": (0, 2000),
    "spacing": (0, 20),
    "scale_x": (50, 200),
    "scale_y": (50, 200),
    "max_line_chars": (0, 100),
}

_HEX_RE = re.compile(r"^#?([0-9A-Fa-f]{6})$")


def validate_style(style, allow_partial=True):
    """返回 (normalized, errors)。"""
    errors = {}
    out = dict(DEFAULT_STYLE)
    for k, v in (style or {}).items():
        if k not in DEFAULT_STYLE:
            errors[k] = "未知样式字段"
            continue
        out[k] = v
    for k, v in out.items():
        if k in ("font_family",):
            if not isinstance(v, str) or not v.strip():
                errors[k] = "字体名不能为空"
            elif not fonts_svc.font_available(v):
                errors[k] = "字体不在服务器字体列表中"
            continue
        if k in ("bold", "italic", "underline", "strikeout"):
            if not isinstance(v, bool):
                errors[k] = "必须是布尔值"
            continue
        if k in ("primary_color", "outline_color", "shadow_color", "back_color"):
            if not isinstance(v, str) or not _HEX_RE.match(v):
                errors[k] = "必须是 #RRGGBB"
            else:
                out[k] = "#" + _HEX_RE.match(v).group(1).upper()
            continue
        if k == "border_style":
            if v not in (1, 3):
                errors[k] = "只能取 1 或 3"
            continue
        if k in STYLE_RANGES:
            lo, hi = STYLE_RANGES[k]
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                errors[k] = "必须是数字"
            elif not (lo <= float(v) <= hi):
                errors[k] = "取值必须在 %s–%s 之间" % (lo, hi)
    return out, errors


def ass_color(hex_color, opacity):
    m = _HEX_RE.match(str(hex_color or "#FFFFFF"))
    rgb = m.group(1) if m else "FFFFFF"
    r, g, b = rgb[0:2], rgb[2:4], rgb[4:6]
    aa = int(round(255 * (1.0 - float(opacity) / 100.0)))
    aa = max(0, min(255, aa))
    return "&H%02X%s%s%s" % (aa, b, g, r)


def ass_time(ms):
    ms = max(0, int(ms))
    h = ms // 3600000
    m = (ms % 3600000) // 60000
    s = (ms % 60000) // 1000
    cs = (ms % 1000) // 10
    return "%d:%02d:%02d.%02d" % (h, m, s, cs)


def _escape(text):
    return (str(text or "")
            .replace("\\", "\\\\")
            .replace("{", "｛")
            .replace("}", "｝"))


def _wrap(text, max_line_chars):
    if not max_line_chars or max_line_chars <= 0:
        return text
    out = []
    cur = 0
    for ch in text:
        out.append(ch)
        cur += 1
        if ch == "\n":
            cur = 0
        elif cur >= max_line_chars:
            out.append("\\N")
            cur = 0
    return "".join(out)


def build_ass(items, style, width, height):
    st = style
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "PlayResX: %d" % int(width or 1920),
        "PlayResY: %d" % int(height or 1080),
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "YCbCr Matrix: TV.709",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        "Style: Default,%s,%d,%s,%s,%s,%s,%d,%d,%d,%d,%d,%d,%.1f,0,%d,%.1f,%.1f,%d,%d,%d,%d,1" % (
            st["font_family"], int(st["font_size"]),
            ass_color(st["primary_color"], st["primary_opacity"]),
            ass_color(st["primary_color"], st["primary_opacity"]),
            ass_color(st["outline_color"], st["outline_opacity"]),
            ass_color(st["back_color"], st["back_opacity"]),
            -1 if st["bold"] else 0,
            -1 if st["italic"] else 0,
            -1 if st["underline"] else 0,
            -1 if st["strikeout"] else 0,
            int(st["scale_x"]), int(st["scale_y"]), float(st["spacing"]),
            int(st["border_style"]), float(st["outline_width"]), float(st["shadow_width"]),
            int(st["alignment"]), int(st["margin_l"]), int(st["margin_r"]), int(st["margin_v"]),
        ),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for it in items:
        text = (it.get("text") or "").strip()
        if not text:
            continue
        lines.append("Dialogue: 0,%s,%s,Default,,0,0,0,,%s" % (
            ass_time(it["start_ms"]), ass_time(it["end_ms"]),
            _wrap(_escape(text), int(st.get("max_line_chars") or 0))))
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# 警告与音轨拼装
# ---------------------------------------------------------------------------


def collect_warnings(items, style):
    """items: [{id, start_ms, end_ms, text, audio_path, audio_dur_ms, source, voice_kind}]"""
    warnings = []
    empty = [it for it in items if not (it.get("text") or "").strip()]
    if empty:
        warnings.append({"code": "EMPTY_SUBTITLE", "count": len(empty)})
    have_audio = [it for it in items if it.get("audio_path")]
    if not have_audio:
        warnings.append({"code": "NO_AUDIO", "message": "无任何配音，将保留原音轨"})
    counts = {"tts": 0, "cv": 0}
    for it in have_audio:
        counts[it.get("source") or "tts"] = counts.get(it.get("source") or "tts", 0) + 1
    if counts.get("tts") and counts.get("cv"):
        warnings.append({"code": "MIXED_AUDIO_SOURCE",
                         "message": "本片配音来自 2 种音频来源（TTS / CV），音色可能不一致",
                         "counts": counts})
    # 修订3：NOT_A23_VOICE 移除（非 a23 不再告警）；其余除 AUDIO_OVERLAP 外均为信息提示
    # v4：多个音色条目混用 / 引用了已删除的音色条目（音频仍可导出）
    names = sorted({(it.get("voice_name") or "") for it in have_audio
                    if it.get("voice_name")})
    if len(names) > 1:
        warnings.append({"code": "MIXED_VOICE", "voice_names": names,
                         "message": "本片配音来自 %d 个音色条目，音色可能不一致" % len(names)})
    deleted = [it["id"] for it in have_audio if it.get("voice_entry_deleted")]
    if deleted:
        warnings.append({"code": "VOICE_ENTRY_DELETED", "subtitle_ids": deleted,
                         "message": "有 %d 条配音所用的音色条目已被删除（音频与快照保留，"
                                    "导出不受影响）" % len(deleted)})
    if style and not fonts_svc.font_available(style.get("font_family")):
        warnings.append({"code": "FONT_MISSING", "font_family": style.get("font_family")})

    ordered = sorted(items, key=lambda x: x["start_ms"])
    for i, it in enumerate(ordered):
        if not it.get("audio_path"):
            continue
        slot = it["end_ms"] - it["start_ms"]
        dur = it.get("audio_dur_ms") or 0
        if dur > slot:
            warnings.append({"code": "AUDIO_OVERFLOW", "subtitle_id": it["id"],
                             "overflow_ms": int(dur - slot)})
        if i + 1 < len(ordered):
            nxt = ordered[i + 1]
            if it["end_ms"] > nxt["start_ms"]:
                warnings.append({"code": "SUBTITLE_OVERLAP",
                                 "subtitle_ids": [it["id"], nxt["id"]],
                                 "range_ms": [nxt["start_ms"], it["end_ms"]]})
            if dur and it["start_ms"] + dur > nxt["start_ms"]:
                warnings.append({"code": "AUDIO_OVERLAP", "subtitle_id": it["id"],
                                 "next_subtitle_id": nxt["id"],
                                 "overlap_ms": int(it["start_ms"] + dur - nxt["start_ms"])})
    return warnings


# 修订3：仅「配音音频重叠」与「来源缺失」阻断；其余降为信息提示（取消 ack 门禁）
BLOCKING_WARNING_CODES = {"AUDIO_OVERLAP"}


def split_warnings(warnings):
    """返回 (blocking_warnings, info_warnings)。"""
    blocking = [w for w in warnings if w.get("code") in BLOCKING_WARNING_CODES]
    info = [w for w in warnings if w.get("code") not in BLOCKING_WARNING_CODES]
    return blocking, info


def build_mix(items, out_path, duration_ms, policy="keep", sr=48000, channels=2):
    """numpy 拼装 mix.wav（不使用 adelay+amix）。返回实际使用的 entries。"""
    total = int(max(1, duration_ms) / 1000.0 * sr)
    buf = np.zeros((total, channels), dtype=np.float32)
    used = []
    ordered = sorted([it for it in items if it.get("audio_path")],
                     key=lambda x: x["start_ms"])
    for it in ordered:
        data = decode_to_mono(it["audio_path"], sr)
        start_ms = int(it["start_ms"])
        # shift 策略已作废（与重叠硬阻断冲突）；仅 keep / truncate
        slot = int(it["end_ms"]) - start_ms
        if policy == "truncate" and slot > 0:
            data = data[: int(slot / 1000.0 * sr)]
        pos = int(start_ms / 1000.0 * sr)
        if pos >= total:
            continue
        n = min(len(data), total - pos)
        if n <= 0:
            continue
        seg = data[:n]
        # 后句覆盖前句尾部（keep 策略允许重叠）
        buf[pos:pos + n, :] = seg[:, None]
        used.append(it["id"])
    peak = float(np.max(np.abs(buf))) if buf.size else 0.0
    if peak > 0.98:
        buf = buf * (0.98 / peak)
    write_wav(out_path, buf, sr)
    return used


# ---------------------------------------------------------------------------
# ffmpeg 编码
# ---------------------------------------------------------------------------


def run_export(video_path, ass_path, mix_path, out_path, workdir, export_cfg,
               crf=18, preset="medium", progress_cb=None, keep_original_audio=False):
    cmd = [ffmpeg_bin(), "-y", "-hide_banner", "-progress", "pipe:1", "-nostats",
           "-i", os.path.relpath(video_path, workdir)]
    if mix_path and not keep_original_audio:
        cmd += ["-i", os.path.relpath(mix_path, workdir)]
    vf = None
    if ass_path:
        rel = os.path.relpath(ass_path, workdir).replace("\\", "/")
        vf = "ass=%s" % rel.replace(":", "\\:")
    if vf:
        cmd += ["-vf", vf]
    cmd += ["-map", "0:v:0"]
    if mix_path and not keep_original_audio:
        cmd += ["-map", "1:a:0"]
    else:
        cmd += ["-map", "0:a?"]
    cmd += ["-c:v", export_cfg.get("video_codec", "libx264"),
            "-preset", preset,
            "-crf", str(int(crf)),
            "-pix_fmt", export_cfg.get("pix_fmt", "yuv420p")]
    if mix_path and not keep_original_audio:
        cmd += ["-c:a", export_cfg.get("audio_codec", "aac"),
                "-b:a", export_cfg.get("audio_bitrate", "192k"),
                "-ar", str(int(export_cfg.get("audio_sample_rate", 48000))),
                "-ac", str(int(export_cfg.get("audio_channels", 2)))]
    else:
        cmd += ["-c:a", "copy"]
    cmd += ["-movflags", "+faststart", os.path.relpath(out_path, workdir)]

    # stderr 并入 stdout 一起读：避免 stderr 管道写满导致 ffmpeg 阻塞（死锁）
    proc = subprocess.Popen(cmd, cwd=workdir, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
    total_ms = 0
    err_lines = []
    try:
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("out_time_ms="):
                try:
                    total_ms = int(line.split("=", 1)[1])
                except ValueError:
                    pass
                if progress_cb:
                    progress_cb(total_ms)
            elif line and not re.match(r"^[a-z_]+=", line):
                if len(err_lines) < 200:
                    err_lines.append(line)
        proc.wait(timeout=7200)
    except Exception:
        proc.kill()
        raise
    err = "\n".join(err_lines)
    if proc.returncode != 0:
        raise ApiError(500, "INTERNAL_ERROR", "导出编码失败：%s" % err.strip()[-400:])
    return err
