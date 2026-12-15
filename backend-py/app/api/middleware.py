from __future__ import annotations

from datetime import datetime, timezone
from fnmatch import fnmatch
from http import HTTPStatus
from typing import Any
from uuid import UUID

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from app.models import ANONYMOUS_WORKSPACE_ID


def error_response(status_code: int, message: str) -> JSONResponse:
    try:
        phrase = HTTPStatus(status_code).phrase
    except ValueError:
        phrase = "Error"
    return JSONResponse(
        status_code=status_code,
        content={
            "status": status_code,
            "error": phrase,
            "message": message,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )


def set_no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"


class StripTrailingSlashMiddleware:
    """ASGI middleware that strips trailing slashes (except '/') without issuing 307 redirects."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = scope.get("path", "")
            if len(path) > 1 and path.endswith("/"):
                scope = dict(scope)
                scope["path"] = path.rstrip("/") or "/"
        await self.app(scope, receive, send)


class TraceCORSMiddleware(BaseHTTPMiddleware):
    """Mirrors TRACE's exact CORS policy: configured origins + https://*.vercel.app + Mcp-Session-Id."""

    def __init__(self, app: ASGIApp, allowed_origins: list[str]) -> None:
        super().__init__(app)
        self._allowed = [o.strip().rstrip("/") for o in allowed_origins if o.strip()]

    def _is_allowed(self, origin: str) -> bool:
        if not origin:
            return False
        norm = origin.rstrip("/")
        for pattern in self._allowed:
            if pattern == "*" or norm.lower() == pattern.lower():
                return True
            if "*" in pattern and fnmatch(norm.lower(), pattern.lower()):
                return True
        return norm.startswith("https://") and norm.endswith(".vercel.app")

    async def dispatch(self, request: Request, call_next) -> Response:
        origin = request.headers.get("origin", "")
        allowed = self._is_allowed(origin)

        if request.method == "OPTIONS":
            resp = Response(status_code=204)
        else:
            resp = await call_next(request)

        if allowed:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Vary"] = "Origin"
            resp.headers["Access-Control-Allow-Credentials"] = "true"
            resp.headers["Access-Control-Expose-Headers"] = "Mcp-Session-Id"
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, OPTIONS"
            req_headers = request.headers.get("access-control-request-headers", "")
            resp.headers["Access-Control-Allow-Headers"] = (
                req_headers
                if req_headers
                else "Content-Type, Authorization, X-Workspace-Id, X-API-Key, Mcp-Session-Id, Accept"
            )
            resp.headers["Access-Control-Max-Age"] = "3600"
        return resp


class WorkspaceMiddleware(BaseHTTPMiddleware):
    """Resolves X-Workspace-Id header into request.state.workspace_id (400 on malformed UUID)."""

    async def dispatch(self, request: Request, call_next) -> Response:
        raw = (request.headers.get("x-workspace-id") or "").strip()
        if not raw:
            request.state.workspace_id = ANONYMOUS_WORKSPACE_ID
        else:
            try:
                request.state.workspace_id = UUID(raw)
            except ValueError:
                return error_response(400, "Invalid X-Workspace-Id header")
        return await call_next(request)


def workspace_id_from(request: Request) -> UUID:
    val: Any = getattr(request.state, "workspace_id", None)
    return val if isinstance(val, UUID) else ANONYMOUS_WORKSPACE_ID
