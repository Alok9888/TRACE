from __future__ import annotations

import asyncio
import base64
import logging
import os
import tempfile
import time
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import quote

import httpx

logger = logging.getLogger("trace.github")

API_BASE = "https://api.github.com"
RETRY_BACKOFF = (2.0, 4.0, 8.0)
MAX_RETRY_AFTER = 15.0


class RepoNotFoundError(Exception):
    pass


@dataclass
class RepoMetadata:
    id: int
    full_name: str
    private: bool
    default_branch: str
    language: str | None
    html_url: str | None
    description: str | None


@dataclass
class TreeEntry:
    path: str
    type: str
    sha: str
    size: int


def _encode_path_segments(file_path: str) -> str:
    return "/".join(quote(seg, safe="") for seg in file_path.split("/"))


def _strip_top_level_dir(entry: str) -> str:
    idx = entry.find("/")
    return entry[idx + 1 :] if idx >= 0 else entry


def _is_rate_limit(headers: httpx.Headers, body: str) -> bool:
    if headers.get("x-ratelimit-remaining") == "0" or headers.get("retry-after"):
        return True
    low = body.lower()
    return "rate limit" in low or "secondary rate" in low


def _parse_retry_after(headers: httpx.Headers) -> float:
    ra = (headers.get("retry-after") or "").strip()
    if ra.isdigit() and int(ra) > 0:
        return min(float(int(ra)), MAX_RETRY_AFTER)
    reset = (headers.get("x-ratelimit-reset") or "").strip()
    if reset.isdigit():
        delta = int(reset) - time.time()
        if delta > 0:
            return min(delta, MAX_RETRY_AFTER)
    return 0.0


