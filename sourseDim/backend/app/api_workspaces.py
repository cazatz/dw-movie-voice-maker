# -*- coding: utf-8 -*-
"""工作区、媒体上传与读取、ASR 触发、任务列表。"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import time

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from fastapi.responses import Response

from . import auth, config, db, jobs, voices, workspace as ws
from .errors import ApiError, conflict, not_found, validation
from .services import media as media_svc
from .util import ensure_dir, file_response, new_id, now_iso

router = APIRouter()


def _occupants(ws_id):
    # M1：只统计 60s 内有心跳的占用（03 B-13 占用 ≤75s 消失）
    rows = db.q(
        "SELECT p.user_id, u.username, MIN(p.last_seen_at) AS since "
        "FROM presence p JOIN users u ON u.id=p.user_id WHERE p.workspace_id=? "
        "AND p.last_seen_at > ? GROUP BY p.user_id", (ws_id, time.time() - 60))
    return [{"username": r["username"], "since": __import__("datetime")
             .datetime.fromtimestamp(float(r["since"]), tz=__import__("datetime")
                                     .timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
            for r in rows]


@router.get("/workspaces")
def list_workspaces(scope: str = Query("all"), q: str = Query(None),
                    sort: str = Query("updated_desc"), limit: int = Query(50),
                    offset: int = Query(0), user=Depends(auth.current_user)):
    limit = max(1, min(500, int(limit)))
    offset = max(0, int(offset))
    sql = "SELECT * FROM workspaces WHERE status != 'deleted'"
    args = []
    if scope == "mine":
        sql += " AND owner_id=?"
        args.append(user["id"])
    elif scope == "public":
        sql += " AND visibility='public'"
    else:
        sql += " AND (owner_id=? OR visibility='public')"
        args.append(user["id"])
    if q:
        sql += " AND name LIKE ?"
        args.append("%%%s%%" % q)
    order = {
        "updated_desc": " ORDER BY updated_at DESC",
        "updated_asc": " ORDER BY updated_at ASC",
        "created_desc": " ORDER BY created_at DESC",
        "name_asc": " ORDER BY name ASC",
    }.get(sort, " ORDER BY updated_at DESC")
    total = db.q1(sql.replace("SELECT *", "SELECT COUNT(*) AS c"), args)
    rows = db.q(sql + order + " LIMIT ? OFFSET ?", args + [limit, offset])
    items = []
    for r in rows:
        items.append(ws.serialize_workspace(r, user, _occupants(r["id"])))
    return {"items": items, "total": int(total["c"]) if total else 0,
            "limit": limit, "offset": offset}


@router.post("/workspaces", status_code=201)
def create_workspace(body: dict, user=Depends(auth.current_user)):
    name = (body or {}).get("name")
    if not isinstance(name, str) or not (1 <= len(name.strip()) <= 80):
        raise validation("name 必须是 1–80 字符", details={"field": "name"})
    visibility = (body or {}).get("visibility") or "personal"
    if visibility not in ("personal", "public"):
        raise validation("visibility 只能取 personal 或 public",
                         details={"field": "visibility"})
    wid = new_id("ws_")
    db.ex("INSERT INTO workspaces(id, name, owner_id, visibility, rev, status, "
          "created_at, updated_at) VALUES (?,?,?,?,1,'empty',?,?)",
          (wid, name.strip(), user["id"], visibility, now_iso(), now_iso()))
    ws.ensure_ws_dirs(wid)
    ws.write_meta(wid, {"workspace_id": wid, "name": name.strip(),
                        "owner_id": user["id"], "visibility": visibility})
    row = ws.get_ws(wid)
    return ws.serialize_workspace(row, user, [])


@router.get("/workspaces/{ws_id}")
def get_workspace(ws_id: str, user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_read(user, row)
    return ws.serialize_workspace(row, user, _occupants(ws_id))


@router.patch("/workspaces/{ws_id}")
def patch_workspace(ws_id: str, body: dict, user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_owner(user, row)
    name = (body or {}).get("name")
    visibility = (body or {}).get("visibility")
    if name is not None:
        if not isinstance(name, str) or not (1 <= len(name.strip()) <= 80):
            raise validation("name 必须是 1–80 字符", details={"field": "name"})
    if visibility is not None and visibility not in ("personal", "public"):
        raise validation("visibility 只能取 personal 或 public",
                         details={"field": "visibility"})
    db.ex("UPDATE workspaces SET name=COALESCE(?, name), "
          "visibility=COALESCE(?, visibility), rev=rev+1, updated_at=? WHERE id=?",
          (name.strip() if name else None, visibility, now_iso(), ws_id))
    return ws.serialize_workspace(ws.get_ws(ws_id), user, _occupants(ws_id))


@router.delete("/workspaces/{ws_id}", status_code=204)
def delete_workspace(ws_id: str, force: bool = Query(False),
                     user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_owner(user, row)
    active = db.q("SELECT id FROM jobs WHERE workspace_id=? AND status IN ('queued','running')",
                  (ws_id,))
    if active and not force:
        raise conflict("工作区仍有进行中的任务", details={"active_jobs": [r["id"] for r in active]})
    db.ex("UPDATE workspaces SET status='deleted', deleted_at=?, updated_at=? WHERE id=?",
          (now_iso(), now_iso(), ws_id))
    db.ex("UPDATE jobs SET status='cancelled', finished_at=? WHERE workspace_id=? "
          "AND status IN ('queued','running')", (now_iso(), ws_id))
    # M14：删除审计
    db.ex("INSERT INTO audit_log(user_id, workspace_id, action, detail, created_at) "
          "VALUES (?,?,?,?,?)",
          (user["id"], ws_id, "WORKSPACE_DELETE",
           db.jdump({"actor_username": user["username"], "force": force}), now_iso()))
    try:
        ensure_dir(config.TRASH_DIR)
        shutil.move(ws.ws_dir(ws_id), os.path.join(config.TRASH_DIR, ws_id))
    except Exception:
        pass
    return Response(status_code=204)


@router.get("/workspaces/{ws_id}/state")
def workspace_state(ws_id: str, user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_read(user, row)
    cfg = config.CONFIG.get()
    meta = db.jload(row["media_meta"]) or {}
    subs = db.q("SELECT * FROM subtitles WHERE workspace_id=? ORDER BY sort_order", (ws_id,))
    active = db.q("SELECT * FROM jobs WHERE workspace_id=? AND status IN ('queued','running') "
                  "ORDER BY created_at", (ws_id,))
    exports = db.q("SELECT * FROM exports WHERE workspace_id=? AND deleted_at IS NULL "
                   "ORDER BY created_at DESC", (ws_id,))
    media = dict(meta)
    media["video_url"] = "/api/v1/workspaces/%s/video" % ws_id
    media["audio_url"] = "/api/v1/workspaces/%s/audio" % ws_id
    media["peaks_url"] = "/api/v1/workspaces/%s/peaks" % ws_id
    return {
        "rev": int(row["rev"]),
        "workspace": ws.serialize_workspace(row, user, _occupants(ws_id)),
        "media": media,
        "subtitles": [ws.serialize_subtitle(s, cfg) for s in subs],
        "style": ws.get_style(ws_id),
        "active_jobs": [jobs.serialize_job(j) for j in active],
        "exports": [_serialize_export(e) for e in exports],
    }


def _serialize_export(e):
    return {
        "id": e["id"],
        "job_id": e["job_id"],
        "filename": e["filename"],
        "size_bytes": int(e["size_bytes"]),
        "duration_ms": int(e["duration_ms"]),
        "params": db.jload(e["params"]),
        "warnings": db.jload(e["warnings"]) or [],
        "download_url": "/api/v1/exports/%s/download" % e["id"],
        "created_at": e["created_at"],
    }


@router.post("/workspaces/{ws_id}/heartbeat")
def heartbeat(ws_id: str, body: dict, user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_read(user, row)
    client_id = (body or {}).get("client_id")
    if not isinstance(client_id, str) or not client_id.strip():
        raise validation("client_id 必填", details={"field": "client_id"})
    db.ex("INSERT INTO presence(workspace_id, user_id, client_id, last_seen_at) "
          "VALUES (?,?,?,?) ON CONFLICT(workspace_id, client_id) DO UPDATE SET "
          "last_seen_at=excluded.last_seen_at, user_id=excluded.user_id",
          (ws_id, user["id"], client_id.strip(), time.time()))
    return {"rev": int(row["rev"]), "occupants": _occupants(ws_id)}


@router.post("/workspaces/{ws_id}/leave", status_code=204)
def leave(ws_id: str, body: dict, user=Depends(auth.current_user)):
    client_id = (body or {}).get("client_id")
    if client_id:
        db.ex("DELETE FROM presence WHERE workspace_id=? AND client_id=?",
              (ws_id, str(client_id)))
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# 视频上传 / 媒体读取
# ---------------------------------------------------------------------------


@router.post("/workspaces/{ws_id}/video", status_code=202)
async def upload_video(ws_id: str, file: UploadFile = File(...),
                       replace: bool = Query(False), user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_write(user, row)
    cfg = config.CONFIG.get()
    max_bytes = int(cfg["limits"]["max_upload_bytes"])
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in ws.VIDEO_EXTS:
        raise validation("不支持的视频格式：%s" % (ext or "未知"),
                         details={"allowed": sorted(ws.VIDEO_EXTS)})
    existing = ws.source_video_path(ws_id)
    if existing and not replace:
        raise conflict("工作区已有视频，如需替换请传 replace=true")
    # B6：配额校验前置到任何落盘之前（校验失败无文件落盘）
    jobs.enforce_user_quota(user["id"])

    base = ws.ensure_ws_dirs(ws_id)
    src_dir = os.path.join(base, "source")
    # N3：先上传到临时名并通过 probe 校验，成功后才清旧数据/旧视频——
    # 上传失败（超限/无视频轨/超时长/损坏）时旧字幕、配音、视频原样保留。
    for name in os.listdir(src_dir):
        if name.startswith("video.new."):
            try:
                os.remove(os.path.join(src_dir, name))
            except OSError:
                pass
    tmp = os.path.join(src_dir, "video.new%s" % ext)
    size = 0
    with open(tmp, "wb") as f:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > max_bytes:
                f.close()
                os.remove(tmp)
                raise ApiError(413, "PAYLOAD_TOO_LARGE", "上传文件超过上限（2 GB）")
            f.write(chunk)

    try:
        # M3：ffprobe 同步阻塞 → 放线程，避免卡事件循环
        info = await asyncio.to_thread(media_svc.probe_media, tmp)
    except ApiError:
        os.remove(tmp)
        raise
    if not info["width"]:
        os.remove(tmp)
        raise validation("文件不包含视频轨")
    if info["duration_ms"] > int(cfg["limits"]["max_duration_ms"]):
        os.remove(tmp)
        raise ApiError(413, "PAYLOAD_TOO_LARGE", "视频时长超过上限（3 小时）")

    # 校验通过 → 此刻才允许破坏旧数据
    # B5：替换视频 → 清空旧字幕/配音/历史（旧时间轴与新视频不对应）
    if replace and existing:
        voices.purge_history(ws_id)
        with db.Txn() as conn:
            conn.execute("DELETE FROM subtitles WHERE workspace_id=?", (ws_id,))
            db.bump_rev(conn, ws_id)
        for sub_dir in ("tts", "tts_raw", "cv", "cv_src", "derived", "history"):
            d = os.path.join(base, sub_dir)
            if os.path.isdir(d):
                for n in os.listdir(d):
                    try:
                        os.remove(os.path.join(d, n))
                    except OSError:
                        pass
        ws.purge_deleted_snapshots(ws_id)
        ws.snapshot_subtitles(ws_id)

    for name in os.listdir(src_dir):
        if name.startswith("video.") and not name.startswith("video.new."):
            os.remove(os.path.join(src_dir, name))
    dst = os.path.join(src_dir, "video%s" % ext)
    os.replace(tmp, dst)

    jid = jobs.create_job(ws_id, "media_process", {"filename": file.filename}, user["id"])
    meta = db.jload(row["media_meta"]) or {}
    meta.update({"filename": file.filename, "size_bytes": size,
                 "duration_ms": info["duration_ms"], "width": info["width"],
                 "height": info["height"], "fps": info["fps"],
                 "has_audio": info["has_audio"], "audio_tracks": info["audio_tracks"],
                 "video_codec": info["video_codec"]})
    # B6：status='processing' 移到 job 创建成功之后
    db.ex("UPDATE workspaces SET media_meta=?, status='processing', updated_at=? WHERE id=?",
          (db.jdump(meta), now_iso(), ws_id))
    return {"job_id": jid, "status": "processing"}


@router.get("/workspaces/{ws_id}/video")
def get_video(ws_id: str, request: Request, user=Depends(auth.media_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_read(user, row)
    p = ws.source_video_path(ws_id)
    if not p:
        raise not_found("工作区没有视频")
    return file_response(p, "video/mp4", request.headers.get("range"))


@router.get("/workspaces/{ws_id}/audio")
def get_audio(ws_id: str, request: Request, user=Depends(auth.media_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_read(user, row)
    p = ws.derived_audio_path(ws_id)
    if not os.path.isfile(p):
        raise not_found("工作区没有音轨")
    return file_response(p, "audio/wav", request.headers.get("range"))


@router.get("/workspaces/{ws_id}/peaks")
def get_peaks(ws_id: str, user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_read(user, row)
    p = ws.peaks_path(ws_id)
    if not os.path.isfile(p):
        raise not_found("波形数据尚未生成")
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# ASR
# ---------------------------------------------------------------------------


@router.post("/workspaces/{ws_id}/asr", status_code=202)
def start_asr(ws_id: str, body: dict, user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_write(user, row)
    cfg = config.CONFIG.get()
    body = body or {}
    vocab = body.get("vocabulary") or []
    if not isinstance(vocab, list) or len(vocab) > 50:
        raise validation("热词最多 50 条", details={"field": "vocabulary"})
    for v in vocab:
        if not isinstance(v, dict) or not v.get("text"):
            raise validation("热词格式非法", details={"field": "vocabulary"})
        w = v.get("weight", 1)
        if not isinstance(w, int) or not (1 <= w <= 5 or w == 50):
            raise validation("热词权重必须是 1–5（50 为超级热词）",
                             details={"field": "vocabulary"})
    meta = db.jload(row["media_meta"]) or {}
    if not meta.get("duration_ms"):
        raise validation("工作区没有视频")
    if not meta.get("has_audio"):
        raise validation("视频没有音轨，无法识别")

    active = jobs.find_active(ws_id, "asr")
    if active:
        raise conflict("已有进行中的识别任务", details={"job_id": active["id"]})
    existing = db.q1("SELECT COUNT(*) AS c FROM subtitles WHERE workspace_id=?", (ws_id,))
    count = int(existing["c"]) if existing else 0
    if count and not body.get("force"):
        raise conflict("已有字幕，重新识别需传 force=true",
                       details={"existing_subtitle_count": count})

    duration_ms = int(meta["duration_ms"])
    short = duration_ms <= int(cfg["asr"]["short_threshold_s"]) * 1000
    est = 1 if short else max(1, int(duration_ms / 1000.0 / 270) + 1)
    jobs.enforce_user_quota(user["id"])
    jid = jobs.create_job(ws_id, "asr", {
        "language_hint": body.get("language_hint"),
        "vocabulary": vocab,
        "force": bool(body.get("force")),
    }, user["id"])
    return {"job_id": jid, "estimated_chunks": est, "will_replace_subtitles": bool(count)}


@router.get("/workspaces/{ws_id}/jobs")
def list_jobs(ws_id: str, status: str = Query(None), type: str = Query(None),
              limit: int = Query(50), offset: int = Query(0),
              user=Depends(auth.current_user)):
    row = ws.get_ws(ws_id)
    auth.require_ws_read(user, row)
    limit = max(1, min(500, int(limit)))
    offset = max(0, int(offset))
    sql = "SELECT * FROM jobs WHERE workspace_id=?"
    args = [ws_id]
    if status:
        sts = [s.strip() for s in status.split(",") if s.strip()]
        if sts:
            sql += " AND status IN (%s)" % ",".join("?" * len(sts))
            args.extend(sts)
    if type:
        sql += " AND type=?"
        args.append(type)
    total = db.q1(sql.replace("SELECT *", "SELECT COUNT(*) AS c"), args)
    rows = db.q(sql + " ORDER BY created_at DESC LIMIT ? OFFSET ?", args + [limit, offset])
    return {"items": [jobs.serialize_job(r) for r in rows],
            "total": int(total["c"]) if total else 0, "limit": limit, "offset": offset}
