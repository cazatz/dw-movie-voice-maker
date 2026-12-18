# -*- coding: utf-8 -*-
"""音色条目管理（`02` §10.14 / `06` §12）。

权限：普通用户只读 `GET /voices`；增 / 改 / 停用 / 删除 / 试听一律仅管理员
（非管理员 → `403 ADMIN_REQUIRED`，响应体不含任何音色内容）。

🔒 本模块的任何响应、日志、审计都不含 API Key；`voices` 表本身也没有密钥列。
"""
from __future__ import annotations

import json
import os
import time

import httpx
from fastapi import APIRouter, Depends, Query, Request, Response, UploadFile

from . import auth, config, db, voices
from .errors import ApiError, conflict, not_found, rate_limited, validation
from .services import aliyun
from .services import media as media_svc
from .util import ensure_dir, file_response, new_id, now_iso

router = APIRouter()

_PREVIEW_BUCKET = {}
_TRUE = ("true", "1", "yes", "on")
_FALSE = ("false", "0", "no", "off", "")


def _admin(user=Depends(auth.current_user)):
    auth.require_admin(user)
    return user


def _no_store(response: Response):
    response.headers["Cache-Control"] = "no-store"


def _audit(user, action, detail, request=None):
    db.ex("INSERT INTO audit_log(user_id, workspace_id, action, detail, created_at) "
          "VALUES (?,?,?,?,?)",
          (user["id"], None, action,
           db.jdump({"actor_username": user["username"],
                     "client_ip": (request.client.host if request and request.client else None),
                     **detail}),
           now_iso()))


def _b(v):
    if isinstance(v, bool):
        return v
    if v is None:
        return None
    s = str(v).strip().lower()
    if s in _TRUE:
        return True
    if s in _FALSE:
        return False
    raise validation("布尔字段只能取 true / false", code="VOICE_INVALID",
                     details={"value": str(v)[:40]})


def _int(v, field, lo, hi, default=None):
    if v is None or v == "":
        return default
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        raise validation("%s 必须是整数" % field, code="VOICE_INVALID",
                         details={"field": field})
    if not (lo <= n <= hi):
        raise validation("%s 必须在 %d–%d 之间" % (field, lo, hi),
                         code="VOICE_INVALID", details={"field": field})
    return n


def _clean_name(raw):
    if not isinstance(raw, str):
        raise validation("name 必须是字符串", code="VOICE_INVALID", details={"field": "name"})
    s = raw.strip()
    if not (1 <= len(s) <= voices.NAME_MAX):
        raise validation("name 必须是 1–%d 字符" % voices.NAME_MAX,
                         code="VOICE_INVALID", details={"field": "name"})
    if any(ord(c) < 32 or ord(c) == 127 for c in s):
        raise validation("name 不能包含控制字符", code="VOICE_INVALID",
                         details={"field": "name"})
    return s


def _clean_note(raw):
    if raw is None or raw == "":
        return None
    s = str(raw)
    if len(s) > voices.NOTE_MAX:
        raise validation("note 不能超过 %d 字符" % voices.NOTE_MAX,
                         code="VOICE_INVALID", details={"field": "note"})
    return "".join(c for c in s if ord(c) >= 32 and ord(c) != 127)


def _clean_original_name(raw):
    if not raw:
        return None
    s = "".join(c for c in str(raw) if ord(c) >= 32 and ord(c) != 127)
    return s[:120]


async def _read_body(request: Request):
    """返回 (fields, file)。支持 multipart/form-data 与 application/json。"""
    ctype = (request.headers.get("content-type") or "").lower()
    if ctype.startswith("application/json"):
        body = await request.json()
        return (body or {}), None
    form = await request.form()
    fields = {}
    upload = None
    for k, v in form.multi_items():
        if isinstance(v, UploadFile) or hasattr(v, "filename"):
            if k == "file":
                upload = v
            continue
        fields[k] = v
    return fields, upload


# ---------------------------------------------------------------------------
# 上传校验（服务端强制，不信任前端）
# ---------------------------------------------------------------------------


