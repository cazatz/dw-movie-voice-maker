# -*- coding: utf-8 -*-
"""音色条目（v4）：播种、能力派生、生成取值、序列化与历史音频轮转。

契约：`02` §5.1（voices / audio_history）、§10.9（voice_entry_id）、§10.14（音色管理）。

🔒 红线：
  * 本模块的普通用户视图**不下发**上游 `voice_id` / `target_model` / 参考音频路径与体检值。
  * 能力为**派生值**；能力不足一律由调用方抛 `422 VOICE_MODE_UNSUPPORTED`，**绝不静默回落**。
  * 音色条目软删除**不级联**任何已生成音频；字幕上的 `*_voice_name` 是生成时快照。
"""
from __future__ import annotations

import hashlib
import os
import re

from . import config, db
from .errors import ApiError, validation
from .util import ensure_dir, new_id, now_iso, safe_join

SOURCE_TYPES = ("cloud_voice_id", "local_reference")
VOICE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{2,80}$")
NAME_MAX = 40
NOTE_MAX = 200

# 软删除条目的查询缓存：条目数量很少，避免每条字幕都查一次库
_DELETED_CACHE = {"epoch": -1, "ids": frozenset()}
_EPOCH = [0]


def _bump():
    _EPOCH[0] += 1


def entry_deleted(entry_id):
    """该音色条目当前是否已被软删除（派生字段 `voice_entry_deleted`）。"""
    if not entry_id:
        return False
    if _DELETED_CACHE["epoch"] != _EPOCH[0]:
        rows = db.q("SELECT id FROM voices WHERE deleted_at IS NOT NULL")
        _DELETED_CACHE["ids"] = frozenset(r["id"] for r in rows)
        _DELETED_CACHE["epoch"] = _EPOCH[0]
    return entry_id in _DELETED_CACHE["ids"]


# ---------------------------------------------------------------------------
# 能力派生
# ---------------------------------------------------------------------------


def ref_abs_path(row):
    p = row["ref_audio_path"]
    if not p:
        return None
    return p if os.path.isabs(p) else os.path.join(config.INSTANCE_DIR, p)


def tts_capable(row):
    # 定案②：能力按 source_type 派生 —— local_reference 仅 CV，永远不能 TTS；
    # cloned 专指云端复刻 voice_id。
    return bool(row["deleted_at"] is None
                and row["source_type"] == "cloud_voice_id"
                and row["voice_id"] and row["voice_kind"])


def cv_capable(row, cfg=None):
    if row["deleted_at"] is not None:
        return False
    p = ref_abs_path(row)
    if not p or not os.path.isfile(p):
        return False
    cfg = cfg or config.CONFIG.get()
    if not cfg["cv"].get("enabled"):
        return False
    from .services import audio as audio_svc
    ok, _reason = audio_svc.seedvc_ready(cfg)
    if not ok:
        return False
    from . import workspace as ws
    return not ws.cv_circuit_open()


def capabilities(row, cfg=None):
    return {"tts": tts_capable(row), "cv": cv_capable(row, cfg)}


def unavailable_reason(row, caps=None):
    """`GET /voices` 的 `unavailable_reason`：缺失的那一项能力的原因。"""
    caps = caps or capabilities(row)
    if caps["tts"] and caps["cv"]:
        return None
    if not caps["tts"]:
        return "NO_CLOUD_VOICE_ID"
    if not ref_abs_path(row) or not os.path.isfile(ref_abs_path(row)):
        return "NO_REFERENCE_AUDIO"
    return "CV_UNAVAILABLE"


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------


def get_entry(entry_id, include_deleted=False):
    row = db.q1("SELECT * FROM voices WHERE id=?", (entry_id,))
    if row is None or (row["deleted_at"] is not None and not include_deleted):
        raise ApiError(404, "VOICE_NOT_FOUND", "音色条目不存在",
                       {"voice_entry_id": entry_id})
    return row


