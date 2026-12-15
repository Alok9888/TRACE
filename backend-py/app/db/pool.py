from __future__ import annotations

import logging
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import asyncpg

from app.config import Settings

logger = logging.getLogger("trace.db")


class NotFoundError(Exception):
    """Raised when a requested entity does not exist inside the workspace."""


def _normalize_dsn(raw_url: str) -> tuple[str, str | bool | None]:
    """Translate libpq sslmode query params cleanly for asyncpg."""
    parsed = urlsplit(raw_url)
    scheme = "postgresql" if parsed.scheme in ("postgres", "postgresql") else parsed.scheme
    qs = parse_qs(parsed.query, keep_blank_values=True)

    ssl_param: str | bool | None = None
    if "sslmode" in qs:
        mode = qs.pop("sslmode")[-1].lower()
        if mode == "disable":
            ssl_param = False
        elif mode in ("require", "verify-ca", "verify-full", "prefer"):
            ssl_param = "require"
    # Strip channel_binding if Neon includes it (asyncpg handles TLS natively)
    qs.pop("channel_binding", None)

    clean_query = urlencode({k: v[-1] for k, v in qs.items()})
    dsn = urlunsplit((scheme, parsed.netloc, parsed.path, clean_query, parsed.fragment))
    return dsn, ssl_param


async def create_pool(settings: Settings) -> asyncpg.Pool:
    dsn, ssl_param = _normalize_dsn(settings.database_url)
    kwargs: dict = {
        "dsn": dsn,
        "min_size": max(1, settings.db_min_conns),
        "max_size": max(2, settings.db_max_conns),
        "timeout": 10.0,
        "command_timeout": 30.0,
        "max_inactive_connection_lifetime": 120.0,
        "statement_cache_size": 0,  # safe with Neon PgBouncer transaction pooling
    }
    if ssl_param is not None:
        kwargs["ssl"] = ssl_param
    pool = await asyncpg.create_pool(**kwargs)
    async with pool.acquire() as conn:
        await conn.fetchval("SELECT 1")
    return pool


async def ensure_schema(pool: asyncpg.Pool, vector_table: str) -> None:
    statements = [
        "CREATE EXTENSION IF NOT EXISTS vector",
        """CREATE TABLE IF NOT EXISTS repositories (
            id UUID PRIMARY KEY,
            user_id UUID NOT NULL,
            source_type VARCHAR(20) DEFAULT 'GITHUB_REPO',
            github_repo_id BIGINT NOT NULL,
            owner VARCHAR(100) NOT NULL,
            name VARCHAR(200) NOT NULL,
            full_name VARCHAR(300) NOT NULL,
            is_private BOOLEAN NOT NULL DEFAULT FALSE,
            default_branch VARCHAR(100) NOT NULL DEFAULT 'main',
            language VARCHAR(100),
            html_url VARCHAR(500),
            description TEXT,
            index_status VARCHAR(20) NOT NULL DEFAULT 'PENDING',
            indexed_at TIMESTAMPTZ,
            chunk_count INTEGER NOT NULL DEFAULT 0,
            files_total INTEGER NOT NULL DEFAULT 0,
            files_processed INTEGER NOT NULL DEFAULT 0,
            error_message TEXT,
            indexing_stage VARCHAR(20),
            indexing_detail TEXT,
            chunks_total INTEGER NOT NULL DEFAULT 0,
            chunks_processed INTEGER NOT NULL DEFAULT 0,
            tree_sha TEXT,
            indexed_files_json TEXT,
            file_name VARCHAR(300),
            file_size_bytes BIGINT,
            page_count INTEGER,
            storage_key VARCHAR(500),
            source_metadata_json TEXT,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            UNIQUE (user_id, github_repo_id)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_repositories_user_full_name ON repositories (user_id, full_name)",
        "CREATE INDEX IF NOT EXISTS idx_repositories_user_owner_name ON repositories (user_id, owner, name)",
        "CREATE INDEX IF NOT EXISTS idx_repositories_user_source_type ON repositories (user_id, source_type)",
        """CREATE TABLE IF NOT EXISTS chat_sessions (
            id UUID PRIMARY KEY,
            user_id UUID NOT NULL,
            repository_id UUID NOT NULL,
            title VARCHAR(200) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_chat_sessions_user_repo_created ON chat_sessions (user_id, repository_id, created_at)",
        """CREATE TABLE IF NOT EXISTS chat_messages (
            id UUID PRIMARY KEY,
            session_id UUID NOT NULL,
            role VARCHAR(20) NOT NULL,
            content TEXT NOT NULL,
            citations TEXT,
            created_at TIMESTAMPTZ NOT NULL
        )""",
        "CREATE INDEX IF NOT EXISTS idx_chat_messages_session_created ON chat_messages (session_id, created_at)",
        """CREATE TABLE IF NOT EXISTS mcp_api_keys (
            id UUID PRIMARY KEY,
            workspace_id UUID NOT NULL,
            key_hash VARCHAR(64) NOT NULL UNIQUE,
            key_prefix VARCHAR(24) NOT NULL,
            key_last4 VARCHAR(4) NOT NULL,
            label VARCHAR(100),
            revoked BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL,
            last_used_at TIMESTAMPTZ,
            revoked_at TIMESTAMPTZ
        )""",
        "CREATE INDEX IF NOT EXISTS idx_mcp_api_keys_workspace_revoked ON mcp_api_keys (workspace_id, revoked)",
        f"""CREATE TABLE IF NOT EXISTS {vector_table} (
            id UUID PRIMARY KEY,
            content TEXT,
            metadata JSON,
            embedding vector(384)
        )""",
        f"CREATE INDEX IF NOT EXISTS idx_vectors_cf384_embedding_hnsw ON {vector_table} USING hnsw (embedding vector_cosine_ops)",
        f"CREATE INDEX IF NOT EXISTS idx_vectors_cf384_metadata_jsonb_gin ON {vector_table} USING gin ((metadata::jsonb) jsonb_path_ops)",
        f"CREATE INDEX IF NOT EXISTS idx_vectors_cf384_repo_user ON {vector_table} ((metadata->>'repoId'), (metadata->>'userId'))",
        f"CREATE INDEX IF NOT EXISTS idx_vectors_cf384_repo_filepath ON {vector_table} ((metadata->>'repoId'), (metadata->>'filePath'))",
    ]
    async with pool.acquire() as conn:
        for sql in statements:
            try:
                await conn.execute(sql)
            except Exception as exc:
                logger.warning("schema init statement skipped: %s", exc)
    logger.info("verified postgres schema and pgvector indexes (table=%s)", vector_table)
