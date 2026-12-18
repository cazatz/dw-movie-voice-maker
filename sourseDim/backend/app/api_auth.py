# -*- coding: utf-8 -*-
"""认证、字体、健康检查、只读系统设置。"""
from __future__ import annotations

import time

import httpx
from fastapi import APIRouter, Depends, Response

from . import auth, config, db, voices
from .errors import validation
from .services import aliyun
from .services import audio as audio_svc
from .services import fonts as fonts_svc
from .services import media as media_svc
from .util import mask_key, now_iso

router = APIRouter()

START_TS = time.time()
VERSION = "0.1.0"


@router.get("/settings")
def get_settings(user=Depends(auth.current_user)):
    """只读系统设置（`02` §10.12）。default_mode 恒为 tts；不含 Key 与模型名。"""
    cfg = config.CONFIG.get()
    default = voices.default_entry()
    vk = (default["voice_kind"] if default else cfg["tts"]["voice_kind"]) or "preset"
    produces = vk == "cloned"
    ok, reason = audio_svc.seedvc_ready(cfg)
    circuit = db.kv_get("cv_circuit_open") == "1"
    enabled = bool(cfg["cv"].get("enabled"))
    available = bool(enabled and ok and not circuit)
    why = None
    if not available:
        why = ("按句可选的 CV 未启用" if not enabled else
               (reason or ("本地变声连续失败已熔断" if circuit else "本地变声服务未部署")))
    # 闭环2：GET /settings 内嵌 user_api_key（仅 set/source/掩码，无值）
    try:
        uk = config.get_user_key(user["id"])
        uerr = None
    except config.UserKeyError:
        uk, uerr = None, "USER_KEY_INVALID"
    sys_key_src = cfg.get("_api_key_source")
    return {
        "user_api_key": {
            "set": bool(uk) or uerr is not None,
            "source": "user" if (uk or uerr) else sys_key_src,
            "masked": mask_key(uk) if uk else None,
            "invalid": uerr,
        },
        "dubbing": {
            "default_mode": "tts",
            "default_voice_entry_id": default["id"] if default else None,
            "default_voice_name": default["name"] if default else None,
            "tts_voice": (default["voice_id"] if default else cfg["tts"]["voice"]),
            "tts_voice_kind": vk,
            "produces_a23": produces,
            "target_voice": "a23",
            "not_a23_warning": None if produces else
                "当前默认音色为预置男声（许南川 xunanchuan_v3.1），不是 a23",
        },
        "cv": {
            "enabled": enabled,
            "available": available,
            "unavailable_reason": why,
            "reference": cfg["cv"].get("reference"),
            "concurrency": int(cfg["cv"].get("concurrency") or 1),
        },
    }


# ---------------------------------------------------------------------------
# 修订4：用户自有 Key（掩码回显、审计无值、无效 Key 上游 401 明确提示不静默回落）
# ---------------------------------------------------------------------------


def _key_audit(user, action, masked):
    # H-2：审计仅记来源/长度/指纹（mask_key 已不含 Key 子串），绝不落 Key 明文或片段
    db.ex("INSERT INTO audit_log(user_id, workspace_id, action, detail, created_at) "
          "VALUES (?,?,?,?,?)",
          (user["id"], None, action,
           db.jdump({"actor_username": user["username"], "source": "user",
                     "masked": masked}), now_iso()))


@router.get("/settings/apikey")
def get_apikey(response: Response, user=Depends(auth.current_user)):
    response.headers["Cache-Control"] = "no-store"
    try:
        uk = config.get_user_key(user["id"])
    except config.UserKeyError as e:
        raise validation(str(e), code="USER_KEY_INVALID",
                         details={"hint": "请重新保存或清除自有 Key"}) from None
    sys_cfg = config.CONFIG.get()
    return {
        "set": bool(uk),
        "masked": mask_key(uk) if uk else None,
        "source": "user" if uk else sys_cfg.get("_api_key_source"),
        "system_set": bool(sys_cfg.get("_api_key")),
    }


