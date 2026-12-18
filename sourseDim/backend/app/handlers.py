# -*- coding: utf-8 -*-
"""任务处理器：media_process / asr / tts_vc(tts|cv) / export。"""
from __future__ import annotations

import asyncio
import json
import os
import time

import httpx
import numpy as np

from . import config, db, jobs, voices, workspace as ws
from .errors import ApiError
from .services import aliyun, audio as audio_svc, export as export_svc
from .services import media as media_svc
from .services import segment as segment_svc
from .util import new_id, now_iso


class Ctx(object):
    def __init__(self, row):
        self.job_id = row["id"]
        self.ws_id = row["workspace_id"]
        self.type = row["type"]
        self.payload = db.jload(row["payload"]) or {}
        self.cfg = config.CONFIG.get()
        # 修订4：按 job 归属用户取 Key（用户 > override > env > secrets）
        uid = row["created_by"] if "created_by" in row.keys() else None
        uk, usrc = config.key_for_user(uid)
        if uk:
            self.cfg = dict(self.cfg)
            self.cfg["_api_key"] = uk
            self.cfg["_api_key_source"] = usrc
        self._last = 0.0

    def progress(self, progress=None, done=None, total=None, phase=None, message=None):
        fields = {}
        if progress is not None:
            fields["progress"] = round(float(progress), 4)
        if done is not None:
            fields["done"] = int(done)
        if total is not None:
            fields["total"] = int(total)
        if phase is not None:
            fields["phase"] = phase
        if message is not None:
            fields["message"] = message
        if fields:
            jobs.update(self.job_id, **fields)

    def cancelled(self):
        row = db.q1("SELECT status FROM jobs WHERE id=?", (self.job_id,))
        return row is not None and row["status"] == "cancelled"

    def guard(self):
        if self.cancelled():
            raise ApiError(409, "CONFLICT", "任务已取消")


# ---------------------------------------------------------------------------
# media_process
# ---------------------------------------------------------------------------


async def handle_media_process(ctx):
    ws_id = ctx.ws_id
    src = ws.source_video_path(ws_id)
    if not src or not os.path.isfile(src):
        raise ApiError(422, "VALIDATION_ERROR", "工作区没有已上传的视频")
    cfg = ctx.cfg
    ctx.progress(0.05, phase="解析媒体信息")
    info = media_svc.probe_media(src)
    if not info["width"]:
        raise ApiError(422, "VALIDATION_ERROR", "文件不包含视频轨")
    if info["duration_ms"] > int(cfg["limits"]["max_duration_ms"]):
        raise ApiError(422, "VALIDATION_ERROR", "视频时长超过上限")

    base = ws.ensure_ws_dirs(ws_id)
    ctx.progress(0.2, phase="抽取音轨")
    wav = ws.derived_audio_path(ws_id)
    if info["has_audio"]:
        rc, _o, err = media_svc.run([
            media_svc.ffmpeg_bin(), "-y", "-v", "error", "-i", src, "-vn",
            "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", wav], timeout=3600)
        if rc != 0:
            raise ApiError(500, "INTERNAL_ERROR", "抽取音轨失败：%s" % err.strip()[-300:])
    else:
        media_svc.write_wav(wav, np.zeros(1600, dtype=np.float32), 16000)

    ctx.progress(0.6, phase="计算波形峰值")
    peaks = media_svc.compute_peaks(wav, 100)
    with open(ws.peaks_path(ws_id), "w", encoding="utf-8") as f:
        json.dump(peaks, f, ensure_ascii=False)

    ctx.progress(0.9, phase="写入元数据")
    row = ws.get_ws(ws_id)
    meta = db.jload(row["media_meta"]) or {}
    meta.update({
        "filename": meta.get("filename") or os.path.basename(src),
        "duration_ms": info["duration_ms"],
        "width": info["width"],
        "height": info["height"],
        "fps": info["fps"],
        "has_audio": info["has_audio"],
        "audio_tracks": info["audio_tracks"],
        "video_codec": info["video_codec"],
        "size_bytes": info["size_bytes"],
    })
    db.ex("UPDATE workspaces SET media_meta=?, status='ready', updated_at=? WHERE id=?",
          (db.jdump(meta), now_iso(), ws_id))
    ws.write_meta(ws_id, {"workspace_id": ws_id, "media": meta})
    ctx.progress(1.0, phase="完成")
    return {
        "duration_ms": info["duration_ms"],
        "width": info["width"],
        "height": info["height"],
        "fps": info["fps"],
        "has_audio": info["has_audio"],
        "audio_tracks": info["audio_tracks"],
    }


