from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Generic, TypeVar

K = TypeVar("K")
V = TypeVar("V")


class TTLLRUCache(Generic[K, V]):
    """Thread-safe bounded LRU cache with monotonic TTL eviction."""

    def __init__(self, capacity: int, ttl_seconds: float) -> None:
        self._capacity = max(1, capacity)
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._store: OrderedDict[K, tuple[V, float]] = OrderedDict()

    def get(self, key: K) -> tuple[V | None, bool]:
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None, False
            val, expires_at = entry
            if now >= expires_at:
                del self._store[key]
                return None, False
            self._store.move_to_end(key)
            return val, True

    def put(self, key: K, value: V) -> None:
        expires_at = time.monotonic() + self._ttl
        with self._lock:
            self._store[key] = (value, expires_at)
            self._store.move_to_end(key)
            while len(self._store) > self._capacity:
                self._store.popitem(last=False)

    def delete_if(self, predicate: Callable[[K, V], bool]) -> None:
        with self._lock:
            keys = [k for k, (v, _) in self._store.items() if predicate(k, v)]
            for k in keys:
                self._store.pop(k, None)
