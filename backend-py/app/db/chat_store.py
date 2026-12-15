from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID, uuid4

import asyncpg

from app.db.pool import NotFoundError
from app.models import (
    ChatMessageResponse,
    ChatSessionResponse,
    Citation,
    IndexStatus,
    MessageRole,
    SourceType,
)


@dataclass
class SessionRepoSummary:
    session_id: UUID
    repository_id: UUID
    repository_full_name: str
    index_status: IndexStatus
    tree_sha: str | None
    indexed_at: datetime | None
    source_type: SourceType
    indexed_files_json: str | None


@dataclass
class PendingMessage:
    id: UUID
    session_id: UUID
    role: MessageRole
    content: str
    citations: str | None
    created_at: datetime


class ChatStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def create_session(self, user_id: UUID, repo_id: UUID, title: str) -> ChatSessionResponse:
        sid = uuid4()
        now = datetime.now(timezone.utc)
        clean_title = (title or "New chat").strip()[:200] or "New chat"
        await self._pool.execute(
            "INSERT INTO chat_sessions (id, user_id, repository_id, title, created_at) VALUES ($1,$2,$3,$4,$5)",
            sid,
            user_id,
            repo_id,
            clean_title,
            now,
        )
        return ChatSessionResponse(id=sid, repositoryId=repo_id, title=clean_title, createdAt=now)

    async def list_sessions(self, user_id: UUID, repo_id: UUID) -> list[ChatSessionResponse]:
        rows = await self._pool.fetch(
            """SELECT id, repository_id, title, created_at
               FROM chat_sessions
               WHERE user_id = $1 AND repository_id = $2
               ORDER BY created_at DESC""",
            user_id,
            repo_id,
        )
        return [
            ChatSessionResponse(
                id=r["id"],
                repositoryId=r["repository_id"],
                title=r["title"],
                createdAt=r["created_at"],
            )
            for r in rows
        ]

    async def verify_session_owned(self, user_id: UUID, session_id: UUID) -> None:
        row = await self._pool.fetchrow(
            "SELECT id FROM chat_sessions WHERE id = $1 AND user_id = $2",
            session_id,
            user_id,
        )
        if row is None:
            raise NotFoundError("Chat session not found")

    async def find_session_with_repo(self, session_id: UUID, user_id: UUID) -> SessionRepoSummary:
        row = await self._pool.fetchrow(
            """SELECT s.id AS session_id, r.id AS repo_id, r.full_name, r.index_status,
                      r.tree_sha, r.indexed_at, COALESCE(r.source_type, 'GITHUB_REPO') AS source_type,
                      r.indexed_files_json
               FROM chat_sessions s
               JOIN repositories r ON r.id = s.repository_id
               WHERE s.id = $1 AND s.user_id = $2 AND r.user_id = $2""",
            session_id,
            user_id,
        )
        if row is None:
            raise NotFoundError("Chat session not found")
        return SessionRepoSummary(
            session_id=row["session_id"],
            repository_id=row["repo_id"],
            repository_full_name=row["full_name"],
            index_status=IndexStatus(row["index_status"]),
            tree_sha=row["tree_sha"],
            indexed_at=row["indexed_at"],
            source_type=SourceType.effective(row["source_type"]),
            indexed_files_json=row["indexed_files_json"],
        )

    async def list_messages(self, session_id: UUID) -> list[ChatMessageResponse]:
        rows = await self._pool.fetch(
            """SELECT id, role, content, citations, created_at
               FROM chat_messages
               WHERE session_id = $1
               ORDER BY created_at ASC""",
            session_id,
        )
        return [_row_to_message(r) for r in rows]

    async def list_recent_messages(self, session_id: UUID, limit: int) -> list[ChatMessageResponse]:
        if limit <= 0:
            return []
        rows = await self._pool.fetch(
            """SELECT id, role, content, citations, created_at FROM (
                   SELECT id, role, content, citations, created_at
                   FROM chat_messages
                   WHERE session_id = $1
                   ORDER BY created_at DESC
                   LIMIT $2
               ) recent
               ORDER BY created_at ASC""",
            session_id,
            limit,
        )
        return [_row_to_message(r) for r in rows]

    async def insert_messages_batch(self, msgs: list[PendingMessage]) -> None:
        if not msgs:
            return
        records = [
            (m.id, m.session_id, m.role.value, m.content, m.citations, m.created_at)
            for m in msgs
        ]
        async with self._pool.acquire() as conn:
            await conn.executemany(
                """INSERT INTO chat_messages (id, session_id, role, content, citations, created_at)
                   VALUES ($1, $2, $3, $4, $5, $6)""",
                records,
            )


def _row_to_message(row: asyncpg.Record) -> ChatMessageResponse:
    return ChatMessageResponse(
        id=row["id"],
        role=MessageRole(row["role"]),
        content=row["content"],
        citations=_parse_citations(row["citations"]),
        createdAt=row["created_at"],
    )


def _parse_citations(raw: str | None) -> list[Citation]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, list):
            return []
        return [Citation.model_validate(item) for item in parsed if isinstance(item, dict)]
    except Exception:
        return []