# ---------------------------------------------------------------------------
# asr
# ---------------------------------------------------------------------------


async def _asr_long_with_fallback(ctx, client, wav, duration_ms):
    cfg = ctx.cfg
    net_fail = 0
    while net_fail < 2:
        try:
            return await aliyun.asr_filetrans(
                client, wav, cfg["asr"]["model_long"],
                progress_cb=lambda st: ctx.progress(phase="长音频转写：%s" % st))
        except aliyun.UpstreamError as e:
            if e.category == "NETWORK" or not e.reachable:
                net_fail += 1
                continue
            raise
    # 降级：asr-flash 分片
    ctx.progress(phase="长音频通道不可用，降级为分片识别")
    data, sr = media_svc.read_wav(wav)
    silences = media_svc.detect_silences(
        data, sr, int(cfg["asr"].get("silence_min_ms") or 400))
    chunks, warns = media_svc.plan_chunks(
        duration_ms, silences,
        int(cfg["asr"].get("chunk_target_s") or 270),
        int(cfg["asr"].get("chunk_min_s") or 180),
        int(cfg["asr"].get("hard_cut_overlap_ms") or 500))
    sentences = []
    for i, ch in enumerate(chunks):
        ctx.guard()
        ctx.progress(progress=0.1 + 0.8 * i / max(1, len(chunks)),
                     phase="识别第 %d/%d 段" % (i + 1, len(chunks)))
        tmp = os.path.join(ws.ws_dir(ctx.ws_id), "asr", "chunk_%03d.wav" % i)
        seg = data[int(ch["start_ms"] / 1000.0 * sr):int(ch["end_ms"] / 1000.0 * sr)]
        media_svc.write_wav(tmp, seg, sr)
        part = await aliyun.asr_flash(client, tmp, cfg["asr"]["model_short"])
        off = ch["start_ms"]
        for s in part:
            for w in s["words"]:
                w["start_ms"] += off
                w["end_ms"] += off
        sentences.extend(part)
    return sentences, warns


