from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

import httpx
from langchain_core.messages import BaseMessage
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_groq import ChatGroq

from app.ai.graph import build_retrieval_graph
from app.ai.router import (
    GenerationConfig,
    QueryTier,
    build_repo_file_map,
    classify_query,
    parse_generation_config,
    parse_indexed_files,
    short_hash,
)
from app.cache import TTLLRUCache
from app.config import Settings
from app.db.chat_store import ChatStore, PendingMessage
from app.db.pool import NotFoundError
from app.db.vector_store import VectorStore
from app.models import (
    ChatMessageRequest,
    ChatMessageResponse,
    Citation,
    IndexStatus,
    MessageRole,
    SourceType,
)
from app.services.embeddings import Embedder

logger = logging.getLogger("trace.streamer")

FIRST_TOKEN_TIMEOUT = 6.0
CHAT_STREAM_TIMEOUT = 60.0
HEARTBEAT_INTERVAL = 4.0
COOLDOWN_429 = 300.0
COOLDOWN_503 = 60.0
COOLDOWN_TIMEOUT = 60.0
COOLDOWN_404 = 1800.0


@dataclass
class StreamContext:
    user_id: UUID
    session_id: UUID
    repository_id: UUID
    repository_name: str
    repository_version: str
    source_type: SourceType
    indexed_files: list[str]
    repo_file_map: str


@dataclass
class _CachedAnswer:
    answer: str
    citations: list[Citation]
    model_name: str
    provider: str
    used_fallback: bool


