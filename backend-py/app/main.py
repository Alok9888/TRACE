from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Response
from fastapi.responses import PlainTextResponse

from app.ai.streamer import ChatStreamer
from app.api.chat import build_chat_router
from app.api.mcp import build_mcp_router
from app.api.middleware import StripTrailingSlashMiddleware, TraceCORSMiddleware, WorkspaceMiddleware, set_no_store
from app.api.repos import build_repos_router
from app.api.sources import build_sources_router
from app.config import Settings, load_settings
from app.db.chat_store import ChatStore
from app.db.mcp_key_store import McpKeyStore
from app.db.pool import create_pool, ensure_schema
from app.db.repo_store import RepoStore
from app.db.vector_store import VectorStore
from app.services.embeddings import CloudflareEmbedder
from app.services.file_ingestor import FileIngestor
from app.services.github_client import GitHubClient
from app.services.mcp_service import McpAuthService, McpServer, PostgresSourceBackend
from app.services.repo_indexer import RepoIndexer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
logger = logging.getLogger("trace.main")


@dataclass
class AppDeps:
    settings: Settings
    repos: Any = None
    chats: Any = None
    repo_indexer: Any = None
    file_ingestor: Any = None
    streamer: Any = None
    mcp_auth: Any = None
    mcp_server: Any = None


def create_app(deps: AppDeps | None = None) -> FastAPI:
    settings = deps.settings if deps is not None else load_settings()

    if deps is not None:
        app = FastAPI(title="TRACE Backend (FastAPI + LangGraph)", docs_url=None, redoc_url=None)
        _wire_app(app, deps)
        return app

    # Runtime container populated during FastAPI lifespan
    box: dict[str, Any] = {}

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        pool = await create_pool(settings)
        repo_store = RepoStore(pool)
        chat_store = ChatStore(pool)
        mcp_key_store = McpKeyStore(pool)
        vector_store = VectorStore(pool, settings.vector_table)

        embedder = CloudflareEmbedder(settings.cloudflare_account_id, settings.cloudflare_api_token)
        gh_client = GitHubClient(settings.github_token, settings.github_api_delay_ms)
        streamer = ChatStreamer(settings, chat_store, vector_store, embedder)
        repo_indexer = RepoIndexer(
            repo_store,
            vector_store,
            embedder,
            gh_client,
            settings.max_file_bytes,
            settings.code_chunk_size,
            settings.semantic_chunk_size,
            streamer.invalidate_repository,
        )
        file_ingestor = FileIngestor(
            repo_store,
            vector_store,
            embedder,
            settings.max_upload_bytes,
            settings.semantic_chunk_size,
            streamer.invalidate_repository,
        )
        mcp_auth = McpAuthService(mcp_key_store)
        mcp_server = McpServer(PostgresSourceBackend(repo_store, vector_store, embedder))

        box["deps"] = AppDeps(
            settings=settings,
            repos=repo_store,
            chats=chat_store,
            repo_indexer=repo_indexer,
            file_ingestor=file_ingestor,
            streamer=streamer,
            mcp_auth=mcp_auth,
            mcp_server=mcp_server,
        )
        _wire_app(_app, box["deps"])

        async def _warmup() -> None:
            await asyncio.gather(
                ensure_schema(pool, settings.vector_table),
                embedder.warm_up(),
                streamer.warm_up_groq(),
                return_exceptions=True,
            )

        warmup_task = asyncio.create_task(_warmup())
        logger.info("TRACE FastAPI+LangGraph backend listening port=%d table=%s", settings.port, settings.vector_table)
        try:
            yield
        finally:
            warmup_task.cancel()
            await asyncio.gather(embedder.close(), gh_client.close(), pool.close(), return_exceptions=True)

    app = FastAPI(title="TRACE Backend (FastAPI + LangGraph)", lifespan=lifespan, docs_url=None, redoc_url=None)
    _install_middlewares_and_health(app, settings)
    return app


def _install_middlewares_and_health(app: FastAPI, settings: Settings) -> None:
    if getattr(app.state, "_trace_base_wired", False):
        return
    app.state._trace_base_wired = True
    # Starlette executes middlewares in reverse registration order:
    # StripTrailingSlash -> CORS -> Workspace -> Route
    app.add_middleware(WorkspaceMiddleware)
    app.add_middleware(TraceCORSMiddleware, allowed_origins=settings.cors_allowed_origins)
    app.add_middleware(StripTrailingSlashMiddleware)

    @app.get("/health")
    async def health(response: Response):
        set_no_store(response)
        return {"status": "ok"}

    @app.get("/api/health")
    async def api_health():
        return PlainTextResponse("TRACE backend is running!")

    @app.get("/actuator/health")
    async def actuator_health():
        return {"status": "UP"}


def _wire_app(app: FastAPI, deps: AppDeps) -> None:
    if not getattr(app.state, "_trace_base_wired", False):
        _install_middlewares_and_health(app, deps.settings)
        app.state._trace_base_wired = True

    app.include_router(build_repos_router(deps.repos, deps.repo_indexer))
    app.include_router(build_sources_router(deps.file_ingestor))
    app.include_router(build_chat_router(deps.repos, deps.chats, deps.streamer))
    app.include_router(build_mcp_router(deps.mcp_auth, deps.mcp_server))


app = create_app()