async def handle_asr(ctx):
    ws_id = ctx.ws_id
    cfg = ctx.cfg
    wav = ws.derived_audio_path(ws_id)
    if not os.path.isfile(wav):
        raise ApiError(422, "VALIDATION_ERROR", "工作区没有可用音轨")
    row = ws.get_ws(ws_id)
    meta = db.jload(row["media_meta"]) or {}
    if not meta.get("has_audio"):
        raise ApiError(422, "VALIDATION_ERROR", "视频没有音轨，无法识别")
    duration_ms = int(meta.get("duration_ms") or 0)

    ctx.progress(0.02, phase="准备识别")
    limits = httpx.Limits(max_connections=4, max_keepalive_connections=2)
    warnings = []
    async with httpx.AsyncClient(limits=limits, timeout=httpx.Timeout(600.0)) as client:
        if duration_ms <= int(cfg["asr"]["short_threshold_s"]) * 1000:
            ctx.progress(0.1, phase="识别中（短音频）")
            sentences = await aliyun.asr_flash(
                client, wav, cfg["asr"]["model_short"],
                language_hint=ctx.payload.get("language_hint"),
                vocabulary=ctx.payload.get("vocabulary"))
            chunks = 1
        else:
            res = await _asr_long_with_fallback(ctx, client, wav, duration_ms)
            if isinstance(res, tuple):
                sentences, warns = res
                warnings.extend(warns or [])
            else:
                sentences = res
            chunks = max(1, len(sentences))

    ctx.progress(0.9, phase="断句")
    items, seg_warnings = segment_svc.segment(sentences, duration_ms, cfg["asr"])
    warnings.extend(seg_warnings)
    if not items:
        raise ApiError(422, "VALIDATION_ERROR", "未识别到有效字幕")

    limit = int(cfg["limits"]["max_subtitles"])
    if len(items) > limit:
        items = items[:limit]
        warnings.append("字幕条数超过上限，已截断至 %d 条" % limit)

    with db.Txn() as conn:
        old = conn.execute("SELECT id FROM subtitles WHERE workspace_id=?", (ws_id,)).fetchall()
        voices.purge_history(ws_id)
        for r in old:
            for p in (ws.tts_path(ws_id, r["id"]), ws.tts_raw_path(ws_id, r["id"]),
                      ws.cv_path(ws_id, r["id"]), ws.cv_src_path(ws_id, r["id"])):
                try:
                    if os.path.isfile(p):
                        os.remove(p)
                except OSError:
                    pass
        conn.execute("DELETE FROM subtitles WHERE workspace_id=?", (ws_id,))
        for i, it in enumerate(items):
            sid = new_id("s_")
            conn.execute(
                "INSERT INTO subtitles(id, workspace_id, start_ms, end_ms, text, words, "
                "sort_order, origin, asr_text, asr_start_ms, asr_end_ms, selected_source) "
                "VALUES (?,?,?,?,?,?,?, 'asr', ?,?,?, 'tts')",
                (sid, ws_id, it["start_ms"], it["end_ms"], it["text"],
                 db.jdump(it["words"]), i, it["text"], it["start_ms"], it["end_ms"]))
        db.bump_rev(conn, ws_id)
    ws.snapshot_subtitles(ws_id)
    ctx.progress(1.0, phase="完成")
    return {"subtitle_count": len(items), "chunks": chunks, "warnings": warnings}


# ---------------------------------------------------------------------------
# tts / cv
# ---------------------------------------------------------------------------


def _resolve_ids(ws_id, spec):
    if spec == "all" or spec is None:
        rows = db.q("SELECT id FROM subtitles WHERE workspace_id=? ORDER BY sort_order", (ws_id,))
        return [r["id"] for r in rows]
    return list(spec or [])


# 本地 Seed-VC 进程总数上限（CV 与 a23_seedvc 共用同一把闸刀，
# 硬约束：每进程 4 线程、最多 4 个并发进程）
_VC_SEM = {}


def _vc_sem(cfg):
    n = max(1, int((cfg.get("cv") or {}).get("concurrency") or 1))
    sem = _VC_SEM.get(n)
    if sem is None:
        sem = asyncio.Semaphore(n)
        _VC_SEM[n] = sem
    return sem


