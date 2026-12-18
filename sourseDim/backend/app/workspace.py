# -*- coding: utf-8 -*-
"""工作区目录布局、字幕序列化与 cv_eligible 派生判定。"""
from __future__ import annotations

import json
import os

from . import config, db, voices
from .errors import not_found
from .util import ensure_dir, norm_text, now_iso, safe_join

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".flv", ".m4v", ".ts", ".wmv"}


def ws_dir(ws_id):
    return safe_join(config.WORKSPACES_DIR, ws_id)


def ensure_ws_dirs(ws_id):
    base = ws_dir(ws_id)
    for sub in ("source", "derived", "asr", "subtitles", "style", "tts", "tts_raw",
                "cv_src", "cv", "history", "export", "tmp"):
        ensure_dir(os.path.join(base, sub))
    return base


def rel(*parts):
    return os.path.join(*parts)


def source_video_path(ws_id):
    base = os.path.join(ws_dir(ws_id), "source")
    if not os.path.isdir(base):
        return None
    for name in sorted(os.listdir(base)):
        if name.startswith("video.") and not name.startswith("video.new."):
            return os.path.join(base, name)
    return None


def derived_audio_path(ws_id):
    return os.path.join(ws_dir(ws_id), "derived", "audio.wav")


def peaks_path(ws_id):
    return os.path.join(ws_dir(ws_id), "derived", "peaks.json")


def tts_path(ws_id, sid):
    return os.path.join(ws_dir(ws_id), "tts", "%s.wav" % sid)


def tts_raw_path(ws_id, sid):
    """a23_seedvc 链路里「变声前的阿里云 TTS 原始输出」，仅留档，不参与导出。"""
    return os.path.join(ws_dir(ws_id), "tts_raw", "%s.wav" % sid)


def cv_src_path(ws_id, sid):
    return os.path.join(ws_dir(ws_id), "cv_src", "%s.wav" % sid)


def cv_path(ws_id, sid):
    return os.path.join(ws_dir(ws_id), "cv", "%s.wav" % sid)


def write_meta(ws_id, meta):
    p = os.path.join(ws_dir(ws_id), "meta.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)


def snapshot_subtitles(ws_id):
    """把当前字幕落盘到 subtitles/current.json（便于排障与恢复）。"""
    rows = db.q("SELECT * FROM subtitles WHERE workspace_id=? ORDER BY sort_order",
                (ws_id,))
    items = [serialize_subtitle(r) for r in rows]
    p = os.path.join(ws_dir(ws_id), "subtitles", "current.json")
    ensure_dir(os.path.dirname(p))
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"saved_at": now_iso(), "items": items}, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# N4：删除字幕的服务端快照（restore 的 origin/asr_* 只信服务端，不信客户端）
# ---------------------------------------------------------------------------


def _deleted_dir(ws_id):
    return os.path.join(ws_dir(ws_id), "subtitles", "deleted")


def save_deleted_subtitle(ws_id, row):
    """删除/拆分/合并前把整行落盘，供 restore 取回服务端权威的 origin/asr_*。"""
    d = _deleted_dir(ws_id)
    ensure_dir(d)
    p = os.path.join(d, "%s.json" % row["id"])
    with open(p, "w", encoding="utf-8") as f:
        json.dump(dict(row), f, ensure_ascii=False)


