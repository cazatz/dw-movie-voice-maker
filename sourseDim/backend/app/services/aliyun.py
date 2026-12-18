# -*- coding: utf-8 -*-
"""阿里云百炼（DashScope）原生端点客户端。

硬约束：
  * 只拼 `[aliyun].base_url` 后的原生路径；不调用 compatible-mode。
  * ASR `parameters.format` 必填。
  * filetrans 用 `oss://{key}`（不带 bucket 前缀）+ `X-DashScope-OssResourceResolve: enable`，必须轮询。
  * TTS 一律 `X-DashScope-SSE: enable` + `input.format = "pcm"`，拼接**全部**事件的 `output.audio.data`。
  * 模型类错误（401/403/404/音色未注册）重试次数为 0。
  * 任何日志/异常都不含 API Key。
"""
from __future__ import annotations

import asyncio
import base64
import contextvars
import json
import uuid

import httpx
import numpy as np

from .. import config
from ..util import redact

ASR_FLASH_PATH = "/api/v1/services/aigc/multimodal-generation/generation"
ASR_FILETRANS_PATH = "/api/v1/services/audio/asr/transcription"
TASKS_PATH = "/api/v1/tasks/"
UPLOADS_PATH = "/api/v1/uploads"
TTS_PATH = "/api/v1/services/audio/tts/SpeechSynthesizer"
CUSTOMIZATION_PATH = "/api/v1/services/audio/tts/customization"

MODEL_HINT = "请到「管理后台 → 模型配置」修改模型名称后重试。"


