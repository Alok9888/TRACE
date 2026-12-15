from __future__ import annotations

import json
from uuid import uuid4

import pytest

from app.ai.graph import build_retrieval_graph
from app.ai.router import (
    QueryTier,
    assemble_context,
    build_repo_file_map,
    classify_query,
    match_files_by_query,
    merge_and_diversify_hits,
    parse_generation_config,
    parse_indexed_files,
)
from app.models import ChatMessageRequest, Citation, SearchHit, SourceType


def test_classify_query_tiers():
    cases = [
        ("hello!", QueryTier.TRIVIAL),
        ("Thanks.", QueryTier.TRIVIAL),
        ("what port?", QueryTier.SIMPLE),
        ("where is cors configured", QueryTier.SIMPLE),
        ("how does the vector search filter work in this repository", QueryTier.STANDARD),
        ("walkthrough the entire architecture end-to-end", QueryTier.DEEP),
        ("What does X do? And how does Y fail?", QueryTier.DEEP),
    ]
    for q, want in cases:
        assert classify_query(q) == want, f"classify_query({q!r}) != {want}"


def test_parse_generation_config_clamping():
    cfg = parse_generation_config(
        ChatMessageRequest(temperature=9.5, maxTokens=10, topK=99, similarityThreshold=-0.5)
    )
    assert cfg.temperature == 1.0
    assert cfg.max_tokens == 256
    assert cfg.top_k == 10
    assert cfg.similarity_threshold == 0.0


def test_assemble_context_budget_and_dedup():
    hits = [
        SearchHit(content="a" * 300, score=0.9, source_id="r", metadata={}, citation=Citation(filePath="a.py", startLine=1)),
        SearchHit(content="b" * 300, score=0.8, source_id="r", metadata={}, citation=Citation(filePath="a.py", startLine=1)),
        SearchHit(content="c" * 500, score=0.7, source_id="r", metadata={}, citation=Citation(filePath="c.py", startLine=1)),
    ]
    ctx_text, cits = assemble_context(hits, 700)
    assert "aaa" in ctx_text and "bbb" in ctx_text and "ccc" not in ctx_text
    assert len(cits) == 1


def test_repo_file_map_and_hybrid_path_matching():
    raw = json.dumps({
        "README.md": "1",
        "SYSTEM_DESIGN.md": "2",
        "backend-py/app/main.py": "3",
        "backend-go/cmd/server/main.go": "4",
        "backend-go/internal/api/router.go": "5",
        "client/app/page.tsx": "6",
        "graphify-out/cache/ast/abc.json": "7",
    })
    files = parse_indexed_files(raw)
    assert all("graphify-out" not in f for f in files)

    repo_map = build_repo_file_map(files, 1500)
    for token in ("backend-py/", "backend-go/", "client/", "main.py"):
        assert token in repo_map

    matched = match_files_by_query(files, "the go backend", 3)
    assert matched and matched[0].startswith("backend-go/")


def test_merge_and_diversify_prevents_readme_domination():
    vec_hits = [
        SearchHit(content="readme 1", score=0.95, source_id="r", metadata={}, citation=Citation(filePath="README.md", startLine=1)),
        SearchHit(content="readme 2", score=0.94, source_id="r", metadata={}, citation=Citation(filePath="README.md", startLine=50)),
        SearchHit(content="readme 3", score=0.93, source_id="r", metadata={}, citation=Citation(filePath="README.md", startLine=100)),
        SearchHit(content="noise", score=0.92, source_id="r", metadata={}, citation=Citation(filePath="graphify-out/cache/ast/x.json", startLine=1)),
        SearchHit(content="py main", score=0.70, source_id="r", metadata={}, citation=Citation(filePath="backend-py/app/main.py", startLine=1)),
    ]
    path_hits = [
        SearchHit(content="py graph", score=0.85, source_id="r", metadata={}, citation=Citation(filePath="backend-py/app/ai/graph.py", startLine=1)),
    ]
    merged = merge_and_diversify_hits(path_hits, vec_hits, max_total=4, max_per_file=2)
    assert len(merged) == 4
    assert all("graphify-out" not in h.citation.filePath for h in merged)
    assert sum(1 for h in merged if h.citation.filePath == "README.md") <= 2


class _FakeEmbedder:
    async def embed_query(self, text: str) -> list[float]:
        return [0.1] * 384

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [[0.1] * 384 for _ in texts]


class _AdaptiveVectorStore:
    def __init__(self) -> None:
        self.thresholds_seen: list[float] = []
        self.path_lookups: list[list[str]] = []

    async def search(self, user_id, optional_source_id, query_vec, top_k, similarity_threshold):
        self.thresholds_seen.append(similarity_threshold)
        # Strict initial threshold returns 0 hits, triggering LangGraph broaden_retrieve!
        if similarity_threshold >= 0.30:
            return []
        return [
            SearchHit(
                content="// File: backend-py/app/ai/graph.py\ndef build_retrieval_graph(): pass",
                score=0.25,
                source_id=str(optional_source_id),
                metadata={},
                citation=Citation(filePath="backend-py/app/ai/graph.py", startLine=1, endLine=20),
            )
        ]

    async def search_by_file_paths(self, user_id, repo_id, file_paths, limit):
        self.path_lookups.append(list(file_paths))
        return [
            SearchHit(
                content=f"// File: {fp}\n# entrypoint",
                score=0.85,
                source_id=str(repo_id),
                metadata={},
                citation=Citation(filePath=fp, startLine=1, endLine=10),
            )
            for fp in file_paths[:limit]
        ]


@pytest.mark.asyncio
async def test_langgraph_adaptive_broaden_and_trivial_shortcut():
    vs = _AdaptiveVectorStore()
    graph = build_retrieval_graph(_FakeEmbedder(), vs)
    gen_cfg = parse_generation_config(ChatMessageRequest(content="explain"))

    # 1. TRIVIAL query skips retrieval completely
    triv = await graph.ainvoke({
        "user_id": uuid4(),
        "repository_id": uuid4(),
        "repository_name": "Alok9888/TRACE",
        "source_type": SourceType.GITHUB_REPO,
        "indexed_files": ["backend-py/app/main.py"],
        "repo_file_map": "",
        "question": "hello!",
        "prev_user_msg": "",
        "history": [],
        "tier": QueryTier.TRIVIAL,
        "gen_cfg": gen_cfg,
        "pre_embedded_vec": None,
    })
    assert vs.thresholds_seen == []
    assert triv["citations"] == []

    # 2. Query with 0 initial vector hits triggers LangGraph broaden_retrieve conditional edge
    out = await graph.ainvoke({
        "user_id": uuid4(),
        "repository_id": uuid4(),
        "repository_name": "Alok9888/TRACE",
        "source_type": SourceType.GITHUB_REPO,
        "indexed_files": ["backend-py/app/main.py", "client/app/page.tsx"],
        "repo_file_map": "- backend-py/ (1 files): backend-py/app/main.py",
        "question": "explain something obscure with zero exact tokens",
        "prev_user_msg": "",
        "history": [("user", "prior q"), ("assistant", "prior a")],
        "tier": QueryTier.STANDARD,
        "gen_cfg": gen_cfg,
        "pre_embedded_vec": None,
    })
    assert out["broadened"] is True
    assert len(vs.thresholds_seen) == 2 and vs.thresholds_seen[1] < vs.thresholds_seen[0]
    assert len(out["citations"]) >= 1
    assert len(out["messages"]) == 4  # system + 2 history + user
