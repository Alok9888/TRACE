from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID, uuid4, uuid5

from app.db.pool import NotFoundError
from app.db.repo_store import RepoStore
from app.db.vector_store import VectorStore
from app.models import IndexStatus, Repository, SourceType, VectorChunk
from app.services.chunkers import chunk_code_file, chunk_sections
from app.services.embeddings import Embedder
from app.services.extractors import extract_iac_from_string
from app.services.filters import is_eligible_code_file, is_iac_repo_path
from app.services.github_client import GitHubClient

logger = logging.getLogger("trace.indexer")

VECTOR_BATCH_SIZE = 64
PARALLEL_EMBED_BATCHES = 3
ZIPBALL_FILE_THRESHOLD = 5
PARALLEL_FETCH_WORKERS = 8
INDEX_LOCK_TIMEOUT = 15 * 60.0
STATUS_UPDATE_THROTTLE = 1.5
_NAMESPACE_URL = UUID("00000000-0000-0000-0000-000000000000")


@dataclass
class AnalyzeDecision:
    repo: Repository
    should_start: bool


@dataclass
class _IndexingLock:
    last_progress_at: float
    last_db_write_at: float = 0.0
    last_stage: str = ""


def compute_tree_sha(files: dict[str, str]) -> str:
    if not files:
        return ""
    pairs = sorted(f"{k}:{v}" for k, v in files.items())
    digest = hashlib.sha256("|".join(pairs).encode("utf-8")).digest()
    return base64.b64encode(digest).decode("ascii")


def placeholder_github_id(owner: str, name: str) -> int:
    u = uuid5(_NAMESPACE_URL, f"{owner.lower()}/{name.lower()}")
    msb = struct.unpack(">q", u.bytes[:8])[0]
    return -abs(msb) if msb != 0 else -1


def _is_transient_db_err(exc: Exception) -> bool:
    msg = str(exc).lower()
    return ("connection" in msg and any(k in msg for k in ("closed", "reset", "timeout"))) or "deadlock" in msg


async def persist_chunk_batch(embedder: Embedder, vectors: VectorStore, batch: list[VectorChunk]) -> None:
    if not batch:
        return
    texts = [c.content for c in batch]
    embeddings = await embedder.embed_batch(texts)
    for c, vec in zip(batch, embeddings, strict=True):
        c.embedding = vec
    try:
        await vectors.insert_batch(batch)
    except Exception as exc:
        if _is_transient_db_err(exc):
            await asyncio.sleep(1.0)
            await vectors.insert_batch(batch)
            return
        raise


