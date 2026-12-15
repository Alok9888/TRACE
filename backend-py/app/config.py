from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit


@dataclass(frozen=True)
class Settings:
    port: int
    database_url: str
    vector_table: str
    cors_allowed_origins: list[str]

    cloudflare_account_id: str
    cloudflare_api_token: str

    groq_api_key: str
    groq_base_url: str
    groq_fast_model: str
    groq_chat_models: list[str]
    groq_reasoning_effort: str
    groq_max_tokens: int
    gemini_api_key: str
    gemini_chat_model: str

    github_token: str
    github_api_delay_ms: int
    max_file_bytes: int
    code_chunk_size: int
    semantic_chunk_size: int
    max_upload_bytes: int
    db_max_conns: int
    db_min_conns: int


_TABLE_RE = re.compile(r"^[A-Za-z0-9_]+$")


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val


def _env_or(key: str, fallback: str) -> str:
    val = os.environ.get(key, "").strip()
    return val if val else fallback


def _env_int(key: str, fallback: int) -> int:
    val = os.environ.get(key, "").strip()
    if not val:
        return fallback
    try:
        return int(val)
    except ValueError:
        return fallback


def _split_csv(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(",") if part.strip()]


def _sanitize_table_name(raw: str) -> str:
    cleaned = raw.strip() or "trace_vectors_cf_384"
    if not _TABLE_RE.match(cleaned):
        raise ValueError(f"Invalid PGVECTOR_TABLE identifier: {raw!r}")
    return cleaned


def resolve_database_url() -> str:
    raw = os.environ.get("DATABASE_URL", "").strip()
    if raw:
        return raw.removeprefix("jdbc:")

    jdbc_url = os.environ.get("SPRING_DATASOURCE_URL", "").strip()
    if not jdbc_url:
        return "postgres://postgres:postgres@localhost:5433/trace?sslmode=disable"

    cleaned = jdbc_url.removeprefix("jdbc:")
    parsed = urlsplit(cleaned)
    user = os.environ.get("SPRING_DATASOURCE_USERNAME", "").strip()
    password = os.environ.get("SPRING_DATASOURCE_PASSWORD", "")
    if user and "@" not in parsed.netloc:
        creds = quote(user, safe="")
        if password:
            creds = f"{creds}:{quote(password, safe='')}"
        netloc = f"{creds}@{parsed.netloc}"
        return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))
    return cleaned


def load_settings() -> Settings:
    _load_dotenv(Path(".env"))
    default_models = "llama-3.3-70b-versatile,llama-3.1-8b-instant,openai/gpt-oss-20b,openai/gpt-oss-120b"
    return Settings(
        port=_env_int("PORT", 8080),
        database_url=resolve_database_url(),
        vector_table=_sanitize_table_name(_env_or("PGVECTOR_TABLE", "trace_vectors_cf_384")),
        cors_allowed_origins=_split_csv(_env_or("APP_CORS_ALLOWED_ORIGINS", "http://localhost:3000")),
        cloudflare_account_id=os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip(),
        cloudflare_api_token=os.environ.get("CLOUDFLARE_API_TOKEN", "").strip(),
        groq_api_key=os.environ.get("GROQ_API_KEY", "").strip(),
        groq_base_url=_env_or("GROQ_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/"),
        groq_fast_model=_env_or("GROQ_FAST_MODEL", "llama-3.1-8b-instant"),
        groq_chat_models=_split_csv(_env_or("GROQ_CHAT_MODELS", default_models)),
        groq_reasoning_effort=_env_or("GROQ_REASONING_EFFORT", "low"),
        groq_max_tokens=_env_int("GROQ_MAX_TOKENS", 1024),
        gemini_api_key=os.environ.get("GOOGLE_GENAI_API_KEY", "").strip(),
        gemini_chat_model=_env_or("GEMINI_CHAT_MODEL", "gemini-2.5-flash"),
        github_token=os.environ.get("GITHUB_TOKEN", "").strip(),
        github_api_delay_ms=_env_int("GITHUB_API_DELAY_MS", 50),
        max_file_bytes=_env_int("INDEXING_MAX_FILE_BYTES", 102400),
        code_chunk_size=_env_int("INDEXING_CHUNK_SIZE", 1600),
        semantic_chunk_size=_env_int("INDEXING_SEMANTIC_CHUNK_SIZE", 1500),
        max_upload_bytes=20 * 1024 * 1024,
        db_max_conns=_env_int("DB_MAX_CONNS", 8),
        db_min_conns=_env_int("DB_MIN_CONNS", 2),
    )