def default_entry():
    return db.q1("SELECT * FROM voices WHERE is_default=1 AND deleted_at IS NULL")


def list_public():
    return db.q("SELECT * FROM voices WHERE deleted_at IS NULL AND enabled=1 "
                "ORDER BY is_default DESC, sort_order ASC, name ASC")


def list_all():
    return db.q("SELECT * FROM voices ORDER BY deleted_at IS NOT NULL, "
                "is_default DESC, sort_order ASC, name ASC")


def used_by_subtitles(entry_id):
    row = db.q1(
        "SELECT COUNT(*) AS c FROM subtitles "
        "WHERE audio_voice_entry_id=? OR cv_voice_entry_id=?", (entry_id, entry_id))
    return int(row["c"]) if row else 0


# ---------------------------------------------------------------------------
# 播种（幂等；不覆盖管理员后续修改）
# ---------------------------------------------------------------------------


def seed_builtin(cfg=None):
    """按 `[tts].voice` / `[tts].voice_kind` / `[cv].reference` 播种内置条目。

    返回 (builtin_id, a23_id)；已存在同名条目则跳过（幂等）。
    """
    cfg = cfg or config.CONFIG.get()
    builtin_id = db.kv_get("builtin_voice_entry_id")
    a23_id = db.kv_get("a23_voice_entry_id")

    if not builtin_id:
        voice = cfg["tts"]["voice"]
        kind = cfg["tts"]["voice_kind"]
        name = "a23" if kind == "cloned" else "系统预置音色（%s）" % voice
        row = db.q1("SELECT * FROM voices WHERE name=?", (name,))
        if row is None:
            vid = new_id("v_")
            with db.Txn() as conn:
                conn.execute("UPDATE voices SET is_default=0 WHERE is_default=1")
                conn.execute(
                    "INSERT INTO voices(id, name, source_type, voice_id, voice_kind, "
                    "target_model, is_a23, is_default, enabled, sort_order, note, "
                    "created_by, created_at) VALUES (?,?,?,?,?,?,?,1,1,10,?,?,?)",
                    (vid, name, "cloud_voice_id", voice, kind, cfg["tts"]["model"],
                     1 if kind == "cloned" else 0,
                     "内置音色条目（由 [tts].voice / [tts].voice_kind 播种）",
                     "system", now_iso()))
            _bump()
            builtin_id = vid
        else:
            builtin_id = row["id"]
        db.kv_set("builtin_voice_entry_id", builtin_id)

    if not a23_id:
        ref = cfg["cv"].get("reference")
        ref_abs = (ref if (ref and os.path.isabs(ref))
                   else (os.path.join(config.INSTANCE_DIR, ref) if ref else None))
        if ref_abs and os.path.isfile(ref_abs):
            row = db.q1("SELECT * FROM voices WHERE name=?", ("a23",))
            if row is None:
                vid = new_id("v_")
                with db.Txn() as conn:
                    conn.execute(
                        "INSERT INTO voices(id, name, source_type, voice_id, voice_kind, "
                        "target_model, is_a23, ref_audio_path, is_default, enabled, "
                        "sort_order, note, created_by, created_at) "
                        "VALUES (?,?,?,NULL,NULL,?,1,?,0,1,20,?,?,?)",
                        (vid, "a23", "local_reference", cfg["tts"]["model"], ref,
                         "a23 参考音频（本地 Seed-VC 零样本变声，仅 CV）。"
                         "云端复刻音色（voice-enrollment）未开通，故该条目不支持 TTS。",
                         "system", now_iso()))
                _bump()
                a23_id = vid
            else:
                a23_id = row["id"]
            db.kv_set("a23_voice_entry_id", a23_id)
    return builtin_id, a23_id


# ---------------------------------------------------------------------------
# 生成取值（§10.9 v4）
# ---------------------------------------------------------------------------


