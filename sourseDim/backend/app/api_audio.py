# -*- coding: utf-8 -*-
"""配音生成 / 音频读取 / 来源选择 / 导出 / 任务查询。"""
from __future__ import annotations

import os

from fastapi import APIRouter, Depends, Query, Request, Response

from . import auth, config, db, handlers, jobs, voices, workspace as ws
from .errors import conflict, forbidden, not_found, validation
from .services import audio as audio_svc
from .services import export as export_svc
from .util import file_response, now_iso

router = APIRouter()


def _state_snapshot(ws_id):
    """M11：409 冲突附带最新全量状态，供前端「载入最新」。"""
    row = ws.get_ws(ws_id)
    cfg = config.CONFIG.get()
    subs = db.q("SELECT * FROM subtitles WHERE workspace_id=? ORDER BY sort_order", (ws_id,))
    return {"rev": int(row["rev"]),
            "subtitles": [ws.serialize_subtitle(s, cfg) for s in subs],
            "style": ws.get_style(ws_id)}


# ---------------------------------------------------------------------------
# 生成
# ---------------------------------------------------------------------------


@router.post("/workspaces/{ws_id}/audio/generate", status_code=202)
def generate_audio(ws_id: str, body: dict, user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_write(user, row)
    cfg = config.CONFIG.get()
    body = body or {}
    mode = body.get("mode") or "tts"
    if mode not in ("tts", "cv"):
        raise validation("mode 只能取 tts 或 cv", details={"field": "mode"})
    rate = body.get("rate", 1.0)
    if not isinstance(rate, (int, float)) or isinstance(rate, bool) or not (0.5 <= float(rate) <= 2.0):
        raise validation("rate 必须在 0.5–2.0 之间", details={"field": "rate"})
    force = bool(body.get("force"))
    spec = body.get("subtitle_ids")
    if spec != "all" and not isinstance(spec, list):
        raise validation("subtitle_ids 必须是数组或字符串 \"all\"",
                         details={"field": "subtitle_ids"})
    # 🔒 v4：只接受音色条目 ID，**不接受裸 voice_id / voice**
    for bad in ("voice", "voice_id"):
        if bad in body:
            raise validation("生成接口只接受 voice_entry_id（音色条目 ID），不接受 %s" % bad,
                             details={"field": bad})
    voice_entry_id = body.get("voice_entry_id")
    if voice_entry_id is not None and not isinstance(voice_entry_id, str):
        raise validation("voice_entry_id 必须是字符串", details={"field": "voice_entry_id"})

    if mode == "cv":
        if not cfg["cv"].get("enabled"):
            raise forbidden("按句可选的 CV 未启用", code="CV_UNAVAILABLE",
                            details={"reason": "部署配置 [cv].enabled = false"})
        ok, reason = audio_svc.seedvc_ready(cfg)
        if not ok:
            raise forbidden("本地变声服务不可用", code="CV_UNAVAILABLE",
                            details={"reason": reason})
        if ws.cv_circuit_open():
            raise forbidden("本地变声连续失败已熔断", code="CV_UNAVAILABLE",
                            details={"reason": "circuit_open"})

    # 音色条目解析（能力不足 → 422 VOICE_MODE_UNSUPPORTED，**绝不静默回落**）
    entry, voice_source = voices.resolve_for_generate(ws_id, voice_entry_id, mode, cfg)

    if spec == "all":
        rows = db.q("SELECT * FROM subtitles WHERE workspace_id=? ORDER BY sort_order", (ws_id,))
        ids = [r["id"] for r in rows]
    else:
        ids = [str(i) for i in spec]
        rows = db.q("SELECT * FROM subtitles WHERE workspace_id=? ORDER BY sort_order", (ws_id,))
        by_id = {r["id"]: r for r in rows}
        missing = [i for i in ids if i not in by_id]
        if missing:
            raise not_found("字幕不存在", details={"subtitle_ids": missing})

    active = jobs.find_active(ws_id, "tts_vc", queue=mode)
    if active:
        raise conflict("该队列已有进行中的任务", details={"job_id": active["id"]})

    accepted = []
    rejected = []
    skipped = []
    for r in rows:
        if r["id"] not in ids:
            continue
        if mode == "cv":
            eligible, why = ws.cv_state(r, cfg)
            if not eligible:
                rejected.append({"id": r["id"], "reason": why,
                                 "message": "该句当前不满足 CV 条件：%s" % why})
                continue
            if r["cv_status"] == "ready" and not force:
                skipped.append({"id": r["id"], "reason": "already_ready"})
                continue
        else:
            if not (r["text"] or "").strip():
                skipped.append({"id": r["id"], "reason": "empty_text"})
                continue
            # 已就绪且就是本次音色条目 → 跳过；换了音色必须重新生成
            if (r["audio_status"] == "ready" and not force
                    and (r["audio_voice_entry_id"] or "") == entry["id"]):
                skipped.append({"id": r["id"], "reason": "already_ready"})
                continue
        accepted.append(r["id"])

    if not accepted:
        raise validation("没有可生成的字幕",
                         details={"rejected": rejected, "skipped": skipped})

    jobs.enforce_user_quota(user["id"])
    jid = jobs.create_job(ws_id, "tts_vc", {
        "subtitle_ids": accepted, "force": force, "mode": mode, "rate": float(rate),
        "voice_entry_id": entry["id"],
    }, user["id"], mode=mode, total=len(accepted))
    voices.remember_last_voice(ws_id, entry["id"])

    est = None
    if mode == "tts":
        chars = 0
        by_id = {r["id"]: r for r in rows}
        for sid in accepted:
            chars += len((by_id[sid]["text"] or "").strip())
        est = int(round((chars / 5.5) * 0.35 + len(accepted) * 0.6))

    return {"job_id": jid, "mode": mode, "queue": mode,
            "voice_entry_id": entry["id"], "voice_name": entry["name"],
            "voice_source": voice_source,
            "is_a23": bool(entry["is_a23"]),
            "accepted": accepted, "rejected": rejected, "skipped": skipped,
            "estimated_seconds": est}


# ---------------------------------------------------------------------------
# 单句音频读取 / 删除 / 选择
# ---------------------------------------------------------------------------


@router.get("/workspaces/{ws_id}/subtitles/{sid}/audio")
def get_subtitle_audio(ws_id: str, sid: str, request: Request,
                       source: str = Query("tts"), user=Depends(auth.media_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_read(user, row)
    if source not in ("tts", "cv"):
        raise validation("source 只能取 tts 或 cv", details={"field": "source"})
    sub = ws.get_subtitle(ws_id, sid)
    # G-04（owner 拍板）：试听≠导出——任何已存在的音频文件都可试听（含 stale 旧配音）；
    # 导出仍按 selected_source/ready 在 plan_export 阻断，此处不改动导出口径。
    if source == "tts":
        p = ws.tts_path(ws_id, sid)
    else:
        p = ws.cv_path(ws_id, sid)
    if not os.path.isfile(p):
        raise not_found("音频文件不存在（尚未生成或已清除）")
    return file_response(p, "audio/wav", request.headers.get("range"))


@router.delete("/workspaces/{ws_id}/subtitles/{sid}/audio")
def delete_subtitle_audio(ws_id: str, sid: str, base_rev: int = Query(None),
                          source: str = Query("tts"), user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_write(user, row)
    if source not in ("tts", "cv", "both"):
        raise validation("source 只能取 tts / cv / both", details={"field": "source"})
    cfg = config.CONFIG.get()
    if base_rev is None:
        raise validation("base_rev 必填", details={"field": "base_rev"})
    cur = ws.get_ws(ws_id)
    if int(base_rev) != int(cur["rev"]):
        raise conflict("base_rev 已过期，请刷新后重试",
                       details={"current_rev": int(cur["rev"]),
                                "your_base_rev": int(base_rev),
                                "state": _state_snapshot(ws_id)})
    sub = ws.get_subtitle(ws_id, sid)
    with db.Txn() as conn:
        if source in ("tts", "both"):
            conn.execute("UPDATE subtitles SET audio_status='none', audio_error=NULL, "
                         "audio_dur_ms=NULL, audio_voice_id=NULL, audio_voice_kind=NULL, "
                         "audio_voice=NULL, audio_voice_entry_id=NULL, "
                         "audio_voice_name=NULL, audio_is_a23=NULL, "
                         "audio_gen_at=NULL WHERE id=?", (sid,))
            for p in (ws.tts_path(ws_id, sid), ws.tts_raw_path(ws_id, sid)):
                try:
                    os.remove(p)
                except OSError:
                    pass
        if source in ("cv", "both"):
            conn.execute("UPDATE subtitles SET cv_status='none', cv_error=NULL, "
                         "cv_dur_ms=NULL, cv_gen_at=NULL, cv_voice_entry_id=NULL, "
                         "cv_voice_name=NULL WHERE id=?", (sid,))
            for p in (ws.cv_path(ws_id, sid), ws.cv_src_path(ws_id, sid)):
                try:
                    os.remove(p)
                except OSError:
                    pass
        if sub["selected_source"] == source or source == "both":
            conn.execute("UPDATE subtitles SET selected_source='tts' WHERE id=?", (sid,))
        # M14：删除配音写入审计（与状态变更同事务）
        conn.execute(
            "INSERT INTO audit_log(user_id, workspace_id, action, detail, created_at) "
            "VALUES (?,?,?,?,?)",
            (user["id"], ws_id, "AUDIO_DELETE",
             db.jdump({"actor_username": user["username"], "subtitle_id": sid,
                       "source": source}), now_iso()))
        rev = db.bump_rev(conn, ws_id)
    return {"rev": rev, "item": ws.serialize_subtitle(ws.get_subtitle(ws_id, sid), cfg)}


@router.get("/workspaces/{ws_id}/subtitles/{sid}/audio/history/{hid}")
def get_history_audio(ws_id: str, sid: str, hid: str, request: Request,
                      user=Depends(auth.media_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_read(user, row)
    ws.get_subtitle(ws_id, sid)
    h = db.q1("SELECT * FROM audio_history WHERE id=? AND workspace_id=? AND subtitle_id=?",
              (hid, ws_id, sid))
    if h is None:
        raise not_found("历史音频不存在或已被淘汰")
    p = voices.resolve_history_file(h)
    if not os.path.isfile(p):
        raise not_found("历史音频文件不存在")
    return file_response(p, "audio/wav", request.headers.get("range"))


@router.post("/workspaces/{ws_id}/subtitles/{sid}/audio/history/{hid}/restore")
def restore_history_audio(ws_id: str, sid: str, hid: str, body: dict,
                          user=Depends(auth.current_user)):
    """把某条历史音频显式恢复为当前音频（§10.9 v4）。系统**不会**自动恢复。"""
    row = ws.get_ws(ws_id)
    auth.require_ws_write(user, row)
    cfg = config.CONFIG.get()
    body = body or {}
    if body.get("base_rev") is None:
        raise validation("base_rev 必填", details={"field": "base_rev"})
    cur = ws.get_ws(ws_id)
    if int(body["base_rev"]) != int(cur["rev"]):
        raise conflict("base_rev 已过期，请刷新后重试",
                       details={"current_rev": int(cur["rev"]),
                                "your_base_rev": int(body["base_rev"]),
                                "state": _state_snapshot(ws_id)})
    sub = ws.get_subtitle(ws_id, sid)
    h = db.q1("SELECT * FROM audio_history WHERE id=? AND workspace_id=? AND subtitle_id=?",
              (hid, ws_id, sid))
    if h is None:
        raise not_found("历史音频不存在或已被淘汰")
    src = voices.resolve_history_file(h)
    if not os.path.isfile(src):
        raise not_found("历史音频文件不存在")
    active = jobs.find_active(ws_id, "tts_vc")
    if active:
        raise conflict("该工作区有进行中的生成任务", code="AUDIO_BUSY",
                       details={"job_id": active["id"]})

    source = h["source"]
    # N12：历史恢复的归档 reason 明示 HISTORY_RESTORE（而非默认 FORCE_REGEN）
    voices.archive_current(ws_id, sid, source, cfg, protect_id=hid,
                           reason="HISTORY_RESTORE")  # 当前 → 历史（≤3）
    dst = voices.current_path(ws_id, sid, source)
    os.replace(src, dst)
    with db.Txn() as conn:
        conn.execute("DELETE FROM audio_history WHERE id=?", (hid,))
        if source == "tts":
            conn.execute(
                "UPDATE subtitles SET audio_status='ready', audio_error=NULL, "
                "audio_dur_ms=?, audio_voice_id=?, audio_voice_kind=?, "
                "audio_voice_entry_id=?, audio_voice_name=?, audio_is_a23=?, "
                "audio_gen_at=? WHERE id=?",
                (h["duration_ms"], h["voice_id"], h["voice_kind"], h["voice_entry_id"],
                 h["voice_name"], h["is_a23"], h["generated_at"], sid))
        else:
            conn.execute(
                "UPDATE subtitles SET cv_status='ready', cv_error=NULL, cv_dur_ms=?, "
                "cv_voice_entry_id=?, cv_voice_name=?, cv_gen_at=? WHERE id=?",
                (h["duration_ms"], h["voice_entry_id"], h["voice_name"],
                 h["generated_at"], sid))
        rev = db.bump_rev(conn, ws_id)
    ws.snapshot_subtitles(ws_id)
    return {"rev": rev, "item": ws.serialize_subtitle(ws.get_subtitle(ws_id, sid), cfg),
            "restored_history_id": hid, "source": source,
            "previous_selected_source": sub["selected_source"]}


@router.put("/workspaces/{ws_id}/subtitles/{sid}/audio/select")
def select_audio_source(ws_id: str, sid: str, body: dict, user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_write(user, row)
    cfg = config.CONFIG.get()
    body = body or {}
    if body.get("base_rev") is None:
        raise validation("base_rev 必填", details={"field": "base_rev"})
    source = body.get("source")
    if source not in ("tts", "cv"):
        raise validation("source 必填，只能取 tts 或 cv", details={"field": "source"})
    cur = ws.get_ws(ws_id)
    if int(body["base_rev"]) != int(cur["rev"]):
        raise conflict("base_rev 已过期，请刷新后重试",
                       details={"current_rev": int(cur["rev"]),
                                "your_base_rev": int(body["base_rev"]),
                                "state": _state_snapshot(ws_id)})
    sub = ws.get_subtitle(ws_id, sid)
    if source == "tts":
        if sub["audio_status"] != "ready":
            raise validation("TTS 音频未就绪", code="AUDIO_SOURCE_MISSING",
                             details={"source": "tts", "status": sub["audio_status"]})
    else:
        # G-10：先判 cv_eligible（改动句 → 422 CV_INELIGIBLE），再判 ready（422 AUDIO_SOURCE_MISSING）
        eligible, why = ws.cv_state(sub, cfg)
        if not eligible:
            raise validation("该句当前不满足 CV 条件", code="CV_INELIGIBLE",
                             details={"cv_ineligible_reason": why})
        if sub["cv_status"] != "ready":
            raise validation("CV 音频未就绪", code="AUDIO_SOURCE_MISSING",
                             details={"source": "cv", "status": sub["cv_status"]})
    with db.Txn() as conn:
        conn.execute("UPDATE subtitles SET selected_source=? WHERE id=?", (source, sid))
        rev = db.bump_rev(conn, ws_id)
    return {"rev": rev, "item": ws.serialize_subtitle(ws.get_subtitle(ws_id, sid), cfg)}


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------


@router.post("/workspaces/{ws_id}/export", status_code=202)
def start_export(ws_id: str, body: dict, user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_write(user, row)
    cfg = config.CONFIG.get()
    body = body or {}
    policy = body.get("overflow_policy") or cfg["export"]["overflow_policy"]
    if policy == "shift":
        raise validation("overflow_policy=shift 已作废：顺延配音与「重叠硬阻断」冲突，"
                         "请改用 keep / truncate",
                         details={"field": "overflow_policy", "allowed": ["keep", "truncate"]})
    if policy not in ("keep", "truncate"):
        raise validation("overflow_policy 只能取 keep / truncate",
                         details={"field": "overflow_policy"})
    crf = body.get("crf", cfg["export"]["crf"])
    if not isinstance(crf, int) or isinstance(crf, bool) or not (0 <= crf <= 51):
        raise validation("crf 必须是 0–51 的整数", details={"field": "crf"})
    preset = body.get("preset") or cfg["export"]["preset"]
    if preset not in ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium",
                      "slow", "slower", "veryslow"):
        raise validation("preset 非法", details={"field": "preset"})

    active = jobs.find_active(ws_id, "export")
    if active:
        raise conflict("已有进行中的导出", details={"job_id": active["id"]})

    items, style, meta, blocking = handlers.plan_export(ws_id, cfg)
    if blocking:
        raise validation(
            "有 %d 句的 selected_source 指向未就绪的音频，导出已阻断（不回退到另一份音频）"
            % len(blocking),
            code="AUDIO_SOURCE_MISSING", details={"subtitle_ids": blocking})
    warnings = export_svc.collect_warnings(items, style)
    # 修订3：取消 ack 门禁；仅配音音频重叠阻断，其余为信息提示随响应返回
    block_warn, info_warn = export_svc.split_warnings(warnings)
    if block_warn:
        raise validation("配音音频在时间轴上重叠，导出已阻断",
                         code="AUDIO_OVERLAP", details={"warnings": block_warn})

    jobs.enforce_user_quota(user["id"])
    jid = jobs.create_job(ws_id, "export", {
        "overflow_policy": policy, "crf": crf, "preset": preset,
        "acknowledge_warnings": bool(body.get("acknowledge_warnings")),
    }, user["id"])
    return {"job_id": jid, "warnings": info_warn, "info": info_warn}


@router.get("/workspaces/{ws_id}/exports")
def list_exports(ws_id: str, user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_read(user, row)
    rows = db.q("SELECT * FROM exports WHERE workspace_id=? AND deleted_at IS NULL "
                "ORDER BY created_at DESC", (ws_id,))
    from .api_workspaces import _serialize_export
    return {"items": [_serialize_export(e) for e in rows], "total": len(rows)}


@router.get("/exports/{export_id}/download")
def download_export(export_id: str, request: Request, user=Depends(auth.media_user)):
    e = db.q1("SELECT * FROM exports WHERE id=? AND deleted_at IS NULL", (export_id,))
    if e is None:
        raise not_found("导出不存在")
    row = ws.get_ws(e["workspace_id"])
    auth.require_ws_read(user, row)
    p = os.path.join(ws.ws_dir(e["workspace_id"]), "export", "%s.mp4" % export_id)
    if not os.path.isfile(p):
        raise not_found("导出文件不存在")
    return file_response(p, "video/mp4", request.headers.get("range"),
                         filename=e["filename"], disposition="attachment")


@router.delete("/exports/{export_id}", status_code=204)
def delete_export(export_id: str, user=Depends(auth.current_user)):
    e = db.q1("SELECT * FROM exports WHERE id=? AND deleted_at IS NULL", (export_id,))
    if e is None:
        raise not_found("导出不存在")
    row = ws.get_ws(e["workspace_id"])
    auth.require_ws_owner(user, row)
    db.ex("UPDATE exports SET deleted_at=? WHERE id=?", (now_iso(), export_id))
    # M14：删除导出写入审计
    db.ex("INSERT INTO audit_log(user_id, workspace_id, action, detail, created_at) "
          "VALUES (?,?,?,?,?)",
          (user["id"], e["workspace_id"], "EXPORT_DELETE",
           db.jdump({"actor_username": user["username"], "export_id": export_id,
                     "filename": e["filename"]}), now_iso()))
    for suffix in (".mp4", ".ass", ".mix.wav"):
        p = os.path.join(ws.ws_dir(e["workspace_id"]), "export", "%s%s" % (export_id, suffix))
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# 任务
# ---------------------------------------------------------------------------


@router.get("/jobs/{job_id}")
def get_job(job_id: str, user=Depends(auth.current_user)):
    row = jobs.get_job(job_id)
    if row["workspace_id"]:
        wsrow = ws.get_ws(row["workspace_id"])
        auth.require_ws_read(user, wsrow)
    return jobs.serialize_job(row)


@router.post("/jobs/{job_id}/cancel", status_code=202)
def cancel_job(job_id: str, user=Depends(auth.current_user)):
    row = jobs.get_job(job_id)
    if row["workspace_id"]:
        wsrow = ws.get_ws(row["workspace_id"])
        auth.require_ws_write(user, wsrow)
    jobs.cancel(job_id)
    return {"job_id": job_id, "status": "cancelled"}