async def handle_tts(ctx):
    ws_id = ctx.ws_id
    cfg = ctx.cfg
    ids = _resolve_ids(ws_id, ctx.payload.get("subtitle_ids"))
    force = bool(ctx.payload.get("force"))
    rate = float(ctx.payload.get("rate") or 1.0)
    entry_id = ctx.payload.get("voice_entry_id")
    entry = (voices.get_entry(entry_id, include_deleted=True) if entry_id
             else voices.default_entry())
    if entry is None:
        raise ApiError(503, "SERVICE_BUSY", "系统没有可用的音色条目")
    if not voices.tts_capable(entry):
        raise ApiError(422, "VOICE_MODE_UNSUPPORTED",
                       "该音色没有云端 voice_id，无法用于 TTS（不做静默回落）",
                       {"voice_entry_id": entry["id"]})
    tts_cfg = cfg["tts"]
    max_chars = int(cfg["limits"]["max_text_chars"])
    voice_id = entry["voice_id"]
    voice_kind = entry["voice_kind"]
    model = entry["target_model"] or tts_cfg["model"]

    todo = []
    skipped = []
    for sid in ids:
        row = db.q1("SELECT * FROM subtitles WHERE id=? AND workspace_id=?", (sid, ws_id))
        if row is None:
            skipped.append({"id": sid, "reason": "not_found"})
            continue
        if not (row["text"] or "").strip():
            skipped.append({"id": sid, "reason": "empty_text"})
            continue
        if (row["audio_status"] == "ready" and not force
                and (row["audio_voice_entry_id"] or "") == entry["id"]):
            skipped.append({"id": sid, "reason": "already_ready"})
            continue
        todo.append(sid)

    total = len(todo)
    ctx.progress(0.0, done=0, total=total, phase="排队中")
    if not total:
        return {"requested": len(ids), "succeeded": 0, "failed": 0,
                "skipped": len(skipped), "used_fallback": 0, "items": []}

    for sid in todo:
        # N1：逐句重取行——归档 reason 必须基于本句的旧音色，不能用循环残留的上一行
        cur = db.q1("SELECT audio_voice_entry_id FROM subtitles WHERE id=? AND workspace_id=?",
                    (sid, ws_id))
        db.ex("UPDATE subtitles SET audio_status='pending', audio_error=NULL "
              "WHERE id=? AND workspace_id=?", (sid, ws_id))
        # 旧音频移入历史（保留文件），随后才允许覆盖 tts/ 槽位
        reason = "VOICE_CHANGED" if ((cur["audio_voice_entry_id"] if cur else None) or "") != entry["id"] \
            else "FORCE_REGEN"
        voices.archive_current(ws_id, sid, "tts", cfg, reason=reason)

    sem = asyncio.Semaphore(max(1, int(tts_cfg.get("concurrency") or 3)))
    interval = float(tts_cfg.get("min_interval_ms") or 350) / 1000.0
    gate = asyncio.Lock()
    last_call = [0.0]
    results = {}
    done = [0]

    async def one(sid, client):
        async with sem:
            async with gate:
                wait = last_call[0] + interval - time.time()
                if wait > 0:
                    await asyncio.sleep(wait)
                last_call[0] = time.time()
            row = db.q1("SELECT text FROM subtitles WHERE id=?", (sid,))
            text = (row["text"] or "").strip()[:max_chars]
            db.ex("UPDATE subtitles SET audio_status='running' WHERE id=?", (sid,))
            try:
                arr, sr = await aliyun.tts_synthesize(client, text, voice=voice_id,
                                                      rate=rate, model=model)
                arr = audio_svc.postprocess_tts(arr, sr)
                out = ws.tts_path(ws_id, sid)
                media_svc.write_wav(out, arr, sr)
                dur = int(round(len(arr) * 1000.0 / sr))
                db.ex(
                    "UPDATE subtitles SET audio_status='ready', audio_error=NULL, "
                    "audio_dur_ms=?, audio_voice_id=?, audio_voice_kind=?, audio_voice=?, "
                    "audio_voice_entry_id=?, audio_voice_name=?, audio_is_a23=?, "
                    "audio_gen_at=? WHERE id=?",
                    (dur, voice_id, voice_kind, voice_id, entry["id"], entry["name"],
                     1 if entry["is_a23"] else 0,
                     now_iso(), sid))
                results[sid] = {"subtitle_id": sid, "status": "succeeded", "error": None}
            except aliyun.UpstreamError as e:
                db.ex("UPDATE subtitles SET audio_status='failed', audio_error=? WHERE id=?",
                      (e.message, sid))
                results[sid] = {"subtitle_id": sid, "status": "failed",
                                "error": {"code": e.code, "message": e.message}}
            except Exception as e:  # noqa: BLE001
                msg = "配音失败：%s" % str(e)[:200]
                db.ex("UPDATE subtitles SET audio_status='failed', audio_error=? WHERE id=?",
                      (msg, sid))
                results[sid] = {"subtitle_id": sid, "status": "failed",
                                "error": {"code": "INTERNAL_ERROR", "message": msg}}
            finally:
                done[0] += 1
                ctx.progress(progress=done[0] / float(total), done=done[0], total=total,
                             phase="配音 %d/%d" % (done[0], total))

    limits = httpx.Limits(max_connections=8, max_keepalive_connections=4)
    async with httpx.AsyncClient(limits=limits, timeout=httpx.Timeout(120.0)) as client:
        await asyncio.gather(*[one(sid, client) for sid in todo])

    succeeded = sum(1 for v in results.values() if v["status"] == "succeeded")
    failed = sum(1 for v in results.values() if v["status"] == "failed")
    items = [results.get(sid, {"subtitle_id": sid, "status": "skipped", "error": None})
             for sid in ids]
    return {"requested": len(ids), "succeeded": succeeded, "failed": failed,
            "skipped": len(skipped), "used_fallback": 0,
            "voice_entry_id": entry["id"], "voice_name": entry["name"], "items": items}


