from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timezone
from typing import Any, Protocol
from uuid import UUID, uuid4

from app.db.pool import NotFoundError
from app.models import (
    McpAPIKey,
    McpKeyGeneratedResponse,
    McpKeyStatusResponse,
    Repository,
    RepositoryResponse,
    SearchHit,
    SourceType,
)
from app.services.embeddings import Embedder

KEY_PREFIX = "trc_live_"
ENTROPY_BYTES = 32
PROTOCOL_VERSION = "2025-03-26"
SERVER_NAME = "trace-mcp"
SERVER_VERSION = "1.0.0"


class UnauthorizedMCPError(Exception):
    pass


class KeyRepository(Protocol):
    async def find_active_by_workspace(self, workspace_id: UUID) -> McpAPIKey: ...
    async def find_active_by_hash(self, key_hash: str) -> McpAPIKey: ...
    async def replace_key(self, key: McpAPIKey) -> None: ...
    async def revoke_all(self, workspace_id: UUID) -> int: ...
    async def touch_last_used(self, key_id: UUID, used_at: datetime) -> None: ...


class SourceBackend(Protocol):
    async def list_by_user(self, user_id: UUID) -> list[RepositoryResponse]: ...
    async def find_by_id_and_user(self, source_id: UUID, user_id: UUID) -> Repository: ...
    async def search_vectors(
        self, user_id: UUID, optional_source_id: UUID | None, query: str, top_k: int, threshold: float
    ) -> list[SearchHit]: ...
    async def fetch_source_chunks(
        self, user_id: UUID, source_id: UUID, file_path: str, unit_number: int | None, offset: int, limit: int
    ) -> list[SearchHit]: ...


def sha256_hex(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def extract_raw_key(authorization_header: str, x_api_key_header: str) -> str:
    trimmed = (authorization_header or "").strip()
    if len(trimmed) >= 7 and trimmed[:7].lower() == "bearer ":
        tok = trimmed[7:].strip()
        if tok:
            return tok
    return (x_api_key_header or "").strip()


class McpAuthService:
    def __init__(self, keys: KeyRepository) -> None:
        self._keys = keys

    async def get_status(self, workspace_id: UUID) -> McpKeyStatusResponse:
        try:
            k = await self._keys.find_active_by_workspace(workspace_id)
        except NotFoundError:
            return McpKeyStatusResponse(hasActiveKey=False, mcpEndpointPath="/api/mcp")
        return McpKeyStatusResponse(
            hasActiveKey=True,
            id=k.id,
            maskedKey=k.masked_preview(),
            keyPrefix=k.key_prefix,
            keyLast4=k.key_last4,
            label=k.label,
            createdAt=k.created_at,
            lastUsedAt=k.last_used_at,
            mcpEndpointPath="/api/mcp",
        )

    async def generate_or_regenerate(self, workspace_id: UUID, label: str = "") -> McpKeyGeneratedResponse:
        raw = secrets.token_bytes(ENTROPY_BYTES)
        b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        plaintext = KEY_PREFIX + b64
        key_hash = sha256_hex(plaintext)
        display_prefix = plaintext[: min(len(KEY_PREFIX) + 4, len(plaintext))]
        last4 = plaintext[-4:]
        clean_label = (label or "").strip()[:100] or "Workspace MCP Key"
        now = datetime.now(timezone.utc)

        entity = McpAPIKey(
            id=uuid4(),
            workspace_id=workspace_id,
            key_hash=key_hash,
            key_prefix=display_prefix,
            key_last4=last4,
            label=clean_label,
            revoked=False,
            created_at=now,
        )
        await self._keys.replace_key(entity)
        return McpKeyGeneratedResponse(
            id=entity.id,
            apiKey=plaintext,
            maskedKey=entity.masked_preview(),
            keyPrefix=entity.key_prefix,
            keyLast4=entity.key_last4,
            label=entity.label,
            createdAt=now,
            mcpEndpointPath="/api/mcp",
        )

    async def revoke_all(self, workspace_id: UUID) -> None:
        await self._keys.revoke_all(workspace_id)

    async def authenticate(self, authorization_header: str, x_api_key_header: str) -> UUID:
        raw_key = extract_raw_key(authorization_header, x_api_key_header)
        if not raw_key or not raw_key.startswith(KEY_PREFIX) or len(raw_key) < len(KEY_PREFIX) + 24:
            raise UnauthorizedMCPError("invalid or revoked MCP API key")
        digest = sha256_hex(raw_key)
        try:
            k = await self._keys.find_active_by_hash(digest)
        except NotFoundError as exc:
            raise UnauthorizedMCPError("invalid or revoked MCP API key") from exc
        if not hmac.compare_digest(digest, k.key_hash):
            raise UnauthorizedMCPError("invalid or revoked MCP API key")

        # Non-blocking async touch
        asyncio.create_task(self._touch_safe(k.id))
        return k.workspace_id

    async def _touch_safe(self, key_id: UUID) -> None:
        try:
            await self._keys.touch_last_used(key_id, datetime.now(timezone.utc))
        except Exception:
            pass


class PostgresSourceBackend:
    def __init__(self, repos: Any, vectors: Any, embedder: Embedder) -> None:
        self._repos = repos
        self._vectors = vectors
        self._embedder = embedder

    async def list_by_user(self, user_id: UUID) -> list[RepositoryResponse]:
        return await self._repos.list_by_user(user_id)

    async def find_by_id_and_user(self, source_id: UUID, user_id: UUID) -> Repository:
        return await self._repos.find_by_id_and_user(source_id, user_id)

    async def search_vectors(
        self, user_id: UUID, optional_source_id: UUID | None, query: str, top_k: int, threshold: float
    ) -> list[SearchHit]:
        vec = await self._embedder.embed_query(query)
        return await self._vectors.search(user_id, optional_source_id, vec, top_k, threshold)

    async def fetch_source_chunks(
        self, user_id: UUID, source_id: UUID, file_path: str, unit_number: int | None, offset: int, limit: int
    ) -> list[SearchHit]:
        return await self._vectors.fetch_source_chunks(user_id, source_id, file_path, unit_number, offset, limit)


def tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "list_sources",
            "description": "List all indexed knowledge sources (GitHub repositories, PDFs, Jupyter notebooks, IaC/CI configs, and EPUB books) in your authenticated TRACE workspace.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "sourceType": {"type": "string", "enum": ["GITHUB_REPO", "PDF", "NOTEBOOK", "IAC", "EPUB"]},
                    "status": {"type": "string", "enum": ["READY", "INDEXING", "PENDING", "FAILED"]},
                },
            },
        },
        {
            "name": "search_knowledge",
            "description": "Run 384-dim semantic vector search across a specific indexed source or across all ready sources in your workspace.",
            "inputSchema": {
                "type": "object",
                "required": ["query"],
                "properties": {
                    "query": {"type": "string"},
                    "sourceId": {"type": "string"},
                    "topK": {"type": "integer", "minimum": 1, "maximum": 15, "default": 5},
                    "similarityThreshold": {"type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.30},
                },
            },
        },
        {
            "name": "get_source_details",
            "description": "Retrieve metadata, indexing status, vector count, unit count, and file info for a specific source owned by your workspace.",
            "inputSchema": {
                "type": "object",
                "required": ["sourceId"],
                "properties": {"sourceId": {"type": "string"}},
            },
        },
        {
            "name": "get_source_excerpts",
            "description": "Read ordered indexed chunks directly from a specific source, optionally filtered by filePath or unitNumber.",
            "inputSchema": {
                "type": "object",
                "required": ["sourceId"],
                "properties": {
                    "sourceId": {"type": "string"},
                    "filePath": {"type": "string"},
                    "unitNumber": {"type": "integer", "minimum": 1},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 6},
                },
            },
        },
    ]


