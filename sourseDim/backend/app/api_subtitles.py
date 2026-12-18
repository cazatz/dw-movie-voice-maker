# -*- coding: utf-8 -*-
"""字幕 CRUD、批量、拆分、合并、替换与样式。"""
from __future__ import annotations

import os
import re

from fastapi import APIRouter, Depends, Query

from . import auth, config, db, voices, workspace as ws
from .errors import ApiError, conflict, not_found, validation
from .services import export as export_svc
from .util import new_id, norm_text

router = APIRouter()

# M9：括号内已含量词、括号外又加量词 —— 典型灾难性回溯结构，直接拒绝
_UNSAFE_RE = re.compile(r"\([^()]*[+*{][^()]*\)\s*[+*{]")


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _state_snapshot(ws_id):
    row = ws.get_ws(ws_id)
    cfg = config.CONFIG.get()
    subs = db.q("SELECT * FROM subtitles WHERE workspace_id=? ORDER BY sort_order", (ws_id,))
    return {
        "rev": int(row["rev"]),
        "subtitles": [ws.serialize_subtitle(s, cfg) for s in subs],
        "style": ws.get_style(ws_id),
    }


def _check_rev(ws_id, base_rev):
    row = ws.get_ws(ws_id)
    if base_rev is None:
        raise validation("base_rev 必填", details={"field": "base_rev"})
    try:
        base = int(base_rev)
    except (TypeError, ValueError):
        raise validation("base_rev 必须是整数", details={"field": "base_rev"})
    if base != int(row["rev"]):
        raise conflict("base_rev 已过期，请刷新后重试",
                       details={"current_rev": int(row["rev"]), "your_base_rev": base,
                                "state": _state_snapshot(ws_id)})
    return row


def _reorder(conn, ws_id):
    rows = conn.execute(
        "SELECT id FROM subtitles WHERE workspace_id=? ORDER BY start_ms, end_ms, id",
        (ws_id,)).fetchall()
    for i, r in enumerate(rows):
        conn.execute("UPDATE subtitles SET sort_order=? WHERE id=?", (i, r["id"]))


def _delete_audio_files(ws_id, sid):
    for p in (ws.tts_path(ws_id, sid), ws.tts_raw_path(ws_id, sid),
              ws.cv_path(ws_id, sid), ws.cv_src_path(ws_id, sid)):
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass


def _reset_audio(conn, sid):
    conn.execute(
        "UPDATE subtitles SET audio_status='none', audio_error=NULL, audio_dur_ms=NULL, "
        "audio_voice_id=NULL, audio_voice_kind=NULL, audio_voice=NULL, "
        "audio_voice_entry_id=NULL, audio_voice_name=NULL, audio_is_a23=NULL, "
        "audio_gen_at=NULL, "
        "cv_status='none', cv_error=NULL, cv_dur_ms=NULL, cv_gen_at=NULL, "
        "cv_voice_entry_id=NULL, cv_voice_name=NULL, "
        "selected_source='tts' WHERE id=?", (sid,))


_RESTORE_ORIGINS = ("asr", "manual", "split", "merge")
_RESTORE_AUDIO_STATES = ("none", "ready", "stale", "failed")