def resolve_for_generate(ws_id, voice_entry_id, mode, cfg=None):
    """返回 (entry_row, voice_source)。**不做任何静默回落**。"""
    cfg = cfg or config.CONFIG.get()
    if voice_entry_id:
        row = db.q1("SELECT * FROM voices WHERE id=?", (voice_entry_id,))
        if row is None or row["deleted_at"] is not None:
            raise ApiError(404, "VOICE_NOT_FOUND", "音色条目不存在或已删除",
                           {"voice_entry_id": voice_entry_id})
        if not int(row["enabled"]):
            raise validation("该音色条目已停用", code="VOICE_DISABLED",
                             details={"voice_entry_id": voice_entry_id})
        source = "request"
    else:
        wsrow = db.q1("SELECT last_voice_entry_id FROM workspaces WHERE id=?", (ws_id,))
        last = wsrow["last_voice_entry_id"] if wsrow else None
        row = None
        if last:
            row = db.q1("SELECT * FROM voices WHERE id=? AND deleted_at IS NULL "
                        "AND enabled=1", (last,))
            if row is not None:
                source = "workspace_last"
        if row is None:
            row = default_entry()
            source = "global_default"
        if row is None:
            raise ApiError(404, "VOICE_NOT_FOUND", "系统没有可用的音色条目")

    caps = capabilities(row, cfg)
    need = "tts" if mode == "tts" else "cv"
    if not caps[need]:
        raise validation(
            "该音色不具备 %s 所需能力（不做静默回落）" % need,
            code="VOICE_MODE_UNSUPPORTED",
            details={"voice_entry_id": row["id"], "voice_name": row["name"],
                     "required_capability": need,
                     "available_capabilities": sorted(k for k, v in caps.items() if v),
                     "unavailable_reason": unavailable_reason(row, caps)})
    return row, source


def remember_last_voice(ws_id, entry_id):
    db.ex("UPDATE workspaces SET last_voice_entry_id=? WHERE id=?", (entry_id, ws_id))


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------


def user_view(row, cfg=None):
    caps = capabilities(row, cfg)
    return {
        "id": row["id"],
        "name": row["name"],
        "source_type": row["source_type"],
        "is_default": bool(row["is_default"]),
        "is_a23": bool(row["is_a23"]),
        "sort_order": int(row["sort_order"]),
        "note": row["note"],
        "capabilities": caps,
        "unavailable_reason": unavailable_reason(row, caps),
    }


