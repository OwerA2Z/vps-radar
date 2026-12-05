from __future__ import annotations

import threading
import time

from app.cache import TTLCache


def test_ttl_cache_lru_eviction_and_expiry():
    cache = TTLCache(maxsize=2)
    assert cache.get_or_set("k1", 60, lambda: "v1") == "v1"
    assert cache.get_or_set("k2", 60, lambda: "v2") == "v2"
    # 访问 k1 刷新其 LRU 顺序，k2 变为最久未使用
    assert cache.get_or_set("k1", 60, lambda: "v1-new") == "v1"
    # 写入 k3 后应淘汰 k2，保留 k1 与 k3
    assert cache.get_or_set("k3", 60, lambda: "v3") == "v3"
    assert len(cache) == 2

    calls = {"k1": 0, "k2": 0}
    assert cache.get_or_set("k1", 60, lambda: (calls.__setitem__("k1", calls["k1"] + 1) or "reloaded")) == "v1"
    assert calls["k1"] == 0

    assert cache.get_or_set("k2", 60, lambda: (calls.__setitem__("k2", calls["k2"] + 1) or "v2-reloaded")) == "v2-reloaded"
    assert calls["k2"] == 1

    # TTL 过期自动清理
    short_cache = TTLCache(maxsize=4)
    assert short_cache.get_or_set("exp", 0.05, lambda: "old") == "old"
    time.sleep(0.08)
    assert len(short_cache) == 0
    assert short_cache.get_or_set("exp", 60, lambda: "fresh") == "fresh"


def test_ttl_cache_cache_if_skips_empty_results():
    cache = TTLCache(maxsize=10)
    counter = {"n": 0}

    def load_empty() -> dict:
        counter["n"] += 1
        return {"items": []}

    r1 = cache.get_or_set("empty:key", 60, load_empty, cache_if=lambda v: bool(v["items"]))
    r2 = cache.get_or_set("empty:key", 60, load_empty, cache_if=lambda v: bool(v["items"]))
    assert r1 == {"items": []}
    assert r2 == {"items": []}
    assert counter["n"] == 2
    assert len(cache) == 0

    # 兼容旧的 (key, loader, ttl=..., cache_if=...) 签名
    r3 = cache.get_or_set("nonempty:key", lambda: {"items": [1]}, ttl=60, cache_if=lambda v: bool(v["items"]))
    assert r3 == {"items": [1]}
    assert len(cache) == 1


def test_ttl_cache_singleflight_same_key_and_parallel_different_keys():
    cache = TTLCache(maxsize=16)
    load_calls = {"same": 0}
    load_lock = threading.Lock()
    barrier = threading.Barrier(6)

    def slow_loader() -> str:
        with load_lock:
            load_calls["same"] += 1
        time.sleep(0.08)
        return "computed"

    results: list[str] = []
    res_lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        val = cache.get_or_set("hot-key", 60, slow_loader)
        with res_lock:
            results.append(val)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results == ["computed"] * 6
    assert load_calls["same"] == 1

    # 验证不同 key 之间不会相互阻塞
    started = threading.Event()
    other_done = threading.Event()

    def block_key_a() -> str:
        started.set()
        assert other_done.wait(timeout=2.0), "不同 key 被错误阻塞"
        return "a"

    def run_key_a() -> None:
        cache.get_or_set("key-a", 60, block_key_a)

    ta = threading.Thread(target=run_key_a)
    ta.start()
    assert started.wait(timeout=2.0)
    assert cache.get_or_set("key-b", 60, lambda: "b") == "b"
    other_done.set()
    ta.join(timeout=2.0)
    assert not ta.is_alive()
