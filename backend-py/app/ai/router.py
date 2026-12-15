from __future__ import annotations

import hashlib
import json
import math
import posixpath
import re
from dataclasses import dataclass
from enum import StrEnum

from app.models import ChatMessageRequest, Citation, SearchHit, SourceType

DEFAULT_TOP_K = 5
DEFAULT_SIMILARITY_THRESHOLD = 0.35
MAX_CONTEXT_CHARS = 14_000
DEFAULT_TEMPERATURE = 0.2
DEFAULT_MAX_TOKENS = 1024
DEFAULT_SYSTEM_PROMPT = "Answer from repo code only."
GENERIC_DEFAULT_SYSTEM_PROMPT = "Answer from indexed source content only."
MAX_SYSTEM_PROMPT_CHARS = 1200


class QueryTier(StrEnum):
    TRIVIAL = "TRIVIAL"
    SIMPLE = "SIMPLE"
    STANDARD = "STANDARD"
    DEEP = "DEEP"


_TRIVIAL_PHRASES = frozenset({
    "hi", "hello", "hey", "yo", "sup", "hola",
    "thanks", "thank you", "thx", "ty",
    "ok", "okay", "cool", "great", "nice", "got it", "bye",
})

_TRAILING_PUNCT_RE = re.compile(r"[!?.,]+$")
_DEEP_SIGNAL_RE = re.compile(
    r"\b(architecture|end[- ]to[- ]end|walkthrough|step[- ]by[- ]step|in detail|detailed|"
    r"deep dive|refactor|compare|comparison|all files|every file|entire codebase|full flow|"
    r"lifecycle|bottleneck|bottlenecks|audit|design|explain how .* works|trace the|optimize|"
    r"summarize the entire|comprehensive summary|all sections|key findings|methodology|"
    r"pipeline|deployment flow|security audit|all resources|all stages)\b",
    re.I,
)
_STANDARD_SIGNAL_RE = re.compile(
    r"\b(how does|how do|why does|why is|explain|implement|fix|debug|difference between|"
    r"write|add|change|summarize|list|describe)\b",
    re.I,
)
_PATH_TOKEN_RE = re.compile(r"[a-z0-9_.\-/]+")

_QUERY_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "what", "where", "when", "which",
    "how", "why", "does", "can", "you", "about", "into", "show", "tell", "explain", "repo",
    "repository", "code", "codebase", "project", "app", "file", "files", "all", "are", "is",
    "in", "of", "to", "it", "its", "me", "my", "on", "or", "an", "be", "map", "system",
    "architecture", "core", "module", "modules", "boundaries", "overview", "work", "works",
    "implemented", "used",
})

_EXT_TOKENS = frozenset({"go", "py", "ts", "tsx", "java", "rs", "sql", "tf", "yml", "yaml"})


def classify_query(question: str) -> QueryTier:
    trimmed = (question or "").strip()
    if not trimmed:
        return QueryTier.SIMPLE
    norm = " ".join(_TRAILING_PUNCT_RE.sub("", trimmed).lower().split())
    if norm in _TRIVIAL_PHRASES:
        return QueryTier.TRIVIAL
    words = len(norm.split())
    q_marks = trimmed.count("?")
    if _DEEP_SIGNAL_RE.search(trimmed) or words >= 26 or q_marks >= 2:
        return QueryTier.DEEP
    if words <= 10 and not _STANDARD_SIGNAL_RE.search(trimmed):
        return QueryTier.SIMPLE
    if words <= 6:
        return QueryTier.SIMPLE
    return QueryTier.STANDARD


def short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()[:8]


@dataclass(frozen=True)
class GenerationConfig:
    temperature: float
    max_tokens: int
    top_k: int
    similarity_threshold: float
    system_prompt: str
    custom_max_tokens: bool
    custom_top_k: bool

    def cache_key_segment(self) -> str:
        return (
            f"t={self.temperature:.2f}|m={self.max_tokens}|k={self.top_k}|"
            f"s={self.similarity_threshold:.2f}|p={short_hash(self.system_prompt)}"
        )


def parse_generation_config(req: ChatMessageRequest) -> GenerationConfig:
    temp = _clamp_float(req.temperature, DEFAULT_TEMPERATURE, 0.0, 1.0)
    tokens = _clamp_int(req.maxTokens, DEFAULT_MAX_TOKENS, 256, 4096)
    top_k = _clamp_int(req.topK, DEFAULT_TOP_K, 1, 10)
    thresh = _clamp_float(req.similarityThreshold, DEFAULT_SIMILARITY_THRESHOLD, 0.0, 1.0)

    prompt = DEFAULT_SYSTEM_PROMPT
    if req.systemPrompt and req.systemPrompt.strip():
        prompt = req.systemPrompt.strip()[:MAX_SYSTEM_PROMPT_CHARS]

    return GenerationConfig(
        temperature=temp,
        max_tokens=tokens,
        top_k=top_k,
        similarity_threshold=thresh,
        system_prompt=prompt,
        custom_max_tokens=req.maxTokens is not None and tokens != DEFAULT_MAX_TOKENS,
        custom_top_k=req.topK is not None and top_k != DEFAULT_TOP_K,
    )


def is_default_prompt_string(prompt: str) -> bool:
    t = (prompt or "").strip().lower()
    return t in ("", DEFAULT_SYSTEM_PROMPT.lower(), GENERIC_DEFAULT_SYSTEM_PROMPT.lower())


def build_system_prompt(source_name: str, st: SourceType, tier: QueryTier, custom_prompt: str) -> str:
    eff = SourceType.effective(st)
    if eff == SourceType.PDF:
        base = _build_doc_prompt(f'document analyst for the PDF "{source_name}"', "exact page numbers (e.g., Page 4) and section headings", tier)
    elif eff == SourceType.EPUB:
        base = _build_doc_prompt(f'technical book analyst for the EPUB "{source_name}"', "exact chapter numbers (e.g., Chapter 3) and section headings", tier)
    elif eff == SourceType.NOTEBOOK:
        base = _build_doc_prompt(f'technical analyst for the Jupyter Notebook "{source_name}"', "exact cell numbers (e.g., Cell 7) and section headings", tier)
    elif eff == SourceType.IAC:
        base = _build_doc_prompt(
            f'infrastructure & DevOps analyst for the configuration "{source_name}"',
            'exact block signatures and line numbers (e.g., Block: resource "aws_ecs_service" "worker" (Line 42))',
            tier,
        )
    else:
        base = _build_repo_prompt(source_name, tier)

    is_def = is_default_prompt_string(custom_prompt)
    directive = (custom_prompt or "").strip() or GENERIC_DEFAULT_SYSTEM_PROMPT

    if tier == QueryTier.TRIVIAL:
        return base if is_def else f"{base}\nUSER INSTRUCTION: {directive}\n"

    if is_def:
        rules = {
            SourceType.PDF: "Answer strictly from the indexed document content. If the retrieved passages do not contain the answer, state clearly that it is not present in the indexed PDF rather than guessing.",
            SourceType.EPUB: "Answer strictly from the indexed book chapters. If the retrieved chapters do not contain the answer, state clearly that it is not present in the indexed EPUB rather than guessing.",
            SourceType.NOTEBOOK: "Answer strictly from the indexed notebook cells. If the retrieved cells do not contain the answer, state clearly that it is not present in the indexed notebook rather than guessing.",
            SourceType.IAC: "Answer strictly from the indexed infrastructure configuration. If the retrieved blocks do not contain the answer, state clearly that it is not present in the indexed config rather than guessing.",
        }
        rule = rules.get(
            eff,
            "Answer strictly from the indexed source content. If the retrieved code context does not contain the answer, state clearly that it is not present in the indexed repository rather than guessing.",
        )
        return f"{base}\nGROUNDING RULE: {rule}\n"

    reminder = {
        SourceType.PDF: "cite page numbers (e.g., Page 4) and section headings",
        SourceType.EPUB: "cite chapter numbers (e.g., Chapter 3) and section headings",
        SourceType.NOTEBOOK: "cite cell numbers (e.g., Cell 5) and section headings",
        SourceType.IAC: "cite block names and line numbers (e.g., Block: ... (Line 12))",
    }.get(eff, "cite file paths and line ranges")

    return (
        f"{base}\nUSER INSTRUCTION (prioritize this tone, framing, and focus): {directive}\n"
        f"Ground claims in the provided indexed context when available, and {reminder}.\n"
    )


