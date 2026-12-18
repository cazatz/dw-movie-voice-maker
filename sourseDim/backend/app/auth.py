# -*- coding: utf-8 -*-
"""账号与鉴权。用户名即身份（无密码），管理员 = app.toml 白名单。"""
from __future__ import annotations

import json
import re
import secrets
import time

from fastapi import Header, Query

from . import config, db
from .errors import ApiError, forbidden, unauthorized
from .util import new_id, now_iso

USERNAME_RE = re.compile(r"^[\w\-\u4e00-\u9fff]{2,32}$", re.UNICODE)


def normalize_username(raw):
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if any(ord(c) < 32 or ord(c) == 127 for c in s):
        return None
    if not USERNAME_RE.match(s):
        return None
    return s


def login(username):
    uname = normalize_username(username)
    if uname is None:
        raise ApiError(422, "VALIDATION_ERROR", "用户名不合法：2–32 字符，仅中文/字母/数字/下划线/连字符",
                       {"field": "username"})
    row = db.q1("SELECT id, username, created_at FROM users WHERE username=?", (uname,))
    is_new = row is None
    if is_new:
        uid = new_id("u_")
        db.ex("INSERT INTO users(id, username, created_at, last_seen_at) VALUES (?,?,?,?)",
              (uid, uname, now_iso(), now_iso()))
    else:
        uid = row["id"]
        db.ex("UPDATE users SET last_seen_at=? WHERE id=?", (now_iso(), uid))
    token = "tk_" + secrets.token_urlsafe(32)
    db.ex("INSERT INTO tokens(token, user_id, created_at, last_used_at) VALUES (?,?,?,?)",
          (token, uid, now_iso(), now_iso()))
    u = db.q1("SELECT id, username, created_at FROM users WHERE id=?", (uid,))
    return {
        "token": token,
        "user": {"id": u["id"], "username": u["username"],
                 "created_at": u["created_at"], "is_new": is_new},
    }


def logout(token):
    db.ex("DELETE FROM tokens WHERE token=?", (token,))


def _user_from_token(token):
    if not token:
        return None
    row = db.q1(
        "SELECT u.id AS id, u.username AS username, u.created_at AS created_at "
        "FROM tokens t JOIN users u ON u.id = t.user_id WHERE t.token=?", (token,))
    if row is None:
        return None
    db.ex("UPDATE tokens SET last_used_at=? WHERE token=?", (now_iso(), token))
    return row


def current_user(authorization: str = Header(default=None)):
    if not authorization or not authorization.lower().startswith("bearer "):
        raise unauthorized()
    token = authorization[7:].strip()
    u = _user_from_token(token)
    if u is None:
        raise unauthorized()
    return {"id": u["id"], "username": u["username"], "created_at": u["created_at"],
            "token": token}


MEDIA_TTL = 21600  # M-3：媒体令牌 6 小时


def mint_media_token(user_id):
    """H6/M-3：6 小时媒体令牌，供 <video>/下载走原生 Range（避免整文件 blob）。"""
    # N9：签发时顺手清扫过期 mtoken，避免 settings_kv 无界增长
    now = time.time()
    for r in db.q("SELECT key, value FROM settings_kv WHERE key LIKE 'mtoken:%'"):
        try:
            expired = json.loads(r["value"]).get("exp", 0) <= now
        except Exception:
            expired = True
        if expired:
            db.ex("DELETE FROM settings_kv WHERE key=?", (r["key"],))
    tok = "mt_" + secrets.token_urlsafe(24)
    # M-3：延长至 6h，长视频播放/seek 期间媒体 Range 请求不因 5min 过期而 401
    db.kv_set("mtoken:" + tok, json.dumps({"uid": user_id, "exp": now + MEDIA_TTL}))
    return tok


def media_user(authorization: str = Header(default=None),
               mtoken: str = Query(default=None)):
    """媒体 GET 鉴权：Bearer 头 或 ?mtoken= 短时令牌。"""
    if authorization and authorization.lower().startswith("bearer "):
        u = _user_from_token(authorization[7:].strip())
        if u is not None:
            return {"id": u["id"], "username": u["username"],
                    "created_at": u["created_at"], "token": authorization[7:].strip()}
    if mtoken:
        raw = db.kv_get("mtoken:" + mtoken)
        if raw:
            try:
                d = json.loads(raw)
            except Exception:
                d = {}
            if d.get("exp", 0) > time.time():
                u = db.q1("SELECT id, username, created_at FROM users WHERE id=?",
                          (d.get("uid"),))
                if u is not None:
                    return {"id": u["id"], "username": u["username"],
                            "created_at": u["created_at"], "token": mtoken}
    raise unauthorized()


def is_admin(username):
    admins = config.CONFIG.get()["security"].get("admin_usernames") or []
    return username in admins


def require_admin(user):
    if not is_admin(user["username"]):
        raise forbidden("当前用户不是管理员", code="ADMIN_REQUIRED")


def can_read_ws(user, ws):
    """个人空间仅创建者可读；公共空间所有人可读。"""
    if ws["visibility"] == "public":
        return True
    return ws["owner_id"] == user["id"]


def require_ws_read(user, ws):
    if not can_read_ws(user, ws):
        raise forbidden("无权限访问该工作区")


def require_ws_write(user, ws):
    """公共空间所有人可写；个人空间仅创建者可写。"""
    if ws["visibility"] == "public":
        return True
    if ws["owner_id"] == user["id"]:
        return True
    raise forbidden("仅创建者可修改该工作区")


def require_ws_owner(user, ws):
    if ws["owner_id"] != user["id"]:
        raise forbidden("仅创建者可执行该操作")