class RepoIndexer:
    def __init__(
        self,
        repos: RepoStore,
        vectors: VectorStore,
        embedder: Embedder,
        gh_client: GitHubClient,
        max_file_bytes: int,
        code_chunk_size: int,
        sem_chunk_size: int,
        on_repo_ready: Callable[[UUID], None] | None = None,
    ) -> None:
        self._repos = repos
        self._vectors = vectors
        self._embedder = embedder
        self._gh = gh_client
        self._max_file_bytes = max_file_bytes
        self._code_chunk_size = code_chunk_size
        self._sem_chunk_size = sem_chunk_size
        self._on_repo_ready = on_repo_ready

        self._job_sem = asyncio.Semaphore(4)
        self._prepare_lock = asyncio.Lock()
        self._active_locks: dict[UUID, _IndexingLock] = {}
        self._analyze_tasks: set[str] = set()
        self._bg_tasks: set[asyncio.Task] = set()

    def is_active(self, repo_id: UUID) -> bool:
        lock = self._active_locks.get(repo_id)
        if lock is None:
            return False
        if time.monotonic() - lock.last_progress_at > INDEX_LOCK_TIMEOUT:
            self._active_locks.pop(repo_id, None)
            return False
        return True

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def prepare_analyze(self, user_id: UUID, owner: str, name: str, force: bool) -> AnalyzeDecision:
        async with self._prepare_lock:
            try:
                existing = await self._repos.find_by_user_and_owner_name(user_id, owner, name)
                if existing.index_status == IndexStatus.READY and not force:
                    return AnalyzeDecision(repo=existing, should_start=False)
                recent = existing.updated_at is not None and (
                    datetime.now(timezone.utc) - existing.updated_at
                ).total_seconds() < 600
                if existing.index_status == IndexStatus.INDEXING and (recent or self.is_active(existing.id)):
                    return AnalyzeDecision(repo=existing, should_start=False)
                return AnalyzeDecision(repo=existing, should_start=True)
            except NotFoundError:
                pass

            repo = Repository(
                id=uuid4(),
                user_id=user_id,
                source_type=SourceType.GITHUB_REPO,
                github_repo_id=placeholder_github_id(owner, name),
                owner=owner,
                name=name,
                full_name=f"{owner}/{name}",
                default_branch="main",
                index_status=IndexStatus.INDEXING,
                indexing_stage="creating",
                indexing_detail="Creating repo row...",
            )
            await self._repos.insert(repo)
            return AnalyzeDecision(repo=repo, should_start=True)

    def analyze_and_index_async(self, user_id: UUID, owner: str, name: str, placeholder_id: UUID, force: bool) -> None:
        task_key = f"{user_id}:{owner.lower()}/{name.lower()}"
        if task_key in self._analyze_tasks:
            return
        self._analyze_tasks.add(task_key)
        self._spawn(self._run_analyze(task_key, user_id, owner, name, placeholder_id, force))

    async def _run_analyze(
        self, task_key: str, user_id: UUID, owner: str, name: str, placeholder_id: UUID, force: bool
    ) -> None:
        try:
            meta = await self._gh.get_repository(owner, name)
            try:
                repo = await self._repos.find_by_user_and_github_id(user_id, meta.id)
            except NotFoundError:
                repo = await self._repos.find_by_id_and_user(placeholder_id, user_id)

            repo.github_repo_id = meta.id
            repo.owner = owner
            repo.name = name
            repo.full_name = meta.full_name or f"{owner}/{name}"
            repo.is_private = meta.private
            repo.default_branch = meta.default_branch
            repo.language = meta.language
            repo.html_url = meta.html_url
            repo.description = meta.description
            if force:
                repo.tree_sha = None
                repo.indexed_files_json = None
            repo.index_status = IndexStatus.INDEXING
            repo.indexing_stage = "fetching"
            repo.indexing_detail = "Fetching file list..."
            repo.files_total = repo.files_processed = 0
            repo.chunk_count = repo.chunks_total = repo.chunks_processed = 0
            repo.error_message = None

            await self._repos.update(repo)
            if placeholder_id != repo.id:
                await self._repos.delete_by_id(placeholder_id)
            self.index_async(repo.id, user_id, force)
        except Exception as exc:
            logger.error("github analyze failed owner=%s name=%s err=%s", owner, name, exc)
            try:
                await self._repos.mark_failed(placeholder_id, str(exc))
            except Exception:
                pass
        finally:
            self._analyze_tasks.discard(task_key)

    async def start_reindex(self, repo_id: UUID, user_id: UUID) -> Repository:
        repo = await self._repos.find_by_id_and_user(repo_id, user_id)
        if SourceType.effective(repo.source_type) != SourceType.GITHUB_REPO:
            raise ValueError("uploaded files cannot be re-indexed from GitHub; upload a new file instead")
        if self.is_active(repo_id) or repo.index_status == IndexStatus.INDEXING:
            return repo

        repo.index_status = IndexStatus.INDEXING
        repo.files_processed = repo.files_total = 0
        repo.chunk_count = repo.chunks_total = repo.chunks_processed = 0
        repo.indexing_stage = "fetching"
        repo.indexing_detail = "Starting..."
        repo.error_message = None
        await self._repos.update(repo)
        self.index_async(repo_id, user_id, False)
        return repo

    def index_async(self, repo_id: UUID, user_id: UUID, force: bool) -> None:
        if self.is_active(repo_id):
            return
        lock = _IndexingLock(last_progress_at=time.monotonic())
        self._active_locks[repo_id] = lock
        self._spawn(self._run_index(repo_id, user_id, force, lock))

    async def _run_index(self, repo_id: UUID, user_id: UUID, force: bool, lock: _IndexingLock) -> None:
        async with self._job_sem:
            try:
                await self._do_index(repo_id, user_id, force, lock)
            except Exception as exc:
                logger.error("repo indexing failed repo_id=%s err=%s", repo_id, exc)
                try:
                    await self._repos.mark_failed(repo_id, str(exc))
                except Exception:
                    pass
            finally:
                if self._active_locks.get(repo_id) is lock:
                    self._active_locks.pop(repo_id, None)

    async def _do_index(self, repo_id: UUID, user_id: UUID, force: bool, lock: _IndexingLock) -> None:
        repo = await self._repos.find_by_id(repo_id)
        prev_files: dict[str, str] = {}
        prev_tree_sha = ""
        if not force:
            if repo.indexed_files_json:
                try:
                    prev_files = json.loads(repo.indexed_files_json)
                except Exception:
                    prev_files = {}
            prev_tree_sha = repo.tree_sha or ""

        tree = await self._gh.get_repo_tree(repo.owner, repo.name, repo.default_branch)
        current_files: dict[str, str] = {}
        eligible_bytes = 0
        skipped_bytes = 0
        for entry in tree:
            if entry.type != "blob":
                continue
            if not is_eligible_code_file(entry.path, entry.size, self._max_file_bytes):
                skipped_bytes += entry.size
                continue
            eligible_bytes += entry.size
            current_files[entry.path] = entry.sha

        current_tree_sha = compute_tree_sha(current_files)
        if not force and prev_tree_sha and prev_tree_sha == current_tree_sha:
            repo.files_processed = len(prev_files)
            repo.files_total = len(prev_files)
            repo.index_status = IndexStatus.READY
            repo.indexing_stage = "done"
            repo.indexing_detail = "Indexing complete"
            await self._repos.update(repo)
            return

        if force:
            await self._vectors.delete_by_repo(user_id, repo_id)

        to_fetch: list[str] = []
        to_delete: list[str] = []
        for path_str, sha in current_files.items():
            prev_sha = prev_files.get(path_str)
            if prev_sha is None:
                to_fetch.append(path_str)
            elif prev_sha != sha:
                to_fetch.append(path_str)
                to_delete.append(path_str)
        for prev_path in prev_files:
            if prev_path not in current_files:
                to_delete.append(prev_path)

        await self._update_progress(repo_id, lock, "fetching", "Fetching repository files...", 0, len(current_files), 0, 0, True)
        if to_delete:
            await self._vectors.delete_by_file_paths(user_id, repo_id, to_delete)

        if to_fetch:
            await self._stream_fetch_and_embed(
                repo, user_id, to_fetch, len(current_files), eligible_bytes, skipped_bytes, lock
            )

        total_vectors = await self._vectors.count_by_repo(user_id, repo_id)
        await self._update_progress(
            repo_id, lock, "saving", "Finalizing repository index...",
            len(current_files), len(current_files), total_vectors, total_vectors, True,
        )

        repo.tree_sha = current_tree_sha
        repo.indexed_files_json = json.dumps(current_files)
        repo.files_total = len(current_files)
        repo.files_processed = len(current_files)
        repo.chunk_count = total_vectors
        repo.chunks_total = total_vectors
        repo.chunks_processed = total_vectors
        repo.indexed_at = datetime.now(timezone.utc)
        repo.index_status = IndexStatus.READY
        repo.indexing_stage = "done"
        repo.indexing_detail = "Indexing complete"
        repo.error_message = None
        await self._repos.update(repo)

        if self._on_repo_ready is not None:
            self._on_repo_ready(repo_id)

    async def _stream_fetch_and_embed(
        self,
        repo: Repository,
        user_id: UUID,
        files_to_fetch: list[str],
        total_files: int,
        eligible_bytes: int,
        skipped_bytes: int,
        lock: _IndexingLock,
    ) -> None:
        target_set = set(files_to_fetch)
        files_done = 0
        total_chunks = 0
        embedded_chunks = 0
        batch_buf: list[VectorChunk] = []
        embed_sem = asyncio.Semaphore(PARALLEL_EMBED_BATCHES)
        embed_tasks: list[asyncio.Task] = []

        async def _persist(batch: list[VectorChunk]) -> None:
            nonlocal embedded_chunks
            async with embed_sem:
                await persist_chunk_batch(self._embedder, self._vectors, batch)
                embedded_chunks += len(batch)
                await self._update_progress(
                    repo.id, lock, "embedding",
                    f"Embedded {embedded_chunks}/{total_chunks} chunks...",
                    files_done, total_files, embedded_chunks, total_chunks, False,
                )

        async def _enqueue(chunks: list[VectorChunk]) -> None:
            nonlocal total_chunks, batch_buf
            if not chunks:
                return
            total_chunks += len(chunks)
            batch_buf.extend(chunks)
            while len(batch_buf) >= VECTOR_BATCH_SIZE:
                ready = batch_buf[:VECTOR_BATCH_SIZE]
                batch_buf = batch_buf[VECTOR_BATCH_SIZE:]
                embed_tasks.append(asyncio.create_task(_persist(ready)))
            await self._update_progress(
                repo.id, lock, "embedding",
                f"Streaming & embedding ({files_done}/{total_files} files)...",
                files_done, total_files, embedded_chunks, total_chunks, False,
            )

        prefer_raw_cdn = (
            not repo.is_private
            and len(files_to_fetch) <= 20
            and skipped_bytes > 2_000_000
            and skipped_bytes > eligible_bytes * 4
        )
        zipball_ok = False
        if len(files_to_fetch) >= ZIPBALL_FILE_THRESHOLD and not prefer_raw_cdn:
            try:
                async def _on_file(p: str, content: str) -> None:
                    nonlocal files_done
                    files_done += 1
                    await _enqueue(self._chunk_repo_file(user_id, str(repo.id), p, content))

                await self._gh.stream_repo_zipball(
                    repo.owner, repo.name, repo.default_branch, self._max_file_bytes,
                    lambda p, sz: p in target_set and is_eligible_code_file(p, sz, self._max_file_bytes),
                    _on_file,
                )
                zipball_ok = True
            except Exception as exc:
                logger.warning("zipball stream failed, falling back to per-file fetch: %s", exc)

        if not zipball_ok:
            fetch_sem = asyncio.Semaphore(PARALLEL_FETCH_WORKERS)

            async def _fetch_one(fp: str) -> None:
                nonlocal files_done
                async with fetch_sem:
                    try:
                        if not repo.is_private:
                            content = await self._gh.get_raw_file_content(repo.owner, repo.name, repo.default_branch, fp)
                        else:
                            await self._gh.pause_for_rate_limit()
                            content = await self._gh.get_file_content(repo.owner, repo.name, fp)
                    except Exception:
                        content = ""
                    files_done += 1
                    if content:
                        await _enqueue(self._chunk_repo_file(user_id, str(repo.id), fp, content))

            await asyncio.gather(*[_fetch_one(fp) for fp in files_to_fetch])

        if batch_buf:
            embed_tasks.append(asyncio.create_task(_persist(batch_buf)))
        if embed_tasks:
            await asyncio.gather(*embed_tasks)

    def _chunk_repo_file(self, user_id: UUID, repo_id: str, file_path: str, content: str) -> list[VectorChunk]:
        if is_iac_repo_path(file_path):
            blocks = extract_iac_from_string(content, file_path)
            if blocks:
                chunks = chunk_sections(user_id, repo_id, SourceType.IAC, file_path, blocks, self._sem_chunk_size)
                for c in chunks:
                    c.metadata["sourceType"] = SourceType.GITHUB_REPO.value
                return chunks
        return chunk_code_file(user_id, repo_id, file_path, content, self._code_chunk_size)

    async def _update_progress(
        self,
        repo_id: UUID,
        lock: _IndexingLock,
        stage: str,
        detail: str,
        files_done: int,
        files_total: int,
        chunks_done: int,
        chunks_total: int,
        force: bool,
    ) -> None:
        now = time.monotonic()
        lock.last_progress_at = now
        stage_changed = bool(stage and stage != lock.last_stage)
        if not force and not stage_changed and (now - lock.last_db_write_at) < STATUS_UPDATE_THROTTLE:
            return
        lock.last_db_write_at = now
        if stage:
            lock.last_stage = stage
        try:
            await self._repos.update_progress(
                repo_id, stage, detail, files_done, files_total, chunks_done, chunks_total
            )
        except Exception:
            pass
