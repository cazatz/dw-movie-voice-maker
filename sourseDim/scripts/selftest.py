#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""核心链路自测：登录 → 建工作区 → 上传视频 → 识别 → 字幕 CRUD → 生成音频 → 导出 MP4。

用法：
    python selftest.py --base http://127.0.0.1:47613 --video /path/to.mp4 \
                       --username example_user [--out-dir /tmp/selftest]

只打印关键响应与产物路径；**不打印任何密钥**（登录无密码，接口不回显 Key）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

import httpx

API = "/api/v1"


def _sine_wav(path, seconds, sr):
    """生成测试用正弦 WAV（16-bit 单声道），用于参考音频上传体检。"""
    import math
    import struct
    import wave
    n = int(seconds * sr)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(b"".join(
            struct.pack("<h", int(12000 * math.sin(2 * math.pi * 220 * i / sr)))
            for i in range(n)))


class Runner(object):
    def __init__(self, base, out_dir):
        self.base = base.rstrip("/")
        self.c = httpx.Client(timeout=httpx.Timeout(120.0), follow_redirects=True)
        self.token = None
        self.out_dir = out_dir
        os.makedirs(out_dir, exist_ok=True)
        self.fails = []
        self.skipped = []

    # -- 基础 -------------------------------------------------------------
    def req(self, method, path, **kw):
        headers = kw.pop("headers", {}) or {}
        if self.token:
            headers["Authorization"] = "Bearer %s" % self.token
        r = self.c.request(method, self.base + API + path, headers=headers, **kw)
        return r

    def show(self, tag, r, keys=None, maxlen=400):
        try:
            body = r.json()
        except Exception:
            body = r.text[:maxlen]
        if isinstance(body, dict) and keys:
            body = {k: body.get(k) for k in keys}
        s = json.dumps(body, ensure_ascii=False)
        if len(s) > maxlen:
            s = s[:maxlen] + " ...(截断)"
        print("[%s] HTTP %d %s\n      %s" % (tag, r.status_code, r.request.url.path, s))
        return body

    def expect(self, tag, r, codes=(200, 201, 202, 204)):
        if r.status_code not in codes:
            self.fails.append("%s -> HTTP %d" % (tag, r.status_code))
            print("      !! 期望 %s，实际 %d：%s" % (codes, r.status_code, r.text[:300]))
        return r.status_code in codes

    def poll_job(self, job_id, timeout_s=1800, label="job"):
        t0 = time.time()
        last = ""
        while time.time() - t0 < timeout_s:
            r = self.req("GET", "/jobs/%s" % job_id)
            if r.status_code != 200:
                print("      轮询 %s 失败 HTTP %d" % (label, r.status_code))
                time.sleep(2)
                continue
            d = r.json()
            line = "%s status=%s progress=%.2f phase=%s" % (
                label, d.get("status"), float(d.get("progress") or 0), d.get("phase"))
            if line != last:
                print("      ... %s" % line)
                last = line
            if d.get("status") in ("succeeded", "failed", "cancelled"):
                print("[%s] 终态 %s 耗时 %.1fs" % (label, d.get("status"), time.time() - t0))
                if d.get("status") != "succeeded":
                    print("      error=%s %s" % (d.get("error_code"), d.get("error_message")))
                    self.fails.append("%s failed: %s %s" % (label, d.get("error_code"),
                                                            d.get("error_message")))
                return d
            time.sleep(2)
        self.fails.append("%s timeout" % label)
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:47613")
    ap.add_argument("--video", required=True)
    ap.add_argument("--username", default="example_user")
    ap.add_argument("--out-dir", default="/tmp/dwmv_selftest")
    ap.add_argument("--skip-cv", action="store_true")
    # B3 故障注入（仅本地装置）：存在该文件时，被测进程的 CV 批处理会抛错
    ap.add_argument("--fault-file", default=None,
                    help="CV 故障注入开关文件（本地装置用；不给则跳过 B3 熔断用例）")
    # L11：非白名单 base_url 启动失败（需源码目录与解释器）
    ap.add_argument("--source-dir", default=None, help="sourseDim 目录（用于 L11 子进程校验）")
    ap.add_argument("--python", default=None, help="可导入 backend 的解释器路径（用于 L11）")
    # B6：配额满时不落盘（可选，用于核对磁盘上确实没有文件）
    ap.add_argument("--instance-dir", default=None, help="instance 目录（用于 B6 落盘核对）")
    args = ap.parse_args()

    R = Runner(args.base, args.out_dir)
    print("=" * 70)
    print("核心链路自测  base=%s" % args.base)
    print("=" * 70)

    # 0) 健康检查 -------------------------------------------------------
    r = R.req("GET", "/health")
    R.expect("health", r, (200,))
    health = R.show("health", r)
    print()

    # 1) 登录 -----------------------------------------------------------
    r = R.req("POST", "/auth/login", json={"username": args.username})
    R.expect("login", r, (200, 201))
    body = R.show("login", r, keys=["token", "user"])
    R.token = body.get("token")
    print()

    r = R.req("GET", "/auth/me")
    R.expect("me", r)
    R.show("me", r)
    print()

    # 1.5) 只读系统设置（§10.12）-----------------------------------------
    r = R.req("GET", "/settings")
    R.expect("settings", r)
    sb = R.show("settings", r, maxlen=500)
    if (sb.get("dubbing") or {}).get("default_mode") != "tts":
        R.fails.append("settings.dubbing.default_mode 不是 tts")
    print()

    # 2) 建工作区 -------------------------------------------------------
    r = R.req("POST", "/workspaces", json={"name": "自测-核心链路", "visibility": "personal"})
    R.expect("create ws", r, (201,))
    ws = R.show("create ws", r, keys=["id", "name", "rev", "status", "visibility"])
    ws_id = ws["id"]
    rev = int(ws["rev"])
    print()

    # 3) 上传视频 -------------------------------------------------------
    with open(args.video, "rb") as f:
        r = R.req("POST", "/workspaces/%s/video" % ws_id,
                  files={"file": (os.path.basename(args.video), f, "video/mp4")})
    R.expect("upload", r, (202,))
    up = R.show("upload", r)
    R.poll_job(up["job_id"], label="media_process")
    r = R.req("GET", "/workspaces/%s/state" % ws_id)
    st = R.show("state(上传后)", r, keys=["rev", "media"])
    rev = int(st["rev"])
    r = R.req("GET", "/workspaces/%s/peaks" % ws_id)
    R.expect("peaks", r)
    try:
        pk = r.json()
        print("[peaks] HTTP %d peak_count=%s duration_ms=%s" % (
            r.status_code, pk.get("peak_count"), pk.get("duration_ms")))
    except Exception:
        print("[peaks] HTTP %d" % r.status_code)
    print()

    # 4) 识别 -----------------------------------------------------------
    r = R.req("POST", "/workspaces/%s/asr" % ws_id, json={})
    R.expect("asr", r, (202,))
    asr = R.show("asr", r)
    R.poll_job(asr["job_id"], label="asr")

    r = R.req("GET", "/workspaces/%s/subtitles" % ws_id)
    R.expect("subtitles", r)
    subs = r.json()
    items = subs.get("items") if isinstance(subs, dict) else subs
    print("[subtitles] HTTP %d count=%s" % (r.status_code, len(items or [])))
    for s in (items or [])[:5]:
        print("      %s  %5d-%5d  origin=%s cv_eligible=%s  %s" % (
            s["id"], s["start_ms"], s["end_ms"], s["origin"], s.get("cv_eligible"),
            (s.get("text") or "")[:24]))
    r = R.req("GET", "/workspaces/%s/state" % ws_id)
    rev = int(r.json()["rev"])
    print()

    if not items:
        print("!! 识别没有产出字幕，后续步骤无法继续")
        return 1

    # 5) 字幕 CRUD ------------------------------------------------------
    first = items[0]
    r = R.req("PATCH", "/workspaces/%s/subtitles/%s" % (ws_id, first["id"]),
              json={"text": (first.get("text") or "测试") + "（已改）", "base_rev": rev})
    R.expect("patch text", r)
    b = R.show("patch text", r, keys=["rev", "item"])
    rev = int(b.get("rev") or rev)
    it = b.get("item") or {}
    print("      改后 cv_eligible=%s reason=%s tts=%s" % (
        it.get("cv_eligible"), it.get("cv_ineligible_reason"),
        json.dumps((it.get("audio") or {}).get("tts"), ensure_ascii=False)[:120]))

    r = R.req("POST", "/workspaces/%s/subtitles" % ws_id,
              json={"text": "这是自测手动新增的一句字幕。",
                    "start_ms": 0, "end_ms": 1200, "base_rev": rev})
    R.expect("create sub", r, (201,))
    b = R.show("create sub", r, keys=["rev", "item"])
    manual_id = (b.get("item") or {}).get("id")
    rev = int(b.get("rev") or rev)

    r = R.req("POST", "/workspaces/%s/subtitles/%s/split" % (ws_id, first["id"]),
              json={"base_rev": rev, "at_ms": int(
                  (first["start_ms"] + first["end_ms"]) / 2)})
    R.expect("split", r)
    b = R.show("split", r, keys=["rev", "items"])
    rev = int(b.get("rev") or rev)

    # 乐观锁冲突
    r = R.req("PATCH", "/workspaces/%s/subtitles/%s" % (ws_id, first["id"]),
              json={"text": "过期 rev", "base_rev": 1})
    print("[stale rev] HTTP %d（期望 409）" % r.status_code)
    if r.status_code != 409:
        R.fails.append("stale rev 未返回 409")
    R.show("stale rev", r, keys=["error"], maxlen=200)
    print()

    # 6) 生成音频：单句 → 多选 → 全选 -----------------------------------
    r = R.req("GET", "/workspaces/%s/subtitles" % ws_id)
    items = r.json()
    items = items.get("items") if isinstance(items, dict) else items
    ids = [s["id"] for s in items]

    r = R.req("POST", "/workspaces/%s/audio/generate" % ws_id,
              json={"mode": "tts", "subtitle_ids": [ids[0]]})
    R.expect("gen single", r, (202,))
    g = R.show("gen single", r)
    R.poll_job(g["job_id"], label="tts(单句)")

    mid = ids[1:3] if len(ids) > 2 else ids
    r = R.req("POST", "/workspaces/%s/audio/generate" % ws_id,
              json={"mode": "tts", "subtitle_ids": mid})
    R.expect("gen multi", r, (202,))
    g = R.show("gen multi", r)
    R.poll_job(g["job_id"], label="tts(多选)")

    r = R.req("POST", "/workspaces/%s/audio/generate" % ws_id,
              json={"mode": "tts", "subtitle_ids": "all"})
    R.expect("gen all", r, (202,))
    g = R.show("gen all", r)
    R.poll_job(g["job_id"], label="tts(全选)")
    print()

    # 6.5) v4：音色条目 / 缺省 mode / 历史轮转 / restore --------------------
    r = R.req("GET", "/voices")
    R.expect("voices", r)
    vb = R.show("voices", r, maxlen=700)
    default_vid = vb.get("default_voice_entry_id")
    dflt = next((v for v in vb.get("items", []) if v["id"] == default_vid), None)
    if dflt:
        print("      default=%s is_a23=%s caps=%s" % (
            dflt["name"], dflt["is_a23"], dflt["capabilities"]))
        if dflt["is_a23"] or not dflt["capabilities"]["tts"]:
            R.fails.append("默认音色条目应为 preset、非 a23、TTS 可用")
        if any(k in dflt for k in ("voice_id", "ref_audio_path", "target_model")):
            R.fails.append("GET /voices 泄漏了上游字段")
    else:
        R.fails.append("没有默认音色条目（播种失败）")

    # 缺省 mode 恒为 tts（force 重生成一句手动字幕来验证）
    r = R.req("POST", "/workspaces/%s/audio/generate" % ws_id,
              json={"subtitle_ids": [manual_id], "force": True})
    R.expect("gen 缺省 mode", r, (202,))
    g = R.show("gen 缺省 mode", r, keys=["job_id", "mode", "queue", "voice_entry_id",
                                         "voice_name", "voice_source"])
    if g.get("mode") != "tts":
        R.fails.append("缺省 mode 不是 tts")
    R.poll_job(g["job_id"], label="tts(缺省mode)")

    # 裸 voice / voice_id 参数必须被拒绝
    r = R.req("POST", "/workspaces/%s/audio/generate" % ws_id,
              json={"subtitle_ids": [ids[0]], "voice": "tts_raw"})
    print("[裸 voice 参数] HTTP %d（期望 422）" % r.status_code)
    if r.status_code != 422:
        R.fails.append("裸 voice 参数未被拒绝")

    is_admin = R.req("GET", "/admin/config").status_code == 200
    vid_b = vid_local = None
    if is_admin and default_vid:
        # 第二个 TTS 音色条目（只登记，不调云端）
        r = R.req("POST", "/admin/voices",
                  data={"name": "selftest-voice-B", "source_type": "cloud_voice_id",
                        "voice_id": "longanfengyue_v3.1", "voice_kind": "preset"})
        if r.status_code == 409:  # 重跑自测：复用已有条目（已软删除则换新名重建）
            lst = R.req("GET", "/admin/voices").json()
            old = next((v for v in lst.get("items", [])
                        if v["name"] == "selftest-voice-B"), None)
            if old and not old.get("deleted_at"):
                vid_b = old["id"]
                print("[voice B] 已存在，复用 %s" % vid_b)
            else:
                r = R.req("POST", "/admin/voices",
                          data={"name": "selftest-voice-B-%d" % int(time.time()),
                                "source_type": "cloud_voice_id",
                                "voice_id": "longanfengyue_v3.1", "voice_kind": "preset"})
                R.expect("recreate voice B", r, (201,))
                vid_b = (r.json() or {}).get("id")
        else:
            R.expect("create voice B", r, (201,))
            vid_b = (r.json() or {}).get("id")
            R.show("create voice B", r, keys=["id", "name", "capabilities"], maxlen=300)

        # 本地参考音频条目：上传体检 + TTS 能力不足必须 422（不静默回落）
        refwav = os.path.join(args.out_dir, "ref_8s.wav")
        _sine_wav(refwav, 8.0, 16000)
        with open(refwav, "rb") as f:
            r = R.req("POST", "/admin/voices",
                      data={"name": "selftest-local-ref", "source_type": "local_reference",
                            "is_a23": "true"},
                      files={"file": ("ref_8s.wav", f, "audio/wav")})
        if r.status_code == 409:
            lst = R.req("GET", "/admin/voices").json()
            vid_local = next((v["id"] for v in lst.get("items", [])
                              if v["name"] == "selftest-local-ref"), None)
            print("[local ref] 已存在，复用 %s" % vid_local)
        else:
            R.expect("create local ref", r, (201,))
            b = R.show("create local ref", r,
                       keys=["id", "capabilities", "ref_audio_duration_ms",
                             "ref_audio_sample_rate", "warnings"], maxlen=400)
            vid_local = b.get("id")
        if vid_local:
            r = R.req("POST", "/workspaces/%s/audio/generate" % ws_id,
                      json={"subtitle_ids": [ids[0]], "voice_entry_id": vid_local})
            print("[local-ref 走 TTS] HTTP %d（期望 422 VOICE_MODE_UNSUPPORTED）" % r.status_code)
            if r.status_code != 422 or (r.json().get("error") or {}).get("code") \
                    != "VOICE_MODE_UNSUPPORTED":
                R.fails.append("能力不足未返回 422 VOICE_MODE_UNSUPPORTED")
        # 过短参考音频必须 422 TOO_SHORT
        shortwav = os.path.join(args.out_dir, "ref_2s.wav")
        _sine_wav(shortwav, 2.0, 16000)
        with open(shortwav, "rb") as f:
            r = R.req("POST", "/admin/voices",
                      data={"name": "selftest-too-short", "source_type": "local_reference"},
                      files={"file": ("ref_2s.wav", f, "audio/wav")})
        print("[过短上传] HTTP %d（期望 422 VOICE_FILE_INVALID）" % r.status_code)
        if r.status_code != 422:
            R.fails.append("过短参考音频未被拒绝")

        # 定案②负例：local_reference + cloned → 422 VOICE_INVALID
        with open(refwav, "rb") as f:
            r = R.req("POST", "/admin/voices",
                      data={"name": "selftest-bad-local-cloned",
                            "source_type": "local_reference", "voice_kind": "cloned"},
                      files={"file": ("ref_8s.wav", f, "audio/wav")})
        print("[local_reference+cloned] HTTP %d（期望 422 VOICE_INVALID）" % r.status_code)
        if r.status_code != 422 or (r.json().get("error") or {}).get("code") != "VOICE_INVALID":
            R.fails.append("local_reference+cloned 未被拒绝")
        # 定案②负例：cloud_voice_id + preset + is_a23=1 → 422 VOICE_INVALID
        r = R.req("POST", "/admin/voices",
                  data={"name": "selftest-bad-preset-a23", "source_type": "cloud_voice_id",
                        "voice_id": "xunanchuan_v3.1", "voice_kind": "preset",
                        "is_a23": "true"})
        print("[cloud+preset+is_a23] HTTP %d（期望 422 VOICE_INVALID）" % r.status_code)
        if r.status_code != 422 or (r.json().get("error") or {}).get("code") != "VOICE_INVALID":
            R.fails.append("cloud+preset+is_a23=1 未被拒绝")

        # 定案②迁移断言：所有 local_reference 条目 voice_kind 不得为 cloned；
        # a23 条目（若存在）应 is_a23=1、仅 CV 能力
        lst = R.req("GET", "/admin/voices").json()
        for v in lst.get("items", []):
            if v["source_type"] == "local_reference" and v.get("voice_kind") == "cloned":
                R.fails.append("存量 local_reference 条目仍为 cloned：%s" % v["name"])
            if v["name"] == "a23" and not v.get("deleted_at"):
                if not v["is_a23"] or v["capabilities"]["tts"] or not v["capabilities"]["cv"]:
                    R.fails.append("a23 条目应为 is_a23=1 且仅 CV 能力")
                print("[a23 条目] voice_kind=%s is_a23=%s caps=%s" % (
                    v.get("voice_kind"), v["is_a23"], v["capabilities"]))

        # 历史轮转：交替音色 force 重生成 4 次 → history ≤ 3
        if vid_b:
            sid0 = ids[0]
            for k in range(4):
                use = vid_b if k % 2 == 0 else default_vid
                r = R.req("POST", "/workspaces/%s/audio/generate" % ws_id,
                          json={"subtitle_ids": [sid0], "voice_entry_id": use,
                                "force": True})
                R.expect("gen 轮转%d" % k, r, (202,))
                if r.status_code == 202:
                    R.poll_job(r.json()["job_id"], label="tts(轮转%d)" % k)
            r = R.req("GET", "/workspaces/%s/subtitles" % ws_id)
            cur = next((s for s in r.json()["items"] if s["id"] == sid0), None)
            hist = ((cur or {}).get("audio") or {}).get("tts", {}).get("history", [])
            print("[历史轮转] history=%d（期望 ≤3）当前音色=%s" % (
                len(hist), ((cur or {}).get("audio") or {}).get("tts", {}).get("voice_name")))
            if len(hist) > 3:
                R.fails.append("历史音频超过 3 条")
            if not hist:
                R.fails.append("换音色重生成没有产生历史音频")
            # restore：恢复最旧一条历史，快照应一并恢复
            if hist:
                h = hist[-1]
                cur_rev = int(R.req("GET", "/workspaces/%s/state" % ws_id).json()["rev"])
                r = R.req("POST", "/workspaces/%s/subtitles/%s/audio/history/%s/restore"
                          % (ws_id, sid0, h["id"]), json={"base_rev": cur_rev})
                R.expect("restore", r)
                b = R.show("restore", r, keys=["rev", "item", "restored_history_id"],
                           maxlen=200)
                it = (b.get("item") or {}) if isinstance(b, dict) else {}
                tts = (it.get("audio") or {}).get("tts") or {}
                if tts.get("voice_name") != h["voice_name"] or \
                        tts.get("voice_entry_id") != h["voice_entry_id"]:
                    R.fails.append("restore 未恢复音色快照")
                # 历史音频试听（Range）
                if hist:
                    h2 = hist[0]
                    rr = R.req("GET", "/workspaces/%s/subtitles/%s/audio/history/%s"
                               % (ws_id, sid0, h2["id"]), headers={"Range": "bytes=0-99"})
                    print("[历史音频 Range] HTTP %d len=%s" % (
                        rr.status_code, rr.headers.get("content-length")))
                    R.expect("history range", rr, (200, 206))
            # 软删除 voice B：已生成音频与快照必须保留
            r = R.req("DELETE", "/admin/voices/%s" % vid_b,
                      json={"confirm_username": args.username})
            R.expect("delete voice B", r)
            R.show("delete voice B", r, maxlen=300)
            r = R.req("GET", "/workspaces/%s/subtitles" % ws_id)
            cur = next((s for s in r.json()["items"] if s["id"] == sid0), None)
            tts = ((cur or {}).get("audio") or {}).get("tts", {})
            print("[软删除后] voice_name=%s voice_entry_deleted=%s status=%s" % (
                tts.get("voice_name"), tts.get("voice_entry_deleted"), tts.get("status")))
            if tts.get("voice_entry_id") == vid_b and not tts.get("voice_entry_deleted"):
                R.fails.append("软删除后 voice_entry_deleted 未置 true")
    else:
        print("[v4 管理段] 当前用户不是管理员，跳过音色管理/历史轮转测试")
    print()

    # 7) 逐句音频状态 + 取一段音频（Range）------------------------------
    r = R.req("GET", "/workspaces/%s/subtitles" % ws_id)
    items = r.json()
    items = items.get("items") if isinstance(items, dict) else items
    ready = [s for s in items if (s.get("audio") or {}).get("tts", {}).get("status") == "ready"]
    print("[audio 状态] tts ready=%d / %d" % (len(ready), len(items)))
    for s in items[:3]:
        a = s.get("audio") or {}
        print("      %s tts=%s selected=%s" % (
            s["id"], json.dumps(a.get("tts"), ensure_ascii=False)[:110],
            a.get("selected_source")))
    sid = items[0]["id"]
    r = R.req("GET", "/workspaces/%s/subtitles/%s/audio?source=tts" % (ws_id, sid),
              headers={"Range": "bytes=0-99"})
    print("[单句音频 Range] HTTP %d content-type=%s len=%s" % (
        r.status_code, r.headers.get("content-type"), r.headers.get("content-length")))
    R.expect("audio range", r, (200, 206))
    print()

    # 8) CV（按句可选）--------------------------------------------------
    if not args.skip_cv:
        cv_ok = bool(health.get("cv_available"))
        print("[CV] health.cv_available=%s" % cv_ok)
        if cv_ok:
            cand = [s for s in items if s.get("cv_eligible")]
            print("      cv_eligible 句数=%d" % len(cand))
            if cand:
                cid = cand[0]["id"]
                # CV 必须用具备 CV 能力的音色条目（如 a23）；默认预置条目无参考音频
                vl = R.req("GET", "/voices").json()
                cv_voice = next((v["id"] for v in vl.get("items", [])
                                 if v["capabilities"]["cv"]), None)
                gen_body = {"mode": "cv", "subtitle_ids": [cid]}
                if cv_voice:
                    gen_body["voice_entry_id"] = cv_voice
                r = R.req("POST", "/workspaces/%s/audio/generate" % ws_id, json=gen_body)
                R.expect("gen cv", r, (202,))
                g = R.show("gen cv", r)
                if r.status_code == 202:
                    R.poll_job(g["job_id"], label="cv(单句)", timeout_s=1200)
                    st = R.req("GET", "/workspaces/%s/subtitles" % ws_id).json()
                    cur_rev = int(st.get("rev") or 0)
                    # 句级校验：job succeeded 不代表该句 CV 就绪（后处理可能失败）
                    cs = next((x for x in st["items"] if x["id"] == cid), {})
                    cv_status = (cs.get("audio") or {}).get("cv", {}).get("status")
                    print("[CV 句级状态] %s（期望 ready）" % cv_status)
                    if cv_status != "ready":
                        R.fails.append("CV 句级状态=%s（非 ready）" % cv_status)
                    r = R.req("PUT", "/workspaces/%s/subtitles/%s/audio/select" % (ws_id, cid),
                              json={"source": "cv", "base_rev": cur_rev})
                    print("[select cv] HTTP %d（期望 200）" % r.status_code)
                    R.expect("select cv", r, (200,))
                    R.show("select cv", r, keys=["rev"], maxlen=120)
                # 不满足条件的句子：拒绝（422 CV_INELIGIBLE；未就绪统一 422 AUDIO_SOURCE_MISSING）
                bad = [s for s in items if not s.get("cv_eligible")]
                if bad:
                    st = R.req("GET", "/workspaces/%s/subtitles" % ws_id).json()
                    cur_rev = int(st.get("rev") or 0)
                    r = R.req("PUT", "/workspaces/%s/subtitles/%s/audio/select" % (
                        ws_id, bad[0]["id"]), json={"source": "cv", "base_rev": cur_rev})
                    code = (r.json().get("error") or {}).get("code")
                    print("[select cv(不满足条件)] HTTP %d code=%s（期望 422 CV_INELIGIBLE）"
                          % (r.status_code, code))
                    if r.status_code != 422 or code != "CV_INELIGIBLE":
                        R.fails.append("不满足条件的 select cv 错误码不符（HTTP %d code=%s）"
                                       % (r.status_code, code))
            else:
                print("      没有满足 CV 条件的句子（全部被改动过）")
        print()

    # 9) 导出 -----------------------------------------------------------
    r = R.req("POST", "/workspaces/%s/export" % ws_id, json={})
    R.expect("export", r, (202, 422))
    ex = R.show("export", r, maxlen=600)
    code_e = (ex.get("error") or {}).get("code")
    if r.status_code == 422 and code_e == "AUDIO_OVERLAP":
        # 修订3：配音重叠阻断属预期（mock 时长自然重叠）；成功导出另由 rev3/H-10 覆盖
        print("      配音重叠阻断（预期，修订3）")
    elif r.status_code == 422 and code_e == "VALIDATION_ERROR" and \
            (ex.get("error") or {}).get("details", {}).get("warnings"):
        print("      存在 warnings，重试并 acknowledge_warnings=true")
        r = R.req("POST", "/workspaces/%s/export" % ws_id,
                  json={"acknowledge_warnings": True, "overflow_policy": "keep"})
        R.expect("export(ack)", r, (202,))
        ex = R.show("export(ack)", r, maxlen=600)
    if r.status_code == 202:
        R.poll_job(ex["job_id"], label="export", timeout_s=1800)

    r = R.req("GET", "/workspaces/%s/exports" % ws_id)
    R.expect("exports", r)
    exp = R.show("exports", r, maxlen=800)
    items_e = exp.get("items") or []
    if items_e:
        eid = items_e[0]["id"]
        r = R.req("GET", "/exports/%s/download" % eid)
        dst = os.path.join(args.out_dir, items_e[0]["filename"])
        with open(dst, "wb") as f:
            f.write(r.content)
        print("[download] HTTP %d size=%d -> %s" % (r.status_code, len(r.content), dst))
        R.expect("download", r)
    print()

    # 10) 管理后台（只读，不改配置）-------------------------------------
    r = R.req("GET", "/admin/config")
    R.expect("admin config", r, (200, 403))
    if r.status_code == 200:
        b = r.json()
        print("[admin/config] rev=%s key_source=%s key_masked=%s voice=%s kind=%s "
              "cv_available=%s" % (
                  b.get("rev"), b["aliyun"]["api_key_source"],
                  b["aliyun"]["api_key_masked"], b["tts"]["voice"],
                  b["tts"]["voice_kind"], b["cv"]["available"]))
        r = R.req("POST", "/admin/test", json={"mode": "saved", "targets": ["tts"]})
        R.expect("admin test", r)
        R.show("admin test", r, maxlen=400)
    else:
        print("[admin/config] 当前用户不是管理员（403），跳过")
    print()

    # 10.5) 评审回归 ----------------------------------------------------
    print("=" * 70)
    print("评审回归用例（B1 norm_text / B2 替换回退 / B3 熔断 / B4 回滚完整 /")
    print("            B5 替换视频清空 / B6 配额不落盘 / H3 归档审计 / L11 白名单）")
    print("=" * 70)

    def _subs_of(wid):
        rr = R.req("GET", "/workspaces/%s/subtitles" % wid)
        body_ = rr.json()
        return body_.get("items") or [], int(body_.get("rev") or 0)

    def _subs_now():
        return _subs_of(ws_id)

    def _poll_quiet(job_id, timeout_s=300, label="job"):
        """轮询到终态但不把 failed 记成失败（B3 故障注入必然 failed）。"""
        t0 = time.time()
        while time.time() - t0 < timeout_s:
            rr = R.req("GET", "/jobs/%s" % job_id)
            if rr.status_code == 200:
                d = rr.json()
                if d.get("status") in ("succeeded", "failed", "cancelled"):
                    print("[%s] 终态 %s 耗时 %.1fs" % (label, d.get("status"), time.time() - t0))
                    return d
            time.sleep(1)
        R.fails.append("%s 超时未结束（可能卡在 running）" % label)
        return None

    # --- B3 前置：独立工作区 + CV 成功 + 手动选 CV（仅故障注入装置）------
    b3 = {"ws": None, "ids": [], "voice": None}
    if args.fault_file:
        print("--- B3 前置：独立工作区 + CV 成功段 ---")
        rr = R.req("POST", "/workspaces",
                   json={"name": "自测-B3熔断", "visibility": "personal"})
        R.expect("B3 create ws", rr, (201,))
        if rr.status_code == 201:
            ws2 = rr.json()["id"]
            b3["ws"] = ws2
            with open(args.video, "rb") as f:
                rr = R.req("POST", "/workspaces/%s/video" % ws2,
                           files={"file": (os.path.basename(args.video), f, "video/mp4")})
            R.expect("B3 upload", rr, (202,))
            if rr.status_code == 202:
                R.poll_job(rr.json()["job_id"], label="media_process(B3)")
            rr = R.req("POST", "/workspaces/%s/asr" % ws2, json={})
            R.expect("B3 asr", rr, (202,))
            if rr.status_code == 202:
                R.poll_job(rr.json()["job_id"], label="asr(B3)")
            items2, _ = _subs_of(ws2)
            ids2 = [s["id"] for s in items2]
            b3["ids"] = ids2
            if ids2:
                rr = R.req("POST", "/workspaces/%s/audio/generate" % ws2,
                           json={"subtitle_ids": "all"})
                R.expect("B3 tts all", rr, (202,))
                if rr.status_code == 202:
                    R.poll_job(rr.json()["job_id"], label="tts(B3)")
                vl = R.req("GET", "/voices").json()
                cv_voice = next((v["id"] for v in vl.get("items", [])
                                 if (v.get("capabilities") or {}).get("cv")), None)
                b3["voice"] = cv_voice
                body_cv = {"mode": "cv", "subtitle_ids": ids2[:2]}
                if cv_voice:
                    body_cv["voice_entry_id"] = cv_voice
                rr = R.req("POST", "/workspaces/%s/audio/generate" % ws2, json=body_cv)
                R.expect("B3 cv(成功段)", rr, (202,))
                if rr.status_code == 202:
                    R.poll_job(rr.json()["job_id"], label="cv(B3-成功)", timeout_s=600)
                sel_ok = 0
                for sid_ in ids2[:2]:
                    _, rv2 = _subs_of(ws2)
                    rr = R.req("PUT", "/workspaces/%s/subtitles/%s/audio/select"
                               % (ws2, sid_), json={"source": "cv", "base_rev": rv2})
                    if rr.status_code == 200:
                        sel_ok += 1
                    else:
                        print("[B3 前置] select cv HTTP %d：%s" % (rr.status_code, rr.text[:160]))
                print("[B3 前置] ws=%s 字幕=%d 已选 CV=%d cv_voice=%s"
                      % (ws2, len(ids2), sel_ok, cv_voice))
                if not sel_ok:
                    R.fails.append("B3 前置：没有成功选上 CV 的句子")
        print()

        # --- J-31③：同 job 内先成功后熔断 → 成功句自然复位（须在 B2 改文本前跑）---
        cand5 = ([s["id"] for s in _subs_of(ws2)[0] if s.get("cv_eligible")][:3]
                 if b3["ws"] else [])
        if len(cand5) < 2:
            R.skipped.append("J-31③ 自然恢复（可用 CV 句不足 2）")
        else:
            with open(args.fault_file, "w") as f:
                f.write("after_first\n")
            try:
                body5 = {"mode": "cv", "subtitle_ids": cand5, "force": True}
                if b3["voice"]:
                    body5["voice_entry_id"] = b3["voice"]
                rr = R.req("POST", "/workspaces/%s/audio/generate" % ws2, json=body5)
                R.expect("J-31③ cv(先成功后故障)", rr, (202,))
                if rr.status_code == 202:
                    _poll_quiet(rr.json()["job_id"], timeout_s=600, label="cv(J-31③)")
            finally:
                try:
                    os.remove(args.fault_file)
                except OSError:
                    pass
            st5 = R.req("GET", "/settings").json()
            avail5 = ((st5.get("cv") or {}).get("available"))
            au5 = R.req("GET", "/admin/audit?limit=20").json()
            auto5 = [i for i in (au5.get("items") or [])
                     if i.get("action") == "CV_CIRCUIT_RESET"
                     and (i.get("detail") or {}).get("reason") == "AUTO_JOB_SUCCESS"]
            after6, _ = _subs_of(ws2)
            ready5 = [s["id"] for s in after6
                      if ((s.get("audio") or {}).get("cv") or {}).get("status") == "ready"
                      and s["id"] in cand5]
            print("[J-31③] 同job成功句=%d 熔断自然复位 cv.available=%s 审计AUTO_JOB_SUCCESS=%d"
                  % (len(ready5), avail5, len(auto5)))
            if len(ready5) < 1:
                R.fails.append("J-31③ 同 job 内没有成功句（故障注入模式未生效）")
            if not avail5:
                R.fails.append("J-31③ 有成功句但熔断未自然复位")
            if not auto5:
                R.fails.append("J-31③ 自然复位未写 AUTO_JOB_SUCCESS 审计")
            # 故障文件已删：全量重生成并重新选 CV，保证 B2/B3 前置（已选 CV 句非空）
            body5b = {"mode": "cv", "subtitle_ids": cand5, "force": True}
            if b3["voice"]:
                body5b["voice_entry_id"] = b3["voice"]
            rr = R.req("POST", "/workspaces/%s/audio/generate" % ws2, json=body5b)
            if rr.status_code == 202:
                _poll_quiet(rr.json()["job_id"], timeout_s=600, label="cv(J-31③-恢复)")
            after6b, _ = _subs_of(ws2)
            for s in after6b:
                if s["id"] in cand5 and \
                        ((s.get("audio") or {}).get("cv") or {}).get("status") == "ready":
                    _, rv5 = _subs_of(ws2)
                    R.req("PUT", "/workspaces/%s/subtitles/%s/audio/select" % (ws2, s["id"]),
                          json={"source": "cv", "base_rev": rv5})
        print()

    cur_items, cur_rev = _subs_now()

    # --- B2：批量替换后已选 CV 的句子必须回退为 tts（E-9）--------------
    # 目标句来源：主工作区（CV 段跑过时）或 B3 前置工作区
    b2_ws = ws_id
    cv_sel = [s for s in cur_items
              if (s.get("audio") or {}).get("selected_source") == "cv"]
    if not cv_sel and b3["ws"]:
        b2_ws = b3["ws"]
        it2, rv2 = _subs_of(b2_ws)
        cv_sel = [s for s in it2
                  if (s.get("audio") or {}).get("selected_source") == "cv"]
        cur_rev = rv2
    b2_tid = None
    if not cv_sel:
        print("[B2] 没有 selected_source=cv 的句子（CV 未运行/未选用），跳过")
        R.skipped.append("B2 批量替换回退（无 CV 选用句）")
    else:
        tgt = cv_sel[0]
        b2_tid = tgt["id"]
        find = (tgt.get("text") or "")[:1]
        if not find:
            print("[B2] 目标字幕文本为空，跳过")
            R.skipped.append("B2 批量替换回退（目标文本为空）")
        else:
            rr = R.req("POST", "/workspaces/%s/subtitles/replace" % b2_ws,
                       json={"find": find, "replace": "自测替换", "base_rev": cur_rev})
            R.expect("B2 replace", rr)
            after = next((s for s in (rr.json() or {}).get("items", [])
                          if s["id"] == tgt["id"]), {})
            sel_after = (after.get("audio") or {}).get("selected_source")
            print("[B2] ws=%s 替换后 selected_source=%s cv_eligible=%s（期望 tts / False）" % (
                b2_ws, sel_after, after.get("cv_eligible")))
            if sel_after != "tts":
                R.fails.append("B2 替换后 selected_source 未回退为 tts")
            if after.get("cv_eligible"):
                R.fails.append("B2 替换后 cv_eligible 仍为 true")

    # --- B1：norm_text 判定表（E-4：仅去首尾空白 + 零宽 + 全角标点转半角）---
    cur_items, cur_rev = _subs_now()
    b1 = next((s for s in cur_items
               if s.get("origin") == "asr" and s.get("cv_eligible")
               and s["id"] != b2_tid), None)
    if b1 is None:
        print("[B1] 没有未改动的 asr 字幕可用于判定表，跳过")
        R.skipped.append("B1 norm_text 判定表（无未改动 asr 字幕）")
    else:
        bid = b1["id"]
        base_text = b1.get("text") or ""
        cases = [
            ("零宽+全角标点转半角+首尾空白", "\u200b" + base_text.replace("，", ",")
             .replace("。", ".").replace("！", "!").replace("？", "?") + "  \n", True),
            ("句中插入零宽字符", base_text[:1] + "\u200b" + base_text[1:], True),
            ("句中插入空格",
             (base_text[:len(base_text) // 2] + " " + base_text[len(base_text) // 2:])
             if len(base_text) > 1 else "啊 啊", False),
            ("句中插入字符", base_text[:-1] + "啊" + base_text[-1:], False),
            ("追加标点（旧实现会误判未改动）", base_text + "。", False),
            ("删除标点（旧实现会误判未改动）",
             base_text.replace("。", "").replace("，", "").replace(".", "")
             .replace(",", ""), False),
            ("仅全角标点转半角", base_text.replace("，", ",").replace("。", ".")
             .replace("！", "!").replace("？", "?"), True),
        ]
        ran = 0
        for name, text_, expect in cases:
            if text_ == base_text:
                print("[B1] %s：样本无差异，跳过" % name)
                continue
            _, rev_ = _subs_now()
            rr = R.req("PATCH", "/workspaces/%s/subtitles/%s" % (ws_id, bid),
                       json={"text": text_, "base_rev": rev_})
            R.expect("B1 patch(%s)" % name, rr)
            it_ = (rr.json() or {}).get("item") or {}
            got = bool(it_.get("cv_eligible"))
            print("[B1] %s → cv_eligible=%s reason=%s（期望 %s）" % (
                name, got, it_.get("cv_ineligible_reason"), expect))
            if got != expect:
                R.fails.append("B1 判定表不符：%s（期望 %s 实际 %s）" % (name, expect, got))
            ran += 1
        print("[B1] 判定表执行 %d 例（要求 ≥5）" % ran)
        if ran < 5:
            R.fails.append("B1 判定表只执行了 %d 例（要求 ≥5）" % ran)
        # 还原文本，避免影响后续用例
        _, rev_ = _subs_now()
        R.req("PATCH", "/workspaces/%s/subtitles/%s" % (ws_id, bid),
              json={"text": base_text, "base_rev": rev_})

    # --- H3：归档必须写 AUDIO_ARCHIVED 审计且带 reason ------------------
    cur_items, cur_rev = _subs_now()
    h3_sid = next((s["id"] for s in cur_items
                   if (s.get("audio") or {}).get("tts", {}).get("status") == "ready"), None)
    if not h3_sid or not is_admin:
        print("[H3] 需要管理员且有 ready 配音，跳过")
        R.skipped.append("H3 归档审计（无 ready 配音或非管理员）")
    else:
        vid_c = None
        rr = R.req("POST", "/admin/voices",
                   data={"name": "selftest-voice-C", "source_type": "cloud_voice_id",
                         "voice_id": "longanfengyue_v3.1", "voice_kind": "preset"})
        if rr.status_code == 201:
            vid_c = (rr.json() or {}).get("id")
        elif rr.status_code == 409:
            lst = R.req("GET", "/admin/voices").json()
            old = next((v for v in lst.get("items", [])
                        if v["name"] == "selftest-voice-C" and not v.get("deleted_at")), None)
            vid_c = old["id"] if old else None
        if not vid_c:
            R.fails.append("H3 无法准备第二个音色条目")
        else:
            for round_no in (1, 2):
                cur_items, _ = _subs_now()
                cur = next((s for s in cur_items if s["id"] == h3_sid), {})
                cur_entry = ((cur.get("audio") or {}).get("tts") or {}).get("voice_entry_id")
                expect_reason = "VOICE_CHANGED" if cur_entry != vid_c else "FORCE_REGEN"
                rr = R.req("POST", "/workspaces/%s/audio/generate" % ws_id,
                           json={"subtitle_ids": [h3_sid], "voice_entry_id": vid_c,
                                 "force": True})
                R.expect("H3 gen%d" % round_no, rr, (202,))
                if rr.status_code != 202:
                    break
                R.poll_job(rr.json()["job_id"], label="tts(H3-%d)" % round_no)
                cur_items, _ = _subs_now()
                cur = next((s for s in cur_items if s["id"] == h3_sid), {})
                hist = ((cur.get("audio") or {}).get("tts") or {}).get("history") or []
                got_reason = (hist[0] if hist else {}).get("reason")
                print("[H3] 第%d轮 历史条数=%d 最新 reason=%s（期望 %s）" % (
                    round_no, len(hist), got_reason, expect_reason))
                if got_reason != expect_reason:
                    R.fails.append("H3 归档 reason=%s，期望 %s" % (got_reason, expect_reason))
                au = R.req("GET", "/admin/audit?limit=50").json()
                hit = [i for i in au.get("items", [])
                       if i.get("action") == "AUDIO_ARCHIVED"
                       and (i.get("detail") or {}).get("subtitle_id") == h3_sid]
                reasons = [(i.get("detail") or {}).get("reason") for i in hit]
                print("[H3] 审计 AUDIO_ARCHIVED=%d reasons=%s" % (len(hit), reasons[:4]))
                if not hit:
                    R.fails.append("H3 归档未写 AUDIO_ARCHIVED 审计")
                elif expect_reason not in reasons:
                    R.fails.append("H3 审计 detail.reason 缺少 %s" % expect_reason)

    # --- N12：历史恢复的归档 reason 必须是 HISTORY_RESTORE --------------
    cur_items, cur_rev = _subs_now()
    hs12 = next((s for s in cur_items
                 if (((s.get("audio") or {}).get("tts") or {}).get("history") or [])), None)
    if hs12 is None:
        print("[N12] 无历史音频，跳过")
        R.skipped.append("N12 HISTORY_RESTORE（无历史音频）")
    else:
        h12 = hs12["audio"]["tts"]["history"][0]
        rr = R.req("POST", "/workspaces/%s/subtitles/%s/audio/history/%s/restore"
                   % (ws_id, hs12["id"], h12["id"]), json={"base_rev": cur_rev})
        R.expect("N12 restore", rr, (200,))
        cur_items, _ = _subs_now()
        cur12 = next((s for s in cur_items if s["id"] == hs12["id"]), {})
        hist12 = ((cur12.get("audio") or {}).get("tts") or {}).get("history") or []
        got12 = (hist12[0] if hist12 else {}).get("reason")
        print("[N12] 历史恢复后归档 reason=%s（期望 HISTORY_RESTORE）" % got12)
        if got12 != "HISTORY_RESTORE":
            R.fails.append("N12 历史恢复归档 reason=%s，期望 HISTORY_RESTORE" % got12)
    print()

    # --- B4：回滚必须写回完整快照（配置不被清空）-----------------------
    if is_admin:
        b0 = R.req("GET", "/admin/config").json()
        rev0 = int(b0["rev"])
        before_jobs = int(b0["limits"]["user_max_active_jobs"])
        before_read = int(b0["asr"]["read_timeout_s"])
        new_jobs = 5 if before_jobs != 5 else 4
        new_read = before_read + 5
        rr = R.req("PUT", "/admin/config", json={
            "base_rev": rev0,
            "limits": {"user_max_active_jobs": new_jobs},
            "asr": {"read_timeout_s": new_read}})
        R.expect("B4 apply", rr)
        b1_ = rr.json() if rr.status_code == 200 else {}
        print("[B4] 改动后 user_max_active_jobs=%s read_timeout_s=%s rev=%s" % (
            (b1_.get("limits") or {}).get("user_max_active_jobs"),
            (b1_.get("asr") or {}).get("read_timeout_s"), b1_.get("rev")))
        if int((b1_.get("limits") or {}).get("user_max_active_jobs") or 0) != new_jobs or \
                int((b1_.get("asr") or {}).get("read_timeout_s") or 0) != new_read:
            R.fails.append("B4 改动未生效")
        rr = R.req("POST", "/admin/config/rollback",
                   json={"confirm_username": args.username})
        R.expect("B4 rollback", rr)
        b2_ = rr.json() if rr.status_code == 200 else {}
        print("[B4] 回滚后 user_max_active_jobs=%s read_timeout_s=%s rev=%s（期望 %s / %s）"
              % ((b2_.get("limits") or {}).get("user_max_active_jobs"),
                 (b2_.get("asr") or {}).get("read_timeout_s"),
                 b2_.get("rev"), before_jobs, before_read))
        if int((b2_.get("limits") or {}).get("user_max_active_jobs") or 0) != before_jobs or \
                int((b2_.get("asr") or {}).get("read_timeout_s") or 0) != before_read:
            R.fails.append("B4 回滚未恢复原值（备份不完整或被同秒覆盖）")
        if int(b2_.get("rev") or 0) <= rev0:
            R.fails.append("B4 回滚后 rev 未递增")
    else:
        print("[B4] 当前用户不是管理员，跳过")
    print()

    # --- M14：删除配音 / 删除导出必须写审计 ----------------------------
    if is_admin:
        cur_items, cur_rev = _subs_now()
        ready_sid = next((s["id"] for s in cur_items
                          if (s.get("audio") or {}).get("tts", {}).get("status") == "ready"),
                         None)
        if ready_sid:
            rr = R.req("DELETE", "/workspaces/%s/subtitles/%s/audio?base_rev=%d&source=tts"
                       % (ws_id, ready_sid, cur_rev))
            R.expect("M14 delete audio", rr, (200,))
            au = R.req("GET", "/admin/audit?limit=20").json()
            acts = [(i.get("action"), (i.get("diff") or {})) for i in au.get("items", [])]
            has_audio_del = any(a == "AUDIO_DELETE" for a, _ in acts)
            print("[M14] 删除配音后审计含 AUDIO_DELETE=%s" % has_audio_del)
            if not has_audio_del:
                R.fails.append("M14 删除配音未写审计")
        else:
            print("[M14] 没有 ready 的配音可删，跳过")
        exps = R.req("GET", "/workspaces/%s/exports" % ws_id).json().get("items") or []
        if exps:
            rr = R.req("DELETE", "/exports/%s" % exps[0]["id"])
            R.expect("M14 delete export", rr, (204,))
            au = R.req("GET", "/admin/audit?limit=20").json()
            has_exp_del = any(i.get("action") == "EXPORT_DELETE" for i in au.get("items", []))
            print("[M14] 删除导出后审计含 EXPORT_DELETE=%s" % has_exp_del)
            if not has_exp_del:
                R.fails.append("M14 删除导出未写审计")
        else:
            print("[M14] 没有导出可删，跳过")
    else:
        print("[M14] 当前用户不是管理员，跳过")
    print()

    # --- H4：批量 restore op（前端撤销/重做的服务端基础）---------------
    def _snap_op(s):
        t = (s.get("audio") or {}).get("tts") or {}
        c = (s.get("audio") or {}).get("cv") or {}
        return {"op": "restore", "id": s["id"], "start_ms": s["start_ms"],
                "end_ms": s["end_ms"], "text": s.get("text") or "",
                "origin": s.get("origin"), "asr_text": s.get("asr_text"),
                "asr_start_ms": s.get("asr_start_ms"), "asr_end_ms": s.get("asr_end_ms"),
                "words": s.get("words"),
                "audio_status": t.get("status"), "audio_error": t.get("error"),
                "audio_dur_ms": t.get("duration_ms"), "audio_voice_id": t.get("voice_id"),
                "audio_voice_kind": t.get("voice_kind"),
                "audio_voice_entry_id": t.get("voice_entry_id"),
                "audio_voice_name": t.get("voice_name"),
                "audio_is_a23": t.get("produces_a23"), "audio_gen_at": t.get("generated_at"),
                "cv_status": c.get("status"), "cv_error": c.get("error"),
                "cv_dur_ms": c.get("duration_ms"), "cv_gen_at": c.get("generated_at"),
                "cv_voice_entry_id": c.get("voice_entry_id"),
                "cv_voice_name": c.get("voice_name"),
                "selected_source": (s.get("audio") or {}).get("selected_source")}

    cur_items, cur_rev = _subs_now()
    h4 = next((s for s in cur_items
               if (s.get("audio") or {}).get("tts", {}).get("status") == "ready"), None)
    if h4 is None:
        print("[H4] 没有 ready 配音的字幕，跳过")
        R.skipped.append("H4 批量 restore（无 ready 配音字幕）")
    else:
        sid4 = h4["id"]
        op4 = _snap_op(h4)
        rr = R.req("POST", "/workspaces/%s/subtitles/batch" % ws_id,
                   json={"ops": [{"op": "delete", "id": sid4}], "base_rev": cur_rev})
        R.expect("H4 delete", rr)
        body4 = rr.json() if rr.status_code == 200 else {}
        gone = all(s["id"] != sid4 for s in (body4.get("items") or []))
        rr = R.req("POST", "/workspaces/%s/subtitles/batch" % ws_id,
                   json={"ops": [op4], "base_rev": int(body4.get("rev") or 0)})
        R.expect("H4 restore", rr)
        back = next((s for s in ((rr.json() or {}).get("items") or [])
                     if s["id"] == sid4), None)
        same = bool(back) and back.get("text") == h4.get("text") \
            and back["start_ms"] == h4["start_ms"] and back["end_ms"] == h4["end_ms"]
        tts_back = ((back or {}).get("audio") or {}).get("tts") or {}
        print("[H4] 删除后消失=%s 恢复后 id/文本/时间一致=%s 配音状态=%s" % (
            gone, same, tts_back.get("status")))
        if not gone:
            R.fails.append("H4 批量删除未生效")
        if not same:
            R.fails.append("H4 restore 后字幕内容与原快照不一致")
        if tts_back.get("status") != "ready":
            R.fails.append("H4 restore 后配音状态未回到 ready（%s）" % tts_back.get("status"))

    # --- M9：批量替换的灾难性回溯防护 ---------------------------------
    cur_items, cur_rev = _subs_now()
    rr = R.req("POST", "/workspaces/%s/subtitles/replace" % ws_id,
               json={"find": "(a+)+$", "replace": "x", "regex": True, "base_rev": cur_rev})
    code = (rr.json().get("error") or {}).get("code") if rr.status_code != 200 else None
    print("[M9] 嵌套量词正则 HTTP %d code=%s（期望 422 VALIDATION_ERROR）"
          % (rr.status_code, code))
    if rr.status_code != 422:
        R.fails.append("M9 嵌套量词正则未被拒绝")
    rr = R.req("POST", "/workspaces/%s/subtitles/replace" % ws_id,
               json={"find": "x" * 201, "replace": "y", "base_rev": cur_rev})
    print("[M9] 超长 find HTTP %d（期望 422）" % rr.status_code)
    if rr.status_code != 422:
        R.fails.append("M9 超长 find 未被拒绝")
    print()

    # --- N1：批量 TTS 归档 reason 必须逐句正确 -------------------------
    vl = R.req("GET", "/admin/voices").json() if is_admin else {}
    vc = next((v for v in vl.get("items", [])
               if v["name"] == "selftest-voice-C" and not v.get("deleted_at")), None)
    vdef = next((v for v in vl.get("items", [])
                 if v.get("is_default") and not v.get("deleted_at")), None)
    cur_items, cur_rev = _subs_now()
    ready2 = [s["id"] for s in cur_items
              if (s.get("audio") or {}).get("tts", {}).get("status") == "ready"][:2]
    if not is_admin or not vc or not vdef or len(ready2) < 2:
        print("[N1] 需要管理员 + 两个音色条目 + 两条 ready 配音，跳过")
        R.skipped.append("N1 批量归档 reason（前置不足）")
    else:
        sid_a, sid_b = ready2
        for sid_, ent_ in ((sid_a, vdef["id"]), (sid_b, vc["id"])):
            rr = R.req("POST", "/workspaces/%s/audio/generate" % ws_id,
                       json={"subtitle_ids": [sid_], "voice_entry_id": ent_, "force": True})
            R.expect("N1 准备(%s)" % sid_[:6], rr, (202,))
            if rr.status_code == 202:
                _poll_quiet(rr.json()["job_id"], label="tts(N1-准备)")
        # 同一 job [A, B] 全用 voice-C：A 旧音色不同 → VOICE_CHANGED；B 相同 → FORCE_REGEN
        rr = R.req("POST", "/workspaces/%s/audio/generate" % ws_id,
                   json={"subtitle_ids": [sid_a, sid_b], "voice_entry_id": vc["id"],
                         "force": True})
        R.expect("N1 批量", rr, (202,))
        if rr.status_code == 202:
            _poll_quiet(rr.json()["job_id"], label="tts(N1-批量)")
        cur_items, _ = _subs_now()
        reasons = {}
        for sid_ in (sid_a, sid_b):
            s_ = next((s for s in cur_items if s["id"] == sid_), {})
            hist_ = ((s_.get("audio") or {}).get("tts") or {}).get("history") or []
            reasons[sid_] = (hist_[0] if hist_ else {}).get("reason")
        print("[N1] A=%s（期望 VOICE_CHANGED） B=%s（期望 FORCE_REGEN）"
              % (reasons[sid_a], reasons[sid_b]))
        if reasons[sid_a] != "VOICE_CHANGED":
            R.fails.append("N1 A 句归档 reason=%s，期望 VOICE_CHANGED" % reasons[sid_a])
        if reasons[sid_b] != "FORCE_REGEN":
            R.fails.append("N1 B 句归档 reason=%s，期望 FORCE_REGEN" % reasons[sid_b])
    print()

    # --- N4：restore 只信服务端 origin/asr_*，transient 态被拒 ----------
    cur_items, cur_rev = _subs_now()
    rr = R.req("POST", "/workspaces/%s/subtitles/batch" % ws_id,
               json={"ops": [{"op": "create", "start_ms": 0, "end_ms": 400,
                              "text": "N4手动句"}], "base_rev": cur_rev})
    R.expect("N4 create", rr)
    b4n = rr.json() if rr.status_code == 200 else {}
    man = next((s for s in (b4n.get("items") or []) if s.get("text") == "N4手动句"), None)
    rev_ = int(b4n.get("rev") or 0)
    if man is None:
        R.fails.append("N4 无法创建手动句")
    else:
        # a) 现存 manual 句伪造 origin/asr_* → 必须被忽略
        rr = R.req("POST", "/workspaces/%s/subtitles/batch" % ws_id,
                   json={"ops": [{"op": "restore", "id": man["id"], "start_ms": 0,
                                  "end_ms": 400, "text": "N4手动句", "origin": "asr",
                                  "asr_text": "N4手动句", "asr_start_ms": 0,
                                  "asr_end_ms": 400, "selected_source": "cv",
                                  "cv_status": "ready"}], "base_rev": rev_})
        R.expect("N4 伪造restore", rr)
        it4 = next((s for s in ((rr.json() or {}).get("items") or [])
                    if s["id"] == man["id"]), {})
        print("[N4a] 伪造 asr_* 后 origin=%s cv_eligible=%s（期望 manual / False）"
              % (it4.get("origin"), it4.get("cv_eligible")))
        if it4.get("origin") != "manual" or it4.get("cv_eligible"):
            R.fails.append("N4a 客户端伪造 origin/asr_* 未被忽略")
        rev_ = int((rr.json() or {}).get("rev") or rev_)
        # b) transient audio_status 必须 422
        rr = R.req("POST", "/workspaces/%s/subtitles/batch" % ws_id,
                   json={"ops": [{"op": "restore", "id": man["id"], "start_ms": 0,
                                  "end_ms": 400, "text": "N4手动句",
                                  "audio_status": "running"}], "base_rev": rev_})
        print("[N4b] audio_status=running → HTTP %d（期望 422）" % rr.status_code)
        if rr.status_code != 422:
            R.fails.append("N4b transient audio_status 未被拒绝")
        # 清理手动句
        cur_items, cur_rev = _subs_now()
        R.req("POST", "/workspaces/%s/subtitles/batch" % ws_id,
              json={"ops": [{"op": "delete", "id": man["id"]}], "base_rev": cur_rev})
    # c) ASR 句删除后带伪造 asr_* 恢复 → 服务端删除快照为准
    if not b3["ws"]:
        R.skipped.append("N4c 删除恢复伪造（无 CV 工作区）")
    else:
        after4, rev4 = _subs_of(b3["ws"])
        elig = next((s for s in after4 if s.get("cv_eligible")), None)
        if elig is None:
            R.skipped.append("N4c 删除恢复伪造（无合规句）")
        else:
            op4c = _snap_op(elig)
            rr = R.req("POST", "/workspaces/%s/subtitles/batch" % b3["ws"],
                       json={"ops": [{"op": "delete", "id": elig["id"]}], "base_rev": rev4})
            R.expect("N4c delete", rr)
            rev4 = int((rr.json() or {}).get("rev") or 0)
            op4c.update({"origin": "manual", "asr_text": "伪造文本",
                         "asr_start_ms": 0, "asr_end_ms": 1})
            rr = R.req("POST", "/workspaces/%s/subtitles/batch" % b3["ws"],
                       json={"ops": [op4c], "base_rev": rev4})
            R.expect("N4c restore", rr)
            back4 = next((s for s in ((rr.json() or {}).get("items") or [])
                          if s["id"] == elig["id"]), {})
            ok4 = (back4.get("origin") == elig.get("origin")
                   and back4.get("asr_text") == elig.get("asr_text")
                   and bool(back4.get("cv_eligible")))
            print("[N4c] 删除后伪造恢复 origin=%s asr_text一致=%s cv_eligible=%s（期望 True）"
                  % (back4.get("origin"), back4.get("asr_text") == elig.get("asr_text"),
                     back4.get("cv_eligible")))
            if not ok4:
                R.fails.append("N4c 删除恢复未以服务端快照为准")
    print()

    # --- N8：批量操作保留原始错误码 ------------------------------------
    cur_items, cur_rev = _subs_now()
    rr = R.req("POST", "/workspaces/%s/subtitles/batch" % ws_id,
               json={"ops": [{"op": "delete", "id": "s_nonexistent_n8"}],
                     "base_rev": cur_rev})
    err8 = (rr.json().get("error") or {}) if rr.status_code != 200 else {}
    print("[N8] 删除不存在句 HTTP %d code=%s failed_op_index=%s（期望 404 NOT_FOUND 0）"
          % (rr.status_code, err8.get("code"),
             (err8.get("details") or {}).get("failed_op_index")))
    if rr.status_code != 404 or err8.get("code") != "NOT_FOUND":
        R.fails.append("N8 批量错误码被改写（HTTP %d code=%s）" % (rr.status_code, err8.get("code")))
    print()

    # --- N7：字面量 repl 反斜杠不解释；正则模板非法 → 422 ---------------
    cur_items, cur_rev = _subs_now()
    rr = R.req("POST", "/workspaces/%s/subtitles/batch" % ws_id,
               json={"ops": [{"op": "create", "start_ms": 0, "end_ms": 400,
                              "text": "N7样本abc"}], "base_rev": cur_rev})
    R.expect("N7 create", rr)
    b7 = rr.json() if rr.status_code == 200 else {}
    s7 = next((s for s in (b7.get("items") or []) if s.get("text") == "N7样本abc"), None)
    rev7 = int(b7.get("rev") or 0)
    if s7 is None:
        R.fails.append("N7 无法创建样本句")
    else:
        rr = R.req("POST", "/workspaces/%s/subtitles/replace" % ws_id,
                   json={"find": "abc", "replace": "\\1", "scope": "selection",
                         "ids": [s7["id"]], "base_rev": rev7})
        R.expect("N7 字面量repl", rr)
        t7 = next((s.get("text") for s in ((rr.json() or {}).get("items") or [])
                   if s["id"] == s7["id"]), None)
        print("[N7] 字面量 repl=\\\\1 → text=%r（期望 'N7样本\\\\1'）" % t7)
        if t7 != "N7样本\\1":
            R.fails.append("N7 字面量 repl 被当作模板解释（text=%r）" % t7)
        rev7 = int((rr.json() or {}).get("rev") or rev7)
        rr = R.req("POST", "/workspaces/%s/subtitles/replace" % ws_id,
                   json={"find": ".", "replace": "\\g<nope>", "regex": True,
                         "scope": "selection", "ids": [s7["id"]], "base_rev": rev7})
        print("[N7] 非法正则模板 HTTP %d（期望 422）" % rr.status_code)
        if rr.status_code != 422:
            R.fails.append("N7 非法正则模板未返回 422（HTTP %d）" % rr.status_code)
        cur_items, cur_rev = _subs_now()
        R.req("POST", "/workspaces/%s/subtitles/batch" % ws_id,
              json={"ops": [{"op": "delete", "id": s7["id"]}], "base_rev": cur_rev})
    print()

    # --- B6：配额满时上传必须 429 且不落盘 -----------------------------
    if is_admin:
        b6_hit = False
        b6_filler = None
        b6_before = None
        for attempt in range(3):
            cfg0 = R.req("GET", "/admin/config").json()
            rev0 = int(cfg0["rev"])
            b6_before = int(cfg0["limits"]["user_max_active_jobs"])
            rr = R.req("PUT", "/admin/config",
                       json={"base_rev": rev0, "limits": {"user_max_active_jobs": 1}})
            if rr.status_code != 200:
                R.fails.append("B6 设置配额失败 HTTP %d" % rr.status_code)
                break
            # 填充任务：主工作区全量重生成（把配额占满）
            filler = R.req("POST", "/workspaces/%s/audio/generate" % ws_id,
                           json={"subtitle_ids": "all", "force": True})
            if filler.status_code != 202:
                print("[B6] 填充任务 HTTP %d（上一轮任务可能仍在跑），跳过本轮"
                      % filler.status_code)
                break
            b6_filler = filler.json()["job_id"]
            rw = R.req("POST", "/workspaces",
                       json={"name": "自测-B6配额", "visibility": "personal"})
            if rw.status_code != 201:
                R.fails.append("B6 创建工作区失败 HTTP %d" % rw.status_code)
                break
            ws_b = rw.json()["id"]
            with open(args.video, "rb") as f:
                ru = R.req("POST", "/workspaces/%s/video" % ws_b,
                           files={"file": (os.path.basename(args.video), f, "video/mp4")})
            if ru.status_code == 429:
                b6_hit = True
                code = (ru.json().get("error") or {}).get("code")
                print("[B6] 配额=1 时上传 HTTP %d code=%s（期望 429 RATE_LIMITED）"
                      % (ru.status_code, code))
                if code != "RATE_LIMITED":
                    R.fails.append("B6 配额拒绝错误码不是 RATE_LIMITED（%s）" % code)
                st_b = R.req("GET", "/workspaces/%s/state" % ws_b).json()
                media_b = st_b.get("media") or {}
                print("[B6] 拒绝后 status=%s media.filename=%s（期望无视频）"
                      % (st_b.get("status"), media_b.get("filename")))
                if media_b.get("filename") or st_b.get("status") == "processing":
                    R.fails.append("B6 配额拒绝后工作区仍出现媒体/处理中状态")
                if args.instance_dir:
                    src_dir = os.path.join(args.instance_dir, "data", "workspaces",
                                           ws_b, "source")
                    landed = os.listdir(src_dir) if os.path.isdir(src_dir) else []
                    print("[B6] 磁盘 source 目录文件=%s（期望 []）" % landed)
                    if landed:
                        R.fails.append("B6 配额拒绝后仍有文件落盘：%s" % landed)
                else:
                    print("[B6] 未给 --instance-dir，跳过磁盘核对")
                break
            print("[B6] 第%d次尝试：填充任务已完成，上传返回 HTTP %d（重试）"
                  % (attempt + 1, ru.status_code))
            R.poll_job(b6_filler, label="tts(B6填充)")
            b6_filler = None
        if not b6_hit:
            print("[B6] 未能在配额占满窗口内构造 429（任务完成过快），跳过")
            R.skipped.append("B6 配额不落盘（未能构造配额满窗口）")
        # 恢复配额并等待填充任务结束，避免影响后续用例
        cfg1 = R.req("GET", "/admin/config").json()
        rr = R.req("PUT", "/admin/config",
                   json={"base_rev": int(cfg1["rev"]),
                         "limits": {"user_max_active_jobs": b6_before or 3}})
        R.expect("B6 恢复配额", rr)
        if b6_filler:
            R.poll_job(b6_filler, label="tts(B6填充)")
    else:
        print("[B6] 当前用户不是管理员，跳过")
        R.skipped.append("B6 配额不落盘（非管理员）")
    print()

    # --- N3：替换视频上传失败时旧数据必须原样保留 -----------------------
    cur_items, cur_rev = _subs_now()
    n3_old = len(cur_items)
    n3_audio_sid = next((s["id"] for s in cur_items
                         if (s.get("audio") or {}).get("tts", {}).get("status") == "ready"), None)
    rr = R.req("POST", "/workspaces/%s/video?replace=true" % ws_id,
               files={"file": ("bad.mp4", b"this is not a video file", "video/mp4")})
    print("[N3] 坏文件替换上传 HTTP %d（期望 4xx 拒绝）" % rr.status_code)
    if not (400 <= rr.status_code < 500):
        R.fails.append("N3 坏文件未被拒绝（HTTP %d）" % rr.status_code)
    cur_items, _ = _subs_now()
    print("[N3] 拒绝后字幕数=%d（期望 %d）" % (len(cur_items), n3_old))
    if len(cur_items) != n3_old:
        R.fails.append("N3 上传失败后旧字幕被清空")
    if n3_audio_sid:
        ra = R.req("GET", "/workspaces/%s/subtitles/%s/audio?source=tts"
                   % (ws_id, n3_audio_sid))
        print("[N3] 拒绝后旧配音 HTTP %d（期望 200）" % ra.status_code)
        if ra.status_code != 200:
            R.fails.append("N3 上传失败后旧配音不可访问")
    rv = R.req("GET", "/workspaces/%s/video" % ws_id)
    print("[N3] 拒绝后旧视频 HTTP %d（期望 200/206）" % rv.status_code)
    if rv.status_code not in (200, 206):
        R.fails.append("N3 上传失败后旧视频不可访问")
    if args.instance_dir:
        src_dir = os.path.join(args.instance_dir, "data", "workspaces", ws_id, "source")
        leftover = [n for n in (os.listdir(src_dir) if os.path.isdir(src_dir) else [])
                    if n.startswith("video.new.")]
        print("[N3] source 目录临时文件残留=%s（期望 []）" % leftover)
        if leftover:
            R.fails.append("N3 上传失败后临时文件未清理：%s" % leftover)
    print()

    # --- B5：替换视频必须清空旧字幕/配音/历史 --------------------------
    cur_items, cur_rev = _subs_now()
    old_ids = [s["id"] for s in cur_items]
    old_hist = None
    for s in cur_items:
        for src in ("tts", "cv"):
            hs = ((s.get("audio") or {}).get(src) or {}).get("history") or []
            if hs:
                old_hist = (s["id"], src, hs[0]["id"])
                break
        if old_hist:
            break
    if not old_ids:
        print("[B5] 工作区没有字幕，跳过")
    else:
        with open(args.video, "rb") as f:
            r = R.req("POST", "/workspaces/%s/video?replace=true" % ws_id,
                      files={"file": (os.path.basename(args.video), f, "video/mp4")})
        R.expect("B5 upload replace", r, (202,))
        if r.status_code == 202:
            R.poll_job(r.json()["job_id"], label="media_process(替换)")
        after_items, _ = _subs_now()
        print("[B5] 替换后字幕数=%d（期望 0）" % len(after_items))
        if after_items:
            R.fails.append("B5 替换视频后字幕未清空")
        r = R.req("GET", "/workspaces/%s/subtitles/%s/audio?source=tts" % (ws_id, old_ids[0]))
        print("[B5] 旧字幕音频 HTTP %d（期望 404）" % r.status_code)
        if r.status_code != 404:
            R.fails.append("B5 替换视频后旧音频仍可访问（HTTP %d）" % r.status_code)
        if old_hist:
            r = R.req("GET", "/workspaces/%s/subtitles/%s/audio/history/%s"
                      % (ws_id, old_hist[0], old_hist[2]))
            print("[B5] 旧历史音频 HTTP %d（期望 404）" % r.status_code)
            if r.status_code != 404:
                R.fails.append("B5 替换视频后旧历史音频仍可访问（HTTP %d）" % r.status_code)
    print()

    # --- B3：CV 连续失败 → 熔断 → 已选 CV 改回 tts，且无卡 running -----
    if not args.fault_file or not b3["ws"] or not b3["ids"]:
        print("[B3] 未给 --fault-file（服务器无故障注入），跳过熔断用例")
        R.skipped.append("B3 熔断回退（需 --fault-file 故障注入）")
    else:
        ws2 = b3["ws"]
        before, _ = _subs_of(ws2)
        sel_before = [s["id"] for s in before
                      if (s.get("audio") or {}).get("selected_source") == "cv"]
        print("[B3] 故障注入前 已选 CV 句数=%d" % len(sel_before))
        with open(args.fault_file, "w") as f:
            f.write("fault\n")
        try:
            body_cv = {"mode": "cv", "subtitle_ids": b3["ids"], "force": True}
            if b3["voice"]:
                body_cv["voice_entry_id"] = b3["voice"]
            rr = R.req("POST", "/workspaces/%s/audio/generate" % ws2, json=body_cv)
            R.expect("B3 cv(故障段)", rr, (202,))
            if rr.status_code == 202:
                _poll_quiet(rr.json()["job_id"], timeout_s=600, label="cv(B3-故障)")
        finally:
            try:
                os.remove(args.fault_file)
            except OSError:
                pass
        after, _ = _subs_of(ws2)
        stuck = [s["id"] for s in after
                 if ((s.get("audio") or {}).get("cv") or {}).get("status") == "running"]
        sel_after = [s["id"] for s in after
                     if (s.get("audio") or {}).get("selected_source") == "cv"]
        print("[B3] 熔断后 卡 running=%d 仍选 CV=%d" % (len(stuck), len(sel_after)))
        if stuck:
            R.fails.append("B3 熔断后仍有句子卡在 running：%s" % stuck)
        if sel_after:
            R.fails.append("B3 熔断后仍有句子 selected_source=cv：%s" % sel_after)
        if sel_before and not sel_after:
            print("[B3] 已选 CV 的 %d 句全部改回 tts" % len(sel_before))
        elif not sel_before:
            R.skipped.append("B3 已选 CV 回退（故障前无 CV 选用句）")
        st_cv = R.req("GET", "/settings").json()
        cv = st_cv.get("cv") or {}
        print("[B3] /settings cv.available=%s reason=%s" % (
            cv.get("available"), cv.get("unavailable_reason")))
        if cv.get("available"):
            R.fails.append("B3 熔断后 /settings 仍报告 CV 可用")
        if "熔断" not in (cv.get("unavailable_reason") or ""):
            R.fails.append("B3 熔断后 unavailable_reason 未提示熔断")
        rr = R.req("POST", "/workspaces/%s/audio/generate" % ws2,
                   json={"mode": "cv", "subtitle_ids": b3["ids"][:1]})
        try:
            code = (rr.json().get("error") or {}).get("code")
        except Exception:
            code = None
        print("[B3] 熔断后再次请求 CV HTTP %d code=%s（期望 403 CV_UNAVAILABLE）"
              % (rr.status_code, code))
        if rr.status_code != 403 or code != "CV_UNAVAILABLE":
            R.fails.append("B3 熔断后 CV 请求未被拒绝")

        # --- CV 熔断复位：非管理员 403 → 管理员复位 → CV 恢复可用 -------
        admin_token = R.token
        viewer = "selftest-nonadmin"
        rr = R.req("POST", "/auth/login", json={"username": viewer})
        vtoken = (rr.json() or {}).get("token") if rr.status_code in (200, 201) else None
        if not vtoken:
            R.skipped.append("CV 熔断复位（非管理员 403）——无法登录第二个账号")
        else:
            R.token = vtoken
            try:
                rr2 = R.req("POST", "/admin/cv/circuit/reset",
                            json={"confirm_username": viewer})
                R.req("POST", "/auth/logout")   # 清理该账号的 token
            finally:
                R.token = admin_token
            code2 = (rr2.json().get("error") or {}).get("code") \
                if rr2.status_code != 200 else None
            print("[CV-RESET] 非管理员复位 HTTP %d code=%s（期望 403 ADMIN_REQUIRED）"
                  % (rr2.status_code, code2))
            if rr2.status_code != 403 or code2 != "ADMIN_REQUIRED":
                R.fails.append("CV 熔断复位未拒绝非管理员（HTTP %d code=%s）"
                               % (rr2.status_code, code2))
        rr = R.req("POST", "/admin/cv/circuit/reset",
                   json={"confirm_username": args.username})
        R.expect("CV-RESET admin", rr, (200,))
        b_reset = rr.json() if rr.status_code == 200 else {}
        print("[CV-RESET] 管理员复位 was_open=%s circuit_open=%s"
              % (b_reset.get("was_open"), b_reset.get("circuit_open")))
        if b_reset.get("circuit_open"):
            R.fails.append("CV 熔断复位后 circuit_open 仍为真")
        # N5：复位响应必须带 reset_at / reset_by
        print("[CV-RESET] reset_at=%s reset_by=%s" % (b_reset.get("reset_at"), b_reset.get("reset_by")))
        if not b_reset.get("reset_at") or b_reset.get("reset_by") != args.username:
            R.fails.append("N5 复位响应缺少 reset_at/reset_by")
        au = R.req("GET", "/admin/audit?limit=20").json()
        has_audit = any(i.get("action") == "CV_CIRCUIT_RESET"
                        for i in (au.get("items") or []))
        print("[CV-RESET] 审计含 CV_CIRCUIT_RESET=%s" % has_audit)
        if not has_audit:
            R.fails.append("CV 熔断复位未写审计 CV_CIRCUIT_RESET")
        st_cv = R.req("GET", "/settings").json()
        cv2 = st_cv.get("cv") or {}
        print("[CV-RESET] 复位后 /settings cv.available=%s reason=%s"
              % (cv2.get("available"), cv2.get("unavailable_reason")))
        if not cv2.get("available"):
            R.fails.append("CV 熔断复位后 /settings 仍报告 CV 不可用")
        # 复位后（故障文件已删）CV 必须能重新生成成功
        after2, _ = _subs_of(ws2)
        cand = next((s["id"] for s in after2 if s.get("cv_eligible")), None)
        if not cand:
            R.skipped.append("CV 熔断复位后重新生成（无可用 CV 的句子）")
        else:
            body2 = {"mode": "cv", "subtitle_ids": [cand], "force": True}
            if b3["voice"]:
                body2["voice_entry_id"] = b3["voice"]
            rr = R.req("POST", "/workspaces/%s/audio/generate" % ws2, json=body2)
            R.expect("CV-RESET 重新生成", rr, (202,))
            if rr.status_code == 202:
                _poll_quiet(rr.json()["job_id"], timeout_s=600, label="cv(复位后)")
            after3, _ = _subs_of(ws2)
            st3 = ((next((s for s in after3 if s["id"] == cand), {}) or {})
                   .get("audio") or {}).get("cv", {}).get("status")
            print("[CV-RESET] 复位后 CV 句级状态=%s（期望 ready）" % st3)
            if st3 != "ready":
                R.fails.append("CV 熔断复位后重新生成未成功（status=%s）" % st3)
    print()

    # --- M8：NOT_A23_VOICE 必须把 cv 槽按条目 is_a23 计入（独立干净工作区）---
    def _find_non_a23_cv():
        return next((v for v in R.req("GET", "/voices").json().get("items", [])
                     if (v.get("capabilities") or {}).get("cv") and not v.get("is_a23")), None)
    cv_non_a23 = _find_non_a23_cv()
    if not cv_non_a23 and is_admin:
        # 造一个非 a23 的 local_reference 条目（仅 CV 能力），供 M8 验证 cv 槽统计
        refwav8 = os.path.join(args.out_dir, "ref_8s.wav")
        if not os.path.isfile(refwav8):
            _sine_wav(refwav8, 8.0, 16000)
        with open(refwav8, "rb") as f:
            rr = R.req("POST", "/admin/voices",
                       data={"name": "selftest-m8-non-a23", "source_type": "local_reference",
                             "is_a23": "false"},
                       files={"file": ("ref_8s.wav", f, "audio/wav")})
        if rr.status_code in (201, 409):
            cv_non_a23 = _find_non_a23_cv()
    if not cv_non_a23:
        print("[M8] 无非 a23 的 CV 条目，跳过")
        R.skipped.append("M8 导出非a23统计（无非 a23 CV 条目）")
    else:
        rw = R.req("POST", "/workspaces",
                   json={"name": "自测-M8导出", "visibility": "personal"})
        R.expect("M8 create ws", rw, (201,))
        ws8 = rw.json()["id"] if rw.status_code == 201 else None
        if ws8:
            with open(args.video, "rb") as f:
                rr = R.req("POST", "/workspaces/%s/video" % ws8,
                           files={"file": (os.path.basename(args.video), f, "video/mp4")})
            if rr.status_code == 202:
                R.poll_job(rr.json()["job_id"], label="media(M8)")
            rr = R.req("POST", "/workspaces/%s/asr" % ws8, json={})
            if rr.status_code == 202:
                R.poll_job(rr.json()["job_id"], label="asr(M8)")
            rr = R.req("POST", "/workspaces/%s/audio/generate" % ws8,
                       json={"subtitle_ids": "all"})
            if rr.status_code == 202:
                R.poll_job(rr.json()["job_id"], label="tts(M8)")
            items8, _ = _subs_of(ws8)
            sid8 = items8[0]["id"] if items8 else None
            if sid8:
                rr = R.req("POST", "/workspaces/%s/audio/generate" % ws8,
                           json={"mode": "cv", "subtitle_ids": [sid8],
                                 "voice_entry_id": cv_non_a23["id"]})
                if rr.status_code == 202:
                    R.poll_job(rr.json()["job_id"], label="cv(M8)", timeout_s=600)
                _, rv8 = _subs_of(ws8)
                R.req("PUT", "/workspaces/%s/subtitles/%s/audio/select" % (ws8, sid8),
                      json={"source": "cv", "base_rev": rv8})
            items8, _ = _subs_of(ws8)
            cv_sel8 = [s for s in items8
                       if (s.get("audio") or {}).get("selected_source") == "cv"
                       and ((s.get("audio") or {}).get("cv") or {}).get("status") == "ready"]
            if not cv_sel8:
                R.skipped.append("rev3 导出信息提示（CV 未就绪）")
            else:
                # 修订3：取消 ack 门禁 → 无 ack 直接 202；NOT_A23_VOICE 移除；混用降信息
                rr = R.req("POST", "/workspaces/%s/export" % ws8, json={})
                info8 = (rr.json() or {}).get("warnings") or []
                codes8 = [w.get("code") for w in info8]
                print("[rev3] 无 ack export HTTP %d info=%s（期望 202、无 NOT_A23_VOICE）"
                      % (rr.status_code, codes8))
                if rr.status_code != 202:
                    R.fails.append("rev3 无 ack 导出未放行（HTTP %d）" % rr.status_code)
                if "NOT_A23_VOICE" in codes8:
                    R.fails.append("rev3 NOT_A23_VOICE 未移除")
                if rr.status_code == 202:
                    R.poll_job(rr.json()["job_id"], label="export(rev3)")
                # 修订3：配音音频重叠 → 422 AUDIO_OVERLAP 阻断
                items8b, rv8b = _subs_of(ws8)
                if len(items8b) > 1:
                    s0, s1 = items8b[0], items8b[1]
                    R.req("PATCH", "/workspaces/%s/subtitles/%s" % (ws8, s1["id"]),
                          json={"start_ms": s0["start_ms"] + 10,
                                "end_ms": s0["start_ms"] + 10 + (s1["end_ms"] - s1["start_ms"]),
                                "base_rev": rv8b})
                    rr = R.req("POST", "/workspaces/%s/export" % ws8, json={})
                    code8 = (rr.json().get("error") or {}).get("code")
                    print("[rev3] 配音重叠 export HTTP %d code=%s（期望 422 AUDIO_OVERLAP）"
                          % (rr.status_code, code8))
                    if rr.status_code != 422 or code8 != "AUDIO_OVERLAP":
                        R.fails.append("rev3 重叠未阻断（HTTP %d code=%s）" % (rr.status_code, code8))
                # shift 已作废 → 422 拒收
                rr = R.req("POST", "/workspaces/%s/export" % ws8,
                           json={"overflow_policy": "shift"})
                print("[shift] 传 shift export HTTP %d（期望 422 拒收）" % rr.status_code)
                if rr.status_code != 422:
                    R.fails.append("shift 未拒收（HTTP %d）" % rr.status_code)
    print()

    # --- 验收缺陷回归：H-10 / J-14 / K-12 / G-04 / G-10 / B-05 -----------
    # H-10：无配音导出 → NO_AUDIO 告警 + ack 后导出（不 422 AUDIO_SOURCE_MISSING）
    rw = R.req("POST", "/workspaces", json={"name": "自测-H10无配音", "visibility": "personal"})
    R.expect("H10 create ws", rw, (201,))
    ws_h = rw.json()["id"] if rw.status_code == 201 else None
    if ws_h:
        with open(args.video, "rb") as f:
            rr = R.req("POST", "/workspaces/%s/video" % ws_h,
                       files={"file": (os.path.basename(args.video), f, "video/mp4")})
        if rr.status_code == 202:
            R.poll_job(rr.json()["job_id"], label="media(H10)")
        rr = R.req("POST", "/workspaces/%s/asr" % ws_h, json={})
        if rr.status_code == 202:
            R.poll_job(rr.json()["job_id"], label="asr(H10)")
        rr = R.req("POST", "/workspaces/%s/export" % ws_h, json={})
        # 修订3：无配音 → 202 直接导出（NO_AUDIO 降信息提示，取消 ack 门禁）
        info_h = (rr.json() or {}).get("warnings") or []
        codes_h = [w.get("code") for w in info_h]
        print("[H-10] 无配音 export HTTP %d info=%s（期望 202 且含 NO_AUDIO、无 AUDIO_SOURCE_MISSING）"
              % (rr.status_code, codes_h))
        if rr.status_code != 202 or "NO_AUDIO" not in codes_h:
            R.fails.append("H-10 无配音导出未放行（HTTP %d codes=%s）" % (rr.status_code, codes_h))
        if rr.status_code == 202:
            R.poll_job(rr.json()["job_id"], label="export(H10)")
        # 部分句来源缺失仍 422 AUDIO_SOURCE_MISSING（E-10 不变）
        items_h, _ = _subs_of(ws_h)
        if items_h:
            rr = R.req("POST", "/workspaces/%s/audio/generate" % ws_h,
                       json={"subtitle_ids": [items_h[0]["id"]]})
            if rr.status_code == 202:
                R.poll_job(rr.json()["job_id"], label="tts(H10-部分)")
            rr = R.req("POST", "/workspaces/%s/export" % ws_h, json={})
            code_h2 = (rr.json().get("error") or {}).get("code")
            print("[H-10] 部分配音 export HTTP %d code=%s（期望 422 AUDIO_SOURCE_MISSING）"
                  % (rr.status_code, code_h2))
            if rr.status_code != 422 or code_h2 != "AUDIO_SOURCE_MISSING":
                R.fails.append("H-10 部分来源缺失未阻断（HTTP %d code=%s）" % (rr.status_code, code_h2))
    # G-04 + G-10：stale 旧配音可试听；改动句 cv 未生成 select cv → 422 CV_INELIGIBLE
    # （用 H-10 工作区：主工作区已被 B5 清空，此处仍有 ready 配音）
    g_ws = ws_h or ws_id
    cur_items, cur_rev = _subs_of(g_ws)
    g_sid = next((s["id"] for s in cur_items
                  if (s.get("audio") or {}).get("tts", {}).get("status") == "ready"), None)
    if g_sid:
        rr = R.req("PATCH", "/workspaces/%s/subtitles/%s" % (g_ws, g_sid),
                   json={"text": "G04改动文本啊啊", "base_rev": cur_rev})
        R.expect("G04 patch", rr)
        st_g = ((rr.json() or {}).get("item") or {}).get("audio", {}).get("tts", {}).get("status")
        ra = R.req("GET", "/workspaces/%s/subtitles/%s/audio?source=tts" % (g_ws, g_sid))
        print("[G-04] patch 后 status=%s 试听 HTTP %d（期望 stale / 200）" % (st_g, ra.status_code))
        if ra.status_code != 200:
            R.fails.append("G-04 stale 旧配音不可试听（HTTP %d）" % ra.status_code)
        _, rv_g = _subs_of(g_ws)
        rr = R.req("PUT", "/workspaces/%s/subtitles/%s/audio/select" % (g_ws, g_sid),
                   json={"source": "cv", "base_rev": rv_g})
        code_g = (rr.json().get("error") or {}).get("code")
        print("[G-10] 改动句 cv 未生成 select cv HTTP %d code=%s（期望 422 CV_INELIGIBLE）"
              % (rr.status_code, code_g))
        if rr.status_code != 422 or code_g != "CV_INELIGIBLE":
            R.fails.append("G-10 错误码次序不符（HTTP %d code=%s）" % (rr.status_code, code_g))
        # G-10 补充：eligible 但 cv 未生成 / tts 未 ready → 422 AUDIO_SOURCE_MISSING（规格统一口径）
        items_g, _ = _subs_of(g_ws)
        elig_g = next((s for s in items_g if s.get("cv_eligible")
                       and ((s.get("audio") or {}).get("cv") or {}).get("status") != "ready"), None)
        if elig_g:
            _, rv_g2 = _subs_of(g_ws)
            rr = R.req("PUT", "/workspaces/%s/subtitles/%s/audio/select" % (g_ws, elig_g["id"]),
                       json={"source": "cv", "base_rev": rv_g2})
            code_g2 = (rr.json().get("error") or {}).get("code")
            print("[G-10b] eligible 但 cv 未生成 select cv HTTP %d code=%s（期望 422 AUDIO_SOURCE_MISSING）"
                  % (rr.status_code, code_g2))
            if rr.status_code != 422 or code_g2 != "AUDIO_SOURCE_MISSING":
                R.fails.append("G-10b 未就绪错误码不符（HTTP %d code=%s）" % (rr.status_code, code_g2))
        none_g = next((s for s in items_g
                       if ((s.get("audio") or {}).get("tts") or {}).get("status") == "none"), None)
        if none_g:
            _, rv_g3 = _subs_of(g_ws)
            rr = R.req("PUT", "/workspaces/%s/subtitles/%s/audio/select" % (g_ws, none_g["id"]),
                       json={"source": "tts", "base_rev": rv_g3})
            code_g3 = (rr.json().get("error") or {}).get("code")
            print("[G-10c] tts 未 ready select tts HTTP %d code=%s（期望 422 AUDIO_SOURCE_MISSING）"
                  % (rr.status_code, code_g3))
            if rr.status_code != 422 or code_g3 != "AUDIO_SOURCE_MISSING":
                R.fails.append("G-10c tts 未就绪错误码不符（HTTP %d code=%s）" % (rr.status_code, code_g3))
    else:
        R.skipped.append("G-04/G-10（无 ready 配音句）")
    # K-12：被引用条目 ?hard=true → 409 VOICE_IN_USE（先在 H-10 工作区制造引用）
    if is_admin:
        vl_k = R.req("GET", "/admin/voices").json().get("items", [])
        vc_k = next((v for v in vl_k if v["name"] == "selftest-voice-C"
                     and not v.get("deleted_at")), None)
        if vc_k and ws_h:
            items_k, _ = _subs_of(ws_h)
            if len(items_k) > 1:
                rr = R.req("POST", "/workspaces/%s/audio/generate" % ws_h,
                           json={"subtitle_ids": [items_k[1]["id"]],
                                 "voice_entry_id": vc_k["id"], "force": True})
                if rr.status_code == 202:
                    R.poll_job(rr.json()["job_id"], label="tts(K12-引用)")
            rr = R.req("DELETE", "/admin/voices/%s?hard=true" % vc_k["id"],
                       json={"confirm_username": args.username})
            code_k = (rr.json().get("error") or {}).get("code")
            print("[K-12] 被引用 ?hard=true DELETE HTTP %d code=%s（期望 409 VOICE_IN_USE）"
                  % (rr.status_code, code_k))
            if rr.status_code != 409 or code_k != "VOICE_IN_USE":
                R.fails.append("K-12 ?hard=true 被忽略（HTTP %d code=%s）" % (rr.status_code, code_k))
        else:
            R.skipped.append("K-12 ?hard（无 voice-C 或无工作区）")
        # J-14：draft 无效 Key 自检必须 ok=False（不得误报 OK）
        rr = R.req("POST", "/admin/test",
                   json={"mode": "draft", "targets": ["tts"],
                         "draft_config": {"aliyun": {"api_key": "sk-invalid-draft-key-000"}}})
        R.expect("J14 draft test", rr, (200,))
        res_j = (rr.json() or {}).get("results") or []
        ok_j = res_j[0].get("ok") if res_j else None
        cat_j = res_j[0].get("category") if res_j else None
        print("[J-14] draft 无效 Key 自检 ok=%s category=%s（期望 ok=False）" % (ok_j, cat_j))
        if ok_j is not False:
            R.fails.append("J-14 draft 无效 Key 误报 ok=%s" % ok_j)
    # B-05：服务端用户名长度兜底（前端即时校验另在浏览器复验）
    for bad in ("x", "y" * 33):
        rr = R.req("POST", "/auth/login", json={"username": bad})
        if rr.status_code != 422:
            R.fails.append("B-05 服务端用户名长度兜底失效（len=%d HTTP %d）" % (len(bad), rr.status_code))
    print("[B-05] 服务端 1/33 字符登录均 422（前端即时校验见浏览器复验）")
    print()

    # --- 修订1：替换范围=搜索匹配（前端把匹配 ids 以 scope=selection 下发）---
    cur_items, cur_rev = _subs_now()
    mk = []
    for tx in ("搜索甲", "搜索乙", "无关丙"):
        rr = R.req("POST", "/workspaces/%s/subtitles/batch" % ws_id,
                   json={"ops": [{"op": "create", "start_ms": 0, "end_ms": 300, "text": tx}],
                         "base_rev": cur_rev})
        if rr.status_code == 200:
            cur_rev = int(rr.json()["rev"])
            mk.append(next(s["id"] for s in rr.json()["items"] if s.get("text") == tx))
    if len(mk) == 3:
        rr = R.req("POST", "/workspaces/%s/subtitles/replace" % ws_id,
                   json={"find": "搜索", "replace": "匹配", "scope": "selection",
                         "ids": mk[:2], "base_rev": cur_rev})
        R.expect("rev1 replace", rr)
        texts = {s["id"]: s.get("text") for s in (rr.json() or {}).get("items", [])}
        ok1 = texts.get(mk[0]) == "匹配甲" and texts.get(mk[1]) == "匹配乙" and texts.get(mk[2]) == "无关丙"
        print("[rev1] 范围=匹配ids 替换后 %s（期望仅前两条改）" % ok1)
        if not ok1:
            R.fails.append("rev1 搜索匹配范围替换越界")
        cur_items, cur_rev = _subs_now()
        R.req("POST", "/workspaces/%s/subtitles/batch" % ws_id,
              json={"ops": [{"op": "delete", "id": i} for i in mk], "base_rev": cur_rev})
    print()

    # --- 修订5：对齐音频时长（end=start+选用槽时长）+ 可撤销 + 重算 cv_state ---
    al_ws = ws_h or ws_id
    cur_items, cur_rev = _subs_of(al_ws)
    al = next((s for s in cur_items
               if (s.get("audio") or {}).get("tts", {}).get("status") == "ready"
               and (s.get("audio") or {}).get("tts", {}).get("duration_ms")), None)
    if al:
        slot = al["audio"]["tts"]
        new_end = al["start_ms"] + slot["duration_ms"]
        snap_al = _snap_op(al)
        rr = R.req("POST", "/workspaces/%s/subtitles/batch" % al_ws,
                   json={"ops": [{"op": "update", "id": al["id"], "end_ms": new_end}],
                         "base_rev": cur_rev})
        R.expect("rev5 align", rr)
        it_al = next((s for s in (rr.json() or {}).get("items", []) if s["id"] == al["id"]), {})
        rev_al = int((rr.json() or {}).get("rev") or 0)
        ok5 = it_al.get("end_ms") == new_end
        print("[rev5] 对齐后 end=%s（期望 %s）cv_eligible=%s" % (it_al.get("end_ms"), new_end, it_al.get("cv_eligible")))
        if not ok5:
            R.fails.append("rev5 对齐后时长≠音频时长")
        rr = R.req("POST", "/workspaces/%s/subtitles/batch" % al_ws,
                   json={"ops": [snap_al], "base_rev": rev_al})
        R.expect("rev5 undo", rr)
        it_un = next((s for s in (rr.json() or {}).get("items", []) if s["id"] == al["id"]), {})
        print("[rev5] 撤销后 end=%s（期望 %s）" % (it_un.get("end_ms"), al["end_ms"]))
        if it_un.get("end_ms") != al["end_ms"]:
            R.fails.append("rev5 对齐不可撤销")
    else:
        R.skipped.append("rev5 对齐（无 ready 配音）")
    print()

    # --- 修订4：用户自有 Key 优先级 / 掩码 / 清除回落 / 无效 Key 拒绝 ---
    me = R.req("GET", "/auth/me").json().get("user") or {}
    uid = me.get("id")
    rr = R.req("PUT", "/settings/apikey", json={"api_key": "sk-invalid-user-key-000"})
    code4 = (rr.json().get("error") or {}).get("code")
    print("[rev4] 无效用户 Key PUT HTTP %d code=%s（期望 422 KEY_INVALID，不保存）" % (rr.status_code, code4))
    if rr.status_code != 422:
        R.fails.append("rev4 无效用户 Key 未被拒绝（HTTP %d）" % rr.status_code)
    if args.instance_dir and uid:
        import json as _json
        uk_dir = os.path.join(args.instance_dir, "conf", "user_keys")
        os.makedirs(uk_dir, exist_ok=True)
        uk_path = os.path.join(uk_dir, "%s.json" % uid)
        with open(uk_path, "w", encoding="utf-8") as f:
            _json.dump({"api_key": "sk-dummy-user-key-for-priority-test"}, f)
        os.chmod(uk_path, 0o600)
        g = R.req("GET", "/settings/apikey").json()
        print("[rev4] 存入用户 Key 后 GET set=%s source=%s masked=%s（期望 True/user/非空掩码）"
              % (g.get("set"), g.get("source"), bool(g.get("masked"))))
        if not g.get("set") or g.get("source") != "user" or not g.get("masked"):
            R.fails.append("rev4 用户 Key 掩码/来源不符")
        if "sk-dummy" in _json.dumps(g):
            R.fails.append("rev4 接口回显了用户 Key 明文")
        # 优先级：用户 Key（无效）应被使用 → TTS job 认证失败（而非系统 Key 成功）。
        # 本地 mock 不校验 Key，故仅服务器（非 --skip-cv）做此断言。
        cur_items, cur_rev = _subs_of(ws_h or ws_id)
        tgt4 = cur_items[0]["id"] if cur_items else None
        if tgt4 and not args.skip_cv:
            rr = R.req("POST", "/workspaces/%s/audio/generate" % (ws_h or ws_id),
                       json={"subtitle_ids": [tgt4], "force": True})
            if rr.status_code == 202:
                R.poll_job(rr.json()["job_id"], label="tts(rev4-用户Key)")
                s4 = next((s for s in _subs_of(ws_h or ws_id)[0] if s["id"] == tgt4), {})
                st4 = ((s4.get("audio") or {}).get("tts") or {}).get("status")
                print("[rev4] 用户 Key 生效时句级 tts=%s（期望 failed=认证失败，证明优先用户 Key）" % st4)
                if st4 != "failed":
                    R.fails.append("rev4 用户 Key 未优先（句级=%s）" % st4)
        d = R.req("DELETE", "/settings/apikey").json()
        print("[rev4] 清除后 set=%s source=%s（期望 False/回落系统）" % (d.get("set"), d.get("source")))
        if d.get("set"):
            R.fails.append("rev4 清除未生效")
        if tgt4 and not args.skip_cv:
            rr = R.req("POST", "/workspaces/%s/audio/generate" % (ws_h or ws_id),
                       json={"subtitle_ids": [tgt4], "force": True})
            if rr.status_code == 202:
                R.poll_job(rr.json()["job_id"], label="tts(rev4-回落)")
                s4b = next((s for s in _subs_of(ws_h or ws_id)[0] if s["id"] == tgt4), {})
                st4b = ((s4b.get("audio") or {}).get("tts") or {}).get("status")
                print("[rev4] 清除后句级 tts=%s（期望 ready=回落系统 Key）" % st4b)
                if st4b != "ready":
                    R.fails.append("rev4 清除后未回落系统 Key（句级=%s）" % st4b)
    else:
        R.skipped.append("rev4 用户 Key 优先级（无 instance-dir/uid）")
    print()

    # --- 评审修复回归：H-2 审计无 Key 子串 / H-3 损坏不静默回落 / M-3 mtoken / CR-LF ---
    st_set = R.req("GET", "/settings").json()
    uak = st_set.get("user_api_key")
    ok_uak = isinstance(uak, dict) and {"set", "source", "masked"} <= set(uak.keys())
    print("[settings] 内嵌 user_api_key=%s（期望含 set/source/masked）" % ok_uak)
    if not ok_uak:
        R.fails.append("GET /settings 缺 user_api_key 字段")
    rr = R.req("PUT", "/settings/apikey", json={"api_key": "sk-crlf\r\nprobe"})
    print("[CR-LF] 含换行 Key PUT HTTP %d（期望 422）" % rr.status_code)
    if rr.status_code != 422:
        R.fails.append("CR-LF Key 未被拒绝（HTTP %d）" % rr.status_code)
    rr = R.req("POST", "/auth/media-token", json={})
    exp_in = (rr.json() or {}).get("expires_in")
    print("[M-3] media-token expires_in=%s（期望 ≥3600）" % exp_in)
    if not exp_in or exp_in < 3600:
        R.fails.append("M-3 mtoken 有效期过短（%s）" % exp_in)
    if args.instance_dir and uid:
        import json as _json
        uk_path = os.path.join(args.instance_dir, "conf", "user_keys", "%s.json" % uid)
        os.makedirs(os.path.dirname(uk_path), exist_ok=True)
        # H-3：损坏文件 → 明确 422，不静默回落系统 Key
        with open(uk_path, "w", encoding="utf-8") as f:
            f.write("{corrupt-json")
        rr = R.req("GET", "/settings/apikey")
        code_h3 = (rr.json().get("error") or {}).get("code")
        print("[H-3] 损坏用户 Key GET HTTP %d code=%s（期望 422 USER_KEY_INVALID）" % (rr.status_code, code_h3))
        if rr.status_code != 422 or code_h3 != "USER_KEY_INVALID":
            R.fails.append("H-3 损坏用户 Key 静默回落（HTTP %d code=%s）" % (rr.status_code, code_h3))
        # H-3 worker 路径：损坏窗口内生成 → job 终态 failed + 句级 failed（不卡 running）
        cur_h, _ = _subs_of(ws_h or ws_id)
        tgt_h = cur_h[0]["id"] if cur_h else None
        if tgt_h:
            rr = R.req("POST", "/workspaces/%s/audio/generate" % (ws_h or ws_id),
                       json={"subtitle_ids": [tgt_h], "force": True})
            st_job = None
            if rr.status_code == 202:
                jid_h = rr.json()["job_id"]
                for _ in range(60):
                    d_h = R.req("GET", "/jobs/%s" % jid_h).json()
                    if d_h.get("status") in ("succeeded", "failed", "cancelled"):
                        st_job = d_h.get("status"); break
                    time.sleep(0.5)
            s_h = next((s for s in _subs_of(ws_h or ws_id)[0] if s["id"] == tgt_h), {})
            st_sent = ((s_h.get("audio") or {}).get("tts") or {}).get("status")
            print("[H-3w] 损坏窗口 job=%s 句级=%s（期望 failed / failed，非 running）" % (st_job, st_sent))
            if st_job != "failed" or st_sent == "running":
                R.fails.append("H-3 worker 损坏窗口卡 running（job=%s 句级=%s）" % (st_job, st_sent))
        os.remove(uk_path)
        # 清除后恢复：生成应 succeeded（回落系统 Key）
        if tgt_h:
            rr = R.req("POST", "/workspaces/%s/audio/generate" % (ws_h or ws_id),
                       json={"subtitle_ids": [tgt_h], "force": True})
            if rr.status_code == 202:
                j_h2 = R.poll_job(rr.json()["job_id"], label="tts(H3-恢复)")
                print("[H-3w] 清除后 job=%s（期望 succeeded）" % (j_h2 or {}).get("status"))
                if (j_h2 or {}).get("status") != "succeeded":
                    R.fails.append("H-3 清除后未恢复")
        # H-2：写入 dummy Key 后 DELETE，审计 detail 不得含 Key 子串
        dummy = "sk-dummy-h2-probe-key-xyzw"
        with open(uk_path, "w", encoding="utf-8") as f:
            _json.dump({"api_key": dummy}, f)
        rr = R.req("DELETE", "/settings/apikey")
        R.expect("H2 delete", rr, (200,))
        au = R.req("GET", "/admin/audit?limit=5").json()
        hit = [i for i in au.get("items", []) if i.get("action") == "USER_KEY_DELETE"]
        blob = _json.dumps(hit, ensure_ascii=False)
        leak = (dummy in blob) or (dummy[-4:] in blob) or (dummy[:3] in blob and "sk-" in blob and "****(len" not in blob)
        print("[H-2] USER_KEY_DELETE 审计含 Key 子串=%s（期望 False）" % leak)
        if leak:
            R.fails.append("H-2 审计落 Key 子串")
    else:
        R.skipped.append("H-2/H-3（无 instance-dir/uid）")
    print()

    # --- L11：非白名单 base_url 必须启动失败 ---------------------------
    if args.source_dir and args.python:
        import shutil
        import subprocess
        import tempfile
        tmpd = tempfile.mkdtemp(prefix="dwmv_l11_")
        try:
            conf = os.path.join(tmpd, "conf")
            os.makedirs(conf, exist_ok=True)
            with open(os.path.join(conf, "app.toml"), "w", encoding="utf-8") as f:
                f.write('[aliyun]\nbase_url = "https://not-whitelisted.example.com"\n')
            env = dict(os.environ)
            env["DWMV_INSTANCE_DIR"] = tmpd
            env.pop("DWMV_ALIYUN_BASE_URL", None)
            env["PYTHONPATH"] = args.source_dir + os.pathsep + env.get("PYTHONPATH", "")
            # 子进程 stderr 默认按本地区编码输出，中文报错会乱码 → 强制 UTF-8
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            p = subprocess.run(
                [args.python, "-c",
                 "from backend.app import config; config.CONFIG.get()"],
                cwd=args.source_dir, env=env, capture_output=True, timeout=180)
            txt = ((p.stdout or b"") + (p.stderr or b"")).decode("utf-8", "replace")
            print("[L11] 退出码=%d 命中白名单报错=%s" % (p.returncode, "白名单" in txt))
            if p.returncode == 0:
                R.fails.append("L11 非白名单 base_url 未导致启动失败")
            elif "白名单" not in txt:
                R.fails.append("L11 启动失败但未提示白名单：%s" % txt[-200:])
        finally:
            shutil.rmtree(tmpd, ignore_errors=True)
    else:
        print("[L11] 未给 --source-dir/--python，跳过")
        R.skipped.append("L11 白名单启动失败（需 --source-dir/--python）")
    print()

    # 11) 清理：删除自测工作区（保留导出产物供检查）---------------------
    print("=" * 70)
    if R.skipped:
        print("本轮跳过（未验证）项：")
        for s in R.skipped:
            print("  - %s" % s)
    if R.fails:
        print("自测存在失败项：")
        for f in R.fails:
            print("  - %s" % f)
        return 1
    print("自测全部通过。导出产物目录：%s" % args.out_dir)
    print("工作区 id=%s（未删除，可在界面查看）" % ws_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
