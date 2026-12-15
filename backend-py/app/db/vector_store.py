from __future__ import annotations

import json
from typing import Any
from uuid import UUID, uuid4

import asyncpg

from app.models import Citation, SearchHit, VectorChunk


def format_vector_literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{x:.7g}" for x in vec) + "]"


def _clean_utf8(s: str) -> str:
    return s.replace("\x00", "").encode("utf-8", errors="ignore").decode("utf-8")


class VectorStore:
    """Direct parameterized PgVector CTE operations against trace_vectors_cf_384.

    Avoids ORM/LangChain PGVector filter overhead by sending the 384-dim query vector
    once in a CTE, using the B-tree expression index on (repoId, userId), and joining
    back for TOAST content only on the final top-K rows.
    """

    def __init__(self, pool: asyncpg.Pool, table: str) -> None:
        self._pool = pool
        self._table = table

    async def insert_batch(self, chunks: list[VectorChunk]) -> None:
        if not chunks:
            return
        records = []
        for c in chunks:
            cid = c.id or uuid4()
            clean_content = _clean_utf8(c.content)
            clean_meta = _clean_utf8(json.dumps(c.metadata, ensure_ascii=False))
            records.append((cid, clean_content, clean_meta, format_vector_literal(c.embedding)))
        sql = f"INSERT INTO {self._table} (id, content, metadata, embedding) VALUES ($1, $2, $3::json, $4::vector)"
        async with self._pool.acquire() as conn:
            await conn.executemany(sql, records)

    async def delete_by_repo(self, user_id: UUID, repo_id: UUID) -> None:
        sql = f"DELETE FROM {self._table} WHERE (metadata->>'repoId') = $1 AND (metadata->>'userId') = $2"
        await self._pool.execute(sql, str(repo_id), str(user_id))

    async def delete_by_file_paths(self, user_id: UUID, repo_id: UUID, paths: list[str]) -> None:
        if not paths:
            return
        sql = f"""DELETE FROM {self._table}
                  WHERE (metadata->>'repoId') = $1
                    AND (metadata->>'userId') = $2
                    AND (metadata->>'filePath') = ANY($3::text[])"""
        for i in range(0, len(paths), 50):
            await self._pool.execute(sql, str(repo_id), str(user_id), paths[i : i + 50])

    async def count_by_repo(self, user_id: UUID, repo_id: UUID) -> int:
        sql = f"SELECT COUNT(*) FROM {self._table} WHERE (metadata->>'repoId') = $1 AND (metadata->>'userId') = $2"
        val = await self._pool.fetchval(sql, str(repo_id), str(user_id))
        return int(val or 0)

    async def search(
        self,
        user_id: UUID,
        optional_source_id: UUID | None,
        query_vec: list[float],
        top_k: int,
        similarity_threshold: float,
    ) -> list[SearchHit]:
        if not query_vec:
            return []
        top_k = max(1, top_k)
        thresh = max(0.0, min(1.0, similarity_threshold))
        max_dist = 1.0 - thresh
        vec_lit = format_vector_literal(query_vec)

        if optional_source_id is not None:
            sql = f"""
                WITH q AS (SELECT $1::vector AS v),
                ranked AS (
                    SELECT id, (embedding <=> q.v) AS dist
                    FROM {self._table}, q
                    WHERE (metadata->>'repoId') = $2
                      AND (metadata->>'userId') = $3
                      AND (embedding <=> q.v) <= $4
                    ORDER BY dist ASC
                    LIMIT $5
                )
                SELECT t.content, t.metadata::text AS metadata_json, (1 - r.dist) AS score
                FROM ranked r
                JOIN {self._table} t ON t.id = r.id
                ORDER BY r.dist ASC
            """
            rows = await self._pool.fetch(sql, vec_lit, str(optional_source_id), str(user_id), max_dist, top_k)
        else:
            sql = f"""
                WITH q AS (SELECT $1::vector AS v),
                ranked AS (
                    SELECT id, (embedding <=> q.v) AS dist
                    FROM {self._table}, q
                    WHERE (metadata->>'userId') = $2
                      AND (embedding <=> q.v) <= $3
                    ORDER BY dist ASC
                    LIMIT $4
                )
                SELECT t.content, t.metadata::text AS metadata_json, (1 - r.dist) AS score
                FROM ranked r
                JOIN {self._table} t ON t.id = r.id
                ORDER BY r.dist ASC
            """
            rows = await self._pool.fetch(sql, vec_lit, str(user_id), max_dist, top_k)

        return [build_search_hit(r["content"], r["metadata_json"], float(r["score"])) for r in rows]

    async def search_by_file_paths(
        self,
        user_id: UUID,
        repo_id: UUID,
        file_paths: list[str],
        limit: int,
    ) -> list[SearchHit]:
        if not file_paths or limit < 1:
            return []
        sql = f"""
            SELECT DISTINCT ON (metadata->>'filePath') content, metadata::text AS metadata_json
            FROM {self._table}
            WHERE (metadata->>'repoId') = $1
              AND (metadata->>'userId') = $2
              AND (metadata->>'filePath') = ANY($3::text[])
            ORDER BY (metadata->>'filePath'), COALESCE(NULLIF(metadata->>'chunkIndex', '')::int, 0) ASC
            LIMIT $4
        """
        rows = await self._pool.fetch(sql, str(repo_id), str(user_id), file_paths, limit)
        by_path: dict[str, SearchHit] = {}
        for r in rows:
            hit = build_search_hit(r["content"], r["metadata_json"], 0.85)
            by_path[hit.citation.filePath] = hit
        return [by_path[fp] for fp in file_paths if fp in by_path]

    async def fetch_source_chunks(
        self,
        user_id: UUID,
        source_id: UUID,
        file_path: str = "",
        unit_number: int | None = None,
        offset: int = 0,
        limit: int = 6,
    ) -> list[SearchHit]:
        limit = max(1, min(20, limit))
        offset = max(0, offset)
        args: list[Any] = [str(source_id), str(user_id)]
        clauses = [
            f"SELECT content, metadata::text AS metadata_json FROM {self._table}",
            "WHERE (metadata->>'repoId') = $1 AND (metadata->>'userId') = $2",
        ]
        if file_path.strip():
            args.append(file_path.strip())
            clauses.append(f"AND (metadata->>'filePath') = ${len(args)}")
        if unit_number is not None and unit_number > 0:
            u = str(unit_number)
            args.append(u)
            p1 = len(args)
            args.append(u)
            p2 = len(args)
            clauses.append(f"AND ((metadata->>'pageNumber') = ${p1} OR (metadata->>'startLine') = ${p2})")
        args.append(limit)
        p_lim = len(args)
        args.append(offset)
        p_off = len(args)
        clauses.append(f"ORDER BY COALESCE(NULLIF(metadata->>'chunkIndex', '')::int, 0) ASC LIMIT ${p_lim} OFFSET ${p_off}")
        rows = await self._pool.fetch(" ".join(clauses), *args)
        return [build_search_hit(r["content"], r["metadata_json"], 1.0) for r in rows]


def build_search_hit(content: str, meta_json: str, score: float) -> SearchHit:
    meta: dict[str, Any] = {}
    if meta_json:
        try:
            parsed = json.loads(meta_json)
            if isinstance(parsed, dict):
                meta = parsed
        except Exception:
            pass
    return SearchHit(
        content=content or "",
        score=score,
        source_id=str(meta.get("repoId") or ""),
        metadata=meta,
        citation=citation_from_metadata(meta),
    )


def citation_from_metadata(meta: dict[str, Any]) -> Citation:
    return Citation(
        filePath=str(meta.get("filePath") or ""),
        startLine=_meta_int(meta.get("startLine")),
        endLine=_meta_int(meta.get("endLine")),
        language=_meta_str(meta.get("language")),
        sourceType=_meta_str(meta.get("sourceType")),
        pageNumber=_meta_int(meta.get("pageNumber")),
        sectionHeading=_meta_str(meta.get("sectionHeading")),
        chunkIndex=_meta_int(meta.get("chunkIndex")),
    )


def _meta_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _meta_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None