def _restore_one(conn, ws_id, op, cfg):
    """H4 撤销/重做：按给定快照恢复一条字幕。

    存在则更新，不存在则按原 id 重新插入（删除/拆分/合并的逆操作）。
    N4：origin/asr_text/asr_start_ms/asr_end_ms 一律以服务端为准
    （现存行 > 删除时落盘的服务端快照 > manual 兜底），请求体同名字段被忽略，
    防止客户端伪造 asr_* 骗取 cv_eligible；恢复后统一重算 cv_state。
    音频文件若已随删除/拆分/合并被清掉，对应状态回落 none，
    避免出现「已配音」但文件不存在的悬空状态。
    """
    sid = op.get("id")
    if not isinstance(sid, str) or not sid:
        raise validation("restore 需要字幕 id", details={"field": "id"})
    _validate_times(op.get("start_ms"), op.get("end_ms"), _duration(ws_id))
    _check_text(op.get("text", ""), cfg)
    want_tts = op.get("audio_status")
    want_cv = op.get("cv_status")
    # N4：取值域校验——pending/running 等 transient 态不允许被“恢复”出来
    for field, val in (("audio_status", want_tts), ("cv_status", want_cv)):
        if val is not None and val not in _RESTORE_AUDIO_STATES:
            raise validation("%s 只允许 %s（不能恢复 transient 状态）"
                             % (field, "/".join(_RESTORE_AUDIO_STATES)),
                             details={"field": field})
    words = op.get("words")
    words_json = db.jdump(words) if isinstance(words, list) else None
    row = conn.execute("SELECT * FROM subtitles WHERE id=? AND workspace_id=?",
                       (sid, ws_id)).fetchone()
    if row is not None:
        # 现存行：origin/asr_* 原样保留（服务端权威），只恢复文本/时间/词
        conn.execute(
            "UPDATE subtitles SET start_ms=?, end_ms=?, text=?, words=COALESCE(?, words) "
            "WHERE id=? AND workspace_id=?",
            (int(op["start_ms"]), int(op["end_ms"]), op.get("text", ""), words_json,
             sid, ws_id))
    else:
        snap = ws.load_deleted_subtitle(ws_id, sid)
        if snap is not None:
            origin = snap.get("origin") if snap.get("origin") in _RESTORE_ORIGINS else "manual"
            asr_text = snap.get("asr_text")
            asr_s, asr_e = snap.get("asr_start_ms"), snap.get("asr_end_ms")
            if words_json is None and isinstance(snap.get("words"), str):
                words_json = snap.get("words")
        else:
            origin, asr_text, asr_s, asr_e = "manual", None, None, None
        conn.execute(
            "INSERT INTO subtitles(id, workspace_id, start_ms, end_ms, text, words, "
            "sort_order, origin, asr_text, asr_start_ms, asr_end_ms, selected_source) "
            "VALUES (?,?,?,?,?,?,999999,?,?,?,?,'tts')",
            (sid, ws_id, int(op["start_ms"]), int(op["end_ms"]), op.get("text", ""),
             words_json, origin, asr_text, asr_s, asr_e))
        ws.drop_deleted_subtitle(ws_id, sid)

    if want_tts in ("ready", "stale") and not os.path.isfile(ws.tts_path(ws_id, sid)):
        want_tts = None
    if want_cv == "ready" and not os.path.isfile(ws.cv_path(ws_id, sid)):
        want_cv = None
    if want_tts is None and want_cv is None:
        _reset_audio(conn, sid)
    else:
        if want_tts is None:
            conn.execute(
                "UPDATE subtitles SET audio_status='none', audio_error=NULL, audio_dur_ms=NULL, "
                "audio_voice_id=NULL, audio_voice_kind=NULL, audio_voice=NULL, "
                "audio_voice_entry_id=NULL, audio_voice_name=NULL, audio_is_a23=NULL, "
                "audio_gen_at=NULL WHERE id=?", (sid,))
        else:
            conn.execute(
                "UPDATE subtitles SET audio_status=?, audio_error=?, audio_dur_ms=?, "
                "audio_voice_id=?, audio_voice_kind=?, audio_voice=?, audio_voice_entry_id=?, "
                "audio_voice_name=?, audio_is_a23=?, audio_gen_at=? WHERE id=?",
                (want_tts, op.get("audio_error"), op.get("audio_dur_ms"),
                 op.get("audio_voice_id"), op.get("audio_voice_kind"), op.get("audio_voice"),
                 op.get("audio_voice_entry_id"), op.get("audio_voice_name"),
                 op.get("audio_is_a23"), op.get("audio_gen_at"), sid))
        if want_cv is None:
            conn.execute(
                "UPDATE subtitles SET cv_status='none', cv_error=NULL, cv_dur_ms=NULL, "
                "cv_gen_at=NULL, cv_voice_entry_id=NULL, cv_voice_name=NULL WHERE id=?", (sid,))
        else:
            conn.execute(
                "UPDATE subtitles SET cv_status=?, cv_error=?, cv_dur_ms=?, cv_gen_at=?, "
                "cv_voice_entry_id=?, cv_voice_name=? WHERE id=?",
                (want_cv, op.get("cv_error"), op.get("cv_dur_ms"), op.get("cv_gen_at"),
                 op.get("cv_voice_entry_id"), op.get("cv_voice_name"), sid))
    # N4：恢复后统一重算 cv_state；selected_source=cv 仅当 CV ready 且该句仍合规
    final = conn.execute("SELECT * FROM subtitles WHERE id=? AND workspace_id=?",
                         (sid, ws_id)).fetchone()
    eligible, _reason = ws.cv_state(final, cfg)
    conn.execute("UPDATE subtitles SET selected_source=? WHERE id=?",
                 ("cv" if (op.get("selected_source") == "cv" and want_cv == "ready"
                           and eligible) else "tts", sid))
    return sid



