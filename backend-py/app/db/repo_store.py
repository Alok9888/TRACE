from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID, uuid4

import asyncpg

from app.db.pool import NotFoundError
from app.models import IndexStatus, IndexStatusResponse, Repository, RepositoryResponse, SourceType

_REPO_COLS = """
    id, user_id, COALESCE(source_type, 'GITHUB_REPO') AS source_type, github_repo_id,
    owner, name, full_name, is_private, default_branch, language, html_url, description,
    index_status, indexed_at, chunk_count, files_total, files_processed,
    chunks_total, chunks_processed, indexing_stage, indexing_detail, error_message,
    tree_sha, indexed_files_json, file_name, file_size_bytes, page_count,
    storage_key, source_metadata_json, created_at, updated_at
"""


def _row_to_repo(row: asyncpg.Record) -> Repository:
    return Repository(
        id=row["id"],
        user_id=row["user_id"],
        source_type=SourceType.effective(row["source_type"]),
        github_repo_id=row["github_repo_id"],
        owner=row["owner"],
        name=row["name"],
        full_name=row["full_name"],
        is_private=row["is_private"],
        default_branch=row["default_branch"],
        language=row["language"],
        html_url=row["html_url"],
        description=row["description"],
        index_status=IndexStatus(row["index_status"]),
        indexed_at=row["indexed_at"],
        chunk_count=row["chunk_count"],
        files_total=row["files_total"],
        files_processed=row["files_processed"],
        chunks_total=row["chunks_total"],
        chunks_processed=row["chunks_processed"],
        indexing_stage=row["indexing_stage"],
        indexing_detail=row["indexing_detail"],
        error_message=row["error_message"],
        tree_sha=row["tree_sha"],
        indexed_files_json=row["indexed_files_json"],
        file_name=row["file_name"],
        file_size_bytes=row["file_size_bytes"],
        page_count=row["page_count"],
        storage_key=row["storage_key"],
        source_metadata_json=row["source_metadata_json"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _sanitize_db_text(text: str, max_chars: int = 2000) -> str:
    cleaned = text.replace("\x00", "")
    return cleaned[:max_chars] if len(cleaned) > max_chars else cleaned


class RepoStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def list_by_user(self, user_id: UUID) -> list[RepositoryResponse]:
        rows = await self._pool.fetch(
            f"SELECT {_REPO_COLS} FROM repositories WHERE user_id = $1 ORDER BY updated_at DESC",
            user_id,
        )
        return [_row_to_repo(r).to_response() for r in rows]

    async def find_by_id_and_user(self, repo_id: UUID, user_id: UUID) -> Repository:
        row = await self._pool.fetchrow(
            f"SELECT {_REPO_COLS} FROM repositories WHERE id = $1 AND user_id = $2",
            repo_id,
            user_id,
        )
        if row is None:
            raise NotFoundError("Repository not found")
        return _row_to_repo(row)

    async def find_by_id(self, repo_id: UUID) -> Repository:
        row = await self._pool.fetchrow(
            f"SELECT {_REPO_COLS} FROM repositories WHERE id = $1",
            repo_id,
        )
        if row is None:
            raise NotFoundError("Repository not found")
        return _row_to_repo(row)

    async def find_by_user_and_github_id(self, user_id: UUID, github_repo_id: int) -> Repository:
        row = await self._pool.fetchrow(
            f"SELECT {_REPO_COLS} FROM repositories WHERE user_id = $1 AND github_repo_id = $2",
            user_id,
            github_repo_id,
        )
        if row is None:
            raise NotFoundError("Repository not found")
        return _row_to_repo(row)

    async def find_by_user_and_owner_name(self, user_id: UUID, owner: str, name: str) -> Repository:
        row = await self._pool.fetchrow(
            f"""SELECT {_REPO_COLS} FROM repositories
                WHERE user_id = $1 AND lower(owner) = lower($2) AND lower(name) = lower($3)
                ORDER BY CASE WHEN indexing_stage = 'creating' THEN 1 ELSE 0 END ASC, updated_at DESC
                LIMIT 1""",
            user_id,
            owner,
            name,
        )
        if row is None:
            raise NotFoundError("Repository not found")
        return _row_to_repo(row)

    async def find_ready_by_dedup(self, user_id: UUID, sha: str, source_type: SourceType) -> Repository:
        row = await self._pool.fetchrow(
            f"""SELECT {_REPO_COLS} FROM repositories
                WHERE user_id = $1 AND tree_sha = $2 AND source_type = $3 AND index_status = 'READY'
                LIMIT 1""",
            user_id,
            sha,
            source_type.value,
        )
        if row is None:
            raise NotFoundError("Repository not found")
        return _row_to_repo(row)

    async def insert(self, repo: Repository) -> None:
        now = datetime.now(timezone.utc)
        if not repo.id:
            repo.id = uuid4()
        repo.created_at = repo.created_at or now
        repo.updated_at = now
        await self._pool.execute(
            """INSERT INTO repositories (
                id, user_id, source_type, github_repo_id, owner, name, full_name,
                is_private, default_branch, language, html_url, description,
                index_status, indexed_at, chunk_count, files_total, files_processed,
                chunks_total, chunks_processed, indexing_stage, indexing_detail, error_message,
                tree_sha, indexed_files_json, file_name, file_size_bytes, page_count,
                storage_key, source_metadata_json, created_at, updated_at
            ) VALUES (
                $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,
                $18,$19,$20,$21,$22,$23,$24,$25,$26,$27,$28,$29,$30,$31
            )""",
            repo.id,
            repo.user_id,
            SourceType.effective(repo.source_type).value,
            repo.github_repo_id,
            repo.owner,
            repo.name,
            repo.full_name,
            repo.is_private,
            repo.default_branch,
            repo.language,
            repo.html_url,
            repo.description,
            repo.index_status.value,
            repo.indexed_at,
            repo.chunk_count,
            repo.files_total,
            repo.files_processed,
            repo.chunks_total,
            repo.chunks_processed,
            repo.indexing_stage,
            repo.indexing_detail,
            repo.error_message,
            repo.tree_sha,
            repo.indexed_files_json,
            repo.file_name,
            repo.file_size_bytes,
            repo.page_count,
            repo.storage_key,
            repo.source_metadata_json,
            repo.created_at,
            repo.updated_at,
        )

    async def update(self, repo: Repository) -> None:
        repo.updated_at = datetime.now(timezone.utc)
        await self._pool.execute(
            """UPDATE repositories SET
                source_type=$2, github_repo_id=$3, owner=$4, name=$5, full_name=$6,
                is_private=$7, default_branch=$8, language=$9, html_url=$10, description=$11,
                index_status=$12, indexed_at=$13, chunk_count=$14, files_total=$15, files_processed=$16,
                chunks_total=$17, chunks_processed=$18, indexing_stage=$19, indexing_detail=$20, error_message=$21,
                tree_sha=$22, indexed_files_json=$23, file_name=$24, file_size_bytes=$25, page_count=$26,
                storage_key=$27, source_metadata_json=$28, updated_at=$29
            WHERE id = $1""",
            repo.id,
            SourceType.effective(repo.source_type).value,
            repo.github_repo_id,
            repo.owner,
            repo.name,
            repo.full_name,
            repo.is_private,
            repo.default_branch,
            repo.language,
            repo.html_url,
            repo.description,
            repo.index_status.value,
            repo.indexed_at,
            repo.chunk_count,
            repo.files_total,
            repo.files_processed,
            repo.chunks_total,
            repo.chunks_processed,
            repo.indexing_stage,
            repo.indexing_detail,
            repo.error_message,
            repo.tree_sha,
            repo.indexed_files_json,
            repo.file_name,
            repo.file_size_bytes,
            repo.page_count,
            repo.storage_key,
            repo.source_metadata_json,
            repo.updated_at,
        )

    async def delete_by_id(self, repo_id: UUID) -> None:
        await self._pool.execute("DELETE FROM repositories WHERE id = $1", repo_id)

    async def update_progress(
        self,
        repo_id: UUID,
        stage: str,
        detail: str,
        files_done: int,
        files_total: int,
        chunks_done: int,
        chunks_total: int,
    ) -> None:
        await self._pool.execute(
            """UPDATE repositories
               SET indexing_stage = $2,
                   indexing_detail = $3,
                   files_processed = CASE WHEN $4 >= 0 THEN $4 ELSE files_processed END,
                   files_total = CASE WHEN $5 >= 0 THEN $5 ELSE files_total END,
                   chunks_processed = CASE WHEN $6 >= 0 THEN $6 ELSE chunks_processed END,
                   chunks_total = CASE WHEN $7 >= 0 THEN $7 ELSE chunks_total END,
                   updated_at = $8
               WHERE id = $1""",
            repo_id,
            stage,
            detail,
            files_done,
            files_total,
            chunks_done,
            chunks_total,
            datetime.now(timezone.utc),
        )

    async def mark_failed(self, repo_id: UUID, message: str) -> None:
        await self._pool.execute(
            """UPDATE repositories
               SET index_status = 'FAILED',
                   indexing_stage = 'failed',
                   indexing_detail = 'Indexing failed',
                   error_message = $2,
                   updated_at = $3
               WHERE id = $1""",
            repo_id,
            _sanitize_db_text(message),
            datetime.now(timezone.utc),
        )

    async def status_by_id(self, repo_id: UUID, user_id: UUID) -> IndexStatusResponse:
        row = await self._pool.fetchrow(
            """SELECT id, index_status, files_total, files_processed, chunk_count,
                      chunks_total, chunks_processed, indexing_stage, indexing_detail, indexed_at, error_message
               FROM repositories WHERE id = $1 AND user_id = $2""",
            repo_id,
            user_id,
        )
        if row is None:
            raise NotFoundError("Repository not found")
        return _row_to_status(row)

    async def status_by_owner_name(self, user_id: UUID, owner: str, name: str) -> IndexStatusResponse:
        row = await self._pool.fetchrow(
            """SELECT id, index_status, files_total, files_processed, chunk_count,
                      chunks_total, chunks_processed, indexing_stage, indexing_detail, indexed_at, error_message
               FROM repositories
               WHERE user_id = $1 AND lower(owner) = lower($2) AND lower(name) = lower($3)
               ORDER BY CASE WHEN indexing_stage = 'creating' THEN 1 ELSE 0 END ASC, updated_at DESC
               LIMIT 1""",
            user_id,
            owner,
            name,
        )
        if row is None:
            return IndexStatusResponse(
                indexStatus=IndexStatus.INDEXING,
                indexingStage="creating",
                indexingDetail="Creating repo row...",
            )
        return _row_to_status(row)


def _row_to_status(row: asyncpg.Record) -> IndexStatusResponse:
    return IndexStatusResponse(
        repositoryId=row["id"],
        indexStatus=IndexStatus(row["index_status"]),
        filesTotal=row["files_total"],
        filesProcessed=row["files_processed"],
        chunkCount=row["chunk_count"],
        chunksTotal=row["chunks_total"],
        chunksProcessed=row["chunks_processed"],
        indexingStage=row["indexing_stage"],
        indexingDetail=row["indexing_detail"],
        indexedAt=row["indexed_at"],
        errorMessage=row["error_message"],
    )