def load_deleted_subtitle(ws_id, sid):
    p = os.path.join(_deleted_dir(ws_id), "%s.json" % sid)
    if not os.path.isfile(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def drop_deleted_subtitle(ws_id, sid):
    try:
        os.remove(os.path.join(_deleted_dir(ws_id), "%s.json" % sid))
    except OSError:
        pass


def purge_deleted_snapshots(ws_id):
    d = _deleted_dir(ws_id)
    if os.path.isdir(d):
        for n in os.listdir(d):
            try:
                os.remove(os.path.join(d, n))
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------


def get_ws(ws_id, include_deleted=False):
    row = db.q1("SELECT * FROM workspaces WHERE id=?", (ws_id,))
    if row is None or (row["status"] == "deleted" and not include_deleted):
        raise not_found("工作区不存在")
    return row


def get_subtitle(ws_id, sid):
    row = db.q1("SELECT * FROM subtitles WHERE id=? AND workspace_id=?", (sid, ws_id))
    if row is None:
        raise not_found("字幕不存在")
    return row


# ---------------------------------------------------------------------------
# cv_eligible（派生字段，后端实时计算）
# ---------------------------------------------------------------------------


def cv_state(row, cfg=None):
    """返回 (cv_eligible, cv_ineligible_reason)。"""
    cfg = cfg or config.CONFIG.get()
    if row["origin"] == "manual":
        return False, "MANUAL_NEW"
    if row["origin"] in ("split", "merge"):
        return False, "DERIVED_FROM_SPLIT_OR_MERGE"
    if row["asr_text"] is None:
        return False, "MANUAL_NEW"
    if norm_text(row["text"]) != norm_text(row["asr_text"]):
        return False, "TEXT_MODIFIED"
    if (row["asr_start_ms"] is None or row["asr_end_ms"] is None
            or int(row["start_ms"]) != int(row["asr_start_ms"])
            or int(row["end_ms"]) != int(row["asr_end_ms"])):
        return False, "TIMELINE_MODIFIED"
    if not cfg["cv"].get("enabled"):
        return False, "SEEDVC_UNAVAILABLE"
    if cv_circuit_open():
        return False, "SEEDVC_UNAVAILABLE"
    return True, None


def cv_circuit_open():
    return db.kv_get("cv_circuit_open") == "1"


def set_cv_circuit(open_):
    db.kv_set("cv_circuit_open", "1" if open_ else "0")


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------


def audio_url(ws_id, sid, source):
    return "/api/v1/workspaces/%s/subtitles/%s/audio?source=%s" % (ws_id, sid, source)


def serialize_subtitle(row, cfg=None):
    cfg = cfg or config.CONFIG.get()
    eligible, reason = cv_state(row, cfg)
    tts_status = row["audio_status"]
    cv_status = row["cv_status"]
    voice_kind = row["audio_voice_kind"]
    ws_id, sid = row["workspace_id"], row["id"]
    tts = {
        "source": "tts",
        "status": tts_status,
        "url": audio_url(ws_id, sid, "tts") if tts_status in ("ready", "stale") else None,
        "duration_ms": row["audio_dur_ms"],
        "voice_id": row["audio_voice_id"],
        "voice_kind": voice_kind,
        "produces_a23": (voice_kind == "cloned") if voice_kind else None,
        "voice_entry_id": row["audio_voice_entry_id"],
        "voice_name": row["audio_voice_name"],
        "voice_entry_deleted": voices.entry_deleted(row["audio_voice_entry_id"]),
        "history": [voices.serialize_history(ws_id, sid, h)
                    for h in voices.list_history(ws_id, sid, "tts")],
        "error": row["audio_error"],
        "generated_at": row["audio_gen_at"],
    }
    # M8：CV 槽也明示音色类型 / 是否 a23（非 a23 的 local_reference 条目同样要标注）
    cv_kind = None
    cv_a23 = None
    if row["cv_voice_entry_id"]:
        ent = db.q1("SELECT voice_kind, is_a23 FROM voices WHERE id=?",
                    (row["cv_voice_entry_id"],))
        if ent is not None:
            cv_kind = ent["voice_kind"]
            cv_a23 = bool(ent["is_a23"])
    cv = {
        "source": "cv",
        "status": cv_status,
        "url": audio_url(ws_id, sid, "cv") if cv_status in ("ready", "stale") else None,
        "duration_ms": row["cv_dur_ms"],
        "voice_kind": cv_kind,
        "produces_a23": cv_a23,
        "is_a23": cv_a23,
        "voice_entry_id": row["cv_voice_entry_id"],
        "voice_name": row["cv_voice_name"],
        "voice_entry_deleted": voices.entry_deleted(row["cv_voice_entry_id"]),
        "history": [voices.serialize_history(ws_id, sid, h)
                    for h in voices.list_history(ws_id, sid, "cv")],
        "error": row["cv_error"],
        "generated_at": row["cv_gen_at"],
    }
    return {
        "id": row["id"],
        "start_ms": int(row["start_ms"]),
        "end_ms": int(row["end_ms"]),
        "text": row["text"],
        "words": db.jload(row["words"]),
        "origin": row["origin"],
        "asr_text": row["asr_text"],
        "asr_start_ms": row["asr_start_ms"],
        "asr_end_ms": row["asr_end_ms"],
        "cv_eligible": eligible,
        "cv_ineligible_reason": reason,
        "audio": {"tts": tts, "cv": cv, "selected_source": row["selected_source"]},
    }


def serialize_workspace(row, user=None, occupants=None):
    meta = db.jload(row["media_meta"]) or {}
    media = {
        "filename": meta.get("filename"),
        "duration_ms": meta.get("duration_ms"),
        "width": meta.get("width"),
        "height": meta.get("height"),
        "fps": meta.get("fps"),
        "has_audio": meta.get("has_audio"),
    }
    sc = db.q1("SELECT COUNT(*) AS c FROM subtitles WHERE workspace_id=?", (row["id"],))
    ar = db.q1("SELECT COUNT(*) AS c FROM subtitles WHERE workspace_id=? AND audio_status='ready'",
               (row["id"],))
    owner = db.q1("SELECT id, username FROM users WHERE id=?", (row["owner_id"],))
    return {
        "id": row["id"],
        "name": row["name"],
        "owner": {"id": owner["id"] if owner else None,
                  "username": owner["username"] if owner else None},
        "visibility": row["visibility"],
        "rev": int(row["rev"]),
        "status": row["status"],
        "media": media,
        "subtitle_count": int(sc["c"]) if sc else 0,
        "audio_ready_count": int(ar["c"]) if ar else 0,
        "occupants": occupants or [],
        "can_delete": bool(user and user["id"] == row["owner_id"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def get_style(ws_id):
    row = db.q1("SELECT style FROM styles WHERE workspace_id=?", (ws_id,))
    from .services.export import DEFAULT_STYLE
    if row is None:
        return dict(DEFAULT_STYLE)
    st = db.jload(row["style"]) or {}
    out = dict(DEFAULT_STYLE)
    out.update(st)
    return out


def save_style(ws_id, style):
    db.ex("INSERT INTO styles(workspace_id, style) VALUES(?,?) "
          "ON CONFLICT(workspace_id) DO UPDATE SET style=excluded.style",
          (ws_id, db.jdump(style)))
