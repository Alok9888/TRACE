from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID, uuid4

from langchain_text_splitters import RecursiveCharacterTextSplitter

from app.models import SourceType, VectorChunk
from app.services.filters import detect_language


@dataclass
class ExtractedSection:
    section_heading: str | None
    unit_number: int
    content: str


def strip_nulls(text: str) -> str:
    return text.replace("\x00", "").encode("utf-8", errors="ignore").decode("utf-8")


def chunk_code_file(
    user_id: UUID,
    repo_id: str,
    file_path: str,
    content: str,
    max_chunk_chars: int = 1600,
) -> list[VectorChunk]:
    """Single-pass line-boundary-aware code chunker preserving exact 1-based startLine/endLine."""
    if not content or not content.strip():
        return []
    max_chunk_chars = max(200, max_chunk_chars)
    overlap_chars = max_chunk_chars // 10

    clean_content = strip_nulls(content).replace("\r\n", "\n").replace("\r", "\n")
    clean_path = strip_nulls(file_path)
    clean_repo = strip_nulls(repo_id)
    lang = strip_nulls(detect_language(clean_path))
    header = f"// File: {clean_path}\n"

    lines = clean_content.split("\n")
    raw_chunks: list[tuple[str, int, int]] = []
    buf: list[str] = []
    buf_len = 0
    chunk_start = -1
    chunk_end = -1

    def flush() -> None:
        nonlocal buf, buf_len, chunk_start
        if not buf:
            return
        text = "\n".join(buf)
        buf = []
        buf_len = 0
        if text.strip():
            s = max(1, chunk_start)
            e = max(s, chunk_end)
            raw_chunks.append((text, s, e))
        chunk_start = -1

    for idx, line in enumerate(lines):
        line_num = idx + 1
        if len(line) > max_chunk_chars:
            flush()
            for off in range(0, len(line), max_chunk_chars):
                piece = line[off : off + max_chunk_chars]
                if piece.strip():
                    raw_chunks.append((piece, line_num, line_num))
            continue

        sep = 1 if buf else 0
        if buf and buf_len + sep + len(line) > max_chunk_chars:
            flush()
            sep = 0
        if chunk_start < 0:
            chunk_start = line_num
        buf.append(line)
        buf_len += sep + len(line)
        chunk_end = line_num
    flush()

    out: list[VectorChunk] = []
    uid_str = str(user_id)
    for i, (text, start_line, end_line) in enumerate(raw_chunks):
        body = text
        if i > 0 and overlap_chars > 0:
            prev_text, _, prev_end = raw_chunks[i - 1]
            if prev_text:
                tail_start = max(0, len(prev_text) - overlap_chars)
                nl = prev_text.find("\n", tail_start)
                if nl >= 0 and nl + 1 < len(prev_text):
                    tail_start = nl + 1
                overlap = prev_text[tail_start:]
                start_line = max(1, prev_end - overlap.count("\n"))
                body = f"{overlap}\n{body}"

        out.append(
            VectorChunk(
                id=uuid4(),
                content=header + body,
                metadata={
                    "repoId": clean_repo,
                    "userId": uid_str,
                    "sourceType": SourceType.GITHUB_REPO.value,
                    "filePath": clean_path,
                    "language": lang,
                    "chunkIndex": i,
                    "startLine": start_line,
                    "endLine": end_line,
                },
            )
        )
    return out


def chunk_sections(
    user_id: UUID,
    source_id: str,
    source_type: SourceType,
    file_name: str,
    sections: list[ExtractedSection],
    max_chunk_chars: int = 1500,
) -> list[VectorChunk]:
    """Semantic chunker for PDF/EPUB/Notebook/IaC using LangChain RecursiveCharacterTextSplitter."""
    max_chunk_chars = max(300, max_chunk_chars)
    overlap = max(50, max_chunk_chars // 10)
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=max_chunk_chars,
        chunk_overlap=overlap,
        separators=["\n\n", "\n", ". ", " ", ""],
        length_function=len,
    )

    clean_name = strip_nulls(file_name)
    lang = _semantic_lang(source_type, clean_name)
    uid_str = str(user_id)
    out: list[VectorChunk] = []
    chunk_idx = 0

    for sec in sections:
        cleaned = strip_nulls(sec.content).strip()
        if not cleaned:
            continue
        heading = strip_nulls(sec.section_heading).strip() if sec.section_heading else None
        prefix = _section_prefix(source_type, clean_name, sec.unit_number, heading)

        pieces = splitter.split_text(cleaned)
        for piece in pieces:
            piece = piece.strip()
            if not piece:
                continue
            meta = {
                "repoId": strip_nulls(source_id),
                "userId": uid_str,
                "sourceType": source_type.value,
                "filePath": clean_name,
                "language": lang,
                "chunkIndex": chunk_idx,
                "pageNumber": sec.unit_number,
            }
            if source_type == SourceType.IAC:
                meta["startLine"] = sec.unit_number
            if heading:
                meta["sectionHeading"] = heading

            out.append(VectorChunk(id=uuid4(), content=f"{prefix}\n{piece}", metadata=meta))
            chunk_idx += 1

    return out


def _section_prefix(st: SourceType, file_name: str, unit: int, heading: str | None) -> str:
    h = f" | {heading}" if heading else ""
    if st == SourceType.PDF:
        return f"[PDF: {file_name} | Page {unit}{h}]"
    if st == SourceType.EPUB:
        return f"[Book: {file_name} | Chapter {unit}{h}]"
    if st == SourceType.NOTEBOOK:
        return f"[Notebook: {file_name} | Cell {unit}{h}]"
    if st == SourceType.IAC:
        return f"[IaC: {file_name} | Line {unit}{h}]"
    return f"[Document: {file_name} | Section {unit}{h}]"


def _semantic_lang(st: SourceType, file_name: str) -> str:
    if st == SourceType.PDF:
        return "pdf"
    if st == SourceType.EPUB:
        return "epub"
    if st == SourceType.NOTEBOOK:
        return "ipynb"
    if st == SourceType.IAC:
        return detect_language(file_name)
    return "text"
