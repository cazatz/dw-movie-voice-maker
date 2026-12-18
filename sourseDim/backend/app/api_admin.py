# -*- coding: utf-8 -*-
"""管理后台（`02` §10.13 / `06`）。

🚫 任何响应体都不含 API Key 的值或片段，唯一例外是 `api_key_masked`（仅 override 来源）。
"""
from __future__ import annotations

import json
import time

import httpx
from fastapi import APIRouter, Depends, Request, Response

from . import api_voices, auth, config, db, voices
from .errors import conflict, not_found, rate_limited, validation
from .services import aliyun
from .services import audio as audio_svc
from .util import now_iso

router = APIRouter()

_TEST_BUCKET = {}


def _no_store(response: Response):
    response.headers["Cache-Control"] = "no-store"


def _admin(user=Depends(auth.current_user)):
    auth.require_admin(user)
    return user


def _view():
    view = config.CONFIG.admin_view()
    cfg = config.CONFIG.get()
    ok, reason = audio_svc.seedvc_ready(cfg)
    circuit = db.kv_get("cv_circuit_open") == "1"
    view["cv"]["available"] = bool(cfg["cv"]["enabled"] and ok and not circuit)
    view["cv"]["circuit_open"] = bool(circuit)
    view["cv"]["unavailable_reason"] = (
        None if view["cv"]["available"] else
        ("按句可选的 CV 未启用" if not cfg["cv"]["enabled"] else
         (reason or ("本地变声连续失败已熔断" if circuit else "本地变声服务未部署"))))
    # 最近一次自检里的音色注册状态
    data = db.jload(db.kv_get("last_self_check")) or {}
    for r in data.get("results", []):
        if r.get("target") == "tts":
            view["tts"]["voice_registered"] = bool(r.get("ok"))
    # v4：全局默认音色条目（[tts].voice / voice_kind 只是它的播种值）
    default = voices.default_entry()
    view["dubbing"] = {
        "default_voice_entry_id": default["id"] if default else None,
        "default_voice_name": default["name"] if default else None,
        "is_a23": bool(default and default["is_a23"]),
        "capabilities": voices.capabilities(default, cfg) if default else
                        {"tts": False, "cv": False},
        "note": "音色条目由 /api/v1/admin/voices 管理；"
                "[tts].voice / [tts].voice_kind 退化为内置条目的播种值",
    }
    return view


def _audit(actor, action, fields, diff, rev, client_ip):
    db.ex("INSERT INTO audit_log(user_id, workspace_id, action, detail, created_at) "
          "VALUES (?,?,?,?,?)",
          (actor["id"], None, action,
           db.jdump({"actor_username": actor["username"], "client_ip": client_ip,
                     "fields": fields, "diff": diff, "rev": rev}),
           now_iso()))


@router.get("/admin/config")
def get_config(response: Response, user=Depends(_admin)):
    _no_store(response)
    return _view()