class UpstreamError(Exception):
    def __init__(self, code, message, http_status=None, upstream_code=None,
                 upstream_message=None, model=None, target=None, category=None,
                 reachable=True, hint=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.upstream_code = upstream_code
        self.upstream_message = redact(upstream_message)
        self.model = model
        self.target = target
        self.category = category
        self.reachable = reachable
        self.hint = hint

    def details(self):
        d = {"model": self.model, "target": self.target,
             "http_status": self.http_status, "upstream_code": self.upstream_code,
             "admin_path": "/admin"}
        return {k: v for k, v in d.items() if v is not None}


# ---------------------------------------------------------------------------
# 分类
# ---------------------------------------------------------------------------


def classify(status, body, model=None, target=None):
    """返回 (category, error_code, hint)。"""
    code = None
    message = ""
    if isinstance(body, dict):
        code = body.get("code") or (body.get("error") or {}).get("code")
        message = str(body.get("message") or (body.get("error") or {}).get("message") or "")
    elif isinstance(body, str):
        message = body[:300]

    low = message.lower()
    if status == 401:
        return ("KEY_INVALID", "UPSTREAM_AUTH_FAILED",
                "API Key 无效或与该区域不匹配（实测国内站 Key 在国际站一律 401）。"
                "请确认 [aliyun].base_url 与 Key 所属区域一致。")
    if status == 403:
        if "api-key restrictions" in low or "access denied by api-key" in low:
            return ("KEY_SCOPE", "UPSTREAM_MODEL_FORBIDDEN",
                    "当前 API Key 的「访问模型范围」不含该模型。请到百炼控制台 → API Key 页面"
                    "把权限改为「全部」，或在管理后台更换 Key。")
        if "unpurchased" in low:
            return ("SERVICE_NOT_OPENED", "UPSTREAM_MODEL_FORBIDDEN",
                    "账号未开通百炼服务或未完成实名认证。")
        return ("MODEL_NOT_ENABLED", "UPSTREAM_MODEL_FORBIDDEN",
                "模型 %s 需申请开通、免费额度已耗尽或已下线。请到百炼「模型广场」申请，"
                "或在管理后台改用其他模型名。" % model)
    if status == 404:
        return ("MODEL_NOT_FOUND", "UPSTREAM_MODEL_UNAVAILABLE",
                "模型 %s 不存在或已下线。%s" % (model, MODEL_HINT))
    if status == 429:
        return ("QUOTA", "UPSTREAM_QUOTA_EXHAUSTED",
                "触发限流或额度不足。请稍后重试，或检查账号余额与免费额度。")
    if status == 400:
        if "engine error [411]" in low or "tts speak operation failed" in low:
            return ("VOICE_NOT_REGISTERED", "UPSTREAM_VOICE_NOT_REGISTERED",
                    "音色未在配音模型 %s 下注册。请到「管理后台 → 模型配置」确认「TTS 音色」"
                    "与「音色类型」；复刻音色必须与 tts.model 是同一个 target_model。"
                    "系统不会自动改用其他音色。" % model)
        if "model not exist" in low or "invalidparameter" in low.replace(" ", ""):
            return ("MODEL_NOT_FOUND", "UPSTREAM_MODEL_UNAVAILABLE",
                    "模型 %s 不存在或已下线。%s" % (model, MODEL_HINT))
        if "format is empty" in low or "unsupported_format" in low:
            return ("BAD_REQUEST", "UPSTREAM_ERROR", "请求缺少 parameters.format。")
        return ("BAD_REQUEST", "UPSTREAM_ERROR", "请求被上游拒绝：%s" % redact(message)[:200])
    if status and status >= 500:
        return ("NETWORK", "UPSTREAM_ERROR", "上游服务异常（HTTP %s），请稍后重试。" % status)
    return ("BAD_REQUEST", "UPSTREAM_ERROR", "上游返回未知错误：%s" % redact(message)[:200])


def make_error(status, body, model=None, target=None):
    cat, code, hint = classify(status, body, model, target)
    return UpstreamError(
        code=code,
        message=hint,
        http_status=status,
        upstream_code=(body.get("code") if isinstance(body, dict) else None),
        upstream_message=(body.get("message") if isinstance(body, dict) else str(body)[:200]),
        model=model, target=target, category=cat, hint=hint)


RETRYABLE_STATUS = (500, 502, 503, 504)  # M7：429 配额耗尽不自动重试


# ---------------------------------------------------------------------------
# 基础调用
# ---------------------------------------------------------------------------


def _cfg():
    # 修订4：优先使用调用方注入的 cfg（含用户自有 Key），否则读全局生效配置
    c = _CFG_CTX.get()
    if c is not None:
        return c
    return config.CONFIG.get()


_CFG_CTX = contextvars.ContextVar("aliyun_cfg", default=None)


class use_cfg(object):
    """上下文管理器：在本协程/任务内让 aliyun 使用指定 cfg（含用户 Key）。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self._tok = None

    def __enter__(self):
        self._tok = _CFG_CTX.set(self.cfg)
        return self.cfg

    def __exit__(self, *exc):
        _CFG_CTX.reset(self._tok)
        return False


def _headers(extra=None, cfg=None):
    # J-14：显式传 cfg 时用传入配置（draft 自检的 Key），否则读全局生效配置
    cfg = cfg if cfg is not None else _cfg()
    key = cfg.get("_api_key")
    if not key:
        raise UpstreamError("UPSTREAM_AUTH_FAILED",
                            "未配置 API Key，语音识别与配音不可用。请到「管理后台 → API Key」配置。",
                            model=None, target=None, category="CONFIG_INVALID",
                            hint="未配置 API Key。")
    h = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    if extra:
        h.update(extra)
    return h


def _base(cfg=None):
    cfg = cfg if cfg is not None else _cfg()
    return cfg["aliyun"]["base_url"].rstrip("/")


async def _post(client, path, body, model, target, extra_headers=None, timeout=None):
    url = _base() + path
    resp = await client.post(url, json=body, headers=_headers(extra_headers),
                             timeout=timeout or _cfg()["asr"]["read_timeout_s"])
    return resp


async def call_with_retry(client, path, body, model, target, extra_headers=None,
                          timeout=None, max_retries=None, raw=False):
    """返回 httpx.Response（2xx）。可重试错误按指数退避 2s/4s/8s。"""
    cfg = _cfg()
    if max_retries is None:
        max_retries = int(cfg["asr"]["max_retries"])
    delay = 2.0
    last_exc = None
    for attempt in range(max_retries + 1):
        try:
            resp = await _post(client, path, body, model, target, extra_headers, timeout)
        except (httpx.ConnectError, httpx.ReadTimeout, httpx.WriteTimeout, httpx.ConnectTimeout) as e:
            last_exc = e
            if attempt >= max_retries:
                raise UpstreamError(
                    "UPSTREAM_ERROR",
                    "无法连接 %s（%s）。请检查基址是否为官方地址、服务器出网是否正常。"
                    % (_base(), type(e).__name__),
                    model=model, target=target, category="NETWORK", reachable=False,
                    hint="网络不可达。")
            await asyncio.sleep(delay)
            delay *= 2
            continue
        if resp.status_code in RETRYABLE_STATUS and attempt < max_retries:
            await asyncio.sleep(delay)
            delay *= 2
            continue
        if resp.status_code >= 400:
            try:
                body_json = resp.json()
            except Exception:
                body_json = resp.text[:300]
            raise make_error(resp.status_code, body_json, model, target)
        return resp
    raise UpstreamError("UPSTREAM_ERROR", "重试次数耗尽：%s" % (last_exc,),
                        model=model, target=target, category="NETWORK", reachable=False)


# ---------------------------------------------------------------------------
# ASR —— 短音频（同步，Base64）
# ---------------------------------------------------------------------------


def _extract_sentences(payload):
    out = payload.get("output") or {}
    s = out.get("sentence")
    if s is None:
        s = out.get("sentences")
    if s is None:
        return []
    if isinstance(s, dict):
        return [s]
    if isinstance(s, list):
        return [x for x in s if isinstance(x, dict)]
    return []


def _norm_words(sentence, offset_ms=0):
    words = []
    for w in (sentence.get("words") or []):
        if not isinstance(w, dict):
            continue
        if w.get("fixed") is False:
            continue
        text = w.get("text") or w.get("word") or ""
        begin = w.get("begin_time")
        end = w.get("end_time")
        if begin is None or end is None:
            continue
        words.append({
            "text": str(text),
            "punctuation": str(w.get("punctuation") or ""),
            "start_ms": int(begin) + int(offset_ms),
            "end_ms": int(end) + int(offset_ms),
        })
    return words


async def asr_flash(client, wav_path, model=None, language_hint=None, vocabulary=None):
    cfg = _cfg()
    model = model or cfg["asr"]["model_short"]
    with open(wav_path, "rb") as f:
        blob = f.read()
    data_uri = "data:audio/wav;base64," + base64.b64encode(blob).decode("ascii")
    params = {"format": "wav", "sample_rate": "16000"}
    if language_hint:
        params["language_hints"] = [language_hint]
    if vocabulary:
        params["vocabulary"] = {str(v["text"]): int(v["weight"]) for v in vocabulary}
    body = {
        "model": model,
        "input": {"messages": [{"role": "user", "content": [
            {"type": "input_audio", "input_audio": {"data": data_uri}}]}]},
        "parameters": params,
    }
    resp = await call_with_retry(client, ASR_FLASH_PATH, body, model, "asr_short")
    payload = resp.json()
    sentences = []
    for s in _extract_sentences(payload):
        words = _norm_words(s)
        if not words:
            continue
        sentences.append({"text": str(s.get("text") or ""), "words": words})
    if not sentences:
        txt = (payload.get("output") or {}).get("text") or ""
        if txt:
            sentences.append({"text": str(txt), "words": []})
    return sentences


# ---------------------------------------------------------------------------
# ASR —— 长音频（filetrans，OSS 异步）
# ---------------------------------------------------------------------------


async def get_upload_policy(client, model):
    url = _base() + UPLOADS_PATH
    resp = await client.get(url, params={"action": "getPolicy", "model": model},
                            headers=_headers(), timeout=60)
    if resp.status_code >= 400:
        try:
            body = resp.json()
        except Exception:
            body = resp.text[:300]
        raise make_error(resp.status_code, body, model, "asr_long")
    return (resp.json() or {}).get("data") or {}


async def oss_upload(client, policy, filename, blob):
    """multipart 上传到 OSS。upload_host 必须来自响应，不得硬编码。"""
    host = policy.get("upload_host")
    if not host:
        raise UpstreamError("UPSTREAM_ERROR", "上传凭证缺少 upload_host",
                            model=None, target="asr_long", category="BAD_REQUEST")
    key_path = "%s/%s" % (policy.get("upload_dir", "").rstrip("/"), filename)
    fields = {
        "key": key_path,
        "policy": policy.get("policy"),
        "OSSAccessKeyId": policy.get("oss_access_key_id"),
        "signature": policy.get("signature"),
        "x-oss-object-acl": "private",
        "x-oss-forbid-overwrite": "true",
        "success_action_status": "200",
    }
    files = {"file": (filename, blob, "audio/wav")}
    resp = await client.post(host, data=fields, files=files, timeout=600)
    if resp.status_code >= 300:
        raise UpstreamError("UPSTREAM_ERROR",
                            "OSS 上传失败（HTTP %s）" % resp.status_code,
                            http_status=resp.status_code, target="asr_long",
                            category="NETWORK", upstream_message=resp.text[:200])
    return key_path


async def asr_filetrans(client, wav_path, model=None, progress_cb=None):
    cfg = _cfg()
    model = model or cfg["asr"]["model_long"]
    filename = "asr_%s.wav" % uuid.uuid4().hex[:12]
    with open(wav_path, "rb") as f:
        blob = f.read()
    policy = await get_upload_policy(client, model)
    key_path = await oss_upload(client, policy, filename, blob)

    body = {"model": model, "input": {"file_urls": ["oss://%s" % key_path]},
            "parameters": {}}
    resp = await call_with_retry(
        client, ASR_FILETRANS_PATH, body, model, "asr_long",
        extra_headers={"X-DashScope-Async": "enable",
                       "X-DashScope-OssResourceResolve": "enable"},
        timeout=120)
    task_id = ((resp.json() or {}).get("output") or {}).get("task_id")
    if not task_id:
        raise UpstreamError("UPSTREAM_ERROR", "filetrans 未返回 task_id",
                            model=model, target="asr_long", category="BAD_REQUEST")

    poll_s = float(cfg["asr"].get("poll_interval_s") or 3)
    timeout_s = float(cfg["asr"].get("poll_timeout_s") or 3600)
    waited = 0.0
    while waited < timeout_s:
        await asyncio.sleep(poll_s)
        waited += poll_s
        r = await client.get(_base() + TASKS_PATH + task_id, headers=_headers(), timeout=60)
        if r.status_code >= 400:
            try:
                b = r.json()
            except Exception:
                b = r.text[:300]
            raise make_error(r.status_code, b, model, "asr_long")
        d = r.json() or {}
        o = d.get("output") or {}
        st = o.get("task_status")
        if progress_cb:
            progress_cb(st)
        if st == "SUCCEEDED":
            tu = o.get("transcription_url")
            if not tu:
                raise UpstreamError("UPSTREAM_ERROR", "filetrans 成功但缺少 transcription_url",
                                    model=model, target="asr_long", category="BAD_REQUEST")
            tr = await client.get(tu, timeout=180)
            tr.raise_for_status()
            return _parse_filetrans(tr.json())
        if st == "FAILED":
            raise UpstreamError(
                "UPSTREAM_ERROR",
                "长音频转写任务失败：%s" % redact(str(o.get("message") or ""))[:200],
                model=model, target="asr_long", category="BAD_REQUEST",
                upstream_code=o.get("code"), upstream_message=o.get("message"))
    raise UpstreamError("UPSTREAM_ERROR", "长音频转写轮询超时", model=model,
                        target="asr_long", category="NETWORK")


def _parse_filetrans(payload):
    sentences = []
    for tr in (payload.get("transcripts") or []):
        for s in (tr.get("sentences") or []):
            words = _norm_words(s)
            if not words:
                continue
            sentences.append({"text": str(s.get("text") or ""), "words": words})
    return sentences


# ---------------------------------------------------------------------------
# TTS
# ---------------------------------------------------------------------------


async def tts_synthesize(client, text, voice=None, rate=1.0, model=None):
    """返回 (float32 单声道数组, sample_rate)。"""
    cfg = _cfg()
    model = model or cfg["tts"]["model"]
    voice = voice or cfg["tts"]["voice"]
    sr = int(cfg["tts"].get("sample_rate") or 22050)
    body = {
        "model": model,
        "input": {
            "text": text,
            "voice": voice,
            "format": "pcm",
            "sample_rate": sr,
            "rate": float(rate),
            "volume": int(cfg["tts"].get("volume") or 50),
        },
    }
    url = _base() + TTS_PATH
    headers = _headers({"X-DashScope-SSE": "enable"})
    timeout = float(cfg["tts"].get("timeout_s") or 30)
    max_retries = int(cfg["tts"].get("max_retries") or 3)
    delay = 2.0
    for attempt in range(max_retries + 1):
        try:
            async with client.stream("POST", url, json=body, headers=headers, timeout=timeout) as resp:
                if resp.status_code >= 400:
                    raw = (await resp.aread()).decode("utf-8", "replace")
                    try:
                        b = json.loads(raw)
                    except Exception:
                        b = raw[:300]
                    if resp.status_code in RETRYABLE_STATUS and attempt < max_retries:
                        await asyncio.sleep(delay)
                        delay *= 2
                        continue
                    raise make_error(resp.status_code, b, model, "tts")
                chunks = []
                async for line in resp.aiter_lines():
                    line = line.strip()
                    if line.startswith("data:"):
                        line = line[5:].strip()
                    if not line or line == "[DONE]":
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    a = (ev.get("output") or {}).get("audio") or {}
                    d = a.get("data") if isinstance(a, dict) else None
                    if d:
                        chunks.append(base64.b64decode(d))
                pcm = b"".join(chunks)
                if not pcm:
                    raise UpstreamError("UPSTREAM_ERROR", "TTS 未返回音频数据",
                                        model=model, target="tts", category="BAD_REQUEST")
                arr = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
                return arr, sr
        except (httpx.ConnectError, httpx.ReadTimeout, httpx.WriteTimeout, httpx.ConnectTimeout) as e:
            if attempt >= max_retries:
                raise UpstreamError("UPSTREAM_ERROR",
                                    "无法连接 TTS 端点（%s）" % type(e).__name__,
                                    model=model, target="tts", category="NETWORK",
                                    reachable=False)
            await asyncio.sleep(delay)
            delay *= 2
    raise UpstreamError("UPSTREAM_ERROR", "TTS 重试次数耗尽", model=model, target="tts")


# ---------------------------------------------------------------------------
# 管理后台连通性自检
# ---------------------------------------------------------------------------


def _silent_wav_1s():
    import io
    import wave
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 16000)
    return buf.getvalue()


async def admin_test_target(client, target, cfg=None):
    """返回契约 §10.13 的 result 对象。"""
    import time as _t
    cfg = cfg or _cfg()
    t0 = _t.time()
    model = None
    voice = None
    try:
        if target == "asr_short":
            model = cfg["asr"]["model_short"]
            data_uri = "data:audio/wav;base64," + base64.b64encode(_silent_wav_1s()).decode()
            body = {"model": model,
                    "input": {"messages": [{"role": "user", "content": [
                        {"type": "input_audio", "input_audio": {"data": data_uri}}]}]},
                    "parameters": {"format": "wav", "sample_rate": "16000"}}
            resp = await client.post(_base(cfg) + ASR_FLASH_PATH, json=body,
                                     headers=_headers(cfg=cfg), timeout=30)
        elif target == "asr_long":
            model = cfg["asr"]["model_long"]
            resp = await client.get(_base(cfg) + UPLOADS_PATH,
                                    params={"action": "getPolicy", "model": model},
                                    headers=_headers(cfg=cfg), timeout=30)
        elif target == "tts":
            model = cfg["tts"]["model"]
            # 用默认音色条目的 voice_id（管理员改默认条目后自检对象一致）
            from .. import voices
            dflt = voices.default_entry()
            voice = (dflt["voice_id"] if dflt and dflt["voice_id"]
                     else cfg["tts"]["voice"])
            body = {"model": model,
                    "input": {"text": "测试", "voice": voice, "format": "pcm",
                              "sample_rate": int(cfg["tts"].get("sample_rate") or 22050)}}
            resp = await client.post(_base(cfg) + TTS_PATH, json=body,
                                     headers=_headers({"X-DashScope-SSE": "enable"}, cfg=cfg),
                                     timeout=30)
        elif target in ("voice_enrollment", "voice_query"):
            model = "voice-enrollment"
            if target == "voice_query":
                voice = cfg["tts"]["voice"]
                inp = {"action": "query_voice", "voice_id": voice}
            else:
                inp = {"action": "list_voice"}
            body = {"model": model, "input": inp}
            resp = await client.post(_base(cfg) + CUSTOMIZATION_PATH, json=body,
                                     headers=_headers(cfg=cfg), timeout=30)
        else:
            return {"target": target, "model": None, "ok": False, "reachable": False,
                    "http_status": None, "upstream_code": None, "upstream_message": None,
                    "elapsed_ms": 0, "category": "CONFIG_INVALID",
                    "hint": "未知 target：%s" % target}
    except (httpx.ConnectError, httpx.ReadTimeout, httpx.ConnectTimeout, httpx.HTTPError) as e:
        return {"target": target, "model": model, "voice": voice, "ok": False,
                "reachable": False, "http_status": None, "upstream_code": None,
                "upstream_message": None, "elapsed_ms": int((_t.time() - t0) * 1000),
                "category": "NETWORK",
                "hint": "无法连接 base_url（%s）。请检查基址是否为官方地址、服务器出网是否正常。"
                        % type(e).__name__}

    elapsed = int((_t.time() - t0) * 1000)
    status = resp.status_code
    try:
        body = resp.json()
    except Exception:
        body = resp.text[:300]
    if status == 200:
        ok = True
        if target == "asr_short":
            # 探测音频为空壳，模型层可能返回 400 语义错误；200 视为完全可用
            ok = True
        if target == "voice_query":
            o = (body or {}).get("output") or {}
            vstatus = o.get("status") or (o.get("voice") or {}).get("status")
            return {"target": target, "model": model, "voice": voice, "ok": vstatus == "OK",
                    "reachable": True, "http_status": status, "upstream_code": None,
                    "upstream_message": None, "voice_status": vstatus,
                    "elapsed_ms": elapsed,
                    "category": "OK" if vstatus == "OK" else "VOICE_KIND_MISMATCH",
                    "hint": ("复刻音色已就绪（状态 OK）。" if vstatus == "OK" else
                             "voice_kind 标为 cloned，但该 voice_id 查不到或未就绪。"
                             "请改为正确的 voice_id，或把 voice_kind 改为 preset（界面将逐句明示非 a23）。")}
        return {"target": target, "model": model, "voice": voice, "ok": ok,
                "reachable": True, "http_status": status, "upstream_code": None,
                "upstream_message": None, "elapsed_ms": elapsed, "category": "OK",
                "hint": "模型可用"}
    cat, _code, hint = classify(status, body, model, target)
    if target == "voice_enrollment" and status == 403:
        cat = "VOICE_ENROLLMENT_DENIED"
        hint = ("音色复刻（voice-enrollment）未开通：这是「纯 TTS 直出 a23」的必需能力。"
                "请先把 API Key 权限改为「全部」后重测；仍被拒则到「模型广场」申请。"
                "未开通期间只能使用系统预置音色（非 a23）。")
    if target == "tts" and status == 400 and "engine error [411]" in str(body).lower():
        cat = "VOICE_NOT_REGISTERED"
    return {"target": target, "model": model, "voice": voice, "ok": False,
            "reachable": True, "http_status": status,
            "upstream_code": (body.get("code") if isinstance(body, dict) else None),
            "upstream_message": redact(body.get("message") if isinstance(body, dict) else str(body)[:200]),
            "elapsed_ms": elapsed, "category": cat, "hint": hint}
