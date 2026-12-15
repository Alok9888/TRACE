from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal, TypedDict
from uuid import UUID

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph

from app.ai.router import (
    MAX_CONTEXT_CHARS,
    GenerationConfig,
    QueryTier,
    assemble_context,
    build_system_prompt,
    build_user_prompt,
    empty_match_prompt,
    key_entrypoint_files,
    match_files_by_query,
    merge_and_diversify_hits,
)
from app.models import Citation, SearchHit, SourceType
from app.services.embeddings import Embedder

logger = logging.getLogger("trace.langgraph")


class RetrievalState(TypedDict, total=False):
    # Inputs
    user_id: UUID
    repository_id: UUID
    repository_name: str
    source_type: SourceType
    indexed_files: list[str]
    repo_file_map: str
    question: str
    prev_user_msg: str
    history: list[tuple[str, str]]  # [(role, content), ...]
    tier: QueryTier
    gen_cfg: GenerationConfig
    pre_embedded_vec: list[float] | None

    # Intermediate graph state
    retrieval_query: str
    query_vec: list[float]
    top_k: int
    max_chars: int
    matched_paths: list[str]
    path_hits: list[SearchHit]
    vector_hits: list[SearchHit]
    merged_hits: list[SearchHit]
    broadened: bool

    # Outputs
    context_text: str
    citations: list[Citation]
    no_relevant_context: bool
    messages: list[BaseMessage]


