# -*- coding: utf-8 -*-
"""自研 SQLite 任务队列（`02` §5.3）。"""
from __future__ import annotations

import time

from . import config, db
from .errors import conflict, not_found, rate_limited
from .util import new_id, now_iso

TERMINAL = ("succeeded", "failed", "cancelled")


def queue_of(job_type, mode=None):
    if job_type == "tts_vc":
        return "cv" if mode == "cv" else "tts"
    return job_type


def active_count_for_user(user_id):
    row = db.q1(
        "SELECT COUNT(*) AS c FROM jobs WHERE created_by=? AND status IN ('queued','running')",
        (user_id,))
    return int(row["c"]) if row else 0


def enforce_user_quota(user_id):
    limit = int(config.CONFIG.get()["limits"]["user_max_active_jobs"])
    if active_count_for_user(user_id) >= limit:
        raise rate_limited(
            "同时进行中的任务已达上限（%d），请等待完成后再试" % limit,
            {"limit": limit})


def create_job(ws_id, job_type, payload, user_id, mode=None, total=0):
    jid = new_id("job_")
    db.ex(
        "INSERT INTO jobs(id, workspace_id, type, status, progress, total, done, "
        "payload, created_by, created_at, queue) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (jid, ws_id, job_type, "queued", 0.0, int(total), 0,
         db.jdump(payload or {}), user_id, now_iso(), queue_of(job_type, mode)))
    return jid


def get_job(job_id):
    row = db.q1("SELECT * FROM jobs WHERE id=?", (job_id,))
    if row is None:
        raise not_found("任务不存在")
    return row


def find_active(ws_id, job_type, queue=None):
    sql = ("SELECT * FROM jobs WHERE workspace_id=? AND type=? "
           "AND status IN ('queued','running')")
    args = [ws_id, job_type]
    if queue:
        sql += " AND queue=?"
        args.append(queue)
    sql += " ORDER BY created_at LIMIT 1"
    return db.q1(sql, args)


def update(job_id, **fields):
    if not fields:
        return
    cols = ", ".join("%s=?" % k for k in fields)
    args = list(fields.values()) + [job_id]
    db.ex("UPDATE jobs SET %s WHERE id=?" % cols, args)


def claim(job_id, lease_seconds):
    cur = db.get_conn().execute(
        "UPDATE jobs SET status='running', started_at=?, lease_until=?, attempts=attempts+1 "
        "WHERE id=? AND status='queued'",
        (now_iso(), time.time() + lease_seconds, job_id))
    return cur.rowcount == 1


def renew(job_id, lease_seconds):
    db.ex("UPDATE jobs SET lease_until=? WHERE id=? AND status='running'",
          (time.time() + lease_seconds, job_id))


def finish(job_id, status, result=None, error_code=None, error_message=None):
    # 闭环1：failed 不写 progress=NULL（NOT NULL 约束）；保留已有进度
    if status == "succeeded":
        db.ex(
            "UPDATE jobs SET status=?, progress=1.0, result=?, error_code=?, error_message=?, "
            "finished_at=?, lease_until=NULL WHERE id=?",
            (status, db.jdump(result), error_code, error_message, now_iso(), job_id))
    else:
        db.ex(
            "UPDATE jobs SET status=?, result=?, error_code=?, error_message=?, "
            "finished_at=?, lease_until=NULL WHERE id=?",
            (status, db.jdump(result), error_code, error_message, now_iso(), job_id))


def cancel(job_id):
    row = get_job(job_id)
    if row["status"] in TERMINAL:
        raise conflict("任务已结束，无法取消")
    db.ex("UPDATE jobs SET status='cancelled', finished_at=?, lease_until=NULL WHERE id=?",
          (now_iso(), job_id))
    return True


def reap_expired(max_retries):
    """租约过期的 running 任务回队（超过重试上限则失败）。"""
    rows = db.q("SELECT id, attempts FROM jobs WHERE status='running' AND lease_until < ?",
                (time.time(),))
    for r in rows:
        if int(r["attempts"]) > int(max_retries):
            db.ex("UPDATE jobs SET status='failed', error_code='INTERNAL_ERROR', "
                  "error_message='任务执行中断且重试次数耗尽', finished_at=?, lease_until=NULL "
                  "WHERE id=?", (now_iso(), r["id"]))
        else:
            db.ex("UPDATE jobs SET status='queued', lease_until=NULL, phase='重试排队中' "
                  "WHERE id=?", (r["id"],))


def serialize_job(row):
    err = None
    if row["error_code"]:
        err = {"code": row["error_code"], "message": row["error_message"]}
    return {
        "id": row["id"],
        "workspace_id": row["workspace_id"],
        "type": row["type"],
        "status": row["status"],
        "progress": float(row["progress"] or 0),
        "done": int(row["done"] or 0),
        "total": int(row["total"] or 0),
        "phase": row["phase"],
        "message": row["message"],
        "result": db.jload(row["result"]),
        "error": err,
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
    }