class GitHubClient:
    def __init__(self, token: str = "", api_delay_ms: int = 50) -> None:
        self._token = token.strip()
        self._api_delay = max(0, api_delay_ms) / 1000.0
        self._client = httpx.AsyncClient(
            http2=True,
            follow_redirects=True,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=90.0),
        )

    async def close(self) -> None:
        await self._client.aclose()

    def _api_headers(self) -> dict[str, str]:
        h = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "TRACE",
        }
        if self._token:
            h["Authorization"] = f"Bearer {self._token}"
        return h

    async def pause_for_rate_limit(self) -> None:
        if self._api_delay > 0:
            await asyncio.sleep(self._api_delay)

    async def get_repository(self, owner: str, repo: str) -> RepoMetadata:
        url = f"{API_BASE}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
        data = await self._get_json_with_retry(url, timeout=20.0)
        return RepoMetadata(
            id=int(data["id"]),
            full_name=str(data.get("full_name") or f"{owner}/{repo}"),
            private=bool(data.get("private", False)),
            default_branch=str(data.get("default_branch") or "main"),
            language=data.get("language") or None,
            html_url=data.get("html_url") or None,
            description=data.get("description") or None,
        )

    async def get_repo_tree(self, owner: str, repo: str, branch: str) -> list[TreeEntry]:
        url = f"{API_BASE}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/git/trees/{quote(branch, safe='')}?recursive=1"
        data = await self._get_json_with_retry(url, timeout=30.0)
        out: list[TreeEntry] = []
        for item in data.get("tree") or []:
            out.append(
                TreeEntry(
                    path=str(item.get("path") or ""),
                    type=str(item.get("type") or ""),
                    sha=str(item.get("sha") or ""),
                    size=int(item.get("size") or 0),
                )
            )
        return out

    async def get_raw_file_content(self, owner: str, repo: str, branch: str, file_path: str) -> str:
        raw_url = (
            f"https://raw.githubusercontent.com/{quote(owner, safe='')}/{quote(repo, safe='')}/"
            f"{quote(branch, safe='')}/{_encode_path_segments(file_path)}"
        )
        try:
            resp = await self._client.get(raw_url, headers={"User-Agent": "TRACE"}, timeout=15.0)
            if resp.status_code == 200:
                return resp.text
        except Exception:
            pass
        return await self.get_file_content(owner, repo, file_path)

    async def get_file_content(self, owner: str, repo: str, file_path: str) -> str:
        url = f"{API_BASE}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/contents/{_encode_path_segments(file_path)}"
        data = await self._get_json_with_retry(url, timeout=20.0)
        content = str(data.get("content") or "")
        if not content:
            return ""
        if data.get("encoding") == "base64":
            cleaned = content.replace("\n", "").replace("\r", "")
            return base64.b64decode(cleaned).decode("utf-8", errors="ignore")
        return content

    async def stream_repo_zipball(
        self,
        owner: str,
        repo: str,
        branch: str,
        max_file_bytes: int,
        is_eligible: Callable[[str, int], bool],
        on_file: Callable[[str, str], Awaitable[None]],
    ) -> int:
        url = f"{API_BASE}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/zipball/{quote(branch, safe='')}"
        tmp_path: str | None = None
        try:
            tmp_path = await self._download_zip_with_retry(url)
            streamed = 0
            with zipfile.ZipFile(tmp_path, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    rel = _strip_top_level_dir(info.filename)
                    if not rel or not is_eligible(rel, info.file_size):
                        continue
                    with zf.open(info, "r") as fp:
                        raw = fp.read(max_file_bytes + 1)
                    if not raw or len(raw) > max_file_bytes:
                        continue
                    await on_file(rel, raw.decode("utf-8", errors="ignore"))
                    streamed += 1
            return streamed
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    async def _download_zip_with_retry(self, url: str) -> str:
        last_err: Exception | None = None
        for attempt in range(len(RETRY_BACKOFF) + 1):
            fd, tmp_path = tempfile.mkstemp(prefix="trace-zipball-", suffix=".zip")
            try:
                async with self._client.stream("GET", url, headers=self._api_headers(), timeout=120.0) as resp:
                    if resp.status_code == 404:
                        os.close(fd)
                        os.remove(tmp_path)
                        raise RepoNotFoundError("Repo not found or private")
                    if resp.status_code != 200:
                        body = (await resp.aread()).decode("utf-8", errors="ignore")[:512]
                        os.close(fd)
                        os.remove(tmp_path)
                        err = RuntimeError(f"github zipball HTTP {resp.status_code}: {body}")
                        retryable = resp.status_code == 429 or resp.status_code >= 500 or (
                            resp.status_code == 403 and _is_rate_limit(resp.headers, body)
                        )
                        if not retryable or attempt >= len(RETRY_BACKOFF):
                            raise err
                        delay = _parse_retry_after(resp.headers) or RETRY_BACKOFF[attempt]
                        await asyncio.sleep(delay)
                        continue
                    with os.fdopen(fd, "wb") as out:
                        async for chunk in resp.aiter_bytes(65536):
                            out.write(chunk)
                    return tmp_path
            except RepoNotFoundError:
                raise
            except Exception as exc:
                last_err = exc
                try:
                    os.close(fd)
                except OSError:
                    pass
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                if attempt >= len(RETRY_BACKOFF):
                    raise
                await asyncio.sleep(RETRY_BACKOFF[attempt])
        assert last_err is not None
        raise last_err

    async def _get_json_with_retry(self, url: str, timeout: float) -> dict:
        last_err: Exception | None = None
        for attempt in range(len(RETRY_BACKOFF) + 1):
            try:
                resp = await self._client.get(url, headers=self._api_headers(), timeout=timeout)
                if resp.status_code == 404:
                    raise RepoNotFoundError("Repo not found or private")
                if resp.status_code == 200:
                    return resp.json()
                body = resp.text[:1024]
                err = RuntimeError(f"github HTTP {resp.status_code}: {body}")
                retryable = resp.status_code == 429 or resp.status_code >= 500 or (
                    resp.status_code == 403 and _is_rate_limit(resp.headers, body)
                )
                if not retryable or attempt >= len(RETRY_BACKOFF):
                    raise err
                delay = _parse_retry_after(resp.headers) or RETRY_BACKOFF[attempt]
                logger.warning("github retry op=%s status=%d delay=%.1fs", url, resp.status_code, delay)
                await asyncio.sleep(delay)
            except RepoNotFoundError:
                raise
            except Exception as exc:
                last_err = exc
                if attempt >= len(RETRY_BACKOFF):
                    raise
                await asyncio.sleep(RETRY_BACKOFF[attempt])
        assert last_err is not None
        raise last_err
