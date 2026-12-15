from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from app.ai.router import build_repo_file_map, parse_indexed_files
from app.ai.streamer import StreamContext
from app.api.middleware import error_response, workspace_id_from
from app.db.pool import NotFoundError
from app.models import ChatMessageRequest, IndexStatus, SourceType


def build_chat_router(repos, chats, streamer) -> APIRouter:
    router = APIRouter(prefix="/api/chat", tags=["chat"])

    @router.post("/sessions")
    async def create_session(request: Request):
        try:
            body = await request.json()
        except Exception:
            return error_response(400, "repositoryId is required")

        raw_repo_id = (body or {}).get("repositoryId")
        if not raw_repo_id:
            return error_response(400, "repositoryId is required")
        try:
            repo_id = UUID(str(raw_repo_id))
        except ValueError:
            return error_response(400, "repositoryId is required")

        ws_id = workspace_id_from(request)
        try:
            repo = await repos.find_by_id_and_user(repo_id, ws_id)
        except NotFoundError:
            return error_response(404, "Repository not found")
        if repo.index_status != IndexStatus.READY:
            return error_response(400, "Source must be indexed before chatting")

        title = str((body or {}).get("title") or "").strip() or f"Chat with {repo.full_name}"
        session = await chats.create_session(ws_id, repo.id, title)

        repo_ver = repo.tree_sha if repo.tree_sha else (repo.indexed_at.isoformat() if repo.indexed_at else "v0")
        indexed_files = parse_indexed_files(repo.indexed_files_json)
        streamer.put_session_context(
            ws_id,
            session.id,
            StreamContext(
                user_id=ws_id,
                session_id=session.id,
                repository_id=repo.id,
                repository_name=repo.full_name,
                repository_version=repo_ver,
                source_type=SourceType.effective(repo.source_type),
                indexed_files=indexed_files,
                repo_file_map=build_repo_file_map(indexed_files, 2200),
            ),
        )
        return session.model_dump(mode="json")

    @router.get("/sessions")
    async def list_sessions(request: Request):
        raw_id = (request.query_params.get("repositoryId") or "").strip()
        try:
            repo_id = UUID(raw_id)
        except ValueError:
            return error_response(400, "Valid repositoryId is required")
        ws_id = workspace_id_from(request)
        try:
            await repos.find_by_id_and_user(repo_id, ws_id)
        except NotFoundError:
            return error_response(404, "Repository not found")
        sessions = await chats.list_sessions(ws_id, repo_id)
        return [s.model_dump(mode="json") for s in sessions]

    @router.get("/sessions/{session_id}")
    async def get_messages(session_id: str, request: Request):
        try:
            sid = UUID(session_id)
        except ValueError:
            return error_response(400, "Invalid session ID")
        ws_id = workspace_id_from(request)
        try:
            await chats.verify_session_owned(ws_id, sid)
        except NotFoundError:
            return error_response(404, "Chat session not found")
        msgs = await chats.list_messages(sid)
        return [m.model_dump(mode="json") for m in msgs]

    @router.post("/sessions/{session_id}/messages")
    async def stream_session_message(session_id: str, request: Request):
        try:
            sid = UUID(session_id)
        except ValueError:
            return error_response(400, "Invalid session ID")
        try:
            body = await request.json()
            req = ChatMessageRequest.model_validate(body or {})
        except Exception:
            return error_response(400, "content is required")
        if not req.content.strip():
            return error_response(400, "content is required")
        return _sse_response(streamer.stream_events(workspace_id_from(request), sid, req))

    @router.post("/messages/stream")
    async def stream_message(request: Request):
        try:
            body = await request.json()
            req = ChatMessageRequest.model_validate(body or {})
        except Exception:
            return error_response(400, "content is required")
        if not req.content.strip():
            return error_response(400, "content is required")
        if req.sessionId is None:
            return error_response(400, "sessionId is required")
        return _sse_response(streamer.stream_events(workspace_id_from(request), req.sessionId, req))

    return router


def _sse_response(gen) -> StreamingResponse:
    return StreamingResponse(
        gen,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )
