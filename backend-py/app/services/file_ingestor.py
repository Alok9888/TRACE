from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import posixpath
import struct
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timezone
from uuid import UUID, uuid4

from fastapi import UploadFile

from app.db.pool import NotFoundError
from app.db.repo_store import RepoStore
from app.db.vector_store import VectorStore
from app.models import IndexStatus, Repository, SourceType
from app.services.chunkers import chunk_sections, strip_nulls
from app.services.embeddings import Embedder
from app.services.extractors import DocumentExtractor, default_extractors
from app.services.repo_indexer import PARALLEL_EMBED_BATCHES, VECTOR_BATCH_SIZE, persist_chunk_batch

logger = logging.getLogger("trace.file_ingestor")

PDF_MAGIC = b"%PDF-"
ZIP_MAGIC = b"PK\x03\x04"


class FileIngestor:
    def __init__(
        self,
        repos: RepoStore,
        vectors: VectorStore,
        embedder: Embedder,
        max_bytes: int,
        sem_chunk_size: int,
        on_ready: Callable[[UUID], None] | None = None,
    ) -> None:
        self._repos = repos
        self._vectors = vectors
        self._embedder = embedder
        self._extractors = default_extractors()
        self._max_bytes = max_bytes
        self._sem_chunk_size = sem_chunk_size
        self._on_ready = on_ready
        self._job_sem = asyncio.Semaphore(4)
        self._bg_tasks: set[asyncio.Task] = set()

    async def ingest(self, workspace_id: UUID, upload: UploadFile) -> Repository:
        filename = upload.filename or ""
        content_type = upload.content_type or ""
        extractor = self._resolve_extractor(filename, content_type)
        source_type = extractor.source_type
        clean_name = _sanitize_filename(filename, source_type)

        fd, tmp_path = tempfile.mkstemp(prefix="trace-upload-", suffix=".tmp")
        cleanup_tmp = True
        try:
            hasher = hashlib.sha256()
            header = bytearray()
            total = 0
            with os.fdopen(fd, "wb") as dst:
                while True:
                    chunk = await upload.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > self._max_bytes:
                        raise ValueError("file exceeds the 20 MB upload size limit")
                    if len(header) < 16:
                        header.extend(chunk[: 16 - len(header)])
                    hasher.update(chunk)
                    dst.write(chunk)

            if total == 0:
                raise ValueError("uploaded file is empty")
            _validate_magic(bytes(header), source_type)
            sha_hex = hasher.hexdigest()

            try:
                return await self._repos.find_ready_by_dedup(workspace_id, sha_hex, source_type)
            except NotFoundError:
                pass

            lang = _language_label(source_type, clean_name)
            desc = _format_desc(source_type, total, 0)
            source = Repository(
                id=uuid4(),
                user_id=workspace_id,
                source_type=source_type,
                github_repo_id=_random_synthetic_id(),
                owner=source_type.value,
                name=_strip_ext(clean_name),
                full_name=clean_name,
                is_private=True,
                default_branch="document",
                language=lang,
                description=desc,
                file_name=clean_name,
                file_size_bytes=total,
                storage_key=f"{source_type.value.lower()}:{sha_hex[:24]}",
                tree_sha=sha_hex,
                index_status=IndexStatus.INDEXING,
                indexing_stage="fetching",
                indexing_detail=_initial_stage_detail(source_type),
            )
            await self._repos.insert(source)

            cleanup_tmp = False
            task = asyncio.create_task(
                self._process_async(source.id, workspace_id, extractor, source_type, clean_name, total, tmp_path)
            )
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
            return source
        finally:
            if cleanup_tmp and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    async def _process_async(
        self,
        source_id: UUID,
        workspace_id: UUID,
        extractor: DocumentExtractor,
        source_type: SourceType,
        file_name: str,
        file_size: int,
        tmp_path: str,
    ) -> None:
        async with self._job_sem:
            start = time.monotonic()
            try:
                await self._repos.update_progress(
                    source_id, "fetching", _initial_stage_detail(source_type), 0, 0, 0, 0
                )
                sections = await asyncio.to_thread(extractor.extract, tmp_path, file_name)
                if not sections:
                    await self._repos.mark_failed(source_id, f"no extractable content was found in {file_name}")
                    return

                unit_count = len(sections)
                await self._repos.update_progress(
                    source_id,
                    "chunking",
                    f"Segmenting {unit_count} {_unit_noun(source_type, unit_count)} into semantic chunks...",
                    unit_count,
                    unit_count,
                    0,
                    0,
                )

                chunks = await asyncio.to_thread(
                    chunk_sections, workspace_id, str(source_id), source_type, file_name, sections, self._sem_chunk_size
                )
                if not chunks:
                    await self._repos.mark_failed(source_id, f"no indexable text segments could be extracted from {file_name}")
                    return

                await self._repos.update_progress(
                    source_id, "embedding", f"Embedding {len(chunks)} chunks...", unit_count, unit_count, 0, len(chunks)
                )

                embedded = 0
                sem = asyncio.Semaphore(PARALLEL_EMBED_BATCHES)

                async def _persist(batch):
                    nonlocal embedded
                    async with sem:
                        await persist_chunk_batch(self._embedder, self._vectors, batch)
                        embedded += len(batch)
                        await self._repos.update_progress(
                            source_id,
                            "embedding",
                            f"Embedded {embedded}/{len(chunks)} chunks...",
                            unit_count,
                            unit_count,
                            embedded,
                            len(chunks),
                        )

                await asyncio.gather(
                    *[_persist(chunks[s : s + VECTOR_BATCH_SIZE]) for s in range(0, len(chunks), VECTOR_BATCH_SIZE)]
                )

                await self._repos.update_progress(
                    source_id, "saving", "Finalizing vector index...", unit_count, unit_count, len(chunks), len(chunks)
                )

                repo = await self._repos.find_by_id(source_id)
                repo.page_count = unit_count
                repo.files_total = unit_count
                repo.files_processed = unit_count
                repo.chunk_count = len(chunks)
                repo.chunks_total = len(chunks)
                repo.chunks_processed = len(chunks)
                repo.description = _format_desc(source_type, file_size, unit_count)
                repo.indexed_at = datetime.now(timezone.utc)
                repo.index_status = IndexStatus.READY
                repo.indexing_stage = "done"
                repo.indexing_detail = "Indexing complete"
                repo.error_message = None
                await self._repos.update(repo)

                if self._on_ready is not None:
                    self._on_ready(source_id)
                logger.info(
                    "file ingestion complete source=%s type=%s units=%d chunks=%d ms=%d",
                    source_id, source_type.value, unit_count, len(chunks), int((time.monotonic() - start) * 1000),
                )
            except Exception as exc:
                logger.error("file ingestion failed source=%s err=%s", source_id, exc)
                try:
                    await self._repos.mark_failed(source_id, str(exc))
                except Exception:
                    pass
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass

    def _resolve_extractor(self, filename: str, content_type: str) -> DocumentExtractor:
        for ex in self._extractors:
            if ex.supports(filename, content_type):
                return ex
        raise ValueError(
            "unsupported file format. Supported formats: PDF (.pdf), Jupyter Notebook (.ipynb), "
            "EPUB (.epub), and IaC/CI configs (.tf, Dockerfile, .yml/.yaml)"
        )