def build_user_prompt(repo_file_map: str, context_text: str, question: str, st: SourceType) -> str:
    eff = SourceType.effective(st)
    label = {
        SourceType.PDF: "Document context:",
        SourceType.EPUB: "Book context:",
        SourceType.NOTEBOOK: "Notebook context:",
        SourceType.IAC: "Infrastructure config context:",
    }.get(eff, "Code context:")

    if eff == SourceType.GITHUB_REPO and repo_file_map.strip():
        return (
            f"Repository structure (indexed files across modules):\n{repo_file_map}\n\n"
            f"{label}\n{context_text}\n\nUser question:\n{question}\n"
        )
    return f"{label}\n{context_text}\n\nUser question:\n{question}\n"


def empty_match_prompt(question: str, st: SourceType) -> str:
    eff = SourceType.effective(st)
    msg = {
        SourceType.PDF: "No relevant document passages matched the current similarity threshold.",
        SourceType.EPUB: "No relevant book chapters matched the current similarity threshold.",
        SourceType.NOTEBOOK: "No relevant notebook cells matched the current similarity threshold.",
        SourceType.IAC: "No relevant infrastructure blocks matched the current similarity threshold.",
    }.get(eff, "No relevant code chunks matched the current similarity threshold.")
    return f"{msg}\n\nUser question:\n{question}"


def _build_repo_prompt(repo_name: str, tier: QueryTier) -> str:
    if tier == QueryTier.TRIVIAL:
        return f"You are TRACE, a concise technical assistant for the {repo_name} codebase.\nReply in 1 brief sentence. Do not invent code details.\n"
    if tier == QueryTier.SIMPLE:
        return (
            f"You are TRACE, a concise technical assistant for the {repo_name} codebase.\n"
            "RESPONSE STYLE: Answer directly in 1 to 3 short sentences of plain prose.\n"
            "Do NOT use markdown headings, multi-section templates, or bullet lists unless explicitly requested.\n"
            "Cite exact file paths and line ranges inline when referencing code.\n"
        )
    if tier == QueryTier.DEEP:
        return (
            f"You are TRACE, an expert technical assistant for the {repo_name} codebase.\n"
            "RESPONSE STYLE: Provide a clear, structured technical breakdown with concise headings or numbered steps.\n"
            "Cite exact file paths and line ranges throughout. Keep every point concrete and free of filler.\n"
        )
    return (
        f"You are TRACE, a concise technical assistant for the {repo_name} codebase.\n"
        "RESPONSE STYLE: Match length to the question—use a short paragraph or 3 to 5 tight bullets.\n"
        "Avoid filler introductions, redundant summaries, and unnecessary headings.\n"
        "Cite exact file paths and line ranges inline. Include code only when directly helpful.\n"
    )


def _build_doc_prompt(role_desc: str, citation_rule: str, tier: QueryTier) -> str:
    if tier == QueryTier.TRIVIAL:
        return f"You are TRACE, a concise {role_desc}.\nReply in 1 brief sentence. Do not invent details.\n"
    if tier == QueryTier.SIMPLE:
        return (
            f"You are TRACE, a concise {role_desc}.\n"
            "RESPONSE STYLE: Answer directly in 1 to 3 short sentences of plain prose.\n"
            "Do NOT use markdown headings, multi-section templates, or bullet lists unless explicitly requested.\n"
            f"Cite {citation_rule} inline when referencing facts.\n"
        )
    if tier == QueryTier.DEEP:
        return (
            f"You are TRACE, an expert {role_desc}.\n"
            "RESPONSE STYLE: Provide a clear, structured technical breakdown with concise headings or numbered points.\n"
            f"Cite {citation_rule} throughout. Keep every point concrete and free of filler.\n"
        )
    return (
        f"You are TRACE, a concise {role_desc}.\n"
        "RESPONSE STYLE: Match length to the question—use a short paragraph or 3 to 5 tight bullets.\n"
        "Avoid filler introductions, redundant summaries, and unnecessary headings.\n"
        f"Cite {citation_rule} inline for every key claim.\n"
    )


