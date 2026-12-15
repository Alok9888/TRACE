from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest

from app.db.pool import NotFoundError
from app.models import Citation, IndexStatus, McpAPIKey, Repository, SearchHit, SourceType
from app.services.mcp_service import McpAuthService, McpServer, UnauthorizedMCPError


class _MemKeyRepo:
    def __init__(self) -> None:
        self.keys: list[McpAPIKey] = []

    async def find_active_by_workspace(self, workspace_id: UUID) -> McpAPIKey:
        for k in reversed(self.keys):
            if k.workspace_id == workspace_id and not k.revoked:
                return k
        raise NotFoundError()

    async def find_active_by_hash(self, key_hash: str) -> McpAPIKey:
        for k in self.keys:
            if k.key_hash == key_hash and not k.revoked:
                return k
        raise NotFoundError()

    async def replace_key(self, key: McpAPIKey) -> None:
        for k in self.keys:
            if k.workspace_id == key.workspace_id and not k.revoked:
                k.revoked = True
        self.keys.append(key)

    async def revoke_all(self, workspace_id: UUID) -> int:
        n = 0
        for k in self.keys:
            if k.workspace_id == workspace_id and not k.revoked:
                k.revoked = True
                n += 1
        return n

    async def touch_last_used(self, key_id: UUID, used_at: datetime) -> None:
        for k in self.keys:
            if k.id == key_id:
                k.last_used_at = used_at


class _MemSourceBackend:
    def __init__(self, repos: list[Repository]) -> None:
        self._repos = repos

    async def list_by_user(self, user_id: UUID):
        return [r.to_response() for r in self._repos if r.user_id == user_id]

    async def find_by_id_and_user(self, source_id: UUID, user_id: UUID) -> Repository:
        for r in self._repos:
            if r.id == source_id and r.user_id == user_id:
                return r
        raise NotFoundError()

    async def search_vectors(self, user_id, optional_source_id, query, top_k, threshold):
        return [
            SearchHit(
                content="def hello(): pass",
                score=0.91,
                source_id=str(optional_source_id or self._repos[0].id),
                metadata={},
                citation=Citation(filePath="app/main.py", startLine=1, endLine=3),
            )
        ]

    async def fetch_source_chunks(self, user_id, source_id, file_path, unit_number, offset, limit):
        return []


@pytest.mark.asyncio
async def test_mcp_auth_lifecycle_and_hash_only_storage():
    repo = _MemKeyRepo()
    auth = McpAuthService(repo)
    ws = uuid4()

    gen = await auth.generate_or_regenerate(ws, "Cursor")
    assert gen.apiKey.startswith("trc_live_")
    assert repo.keys[0].key_hash != gen.apiKey

    authed = await auth.authenticate(f"Bearer {gen.apiKey}", "")
    assert authed == ws

    await auth.revoke_all(ws)
    with pytest.raises(UnauthorizedMCPError):
        await auth.authenticate(f"Bearer {gen.apiKey}", "")


@pytest.mark.asyncio
async def test_mcp_tenant_isolation_and_protocol():
    ws_a, ws_b = uuid4(), uuid4()
    repo_a = Repository(
        id=uuid4(), user_id=ws_a, source_type=SourceType.GITHUB_REPO, github_repo_id=1,
        owner="o", name="r", full_name="o/r", index_status=IndexStatus.READY, chunk_count=10,
        created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
    )
    server = McpServer(_MemSourceBackend([repo_a]))

    res, is_notif = await server.handle_jsonrpc(ws_a, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert not is_notif and res["result"]["serverInfo"]["name"] == "trace-mcp"

    # Workspace B cannot see Workspace A's source
    res_b, _ = await server.handle_jsonrpc(
        ws_b,
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_source_details", "arguments": {"sourceId": str(repo_a.id)}}},
    )
    assert res_b["result"]["isError"] is True
    assert "not found" in res_b["result"]["content"][0]["text"].lower()