@router.put("/admin/config")
async def put_config(body: dict, request: Request, response: Response,
                     user=Depends(_admin)):
    _no_store(response)
    body = body or {}
    base_rev = body.get("base_rev")
    if base_rev is None:
        raise validation("base_rev 必填", code="CONFIG_INVALID",
                         details={"fields": {"base_rev": "必填"}})
    cur = config.CONFIG.admin_view()
    if int(base_rev) != int(cur["rev"]):
        raise conflict("配置已被他人修改", code="CONFIG_CONFLICT",
                       details={"state": _view()})

    changes = {}
    errors = {}
    for sec in ("aliyun", "asr", "tts", "cv", "limits"):
        sec_val = body.get(sec)
        if sec_val is None:
            continue
        if not isinstance(sec_val, dict):
            errors[sec] = "必须是对象"
            continue
        for key, value in sec_val.items():
            dotted = "%s.%s" % (sec, key)
            if dotted == "dubbing.default_mode":
                errors[dotted] = "默认生成方式恒为纯 TTS，不可配置"
                continue
            if dotted not in config.OVERRIDABLE:
                errors[dotted] = "该字段不支持在管理页修改"
                continue
            if dotted == "aliyun.api_key" and (value is None or value == ""):
                changes[dotted] = None
                continue
            why = config.validate_override(dotted, value)
            if why:
                errors[dotted] = why
            else:
                changes[dotted] = value
    if "dubbing" in body:
        errors["dubbing"] = "默认生成方式恒为纯 TTS，不可配置"

    if errors:
        raise validation("配置字段校验失败", code="CONFIG_INVALID",
                         details={"fields": errors})

    if "aliyun.api_key" in changes:
        if body.get("confirm_username") != user["username"]:
            raise validation("改动 API Key 必须提供与当前登录一致的 confirm_username",
                             code="CONFIRM_MISMATCH")

    if not changes:
        return dict(_view(), self_check=None)

    old = config.CONFIG.admin_view()
    rev = config.CONFIG.apply(changes, user["username"])
    # v4 §10.14.8：改 [tts].voice / voice_kind 语义 = 改内置音色条目
    if any(k in changes for k in ("tts.voice", "tts.voice_kind", "tts.model")):
        api_voices.sync_builtin_from_config()

    fields = sorted(changes.keys())
    diff = {}
    for dotted in fields:
        if dotted == "aliyun.api_key":
            diff[dotted] = {"old_source": old["aliyun"]["api_key_source"],
                            "new_source": config.CONFIG.admin_view()["aliyun"]["api_key_source"]}
        else:
            sec, key = dotted.split(".", 1)
            old_val = (old.get(sec) or {}).get(key)
            new_val = (config.CONFIG.admin_view().get(sec) or {}).get(key)
            diff[dotted] = {"old": old_val, "new": new_val}
    _audit(user, "CONFIG_UPDATE", fields, diff, rev,
           request.client.host if request.client else None)

    # 保存后自动跑一次 saved 模式自检
    results = []
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(35.0)) as client:
            for target in ("asr_short", "asr_long", "tts"):
                results.append(await aliyun.admin_test_target(client, target))
    except Exception as e:  # noqa: BLE001
        results.append({"target": "self_check", "ok": False, "reachable": False,
                        "category": "NETWORK", "hint": "自检失败：%s" % str(e)[:150]})
    _store_self_check(results)
    out = _view()
    out["self_check"] = {"rev": rev, "results": results}
    return out


def _store_self_check(results):
    db.kv_set("last_self_check", db.jdump({"at": now_iso(), "results": results}))


@router.post("/admin/test")
async def admin_test(body: dict, response: Response, user=Depends(_admin)):
    _no_store(response)
    body = body or {}
    mode = body.get("mode")
    if mode not in ("draft", "saved"):
        raise validation("mode 必须取 draft 或 saved", code="CONFIG_INVALID",
                         details={"fields": {"mode": "只能取 draft / saved"}})
    targets = body.get("targets")
    allowed = {"asr_short", "asr_long", "tts", "voice_enrollment", "voice_query"}
    if not isinstance(targets, list) or not targets or not set(targets) <= allowed:
        raise validation("targets 非法", code="CONFIG_INVALID",
                         details={"fields": {"targets": "只能取 %s 的子集"
                                             % ", ".join(sorted(allowed))}})

    now = time.time()
    bucket = _TEST_BUCKET.setdefault(user["id"], [])
    bucket[:] = [t for t in bucket if now - t < 60]
    if len(bucket) >= 10:
        raise rate_limited("自检过于频繁（每分钟 10 次）")
    bucket.append(now)

    cfg = config.CONFIG.get()
    if mode == "draft":
        draft = body.get("draft_config")
        if not isinstance(draft, dict):
            raise validation("draft_config 必填", code="CONFIG_INVALID",
                             details={"fields": {"draft_config": "必填"}})
        cfg = json.loads(json.dumps(cfg))
        for sec in ("aliyun", "asr", "tts"):
            sec_val = draft.get(sec)
            if not isinstance(sec_val, dict):
                continue
            for k, v in sec_val.items():
                dotted = "%s.%s" % (sec, k)
                if dotted not in config.OVERRIDABLE:
                    raise validation("draft_config 含非法字段", code="CONFIG_INVALID",
                                     details={"fields": {dotted: "不支持"}})
                if dotted == "aliyun.api_key":
                    if v:  # 空串表示沿用当前生效 Key
                        cfg["_api_key"] = v
                    continue
                why = config.validate_override(dotted, v)
                if why:
                    raise validation("draft_config 校验失败", code="CONFIG_INVALID",
                                     details={"fields": {dotted: why}})
                cfg.setdefault(sec, {})[k] = v

    results = []
    async with httpx.AsyncClient(timeout=httpx.Timeout(35.0)) as client:
        for target in targets:
            if target == "voice_query" and cfg["tts"]["voice_kind"] != "cloned":
                results.append({
                    "target": target, "model": "voice-enrollment",
                    "voice": cfg["tts"]["voice"], "ok": False, "reachable": True,
                    "http_status": None, "upstream_code": None, "upstream_message": None,
                    "elapsed_ms": 0, "category": "CONFIG_INVALID",
                    "hint": "当前音色类型为 preset（非克隆音色），无需查询复刻音色。"})
                continue
            results.append(await aliyun.admin_test_target(client, target, cfg))
    if mode == "saved":
        _store_self_check(results)
    _audit(user, "ADMIN_TEST", sorted(targets), {}, config.CONFIG.admin_view()["rev"], None)
    return {"rev": config.CONFIG.admin_view()["rev"], "results": results}