async def handle_cv(ctx):
    ws_id = ctx.ws_id
    cfg = ctx.cfg
    cv_cfg = cfg["cv"]
    ids = _resolve_ids(ws_id, ctx.payload.get("subtitle_ids"))
    ok, reason = audio_svc.seedvc_ready(cfg)
    if not ok:
        for sid in ids:
            db.ex("UPDATE subtitles SET cv_status='failed', cv_error=? WHERE id=?", (reason, sid))
        raise ApiError(503, "SERVICE_BUSY", reason)

    entry_id = ctx.payload.get("voice_entry_id")
    entry = (voices.get_entry(entry_id, include_deleted=True) if entry_id
             else voices.default_entry())
    if entry is None:
        raise ApiError(503, "SERVICE_BUSY", "系统没有可用的音色条目")
    ref = voices.ref_abs_path(entry)
    if not ref or not os.path.isfile(ref):
        raise ApiError(422, "VOICE_MODE_UNSUPPORTED",
                       "该音色没有参考音频，无法用于 CV（不做静默回落）",
                       {"voice_entry_id": entry["id"], "required_capability": "cv"})

    src_video = ws.source_video_path(ws_id)
    if not src_video:
        raise ApiError(422, "VALIDATION_ERROR", "工作区没有已上传的视频")

    todo = []
    for sid in ids:
        row = db.q1("SELECT * FROM subtitles WHERE id=? AND workspace_id=?", (sid, ws_id))
        if row is None:
            continue
        eligible, why = ws.cv_state(row, cfg)
        if not eligible:
            db.ex("UPDATE subtitles SET cv_status='failed', cv_error=? WHERE id=?",
                  ("该句不满足 CV 条件：%s" % why, sid))
            continue
        todo.append(row)

    total = len(todo)
    ctx.progress(0.0, done=0, total=total, phase="准备原视频音频")
    if not total:
        return {"requested": len(ids), "succeeded": 0, "failed": 0, "skipped": 0,
                "used_fallback": 0, "items": []}

    # 1) 抽取原视频对应片段（1:1 时长，不拉伸不变速不加淡入淡出）
    for row in todo:
        out = ws.cv_src_path(ws_id, row["id"])
        rc, _o, err = media_svc.run([
            media_svc.ffmpeg_bin(), "-y", "-v", "error",
            "-ss", "%.3f" % (row["start_ms"] / 1000.0),
            "-to", "%.3f" % (row["end_ms"] / 1000.0),
            "-i", src_video, "-vn", "-ac", "1", "-ar", "22050",
            "-c:a", "pcm_s16le", out], timeout=600)
        if rc != 0:
            db.ex("UPDATE subtitles SET cv_status='failed', cv_error=? WHERE id=?",
                  ("抽取原视频音频失败：%s" % err.strip()[-120:], row["id"]))
        else:
            db.ex("UPDATE subtitles SET cv_status='running', cv_error=NULL WHERE id=?",
                  (row["id"],))
            # 旧 CV 音频移入历史（保留文件），随后才允许覆盖 cv/ 槽位
            reason = "VOICE_CHANGED" if (row["cv_voice_entry_id"] or "") != entry["id"] \
                else "FORCE_REGEN"
            voices.archive_current(ws_id, row["id"], "cv", cfg, reason=reason)

    ready = [r for r in todo
             if db.q1("SELECT cv_status FROM subtitles WHERE id=?", (r["id"],))["cv_status"]
             == "running"]
    batch_chunk = max(1, int(cv_cfg.get("batch_chunk") or 8))
    batches = [ready[i:i + batch_chunk] for i in range(0, len(ready), batch_chunk)]
    sem = _vc_sem(cfg)
    done = [0]
    failures = [0]
    circuit = [False]
    threshold = int(cv_cfg.get("circuit_break_count") or 3)

    def _mark_failed(rows, msg):
        for r in rows:
            db.ex("UPDATE subtitles SET cv_status='failed', cv_error=? WHERE id=?",
                  (msg, r["id"]))

    def _fallback_selected_cv():
        # B3/G-20：熔断后把本 job 覆盖、已手动选 CV 的句子自动改回 tts
        if ids:
            ph = ",".join("?" * len(ids))
            db.ex("UPDATE subtitles SET selected_source='tts' WHERE workspace_id=? "
                  "AND selected_source='cv' AND id IN (%s)" % ph, [ws_id] + list(ids))

    async def run_batch(batch):
        async with sem:
            if circuit[0]:
                # B3：熔断后未启动批次不能卡在 running
                _mark_failed(batch, "本地变声已熔断")
                done[0] += len(batch)
                ctx.progress(progress=done[0] / float(total), done=done[0], total=total,
                             phase="变声 %d/%d" % (done[0], total))
                return
            manifest = [{"source": ws.cv_src_path(ws_id, r["id"]),
                         "reference": ref,
                         "output": ws.cv_path(ws_id, r["id"])} for r in batch]
            try:
                await asyncio.to_thread(audio_svc.run_seedvc_batch, manifest, cfg, None)
                for r in batch:
                    out = ws.cv_path(ws_id, r["id"])
                    if not os.path.isfile(out):
                        raise ApiError(500, "INTERNAL_ERROR", "变声未产出文件")
                    data, sr = media_svc.read_wav(out)
                    data = audio_svc.postprocess_cv(data, sr)
                    media_svc.write_wav(out, data, sr)
                    db.ex("UPDATE subtitles SET cv_status='ready', cv_error=NULL, "
                          "cv_dur_ms=?, cv_voice_entry_id=?, cv_voice_name=?, cv_gen_at=? "
                          "WHERE id=?",
                          (int(round(len(data) * 1000.0 / sr)), entry["id"], entry["name"],
                           now_iso(), r["id"]))
                    failures[0] = 0
            except Exception as e:  # noqa: BLE001
                msg = "变声失败：%s" % str(e)[:200]
                _mark_failed(batch, msg)
                # H9：按句累加连续失败计数
                for _r in batch:
                    failures[0] += 1
                    if failures[0] >= threshold:
                        circuit[0] = True
                        ws.set_cv_circuit(True)
                        _fallback_selected_cv()
                        break
            finally:
                done[0] += len(batch)
                ctx.progress(progress=done[0] / float(total), done=done[0], total=total,
                             phase="变声 %d/%d" % (done[0], total))

    await asyncio.gather(*[run_batch(b) for b in batches])

    # B3：兜底清理仍卡在 running 的行（熔断/异常未覆盖到的）
    if ids:
        ph = ",".join("?" * len(ids))
        stuck = db.q("SELECT id FROM subtitles WHERE workspace_id=? AND cv_status='running' "
                     "AND id IN (%s)" % ph, [ws_id] + list(ids))
        if stuck:
            for r in stuck:
                db.ex("UPDATE subtitles SET cv_status='failed', cv_error='本地变声已熔断' "
                      "WHERE id=?", (r["id"],))
        if ws.cv_circuit_open():
            _fallback_selected_cv()

    items = []
    succeeded = failed = 0
    for sid in ids:
        row = db.q1("SELECT cv_status, cv_error FROM subtitles WHERE id=?", (sid,))
        if row is None:
            continue
        if row["cv_status"] == "ready":
            succeeded += 1
            items.append({"subtitle_id": sid, "status": "succeeded", "error": None})
        elif row["cv_status"] == "failed":
            failed += 1
            items.append({"subtitle_id": sid, "status": "failed",
                          "error": {"code": "CV_FAILED", "message": row["cv_error"]}})
        else:
            items.append({"subtitle_id": sid, "status": "skipped", "error": None})
    # 自然恢复：本次 job 有成功的句子 → 清熔断位（写审计，管理员可见）
    if succeeded > 0 and ws.cv_circuit_open():
        ws.set_cv_circuit(False)
        db.ex("INSERT INTO audit_log(user_id, workspace_id, action, detail, created_at) "
              "VALUES (?,?,?,?,?)",
              (None, ws_id, "CV_CIRCUIT_RESET",
               db.jdump({"reason": "AUTO_JOB_SUCCESS", "job_succeeded": succeeded}),
               now_iso()))
    return {"requested": len(ids), "succeeded": succeeded, "failed": failed,
            "skipped": len(ids) - succeeded - failed, "used_fallback": 0,
            "voice_entry_id": entry["id"], "voice_name": entry["name"], "items": items}


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------


