# -*- coding: utf-8 -*-
"""Worker 进程：轮询 SQLite 队列，按队列并发上限执行任务。"""
from __future__ import annotations

import asyncio
import os
import sys
import time
import traceback

from . import config, db, handlers, jobs
from .errors import ApiError
from .services import aliyun
from .util import redact


def _queue_limit(cfg, qname):
    conc = cfg["queue"].get("concurrency") or {}
    return int(conc.get(qname, 1))


def _mark_sentences_failed(row, msg):
    """闭环1：job 因 Key/上游错误整体失败时，句级置 failed（不卡 running/pending）。"""
    try:
        payload = db.jload(row["payload"]) or {}
        ids = payload.get("subtitle_ids")
        if not isinstance(ids, list):
            return
        col = "cv_status" if payload.get("mode") == "cv" else "audio_status"
        errcol = "cv_error" if col == "cv_status" else "audio_error"
        for sid in ids:
            db.ex("UPDATE subtitles SET %s='failed', %s=? WHERE id=?" % (col, errcol),
                  (msg, sid))
    except Exception:
        pass


async def _run_job(row, lease_seconds):
    job_id = row["id"]
    renewer = None
    try:
        # H-3：Ctx 构造纳入 try——损坏用户 Key 抛 ApiError 时 job 直接终态 failed，不卡 running
        ctx = handlers.Ctx(row)

        async def renew():
            while True:
                await asyncio.sleep(60)
                try:
                    jobs.renew(job_id, lease_seconds)
                except Exception:
                    pass

        renewer = asyncio.create_task(renew())
        # 修订4：本 job 全程使用 ctx.cfg（含归属用户的自有 Key）
        with aliyun.use_cfg(ctx.cfg):
            result = await handlers.dispatch(ctx)
        if ctx.cancelled():
            return
        jobs.finish(job_id, "succeeded", result=result)
    except aliyun.UpstreamError as e:
        _mark_sentences_failed(row, redact(e.message))
        jobs.finish(job_id, "failed", error_code=e.code, error_message=redact(e.message))
    except ApiError as e:
        _mark_sentences_failed(row, redact(e.message))
        jobs.finish(job_id, "failed", error_code=e.code, error_message=redact(e.message))
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[worker] job %s crashed: %s\n%s\n"
                         % (job_id, redact(str(e)), redact(traceback.format_exc())))
        # N11：落库的 error_message 同样脱敏，避免异常文本携带密钥片段进接口返回
        jobs.finish(job_id, "failed", error_code="INTERNAL_ERROR",
                    error_message="内部错误：%s" % redact(str(e))[:200])
    finally:
        if renewer is not None:
            renewer.cancel()


async def main():
    db.init_db()
    cfg = config.CONFIG.get()
    poll = float(cfg["queue"].get("worker_poll_interval_ms") or 1000) / 1000.0
    lease = float(cfg["queue"].get("lease_seconds") or 300)
    max_retries = int(cfg["queue"].get("max_retries") or 2)
    running = {}
    last_presence = 0.0
    last_hb = 0.0
    print("[worker] started pid=%s poll=%.2fs" % (os.getpid(), poll), flush=True)
    while True:
        try:
            cfg = config.CONFIG.get()
            if time.time() - last_hb >= 10:
                db.kv_set("worker_heartbeat", "%.3f" % time.time())
                last_hb = time.time()
            jobs.reap_expired(max_retries)
            if time.time() - last_presence > 3600:
                db.cleanup_presence(cfg["presence"]["ttl_s"])
                last_presence = time.time()
            queued = db.q("SELECT * FROM jobs WHERE status='queued' ORDER BY created_at LIMIT 50")
            for row in queued:
                qname = row["queue"] or row["type"]
                active = sum(1 for v in running.values() if v["queue"] == qname)
                if active >= _queue_limit(cfg, qname):
                    continue
                if not jobs.claim(row["id"], lease):
                    continue
                fresh = db.q1("SELECT * FROM jobs WHERE id=?", (row["id"],))
                t = asyncio.create_task(_run_job(fresh, lease))
                running[row["id"]] = {"task": t, "queue": qname}
            for jid in list(running.keys()):
                if running[jid]["task"].done():
                    running.pop(jid, None)
        except Exception as e:  # noqa: BLE001
            sys.stderr.write("[worker] loop error: %s\n%s\n"
                             % (redact(str(e)), redact(traceback.format_exc())))
        await asyncio.sleep(poll)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
