# -*- coding: utf-8 -*-
"""词级时间戳 → 字幕断句（`02` §6.4）。

⚠️ 断句逻辑**不得依赖 `words[]` 条数**（实测同一请求体词数在 7–9 间浮动）。
所有切分判据只使用「字符数 / 时间 / 标点 / 间隔」。
"""
from __future__ import annotations

SENT_END = set("。！？；.!?;")
_PUNCT_STRIP = set(" \t\r\n　，。！？；：、,.!?;:“”\"'‘’（）()《》【】[]—…·-~`|/\\「」『』")


def _count(s):
    return sum(1 for ch in (s or "") if ch not in _PUNCT_STRIP and not ch.isspace())


def _last_char(s):
    s = (s or "").strip()
    return s[-1] if s else ""


def _first_char(s):
    s = (s or "").strip()
    return s[0] if s else ""


def flatten_words(sentences):
    out = []
    for s in sentences:
        for w in (s.get("words") or []):
            out.append({
                "text": str(w.get("text") or ""),
                "punctuation": str(w.get("punctuation") or ""),
                "start_ms": int(w.get("start_ms") or 0),
                "end_ms": int(w.get("end_ms") or 0),
            })
    out.sort(key=lambda w: (w["start_ms"], w["end_ms"]))
    return out


def _group(words, max_chars, hard_max_chars, max_duration_ms, max_gap_ms):
    groups = []
    cur = []
    cur_chars = 0
    for i, w in enumerate(words):
        cur.append(w)
        cur_chars += _count(w["text"])
        nxt = words[i + 1] if i + 1 < len(words) else None
        cut = False
        if nxt is None:
            cut = True
        else:
            tok = (w["text"] or "") + (w["punctuation"] or "")
            if _last_char(tok) in SENT_END:
                cut = True
            elif (nxt["start_ms"] - w["end_ms"]) > max_gap_ms:
                cut = True
            elif cur_chars >= hard_max_chars:
                cut = True
            elif cur_chars >= max_chars:
                cut = True
            elif (w["end_ms"] - cur[0]["start_ms"]) >= max_duration_ms:
                cut = True
        if cut:
            groups.append(cur)
            cur = []
            cur_chars = 0
    if cur:
        groups.append(cur)
    return groups


def _merge(groups, min_chars, min_duration_ms, hard_max_chars):
    # M1：过短（≤min_chars 且 <min_duration_ms）→ 与后一条合并
    i = 0
    while i < len(groups) - 1:
        g = groups[i]
        chars = sum(_count(w["text"]) for w in g)
        dur = g[-1]["end_ms"] - g[0]["start_ms"]
        nxt = groups[i + 1]
        nchars = sum(_count(w["text"]) for w in nxt)
        if chars <= min_chars and dur < min_duration_ms and (chars + nchars) <= hard_max_chars:
            groups[i] = g + nxt
            del groups[i + 1]
            continue
        i += 1
    # M2：孤词（前后都是句末标点且字符数 ≤ 1）→ 与前一条合并
    i = 1
    while i < len(groups):
        g = groups[i]
        chars = sum(_count(w["text"]) for w in g)
        prev = groups[i - 1]
        prev_tok = (prev[-1]["text"] or "") + (prev[-1]["punctuation"] or "")
        nxt = groups[i + 1] if i + 1 < len(groups) else None
        nxt_first = ""
        if nxt:
            nxt_first = (nxt[0]["text"] or "") + (nxt[0]["punctuation"] or "")
        if (chars <= 1 and _last_char(prev_tok) in SENT_END
                and nxt is not None and _first_char(nxt_first) in SENT_END):
            groups[i - 1] = prev + g
            del groups[i]
            continue
        i += 1
    return groups


def _text_of(group):
    s = "".join((w["text"] or "") + (w["punctuation"] or "") for w in group)
    # Step 6：去句末标点，保留句中逗号
    while s and s[-1] in SENT_END:
        s = s[:-1]
    return s.strip()


def segment(sentences, duration_ms, asr_cfg):
    """返回 (items, warnings)。items: [{start_ms,end_ms,text,words}]。"""
    max_chars = int(asr_cfg.get("max_chars") or 18)
    hard_max = int(asr_cfg.get("hard_max_chars") or 26)
    max_dur = int(asr_cfg.get("max_duration_ms") or 6000)
    max_gap = int(asr_cfg.get("max_gap_ms") or 600)
    min_chars = int(asr_cfg.get("min_chars") or 2)
    min_dur = int(asr_cfg.get("min_duration_ms") or 500)

    words = flatten_words(sentences)
    warnings = []
    if not words:
        return [], ["ASR 未返回词级时间戳"]

    groups = _group(words, max_chars, hard_max, max_dur, max_gap)
    groups = _merge(groups, min_chars, min_dur, hard_max)

    items = []
    for g in groups:
        start = int(g[0]["start_ms"])
        end = int(g[-1]["end_ms"])
        if end <= start:
            end = start + 100
        text = _text_of(g)
        if not text:
            continue
        items.append({
            "start_ms": start,
            "end_ms": end,
            "text": text,
            "words": [{"text": (w["text"] or "") + (w["punctuation"] or ""),
                       "start_ms": int(w["start_ms"]), "end_ms": int(w["end_ms"])}
                      for w in g],
        })

    # Step 5：不重叠、不越界
    for i in range(len(items) - 1):
        if items[i]["end_ms"] > items[i + 1]["start_ms"]:
            items[i]["end_ms"] = items[i + 1]["start_ms"]
            if items[i]["end_ms"] <= items[i]["start_ms"]:
                items[i]["end_ms"] = items[i]["start_ms"] + 1
    for it in items:
        if it["start_ms"] < 0:
            it["start_ms"] = 0
        if duration_ms and it["end_ms"] > duration_ms:
            it["end_ms"] = duration_ms
            if it["end_ms"] <= it["start_ms"]:
                it["start_ms"] = max(0, it["end_ms"] - 100)

    # 校验：升序 / 无倒退
    for i in range(len(items) - 1):
        if items[i]["start_ms"] > items[i + 1]["start_ms"]:
            warnings.append("断句结果出现时间倒退，已按起点重新排序")
            items.sort(key=lambda x: (x["start_ms"], x["end_ms"]))
            break

    # 汉字守恒
    before = sum(_count(w["text"]) for w in words)
    after = sum(_count(it["text"]) for it in items)
    if before != after:
        warnings.append("断句前后字符数不一致（%d → %d）" % (before, after))

    return items, warnings