class _ProviderError(Exception):
    def __init__(self, status_code: int = 0, message: str = "", is_timeout: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.is_timeout = is_timeout


def _format_sse(event: str, payload: Any) -> str:
    if event == "done" and isinstance(payload, str):
        data = payload
    else:
        data = json.dumps(payload, ensure_ascii=False, default=_json_default)
    return f"event: {event}\ndata: {data}\n\n"


def _json_default(obj: Any) -> Any:
    if isinstance(obj, UUID):
        return str(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"Unserializable type: {type(obj)}")


def _extract_chunk_text(chunk: Any) -> str:
    content = getattr(chunk, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
        return "".join(parts)
    return ""


def _status_code_from_exc(exc: Exception) -> int:
    for attr in ("status_code", "code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    resp = getattr(exc, "response", None)
    if resp is not None and isinstance(getattr(resp, "status_code", None), int):
        return resp.status_code
    msg = str(exc)
    for code in (401, 403, 404, 429, 500, 502, 503):
        if f" {code}" in msg or f"Error code: {code}" in msg or f"HTTP {code}" in msg:
            return code
    return 0


class ChatStreamer:
    """Orchestrates LangGraph adaptive retrieval + LangChain Groq/Gemini SSE streaming."""

    def __init__(
        self,
        settings: Settings,
        chats: ChatStore,
        vectors: VectorStore,
        embedder: Embedder,
    ) -> None:
        self._cfg = settings
        self._chats = chats
        self._vectors = vectors
        self._embedder = embedder
        self._graph = build_retrieval_graph(embedder, vectors)
        self._context_cache: TTLLRUCache[str, StreamContext] = TTLLRUCache(500, 600.0)
        self._qa_cache: TTLLRUCache[str, _CachedAnswer] = TTLLRUCache(500, 600.0)
        self._cooldowns: dict[str, float] = {}
        self._bg_tasks: set[asyncio.Task] = set()

    async def warm_up_groq(self) -> None:
        try:
            async with httpx.AsyncClient(http2=True) as client:
                await client.head("https://api.groq.com", timeout=3.0)
        except Exception:
            pass

    def put_session_context(self, user_id: UUID, session_id: UUID, ctx: StreamContext) -> None:
        self._context_cache.put(f"{user_id}:{session_id}", ctx)

    def invalidate_repository(self, repo_id: UUID) -> None:
        self._context_cache.delete_if(lambda _k, val: val.repository_id == repo_id)

    async def stream_events(
        self,
        user_id: UUID,
        session_id: UUID,
        req: ChatMessageRequest,
    ) -> AsyncIterator[str]:
        """Yields Server-Sent Event frames matching client/lib/stream-chat.ts 1:1."""
        queue: asyncio.Queue[str | None] = asyncio.Queue()

        async def _heartbeat(stop_evt: asyncio.Event) -> None:
            while not stop_evt.is_set():
                try:
                    await asyncio.wait_for(stop_evt.wait(), timeout=HEARTBEAT_INTERVAL)
                    return
                except asyncio.TimeoutError:
                    await queue.put(": keepalive\n\n")

        stop_hb = asyncio.Event()
        hb_task = asyncio.create_task(_heartbeat(stop_hb))
        worker_task = asyncio.create_task(self._produce_stream(queue, stop_hb, user_id, session_id, req))

        try:
            await queue.put(": connected\n\n")
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item
        finally:
            stop_hb.set()
            hb_task.cancel()
            if not worker_task.done():
                worker_task.cancel()

    async def _produce_stream(
        self,
        queue: asyncio.Queue[str | None],
        stop_hb: asyncio.Event,
        user_id: UUID,
        session_id: UUID,
        req: ChatMessageRequest,
    ) -> None:
        async def send_event(name: str, payload: Any) -> None:
            await queue.put(_format_sse(name, payload))

        async def send_error_and_done(payload: dict[str, Any]) -> None:
            stop_hb.set()
            await send_event("error", payload)
            await send_event("done", "[DONE]")

        try:
            question = (req.content or "").strip()
            gen_cfg = parse_generation_config(req)
            tier = classify_query(question)

            # Fetch recent history in parallel with session context / pre-embedding
            history_task = asyncio.create_task(self._load_recent_history(session_id))
            pre_embed_task: asyncio.Task[list[float] | None] | None = None

            stream_ctx, cached = self._context_cache.get(f"{user_id}:{session_id}")
            if not cached or stream_ctx is None:
                if tier != QueryTier.TRIVIAL:
                    pre_embed_task = asyncio.create_task(self._safe_pre_embed(question))
                try:
                    summary = await self._chats.find_session_with_repo(session_id, user_id)
                except NotFoundError:
                    await send_error_and_done({"type": "error", "message": "Chat session not found"})
                    return
                if summary.index_status != IndexStatus.READY:
                    await send_error_and_done({"type": "error", "message": "Source is not ready for chat"})
                    return

                repo_ver = (
                    summary.tree_sha
                    if summary.tree_sha
                    else (summary.indexed_at.isoformat() if summary.indexed_at else "v0")
                )
                indexed_files = parse_indexed_files(summary.indexed_files_json)
                stream_ctx = StreamContext(
                    user_id=user_id,
                    session_id=summary.session_id,
                    repository_id=summary.repository_id,
                    repository_name=summary.repository_full_name,
                    repository_version=repo_ver,
                    source_type=summary.source_type,
                    indexed_files=indexed_files,
                    repo_file_map=build_repo_file_map(indexed_files, 2200),
                )
                self.put_session_context(user_id, session_id, stream_ctx)

            history = await history_task
            prev_user_msg = ""
            for role, content in reversed(history):
                if role == "user":
                    prev_user_msg = content
                    break

            follow_hash = (
                f"|prev={short_hash(prev_user_msg)}"
                if prev_user_msg and len(question.split()) <= 5 and tier != QueryTier.TRIVIAL
                else ""
            )

            user_msg_id = uuid4()
            user_created_at = datetime.now(timezone.utc)
            user_resp = ChatMessageResponse(
                id=user_msg_id,
                role=MessageRole.USER,
                content=question,
                citations=[],
                createdAt=user_created_at,
            )

            qa_key = (
                f"{stream_ctx.repository_id}:{stream_ctx.repository_version}:"
                f"{gen_cfg.cache_key_segment()}{follow_hash}:{' '.join(question.lower().split())}"
            )
            hit, hit_ok = self._qa_cache.get(qa_key)
            if hit_ok and hit is not None:
                stop_hb.set()
                asst_id = uuid4()
                asst_at = _ensure_after(user_created_at)
                await send_event("user_message", user_resp.model_dump(mode="json"))
                await send_event("token", hit.answer)
                await send_event(
                    "model",
                    {
                        "model": hit.model_name,
                        "provider": hit.provider,
                        "fallback": hit.used_fallback,
                        "cached": True,
                    },
                )
                await send_event(
                    "assistant_message",
                    ChatMessageResponse(
                        id=asst_id,
                        role=MessageRole.ASSISTANT,
                        content=hit.answer,
                        citations=hit.citations,
                        createdAt=asst_at,
                    ).model_dump(mode="json"),
                )
                await send_event("done", "[DONE]")
                self._persist_messages_async(
                    session_id, user_msg_id, user_created_at, question, asst_id, asst_at, hit.answer, hit.citations
                )
                return

            await send_event("user_message", user_resp.model_dump(mode="json"))

            pre_vec = await pre_embed_task if pre_embed_task is not None else None

            # Execute LangGraph adaptive RAG pipeline
            try:
                graph_out = await self._graph.ainvoke(
                    {
                        "user_id": stream_ctx.user_id,
                        "repository_id": stream_ctx.repository_id,
                        "repository_name": stream_ctx.repository_name,
                        "source_type": stream_ctx.source_type,
                        "indexed_files": stream_ctx.indexed_files,
                        "repo_file_map": stream_ctx.repo_file_map,
                        "question": question,
                        "prev_user_msg": prev_user_msg,
                        "history": history,
                        "tier": tier,
                        "gen_cfg": gen_cfg,
                        "pre_embedded_vec": pre_vec,
                    }
                )
            except Exception as exc:
                await send_error_and_done({"type": "error", "message": f"Embedding query failed: {exc}"})
                return

            citations: list[Citation] = graph_out.get("citations") or []
            messages: list[BaseMessage] = graph_out["messages"]
            no_rel: bool = bool(graph_out.get("no_relevant_context"))
            target_max_tokens = self._resolve_target_max_tokens(tier, gen_cfg)

            models = self._select_models_for_tier(tier)
            tried_models: list[str] = []
            reply_parts: list[str] = []
            any_token = False
            saw_quota = False
            ok_model = ""
            ok_provider = ""

            async def emit_token(tok: str) -> None:
                nonlocal any_token
                if not tok:
                    return
                if not any_token:
                    any_token = True
                    stop_hb.set()
                    if no_rel:
                        notice = "No relevant indexed passages found, answering from general context.\n\n"
                        reply_parts.append(notice)
                        await send_event("token", notice)
                reply_parts.append(tok)
                await send_event("token", tok)

            for model_name in models:
                if self._is_in_cooldown(model_name):
                    continue
                tried_models.append(model_name)
                try:
                    await self._stream_groq(
                        model_name, messages, gen_cfg.temperature, target_max_tokens, emit_token
                    )
                    self._cooldowns.pop(model_name, None)
                    ok_model = model_name
                    ok_provider = "Groq"
                    break
                except _ProviderError as pe:
                    if any_token:
                        self._persist_user_only_async(session_id, user_msg_id, user_created_at, question)
                        await send_error_and_done({"type": "error", "message": pe.message})
                        return
                    if pe.status_code == 401:
                        self._persist_user_only_async(session_id, user_msg_id, user_created_at, question)
                        await send_error_and_done(
                            {
                                "type": "error",
                                "code": "GROQ_FATAL",
                                "model": model_name,
                                "triedModels": tried_models,
                                "message": pe.message,
                            }
                        )
                        return
                    if pe.is_timeout:
                        self._put_cooldown(model_name, COOLDOWN_TIMEOUT)
                    elif pe.status_code == 429:
                        saw_quota = True
                        self._put_cooldown(model_name, COOLDOWN_429)
                    elif pe.status_code == 503:
                        self._put_cooldown(model_name, COOLDOWN_503)
                    elif pe.status_code == 404:
                        self._put_cooldown(model_name, COOLDOWN_404)
                    else:
                        break
                except Exception as exc:
                    if any_token:
                        self._persist_user_only_async(session_id, user_msg_id, user_created_at, question)
                        await send_error_and_done({"type": "error", "message": str(exc)})
                        return
                    break

            if not ok_model:
                gemini_model = self._cfg.gemini_chat_model or "gemini-2.5-flash"
                tried_models.append(gemini_model)
                try:
                    await self._stream_gemini(
                        gemini_model, messages, gen_cfg.temperature, target_max_tokens, emit_token
                    )
                    ok_model = gemini_model
                    ok_provider = "Gemini"
                except Exception as exc:
                    self._persist_user_only_async(session_id, user_msg_id, user_created_at, question)
                    code = "AI_ERROR"
                    sc = _status_code_from_exc(exc)
                    if saw_quota or sc == 429:
                        code = "QUOTA_EXCEEDED"
                    elif sc == 503:
                        code = "MODEL_OVERLOADED"
                    await send_error_and_done(
                        {
                            "type": "error",
                            "code": code,
                            "model": gemini_model,
                            "triedModels": tried_models,
                            "message": f"All Groq models and Gemini fallback failed: {exc}",
                        }
                    )
                    return

            stop_hb.set()
            reply_text = "".join(reply_parts)
            if not reply_text:
                reply_text = "I couldn't generate a reply. Please try again."
                await send_event("token", reply_text)

            used_fallback = ok_provider != "Groq" or (len(models) > 0 and ok_model != models[0])
            if any_token and reply_text:
                self._qa_cache.put(
                    qa_key,
                    _CachedAnswer(
                        answer=reply_text,
                        citations=citations,
                        model_name=ok_model,
                        provider=ok_provider,
                        used_fallback=used_fallback,
                    ),
                )

            asst_id = uuid4()
            asst_at = _ensure_after(user_created_at)
            await send_event(
                "model",
                {"model": ok_model, "provider": ok_provider, "fallback": used_fallback},
            )
            await send_event(
                "assistant_message",
                ChatMessageResponse(
                    id=asst_id,
                    role=MessageRole.ASSISTANT,
                    content=reply_text,
                    citations=citations,
                    createdAt=asst_at,
                ).model_dump(mode="json"),
            )
            await send_event("done", "[DONE]")
            self._persist_messages_async(
                session_id, user_msg_id, user_created_at, question, asst_id, asst_at, reply_text, citations
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("unexpected error in SSE stream")
            await send_error_and_done({"type": "error", "message": str(exc)})
        finally:
            stop_hb.set()
            await queue.put(None)

    async def _stream_groq(
        self,
        model_name: str,
        messages: list[BaseMessage],
        temperature: float,
        max_tokens: int,
        emit,
    ) -> None:
        if not self._cfg.groq_api_key:
            raise _ProviderError(status_code=500, message="GROQ_API_KEY is not configured")

        extra_kwargs: dict[str, Any] = {}
        if "gpt-oss" in model_name and self._cfg.groq_reasoning_effort:
            extra_kwargs["reasoning_effort"] = self._cfg.groq_reasoning_effort

        llm = ChatGroq(
            api_key=self._cfg.groq_api_key,
            model=model_name,
            temperature=temperature,
            max_tokens=max_tokens,
            max_retries=0,
            streaming=True,
            model_kwargs=extra_kwargs,
        )

        got_first = False
        aiter = llm.astream(messages).__aiter__()
        deadline = time.monotonic() + CHAT_STREAM_TIMEOUT

        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _ProviderError(is_timeout=True, message="Groq stream timed out")
                wait_for = min(FIRST_TOKEN_TIMEOUT, remaining) if not got_first else remaining
                try:
                    chunk = await asyncio.wait_for(aiter.__anext__(), timeout=wait_for)
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError as exc:
                    msg = "Groq first-token timeout after 6s" if not got_first else "Groq stream timed out"
                    raise _ProviderError(is_timeout=True, message=msg) from exc

                tok = _extract_chunk_text(chunk)
                if tok:
                    got_first = True
                    await emit(tok)
        except _ProviderError:
            raise
        except Exception as exc:
            sc = _status_code_from_exc(exc)
            raise _ProviderError(status_code=sc, message=str(exc)) from exc

    async def _stream_gemini(
        self,
        model_name: str,
        messages: list[BaseMessage],
        temperature: float,
        max_tokens: int,
        emit,
    ) -> None:
        if not self._cfg.gemini_api_key:
            raise _ProviderError(status_code=500, message="GOOGLE_GENAI_API_KEY is not configured")

        llm = ChatGoogleGenerativeAI(
            model=model_name,
            google_api_key=self._cfg.gemini_api_key,
            temperature=temperature,
            max_output_tokens=max_tokens,
            max_retries=0,
            thinking_budget=0,  # Disable silent thinking so TTFT stays tight
        )
        try:
            async with asyncio.timeout(CHAT_STREAM_TIMEOUT):
                async for chunk in llm.astream(messages):
                    tok = _extract_chunk_text(chunk)
                    if tok:
                        await emit(tok)
        except Exception as exc:
            sc = _status_code_from_exc(exc)
            raise _ProviderError(status_code=sc, message=str(exc)) from exc

    async def _load_recent_history(self, session_id: UUID) -> list[tuple[str, str]]:
        try:
            msgs = await asyncio.wait_for(self._chats.list_recent_messages(session_id, 4), timeout=4.0)
        except Exception:
            return []
        turns: list[tuple[str, str]] = []
        for m in msgs:
            role = "assistant" if m.role == MessageRole.ASSISTANT else "user"
            cap = 600 if role == "assistant" else 400
            c = m.content.strip()
            if c:
                turns.append((role, c[:cap]))
        return turns

    async def _safe_pre_embed(self, question: str) -> list[float] | None:
        try:
            return await asyncio.wait_for(self._embedder.embed_query(question), timeout=15.0)
        except Exception:
            return None

    def _select_models_for_tier(self, tier: QueryTier) -> list[str]:
        configured = self._cfg.groq_chat_models or [
            "llama-3.3-70b-versatile",
            "llama-3.1-8b-instant",
            "openai/gpt-oss-20b",
        ]
        fast = self._cfg.groq_fast_model or "llama-3.1-8b-instant"
        if tier in (QueryTier.TRIVIAL, QueryTier.SIMPLE):
            return [fast] + [m for m in configured if m != fast]
        ordered = [m for m in configured if "gpt-oss" not in m] or ["llama-3.3-70b-versatile"]
        for m in configured:
            if m not in ordered:
                ordered.append(m)
        return ordered

    def _resolve_target_max_tokens(self, tier: QueryTier, cfg: GenerationConfig) -> int:
        if tier == QueryTier.TRIVIAL:
            return min(120, cfg.max_tokens)
        if cfg.custom_max_tokens:
            return cfg.max_tokens
        base_max = min(cfg.max_tokens, self._cfg.groq_max_tokens)
        if tier == QueryTier.SIMPLE:
            return min(280, base_max)
        if tier == QueryTier.STANDARD:
            return min(600, base_max)
        return base_max

    def _is_in_cooldown(self, model_name: str) -> bool:
        until = self._cooldowns.get(model_name)
        if until is None:
            return False
        if time.monotonic() < until:
            return True
        self._cooldowns.pop(model_name, None)
        return False

    def _put_cooldown(self, model_name: str, seconds: float) -> None:
        self._cooldowns[model_name] = time.monotonic() + seconds

    def _persist_messages_async(
        self,
        session_id: UUID,
        user_id: UUID,
        user_at: datetime,
        question: str,
        asst_id: UUID,
        asst_at: datetime,
        reply: str,
        citations: list[Citation],
    ) -> None:
        cit_json = json.dumps([c.model_dump(mode="json") for c in citations], ensure_ascii=False)

        async def _write() -> None:
            try:
                await asyncio.wait_for(
                    self._chats.insert_messages_batch(
                        [
                            PendingMessage(user_id, session_id, MessageRole.USER, question, None, user_at),
                            PendingMessage(asst_id, session_id, MessageRole.ASSISTANT, reply, cit_json, asst_at),
                        ]
                    ),
                    timeout=10.0,
                )
            except Exception as exc:
                logger.error("async chat_messages batch insert failed session=%s err=%s", session_id, exc)

        t = asyncio.create_task(_write())
        self._bg_tasks.add(t)
        t.add_done_callback(self._bg_tasks.discard)

    def _persist_user_only_async(self, session_id: UUID, user_id: UUID, user_at: datetime, question: str) -> None:
        async def _write() -> None:
            try:
                await asyncio.wait_for(
                    self._chats.insert_messages_batch(
                        [PendingMessage(user_id, session_id, MessageRole.USER, question, None, user_at)]
                    ),
                    timeout=10.0,
                )
            except Exception:
                pass

        t = asyncio.create_task(_write())
        self._bg_tasks.add(t)
        t.add_done_callback(self._bg_tasks.discard)


def _ensure_after(earlier: datetime) -> datetime:
    now = datetime.now(timezone.utc)
    return now if now > earlier else earlier + timedelta(milliseconds=1)