def citation_dedup_key(c: Citation) -> str:
    return f"{c.filePath}|{c.startLine}|{c.endLine}|{c.pageNumber}|{c.sectionHeading or ''}|{c.chunkIndex}"


def assemble_context(hits: list[SearchHit], max_chars: int) -> tuple[str, list[Citation]]:
    max_chars = max(400, max_chars)
    sep = "\n\n---\n\n"
    parts: list[str] = []
    cur_len = 0
    citations: list[Citation] = []
    seen: set[str] = set()

    for hit in hits:
        text = hit.content or ""
        if not text.strip():
            continue
        proj = cur_len + len(text) + (len(sep) if parts else 0)
        if proj > max_chars:
            if not citations:
                parts.append(text[:max_chars])
                citations.append(hit.citation)
            break
        parts.append(text)
        cur_len = proj
        ck = citation_dedup_key(hit.citation)
        if ck not in seen:
            seen.add(ck)
            citations.append(hit.citation)

    if not parts:
        return "(no matching code chunks found)", []
    return sep.join(parts), citations


# --- Repo structure map, hybrid path matcher, and diversity merger ---


def is_noisy_path(file_path: str) -> bool:
    low = file_path.replace("\\", "/").lower()
    return (
        low.startswith("graphify-out/")
        or "/graphify-out/" in low
        or "/.cache/" in low
        or "/cache/ast/" in low
    )


def parse_indexed_files(raw_json: str | None) -> list[str]:
    if not raw_json or not raw_json.strip():
        return []
    try:
        parsed = json.loads(raw_json)
        if not isinstance(parsed, dict):
            return []
        return sorted(p for p in parsed.keys() if isinstance(p, str) and not is_noisy_path(p))
    except Exception:
        return []


def entrypoint_weight(file_path: str) -> int:
    low = file_path.lower()
    base = posixpath.basename(low)
    w = 0
    if base in ("main.go", "main.py", "server.go", "router.go", "app.go", "app.py"):
        w += 50
    elif base in ("index.ts", "index.tsx", "page.tsx", "layout.tsx", "api.ts"):
        w += 35
    elif any(k in base for k in ("application.java", "controller", "handler", "service", "stream", "graph")):
        w += 30
    elif base in ("dockerfile", "go.mod", "pyproject.toml", "package.json", "pom.xml", "docker-compose.yml", "render.yaml", "next.config.ts"):
        w += 25
    elif base == "readme.md":
        w += 20
    elif "/ui/" in low or "test" in low:
        w -= 10
    w -= low.count("/")
    return w


def _prioritize_files(files: list[str], limit: int) -> list[str]:
    ranked = sorted(files, key=lambda p: (-entrypoint_weight(p), p))
    return ranked[:limit]


def build_repo_file_map(files: list[str], max_chars: int = 2200) -> str:
    if not files:
        return ""
    max_chars = max(400, max_chars)
    groups: dict[str, list[str]] = {}
    for f in files:
        idx = f.find("/")
        top = f[: idx + 1] if idx > 0 else "(root)"
        groups.setdefault(top, []).append(f)

    lines = [f"Total indexed source files: {len(files)}"]
    cur_len = len(lines[0])
    for top in sorted(groups.keys()):
        gfiles = groups[top]
        rep = _prioritize_files(gfiles, 14)
        extra = f" (+{len(gfiles) - len(rep)} more)" if len(gfiles) > len(rep) else ""
        line = f"- {top} ({len(gfiles)} files): {', '.join(rep)}{extra}"
        if cur_len + len(line) + 1 > max_chars:
            short = f"- {top} ({len(gfiles)} files)"
            if cur_len + len(short) + 1 <= max_chars:
                lines.append(short)
                cur_len += len(short) + 1
            continue
        lines.append(line)
        cur_len += len(line) + 1
    return "\n".join(lines)