@router.post("/admin/cv/circuit/reset")
def reset_cv_circuit(body: dict, request: Request, response: Response,
                     user=Depends(_admin)):
    """CV 熔断复位（仅管理员；非管理员 → 403 ADMIN_REQUIRED）。写审计 CV_CIRCUIT_RESET。"""
    _no_store(response)
    body = body or {}
    if body.get("confirm_username") != user["username"]:
        raise validation("必须提供与当前登录一致的 confirm_username",
                         code="CONFIRM_MISMATCH")
    was_open = db.kv_get("cv_circuit_open") == "1"
    db.kv_set("cv_circuit_open", "0")
    reset_at = now_iso()
    _audit(user, "CV_CIRCUIT_RESET", [], {"was_open": was_open},
           config.CONFIG.admin_view()["rev"],
           request.client.host if request.client else None)
    view = _view()
    return {"ok": True, "was_open": was_open, "circuit_open": view["cv"]["circuit_open"],
            "reset_at": reset_at, "reset_by": user["username"],
            "cv": view["cv"]}


@router.get("/admin/admins")
def get_admins(response: Response, user=Depends(_admin)):
    _no_store(response)
    admins = config.CONFIG.get()["security"].get("admin_usernames") or []
    return {"admins": list(admins),
            "source": "instance/conf/app.toml [security].admin_usernames",
            "editable_here": False}


# 审计 detail 里允许透出的键（H3 归档原因等）；白名单外一律不外泄
_AUDIT_DETAIL_KEYS = ("reason", "subtitle_id", "source", "export_id", "filename",
                      "backup", "workspace_id")


@router.get("/admin/audit")
def get_audit(response: Response, limit: int = 50, offset: int = 0,
              user=Depends(_admin)):
    _no_store(response)
    limit = max(1, min(500, int(limit)))
    offset = max(0, int(offset))
    total = db.q1("SELECT COUNT(*) AS c FROM audit_log")
    rows = db.q("SELECT * FROM audit_log ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset))
    items = []
    for r in rows:
        d = db.jload(r["detail"]) or {}
        items.append({
            "at": r["created_at"],
            "actor_username": d.get("actor_username"),
            "client_ip": d.get("client_ip"),
            "action": r["action"],
            "fields": d.get("fields") or [],
            "diff": d.get("diff") or {},
            "rev": d.get("rev"),
            "detail": {k: d[k] for k in _AUDIT_DETAIL_KEYS if k in d},
        })
    return {"items": items, "total": int(total["c"]) if total else 0,
            "limit": limit, "offset": offset}


@router.post("/admin/config/rollback")
def rollback(body: dict, request: Request, response: Response, user=Depends(_admin)):
    _no_store(response)
    body = body or {}
    if body.get("confirm_username") != user["username"]:
        raise validation("必须提供与当前登录一致的 confirm_username",
                         code="CONFIRM_MISMATCH")
    backup = body.get("backup")
    backups = config.CONFIG.list_backups()
    if backup is None:
        if not backups:
            raise not_found("没有可用的备份")
        backup = backups[-1]
    else:
        if not isinstance(backup, str) or not config.BACKUP_RE.match(backup):
            raise validation("备份文件名非法", code="CONFIG_INVALID",
                             details={"fields": {"backup": "文件名不匹配白名单正则"}})
        if backup not in backups:
            raise not_found("指定的备份不存在")
    rev = config.CONFIG.rollback(backup, user["username"])
    _audit(user, "CONFIG_ROLLBACK", ["*"], {"backup": backup}, rev,
           request.client.host if request.client else None)
    return _view()


@router.post("/admin/config/reset")
def reset(body: dict, request: Request, response: Response, user=Depends(_admin)):
    _no_store(response)
    body = body or {}
    if body.get("confirm_username") != user["username"]:
        raise validation("必须提供与当前登录一致的 confirm_username",
                         code="CONFIRM_MISMATCH")
    rev = config.CONFIG.reset(user["username"])
    _audit(user, "CONFIG_RESET", ["*"], {}, rev,
           request.client.host if request.client else None)
    return _view()