def _validate_magic(head: bytes, st: SourceType) -> None:
    if st == SourceType.PDF and not head.startswith(PDF_MAGIC):
        raise ValueError("uploaded file is not a valid PDF document (invalid PDF header)")
    if st == SourceType.EPUB and not head.startswith(ZIP_MAGIC):
        raise ValueError("uploaded file is not a valid EPUB archive (invalid ZIP header)")
    if st == SourceType.NOTEBOOK:
        trimmed = head.lstrip(b"\xef\xbb\xbf \t\r\n")
        if not trimmed.startswith(b"{"):
            raise ValueError("uploaded file is not a valid Jupyter Notebook (.ipynb JSON expected)")


def _random_synthetic_id() -> int:
    u = uuid4()
    msb = struct.unpack(">q", u.bytes[:8])[0]
    return -abs(msb) if msb != 0 else -1


def _sanitize_filename(raw: str, st: SourceType) -> str:
    if not raw.strip():
        return {
            SourceType.PDF: "document.pdf",
            SourceType.NOTEBOOK: "notebook.ipynb",
            SourceType.EPUB: "book.epub",
            SourceType.IAC: "config.tf",
        }.get(st, "document.txt")
    base = strip_nulls(posixpath.basename(raw.replace("\\", "/"))).strip()
    if not base or base in (".", "/"):
        return "document"
    return base[:240]


def _strip_ext(file_name: str) -> str:
    if file_name.lower() == "dockerfile":
        return file_name
    dot = file_name.rfind(".")
    if dot > 0:
        stem = file_name[:dot].strip()
        if stem:
            return stem[:180]
    return file_name[:180]


def _language_label(st: SourceType, file_name: str) -> str:
    if st == SourceType.PDF:
        return "PDF"
    if st == SourceType.NOTEBOOK:
        return "Jupyter"
    if st == SourceType.EPUB:
        return "EPUB"
    if st == SourceType.IAC:
        low = file_name.lower()
        if low.endswith(".tf"):
            return "Terraform"
        if "dockerfile" in low:
            return "Docker"
        if "compose" in low:
            return "Compose"
        return "YAML"
    return "Document"


def _initial_stage_detail(st: SourceType) -> str:
    return {
        SourceType.PDF: "Extracting PDF pages...",
        SourceType.NOTEBOOK: "Streaming notebook cells (skipping binary outputs)...",
        SourceType.IAC: "Parsing infrastructure blocks...",
        SourceType.EPUB: "Extracting EPUB chapters in spine order...",
    }.get(st, "Extracting document content...")


def _unit_noun(st: SourceType, count: int) -> str:
    singular, plural = {
        SourceType.PDF: ("page", "pages"),
        SourceType.NOTEBOOK: ("cell", "cells"),
        SourceType.IAC: ("block", "blocks"),
        SourceType.EPUB: ("chapter", "chapters"),
    }.get(st, ("section", "sections"))
    return singular if count == 1 else plural


def _format_desc(st: SourceType, size_bytes: int, units: int) -> str:
    if size_bytes >= 1024 * 1024:
        sz = f"{size_bytes / (1024 * 1024):.1f} MB"
    else:
        sz = f"{max(1, (size_bytes + 512) // 1024)} KB"
    label = {
        SourceType.PDF: "PDF document",
        SourceType.NOTEBOOK: "Jupyter notebook",
        SourceType.IAC: "IaC / CI config",
        SourceType.EPUB: "EPUB book",
    }.get(st, "Document")
    if units > 0:
        return f"{label} · {units} {_unit_noun(st, units)} · {sz}"
    return f"{label} · {sz}"