async def _store_ref(entry_id, upload, cfg):
    vcfg = cfg["voices"]
    max_bytes = int(vcfg["max_upload_bytes"])
    ext_dir = ensure_dir(os.path.join(config.VOICES_ASSETS_DIR, entry_id))
    os.chmod(ext_dir, 0o700)
    tmp = os.path.join(ext_dir, "upload.tmp")
    size = 0
    with open(tmp, "wb") as f:
        while True:
            chunk = await upload.read(1024 * 256)
            if not chunk:
                break
            size += len(chunk)
            if size > max_bytes:
                f.close()
                os.remove(tmp)
                raise ApiError(413, "PAYLOAD_TOO_LARGE",
                               "参考音频超过上限（%d MB）" % (max_bytes // 1048576))
            f.write(chunk)

    fmt = voices.sniff_format(tmp)
    if fmt is None or fmt not in (vcfg.get("allowed_formats") or ["wav", "mp3", "m4a"]):
        os.remove(tmp)
        raise validation("格式不在白名单内（按魔数判定）", code="VOICE_FILE_INVALID",
                         details={"reason": "FORMAT_NOT_ALLOWED",
                                  "allowed": vcfg.get("allowed_formats")})
    try:
        info = voices.probe_audio(tmp)
    except ApiError:
        # L9：体检失败无文件落盘
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    min_ms = int(vcfg["min_duration_s"]) * 1000
    max_ms = int(vcfg["max_duration_s"]) * 1000
    if info["duration_ms"] < min_ms:
        os.remove(tmp)
        raise validation("参考音频过短（需 ≥ %d 秒）" % int(vcfg["min_duration_s"]),
                         code="VOICE_FILE_INVALID",
                         details={"reason": "TOO_SHORT", "duration_ms": info["duration_ms"]})
    if info["duration_ms"] > max_ms:
        os.remove(tmp)
        raise validation("参考音频过长（需 ≤ %d 秒）" % int(vcfg["max_duration_s"]),
                         code="VOICE_FILE_INVALID",
                         details={"reason": "TOO_LONG", "duration_ms": info["duration_ms"]})
    if info["sample_rate"] < int(vcfg["min_sample_rate"]):
        os.remove(tmp)
        raise validation("采样率过低（需 ≥ %d Hz）" % int(vcfg["min_sample_rate"]),
                         code="VOICE_FILE_INVALID",
                         details={"reason": "SAMPLE_RATE_TOO_LOW",
                                  "sample_rate": info["sample_rate"]})

    dst = os.path.join(ext_dir, "ref.%s" % fmt)
    os.replace(tmp, dst)
    os.chmod(dst, 0o600)
    warnings = []
    if voices.detect_bgm(dst):
        warnings.append({
            "code": "BGM_SUSPECTED",
            "message": "检测到疑似背景音乐，建议先做人声分离再上传，否则复刻/变声质量会下降",
        })
    return {
        "ref_audio_path": os.path.relpath(dst, config.INSTANCE_DIR).replace(os.sep, "/"),
        "ref_audio_sha256": voices.sha256_of(dst),
        "ref_audio_bytes": size,
        "ref_audio_duration_ms": info["duration_ms"],
        "ref_audio_sample_rate": info["sample_rate"],
        "ref_audio_channels": info["channels"],
    }, warnings


def _validate_combo(source_type, voice_id, voice_kind, is_a23, has_ref):
    """校验字段组合（定案②）。`has_ref` = 本次上传了文件或条目已有参考音频。

    - cloned 专指云端复刻 voice_id：仅 cloud_voice_id 条目可用；
    - local_reference：voice_kind 只能空/preset，不得登记 voice_id，is_a23 可为 1；
      能力按 source_type 派生 → 仅 CV；
    - cloud_voice_id + preset + is_a23=1 → 422（预置音色不得冒充 a23）。
    """
    if source_type not in voices.SOURCE_TYPES:
        raise validation("source_type 非法", code="VOICE_INVALID",
                         details={"field": "source_type"})
    if source_type == "cloud_voice_id":
        if not voice_id:
            raise validation("source_type=cloud_voice_id 时必须提供 voice_id",
                             code="VOICE_INVALID", details={"field": "voice_id"})
        if not voices.VOICE_ID_RE.match(voice_id):
            raise validation("voice_id 格式非法", code="VOICE_INVALID",
                             details={"field": "voice_id"})
        if voice_kind not in ("cloned", "preset"):
            raise validation("voice_id 非空时必须显式提供 voice_kind（cloned / preset）",
                             code="VOICE_INVALID", details={"field": "voice_kind"})
        if is_a23 and voice_kind != "cloned":
            raise validation("云端预置音色（preset）不能标记为 a23", code="VOICE_INVALID",
                             details={"field": "is_a23"})
    else:  # local_reference
        if not has_ref:
            raise validation("source_type=local_reference 时必须上传参考音频文件",
                             code="VOICE_INVALID", details={"field": "file"})
        if voice_id:
            raise validation("local_reference 条目不得登记云端 voice_id（能力仅 CV）",
                             code="VOICE_INVALID", details={"field": "voice_id"})
        if voice_kind == "cloned":
            raise validation("cloned 专指云端复刻 voice_id；local_reference 的 voice_kind "
                             "只能为空或 preset", code="VOICE_INVALID",
                             details={"field": "voice_kind"})
        if voice_kind not in (None, "", "preset"):
            raise validation("voice_kind 非法", code="VOICE_INVALID",
                             details={"field": "voice_kind"})
    if not voice_id and not has_ref:
        raise validation("音色条目至少需要 voice_id 或参考音频之一", code="VOICE_INVALID")


# ---------------------------------------------------------------------------
# 普通用户：只读列表
# ---------------------------------------------------------------------------


@router.get("/voices")
def list_voices(response: Response, user=Depends(auth.current_user)):
    cfg = config.CONFIG.get()
    rows = voices.list_public()
    default = voices.default_entry()
    response.headers["Cache-Control"] = "private, max-age=30"
    return {"items": [voices.user_view(r, cfg) for r in rows],
            "default_voice_entry_id": default["id"] if default else None,
            "total": len(rows)}


# ---------------------------------------------------------------------------
# 管理员：列表 / 新增 / 编辑 / 删除 / 试听
# ---------------------------------------------------------------------------


@router.get("/admin/voices")
def admin_list_voices(response: Response, user=Depends(_admin)):
    _no_store(response)
    cfg = config.CONFIG.get()
    rows = voices.list_all()
    return {"items": [voices.admin_view(r, cfg) for r in rows], "total": len(rows)}


@router.post("/admin/voices", status_code=201)
async def admin_create_voice(request: Request, response: Response, user=Depends(_admin)):
    _no_store(response)
    cfg = config.CONFIG.get()
    fields, upload = await _read_body(request)

    name = _clean_name(fields.get("name"))
    if db.q1("SELECT id FROM voices WHERE name=?", (name,)) is not None:
        raise conflict("音色名称已存在", code="VOICE_NAME_DUPLICATE", details={"name": name})
    source_type = (fields.get("source_type") or "").strip()
    voice_id = (fields.get("voice_id") or "").strip() or None
    voice_kind = (fields.get("voice_kind") or "").strip() or None
    target_model = (fields.get("target_model") or "").strip() or cfg["tts"]["model"]
    is_a23 = bool(_b(fields.get("is_a23")) or False)
    is_default = bool(_b(fields.get("is_default")) or False)
    sort_order = _int(fields.get("sort_order"), "sort_order", 0, 9999, 100)
    note = _clean_note(fields.get("note"))
    _validate_combo(source_type, voice_id, voice_kind, is_a23, upload is not None)
    if is_default and fields.get("confirm_username") != user["username"]:
        raise validation("设为默认音色必须提供与当前登录一致的 confirm_username",
                         code="CONFIRM_MISMATCH")

    vid = new_id("v_")
    ref = {}
    warnings = []
    if upload is not None:
        ref, warnings = await _store_ref(vid, upload, cfg)
        if fields.get("ref_audio_original_name") is None:
            ref["ref_audio_original_name"] = _clean_original_name(
                getattr(upload, "filename", None))

    with db.Txn() as conn:
        if is_default:
            conn.execute("UPDATE voices SET is_default=0 WHERE is_default=1")
        conn.execute(
            "INSERT INTO voices(id, name, source_type, voice_id, voice_kind, target_model, "
            "is_a23, ref_audio_path, ref_audio_sha256, ref_audio_bytes, "
            "ref_audio_duration_ms, ref_audio_sample_rate, ref_audio_channels, "
            "ref_audio_original_name, is_default, enabled, sort_order, note, "
            "created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?)",
            (vid, name, source_type, voice_id, voice_kind, target_model, 1 if is_a23 else 0,
             ref.get("ref_audio_path"), ref.get("ref_audio_sha256"), ref.get("ref_audio_bytes"),
             ref.get("ref_audio_duration_ms"), ref.get("ref_audio_sample_rate"),
             ref.get("ref_audio_channels"), ref.get("ref_audio_original_name"),
             1 if is_default else 0, sort_order, note, user["username"], now_iso()))
    voices._bump()
    _audit(user, "VOICE_CREATE",
           {"name": name, "source_type": source_type, "voice_kind": voice_kind,
            "is_default": is_default}, request)
    row = voices.get_entry(vid, include_deleted=True)
    out = voices.admin_view(row, cfg)
    out["warnings"] = warnings
    return out


@router.patch("/admin/voices/{voice_entry_id}")
async def admin_patch_voice(voice_entry_id: str, request: Request, response: Response,
                            user=Depends(_admin)):
    _no_store(response)
    cfg = config.CONFIG.get()
    row = voices.get_entry(voice_entry_id, include_deleted=True)
    if row["deleted_at"] is not None:
        raise not_found("音色条目已删除")
    fields, upload = await _read_body(request)

    changes = {}
    if "name" in fields:
        name = _clean_name(fields.get("name"))
        dup = db.q1("SELECT id FROM voices WHERE name=? AND id!=?", (name, voice_entry_id))
        if dup is not None:
            raise conflict("音色名称已存在", code="VOICE_NAME_DUPLICATE",
                           details={"name": name})
        changes["name"] = name
    if "note" in fields:
        changes["note"] = _clean_note(fields.get("note"))
    if "sort_order" in fields:
        changes["sort_order"] = _int(fields.get("sort_order"), "sort_order", 0, 9999, 100)
    if "enabled" in fields:
        changes["enabled"] = 1 if _b(fields.get("enabled")) else 0
    if "voice_id" in fields:
        changes["voice_id"] = (fields.get("voice_id") or "").strip() or None
    if "voice_kind" in fields:
        changes["voice_kind"] = (fields.get("voice_kind") or "").strip() or None
    if "target_model" in fields:
        changes["target_model"] = (fields.get("target_model") or "").strip() or None
    if "is_a23" in fields:
        changes["is_a23"] = 1 if _b(fields.get("is_a23")) else 0

    new_voice_id = changes.get("voice_id", row["voice_id"])
    new_voice_kind = changes.get("voice_kind", row["voice_kind"])
    new_is_a23 = changes.get("is_a23", row["is_a23"])
    new_source = (fields.get("source_type") or row["source_type"]).strip()
    _validate_combo(new_source, new_voice_id, new_voice_kind, bool(new_is_a23),
                    upload is not None or bool(row["ref_audio_path"]))

    is_default = _b(fields.get("is_default")) if "is_default" in fields else None
    if is_default:
        if fields.get("confirm_username") != user["username"]:
            raise validation("设为默认音色必须提供与当前登录一致的 confirm_username",
                             code="CONFIRM_MISMATCH")
        changes["is_default"] = 1

    ref = {}
    warnings = []
    if upload is not None:
        ref, warnings = await _store_ref(voice_entry_id, upload, cfg)
        ref["ref_audio_original_name"] = _clean_original_name(
            getattr(upload, "filename", None))
        changes.update(ref)

    if not changes:
        return dict(voices.admin_view(row, cfg), warnings=[])

    sets = ", ".join("%s=?" % k for k in changes)
    args = list(changes.values()) + [user["username"], now_iso(), voice_entry_id]
    with db.Txn() as conn:
        if changes.get("is_default"):
            conn.execute("UPDATE voices SET is_default=0 WHERE is_default=1 AND id!=?",
                         (voice_entry_id,))
        conn.execute("UPDATE voices SET %s, updated_by=?, updated_at=? WHERE id=?" % sets,
                     args)
    voices._bump()
    diff = {k: {"old": row[k], "new": v} for k, v in changes.items()}
    _audit(user, "VOICE_UPDATE", {"voice_entry_id": voice_entry_id, "diff": diff}, request)
    out = voices.admin_view(voices.get_entry(voice_entry_id, include_deleted=True), cfg)
    out["warnings"] = warnings
    return out


@router.delete("/admin/voices/{voice_entry_id}")
def admin_delete_voice(voice_entry_id: str, body: dict, request: Request,
                       response: Response, hard: str = Query(None),
                       user=Depends(_admin)):
    _no_store(response)
    cfg = config.CONFIG.get()
    body = body or {}
    if body.get("confirm_username") != user["username"]:
        raise validation("必须提供与当前登录一致的 confirm_username",
                         code="CONFIRM_MISMATCH")
    row = voices.get_entry(voice_entry_id, include_deleted=True)
    if row["deleted_at"] is not None:
        raise not_found("音色条目已删除")

    used = voices.used_by_subtitles(voice_entry_id)
    # K-12：query 的 hard 优先于 body（?hard=true 必须生效，被引用时 409 VOICE_IN_USE）
    if hard is not None:
        hard_flag = str(hard).lower() in ("true", "1", "yes")
    else:
        hard_flag = bool(body.get("hard"))
    hard = hard_flag
    if hard and used > 0:
        raise conflict("该音色仍被 %d 条字幕引用，不能硬删除" % used,
                       code="VOICE_IN_USE", details={"used_by_subtitles": used})

    reassign = body.get("reassign_default_to")
    if int(row["is_default"]):
        if not reassign:
            others = [r["id"] for r in db.q(
                "SELECT id FROM voices WHERE deleted_at IS NULL AND enabled=1 AND id!=? "
                "ORDER BY sort_order, name LIMIT 5", (voice_entry_id,))]
            raise validation("默认音色不能直接删除，请先移交默认",
                             code="VOICE_DEFAULT_REQUIRED",
                             details={"suggest": others})
        target = db.q1("SELECT * FROM voices WHERE id=? AND deleted_at IS NULL",
                       (reassign,))
        if target is None or target["id"] == voice_entry_id:
            raise validation("reassign_default_to 必须指向另一个有效条目",
                             code="VOICE_INVALID", details={"field": "reassign_default_to"})

    preserved_files = 0
    for col, st in (("audio_voice_entry_id", "audio_status"),
                    ("cv_voice_entry_id", "cv_status")):
        c = db.q1("SELECT COUNT(*) AS c FROM subtitles WHERE %s=? AND %s='ready'"
                  % (col, st), (voice_entry_id,))
        preserved_files += int(c["c"]) if c else 0
    hrows = db.q("SELECT file_path FROM audio_history WHERE voice_entry_id=?",
                 (voice_entry_id,))
    preserved_files += sum(1 for h in hrows if os.path.isfile(voices.resolve_history_file(h)))

    with db.Txn() as conn:
        if int(row["is_default"]) and reassign:
            conn.execute("UPDATE voices SET is_default=0 WHERE is_default=1")
            conn.execute("UPDATE voices SET is_default=1, updated_by=?, updated_at=? "
                         "WHERE id=?", (user["username"], now_iso(), reassign))
        if hard:
            conn.execute("DELETE FROM voices WHERE id=?", (voice_entry_id,))
        else:
            conn.execute("UPDATE voices SET deleted_at=?, is_default=0, updated_by=?, "
                         "updated_at=? WHERE id=?",
                         (now_iso(), user["username"], now_iso(), voice_entry_id))
    voices._bump()

    if hard:
        d = os.path.join(config.VOICES_ASSETS_DIR, voice_entry_id)
        if os.path.isdir(d):
            for n in os.listdir(d):
                try:
                    os.remove(os.path.join(d, n))
                except OSError:
                    pass
            try:
                os.rmdir(d)
            except OSError:
                pass

    _audit(user, "VOICE_DELETE",
           {"voice_entry_id": voice_entry_id, "hard": hard,
            "reassign_default_to": reassign}, request)
    return {"deleted": True, "voice_entry_id": voice_entry_id,
            "hard": hard,
            "preserved_subtitles": used,
            "preserved_audio_files": preserved_files}


# ---------------------------------------------------------------------------
# 试听（仅管理员）
# ---------------------------------------------------------------------------


def _preview_paths(entry_id):
    return (os.path.join(config.PREVIEW_DIR, "%s.wav" % entry_id),
            os.path.join(config.PREVIEW_DIR, "%s.json" % entry_id))


@router.post("/admin/voices/{voice_entry_id}/preview")
async def admin_preview_voice(voice_entry_id: str, request: Request, response: Response,
                              user=Depends(_admin)):
    _no_store(response)
    cfg = config.CONFIG.get()
    row = voices.get_entry(voice_entry_id)
    if not voices.tts_capable(row):
        raise validation("该音色没有云端 voice_id，无法试听（不做静默回落）",
                         code="VOICE_MODE_UNSUPPORTED",
                         details={"voice_entry_id": voice_entry_id,
                                  "required_capability": "tts",
                                  "available_capabilities":
                                      sorted(k for k, v in voices.capabilities(row, cfg).items()
                                             if v)})

    vcfg = cfg["voices"]
    limit = int(vcfg.get("preview_rate_limit_per_min") or 10)
    now = time.time()
    bucket = _PREVIEW_BUCKET.setdefault(user["id"], [])
    bucket[:] = [t for t in bucket if now - t < 60]
    if len(bucket) >= limit:
        raise rate_limited("试听过于频繁（每分钟 %d 次）" % limit)
    bucket.append(now)

    wav_path, meta_path = _preview_paths(voice_entry_id)
    ensure_dir(config.PREVIEW_DIR)
    cache_hours = float(vcfg.get("preview_cache_hours") or 24)
    if os.path.isfile(wav_path) and os.path.isfile(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            fresh = (now - float(meta.get("ts") or 0)) < cache_hours * 3600
            if fresh and meta.get("voice_id") == row["voice_id"]:
                _audit(user, "VOICE_PREVIEW",
                       {"voice_entry_id": voice_entry_id, "cached": True}, request)
                return {"voice_entry_id": voice_entry_id, "voice_name": row["name"],
                        "cached": True, "generated_at": meta.get("generated_at"),
                        "url": "/api/v1/admin/voices/%s/preview.wav" % voice_entry_id}
        except Exception:
            pass

    text = vcfg.get("preview_text") or "这是音色试听。"
    # 修订4：试听按请求用户取 Key（用户 > override > env > secrets）
    uk, usrc = config.key_for_user(user["id"])
    pcfg = dict(cfg)
    if uk:
        pcfg["_api_key"] = uk
        pcfg["_api_key_source"] = usrc
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
            with aliyun.use_cfg(pcfg):
                arr, sr = await aliyun.tts_synthesize(
                    client, text, voice=row["voice_id"], rate=1.0,
                    model=row["target_model"] or cfg["tts"]["model"])
    except aliyun.UpstreamError as e:
        code = "UPSTREAM_VOICE_NOT_REGISTERED" if (
            e.category in ("VOICE_NOT_REGISTERED", "CONFIG_INVALID")
            or "voice" in (e.upstream_message or "").lower()) else "UPSTREAM_ERROR"
        raise ApiError(502, code, e.message, e.details())

    media_svc.write_wav(wav_path, arr, sr)
    os.chmod(wav_path, 0o600)
    generated_at = now_iso()
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump({"voice_id": row["voice_id"], "ts": now, "generated_at": generated_at},
                  f, ensure_ascii=False)
    _audit(user, "VOICE_PREVIEW",
           {"voice_entry_id": voice_entry_id, "cached": False}, request)
    return {"voice_entry_id": voice_entry_id, "voice_name": row["name"],
            "cached": False, "generated_at": generated_at,
            "url": "/api/v1/admin/voices/%s/preview.wav" % voice_entry_id}


@router.get("/admin/voices/{voice_entry_id}/preview.wav")
def admin_preview_wav(voice_entry_id: str, request: Request, user=Depends(_admin)):
    voices.get_entry(voice_entry_id, include_deleted=True)
    wav_path, _meta = _preview_paths(voice_entry_id)
    if not os.path.isfile(wav_path):
        raise not_found("尚未生成试听音频")
    return file_response(wav_path, "audio/wav", request.headers.get("range"))


# ---------------------------------------------------------------------------
# 与既有配置的关系（§10.14.8）：管理页改 [tts].voice / voice_kind 等价于改内置条目
# ---------------------------------------------------------------------------


def sync_builtin_from_config(cfg=None):
    """把 `[tts].voice` / `[tts].voice_kind` 同步到内置音色条目（幂等）。"""
    cfg = cfg or config.CONFIG.get()
    bid = db.kv_get("builtin_voice_entry_id")
    if not bid:
        return None
    row = db.q1("SELECT * FROM voices WHERE id=? AND deleted_at IS NULL", (bid,))
    if row is None:
        return None
    want_id = cfg["tts"]["voice"]
    want_kind = cfg["tts"]["voice_kind"]
    if row["voice_id"] == want_id and row["voice_kind"] == want_kind:
        return row
    with db.Txn() as conn:
        conn.execute("UPDATE voices SET voice_id=?, voice_kind=?, is_a23=?, "
                     "target_model=?, updated_by='config', updated_at=? WHERE id=?",
                     (want_id, want_kind, 1 if want_kind == "cloned" else 0,
                      cfg["tts"]["model"], now_iso(), bid))
    voices._bump()
    return db.q1("SELECT * FROM voices WHERE id=?", (bid,))


__all__ = ["router", "sync_builtin_from_config"]
