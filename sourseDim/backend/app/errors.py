# -*- coding: utf-8 -*-
"""统一错误模型。错误响应体固定为 {"error": {"code", "message", "details"}}。"""
from __future__ import annotations


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(message)
        self.status = int(status)
        self.code = code
        self.message = message
        self.details = details if details is not None else {}

    def body(self):
        return {"error": {"code": self.code, "message": self.message, "details": self.details}}


def bad_request(msg, details=None):
    return ApiError(400, "BAD_REQUEST", msg, details)


def unauthorized(msg="未登录或令牌无效"):
    return ApiError(401, "UNAUTHORIZED", msg)


def forbidden(msg="无权限", code="FORBIDDEN", details=None):
    return ApiError(403, code, msg, details)


def not_found(msg="资源不存在", details=None):
    return ApiError(404, "NOT_FOUND", msg, details)


def conflict(msg, code="CONFLICT", details=None):
    return ApiError(409, code, msg, details)


def validation(msg, code="VALIDATION_ERROR", details=None):
    return ApiError(422, code, msg, details)


def rate_limited(msg="请求过于频繁", details=None):
    return ApiError(429, "RATE_LIMITED", msg, details)


def busy(msg="服务繁忙", details=None):
    return ApiError(503, "SERVICE_BUSY", msg, details)


def upstream(code, msg, details=None):
    return ApiError(502, code, msg, details)
