from __future__ import annotations

import json
import posixpath
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from pathlib import Path
from typing import Protocol

from bs4 import BeautifulSoup
from pypdf import PdfReader

from app.models import SourceType
from app.services.chunkers import ExtractedSection

MAX_PDF_PAGES = 400
MIN_EXTRACTABLE_ALNUM = 40

_PAGE_NUM_RE = re.compile(r"^(?:page\s+\d+(?:\s*(?:of|/)\s*\d+)?|[-\u2013\u2014\s]*\d+[-\u2013\u2014\s]*)$", re.I)
_NUMBERED_HEADING_RE = re.compile(
    r"^(?:(?:chapter|section|part|appendix)\s+[A-Z0-9]+|\d+(?:\.\d+){0,3})\.?\s+[A-Za-z].{2,90}$", re.I
)
_HORIZ_WS_RE = re.compile(r"[ \t\x0b\f\xa0]+")
_MULTI_NL_RE = re.compile(r"\n{3,}")
_HCL_BLOCK_RE = re.compile(r'^(resource|data|module|variable|output|locals|provider|terraform)\b[^\n{]*\{')


class DocumentExtractor(Protocol):
    source_type: SourceType
    def supports(self, filename: str, content_type: str) -> bool: ...
    def extract(self, temp_file_path: str, original_filename: str) -> list[ExtractedSection]: ...


def default_extractors() -> list[DocumentExtractor]:
    return [PDFExtractor(), NotebookExtractor(), EPUBExtractor(), IACExtractor()]


# ---------------------------------------------------------------------------
# 1. PDF Extractor (poppler pdftotext fast-path + pypdf fallback)
# ---------------------------------------------------------------------------


class PDFExtractor:
    source_type = SourceType.PDF

    def supports(self, filename: str, content_type: str) -> bool:
        return filename.lower().endswith(".pdf") or "pdf" in content_type.lower()

    def extract(self, temp_file_path: str, original_filename: str) -> list[ExtractedSection]:
        raw_pages = _extract_pdf_pages_raw(temp_file_path)
        if not raw_pages:
            raise ValueError("this PDF has no pages to index")
        if len(raw_pages) > MAX_PDF_PAGES:
            raise ValueError(f"PDF exceeds the maximum supported length of {MAX_PDF_PAGES} pages (found {len(raw_pages)})")

        page_lines = [_split_normalized_lines(p) for p in raw_pages]
        repeated = _detect_repeated_headers_footers(page_lines)

        sections: list[ExtractedSection] = []
        total_alnum = 0
        for idx, lines in enumerate(page_lines):
            cleaned = _clean_pdf_page_lines(lines, repeated)
            total_alnum += sum(1 for ch in cleaned if ch.isalnum())
            if cleaned.strip():
                sections.append(
                    ExtractedSection(
                        section_heading=_detect_primary_heading(cleaned),
                        unit_number=idx + 1,
                        content=cleaned,
                    )
                )

        if not sections or total_alnum < MIN_EXTRACTABLE_ALNUM:
            raise ValueError(
                "no extractable text found in this PDF. It appears to be scanned or image-only — "
                "please upload a text-searchable or OCR-processed PDF"
            )
        return sections


