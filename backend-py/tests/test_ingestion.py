from __future__ import annotations

import json
import zipfile
from pathlib import Path
from uuid import uuid4

import pytest

from app.models import SourceType
from app.services.chunkers import ExtractedSection, chunk_code_file, chunk_sections
from app.services.extractors import EPUBExtractor, NotebookExtractor, extract_iac_from_string
from app.services.filters import is_eligible_code_file


def test_code_file_filter_includes_workflows_and_skips_cache():
    assert is_eligible_code_file(".github/workflows/ci.yml", 2048, 102400)
    assert not is_eligible_code_file(".git/config", 512, 102400)
    assert not is_eligible_code_file("node_modules/pkg/index.js", 512, 102400)
    assert not is_eligible_code_file("src/app.min.js", 512, 102400)
    assert is_eligible_code_file("Dockerfile", 400, 102400)
    assert not is_eligible_code_file("graphify-out/cache/ast/abc.json", 400, 102400)


def test_code_chunker_tracks_lines_and_utf8_emojis():
    body = "".join("def handler_line(): return True  # rocket 🚀 status ✅\n" for _ in range(90))
    chunks = chunk_code_file(uuid4(), str(uuid4()), "app/main.py", body, max_chunk_chars=600)
    assert len(chunks) >= 2
    assert chunks[0].content.startswith("// File: app/main.py\n")
    assert chunks[0].metadata["startLine"] == 1
    assert chunks[1].metadata["startLine"] <= chunks[0].metadata["endLine"]


def test_notebook_extractor_skips_base64_and_pairs_cells(tmp_path: Path):
    nb_path = tmp_path / "analysis.ipynb"
    huge_plot = "A" * 50000
    nb = {
        "metadata": {"kernelspec": {"language": "python"}},
        "cells": [
            {"cell_type": "markdown", "source": ["# Data Cleaning\n", "Drop nulls before training."]},
            {
                "cell_type": "code",
                "source": ["df = df.dropna()\n", "print(len(df))"],
                "outputs": [{"data": {"image/png": huge_plot}}],
            },
        ],
    }
    nb_path.write_text(json.dumps(nb), encoding="utf-8")

    sections = NotebookExtractor().extract(str(nb_path), "analysis.ipynb")
    assert len(sections) == 1
    assert sections[0].section_heading == "Data Cleaning"
    assert sections[0].unit_number == 2
    assert "AAAA" not in sections[0].content
    assert "```python" in sections[0].content


def test_iac_extractor_terraform_dockerfile_yaml():
    tf = '# Primary VPC\nresource "aws_vpc" "main" {\n  cidr_block = "10.0.0.0/16"\n}\n\nvariable "env" {\n  default = "prod"\n}\n'
    tf_secs = extract_iac_from_string(tf, "main.tf")
    assert len(tf_secs) == 2
    assert 'resource "aws_vpc" "main"' in (tf_secs[0].section_heading or "")

    df = "FROM python:3.12-slim AS builder\nRUN echo hi\n\nFROM python:3.12-slim\nCOPY --from=builder /app /app\n"
    df_secs = extract_iac_from_string(df, "Dockerfile")
    assert len(df_secs) == 2 and df_secs[0].section_heading == "Stage: builder"

    ci = "name: CI\non: [push]\njobs:\n  test:\n    runs-on: ubuntu-latest\n  deploy:\n    needs: test\n"
    ci_secs = extract_iac_from_string(ci, "ci.yml")
    assert [s.section_heading for s in ci_secs] == ["config: ci.yml", "job: test", "job: deploy"]


def test_epub_extractor_and_drm_rejection(tmp_path: Path):
    def _build_epub(dest: Path, encrypted: bool) -> None:
        with zipfile.ZipFile(dest, "w") as zf:
            zf.writestr("META-INF/container.xml", '<container><rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles></container>')
            zf.writestr("OEBPS/content.opf", '<package><manifest><item id="c1" href="c1.xhtml"/></manifest><spine><itemref idref="c1"/></spine></package>')
            zf.writestr("OEBPS/c1.xhtml", "<html><body><h1>Distributed Consensus</h1><p>Raft decomposes consensus into leader election and log replication.</p></body></html>")
            if encrypted:
                zf.writestr("META-INF/encryption.xml", "<encryption><EncryptedData/></encryption>")

    valid = tmp_path / "spec.epub"
    _build_epub(valid, False)
    secs = EPUBExtractor().extract(str(valid), "spec.epub")
    assert len(secs) == 1 and secs[0].section_heading == "Distributed Consensus"

    chunks = chunk_sections(uuid4(), str(uuid4()), SourceType.EPUB, "spec.epub", secs, max_chunk_chars=1500)
    assert chunks and chunks[0].content.startswith("[Book: spec.epub | Chapter 1")

    drm = tmp_path / "drm.epub"
    _build_epub(drm, True)
    with pytest.raises(ValueError, match="DRM"):
        EPUBExtractor().extract(str(drm), "drm.epub")