def plan_export(ws_id, cfg=None):
    """返回 (items, style, meta, blocking)。blocking 非空表示必须 422 阻断。"""
    cfg = cfg or config.CONFIG.get()
    row = ws.get_ws(ws_id)
    meta = db.jload(row["media_meta"]) or {}
    style = ws.get_style(ws_id)
    subs = db.q("SELECT * FROM subtitles WHERE workspace_id=? ORDER BY sort_order", (ws_id,))
    # H-10：全工作区无任何 ready 状态音频（从未配音/已显式清除）→ 走 NO_AUDIO 告警保留原音轨，
    # 不阻断；只要存在任一 ready 状态，部分句来源缺失仍 422（E-10/H7 口径不变）。
    any_ready = any(s["audio_status"] == "ready" or s["cv_status"] == "ready" for s in subs)
    items = []
    blocking = []
    for s in subs:
        sel = s["selected_source"]
        path = None
        dur = None
        voice_kind = None
        voice_entry_id = None
        voice_name = None
        if sel == "tts":
            if s["audio_status"] == "ready":
                p = ws.tts_path(ws_id, s["id"])
                if os.path.isfile(p):
                    path = p
                    dur = s["audio_dur_ms"]
                    voice_kind = s["audio_voice_kind"]
                    voice_entry_id = s["audio_voice_entry_id"]
                    voice_name = s["audio_voice_name"]
                else:
                    # H7：ready 但文件缺失 → 阻断（严禁静默丢弃/回退冒充）
                    blocking.append(s["id"])
            else:
                blocking.append(s["id"])
        else:
            if s["cv_status"] != "ready":
                blocking.append(s["id"])
            else:
                p = ws.cv_path(ws_id, s["id"])
                if os.path.isfile(p):
                    path = p
                    dur = s["cv_dur_ms"]
                    voice_entry_id = s["cv_voice_entry_id"]
                    voice_name = s["cv_voice_name"]
                else:
                    blocking.append(s["id"])
        # M8/N6：按音色条目的 is_a23 判定（tts/cv 两槽一致）；条目已删除时 tts 回落存量标记
        ent = (voices.get_entry(voice_entry_id, include_deleted=True)
               if voice_entry_id else None)
        if ent is not None:
            is_a23 = bool(ent["is_a23"])
        elif sel == "tts" and s["audio_is_a23"] is not None:
            is_a23 = bool(s["audio_is_a23"])
        else:
            is_a23 = None
        items.append({
            "id": s["id"], "start_ms": int(s["start_ms"]), "end_ms": int(s["end_ms"]),
            "text": s["text"], "audio_path": path, "audio_dur_ms": dur,
            "source": sel, "voice_kind": voice_kind,
            "voice_entry_id": voice_entry_id, "voice_name": voice_name,
            "voice_entry_deleted": voices.entry_deleted(voice_entry_id),
            "is_a23": is_a23,
        })
    if not any_ready:
        blocking = []   # H-10：无配音 → 不阻断，交由 NO_AUDIO 告警 + ack 保留原音轨
    return items, style, meta, blocking