def _extract_pdf_pages_raw(file_path: str) -> list[str]:
    pdftotext = shutil.which("pdftotext")
    if pdftotext:
        proc = subprocess.run(
            [pdftotext, "-enc", "UTF-8", file_path, "-"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=60,
        )
        if proc.returncode == 0:
            raw = proc.stdout
            pages = raw.split("\f")
            if pages and not pages[-1].strip():
                pages = pages[:-1]
            return pages
        err_low = proc.stderr.lower()
        if "password" in err_low or "encrypt" in err_low:
            raise ValueError("this PDF is password-protected or encrypted and cannot be indexed")

    reader = PdfReader(file_path)
    if reader.is_encrypted:
        raise ValueError("this PDF is password-protected or encrypted and cannot be indexed")
    return [(page.extract_text() or "") for page in reader.pages]


def _split_normalized_lines(raw: str) -> list[str]:
    norm = raw.replace("\r\n", "\n").replace("\r", "\n")
    return [_HORIZ_WS_RE.sub(" ", ln).strip() for ln in norm.split("\n")]


def _detect_repeated_headers_footers(page_lines: list[list[str]]) -> set[str]:
    if len(page_lines) < 3:
        return set()
    counts: Counter[str] = Counter()
    for lines in page_lines:
        non_empty = [ln for ln in lines if ln]
        if not non_empty:
            continue
        candidates = set(non_empty[:2] + non_empty[-2:])
        for cand in candidates:
            if 3 <= len(cand) <= 100:
                counts[cand] += 1
    threshold = max(3, int(len(page_lines) * 0.6))
    return {line for line, cnt in counts.items() if cnt >= threshold}


def _clean_pdf_page_lines(lines: list[str], repeated: set[str]) -> str:
    kept: list[str] = []
    for ln in lines:
        if not ln:
            kept.append("")
            continue
        if ln in repeated or _PAGE_NUM_RE.match(ln):
            continue
        kept.append(ln)
    return _MULTI_NL_RE.sub("\n\n", "\n".join(kept)).strip()


def _detect_primary_heading(text: str) -> str | None:
    for ln in text.split("\n")[:8]:
        s = ln.strip()
        if not s or len(s) < 3 or len(s) > 95:
            continue
        if _NUMBERED_HEADING_RE.match(s):
            return s
        if s.isupper() and sum(c.isalpha() for c in s) >= 4:
            return s
    return None


# ---------------------------------------------------------------------------
# 2. Jupyter Notebook Extractor (pairs markdown+code, strips base64 plots)
# ---------------------------------------------------------------------------


class NotebookExtractor:
    source_type = SourceType.NOTEBOOK

    def supports(self, filename: str, content_type: str) -> bool:
        return filename.lower().endswith(".ipynb")

    def extract(self, temp_file_path: str, original_filename: str) -> list[ExtractedSection]:
        try:
            nb = json.loads(Path(temp_file_path).read_text(encoding="utf-8", errors="ignore"))
        except Exception as exc:
            raise ValueError("invalid Jupyter Notebook JSON") from exc

        cells = nb.get("cells")
        if not isinstance(cells, list) or not cells:
            raise ValueError("notebook has no cells to index")

        lang = (
            ((nb.get("metadata") or {}).get("kernelspec") or {}).get("language")
            or ((nb.get("metadata") or {}).get("language_info") or {}).get("name")
            or "python"
        )

        sections: list[ExtractedSection] = []
        pending_md: list[str] = []
        pending_heading: str | None = None

        for idx, cell in enumerate(cells):
            if not isinstance(cell, dict):
                continue
            cell_num = idx + 1
            ctype = str(cell.get("cell_type") or "")
            src = cell.get("source", "")
            text = "".join(src) if isinstance(src, list) else str(src)
            text = text.strip()
            if not text:
                continue

            if ctype == "markdown":
                pending_md.append(text)
                for ln in text.splitlines():
                    if ln.lstrip().startswith("#"):
                        pending_heading = ln.lstrip("#").strip()[:90]
                        break
            elif ctype == "code":
                parts: list[str] = []
                if pending_md:
                    parts.append("\n\n".join(pending_md))
                parts.append(f"```{lang}\n{text}\n```")

                # Include short plain-text stdout/errors only (skip base64 images/HTML blobs)
                out_snippets: list[str] = []
                for out in cell.get("outputs") or []:
                    if not isinstance(out, dict):
                        continue
                    otype = out.get("output_type")
                    if otype == "stream":
                        t = "".join(out.get("text") or [])
                        if t.strip():
                            out_snippets.append(t.strip()[:400])
                    elif otype == "error":
                        ename = out.get("ename", "Error")
                        evalue = out.get("evalue", "")
                        out_snippets.append(f"{ename}: {evalue}"[:400])
                if out_snippets:
                    parts.append("Output:\n" + "\n".join(out_snippets)[:600])

                sections.append(
                    ExtractedSection(
                        section_heading=pending_heading,
                        unit_number=cell_num,
                        content="\n\n".join(parts),
                    )
                )
                pending_md = []
                pending_heading = None

        if pending_md:
            sections.append(
                ExtractedSection(
                    section_heading=pending_heading,
                    unit_number=len(cells),
                    content="\n\n".join(pending_md),
                )
            )
        if not sections:
            raise ValueError("notebook contains no extractable markdown or code cells")
        return sections


# ---------------------------------------------------------------------------
# 3. EPUB Extractor (spine order + DRM rejection)
# ---------------------------------------------------------------------------


class EPUBExtractor:
    source_type = SourceType.EPUB

    def supports(self, filename: str, content_type: str) -> bool:
        return filename.lower().endswith(".epub") or "epub" in content_type.lower()

    def extract(self, temp_file_path: str, original_filename: str) -> list[ExtractedSection]:
        with zipfile.ZipFile(temp_file_path, "r") as zf:
            names = set(zf.namelist())
            if "META-INF/encryption.xml" in names:
                enc_xml = zf.read("META-INF/encryption.xml").decode("utf-8", errors="ignore")
                if "EncryptedData" in enc_xml:
                    raise ValueError("this EPUB is DRM-protected or encrypted and cannot be indexed")

            opf_path = _find_opf_path(zf)
            if not opf_path or opf_path not in names:
                raise ValueError("invalid EPUB archive: missing OPF package manifest")

            opf_dir = posixpath.dirname(opf_path)
            opf_root = ET.fromstring(zf.read(opf_path))

            manifest: dict[str, str] = {}
            for item in opf_root.iter():
                if item.tag.endswith("item"):
                    iid = item.attrib.get("id")
                    href = item.attrib.get("href")
                    if iid and href:
                        manifest[iid] = posixpath.normpath(posixpath.join(opf_dir, href)) if opf_dir else href

            spine_hrefs: list[str] = []
            for itemref in opf_root.iter():
                if itemref.tag.endswith("itemref"):
                    idref = itemref.attrib.get("idref")
                    if idref and idref in manifest:
                        spine_hrefs.append(manifest[idref])

            sections: list[ExtractedSection] = []
            chapter_num = 0
            for href in spine_hrefs:
                if href not in names:
                    continue
                html = zf.read(href).decode("utf-8", errors="ignore")
                soup = BeautifulSoup(html, "html.parser")
                for bad in soup(["script", "style", "nav"]):
                    bad.decompose()
                heading_tag = soup.find(["h1", "h2", "h3", "title"])
                heading = heading_tag.get_text(" ", strip=True)[:90] if heading_tag else None
                text = _MULTI_NL_RE.sub("\n\n", soup.get_text("\n", strip=True)).strip()
                if len(text) < 20:
                    continue
                chapter_num += 1
                sections.append(
                    ExtractedSection(section_heading=heading, unit_number=chapter_num, content=text)
                )

            if not sections:
                raise ValueError("no extractable chapters found in EPUB")
            return sections


def _find_opf_path(zf: zipfile.ZipFile) -> str | None:
    if "META-INF/container.xml" in zf.namelist():
        root = ET.fromstring(zf.read("META-INF/container.xml"))
        for elem in root.iter():
            if elem.tag.endswith("rootfile") and elem.attrib.get("full-path"):
                return elem.attrib["full-path"]
    for name in zf.namelist():
        if name.lower().endswith(".opf"):
            return name
    return None


# ---------------------------------------------------------------------------
# 4. IaC / CI Config Extractor (Terraform HCL, Dockerfile stages, YAML jobs)
# ---------------------------------------------------------------------------


class IACExtractor:
    source_type = SourceType.IAC

    def supports(self, filename: str, content_type: str) -> bool:
        base = posixpath.basename(filename.replace("\\", "/")).lower()
        return (
            base.endswith(".tf")
            or base.endswith(".yml")
            or base.endswith(".yaml")
            or base == "dockerfile"
            or base.startswith("dockerfile.")
        )

    def extract(self, temp_file_path: str, original_filename: str) -> list[ExtractedSection]:
        raw = Path(temp_file_path).read_text(encoding="utf-8", errors="ignore")
        sections = extract_iac_from_string(raw, original_filename)
        if not sections:
            raise ValueError(f"no extractable configuration blocks found in {original_filename}")
        return sections


def extract_iac_from_string(content: str, filename: str) -> list[ExtractedSection]:
    norm = content.replace("\r\n", "\n").replace("\r", "\n")
    if not norm.strip():
        return []
    base = posixpath.basename(filename.replace("\\", "/")).lower()
    if base.endswith(".tf"):
        return _extract_hcl_blocks(norm)
    if base == "dockerfile" or base.startswith("dockerfile."):
        return _extract_dockerfile_stages(norm)
    if base.endswith(".yml") or base.endswith(".yaml"):
        return _extract_yaml_blocks(norm, base)
    return [ExtractedSection(section_heading=f"config: {base}", unit_number=1, content=norm.strip())]


def _extract_hcl_blocks(text: str) -> list[ExtractedSection]:
    lines = text.split("\n")
    sections: list[ExtractedSection] = []
    i = 0
    while i < len(lines):
        m = _HCL_BLOCK_RE.match(lines[i].strip())
        if not m:
            i += 1
            continue
        start = i
        # Include leading comment lines directly above the block
        while start > 0 and lines[start - 1].strip().startswith(("#", "//")):
            start -= 1
        heading = lines[i].strip().rstrip("{").strip()
        depth = 0
        j = i
        while j < len(lines):
            depth += lines[j].count("{") - lines[j].count("}")
            j += 1
            if depth <= 0:
                break
        block = "\n".join(lines[start:j]).strip()
        if block:
            sections.append(ExtractedSection(section_heading=heading, unit_number=start + 1, content=block))
        i = j
    if not sections and text.strip():
        sections.append(ExtractedSection(section_heading="terraform", unit_number=1, content=text.strip()))
    return sections


def _extract_dockerfile_stages(text: str) -> list[ExtractedSection]:
    lines = text.split("\n")
    sections: list[ExtractedSection] = []
    cur_start = 1
    cur_heading = "Stage: base"
    cur_lines: list[str] = []
    stage_idx = 0

    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if stripped.upper().startswith("FROM "):
            if cur_lines and "\n".join(cur_lines).strip():
                sections.append(
                    ExtractedSection(section_heading=cur_heading, unit_number=cur_start, content="\n".join(cur_lines).strip())
                )
            stage_idx += 1
            cur_start = idx
            cur_lines = [line]
            m = re.search(r"\bAS\s+([A-Za-z0-9_.-]+)", stripped, re.I)
            cur_heading = f"Stage: {m.group(1)}" if m else f"Stage {stage_idx}"
        else:
            cur_lines.append(line)

    if cur_lines and "\n".join(cur_lines).strip():
        sections.append(
            ExtractedSection(section_heading=cur_heading, unit_number=cur_start, content="\n".join(cur_lines).strip())
        )
    return sections


def _extract_yaml_blocks(text: str, base_name: str) -> list[ExtractedSection]:
    lines = text.split("\n")
    sections: list[ExtractedSection] = []
    in_section: str | None = None  # "jobs" or "services"
    header_lines: list[str] = []
    cur_name: str | None = None
    cur_start = 1
    cur_lines: list[str] = []

    def flush_block() -> None:
        nonlocal cur_name, cur_lines
        if cur_name and cur_lines:
            prefix = "job" if in_section == "jobs" else "service"
            sections.append(
                ExtractedSection(
                    section_heading=f"{prefix}: {cur_name}",
                    unit_number=cur_start,
                    content="\n".join(cur_lines).rstrip(),
                )
            )
        cur_name = None
        cur_lines = []

    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not line.startswith((" ", "\t")) and stripped and not stripped.startswith("#"):
            flush_block()
            key = stripped.split(":", 1)[0].strip()
            if key in ("jobs", "services"):
                if header_lines and not sections:
                    sections.append(
                        ExtractedSection(
                            section_heading=f"config: {base_name}",
                            unit_number=1,
                            content="\n".join(header_lines).strip(),
                        )
                    )
                in_section = key
                continue
            in_section = None
            header_lines.append(line)
            continue

        if in_section in ("jobs", "services"):
            m = re.match(r"^  ([A-Za-z0-9_.-]+):\s*$", line)
            if m:
                flush_block()
                cur_name = m.group(1)
                cur_start = idx
                cur_lines = [line]
            elif cur_name:
                cur_lines.append(line)
        else:
            header_lines.append(line)

    flush_block()
    if not sections and text.strip():
        sections.append(ExtractedSection(section_heading=f"config: {base_name}", unit_number=1, content=text.strip()))
    return sections
