"""可选的 Bearer Token 认证中间件。

- DIRECTOR_API_TOKEN 未设置：完全放行（本地开发兼容）。
- 设置了 token：除 /healthz 外所有请求必须携带
  `Authorization: Bearer <token>` 或 `X-API-Token: <token>`。
前端无需感知 token：nginx 反代时从环境变量注入该头（见 frontend/nginx.conf.template）。
"""
import hmac
import logging

from fastapi import Response
from starlette.middleware.base import BaseHTTPMiddleware

import config

logger = logging.getLogger("director.auth")

# 健康检查等探针路径不鉴权（docker healthcheck / 运维探活）
PUBLIC_PATHS = {"/healthz"}


def is_authorized(headers, token: str) -> bool:
    """纯函数，便于单测。headers 为大小写敏感的映射即可（这里按 starlette Headers 使用）。"""
    if not token:
        return True
    candidates = [
        headers.get("authorization", ""),
        headers.get("x-api-token", ""),
    ]
    for value in candidates:
        value = (value or "").strip()
        if value.lower().startswith("bearer "):
            value = value[7:].strip()
        if value and hmac.compare_digest(value, token):
            return True
    return False


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        if not config.API_TOKEN or request.url.path in PUBLIC_PATHS:
            return await call_next(request)
        if not is_authorized(request.headers, config.API_TOKEN):
            return Response(status_code=401, content='{"detail":"未授权：请携带正确的 API Token"}',
                            media_type="application/json")
        return await call_next(request)