def build_retrieval_graph(embedder: Embedder, vector_store: Any):
    """Compiles TRACE's adaptive self-correcting RAG workflow with LangGraph StateGraph.

    Graph topology:
        START -> prepare_query
          |-- (TRIVIAL) --------------> build_prompt -> END
          '-- (SIMPLE/STANDARD/DEEP) -> hybrid_retrieve
                |-- (0 hits or weak DEEP coverage) -> broaden_retrieve -> build_prompt -> END
                '-- (sufficient grounded hits) -----> build_prompt -> END
    """

    async def prepare_query(state: RetrievalState) -> RetrievalState:
        tier = state["tier"]
        gen_cfg = state["gen_cfg"]
        question = state["question"]
        prev_user = state.get("prev_user_msg") or ""

        retrieval_query = question
        if prev_user and len(question.split()) <= 5 and tier != QueryTier.TRIVIAL:
            retrieval_query = f"{prev_user} — {question}"

        top_k = gen_cfg.top_k
        if not gen_cfg.custom_top_k:
            if tier == QueryTier.SIMPLE:
                top_k = max(5, gen_cfg.top_k)
            elif tier == QueryTier.STANDARD:
                top_k = max(8, gen_cfg.top_k)
            elif tier == QueryTier.DEEP:
                top_k = max(10, gen_cfg.top_k)

        tier_chars = {
            QueryTier.SIMPLE: 7500,
            QueryTier.STANDARD: 12000,
            QueryTier.DEEP: 16000,
        }.get(tier, MAX_CONTEXT_CHARS)
        max_chars = min(20_000, max(tier_chars, top_k * 1900)) if gen_cfg.custom_top_k else tier_chars

        matched_paths: list[str] = []
        indexed_files = state.get("indexed_files") or []
        if SourceType.effective(state["source_type"]) == SourceType.GITHUB_REPO and indexed_files:
            matched_paths = match_files_by_query(indexed_files, retrieval_query, max_files=4)
            if tier == QueryTier.DEEP and len(matched_paths) < 3:
                seen = set(matched_paths)
                for ep in key_entrypoint_files(indexed_files, max_files=4):
                    if ep not in seen:
                        matched_paths.append(ep)
                        seen.add(ep)
                    if len(matched_paths) >= 4:
                        break

        return {
            "retrieval_query": retrieval_query,
            "top_k": top_k,
            "max_chars": max_chars,
            "matched_paths": matched_paths,
            "broadened": False,
        }

    def route_after_prepare(state: RetrievalState) -> Literal["build_prompt", "hybrid_retrieve"]:
        return "build_prompt" if state["tier"] == QueryTier.TRIVIAL else "hybrid_retrieve"

    async def hybrid_retrieve(state: RetrievalState) -> RetrievalState:
        user_id = state["user_id"]
        repo_id = state["repository_id"]
        top_k = state["top_k"]
        gen_cfg = state["gen_cfg"]
        retrieval_query = state["retrieval_query"]
        matched_paths = state.get("matched_paths") or []

        async def _get_vec() -> list[float]:
            pre = state.get("pre_embedded_vec")
            if pre and retrieval_query == state["question"]:
                return pre
            return await asyncio.wait_for(embedder.embed_query(retrieval_query), timeout=15.0)

        async def _path_lookup() -> list[SearchHit]:
            if not matched_paths:
                return []
            try:
                return await asyncio.wait_for(
                    vector_store.search_by_file_paths(user_id, repo_id, matched_paths, len(matched_paths)),
                    timeout=10.0,
                )
            except Exception as exc:
                logger.warning("path-aware lookup failed: %s", exc)
                return []

        q_vec, path_hits = await asyncio.gather(_get_vec(), _path_lookup())
        candidate_limit = max(top_k * 3, 18)
        try:
            vector_hits = await asyncio.wait_for(
                vector_store.search(user_id, repo_id, q_vec, candidate_limit, gen_cfg.similarity_threshold),
                timeout=15.0,
            )
        except Exception as exc:
            logger.warning("vector search failed: %s", exc)
            vector_hits = []

        merged = merge_and_diversify_hits(path_hits, vector_hits, max_total=top_k, max_per_file=2)
        return {
            "query_vec": q_vec,
            "path_hits": path_hits,
            "vector_hits": vector_hits,
            "merged_hits": merged,
        }

    def route_after_retrieve(state: RetrievalState) -> Literal["broaden_retrieve", "build_prompt"]:
        if state.get("broadened"):
            return "build_prompt"
        merged = state.get("merged_hits") or []
        if len(merged) == 0:
            return "broaden_retrieve"
        if state["tier"] == QueryTier.DEEP:
            distinct_files = {h.citation.filePath for h in merged if h.citation.filePath}
            if len(distinct_files) < 2 and len(state.get("indexed_files") or []) >= 2:
                return "broaden_retrieve"
        return "build_prompt"

    async def broaden_retrieve(state: RetrievalState) -> RetrievalState:
        """Self-correcting adaptive retrieval fallback when initial threshold/vector match is sparse."""
        user_id = state["user_id"]
        repo_id = state["repository_id"]
        top_k = state["top_k"]
        q_vec = state.get("query_vec") or []
        gen_cfg = state["gen_cfg"]
        indexed_files = state.get("indexed_files") or []

        relaxed_thresh = max(0.15, round(gen_cfg.similarity_threshold - 0.15, 2))
        extra_paths: list[str] = []
        if SourceType.effective(state["source_type"]) == SourceType.GITHUB_REPO and indexed_files:
            extra_paths = key_entrypoint_files(indexed_files, max_files=4)

        async def _relaxed_vec() -> list[SearchHit]:
            if not q_vec:
                return []
            try:
                return await asyncio.wait_for(
                    vector_store.search(user_id, repo_id, q_vec, max(top_k * 2, 12), relaxed_thresh),
                    timeout=10.0,
                )
            except Exception:
                return []

        async def _entrypoints() -> list[SearchHit]:
            if not extra_paths:
                return []
            try:
                return await asyncio.wait_for(
                    vector_store.search_by_file_paths(user_id, repo_id, extra_paths, len(extra_paths)),
                    timeout=10.0,
                )
            except Exception:
                return []

        relaxed_hits, entry_hits = await asyncio.gather(_relaxed_vec(), _entrypoints())
        merged = merge_and_diversify_hits(
            [*(state.get("path_hits") or []), *entry_hits],
            [*(state.get("vector_hits") or []), *relaxed_hits],
            max_total=top_k,
            max_per_file=2,
        )
        return {"merged_hits": merged, "broadened": True}

    async def build_prompt(state: RetrievalState) -> RetrievalState:
        tier = state["tier"]
        question = state["question"]
        st = state["source_type"]
        gen_cfg = state["gen_cfg"]
        repo_map = state.get("repo_file_map") or ""
        merged = state.get("merged_hits") or []

        context_text = ""
        citations: list[Citation] = []
        if tier != QueryTier.TRIVIAL:
            context_text, citations = assemble_context(merged, state.get("max_chars", MAX_CONTEXT_CHARS))

        sys_prompt = build_system_prompt(state["repository_name"], st, tier, gen_cfg.system_prompt)
        no_rel = tier != QueryTier.TRIVIAL and len(citations) == 0 and not repo_map

        if tier == QueryTier.TRIVIAL:
            user_prompt = question
        elif no_rel:
            user_prompt = empty_match_prompt(question, st)
        else:
            user_prompt = build_user_prompt(repo_map, context_text, question, st)

        messages: list[BaseMessage] = [SystemMessage(content=sys_prompt)]
        for role, content in state.get("history") or []:
            if role == "assistant":
                messages.append(AIMessage(content=content))
            else:
                messages.append(HumanMessage(content=content))
        messages.append(HumanMessage(content=user_prompt))

        return {
            "context_text": context_text,
            "citations": citations,
            "no_relevant_context": no_rel,
            "messages": messages,
        }

    builder = StateGraph(RetrievalState)
    builder.add_node("prepare_query", prepare_query)
    builder.add_node("hybrid_retrieve", hybrid_retrieve)
    builder.add_node("broaden_retrieve", broaden_retrieve)
    builder.add_node("build_prompt", build_prompt)

    builder.add_edge(START, "prepare_query")
    builder.add_conditional_edges("prepare_query", route_after_prepare)
    builder.add_conditional_edges("hybrid_retrieve", route_after_retrieve)
    builder.add_edge("broaden_retrieve", "build_prompt")
    builder.add_edge("build_prompt", END)

    return builder.compile()