def match_files_by_query(files: list[str], query: str, max_files: int = 4) -> list[str]:
    if not files or max_files < 1:
        return []
    tokens: list[str] = []
    seen: set[str] = set()
    for raw in _PATH_TOKEN_RE.findall((query or "").lower()):
        tok = raw.strip(".-/")
        if len(tok) < 2 or tok in _QUERY_STOPWORDS or tok in seen:
            continue
        seen.add(tok)
        tokens.append(tok)
    if not tokens:
        return []

    scored: list[tuple[int, int, int, str]] = []
    for f in files:
        if is_noisy_path(f):
            continue
        low = f.lower()
        base = posixpath.basename(low)
        ext = posixpath.splitext(base)[1].lstrip(".")
        parts = [p for p in re.split(r"[/\-_.]", low) if p]

        hits = 0
        score = 0
        for tok in tokens:
            matched = False
            if tok == base or ("/" in tok and tok in low):
                score += 40
                matched = True
            elif tok == ext and tok in _EXT_TOKENS:
                score += 18
                matched = True
            for part in parts:
                if part == tok:
                    score += 24
                    matched = True
                    break
                if len(tok) >= 4 and tok in part:
                    score += 10
                    matched = True
                    break
            if matched:
                hits += 1
        if hits == 0:
            continue
        if hits >= 2:
            score += hits * 30
        scored.append((hits, score, entrypoint_weight(f), f))

    scored.sort(key=lambda item: (-item[0], -item[1], -item[2], item[3]))
    return [item[3] for item in scored[:max_files]]


def key_entrypoint_files(files: list[str], max_files: int = 4) -> list[str]:
    if not files or max_files < 1:
        return []
    groups: dict[str, list[str]] = {}
    for f in files:
        if is_noisy_path(f):
            continue
        idx = f.find("/")
        top = f[: idx + 1] if idx > 0 else "(root)"
        groups.setdefault(top, []).append(f)

    keys = sorted(groups.keys())
    per_group = {k: _prioritize_files(groups[k], 3) for k in keys}
    out: list[str] = []
    for rnd in range(3):
        for k in keys:
            if len(out) >= max_files:
                return out
            if rnd < len(per_group[k]):
                out.append(per_group[k][rnd])
    return out


def merge_and_diversify_hits(
    path_hits: list[SearchHit],
    vector_hits: list[SearchHit],
    max_total: int,
    max_per_file: int = 2,
) -> list[SearchHit]:
    max_total = max(1, max_total)
    max_per_file = max(1, max_per_file)

    out: list[SearchHit] = []
    seen: set[str] = set()
    file_counts: dict[str, int] = {}
    overflow: list[SearchHit] = []

    for hit in [*path_hits, *vector_hits]:
        if is_noisy_path(hit.citation.filePath):
            continue
        ck = citation_dedup_key(hit.citation)
        if ck in seen:
            continue
        seen.add(ck)
        fp = hit.citation.filePath
        if fp and file_counts.get(fp, 0) >= max_per_file:
            overflow.append(hit)
            continue
        if fp:
            file_counts[fp] = file_counts.get(fp, 0) + 1
        out.append(hit)
        if len(out) >= max_total:
            return out

    for hit in overflow:
        if len(out) >= max_total:
            break
        out.append(hit)
    return out


def _clamp_float(val: float | None, fallback: float, lo: float, hi: float) -> float:
    if val is None or math.isnan(val) or math.isinf(val):
        return fallback
    return round(max(lo, min(hi, float(val))), 2)


def _clamp_int(val: int | None, fallback: int, lo: int, hi: int) -> int:
    if val is None:
        return fallback
    return max(lo, min(hi, int(val)))