async def handle_export(ctx):
    ws_id = ctx.ws_id
    cfg = ctx.cfg
    params = ctx.payload or {}
    policy = params.get("overflow_policy") or cfg["export"]["overflow_policy"]
    shift_deprecated = policy == "shift"
    if shift_deprecated:
        policy = "keep"   # 旧任务/旧记录含 shift：忽略并按 keep 处理 + 信息告警
    crf = int(params.get("crf") or cfg["export"]["crf"])
    preset = params.get("preset") or cfg["export"]["preset"]

    items, style, meta, blocking = plan_export(ws_id, cfg)
    if blocking:
        raise ApiError(422, "AUDIO_SOURCE_MISSING",
                       "有 %d 句的 selected_source 指向未就绪的音频，导出已阻断（不回退）"
                       % len(blocking),
                       {"subtitle_ids": blocking})

    src_video = ws.source_video_path(ws_id)
    if not src_video:
        raise ApiError(422, "VALIDATION_ERROR", "工作区没有已上传的视频")
    base = ws.ensure_ws_dirs(ws_id)
    exp_id = new_id("exp_")
    ass_path = os.path.join(base, "export", "%s.ass" % exp_id)
    mix_path = os.path.join(base, "export", "%s.mix.wav" % exp_id)
    out_path = os.path.join(base, "export", "%s.mp4" % exp_id)

    ctx.progress(0.01, phase="校验与生成字幕")
    warnings = export_svc.collect_warnings(items, style)
    # 修订3：运行时复核仅阻断重叠（来源缺失已在上面 blocking 复核）；ack 门禁取消
    block_warn, info_warn = export_svc.split_warnings(warnings)
    if block_warn:
        raise ApiError(422, "AUDIO_OVERLAP", "配音音频在时间轴上重叠，导出已阻断",
                       {"warnings": block_warn})
    warnings = info_warn
    if shift_deprecated:
        warnings = warnings + [{"code": "SHIFT_DEPRECATED",
                                "message": "overflow_policy=shift 已作废，本次按 keep 处理"}]
    width = int(meta.get("width") or 1920)
    height = int(meta.get("height") or 1080)
    ass_text = export_svc.build_ass(items, style, width, height)
    with open(ass_path, "w", encoding="utf-8") as f:
        f.write(ass_text)

    have_audio = any(it.get("audio_path") for it in items)
    duration_ms = int(meta.get("duration_ms") or 0)
    if have_audio:
        ctx.progress(0.05, phase="拼装音轨")
        await asyncio.to_thread(
            export_svc.build_mix, items, mix_path, duration_ms, policy,
            int(cfg["export"]["audio_sample_rate"]), int(cfg["export"]["audio_channels"]))
    ctx.progress(0.15, phase="编码中")

    def on_progress(out_ms):
        if duration_ms > 0:
            p = 0.15 + 0.8 * min(1.0, out_ms / float(duration_ms))
            ctx.progress(progress=p, phase="编码中")

    await asyncio.to_thread(
        export_svc.run_export, src_video, ass_path,
        mix_path if have_audio else None, out_path, base, cfg["export"],
        crf, preset, on_progress, not have_audio)

    ctx.progress(0.95, phase="校验产物")
    info = media_svc.probe_media(out_path)
    size = os.path.getsize(out_path)
    filename = "%s_%s.mp4" % (ws.get_ws(ws_id)["name"][:40], time.strftime("%Y%m%d_%H%M%S"))
    db.ex(
        "INSERT INTO exports(id, workspace_id, job_id, filename, size_bytes, duration_ms, "
        "params, warnings, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (exp_id, ws_id, ctx.job_id, filename, size, info["duration_ms"],
         db.jdump({"overflow_policy": policy, "crf": crf, "preset": preset}),
         db.jdump(warnings), now_iso()))
    if os.path.isfile(mix_path):
        try:
            os.remove(mix_path)
        except OSError:
            pass
    ctx.progress(1.0, phase="完成")
    return {"export_id": exp_id, "filename": filename, "size_bytes": size,
            "duration_ms": info["duration_ms"], "warnings": warnings}


HANDLERS = {
    "media_process": handle_media_process,
    "asr": handle_asr,
    "tts_vc": None,  # 由 mode 分派
    "export": handle_export,
}


async def dispatch(ctx):
    if ctx.type == "tts_vc":
        mode = (ctx.payload or {}).get("mode") or "tts"
        if mode == "cv":
            return await handle_cv(ctx)
        return await handle_tts(ctx)
    fn = HANDLERS.get(ctx.type)
    if fn is None:
        raise ApiError(500, "INTERNAL_ERROR", "未知任务类型：%s" % ctx.type)
    return await fn(ctx)
