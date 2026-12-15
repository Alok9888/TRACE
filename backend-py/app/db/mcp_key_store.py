from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

import asyncpg

from app.db.pool import NotFoundError
from app.models import McpAPIKey


def _row_to_key(row: asyncpg.Record) -> McpAPIKey:
    return McpAPIKey(
        id=row["id"],
        workspace_id=row["workspace_id"],
        key_hash=row["key_hash"],
        key_prefix=row["key_prefix"],
        key_last4=row["key_last4"],
        label=row["label"],
        revoked=row["revoked"],
        created_at=row["created_at"],
        last_used_at=row["last_used_at"],
        revoked_at=row["revoked_at"],
    )


class McpKeyStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def find_active_by_workspace(self, workspace_id: UUID) -> McpAPIKey:
        row = await self._pool.fetchrow(
            """SELECT id, workspace_id, key_hash, key_prefix, key_last4, label,
                      revoked, created_at, last_used_at, revoked_at
               FROM mcp_api_keys
               WHERE workspace_id = $1 AND revoked = FALSE
               ORDER BY created_at DESC
               LIMIT 1""",
            workspace_id,
        )
        if row is None:
            raise NotFoundError("No active MCP key")
        return _row_to_key(row)

    async def find_active_by_hash(self, key_hash: str) -> McpAPIKey:
        row = await self._pool.fetchrow(
            """SELECT id, workspace_id, key_hash, key_prefix, key_last4, label,
                      revoked, created_at, last_used_at, revoked_at
               FROM mcp_api_keys
               WHERE key_hash = $1 AND revoked = FALSE
               LIMIT 1""",
            key_hash,
        )
        if row is None:
            raise NotFoundError("Invalid or revoked MCP key")
        return _row_to_key(row)

    async def replace_key(self, key: McpAPIKey) -> None:
        now = datetime.now(timezone.utc)
        async with self._pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """UPDATE mcp_api_keys
                       SET revoked = TRUE, revoked_at = $2
                       WHERE workspace_id = $1 AND revoked = FALSE""",
                    key.workspace_id,
                    now,
                )
                await conn.execute(
                    """INSERT INTO mcp_api_keys (
                           id, workspace_id, key_hash, key_prefix, key_last4, label,
                           revoked, created_at, last_used_at, revoked_at
                       ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)""",
                    key.id,
                    key.workspace_id,
                    key.key_hash,
                    key.key_prefix,
                    key.key_last4,
                    key.label,
                    key.revoked,
                    key.created_at or now,
                    key.last_used_at,
                    key.revoked_at,
                )

    async def revoke_all(self, workspace_id: UUID) -> int:
        res = await self._pool.execute(
            """UPDATE mcp_api_keys
               SET revoked = TRUE, revoked_at = $2
               WHERE workspace_id = $1 AND revoked = FALSE""",
            workspace_id,
            datetime.now(timezone.utc),
        )
        try:
            return int(res.split()[-1])
        except Exception:
            return 0

    async def touch_last_used(self, key_id: UUID, used_at: datetime) -> None:
        await self._pool.execute(
            "UPDATE mcp_api_keys SET last_used_at = $2 WHERE id = $1",
            key_id,
            used_at,
        )
