from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import load_settings
from app.main import AppDeps, create_app
from app.services.mcp_service import McpAuthService, McpServer
from tests.test_mcp import _MemKeyRepo, _MemSourceBackend


def test_routes_match_without_trailing_slash():
    settings = load_settings()
    key_repo = _MemKeyRepo()
    auth = McpAuthService(key_repo)
    server = McpServer(_MemSourceBackend([]))

    app = create_app(AppDeps(settings=settings, mcp_auth=auth, mcp_server=server))
    client = TestClient(app)

    cases = [
        ("GET", "/health", None, 200),
        ("GET", "/api/health", None, 200),
        ("GET", "/api/health/", None, 200),
        ("GET", "/api/mcp/keys", None, 200),
        ("GET", "/api/mcp/keys/", None, 200),
        ("POST", "/api/mcp/keys", {}, 201),
        ("DELETE", "/api/mcp/keys", None, 204),
        ("POST", "/api/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, 401),
        ("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"}, 401),
        ("POST", "/api/repos/analyze", {"repoUrl": "bad"}, 400),
        ("POST", "/api/chat/sessions", {}, 400),
        ("POST", "/api/chat/messages/stream", {"content": "hi"}, 400),
    ]
    for method, path, payload, want in cases:
        resp = client.request(method, path, json=payload)
        assert resp.status_code == want, f"{method} {path} -> {resp.status_code} (want {want}): {resp.text}"
