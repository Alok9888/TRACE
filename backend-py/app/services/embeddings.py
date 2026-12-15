from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Protocol

import httpx

from app.cache import TTLLRUCache

logger = logging.getLogger("trace.embeddings")

MODEL_NAME = "@cf/baai/bge-small-en-v1.5"
DIMENSIONS = 384
BATCH_SIZE = 64
MAX_CONCURRENT_BATCHES = 3
CACHE_TTL_SECONDS = 30 * 60
QUERY_CACHE_CAPACITY = 1000
CHUNK_CACHE_CAPACITY = 3000
QUERY_TIMEOUT_SECONDS = 8.0
INDEX_TIMEOUT_SECONDS = 45.0
QUERY_RETRY_BACKOFF = (0.4, 1.2)
INDEX_RETRY_BACKOFF = (1.5, 3.0, 6.0)


class Embedder(Protocol):
    async def embed_query(self, text: str) -> list[float]: ...
    async def embed_batch(self, texts: list[str]) -> list[list[float]]: ...


class CloudflareAPIError(RuntimeError):
    def __init__(self, status_code: int, body: str) -> None:
        super().__init__(f"cloudflare embedding HTTP {status_code}: {body}")
        self.status_code = status_code
        self.body = body


def _normalize_query(text: str) -> str:
    return " ".join(text.lower().split())


def _hash_key(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()


def _is_valid_vector(vec: list[float]) -> bool:
    return len(vec) == DIMENSIONS and any(x != 0.0 for x in vec)


class CloudflareEmbedder:
    """Direct HTTP/2 Cloudflare Workers AI client with fixed 64-chunk batches and dual LRU caches.

    Intentionally avoids token-capped batch splitting so ~1,900 chunks embed in ~31 calls
    instead of 100+ round-trips.
    """

    def __init__(self, account_id: str, api_token: str) -> None:
        self._account_id = account_id.strip()
        self._api_token = api_token.strip()
        self._endpoint = f"https://api.cloudflare.com/client/v4/accounts/{self._account_id}/ai/run/{MODEL_NAME}"
        self._client = httpx.AsyncClient(
            http2=True,
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=16, keepalive_expiry=90.0),
        )
        self._query_cache: TTLLRUCache[str, list[float]] = TTLLRUCache(QUERY_CACHE_CAPACITY, CACHE_TTL_SECONDS)
        self._chunk_cache: TTLLRUCache[str, list[float]] = TTLLRUCache(CHUNK_CACHE_CAPACITY, CACHE_TTL_SECONDS)
        self._batch_sem = asyncio.Semaphore(MAX_CONCURRENT_BATCHES)

    async def warm_up(self) -> None:
        try:
            await self._client.head("https://api.cloudflare.com", timeout=3.0)
        except Exception:
            pass

    async def close(self) -> None:
        await self._client.aclose()

    async def embed_query(self, text: str) -> list[float]:
        norm_key = _hash_key(_normalize_query(text))
        raw_key = _hash_key(text)

        vec, hit = self._query_cache.get(norm_key)
        if hit and vec is not None:
            return vec
        vec, hit = self._chunk_cache.get(raw_key)
        if hit and vec is not None:
            return vec

        vecs = await self._embed_with_retry([text], QUERY_TIMEOUT_SECONDS, QUERY_RETRY_BACKOFF)
        if not vecs or not _is_valid_vector(vecs[0]):
            raise RuntimeError("invalid or zero embedding vector returned for query")
        self._query_cache.put(norm_key, vecs[0])
        return vecs[0]

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []

        resolved: list[list[float] | None] = [None] * len(texts)
        miss_indices: list[int] = []
        miss_texts: list[str] = []

        for i, text in enumerate(texts):
            vec, hit = self._chunk_cache.get(_hash_key(text))
            if hit and vec is not None:
                resolved[i] = vec
                continue
            vec, hit = self._query_cache.get(_hash_key(_normalize_query(text)))
            if hit and vec is not None:
                resolved[i] = vec
                continue
            miss_indices.append(i)
            miss_texts.append(text)

        if not miss_texts:
            return [v for v in resolved if v is not None]

        async def _run_slice(start: int, end: int) -> None:
            batch = miss_texts[start:end]
            async with self._batch_sem:
                vecs = await self._embed_with_retry(batch, INDEX_TIMEOUT_SECONDS, INDEX_RETRY_BACKOFF)
            if len(vecs) != len(batch):
                raise RuntimeError(f"cloudflare embedding count mismatch: expected {len(batch)} got {len(vecs)}")
            for j, v in enumerate(vecs):
                if not _is_valid_vector(v):
                    raise RuntimeError(f"invalid or zero embedding vector at index {start + j}")
                resolved[miss_indices[start + j]] = v
                self._chunk_cache.put(_hash_key(batch[j]), v)

        tasks = [
            asyncio.create_task(_run_slice(s, min(s + BATCH_SIZE, len(miss_texts))))
            for s in range(0, len(miss_texts), BATCH_SIZE)
        ]
        await asyncio.gather(*tasks)
        return [v for v in resolved if v is not None]

    async def _embed_with_retry(
        self,
        texts: list[str],
        timeout: float,
        backoff: tuple[float, ...],
    ) -> list[list[float]]:
        last_err: Exception | None = None
        for attempt in range(len(backoff) + 1):
            try:
                return await self._call_api(texts, timeout)
            except CloudflareAPIError as exc:
                last_err = exc
                if 400 <= exc.status_code < 500 and exc.status_code != 429:
                    raise
                if attempt >= len(backoff):
                    raise
            except Exception as exc:
                last_err = exc
                if attempt >= len(backoff):
                    raise
            delay = backoff[attempt]
            logger.warning("cloudflare embedding retry attempt=%d delay=%.1fs err=%s", attempt + 1, delay, last_err)
            await asyncio.sleep(delay)
        assert last_err is not None
        raise last_err

    async def _call_api(self, texts: list[str], timeout: float) -> list[list[float]]:
        if not self._account_id or not self._api_token:
            raise RuntimeError("CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN must be configured")

        resp = await self._client.post(
            self._endpoint,
            json={"text": texts},
            headers={
                "Authorization": f"Bearer {self._api_token}",
                "Content-Type": "application/json",
                "Accept-Encoding": "gzip",
            },
            timeout=timeout,
        )
        if resp.status_code != 200:
            raise CloudflareAPIError(resp.status_code, resp.text[:2048])

        payload = resp.json()
        data = (payload.get("result") or {}).get("data") or []
        if not data:
            raise RuntimeError("cloudflare embedding returned empty data")
        return [[float(x) for x in row] for row in data]
