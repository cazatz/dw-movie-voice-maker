# -*- coding: utf-8 -*-
"""FastAPI 入口。

- 全部路由挂在 `/api/v1` 下（原生路径，无兼容层）。
- 错误体统一为 `{"error": {"code", "message", "details"}}`。
- **不打印、不回显 API Key**；异常消息统一过一遍 `redact()`。
"""
from __future__ import annotations

import contextlib
import os
import sys
import time
import traceback

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import api_admin, api_audio, api_auth, api_subtitles, api_voices, api_workspaces
from . import config, db, voices
from .errors import ApiError
from .util import ensure_dir, redact

API_PREFIX = "/api/v1"

_STATUS_CODE = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    413: "PAYLOAD_TOO_LARGE",
    415: "UNSUPPORTED_MEDIA_TYPE",
    422: "VALIDATION_ERROR",
    429: "RATE_LIMITED",
    500: "INTERNAL_ERROR",
    502: "UPSTREAM_ERROR",
    503: "SERVICE_BUSY",
}


def _log(msg):
    sys.stdout.write("[web] %s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stdout.flush()


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    for d in (config.DATA_DIR, config.WORKSPACES_DIR, config.TRASH_DIR,
              config.LOGS_DIR, config.RUNTIME_DIR, os.path.dirname(config.DB_PATH)):
        ensure_dir(d)
    db.init_db()
    cfg = config.CONFIG.get()
    for w in config.CONFIG.warnings():
        _log("WARN 配置：%s" % w)
    admins = cfg["security"].get("admin_usernames") or []
    if not admins:
        _log("WARN 未配置管理员，管理后台不可用"
             "（请在 instance/conf/app.toml 的 [security].admin_usernames 中加入用户名）")
    else:
        _log("INFO 管理员名单共 %d 人（来自 app.toml）" % len(admins))
    if not cfg.get("_api_key"):
        _log("WARN 未配置 API Key：语音识别与配音不可用"
             "（请注入 instance/conf/secrets.env 或环境变量 DWMV_QWEN_API_KEY）")
    else:
        _log("INFO API Key 来源=%s（长度 %d，不打印内容）"
             % (cfg["_api_key_source"], len(cfg["_api_key"])))
    if cfg["tts"]["voice_kind"] != "cloned":
        _log("WARN 当前音色 %s 为预置音色（preset），**不是 a23**" % cfg["tts"]["voice"])
    if not cfg["aliyun"].get("base_url") in config.BASE_URL_WHITELIST:
        _log("WARN aliyun.base_url 不在白名单内")
    # 音色条目播种（幂等；不覆盖管理员后续修改）
    try:
        builtin_id, a23_id = voices.seed_builtin(cfg)
        _log("INFO 内置音色条目=%s；a23 条目=%s（仅 mode=cv 可用，云端复刻未开通）"
             % (builtin_id, a23_id or "未创建（缺少参考音频）"))
    except Exception as e:  # noqa: BLE001
        _log("WARN 音色条目播种失败：%s" % redact(str(e))[:200])
    # 🔒 voice-enrollment 403 只是提示，绝不阻断启动、绝不静默回退到其他音色
    _log("INFO 提示：%s" % config.A23_CLOUD_UNAVAILABLE_REASON)
    _log("INFO 启动完成，默认生成方式=纯 TTS（tts），CV 为按句可选项")
    yield


app = FastAPI(
    title="dwMovieVoiceMaker Backend",
    version="0.1.0",
    docs_url=API_PREFIX + "/docs",
    openapi_url=API_PREFIX + "/openapi.json",
    lifespan=lifespan,
)


@app.exception_handler(ApiError)
async def _api_error(request: Request, exc: ApiError):
    return JSONResponse(status_code=exc.status, content=exc.body())


@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError):
    fields = {}
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", []) if p != "body")
        fields[loc or "body"] = err.get("msg", "格式非法")
    return JSONResponse(status_code=422, content={
        "error": {"code": "VALIDATION_ERROR", "message": "请求参数校验失败",
                  "details": {"fields": fields}}})


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException):
    code = _STATUS_CODE.get(exc.status_code, "HTTP_ERROR")
    detail = exc.detail if isinstance(exc.detail, str) else "请求失败"
    return JSONResponse(status_code=exc.status_code, content={
        "error": {"code": code, "message": redact(detail), "details": {}}})


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception):
    sys.stderr.write("[web] unhandled on %s %s: %s\n%s\n" % (
        request.method, request.url.path, redact(str(exc)),
        redact(traceback.format_exc())))
    sys.stderr.flush()
    return JSONResponse(status_code=500, content={
        "error": {"code": "INTERNAL_ERROR",
                  "message": "内部错误：%s" % redact(str(exc))[:200],
                  "details": {}}})


@app.middleware("http")
async def _headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    return resp


app.include_router(api_auth.router, prefix=API_PREFIX)
app.include_router(api_workspaces.router, prefix=API_PREFIX)
app.include_router(api_subtitles.router, prefix=API_PREFIX)
app.include_router(api_audio.router, prefix=API_PREFIX)
app.include_router(api_admin.router, prefix=API_PREFIX)
app.include_router(api_voices.router, prefix=API_PREFIX)


# 前端为下一阶段产物：存在构建结果就托管，不存在就只给一条说明
_DIST = os.path.join(config.SOURCE_DIR, "frontend", "dist")
if os.path.isdir(_DIST):
    from fastapi.staticfiles import StaticFiles  # noqa: E402

    app.mount("/", StaticFiles(directory=_DIST, html=True), name="frontend")
else:

    @app.get("/", include_in_schema=False)
    def _root():
        return {
            "service": "dwMovieVoiceMaker",
            "api_prefix": API_PREFIX,
            "health": API_PREFIX + "/health",
            "note": "前端尚未构建；后端接口已就绪。",
        }