@router.put("/settings/apikey")
async def put_apikey(body: dict, response: Response, user=Depends(auth.current_user)):
    response.headers["Cache-Control"] = "no-store"
    key = (body or {}).get("api_key")
    if not isinstance(key, str) or not key.strip():
        raise validation("api_key 必填", details={"field": "api_key"})
    key = key.strip()
    if "\r" in key or "\n" in key:
        raise validation("api_key 含换行符（CR/LF），请粘贴单行 Key",
                         details={"field": "api_key"})
    # 上游校验：无效 Key（401）明确拒绝，不静默回落系统 Key
    probe = dict(config.CONFIG.get())
    probe["_api_key"] = key
    probe["_api_key_source"] = "user"
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
        res = await aliyun.admin_test_target(client, "asr_long", probe)
    if res.get("category") in ("KEY_INVALID", "UPSTREAM_AUTH_FAILED"):
        raise validation("该 Key 被上游拒绝（401/无效），未保存；请检查 Key 或改用系统 Key",
                         code="KEY_INVALID", details={"category": res.get("category")})
    config.set_user_key(user["id"], key)
    _key_audit(user, "USER_KEY_SET", mask_key(key))
    return {"set": True, "masked": mask_key(key), "source": "user"}


@router.delete("/settings/apikey")
def delete_apikey(response: Response, user=Depends(auth.current_user)):
    response.headers["Cache-Control"] = "no-store"
    try:
        had = config.get_user_key(user["id"])
    except config.UserKeyError:
        had = None   # 损坏文件也允许清除（删除不依赖读值）
    config.del_user_key(user["id"])
    if had:
        _key_audit(user, "USER_KEY_DELETE", mask_key(had))
    sys_cfg = config.CONFIG.get()
    return {"set": False, "masked": None,
            "source": sys_cfg.get("_api_key_source"),
            "system_set": bool(sys_cfg.get("_api_key"))}


@router.post("/auth/login")
def login(body: dict, response: Response):
    res = auth.login((body or {}).get("username"))
    response.status_code = 201 if res["user"]["is_new"] else 200
    return res


@router.get("/auth/me")
def me(user=Depends(auth.current_user)):
    return {"user": {"id": user["id"], "username": user["username"],
                     "created_at": user["created_at"],
                     "is_admin": auth.is_admin(user["username"])}}


@router.post("/auth/logout", status_code=204)
def logout(user=Depends(auth.current_user)):
    auth.logout(user["token"])
    return Response(status_code=204)


@router.post("/auth/media-token")
def media_token(user=Depends(auth.current_user)):
    """H6/M-3：签发 6 小时媒体令牌（视频/下载走原生 Range，避免整文件入内存）。"""
    return {"token": auth.mint_media_token(user["id"]), "expires_in": auth.MEDIA_TTL}


@router.get("/fonts")
def fonts():
    return fonts_svc.list_fonts()


@router.get("/health")
def health():
    cfg = config.CONFIG.get()
    components = {}
    try:
        db.q1("SELECT 1")
        components["database"] = "ok"
    except Exception:
        components["database"] = "down"

    hb = None
    try:
        raw = db.kv_get("worker_heartbeat")
        hb = float(raw) if raw else None
    except Exception:
        hb = None
    components["worker"] = "ok" if (hb and time.time() - hb < 30) else "down"

    try:
        rc, out, err = media_svc.run([media_svc.ffmpeg_bin(), "-hide_banner", "-filters"],
                                     timeout=30)
        components["ffmpeg"] = "ok" if (rc == 0 and b"ass" in out) else "degraded"
    except Exception:
        components["ffmpeg"] = "down"

    ok, reason = audio_svc.seedvc_ready(cfg)
    components["vc_service"] = "ok" if (ok and cfg["cv"]["enabled"]) else "down"
    try:
        components["fonts"] = len(fonts_svc.list_fonts()["items"])
    except Exception:
        components["fonts"] = 0

    vk = cfg["tts"]["voice_kind"]
    produces_a23 = vk == "cloned"
    reachable = True
    status = "ok"
    if components["database"] != "ok":
        status = "degraded"
    if not cfg.get("_api_key"):
        status = "degraded"
        components["aliyun"] = "未配置 API Key"
    return {
        "status": status,
        "version": VERSION,
        "components": components,
        "default_mode": "tts",
        "tts_voice": cfg["tts"]["voice"],
        "tts_voice_kind": vk,
        "produces_a23": produces_a23,
        "cv_enabled": bool(cfg["cv"]["enabled"]),
        "cv_available": bool(ok and cfg["cv"]["enabled"] and not _circuit()),
        "asr_model_short": cfg["asr"]["model_short"],
        "asr_model_long": cfg["asr"]["model_long"],
        "aliyun": {"region": cfg["aliyun"]["region"],
                   "base_url": cfg["aliyun"]["base_url"],
                   "reachable": reachable},
        "uptime_seconds": int(time.time() - START_TS),
    }


def _circuit():
    return db.kv_get("cv_circuit_open") == "1"