class McpServer:
    def __init__(self, backend: SourceBackend) -> None:
        self._backend = backend

    async def handle_jsonrpc(self, workspace_id: UUID, req: dict[str, Any] | None) -> tuple[dict[str, Any] | None, bool]:
        if not isinstance(req, dict) or str(req.get("jsonrpc")) != "2.0":
            return _rpc_error(req.get("id") if isinstance(req, dict) else None, -32600, "Invalid Request: jsonrpc must be '2.0'"), False

        req_id = req.get("id")
        has_id = "id" in req
        method = str(req.get("method") or "").strip()
        if not method:
            return _rpc_error(req_id, -32600, "Invalid Request: missing method"), False

        if not has_id or req_id is None or method.startswith("notifications/"):
            return None, True

        params = req.get("params") if isinstance(req.get("params"), dict) else {}
        if method == "initialize":
            req_ver = str(params.get("protocolVersion") or "")
            ver = req_ver if req_ver in ("2024-11-05", "2025-03-26") else PROTOCOL_VERSION
            return _rpc_ok(
                req_id,
                {
                    "protocolVersion": ver,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": (
                        "TRACE MCP Server exposes your workspace's indexed GitHub repositories, PDFs, "
                        "Jupyter notebooks, IaC/CI configs, and EPUB books via 384-dim PgVector retrieval. "
                        "Call list_sources first to inspect available sourceIds, then search_knowledge or get_source_excerpts."
                    ),
                },
            ), False
        if method == "ping":
            return _rpc_ok(req_id, {}), False
        if method == "tools/list":
            return _rpc_ok(req_id, {"tools": tool_definitions()}), False
        if method == "tools/call":
            return await self._handle_tool_call(req_id, workspace_id, params), False
        return _rpc_error(req_id, -32601, f"Method not found: {method}"), False

    async def _handle_tool_call(self, req_id: Any, workspace_id: UUID, params: dict[str, Any]) -> dict[str, Any]:
        name = str(params.get("name") or "").strip()
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            if name == "list_sources":
                return _rpc_ok(req_id, await self._exec_list_sources(workspace_id, args))
            if name == "search_knowledge":
                return _rpc_ok(req_id, await self._exec_search(workspace_id, args))
            if name == "get_source_details":
                return _rpc_ok(req_id, await self._exec_details(workspace_id, args))
            if name == "get_source_excerpts":
                return _rpc_ok(req_id, await self._exec_excerpts(workspace_id, args))
            return _rpc_error(req_id, -32602, f"Unknown tool: {name}")
        except NotFoundError:
            return _rpc_ok(req_id, _tool_err("Source not found in your workspace."))
        except Exception as exc:
            return _rpc_ok(req_id, _tool_err(str(exc)))

    async def _exec_list_sources(self, workspace_id: UUID, args: dict[str, Any]) -> dict[str, Any]:
        type_filter = str(args.get("sourceType") or "").strip().upper()
        status_filter = str(args.get("status") or "").strip().upper()
        all_sources = await self._backend.list_by_user(workspace_id)
        items = []
        for s in all_sources:
            st = SourceType.effective(s.sourceType).value
            if type_filter and st != type_filter:
                continue
            if status_filter and s.indexStatus.value != status_filter:
                continue
            items.append(
                {
                    "id": str(s.id),
                    "name": s.fullName,
                    "sourceType": st,
                    "status": s.indexStatus.value,
                    "chunkCount": s.chunkCount,
                    "filesTotal": s.filesTotal,
                    "language": s.language,
                }
            )
        if not items:
            summary = "No indexed sources found in this workspace."
        else:
            lines = [f"Found {len(items)} source(s):"] + [
                f"- {it['name']} [id={it['id']}, type={it['sourceType']}, status={it['status']}, chunks={it['chunkCount']}]"
                for it in items
            ]
            summary = "\n".join(lines)
        return _tool_ok(summary, {"count": len(items), "sources": items})

    async def _exec_search(self, workspace_id: UUID, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query") or "").strip()
        if not query:
            raise ValueError("Missing required parameter: query")
        source_id: UUID | None = None
        if raw_id := str(args.get("sourceId") or "").strip():
            try:
                source_id = UUID(raw_id)
            except ValueError as exc:
                raise ValueError("Invalid UUID for parameter 'sourceId'") from exc
            await self._backend.find_by_id_and_user(source_id, workspace_id)

        top_k = max(1, min(15, int(args.get("topK") or 5)))
        thresh = max(0.0, min(1.0, float(args.get("similarityThreshold") if args.get("similarityThreshold") is not None else 0.30)))
        hits = await self._backend.search_vectors(workspace_id, source_id, query, top_k, thresh)
        formatted = [
            {
                "sourceId": h.source_id,
                "score": round(h.score, 4),
                "content": h.content,
                "citation": h.citation.model_dump(mode="json"),
            }
            for h in hits
        ]
        summary = (
            f"Found {len(formatted)} matching passage(s):\n\n"
            + "\n\n---\n\n".join(f"[{h['citation']['filePath']}] (score={h['score']})\n{h['content']}" for h in formatted)
            if formatted
            else "No matching passages found for that query."
        )
        return _tool_ok(summary, {"count": len(formatted), "matches": formatted})

    async def _exec_details(self, workspace_id: UUID, args: dict[str, Any]) -> dict[str, Any]:
        raw_id = str(args.get("sourceId") or "").strip()
        if not raw_id:
            raise ValueError("Missing required parameter: sourceId")
        try:
            sid = UUID(raw_id)
        except ValueError as exc:
            raise ValueError("Invalid UUID for parameter 'sourceId'") from exc
        repo = await self._backend.find_by_id_and_user(sid, workspace_id)
        data = repo.to_response().model_dump(mode="json")
        return _tool_ok(
            f"{repo.full_name} ({repo.source_type.value}) — status={repo.index_status.value}, chunks={repo.chunk_count}",
            data,
        )

    async def _exec_excerpts(self, workspace_id: UUID, args: dict[str, Any]) -> dict[str, Any]:
        raw_id = str(args.get("sourceId") or "").strip()
        if not raw_id:
            raise ValueError("Missing required parameter: sourceId")
        try:
            sid = UUID(raw_id)
        except ValueError as exc:
            raise ValueError("Invalid UUID for parameter 'sourceId'") from exc
        await self._backend.find_by_id_and_user(sid, workspace_id)
        file_path = str(args.get("filePath") or "").strip()
        unit = int(args["unitNumber"]) if args.get("unitNumber") is not None else None
        offset = max(0, int(args.get("offset") or 0))
        limit = max(1, min(20, int(args.get("limit") or 6)))
        hits = await self._backend.fetch_source_chunks(workspace_id, sid, file_path, unit, offset, limit)
        excerpts = [{"content": h.content, "citation": h.citation.model_dump(mode="json")} for h in hits]
        summary = (
            "\n\n---\n\n".join(f"[{e['citation']['filePath']}]\n{e['content']}" for e in excerpts)
            if excerpts
            else "No indexed excerpts found for that filter."
        )
        return _tool_ok(summary, {"count": len(excerpts), "excerpts": excerpts})


def _rpc_ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _tool_ok(text: str, structured: dict[str, Any]) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "structuredContent": structured, "isError": False}


def _tool_err(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}
