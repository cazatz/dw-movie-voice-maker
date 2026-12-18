# -*- coding: utf-8 -*-
"""通用工具：ID、时间、文本规范化、Range 文件响应、日志脱敏。"""
from __future__ import annotations

import os
import re
import secrets
from datetime import datetime, timezone

from fastapi.responses import Response

# ---------------------------------------------------------------------------
# ID / 时间
# ---------------------------------------------------------------------------


def new_id(prefix: str) -> str:
    return "%s%s" % (prefix, secrets.token_hex(6))


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_ts() -> float:
    return datetime.now(timezone.utc).timestamp()


def iso_from_ts(ts):
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# 文本规范化（cv_eligible 判定用）
# ---------------------------------------------------------------------------

# E-4 口径：全角标点转半角（保留，不删）+ 去零宽字符 + 只去首尾空白。
# **不做** NFKC / 繁简 / 数字规范化 / 删标点 / 删内部空白（评审 B1）。
_HALF = str.maketrans({
    "，": ",", "。": ".", "！": "!", "？": "?", "；": ";", "：": ":",
    "、": ",", "（": "(", "）": ")", "《": "<", "》": ">",
    "【": "[", "】": "]", "「": '"', "」": '"', "『": '"', "』": '"',
    "“": '"', "”": '"', "‘": "'", "’": "'",
})
_ZW = set("​‌‍﻿")


def norm_text(s):
    """用于「字幕文字是否与 ASR 原文完全相同」的判定（E-4）。"""
    s = str(s or "").translate(_HALF)
    s = "".join(ch for ch in s if ch not in _ZW)
    return s.strip()


# ---------------------------------------------------------------------------
# 脱敏
# ---------------------------------------------------------------------------

_REDACT_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._\-]{16,}"),
]


def redact(text):
    """把任何可能的密钥片段替换成掩码。用于日志与透出的上游消息。"""
    if text is None:
        return None
    s = str(text)
    for p in _REDACT_PATTERNS:
        s = p.sub("***REDACTED***", s)
    return s


def mask_key(key):
    """H-2：掩码不得含 Key 任何子串（含前/后缀）→ 仅长度 + SHA256 指纹。"""
    if not key:
        return None
    import hashlib
    k = str(key)
    fp = hashlib.sha256(k.encode("utf-8")).hexdigest()[:8]
    return "****(len=%d,sha256:%s)" % (len(k), fp)


# ---------------------------------------------------------------------------
# HTTP Range 文件响应
# ---------------------------------------------------------------------------


def file_response(path, media_type, range_header=None, filename=None, disposition="inline"):
    """支持 HTTP Range（206 / 200）。"""
    if not os.path.isfile(path):
        return Response(status_code=404, content=b"")
    size = os.path.getsize(path)
    start, end = 0, size - 1
    status = 200
    if range_header and range_header.startswith("bytes="):
        spec = range_header[6:].split(",")[0].strip()
        if "-" in spec:
            a, b = spec.split("-", 1)
            try:
                if a == "":
                    n = int(b)
                    start = max(0, size - n)
                else:
                    start = int(a)
                    if b:
                        end = min(int(b), size - 1)
            except ValueError:
                start, end = 0, size - 1
            else:
                if start > end or start >= size:
                    return Response(
                        status_code=416,
                        headers={"Content-Range": "bytes */%d" % size},
                    )
                status = 206
    length = end - start + 1
    with open(path, "rb") as f:
        f.seek(start)
        data = f.read(length)
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Cache-Control": "no-store",
    }
    if status == 206:
        headers["Content-Range"] = "bytes %d-%d/%d" % (start, end, size)
    if filename:
        # RFC 5987：中文文件名走 filename*，ASCII 回退名避免 latin-1 编码错误
        from urllib.parse import quote
        ascii_name = filename.encode("ascii", "ignore").decode("ascii") or "download"
        headers["Content-Disposition"] = '%s; filename="%s"; filename*=UTF-8\'\'%s' % (
            disposition, ascii_name, quote(filename))
    return Response(content=data, status_code=status, media_type=media_type, headers=headers)


# ---------------------------------------------------------------------------
# 杂项
# ---------------------------------------------------------------------------


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def ensure_dir(path):
    os.makedirs(path, exist_ok=True)
    return path


def safe_join(base, *parts):
    """防路径穿越：结果必须落在 base 之内。"""
    base = os.path.abspath(base)
    target = os.path.abspath(os.path.join(base, *parts))
    if target != base and not target.startswith(base + os.sep):
        raise ValueError("非法路径")
    return target
