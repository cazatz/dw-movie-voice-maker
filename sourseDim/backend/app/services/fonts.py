# -*- coding: utf-8 -*-
"""服务器字体列表（`fc-list` 实有字体）。

⚠️ 服务器没有 Noto Sans CJK SC 时 libass 会**静默回退**到 WenQuanYi Zen Hei，
   因此字体下拉只能列 `fc-list` 实有字体，导出前用 `fc-match` 校验，找不到即失败。
"""
from __future__ import annotations

import threading

from .media import run

_lock = threading.Lock()
_cache = None

_PREFERRED = [
    "Noto Sans CJK SC", "Source Han Sans CN", "Source Han Sans SC",
    "WenQuanYi Micro Hei", "WenQuanYi Zen Hei", "AR PL UMing CN",
]


def _fc(args):
    try:
        rc, out, err = run(["fc-list"] + args, timeout=60)
    except Exception:
        return []  # fontconfig 缺失（如本地 Windows 自测）→ 空列表，导出给 FONT_MISSING 告警
    if rc != 0:
        return []
    return out.decode("utf-8", "replace").splitlines()


def _families(lines):
    fams = set()
    for line in lines:
        for f in line.split(","):
            f = f.strip()
            if f:
                fams.add(f)
    return fams


def list_fonts(force=False):
    global _cache
    with _lock:
        if _cache is not None and not force:
            return _cache
        all_fams = _families(_fc([":", "family"]))
        zh_fams = _families(_fc([":lang=zh", "family"]))
        items = [{"family": f, "display_name": f, "cjk": f in zh_fams}
                 for f in sorted(all_fams)]
        default = None
        for p in _PREFERRED:
            if p in all_fams:
                default = p
                break
        if default is None:
            cjk = [i["family"] for i in items if i["cjk"]]
            default = cjk[0] if cjk else (items[0]["family"] if items else None)
        _cache = {"items": items, "default": default}
        return _cache


def font_available(family):
    if not family:
        return False
    data = list_fonts()
    return any(i["family"] == family for i in data["items"])


def fc_match(family):
    try:
        rc, out, err = run(["fc-match", "-f", "%{family}", family], timeout=30)
    except Exception:
        return None
    if rc != 0:
        return None
    return out.decode("utf-8", "replace").strip() or None
