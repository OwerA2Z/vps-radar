from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Any, Callable, TypeVar, overload

from app.config import get_cache_ttl_seconds

T = TypeVar("T")


class TTLCache:
    """线程安全的有界 LRU+TTL 缓存，支持按 key 的 singleflight 防并发击穿与条件写入。"""

    def __init__(self, maxsize: int = 512) -> None:
        if maxsize < 1:
            raise ValueError("maxsize must be >= 1")
        self._maxsize = int(maxsize)
        self._lock = threading.Lock()
        self._store: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        # key -> [key_lock, waiter_count]，用于按 key 串行加载并在引用归零后自动回收
        self._inflight: dict[str, list[Any]] = {}
        self._generation = 0

    @property
    def maxsize(self) -> int:
        return self._maxsize

    def __len__(self) -> int:
        with self._lock:
            self._purge_expired_locked(time.monotonic())
            return len(self._store)

    def _purge_expired_locked(self, now: float) -> None:
        expired_keys = [k for k, (expires_at, _) in self._store.items() if expires_at <= now]
        for k in expired_keys:
            self._store.pop(k, None)

    def _evict_if_needed_locked(self) -> None:
        while len(self._store) > self._maxsize:
            self._store.popitem(last=False)

    def _acquire_key_lock(self, key: str) -> threading.Lock:
        with self._lock:
            entry = self._inflight.get(key)
            if entry is None:
                key_lock = threading.Lock()
                self._inflight[key] = [key_lock, 1]
                return key_lock
            entry[1] += 1
            return entry[0]

    def _release_key_lock_ref(self, key: str) -> None:
        with self._lock:
            entry = self._inflight.get(key)
            if entry is None:
                return
            entry[1] -= 1
            if entry[1] <= 0:
                self._inflight.pop(key, None)

    @overload
    def get_or_set(
        self,
        key: str,
        ttl: int | float | None,
        loader: Callable[[], T],
        cache_if: Callable[[T], bool] | None = None,
    ) -> T: ...

    @overload
    def get_or_set(
        self,
        key: str,
        loader: Callable[[], T],
        ttl: int | float | None = None,
        cache_if: Callable[[T], bool] | None = None,
    ) -> T: ...

    def get_or_set(
        self,
        key: str,
        *args: Any,
        ttl: int | float | None = None,
        loader: Callable[[], T] | None = None,
        cache_if: Callable[[T], bool] | None = None,
    ) -> T:
        # 兼容两种调用约定：
        # 1) get_or_set(key, ttl, loader, cache_if=None)
        # 2) get_or_set(key, loader, ttl=None, cache_if=None)
        resolved_ttl = ttl
        resolved_loader = loader
        resolved_cache_if = cache_if

        if len(args) > 3:
            raise TypeError(f"get_or_set takes at most 4 positional arguments, got {len(args) + 1}")

        if len(args) >= 1:
            if callable(args[0]):
                if resolved_loader is not None:
                    raise TypeError("get_or_set got multiple values for argument 'loader'")
                resolved_loader = args[0]
                if len(args) >= 2:
                    if resolved_ttl is not None:
                        raise TypeError("get_or_set got multiple values for argument 'ttl'")
                    resolved_ttl = args[1]
                if len(args) == 3:
                    if resolved_cache_if is not None:
                        raise TypeError("get_or_set got multiple values for argument 'cache_if'")
                    resolved_cache_if = args[2]
            else:
                if resolved_ttl is not None:
                    raise TypeError("get_or_set got multiple values for argument 'ttl'")
                resolved_ttl = args[0]
                if len(args) >= 2:
                    if resolved_loader is not None:
                        raise TypeError("get_or_set got multiple values for argument 'loader'")
                    resolved_loader = args[1]
                if len(args) == 3:
                    if resolved_cache_if is not None:
                        raise TypeError("get_or_set got multiple values for argument 'cache_if'")
                    resolved_cache_if = args[2]

        if not callable(resolved_loader):
            raise TypeError("get_or_set requires a callable loader")

        effective_ttl = float(get_cache_ttl_seconds()) if resolved_ttl is None else float(resolved_ttl)
        if effective_ttl <= 0:
            return resolved_loader()

        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is not None:
                if entry[0] > now:
                    self._store.move_to_end(key)
                    return entry[1]
                self._store.pop(key, None)
            self._purge_expired_locked(now)

        key_lock = self._acquire_key_lock(key)
        try:
            with key_lock:
                now2 = time.monotonic()
                with self._lock:
                    entry2 = self._store.get(key)
                    if entry2 is not None and entry2[0] > now2:
                        self._store.move_to_end(key)
                        return entry2[1]
                    if entry2 is not None:
                        self._store.pop(key, None)
                    load_gen = self._generation

                value = resolved_loader()

                should_cache = True if resolved_cache_if is None else bool(resolved_cache_if(value))
                if should_cache:
                    now3 = time.monotonic()
                    with self._lock:
                        if self._generation == load_gen:
                            self._purge_expired_locked(now3)
                            self._store[key] = (now3 + effective_ttl, value)
                            self._store.move_to_end(key)
                            self._evict_if_needed_locked()
                return value
        finally:
            self._release_key_lock_ref(key)

    def clear(self) -> None:
        with self._lock:
            self._generation += 1
            self._store.clear()


api_cache = TTLCache(maxsize=512)