def _validate_times(start_ms, end_ms, duration_ms):
    if not isinstance(start_ms, int) or not isinstance(end_ms, int):
        raise validation("start_ms / end_ms 必须是整数毫秒")
    if start_ms < 0:
        raise validation("start_ms 不能为负")
    if end_ms <= start_ms:
        raise validation("end_ms 必须大于 start_ms")
    if duration_ms and end_ms > duration_ms:
        raise validation("end_ms 超出视频时长")


def _duration(ws_id):
    row = ws.get_ws(ws_id)
    meta = db.jload(row["media_meta"]) or {}
    return int(meta.get("duration_ms") or 0)


def _check_text(text, cfg):
    if not isinstance(text, str):
        raise validation("text 必须是字符串")
    if len(text) > int(cfg["limits"]["max_text_chars"]):
        raise validation("text 超过长度上限 %d" % int(cfg["limits"]["max_text_chars"]))


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------


@router.get("/workspaces/{ws_id}/subtitles")
def list_subtitles(ws_id: str, user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_read(user, row)
    cfg = config.CONFIG.get()
    subs = db.q("SELECT * FROM subtitles WHERE workspace_id=? ORDER BY sort_order", (ws_id,))
    return {"rev": int(row["rev"]), "items": [ws.serialize_subtitle(s, cfg) for s in subs]}


# ---------------------------------------------------------------------------
# 新建
# ---------------------------------------------------------------------------


@router.post("/workspaces/{ws_id}/subtitles", status_code=201)
def create_subtitle(ws_id: str, body: dict, user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_write(user, row)
    cfg = config.CONFIG.get()
    body = body or {}
    _check_rev(ws_id, body.get("base_rev"))
    _validate_times(body.get("start_ms"), body.get("end_ms"), _duration(ws_id))
    _check_text(body.get("text", ""), cfg)
    cnt = db.q1("SELECT COUNT(*) AS c FROM subtitles WHERE workspace_id=?", (ws_id,))
    if int(cnt["c"]) >= int(cfg["limits"]["max_subtitles"]):
        raise validation("字幕条数已达上限")

    sid = new_id("s_")
    with db.Txn() as conn:
        conn.execute(
            "INSERT INTO subtitles(id, workspace_id, start_ms, end_ms, text, words, "
            "sort_order, origin, asr_text, asr_start_ms, asr_end_ms, selected_source) "
            "VALUES (?,?,?,?,?,NULL,999999,'manual',NULL,NULL,NULL,'tts')",
            (sid, ws_id, body["start_ms"], body["end_ms"], body.get("text", "")))
        _reorder(conn, ws_id)
        rev = db.bump_rev(conn, ws_id)
    ws.snapshot_subtitles(ws_id)
    return {"rev": rev, "item": ws.serialize_subtitle(ws.get_subtitle(ws_id, sid), cfg)}


# ---------------------------------------------------------------------------
# 修改
# ---------------------------------------------------------------------------


def _patch_one(conn, ws_id, sid, changes, cfg):
    row = conn.execute("SELECT * FROM subtitles WHERE id=? AND workspace_id=?",
                       (sid, ws_id)).fetchone()
    if row is None:
        raise not_found("字幕不存在")
    new_start = int(changes.get("start_ms", row["start_ms"]))
    new_end = int(changes.get("end_ms", row["end_ms"]))
    new_text = changes.get("text", row["text"])
    _validate_times(new_start, new_end, _duration(ws_id))
    _check_text(new_text, cfg)
    text_changed = norm_text(new_text) != norm_text(row["text"])
    timeline_changed = (new_start != int(row["start_ms"]) or new_end != int(row["end_ms"]))

    audio_status = row["audio_status"]
    if text_changed and audio_status == "ready":
        audio_status = "stale"
    conn.execute(
        "UPDATE subtitles SET start_ms=?, end_ms=?, text=?, audio_status=? WHERE id=?",
        (new_start, new_end, new_text, audio_status, sid))

    # cv_eligible 实时重算；若不再合规且 selected_source=='cv' → 自动改回 tts
    updated = conn.execute("SELECT * FROM subtitles WHERE id=?", (sid,)).fetchone()
    eligible, _reason = ws.cv_state(updated, cfg)
    if not eligible and updated["selected_source"] == "cv":
        conn.execute("UPDATE subtitles SET selected_source='tts' WHERE id=?", (sid,))
    return sid


@router.patch("/workspaces/{ws_id}/subtitles/{sid}")
def patch_subtitle(ws_id: str, sid: str, body: dict, user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_write(user, row)
    cfg = config.CONFIG.get()
    body = body or {}
    _check_rev(ws_id, body.get("base_rev"))
    with db.Txn() as conn:
        _patch_one(conn, ws_id, sid, body, cfg)
        _reorder(conn, ws_id)
        rev = db.bump_rev(conn, ws_id)
    ws.snapshot_subtitles(ws_id)
    return {"rev": rev, "item": ws.serialize_subtitle(ws.get_subtitle(ws_id, sid), cfg)}


@router.delete("/workspaces/{ws_id}/subtitles/{sid}")
def delete_subtitle(ws_id: str, sid: str, base_rev: int = Query(None),
                    user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_write(user, row)
    _check_rev(ws_id, base_rev)
    voices.purge_history(ws_id, sid)
    with db.Txn() as conn:
        r = conn.execute("SELECT * FROM subtitles WHERE id=? AND workspace_id=?",
                         (sid, ws_id)).fetchone()
        if r is None:
            raise not_found("字幕不存在")
        ws.save_deleted_subtitle(ws_id, r)   # N4：服务端快照，restore 只信它
        conn.execute("DELETE FROM subtitles WHERE id=?", (sid,))
        _reorder(conn, ws_id)
        rev = db.bump_rev(conn, ws_id)
    _delete_audio_files(ws_id, sid)
    ws.snapshot_subtitles(ws_id)
    return {"rev": rev}


# ---------------------------------------------------------------------------
# 批量
# ---------------------------------------------------------------------------


@router.post("/workspaces/{ws_id}/subtitles/batch")
def batch_subtitles(ws_id: str, body: dict, user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_write(user, row)
    cfg = config.CONFIG.get()
    body = body or {}
    _check_rev(ws_id, body.get("base_rev"))
    ops = body.get("ops")
    if not isinstance(ops, list) or not ops:
        raise validation("ops 必须是非空数组", details={"field": "ops"})

    failed_index = None
    rev = None
    try:
        with db.Txn() as conn:
            for i, op in enumerate(ops):
                kind = (op or {}).get("op")
                try:
                    if kind == "update":
                        _patch_one(conn, ws_id, op["id"], op, cfg)
                    elif kind == "delete":
                        r = conn.execute("SELECT * FROM subtitles WHERE id=? AND workspace_id=?",
                                         (op.get("id"), ws_id)).fetchone()
                        if r is None:
                            raise not_found("字幕不存在")
                        ws.save_deleted_subtitle(ws_id, r)   # N4：服务端快照
                        voices.purge_history(ws_id, op["id"])
                        conn.execute("DELETE FROM subtitles WHERE id=?", (op["id"],))
                    elif kind == "create":
                        _validate_times(op.get("start_ms"), op.get("end_ms"), _duration(ws_id))
                        _check_text(op.get("text", ""), cfg)
                        conn.execute(
                            "INSERT INTO subtitles(id, workspace_id, start_ms, end_ms, text, "
                            "words, sort_order, origin, selected_source) "
                            "VALUES (?,?,?,?,?,NULL,999999,'manual','tts')",
                            (new_id("s_"), ws_id, op["start_ms"], op["end_ms"],
                             op.get("text", "")))
                    elif kind == "restore":
                        # H4：撤销/重做用——按快照恢复（存在则更新，不存在则按原 id 插回）
                        _restore_one(conn, ws_id, op, cfg)
                    else:
                        raise validation("未知的 op：%s" % kind)
                except Exception:
                    failed_index = i
                    raise
            _reorder(conn, ws_id)
            rev = db.bump_rev(conn, ws_id)
    except Exception as e:
        if failed_index is not None:
            # N8：保留原始错误码/状态（如 404 NOT_FOUND），只附加 failed_op_index
            if isinstance(e, ApiError):
                details = dict(e.details or {})
                details["failed_op_index"] = failed_index
                raise ApiError(e.status, e.code, e.message, details) from None
            raise validation("批量操作失败（已整体回滚）",
                             details={"failed_op_index": failed_index, "reason": str(e)[:200]})
        raise
    ws.snapshot_subtitles(ws_id)
    subs = db.q("SELECT * FROM subtitles WHERE workspace_id=? ORDER BY sort_order", (ws_id,))
    return {"rev": rev, "applied": len(ops),
            "items": [ws.serialize_subtitle(s, cfg) for s in subs]}


# ---------------------------------------------------------------------------
# 拆分 / 合并
# ---------------------------------------------------------------------------


@router.post("/workspaces/{ws_id}/subtitles/{sid}/split")
def split_subtitle(ws_id: str, sid: str, body: dict, user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_write(user, row)
    cfg = config.CONFIG.get()
    body = body or {}
    _check_rev(ws_id, body.get("base_rev"))
    src = ws.get_subtitle(ws_id, sid)
    text = src["text"] or ""
    at_ms = body.get("at_ms")
    at_char = body.get("at_char_index")
    if at_char is None and at_ms is None:
        raise validation("必须提供 at_ms 或 at_char_index")
    if at_char is not None:
        if not isinstance(at_char, int) or not (0 < at_char < len(text)):
            raise validation("at_char_index 必须在 (0, 文本长度) 之间")
        left_text, right_text = text[:at_char], text[at_char:]
        ratio = at_char / float(len(text))
        cut_ms = int(src["start_ms"] + (src["end_ms"] - src["start_ms"]) * ratio)
    else:
        if not isinstance(at_ms, int) or not (src["start_ms"] < at_ms < src["end_ms"]):
            raise validation("at_ms 必须在字幕时间范围内")
        ratio = (at_ms - src["start_ms"]) / float(src["end_ms"] - src["start_ms"])
        k = max(1, min(len(text) - 1, int(round(len(text) * ratio)))) if len(text) > 1 else 1
        left_text, right_text = text[:k], text[k:]
        cut_ms = at_ms
    if not left_text.strip() or not right_text.strip():
        raise validation("拆分后不能产生空字幕")

    id1, id2 = new_id("s_"), new_id("s_")
    voices.purge_history(ws_id, sid)
    with db.Txn() as conn:
        ws.save_deleted_subtitle(ws_id, src)   # N4：拆分前落服务端快照
        conn.execute("DELETE FROM subtitles WHERE id=?", (sid,))
        for nid, st, ed, tx in ((id1, src["start_ms"], cut_ms, left_text),
                                (id2, cut_ms, src["end_ms"], right_text)):
            conn.execute(
                "INSERT INTO subtitles(id, workspace_id, start_ms, end_ms, text, words, "
                "sort_order, origin, selected_source) VALUES (?,?,?,?,?,NULL,999999,'split','tts')",
                (nid, ws_id, st, ed, tx))
        _reorder(conn, ws_id)
        rev = db.bump_rev(conn, ws_id)
    _delete_audio_files(ws_id, sid)
    ws.snapshot_subtitles(ws_id)
    items = [ws.serialize_subtitle(ws.get_subtitle(ws_id, i), cfg) for i in (id1, id2)]
    return {"rev": rev, "items": items}


@router.post("/workspaces/{ws_id}/subtitles/merge")
def merge_subtitles(ws_id: str, body: dict, user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_write(user, row)
    cfg = config.CONFIG.get()
    body = body or {}
    _check_rev(ws_id, body.get("base_rev"))
    ids = body.get("ids")
    if not isinstance(ids, list) or len(ids) < 2:
        raise validation("ids 至少需要 2 条", details={"field": "ids"})
    rows = [ws.get_subtitle(ws_id, i) for i in ids]
    rows.sort(key=lambda r: r["start_ms"])
    # M5：选中项必须在全局时间轴上连续相邻（下标连续），否则拒绝
    order = [r["id"] for r in db.q(
        "SELECT id FROM subtitles WHERE workspace_id=? ORDER BY start_ms, end_ms, id",
        (ws_id,))]
    idxs = sorted(order.index(i) for i in ids)
    if idxs != list(range(idxs[0], idxs[0] + len(idxs))):
        raise validation("只能合并相邻字幕（选中项在时间轴上必须连续）")
    text = "".join((r["text"] or "") for r in rows)
    _check_text(text, cfg)
    nid = new_id("s_")
    for r in rows:
        voices.purge_history(ws_id, r["id"])
    with db.Txn() as conn:
        for r in rows:
            ws.save_deleted_subtitle(ws_id, r)   # N4：合并前落服务端快照
            conn.execute("DELETE FROM subtitles WHERE id=?", (r["id"],))
        conn.execute(
            "INSERT INTO subtitles(id, workspace_id, start_ms, end_ms, text, words, "
            "sort_order, origin, selected_source) VALUES (?,?,?,?,?,NULL,999999,'merge','tts')",
            (nid, ws_id, rows[0]["start_ms"], rows[-1]["end_ms"], text))
        _reorder(conn, ws_id)
        rev = db.bump_rev(conn, ws_id)
    for r in rows:
        _delete_audio_files(ws_id, r["id"])
    ws.snapshot_subtitles(ws_id)
    return {"rev": rev, "item": ws.serialize_subtitle(ws.get_subtitle(ws_id, nid), cfg),
            "removed_ids": [r["id"] for r in rows]}


# ---------------------------------------------------------------------------
# 查找替换
# ---------------------------------------------------------------------------


def _remap_words(words, old_text, new_text, start_ms, end_ms):
    if not words:
        return None
    old_len = max(1, len(old_text))
    ratio = len(new_text) / float(old_len)
    out = []
    span = end_ms - start_ms
    for w in words:
        try:
            ws_ = int(w["start_ms"])
            we_ = int(w["end_ms"])
        except Exception:
            continue
        ns = start_ms + int((ws_ - start_ms) * ratio)
        ne = start_ms + int((we_ - start_ms) * ratio)
        ns = max(start_ms, min(end_ms, ns))
        ne = max(ns, min(end_ms, ne))
        out.append({"text": w.get("text") or "", "start_ms": ns, "end_ms": ne})
    if not out:
        return None
    return out


@router.post("/workspaces/{ws_id}/subtitles/replace")
def replace_subtitles(ws_id: str, body: dict, user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_write(user, row)
    cfg = config.CONFIG.get()
    body = body or {}
    _check_rev(ws_id, body.get("base_rev"))
    find = body.get("find")
    repl = body.get("replace")
    if not isinstance(find, str) or not find:
        raise validation("find 不能为空", details={"field": "find"})
    if not isinstance(repl, str):
        raise validation("replace 必须是字符串", details={"field": "replace"})
    use_regex = bool(body.get("regex"))
    case_sensitive = bool(body.get("case_sensitive", True))
    scope = body.get("scope") or "all"
    ids = body.get("ids") or []

    # M9：限制 find 长度 + 拒绝嵌套量词（(a+)+ / (.*)* 等灾难性回溯来源）
    if len(find) > 200:
        raise validation("find 超过长度上限 200", details={"field": "find"})
    if use_regex and _UNSAFE_RE.search(find):
        raise validation("正则含嵌套量词，可能导致灾难性回溯，请简化表达式",
                         details={"field": "find"})

    if use_regex:
        try:
            pattern = re.compile(find, 0 if case_sensitive else re.IGNORECASE)
        except re.error as e:
            raise validation("正则表达式非法：%s" % e, details={"field": "find"})
    else:
        pattern = re.compile(re.escape(find), 0 if case_sensitive else re.IGNORECASE)

    rows = db.q("SELECT * FROM subtitles WHERE workspace_id=? ORDER BY sort_order", (ws_id,))
    if scope == "selection":
        idset = set(ids)
        rows = [r for r in rows if r["id"] in idset]

    # N7：字面量替换时 repl 是纯文本（反斜杠/\\1 不解释）；正则模式 repl 模板非法 → 422 而非 500
    if use_regex:
        try:
            pattern.sub(repl, "")   # 模板预解析（无匹配也会解析）：非法 → 422 而非 500
        except (re.error, IndexError) as e:
            raise validation("replace 模板非法：%s" % e, details={"field": "replace"})
    sub_fn = lambda _m: repl  # noqa: E731  字面量分支：repl 按纯文本回填

    matched = 0
    changed = 0
    with db.Txn() as conn:
        for r in rows:
            old = r["text"] or ""
            n = len(pattern.findall(old))
            if n == 0:
                continue
            matched += n
            new = pattern.sub(repl if use_regex else sub_fn, old)
            if new == old:
                continue
            changed += 1
            audio_status = r["audio_status"]
            if audio_status == "ready":
                audio_status = "stale"
            words = _remap_words(db.jload(r["words"]), old, new,
                                 int(r["start_ms"]), int(r["end_ms"]))
            conn.execute("UPDATE subtitles SET text=?, words=?, audio_status=? WHERE id=?",
                         (new, db.jdump(words), audio_status, r["id"]))
            # B2/E-9：文本被批量替换后重算 cv_state；已选 CV 不再合规 → 自动改回 tts
            updated = conn.execute("SELECT * FROM subtitles WHERE id=?",
                                   (r["id"],)).fetchone()
            eligible, _reason = ws.cv_state(updated, cfg)
            if not eligible and updated["selected_source"] == "cv":
                conn.execute("UPDATE subtitles SET selected_source='tts' WHERE id=?",
                             (r["id"],))
        rev = db.bump_rev(conn, ws_id)
    ws.snapshot_subtitles(ws_id)
    subs = db.q("SELECT * FROM subtitles WHERE workspace_id=? ORDER BY sort_order", (ws_id,))
    return {"rev": rev, "matched_count": matched, "changed_subtitle_count": changed,
            "items": [ws.serialize_subtitle(s, cfg) for s in subs]}


# ---------------------------------------------------------------------------
# 样式
# ---------------------------------------------------------------------------


@router.get("/workspaces/{ws_id}/style")
def get_style(ws_id: str, user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_read(user, row)
    return {"rev": int(row["rev"]), "style": ws.get_style(ws_id)}


@router.put("/workspaces/{ws_id}/style")
def put_style(ws_id: str, body: dict, user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_write(user, row)
    body = body or {}
    _check_rev(ws_id, body.get("base_rev"))
    current = ws.get_style(ws_id)
    merged = dict(current)
    merged.update(body.get("style") or {})
    normalized, errors = export_svc.validate_style(merged)
    if errors:
        raise validation("样式字段非法", details={"fields": errors})
    ws.save_style(ws_id, normalized)
    with db.Txn() as conn:
        rev = db.bump_rev(conn, ws_id)
    return {"rev": rev, "style": normalized}