def admin_view(row, cfg=None):
    caps = capabilities(row, cfg)
    return {
        "id": row["id"],
        "name": row["name"],
        "source_type": row["source_type"],
        "voice_id": row["voice_id"],
        "voice_kind": row["voice_kind"],
        "target_model": row["target_model"],
        "is_a23": bool(row["is_a23"]),
        "ref_audio_path": row["ref_audio_path"],
        "ref_audio_sha256": row["ref_audio_sha256"],
        "ref_audio_bytes": row["ref_audio_bytes"],
        "ref_audio_duration_ms": row["ref_audio_duration_ms"],
        "ref_audio_sample_rate": row["ref_audio_sample_rate"],
        "ref_audio_channels": row["ref_audio_channels"],
        "ref_audio_original_name": row["ref_audio_original_name"],
        "is_default": bool(row["is_default"]),
        "enabled": bool(row["enabled"]),
        "sort_order": int(row["sort_order"]),
        "note": row["note"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "updated_by": row["updated_by"],
        "updated_at": row["updated_at"],
        "deleted_at": row["deleted_at"],
        "capabilities": caps,
        "unavailable_reason": unavailable_reason(row, caps),
        "used_by_subtitles": used_by_subtitles(row["id"]),
        "preview_available": bool(caps["tts"]),
    }


# ---------------------------------------------------------------------------
# 历史音频（§5.1 audio_history）
# ---------------------------------------------------------------------------


def current_path(ws_id, sid, source):
    base = safe_join(config.WORKSPACES_DIR, ws_id)
    if source == "tts":
        return os.path.join(base, "tts", "%s.wav" % sid)
    return os.path.join(base, "cv", "%s.wav" % sid)


def history_abs_path(ws_id, hid):
    return os.path.join(safe_join(config.WORKSPACES_DIR, ws_id), "history", "%s.wav" % hid)


def history_rel_path(ws_id, hid):
    """相对 instance/data/ 的路径（audio_history.file_path）。"""
    return os.path.join("workspaces", ws_id, "history", "%s.wav" % hid)


def resolve_history_file(row):
    p = row["file_path"]
    return p if os.path.isabs(p) else os.path.join(config.DATA_DIR, p)


def list_history(ws_id, sid, source):
    return db.q("SELECT * FROM audio_history WHERE workspace_id=? AND subtitle_id=? "
                "AND source=? ORDER BY superseded_at DESC, rowid DESC", (ws_id, sid, source))


def serialize_history(ws_id, sid, row):
    return {
        "id": row["id"],
        "voice_entry_id": row["voice_entry_id"],
        "voice_name": row["voice_name"],
        "voice_kind": row["voice_kind"],
        "is_a23": bool(row["is_a23"]) if row["is_a23"] is not None else None,
        "duration_ms": row["duration_ms"],
        "generated_at": row["generated_at"],
        "superseded_at": row["superseded_at"],
        "reason": row["reason"] if "reason" in row.keys() else None,
        "url": "/api/v1/workspaces/%s/subtitles/%s/audio/history/%s"
               % (ws_id, sid, row["id"]),
    }


def archive_current(ws_id, sid, source, cfg=None, protect_id=None, reason="FORCE_REGEN"):
    """把当前音频移入 audio_history（保留文件），并按上限淘汰最旧的。

    `protect_id`：restore 场景下即将被恢复的历史条目，淘汰时必须跳过它。
    `reason`：FORCE_REGEN / VOICE_CHANGED（H3，写 AUDIO_ARCHIVED 审计）。
    返回新历史条目 id；当前没有音频文件时返回 None。
    """
    cfg = cfg or config.CONFIG.get()
    sub = db.q1("SELECT * FROM subtitles WHERE id=? AND workspace_id=?", (sid, ws_id))
    if sub is None:
        return None
    src = current_path(ws_id, sid, source)
    if not os.path.isfile(src):
        return None
    hid = new_id("ah_")
    dst = history_abs_path(ws_id, hid)
    ensure_dir(os.path.dirname(dst))

    if source == "tts":
        entry_id = sub["audio_voice_entry_id"]
        voice_name = sub["audio_voice_name"] or sub["audio_voice_id"] or "未知音色"
        voice_id = sub["audio_voice_id"]
        voice_kind = sub["audio_voice_kind"]
        is_a23 = sub["audio_is_a23"]
        dur = sub["audio_dur_ms"]
        gen_at = sub["audio_gen_at"]
    else:
        entry_id = sub["cv_voice_entry_id"]
        voice_name = sub["cv_voice_name"] or "未知音色"
        voice_id = None
        voice_kind = None
        is_a23 = None
        dur = sub["cv_dur_ms"]
        gen_at = sub["cv_gen_at"]
        if entry_id:
            ent = db.q1("SELECT voice_kind, is_a23 FROM voices WHERE id=?", (entry_id,))
            if ent is not None:
                voice_kind = ent["voice_kind"]
                is_a23 = ent["is_a23"]

    # H3：记录与文件移动同事务 —— INSERT 失败则回滚，文件不被移走（无孤儿）
    with db.Txn() as conn:
        conn.execute(
            "INSERT INTO audio_history(id, workspace_id, subtitle_id, source, voice_entry_id, "
            "voice_name, voice_id, voice_kind, is_a23, file_path, duration_ms, generated_at, "
            "superseded_at, reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (hid, ws_id, sid, source, entry_id, voice_name, voice_id, voice_kind, is_a23,
             history_rel_path(ws_id, hid), dur, gen_at or now_iso(), now_iso(), reason))
        os.replace(src, dst)
        conn.execute(
            "INSERT INTO audit_log(user_id, workspace_id, action, detail, created_at) "
            "VALUES (?,?,?,?,?)",
            (None, ws_id, "AUDIO_ARCHIVED",
             db.jdump({"subtitle_id": sid, "source": source, "history_id": hid,
                       "reason": reason, "voice_entry_id": entry_id,
                       "voice_name": voice_name}), now_iso()))
    _prune_history(ws_id, sid, source, cfg, protect_id=protect_id)
    return hid


def _prune_history(ws_id, sid, source, cfg=None, protect_id=None):
    keep = max(1, int((cfg or config.CONFIG.get())["voices"].get("history_keep") or 3))
    rows = list_history(ws_id, sid, source)
    if protect_id:
        # 被保护的条目稍后会被 restore 移走（行删除），不参与淘汰
        rows = [r for r in rows if r["id"] != protect_id]
    for r in rows[keep:]:
        try:
            os.remove(resolve_history_file(r))
        except OSError:
            pass
        db.ex("DELETE FROM audio_history WHERE id=?", (r["id"],))


def purge_history(ws_id, sid=None):
    """删除历史音频的记录与文件（字幕被删除 / 重建前调用）。"""
    if sid:
        rows = db.q("SELECT id, file_path FROM audio_history WHERE workspace_id=? "
                    "AND subtitle_id=?", (ws_id, sid))
    else:
        rows = db.q("SELECT id, file_path FROM audio_history WHERE workspace_id=?", (ws_id,))
    for r in rows:
        try:
            os.remove(resolve_history_file(r))
        except OSError:
            pass
        db.ex("DELETE FROM audio_history WHERE id=?", (r["id"],))
    _bump()


# ---------------------------------------------------------------------------
# 参考音频体检（§10.14.4 上传校验）
# ---------------------------------------------------------------------------


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def sniff_format(path):
    """按魔数判定音频容器：wav / mp3 / m4a；都不是返回 None。"""
    with open(path, "rb") as f:
        head = f.read(16)
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return "mp3"
    if head[4:8] == b"ftyp":
        return "m4a"
    return None


def probe_audio(path):
    """返回 {duration_ms, sample_rate, channels}；失败抛 ApiError。"""
    from .services import media as media_svc
    try:
        info = media_svc.probe_media(path)
    except ApiError:
        raise ApiError(422, "VOICE_FILE_INVALID", "无法解析音频文件",
                       {"reason": "PROBE_FAILED"})
    tracks = info.get("audio_tracks") or []
    if not tracks:
        raise ApiError(422, "VOICE_FILE_INVALID", "文件不包含音轨",
                       {"reason": "NOT_AUDIO"})
    t = tracks[0]
    try:
        sr = int(t.get("sample_rate") or 0)
    except (TypeError, ValueError):
        sr = 0
    try:
        ch = int(t.get("channels") or 0)
    except (TypeError, ValueError):
        ch = 0
    return {"duration_ms": int(info.get("duration_ms") or 0),
            "sample_rate": sr, "channels": ch}


def detect_bgm(path):
    """启发式 BGM 提示（只提示不阻断）：静音占比过低 + 底噪偏高。"""
    try:
        from .services import media as media_svc
        import numpy as np
        data, sr = media_svc.read_wav(path)
    except Exception:
        return False
    if data.size < sr:
        return False
    win = max(1, int(sr * 0.05))
    n = len(data) // win
    rms = np.sqrt(np.mean(data[:n * win].reshape(n, win) ** 2, axis=1))
    if rms.size == 0:
        return False
    db = 20 * np.log10(np.maximum(rms, 1e-9))
    silent_ratio = float(np.mean(db < -45.0))
    return silent_ratio < 0.05 and float(np.percentile(db, 10)) > -40.0
