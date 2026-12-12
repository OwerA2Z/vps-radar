from __future__ import annotations

import threading
import time

import httpx
import pytest
from sqlalchemy import select

from app import collector, seed, worker
from app.cache import api_cache
from app.db import (
    analytics_lock_id,
    dispose_all_engines,
    get_conn,
    get_write_conn,
    http_fetch_state,
    init_db,
    raw_posts,
    sync_meta,
    trade_records,
)


SAMPLE_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <title>NodeSeek</title>
    <item>
      <title>【出】DMIT LAX.EB.WEE 溢价120出 原油</title>
      <link>https://www.nodeseek.com/post-70001-1</link>
      <guid>https://www.nodeseek.com/post-70001-1</guid>
      <category>trade</category>
      <dc:creator>rss_seller_1</dc:creator>
      <pubDate>Fri, 04 Dec 2026 10:00:00 GMT</pubDate>
      <description>大妈 LAX.EB.WEE 溢价120元出</description>
    </item>
  </channel>
</rss>
"""

SAMPLE_RSS_UPDATED = SAMPLE_RSS.replace("溢价120出", "溢价150出").replace("溢价120元出", "溢价150元出")


def test_sync_rss_etag_304_and_skip_unchanged_recompute(tmp_path, monkeypatch):
    db_path = tmp_path / "rss_etag.db"
    dispose_all_engines()
    init_db(db_path)

    captured_headers: list[dict[str, str]] = []
    parse_calls: list[str] = []
    recompute_calls: list[int] = []

    orig_parse = collector.parse_trade_post
    orig_recompute = collector.recompute_analytics

    def spy_parse(post, allow_llm=True):
        parse_calls.append(str(post["post_id"]))
        return orig_parse(post, allow_llm=False)

    def spy_recompute(conn, is_demo):
        recompute_calls.append(is_demo)
        return orig_recompute(conn, is_demo)

    monkeypatch.setattr(collector, "parse_trade_post", spy_parse)
    monkeypatch.setattr(collector, "recompute_analytics", spy_recompute)

    responses = [
        httpx.Response(
            200,
            text=SAMPLE_RSS,
            headers={"ETag": '"etag-v1"', "Last-Modified": "Fri, 04 Dec 2026 10:00:00 GMT"},
            request=httpx.Request("GET", "https://rss.example.test/"),
        ),
        httpx.Response(
            304,
            headers={"ETag": '"etag-v1"'},
            request=httpx.Request("GET", "https://rss.example.test/"),
        ),
        httpx.Response(
            200,
            text=SAMPLE_RSS,
            headers={"ETag": '"etag-v2"'},
            request=httpx.Request("GET", "https://rss.example.test/"),
        ),
        httpx.Response(
            200,
            text=SAMPLE_RSS_UPDATED,
            headers={"ETag": '"etag-v3"'},
            request=httpx.Request("GET", "https://rss.example.test/"),
        ),
    ]

    def fake_fetch(target_url, headers):
        captured_headers.append(dict(headers))
        return responses.pop(0)

    monkeypatch.setattr(collector, "_fetch_rss_response", fake_fetch)

    # 第 1 次：200 新增 -> 解析 + 重算 + 持久化 ETag
    r1 = collector.sync_rss_once(db_path=db_path, rss_url="https://rss.example.test/")
    assert r1["status"] == "ok"
    assert r1["added"] == 1
    assert r1["recomputed"] == 1
    assert parse_calls == ["70001"]
    assert len(recompute_calls) == 1

    with get_conn(db_path) as conn:
        st = conn.execute(select(http_fetch_state)).mappings().first()
        assert st is not None
        assert st["etag"] == '"etag-v1"'
        assert st["last_modified"] == "Fri, 04 Dec 2026 10:00:00 GMT"

    # 第 2 次：自动携带 If-None-Match / If-Modified-Since，收到 304 -> 跳过解析与重算
    r2 = collector.sync_rss_once(db_path=db_path, rss_url="https://rss.example.test/")
    assert r2["status"] == "ok"
    assert r2["not_modified"] is True
    with get_conn(db_path) as conn:
        assert collector.sync_outcomes(conn) == [True, True]
    assert captured_headers[1].get("If-None-Match") == '"etag-v1"'
    assert captured_headers[1].get("If-Modified-Since") == "Fri, 04 Dec 2026 10:00:00 GMT"
    assert parse_calls == ["70001"]
    assert len(recompute_calls) == 1

    # 第 3 次：200 但帖子标题与正文未变 -> 跳过 parse_trade_post（跳过 LLM）且跳过 recompute_analytics
    r3 = collector.sync_rss_once(db_path=db_path, rss_url="https://rss.example.test/")
    assert r3["status"] == "ok"
    assert r3["added"] == 0
    assert r3["updated"] == 0
    assert r3["skipped_unchanged"] == 1
    assert r3["recomputed"] == 0
    assert parse_calls == ["70001"]
    assert len(recompute_calls) == 1

    # 第 4 次：200 且帖子内容变更 -> 重新解析并触发重算
    r4 = collector.sync_rss_once(db_path=db_path, rss_url="https://rss.example.test/")
    assert r4["status"] == "ok"
    assert r4["added"] == 0
    assert r4["updated"] == 1
    assert r4["recomputed"] == 1
    assert parse_calls == ["70001", "70001"]
    assert len(recompute_calls) == 2


def test_sync_rss_retries_transient_5xx_and_timeout(tmp_path, monkeypatch):
    db_path = tmp_path / "rss_retry.db"
    dispose_all_engines()
    init_db(db_path)

    monkeypatch.setattr(collector, "_RSS_RETRY_DELAYS", (0.0, 0.0))
    import socket as _socket
    from app import admin_store as _admin_store

    monkeypatch.setattr(
        _admin_store.socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [
            (_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))
        ],
    )
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise httpx.ConnectTimeout("simulated timeout", request=request)
        if attempts["count"] == 2:
            return httpx.Response(503, text="Service Unavailable", request=request)
        return httpx.Response(200, text=SAMPLE_RSS, request=request)

    transport = httpx.MockTransport(handler)
    orig_client = httpx.Client

    def mock_client(*args, **kwargs):
        kwargs["transport"] = transport
        return orig_client(*args, **kwargs)

    monkeypatch.setattr(collector.httpx, "Client", mock_client)

    res = collector.sync_rss_once(db_path=db_path, rss_url="https://rss.example.test/")
    assert res["status"] == "ok"
    assert res["added"] == 1
    assert attempts["count"] == 3


def test_sync_rss_error_branch_survives_db_failure(tmp_path, monkeypatch):
    db_path = tmp_path / "rss_err.db"
    dispose_all_engines()
    init_db(db_path)

    def boom_fetch(_url, _headers):
        raise RuntimeError("rss network down")

    def boom_conn(*_args, **_kwargs):
        raise RuntimeError("db also unavailable")

    monkeypatch.setattr(collector, "_fetch_rss_response", boom_fetch)
    monkeypatch.setattr(collector, "get_conn", boom_conn)
    monkeypatch.setattr(collector, "get_write_conn", boom_conn)

    # 即使异常分支写 sync_meta 再次失败，也不能向外二次抛异常
    result = collector.sync_rss_once(db_path=db_path, rss_url="https://rss.example.test/")
    assert result["status"] == "error"
    assert "rss network down" in result["error"]


def test_worker_iteration_survives_unexpected_exception_and_backoff(monkeypatch):
    monkeypatch.setattr(worker, "sync_rss_once", lambda: (_ for _ in ()).throw(RuntimeError("unexpected crash")))
    ok, res = worker.run_sync_iteration()
    assert ok is False
    assert res is None

    # 退避递增且不超过正常轮询间隔
    assert worker.compute_backoff_seconds(120, 0) == 120
    assert worker.compute_backoff_seconds(120, 1) == 10
    assert worker.compute_backoff_seconds(120, 2) == 20
    assert worker.compute_backoff_seconds(120, 3) == 40
    assert worker.compute_backoff_seconds(120, 10) == 120
    assert worker.compute_backoff_seconds(30, 5) == 30


def test_worker_heartbeat_write_and_healthcheck_cli(tmp_path, monkeypatch):
    import json as json_mod
    import os as os_mod
    import time as time_mod

    hb_file = tmp_path / "hb" / "worker.heartbeat"
    monkeypatch.setenv("WORKER_HEARTBEAT_FILE", str(hb_file))
    monkeypatch.setenv("SYNC_INTERVAL_SECONDS", "120")

    # 1. 心跳文件不存在 -> 返回非 0
    assert worker.main(["--healthcheck"]) == 1

    # 2. 原子写入结构化心跳（含 pid / status / ts）-> 返回 0，且目录内无残留 .tmp 文件
    written = worker.write_heartbeat(hb_file)
    assert written == hb_file
    assert hb_file.is_file()
    assert [p.name for p in hb_file.parent.iterdir()] == ["worker.heartbeat"]
    payload = json_mod.loads(hb_file.read_text(encoding="utf-8"))
    assert payload["pid"] == os_mod.getpid()
    assert payload["status"] == "ok"
    assert isinstance(payload["ts"], (int, float))
    assert worker.main(["--healthcheck"]) == 0

    # 3. 写入非 ok 状态 -> 返回 1
    worker.write_heartbeat(hb_file, status="starting")
    assert worker.main(["--healthcheck"]) == 1

    # 4. 写入过期心跳（默认阈值 max(120*3, 300)=360s，400s 前已过期）-> 返回 1
    stale_ts = time_mod.time() - 400
    worker.write_heartbeat(hb_file, now=stale_ts)
    assert worker.main(["--healthcheck"]) == 1

    # 5. 增大 SYNC_INTERVAL_SECONDS=200 -> 阈值 600s，400s 前仍在健康窗内，650s 前过期
    monkeypatch.setenv("SYNC_INTERVAL_SECONDS", "200")
    assert worker.main(["--healthcheck"]) == 0
    worker.write_heartbeat(hb_file, now=time_mod.time() - 650)
    assert worker.main(["--healthcheck"]) == 1

    # 6. 心跳内容损坏或为空 -> 返回 1
    hb_file.write_text("not-a-timestamp\n", encoding="utf-8")
    assert worker.main(["--healthcheck"]) == 1
    hb_file.write_text("", encoding="utf-8")
    assert worker.main(["--healthcheck"]) == 1


def test_worker_invalidate_old_heartbeat_before_init_db(tmp_path, monkeypatch):
    hb_file = tmp_path / "hb" / "worker.heartbeat"
    monkeypatch.setenv("WORKER_HEARTBEAT_FILE", str(hb_file))
    monkeypatch.setenv("SYNC_INTERVAL_SECONDS", "120")

    # 1. 先存在一条仍在有效窗内的新鲜旧心跳（模拟容器重启前残留）
    worker.write_heartbeat(hb_file)
    ok_before, _ = worker.check_heartbeat(hb_file)
    assert ok_before is True

    # 直接调用 invalidate_heartbeat 后应立即不健康
    worker.invalidate_heartbeat(hb_file)
    ok_after_inv, _ = worker.check_heartbeat(hb_file)
    assert ok_after_inv is False
    assert worker.main(["--healthcheck"]) == 1

    # 2. 端到端验证 worker.main() 启动进入 init_db() 之前即已失效旧心跳，避免卡在 init_db 时误报健康
    worker.write_heartbeat(hb_file)
    assert worker.check_heartbeat(hb_file)[0] is True

    observed_healthy_during_init: list[bool] = []

    def _failing_init_db(**_kwargs):
        healthy, _ = worker.check_heartbeat(hb_file)
        observed_healthy_during_init.append(healthy)
        worker._STOP = True
        raise RuntimeError("db still starting")

    monkeypatch.setattr(worker, "init_db", _failing_init_db)
    monkeypatch.setattr(worker, "_STOP", False)
    try:
        try:
            worker.main([])
        except RuntimeError as exc:
            assert "db still starting" in str(exc)
    finally:
        worker._STOP = False

    assert observed_healthy_during_init == [False]
    assert worker.check_heartbeat(hb_file)[0] is False


def test_metadata_only_update_and_304_force_recompute_and_etag_clear(tmp_path, monkeypatch):
    db_path = tmp_path / "rss_meta_update.db"
    init_db(db_path)

    parse_calls: list[str] = []
    recompute_calls: list[int] = []
    orig_parse = collector.parse_trade_post
    orig_recompute = collector.recompute_analytics

    def spy_parse(post, allow_llm=True):
        parse_calls.append(str(post["post_id"]))
        return orig_parse(post, allow_llm=False)

    def spy_recompute(conn, is_demo):
        recompute_calls.append(is_demo)
        return orig_recompute(conn, is_demo)

    monkeypatch.setattr(collector, "parse_trade_post", spy_parse)
    monkeypatch.setattr(collector, "recompute_analytics", spy_recompute)

    rss_meta_changed = SAMPLE_RSS.replace("rss_seller_1", "rss_seller_renamed").replace(
        "https://www.nodeseek.com/post-70001-1",
        "https://www.nodeseek.com/post-70001-2",
    )
    rss_pub_changed = rss_meta_changed.replace("Fri, 04 Dec 2026 10:00:00 GMT", "Fri, 04 Dec 2026 12:00:00 GMT")

    responses = [
        # 1. 初次 200 带 ETag
        httpx.Response(
            200,
            text=SAMPLE_RSS,
            headers={"ETag": '"etag-meta-1"'},
            request=httpx.Request("GET", "https://rss.example.test/"),
        ),
        # 2. 304 + force_recompute=True 仍必须重算并清缓存
        httpx.Response(
            304,
            request=httpx.Request("GET", "https://rss.example.test/"),
        ),
        # 3. 200 无 ETag/Last-Modified 且仅 creator / link 变化 -> 清空旧 ETag，不重解析，更新元数据并重算
        httpx.Response(
            200,
            text=rss_meta_changed,
            headers={},
            request=httpx.Request("GET", "https://rss.example.test/"),
        ),
        # 4. 200 pub_date 变化 -> 触发重解析与重算
        httpx.Response(
            200,
            text=rss_pub_changed,
            headers={"ETag": '"etag-meta-2"'},
            request=httpx.Request("GET", "https://rss.example.test/"),
        ),
    ]
    monkeypatch.setattr(collector, "_fetch_rss_response", lambda _url, _hdrs: responses.pop(0))

    r1 = collector.sync_rss_once(db_path=db_path, rss_url="https://rss.example.test/")
    assert r1["status"] == "ok" and r1["added"] == 1
    assert parse_calls == ["70001"]
    assert len(recompute_calls) == 1

    # 304 + force_recompute=True
    api_cache.get_or_set("marker", 60, lambda: "cached")
    assert len(api_cache) == 1
    r2 = collector.sync_rss_once(db_path=db_path, rss_url="https://rss.example.test/", force_recompute=True)
    assert r2["status"] == "ok"
    assert r2["not_modified"] is True
    assert r2["recomputed"] == 1
    assert len(recompute_calls) == 2
    assert len(api_cache) == 0

    # 仅 creator/link 变更，且 200 无 ETag -> 跳过 parse_trade_post，元数据落库，旧 ETag 被清除
    r3 = collector.sync_rss_once(db_path=db_path, rss_url="https://rss.example.test/")
    assert r3["status"] == "ok"
    assert r3["updated"] == 1
    assert r3["metadata_updated"] == 1
    assert r3["recomputed"] == 1
    assert parse_calls == ["70001"]  # 未重复调用解析
    assert len(recompute_calls) == 3

    with get_conn(db_path) as conn:
        rp = conn.execute(select(raw_posts).where(raw_posts.c.post_id == "70001")).mappings().first()
        tr = conn.execute(select(trade_records).where(trade_records.c.post_id == "70001")).mappings().first()
        st = conn.execute(select(http_fetch_state)).mappings().first()
        assert rp["creator"] == "rss_seller_renamed"
        assert rp["link"] == "https://www.nodeseek.com/post-70001-2"
        assert tr["creator"] == "rss_seller_renamed"
        # 200 未携带 ETag/Last-Modified 时清空验证头但保留水位记录行
        assert st is not None
        assert st["etag"] is None
        assert st["last_modified"] is None
        assert st["updated_at"]

    # pub_date 变更触发重新解析
    r4 = collector.sync_rss_once(db_path=db_path, rss_url="https://rss.example.test/")
    assert r4["status"] == "ok"
    assert r4["updated"] == 1
    assert r4["metadata_updated"] == 0
    assert parse_calls == ["70001", "70001"]


def test_reparse_existing_posts_and_write_lock_blocks_clear_demo_until_commit(tmp_path):
    db_path = tmp_path / "reparse_lock.db"
    init_db(db_path)

    # 1. 验证 reparse_existing_posts 能对历史 raw_posts 重跑规则
    with get_conn(db_path) as conn:
        conn.execute(
            raw_posts.insert().values(
                post_id="hist-1",
                title="【出】DMIT LAX.EB.WEE 溢价130出 原油",
                description="历史帖子测试",
                category="trade",
                creator="hist_user",
                link="https://www.nodeseek.com/post-hist-1-1",
                pub_date="2026-04-01T10:00:00+00:00",
                fetched_at="2026-04-01T10:00:00+00:00",
                is_demo=0,
            )
        )

    reparsed = collector.reparse_existing_posts(db_path=db_path, is_demo=0, allow_llm=False)
    assert reparsed["total"] == 1
    assert reparsed["parsed_trades"] == 1
    assert reparsed["parser_version"]
    with get_conn(db_path) as conn:
        tr = conn.execute(select(trade_records).where(trade_records.c.post_id == "hist-1")).mappings().first()
        assert tr is not None
        assert tr["sku_key"] == "dmit:lax-eb-wee"

    # 2. 验证 clear_demo_data 与 demo 写域共享同一把写锁，且锁一直持有到 COMMIT 完成
    seed.load_demo_data(db_path=db_path)
    lock_acquired = threading.Event()
    clear_finished = threading.Event()
    events: list[str] = []

    def hold_demo_write_lock():
        with get_write_conn(db_path=db_path, lock_id=analytics_lock_id(1)) as _conn:
            events.append("holder_acquired")
            lock_acquired.set()
            time.sleep(0.12)
            events.append("holder_releasing")

    def run_clear():
        assert lock_acquired.wait(timeout=2.0)
        seed.clear_demo_data(db_path=db_path)
        events.append("clear_done")
        clear_finished.set()

    t1 = threading.Thread(target=hold_demo_write_lock)
    t2 = threading.Thread(target=run_clear)
    t1.start()
    t2.start()
    assert clear_finished.wait(timeout=5.0)
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)

    assert events == ["holder_acquired", "holder_releasing", "clear_done"]


def test_in_tx_fallback_never_invokes_llm(tmp_path, monkeypatch):
    db_path = tmp_path / "no_in_tx_llm.db"
    init_db(db_path)

    observed_allow_llm: list[bool] = []
    orig_parse = collector.parse_trade_post

    def spy_parse(post, allow_llm=True):
        observed_allow_llm.append(allow_llm)
        return orig_parse(post, allow_llm=False)

    monkeypatch.setattr(collector, "parse_trade_post", spy_parse)

    with get_write_conn(db_path=db_path, lock_id=analytics_lock_id(0)) as conn:
        # preparsed_records 不含该 post_id 且 allow_in_tx_llm=False -> 必须强制 allow_llm=False
        collector.upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "tx-1",
                    "creator": "u1",
                    "category": "trade",
                    "pub_date": "2026-04-01T10:00:00+00:00",
                    "title": "【出】DMIT 神秘款 私聊询价",
                    "description": "大妈老款",
                    "link": "https://www.nodeseek.com/post-tx-1-1",
                }
            ],
            is_demo=0,
            allow_llm=True,
            preparsed_records={},
            allow_in_tx_llm=False,
        )

    assert observed_allow_llm == [False]


def test_stale_200_304_and_error_never_overwrite_newer_watermark(tmp_path, monkeypatch):
    db_path = tmp_path / "stale_watermark.db"
    init_db(db_path)

    rss_newer = SAMPLE_RSS.replace("溢价120出", "溢价260出").replace("溢价120元出", "溢价260元出")
    rss_older = SAMPLE_RSS.replace("溢价120出", "溢价90出").replace("溢价120元出", "溢价90元出")

    t1 = "2026-12-04T10:00:00+00:00"
    t2 = "2026-12-04T10:02:00+00:00"
    t3 = "2026-12-04T10:04:00+00:00"
    url = "https://rss.example.test/"

    # 1. T2 新 200（无 ETag）先写入最新标题
    monkeypatch.setattr(collector, "_now_iso", lambda: t2)
    monkeypatch.setattr(
        collector,
        "_fetch_rss_response",
        lambda _u, _h: httpx.Response(200, text=rss_newer, headers={}, request=httpx.Request("GET", url)),
    )
    r_new1 = collector.sync_rss_once(db_path=db_path, rss_url=url)
    assert r_new1["status"] == "ok" and r_new1["added"] == 1

    # 2. T3 新 200（无 ETag、内容未变）推进单调水位至 T3
    monkeypatch.setattr(collector, "_now_iso", lambda: t3)
    monkeypatch.setattr(
        collector,
        "_fetch_rss_response",
        lambda _u, _h: httpx.Response(200, text=rss_newer, headers={}, request=httpx.Request("GET", url)),
    )
    r_new2 = collector.sync_rss_once(db_path=db_path, rss_url=url)
    assert r_new2["status"] == "ok" and r_new2["skipped_unchanged"] == 1

    # 3. 较早 T1 发起的旧 200（带旧标题和旧 ETag）晚到 -> 不得覆写数据、恢复旧 ETag 或倒退 last_sync_at
    monkeypatch.setattr(collector, "_now_iso", lambda: t1)
    monkeypatch.setattr(
        collector,
        "_fetch_rss_response",
        lambda _u, _h: httpx.Response(
            200,
            text=rss_older,
            headers={"ETag": '"stale-etag-t1"', "Last-Modified": "Fri, 04 Dec 2026 09:00:00 GMT"},
            request=httpx.Request("GET", url),
        ),
    )
    r_stale_200 = collector.sync_rss_once(db_path=db_path, rss_url=url)
    assert r_stale_200["status"] == "ok"
    assert r_stale_200["stale_skipped"] is True

    # 4. T1 发起的旧 304 与旧异常晚到 -> 同样不得覆盖状态或倒退水位
    monkeypatch.setattr(
        collector,
        "_fetch_rss_response",
        lambda _u, _h: httpx.Response(
            304,
            headers={"ETag": '"stale-etag-304"'},
            request=httpx.Request("GET", url),
        ),
    )
    r_stale_304 = collector.sync_rss_once(db_path=db_path, rss_url=url)
    assert r_stale_304["status"] == "ok"
    assert r_stale_304["stale_skipped"] is True

    monkeypatch.setattr(
        collector,
        "_fetch_rss_response",
        lambda _u, _h: (_ for _ in ()).throw(RuntimeError("stale network timeout")),
    )
    r_stale_err = collector.sync_rss_once(db_path=db_path, rss_url=url)
    assert r_stale_err["status"] == "error"

    with get_conn(db_path) as conn:
        rp = conn.execute(select(raw_posts).where(raw_posts.c.post_id == "70001")).mappings().first()
        st = conn.execute(select(http_fetch_state).where(http_fetch_state.c.url == url)).mappings().first()
        sm = conn.execute(select(sync_meta).where(sync_meta.c.id == 1)).mappings().first()
        assert "溢价260出" in rp["title"]
        assert st["etag"] is None
        assert st["last_modified"] is None
        assert st["updated_at"] == t3
        assert sm["status"] == "ok"
        assert sm["last_sync_at"] == t3
        assert sm["error_message"] == ""


def test_reparse_existing_posts_skips_deleted_posts_on_concurrent_clear(tmp_path, monkeypatch):
    db_path = tmp_path / "reparse_concurrent_clear.db"
    init_db(db_path)
    seed.load_demo_data(db_path=db_path)

    orig_parse = collector.parse_trade_post
    cleared_once = {"done": False}

    def hook_parse(post, allow_llm=False):
        rec = orig_parse(post, allow_llm=allow_llm)
        if not cleared_once["done"]:
            cleared_once["done"] = True
            # 模拟事务外解析期间并发清空演示库
            seed.clear_demo_data(db_path=db_path)
        return rec

    monkeypatch.setattr(collector, "parse_trade_post", hook_parse)

    res = collector.reparse_existing_posts(db_path=db_path, is_demo=1, allow_llm=False)
    assert res["total"] > 0
    assert res["applied"] == 0
    assert res["skipped_stale"] == res["total"]

    with get_conn(db_path) as conn:
        raw_cnt = len(conn.execute(select(raw_posts).where(raw_posts.c.is_demo == 1)).all())
        tr_cnt = len(conn.execute(select(trade_records).where(trade_records.c.is_demo == 1)).all())
        assert raw_cnt == 0
        assert tr_cnt == 0


def test_html_200_page_rejected_and_preserves_existing_etag(tmp_path, monkeypatch):
    db_path = tmp_path / "html_200_guard.db"
    init_db(db_path)
    url = "https://rss.example.test/"

    html_error_page = """<!doctype html>
<html>
  <head><title>502 Bad Gateway</title></head>
  <body><h1>Service Temporarily Unavailable</h1></body>
</html>
"""
    responses = [
        httpx.Response(
            200,
            text=SAMPLE_RSS,
            headers={"ETag": '"valid-etag-1"', "Last-Modified": "Fri, 04 Dec 2026 10:00:00 GMT"},
            request=httpx.Request("GET", url),
        ),
        httpx.Response(
            200,
            text=html_error_page,
            headers={},
            request=httpx.Request("GET", url),
        ),
    ]
    monkeypatch.setattr(collector, "_fetch_rss_response", lambda _u, _h: responses.pop(0))

    r1 = collector.sync_rss_once(db_path=db_path, rss_url=url)
    assert r1["status"] == "ok" and r1["added"] == 1

    # 200 普通 HTML 页面必须被判失败，绝不清空或覆盖既有 ETag/Last-Modified
    r2 = collector.sync_rss_once(db_path=db_path, rss_url=url)
    assert r2["status"] == "error"

    with get_conn(db_path) as conn:
        st = conn.execute(select(http_fetch_state).where(http_fetch_state.c.url == url)).mappings().first()
        assert st is not None
        assert st["etag"] == '"valid-etag-1"'
        assert st["last_modified"] == "Fri, 04 Dec 2026 10:00:00 GMT"


def test_concurrent_304_with_stale_baseline_discarded_and_preserves_v2(tmp_path, monkeypatch):
    db_path = tmp_path / "concurrent_304.db"
    init_db(db_path)
    url = "https://rss.example.test/"

    t1 = "2026-12-04T10:00:00+00:00"
    t2 = "2026-12-04T10:02:00+00:00"
    t3 = "2026-12-04T10:03:00+00:00"
    rss_v2 = SAMPLE_RSS.replace("溢价120出", "溢价280出").replace("溢价120元出", "溢价280元出")

    # 1. T1 先落库 v1（etag-v1, lm-v1）
    monkeypatch.setattr(collector, "_now_iso", lambda: t1)
    monkeypatch.setattr(
        collector,
        "_fetch_rss_response",
        lambda _u, _h: httpx.Response(
            200,
            text=SAMPLE_RSS,
            headers={"ETag": '"etag-v1"', "Last-Modified": "Fri, 04 Dec 2026 10:00:00 GMT"},
            request=httpx.Request("GET", url),
        ),
    )
    r1 = collector.sync_rss_once(db_path=db_path, rss_url=url)
    assert r1["status"] == "ok" and r1["added"] == 1

    # 2. 请求 B 在 T3（比请求 A 的 T2 更晚）读取旧基线 v1 后发出条件请求；
    #    在 B 等待 HTTP 响应期间，请求 A（T2）率先写库 v2（新标题 + etag-v2 + lm-v2）
    def fake_fetch_for_b(_u, hdrs):
        assert hdrs.get("If-None-Match") == '"etag-v1"'
        # 模拟并发请求 A 在 T2 提前完成并写入 v2
        monkeypatch.setattr(collector, "_now_iso", lambda: t2)
        monkeypatch.setattr(
            collector,
            "_fetch_rss_response",
            lambda _u2, _h2: httpx.Response(
                200,
                text=rss_v2,
                headers={"ETag": '"etag-v2"', "Last-Modified": "Fri, 04 Dec 2026 10:02:00 GMT"},
                request=httpx.Request("GET", url),
            ),
        )
        r_a = collector.sync_rss_once(db_path=db_path, rss_url=url)
        assert r_a["status"] == "ok" and r_a["updated"] == 1
        # B 最终收到基于 v1 的 304
        return httpx.Response(
            304,
            headers={"ETag": '"etag-v1"', "Last-Modified": "Fri, 04 Dec 2026 10:00:00 GMT"},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(collector, "_now_iso", lambda: t3)
    monkeypatch.setattr(collector, "_fetch_rss_response", fake_fetch_for_b)
    r_b = collector.sync_rss_once(db_path=db_path, rss_url=url)
    assert r_b["status"] == "ok"
    assert r_b["not_modified"] is True
    assert r_b["stale_skipped"] is True

    # 验证 v2 内容、v2 验证头与 T2 同步时间均完好保留，未被 B 的 304 恢复为 v1
    with get_conn(db_path) as conn:
        rp = conn.execute(select(raw_posts).where(raw_posts.c.post_id == "70001")).mappings().first()
        st = conn.execute(select(http_fetch_state).where(http_fetch_state.c.url == url)).mappings().first()
        sm = conn.execute(select(sync_meta).where(sync_meta.c.id == 1)).mappings().first()
        assert "溢价280出" in rp["title"]
        assert st["etag"] == '"etag-v2"'
        assert st["last_modified"] == "Fri, 04 Dec 2026 10:02:00 GMT"
        assert st["updated_at"] == t2
        assert sm["last_sync_at"] == t2


def test_reparse_existing_posts_skips_modified_content_and_keeps_new_creator(tmp_path, monkeypatch):
    db_path = tmp_path / "reparse_partial_stale.db"
    init_db(db_path)

    with get_conn(db_path) as conn:
        collector.upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "p-mod",
                    "creator": "author_a",
                    "category": "trade",
                    "pub_date": "2026-04-01T10:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 溢价100出",
                    "description": "旧正文",
                    "link": "https://www.nodeseek.com/post-p-mod-1",
                },
                {
                    "post_id": "p-creator",
                    "creator": "author_old",
                    "category": "trade",
                    "pub_date": "2026-04-01T11:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 溢价140出",
                    "description": "正文不变",
                    "link": "https://www.nodeseek.com/post-p-creator-1",
                },
            ],
            is_demo=0,
            allow_llm=False,
        )

    orig_parse = collector.parse_trade_post
    mutated = {"done": False}

    def hook_parse(post, allow_llm=False):
        rec = orig_parse(post, allow_llm=allow_llm)
        if not mutated["done"]:
            mutated["done"] = True
            # 模拟锁外解析期间：p-mod 解析字段被并发同步修改；p-creator 仅修改了 creator 元数据
            with get_conn(db_path) as c:
                collector.upsert_posts_and_analyze(
                    c,
                    [
                        {
                            "post_id": "p-mod",
                            "creator": "author_a",
                            "category": "trade",
                            "pub_date": "2026-04-01T10:00:00+00:00",
                            "title": "【出】DMIT LAX.EB.WEE 溢价320出",
                            "description": "新正文",
                            "link": "https://www.nodeseek.com/post-p-mod-1",
                        },
                        {
                            "post_id": "p-creator",
                            "creator": "author_renamed",
                            "category": "trade",
                            "pub_date": "2026-04-01T11:00:00+00:00",
                            "title": "【出】DMIT LAX.EB.WEE 溢价140出",
                            "description": "正文不变",
                            "link": "https://www.nodeseek.com/post-p-creator-1",
                        },
                    ],
                    is_demo=0,
                    allow_llm=False,
                )
        return rec

    monkeypatch.setattr(collector, "parse_trade_post", hook_parse)

    res = collector.reparse_existing_posts(db_path=db_path, is_demo=0, allow_llm=False)
    assert res["total"] == 2
    assert res["skipped_stale"] == 1
    assert res["applied"] == 1

    with get_conn(db_path) as conn:
        tr_mod = conn.execute(select(trade_records).where(trade_records.c.post_id == "p-mod")).mappings().first()
        tr_cre = conn.execute(select(trade_records).where(trade_records.c.post_id == "p-creator")).mappings().first()
        # p-mod 的并发新解析结果（320）未被旧快照（100）覆盖
        assert tr_mod["net_premium_cny"] == 320.0
        # p-creator 仅 creator 变更，重解析写回时保留了新作者 author_renamed
        assert tr_cre["creator"] == "author_renamed"


def test_targeted_reparse_filters_and_trade_status_schema_migration(tmp_path):
    from sqlalchemy import inspect as sa_inspect, text

    from app.db import get_engine

    # 1. 验证旧表缺少 trade_status 列时，init_db 平滑迁移自动补齐默认 'active'
    legacy_db = tmp_path / "legacy_trade_status.db"
    dispose_all_engines()
    eng = get_engine(legacy_db)
    with eng.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE trade_records (
                    post_id VARCHAR(120) PRIMARY KEY,
                    creator VARCHAR(128) NOT NULL,
                    direction VARCHAR(16) NOT NULL DEFAULT 'unknown',
                    asset_type VARCHAR(16) NOT NULL DEFAULT 'unknown',
                    vendor VARCHAR(64) NOT NULL DEFAULT 'Unknown',
                    sku_key VARCHAR(128) NOT NULL DEFAULT 'unknown',
                    sku_label VARCHAR(160) NOT NULL DEFAULT '未知机型',
                    region VARCHAR(32) NOT NULL DEFAULT '',
                    price_mode VARCHAR(24) NOT NULL DEFAULT 'unknown',
                    ask_price_cny FLOAT,
                    renew_price FLOAT,
                    renew_currency VARCHAR(16),
                    billing_cycle VARCHAR(24),
                    expire_date VARCHAR(32),
                    residual_value_cny FLOAT,
                    net_premium_cny FLOAT,
                    transfer_type VARCHAR(64) NOT NULL DEFAULT '',
                    parse_source VARCHAR(16) NOT NULL DEFAULT 'rules',
                    confidence FLOAT NOT NULL DEFAULT 0.0,
                    pub_date VARCHAR(64) NOT NULL,
                    is_demo INTEGER NOT NULL DEFAULT 0
                )
                """
            )
        )
        conn.execute(
            text(
                "INSERT INTO trade_records (post_id, creator, pub_date) VALUES ('old1', 'legacy_u', '2026-01-01T00:00:00Z')"
            )
        )

    init_db(legacy_db)
    cols = {c["name"] for c in sa_inspect(get_engine(legacy_db)).get_columns("trade_records")}
    assert "trade_status" in cols
    with get_conn(legacy_db) as conn:
        st = conn.execute(select(trade_records.c.trade_status).where(trade_records.c.post_id == "old1")).scalar_one()
        assert st == "active"

    # 2. 定向重解析筛选（scope / days / vendor / limit 与全量兼容）
    db_path = tmp_path / "targeted_reparse.db"
    dispose_all_engines()
    init_db(db_path)

    with get_conn(db_path) as conn:
        collector.upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "tr1",
                    "creator": "u1",
                    "category": "trade",
                    "pub_date": "2026-06-10T10:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 溢价100出",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-tr1-1",
                },
                {
                    "post_id": "tr2",
                    "creator": "u2",
                    "category": "trade",
                    "pub_date": "2026-06-09T10:00:00+00:00",
                    "title": "【出】DMIT 未收录测试款 私聊",
                    "description": "大妈老款",
                    "link": "https://www.nodeseek.com/post-tr2-1",
                },
                {
                    "post_id": "tr3",
                    "creator": "u3",
                    "category": "trade",
                    "pub_date": "2026-06-08T10:00:00+00:00",
                    "title": "【出】某小厂神秘机 60元出 VPS小鸡",
                    "description": "三网小鸡",
                    "link": "https://www.nodeseek.com/post-tr3-1",
                },
                {
                    "post_id": "tr4",
                    "creator": "u4",
                    "category": "trade",
                    "pub_date": "2026-03-01T10:00:00+00:00",
                    "title": "【出】搬瓦工 老款未知机 50元出",
                    "description": "瓦工旧款",
                    "link": "https://www.nodeseek.com/post-tr4-1",
                },
            ],
            is_demo=0,
            allow_llm=False,
        )

    # 全量重解析保持原有 4 条全扫语义
    r_all = collector.reparse_existing_posts(db_path=db_path, is_demo=0, allow_llm=False)
    assert r_all["total"] == 4
    assert r_all["applied"] == 4

    # scope=general 命中 tr2 + tr4
    r_gen = collector.reparse_existing_posts(db_path=db_path, is_demo=0, scope="general")
    assert r_gen["total"] == 2

    # scope=general + days=30 排除 100 天前的 tr4，仅命中 tr2
    r_gen_30 = collector.reparse_existing_posts(db_path=db_path, is_demo=0, scope="general", days=30)
    assert r_gen_30["total"] == 1

    # scope=unknown 命中 tr3
    r_unk = collector.reparse_existing_posts(db_path=db_path, is_demo=0, scope="unknown")
    assert r_unk["total"] == 1

    # scope=missing_price 命中 tr2
    r_mp = collector.reparse_existing_posts(db_path=db_path, is_demo=0, scope="missing_price")
    assert r_mp["total"] == 1

    # vendor=DMIT 命中 tr1 + tr2；limit=1 截取 1 条
    r_v = collector.reparse_existing_posts(db_path=db_path, is_demo=0, vendor="dmit")
    assert r_v["total"] == 2
    r_v_lim = collector.reparse_existing_posts(db_path=db_path, is_demo=0, vendor="DMIT", limit=1)
    assert r_v_lim["total"] == 1


def test_legacy_db_upgrade_backfills_trade_status_and_cleans_stale_alerts(tmp_path, monkeypatch):
    import sqlite3

    from app import notifier, parser as parser_mod
    from app.db import MIGRATION_TRADE_STATUS_BACKFILLED_KEY, alerts, app_settings, dispose_all_engines

    db_path = tmp_path / "legacy_upgrade_trade_status.db"
    dispose_all_engines()

    # 用原生 sqlite3 构造一份缺少 trade_status 列的旧版数据库（含已出旧帖与其残留低价预警）
    raw_conn = sqlite3.connect(str(db_path))
    try:
        raw_conn.executescript(
            """
            CREATE TABLE raw_posts (
                post_id VARCHAR(120) PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                category VARCHAR(64) NOT NULL DEFAULT 'unknown',
                creator VARCHAR(128) NOT NULL DEFAULT 'unknown',
                link TEXT NOT NULL DEFAULT '',
                pub_date VARCHAR(64) NOT NULL,
                fetched_at VARCHAR(64) NOT NULL,
                is_demo INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE trade_records (
                post_id VARCHAR(120) PRIMARY KEY,
                creator VARCHAR(128) NOT NULL,
                direction VARCHAR(16) NOT NULL,
                asset_type VARCHAR(16) NOT NULL,
                vendor VARCHAR(64) NOT NULL,
                sku_key VARCHAR(128) NOT NULL,
                sku_label VARCHAR(160) NOT NULL,
                region VARCHAR(64),
                price_mode VARCHAR(32) NOT NULL,
                ask_price_cny FLOAT,
                renew_price FLOAT,
                renew_currency VARCHAR(16),
                billing_cycle VARCHAR(16),
                expire_date VARCHAR(32),
                residual_value_cny FLOAT,
                net_premium_cny FLOAT,
                transfer_type VARCHAR(32),
                confidence FLOAT NOT NULL DEFAULT 0.5,
                parse_source VARCHAR(16) NOT NULL DEFAULT 'rules',
                pub_date VARCHAR(64) NOT NULL,
                is_demo INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                alert_key VARCHAR(160) NOT NULL UNIQUE,
                alert_type VARCHAR(32) NOT NULL,
                severity VARCHAR(16) NOT NULL,
                creator VARCHAR(128),
                sku_key VARCHAR(128),
                post_id VARCHAR(120),
                title TEXT NOT NULL,
                summary TEXT NOT NULL,
                detail_json TEXT NOT NULL,
                is_read INTEGER NOT NULL DEFAULT 0,
                created_at VARCHAR(64) NOT NULL,
                is_demo INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        rows_raw = [
            ("leg_1", "【出】DMIT LAX.EB.WEE 溢价130出", "", "trade", "u1", "https://www.nodeseek.com/post-leg_1-1", "2026-06-01T10:00:00+00:00", "2026-06-01T10:00:00+00:00", 0),
            ("leg_2", "【出】DMIT LAX.EB.WEE 溢价140出", "", "trade", "u2", "https://www.nodeseek.com/post-leg_2-1", "2026-06-02T10:00:00+00:00", "2026-06-02T10:00:00+00:00", 0),
            ("leg_3", "【出】DMIT LAX.EB.WEE 溢价150出", "", "trade", "u3", "https://www.nodeseek.com/post-leg_3-1", "2026-06-03T10:00:00+00:00", "2026-06-03T10:00:00+00:00", 0),
            ("leg_closed", "【已出】DMIT LAX.EB.WEE 溢价20", "已出封帖", "trade", "u4", "https://www.nodeseek.com/post-leg_closed-1", "2026-06-04T10:00:00+00:00", "2026-06-04T10:00:00+00:00", 0),
            ("leg_multi_all_closed", "【已出】DMIT LAX.EB.WEE 两台均已出", "第一台已出，第二台也已出", "trade", "u5", "https://www.nodeseek.com/post-leg_multi_all_closed-1", "2026-06-05T10:00:00+00:00", "2026-06-05T10:00:00+00:00", 0),
        ]
        raw_conn.executemany(
            "INSERT INTO raw_posts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows_raw,
        )
        rows_tr = [
            ("leg_1", "u1", "sell", "vps", "DMIT", "dmit:lax-eb-wee", "DMIT LAX.EB.WEE", "LAX", "premium", None, None, None, None, None, None, 130.0, None, 0.9, "rules", "2026-06-01T10:00:00+00:00", 0),
            ("leg_2", "u2", "sell", "vps", "DMIT", "dmit:lax-eb-wee", "DMIT LAX.EB.WEE", "LAX", "premium", None, None, None, None, None, None, 140.0, None, 0.9, "rules", "2026-06-02T10:00:00+00:00", 0),
            ("leg_3", "u3", "sell", "vps", "DMIT", "dmit:lax-eb-wee", "DMIT LAX.EB.WEE", "LAX", "premium", None, None, None, None, None, None, 150.0, None, 0.9, "rules", "2026-06-03T10:00:00+00:00", 0),
            ("leg_closed", "u4", "sell", "vps", "DMIT", "dmit:lax-eb-wee", "DMIT LAX.EB.WEE", "LAX", "premium", None, None, None, None, None, None, 20.0, None, 0.9, "rules", "2026-06-04T10:00:00+00:00", 0),
            ("leg_multi_all_closed", "u5", "sell", "vps", "DMIT", "dmit:lax-eb-wee", "DMIT LAX.EB.WEE", "LAX", "premium", None, None, None, None, None, None, 30.0, None, 0.9, "rules", "2026-06-05T10:00:00+00:00", 0),
        ]
        raw_conn.executemany(
            "INSERT INTO trade_records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows_tr,
        )
        raw_conn.execute(
            "INSERT INTO alerts (alert_key, alert_type, severity, creator, sku_key, post_id, title, summary, detail_json, is_read, created_at, is_demo) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "bargain_drop:0:leg_closed",
                "bargain_drop",
                "high",
                "u4",
                "dmit:lax-eb-wee",
                "leg_closed",
                "残留低价预警",
                "旧库升级前残留",
                "{}",
                0,
                "2026-06-04T10:00:00+00:00",
                0,
            ),
        )
        raw_conn.commit()
    finally:
        raw_conn.close()

    notify_calls: list[int] = []
    llm_calls: list[int] = []
    monkeypatch.setattr(notifier, "dispatch_notifications", lambda *a, **kw: notify_calls.append(1))
    monkeypatch.setattr(parser_mod, "_refine_with_llm", lambda *a, **kw: llm_calls.append(1))

    # 升级 init_db：应自动新增 trade_status 列、纯规则回填 leg_closed=closed、重算清理旧预警，且 0 通知 0 LLM
    init_db(db_path)
    assert len(notify_calls) == 0
    assert len(llm_calls) == 0

    with get_conn(db_path) as conn:
        trs = {
            r["post_id"]: r["trade_status"]
            for r in conn.execute(select(trade_records.c.post_id, trade_records.c.trade_status)).mappings().all()
        }
        assert trs["leg_closed"] == "closed"
        assert trs["leg_multi_all_closed"] == "closed"
        assert trs["leg_1"] == "active"
        assert trs["leg_2"] == "active"
        assert trs["leg_3"] == "active"

        stale_alert = conn.execute(
            select(alerts).where(alerts.c.alert_key == "bargain_drop:0:leg_closed")
        ).first()
        assert stale_alert is None

        marker = conn.execute(
            select(app_settings.c.value_json).where(app_settings.c.key == MIGRATION_TRADE_STATUS_BACKFILLED_KEY)
        ).scalar_one_or_none()
        assert marker is not None

    # 二次调用 init_db 幂等且不重复触发任何副作用
    init_db(db_path)
    assert len(notify_calls) == 0
    assert len(llm_calls) == 0


def test_reparse_scope_unknown_matches_quality_report_for_unregistered_and_unparsed_posts(tmp_path):
    from app.analyzer import get_parser_quality_report

    db_path = tmp_path / "scope_unknown_aligned.db"
    init_db(db_path)

    ts = "2026-06-10T10:00:00+00:00"
    with get_conn(db_path) as conn:
        # 1. 合法注册具体 SKU（不应被 scope=unknown 选中）
        # 2. general 兜底（不应被 scope=unknown 选中）
        # 3. 字面 unknown（应命中）
        # 4. 遗留未注册具体 SKU dmit:unregistered-legacy（应同时命中看板 issue=unknown 与重解析 scope=unknown，且重解析后修复为 dmit:lax-eb-wee）
        # 5. 遗留大写兜底 dmit:GENERAL（SQLite LIKE 大小写不敏感不得将其误排除，看板与 scope=unknown 均应覆盖并修复）
        # 6. 尚未解析的 trade 帖（无 trade_records，应被 scope=unknown 选中并补解析）
        raw_rows = [
            ("u_concrete", "【出】DMIT LAX.EB.WEE 溢价120出", "", "trade", "a1", "https://www.nodeseek.com/post-1-1", ts, ts, 0),
            ("u_general", "【出】DMIT 未收录款 私聊", "", "trade", "a2", "https://www.nodeseek.com/post-2-1", ts, ts, 0),
            ("u_literal", "【出】某未知小厂机 80元出 VPS小鸡", "", "trade", "a3", "https://www.nodeseek.com/post-3-1", ts, ts, 0),
            ("u_legacy_unreg", "【出】DMIT LAX.EB.WEE 溢价110出 原油", "", "trade", "a4", "https://www.nodeseek.com/post-4-1", ts, ts, 0),
            ("u_upper_general", "【出】DMIT LAX.EB.WEE 溢价115出 原油", "", "trade", "a5", "https://www.nodeseek.com/post-5-1", ts, ts, 0),
            ("u_unparsed", "【出】DMIT LAX.EB.WEE 溢价130出", "", "trade", "a6", "https://www.nodeseek.com/post-6-1", ts, ts, 0),
        ]
        for pid, title, desc, cat, creator, link, pub, fetched, demo in raw_rows:
            conn.execute(
                raw_posts.insert().values(
                    post_id=pid,
                    title=title,
                    description=desc,
                    category=cat,
                    creator=creator,
                    link=link,
                    pub_date=pub,
                    fetched_at=fetched,
                    is_demo=demo,
                )
            )

        tr_rows = [
            ("u_concrete", "a1", "sell", "active", "vps", "DMIT", "dmit:lax-eb-wee", "DMIT LAX.EB.WEE", "LAX", "premium", 120.0),
            ("u_general", "a2", "sell", "active", "vps", "DMIT", "dmit:general", "DMIT 通用机型", "", "unknown", None),
            ("u_literal", "a3", "sell", "active", "vps", "Unknown", "unknown", "未知机型", "", "total", None),
            ("u_legacy_unreg", "a4", "sell", "active", "vps", "DMIT", "dmit:unregistered-legacy", "DMIT Legacy", "LAX", "premium", 110.0),
            ("u_upper_general", "a5", "sell", "active", "vps", "DMIT", "dmit:GENERAL", "DMIT Upper", "", "premium", 115.0),
        ]
        for pid, creator, direction, st, asset, vendor, sk, sl, reg, pmode, prem in tr_rows:
            conn.execute(
                trade_records.insert().values(
                    post_id=pid,
                    creator=creator,
                    direction=direction,
                    trade_status=st,
                    asset_type=asset,
                    vendor=vendor,
                    sku_key=sk,
                    sku_label=sl,
                    region=reg,
                    price_mode=pmode,
                    net_premium_cny=prem,
                    confidence=0.9,
                    parse_source="rules",
                    pub_date=ts,
                    is_demo=0,
                )
            )

        rep = get_parser_quality_report(days=30, is_demo=0, issue="unknown", limit=20, conn=conn)
        assert {s["post_id"] for s in rep["samples"]} == {"u_literal", "u_legacy_unreg", "u_upper_general"}

    # 执行 scope="unknown" 定向重解析：必须选中 u_literal + u_legacy_unreg + u_upper_general + u_unparsed 共 4 条
    res = collector.reparse_existing_posts(db_path=db_path, is_demo=0, scope="unknown", allow_llm=False)
    assert res["total"] == 4
    assert res["applied"] == 4

    with get_conn(db_path) as conn:
        fixed_legacy = conn.execute(
            select(trade_records.c.sku_key).where(trade_records.c.post_id == "u_legacy_unreg")
        ).scalar_one()
        fixed_upper = conn.execute(
            select(trade_records.c.sku_key).where(trade_records.c.post_id == "u_upper_general")
        ).scalar_one()
        fixed_unparsed = conn.execute(
            select(trade_records.c.sku_key).where(trade_records.c.post_id == "u_unparsed")
        ).scalar_one()
        assert fixed_legacy == "dmit:lax-eb-wee"
        assert fixed_upper == "dmit:lax-eb-wee"
        assert fixed_unparsed == "dmit:lax-eb-wee"


def test_missing_pub_date_preserves_fetched_at_on_metadata_only_update(tmp_path):
    """路线 A 边缘清零：缺日期帖仅元数据（link/creator）变更时保留首次 fetched_at，重解析不漂移相对到期日与残值。"""
    db_path = tmp_path / "missing_pub_meta.db"
    init_db(db_path)

    t1 = "2026-04-01T00:00:00+00:00"
    t2 = "2026-04-11T00:00:00+00:00"

    # 1. 首次采集：无 pub_date，含「剩余30天」与「年付39.9USD 一口价150元」
    with get_conn(db_path) as conn:
        collector.upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "nodate_meta_1",
                    "creator": "orig_author",
                    "category": "trade",
                    "pub_date": "",
                    "fetched_at": t1,
                    "title": "【出】DMIT LAX.EB.WEE 年付39.9USD 剩余30天 150元出",
                    "description": "自带原油",
                    "link": "https://www.nodeseek.com/post-nodate_meta_1-1",
                }
            ],
            is_demo=0,
            allow_llm=False,
        )

    with get_conn(db_path) as conn:
        tr1 = conn.execute(
            select(trade_records).where(trade_records.c.post_id == "nodate_meta_1")
        ).mappings().one()
        rp1 = conn.execute(
            select(raw_posts).where(raw_posts.c.post_id == "nodate_meta_1")
        ).mappings().one()
        assert rp1["fetched_at"] == t1
        assert tr1["expire_date"] == "2026-05-01"
        orig_res = tr1["residual_value_cny"]
        orig_prem = tr1["net_premium_cny"]
        assert orig_res is not None and orig_prem is not None

    # 2. 10 天后仅修改 creator 与 link 同步：必须保留首次 fetched_at == t1
    with get_conn(db_path) as conn:
        stats = collector.upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "nodate_meta_1",
                    "creator": "renamed_author",
                    "category": "trade",
                    "pub_date": "",
                    "fetched_at": t2,
                    "title": "【出】DMIT LAX.EB.WEE 年付39.9USD 剩余30天 150元出",
                    "description": "自带原油",
                    "link": "https://www.nodeseek.com/post-nodate_meta_1-2",
                }
            ],
            is_demo=0,
            allow_llm=False,
        )
        assert stats["metadata_updated"] == 1

    with get_conn(db_path) as conn:
        rp2 = conn.execute(
            select(raw_posts).where(raw_posts.c.post_id == "nodate_meta_1")
        ).mappings().one()
        assert rp2["fetched_at"] == t1
        assert rp2["creator"] == "renamed_author"
        assert rp2["link"] == "https://www.nodeseek.com/post-nodate_meta_1-2"

    # 3. 执行历史重解析：到期日、残值与净溢价完全不漂移
    collector.reparse_existing_posts(db_path=db_path, is_demo=0, allow_llm=False)
    with get_conn(db_path) as conn:
        tr2 = conn.execute(
            select(trade_records).where(trade_records.c.post_id == "nodate_meta_1")
        ).mappings().one()
        assert tr2["expire_date"] == "2026-05-01"
        assert tr2["residual_value_cny"] == orig_res
        assert tr2["net_premium_cny"] == orig_prem


def test_web_rss_scheduler_loop_hot_reload_pause_resume_and_shorten(monkeypatch):
    import asyncio
    from app import main as main_mod

    init_db()
    state: dict[str, object] = {"status": "ok", "enabled": False, "interval_seconds": 3600}
    fake_clock = {"now": 1000.0}
    sync_calls: list[float] = []
    round1_done = asyncio.Event()
    round2_done = asyncio.Event()

    def fake_read_state():
        if state["status"] == "error":
            return "error", None
        return (
            "ok",
            {
                "enabled": state["enabled"],
                "interval_seconds": state["interval_seconds"],
                "source": "db",
                "env_default_interval_seconds": 120,
                "scheduler_enabled": True,
                "updated_at": None,
            },
        )

    def fake_sync_once():
        sync_calls.append(fake_clock["now"])
        return {"status": "ok", "fetched": 0, "added": 0}

    monkeypatch.setattr(main_mod, "read_rss_sync_settings_state", fake_read_state)
    monkeypatch.setattr(main_mod, "sync_rss_once", fake_sync_once)

    async def _run():
        stop_event = asyncio.Event()
        wakeup_event = asyncio.Event()

        # 包装 sync_rss_once 以便在事件循环中感知轮次完成
        orig_sync = main_mod.sync_rss_once
        loop = asyncio.get_running_loop()

        def tracked_sync():
            res = orig_sync()
            if len(sync_calls) == 1:
                loop.call_soon_threadsafe(round1_done.set)
            elif len(sync_calls) == 2:
                loop.call_soon_threadsafe(round2_done.set)
            return res

        monkeypatch.setattr(main_mod, "sync_rss_once", tracked_sync)

        task = asyncio.create_task(
            main_mod._rss_scheduler_loop(
                stop_event,
                wakeup_event,
                poll_interval=0.05,
                monotonic_fn=lambda: fake_clock["now"],
            )
        )
        try:
            # 1. 初始暂停态：经过多个 poll 周期都不执行 sync_rss_once
            await asyncio.sleep(0.12)
            assert len(sync_calls) == 0

            # 1b. P1-1：暂停态遇到 DB/JSON 损坏（"error"）绝不能误解除暂停！
            state["status"] = "error"
            await asyncio.sleep(0.12)
            assert len(sync_calls) == 0

            # 2. 切换为运行态（长间隔 3600s）并唤醒：立即执行第 1 轮采集
            state["status"] = "ok"
            state["enabled"] = True
            state["interval_seconds"] = 3600
            wakeup_event.set()
            await asyncio.wait_for(round1_done.wait(), timeout=2.0)
            assert len(sync_calls) == 1

            # 3. 处于 3600s 等待期间：推进时钟 35s，将间隔调短为 30s 并唤醒 -> 无需等满 3600s，立即执行第 2 轮
            await asyncio.sleep(0.03)
            fake_clock["now"] += 35.0
            state["interval_seconds"] = 30
            wakeup_event.set()
            await asyncio.wait_for(round2_done.wait(), timeout=2.0)
            assert len(sync_calls) == 2

            # 4. 运行态等待期间切回暂停并唤醒：不再触发第 3 轮，即使推进时钟 100s 或随后遇到 DB error
            await asyncio.sleep(0.03)
            state["enabled"] = False
            fake_clock["now"] += 100.0
            wakeup_event.set()
            await asyncio.sleep(0.10)
            state["status"] = "error"
            await asyncio.sleep(0.10)
            assert len(sync_calls) == 2
        finally:
            stop_event.set()
            wakeup_event.set()
            await asyncio.wait_for(task, timeout=2.0)

    asyncio.run(_run())


def test_web_rss_scheduler_cold_start_error_short_to_long_and_backoff_controls(monkeypatch):
    """P1-1 & P1-5: Web 调度器冷启动读错保守暂停；短转长不误触发；失败退避期间支持改频次与暂停。"""
    import asyncio
    from app import main as main_mod

    init_db()
    state: dict[str, object] = {"status": "error", "enabled": True, "interval_seconds": 31}
    fake_clock = {"now": 2000.0}
    sync_outcomes = [
        {"status": "ok"},      # round 1: 正常，等待 31s -> 调长到 86400s 不应误触发
        {"status": "error"},   # round 2: 失败 1 次 -> 退避 10s
        {"status": "error"},   # round 3: 失败 2 次 -> 退避 20s
        {"status": "error"},   # round 4: 失败 3 次 -> 退避 40s，期间调短 interval=30 -> 提前重试
        {"status": "error"},   # round 5: 失败 4 次 -> 期间切暂停，应重置计数且不再重试
    ]
    sync_calls: list[int] = []
    round_events: dict[int, asyncio.Event] = {}

    def fake_read_state():
        if state["status"] == "error":
            return "error", None
        return (
            "ok",
            {
                "enabled": state["enabled"],
                "interval_seconds": state["interval_seconds"],
                "source": "db",
                "env_default_interval_seconds": 120,
                "scheduler_enabled": True,
                "updated_at": None,
            },
        )

    monkeypatch.setattr(main_mod, "read_rss_sync_settings_state", fake_read_state)

    async def _run():
        stop_event = asyncio.Event()
        wakeup_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for i in range(1, 6):
            round_events[i] = asyncio.Event()

        def tracked_sync():
            idx = len(sync_calls) + 1
            sync_calls.append(idx)
            res = sync_outcomes[idx - 1]
            loop.call_soon_threadsafe(round_events[idx].set)
            return res

        monkeypatch.setattr(main_mod, "sync_rss_once", tracked_sync)

        task = asyncio.create_task(
            main_mod._rss_scheduler_loop(
                stop_event,
                wakeup_event,
                poll_interval=0.04,
                monotonic_fn=lambda: fake_clock["now"],
            )
        )
        try:
            # 1. 冷启动首次读错：绝不启动自动采集
            await asyncio.sleep(0.12)
            assert len(sync_calls) == 0

            # 2. 恢复为短间隔 31s -> 执行 round 1
            state["status"] = "ok"
            state["enabled"] = True
            state["interval_seconds"] = 31
            wakeup_event.set()
            await asyncio.wait_for(round_events[1].wait(), timeout=2.0)

            # 3. 短转长（31s -> 86400s）：推进时钟 31s 后唤醒，不应误触发 round 2
            await asyncio.sleep(0.03)
            state["interval_seconds"] = 86400
            fake_clock["now"] += 31.0
            wakeup_event.set()
            await asyncio.sleep(0.12)
            assert len(sync_calls) == 1

            # 4. 改回 120s 并推进时间触发 round 2（失败 -> 退避 10s）
            state["interval_seconds"] = 120
            fake_clock["now"] += 120.0
            wakeup_event.set()
            await asyncio.wait_for(round_events[2].wait(), timeout=2.0)

            # 退避 10s -> 推进 10s 触发 round 3（失败 -> 退避 20s）
            await asyncio.sleep(0.03)
            fake_clock["now"] += 10.0
            wakeup_event.set()
            await asyncio.wait_for(round_events[3].wait(), timeout=2.0)

            # 退避 20s -> 推进 20s 触发 round 4（失败 -> 退避 40s）
            await asyncio.sleep(0.03)
            fake_clock["now"] += 20.0
            wakeup_event.set()
            await asyncio.wait_for(round_events[4].wait(), timeout=2.0)

            # 退避 40s 期间：推进 32s 并将 interval 从 120 调短为 30 -> min(30, 40)=30 <= 32，立即触发 round 5
            await asyncio.sleep(0.03)
            fake_clock["now"] += 32.0
            state["interval_seconds"] = 30
            wakeup_event.set()
            await asyncio.wait_for(round_events[5].wait(), timeout=2.0)

            # round 5 失败退避期间切暂停 -> 不再继续重试
            await asyncio.sleep(0.03)
            state["enabled"] = False
            fake_clock["now"] += 100.0
            wakeup_event.set()
            await asyncio.sleep(0.12)
            assert len(sync_calls) == 5
        finally:
            stop_event.set()
            wakeup_event.set()
            await asyncio.wait_for(task, timeout=2.0)

    asyncio.run(_run())


def test_worker_loop_hot_reload_pause_resume_shorten_and_db_error(tmp_path, monkeypatch):
    from app import digest as digest_mod

    init_db()
    hb_file = tmp_path / "worker_hot.heartbeat"
    monkeypatch.setenv("SYNC_INTERVAL_SECONDS", "120")

    state: dict[str, object] = {
        "enabled": False,
        "interval_seconds": 120,
        "status": "ok",
        "raise_error": False,
    }
    counters = {
        "ticks": 0,
        "sync_calls": 0,
        "heartbeat_calls": 0,
        "digest_calls": 0,
    }
    phase = {"step": "paused"}

    def fake_read_state():
        if state["raise_error"]:
            raise RuntimeError("temporary db outage")
        if state["status"] == "error":
            return "error", None
        return (
            "ok",
            {
                "enabled": state["enabled"],
                "interval_seconds": state["interval_seconds"],
                "source": "db",
                "env_default_interval_seconds": 120,
                "scheduler_enabled": False,
                "updated_at": None,
            },
        )

    def fake_run_sync():
        counters["sync_calls"] += 1
        if counters["sync_calls"] == 1:
            phase["step"] = "after_sync_1"
        elif counters["sync_calls"] == 2:
            phase["step"] = "after_sync_2"
        elif counters["sync_calls"] >= 3:
            worker._STOP = True
        return True, {"status": "ok"}

    def fake_heartbeat(_path):
        counters["heartbeat_calls"] += 1

    def fake_digests():
        counters["digest_calls"] += 1
        return {"skipped": True}

    def fake_sleep(_sec):
        counters["ticks"] += 1
        t = counters["ticks"]
        # 1a. 暂停期第 35s 模拟 DB/JSON 损坏（"error"）-> 绝不能解除暂停！
        if phase["step"] == "paused" and t == 35:
            state["status"] = "error"
        # 1b. 暂停期经历 65s（含第 30s / 60s 心跳与第 60s 定时简报），第 65s 恢复为 3600s 长间隔
        elif phase["step"] == "paused" and t == 65:
            assert counters["sync_calls"] == 0
            assert counters["heartbeat_calls"] >= 3  # 入暂停 + tick 30 + tick 60
            assert counters["digest_calls"] >= 2  # 入暂停 + tick 60
            state["status"] = "ok"
            state["enabled"] = True
            state["interval_seconds"] = 3600
        # 2. 第 1 轮采集后进入 3600s 等待：在 slept=35（总 ticks=100）时将间隔改为 30s -> 立即触发第 2 轮
        elif phase["step"] == "after_sync_1" and t == 100:
            state["interval_seconds"] = 30
        # 3. 第 2 轮采集后模拟配置表读取异常 -> 不崩溃，安全沿用 30s 继续到第 3 轮后优雅退出
        elif phase["step"] == "after_sync_2" and t == 105:
            state["raise_error"] = True
        if t > 300:
            worker._STOP = True

    monkeypatch.setattr(worker, "_STOP", False)
    monkeypatch.setattr(worker, "read_rss_sync_settings_state", fake_read_state)
    monkeypatch.setattr(worker, "run_sync_iteration", fake_run_sync)
    monkeypatch.setattr(worker, "_safe_write_heartbeat", fake_heartbeat)
    monkeypatch.setattr(digest_mod, "maybe_run_scheduled_digests", fake_digests)
    monkeypatch.setattr(worker.time, "sleep", fake_sleep)

    try:
        worker.run_worker_loop(hb_file)
    finally:
        worker._STOP = False

    # 第 1 轮（恢复后立刻执行）、第 2 轮（3600s->30s 在 slept=35 提前触发）、第 3 轮（DB 异常降级沿用 30s 触发）
    assert counters["sync_calls"] == 3
    # 总 ticks 远小于 3600s，说明从 3600s 调短到 30s 确实立即热生效
    assert counters["ticks"] == 130
    assert counters["heartbeat_calls"] >= 6
    assert counters["digest_calls"] >= 4


def test_worker_cold_start_error_sigterm_guards_short_to_long_and_backoff(tmp_path, monkeypatch):
    """P1-1 & P1-5: Worker 冷启动读错保守暂停、SIGTERM 不启动新采集、短转长平滑推迟、退避期改频次/暂停。"""
    from app import digest as digest_mod

    init_db()
    hb_file = tmp_path / "worker_p15.heartbeat"
    monkeypatch.setenv("SYNC_INTERVAL_SECONDS", "120")

    # ---- 子场景 A：SIGTERM 在读配置期间到达 -> 绝不调用 run_sync_iteration ----
    sync_calls_a: list[int] = []

    def stop_during_read():
        worker._STOP = True
        return (
            "ok",
            {
                "enabled": True,
                "interval_seconds": 30,
                "source": "db",
                "env_default_interval_seconds": 120,
                "scheduler_enabled": False,
                "updated_at": None,
            },
        )

    monkeypatch.setattr(worker, "_STOP", False)
    monkeypatch.setattr(worker, "read_rss_sync_settings_state", stop_during_read)
    monkeypatch.setattr(worker, "run_sync_iteration", lambda: (sync_calls_a.append(1) or True, {"status": "ok"}))
    monkeypatch.setattr(worker, "_safe_write_heartbeat", lambda _p: None)
    monkeypatch.setattr(digest_mod, "maybe_run_scheduled_digests", lambda: {"skipped": True})
    try:
        worker.run_worker_loop(hb_file)
    finally:
        worker._STOP = False
    assert sync_calls_a == []

    # ---- 子场景 B：冷启动读错 -> 恢复短间隔 31s -> 第 31s 改长 86400s 不误触发 -> 失败退避改频次 & 暂停 -> SIGTERM 在 sleep 到达立即退出 ----
    state: dict[str, object] = {"status": "error", "enabled": True, "interval_seconds": 31}
    counters = {"ticks": 0, "sync_calls": 0, "heartbeats": 0, "digests": 0}
    sync_results = [
        True,   # round 1: 正常（interval=31），tick 31 时改为 86400 -> 不应误触发
        False,  # round 2: 失败 1 次 -> 退避 10s
        False,  # round 3: 失败 2 次 -> 退避 20s
        False,  # round 4: 失败 3 次 -> 退避 40s，期间 interval=30 -> 第 30s 提前重试
        False,  # round 5: 失败 4 次 -> 期间切暂停，不再触发
    ]

    def fake_read_state_b():
        if state["status"] == "error":
            return "error", None
        return (
            "ok",
            {
                "enabled": state["enabled"],
                "interval_seconds": state["interval_seconds"],
                "source": "db",
                "env_default_interval_seconds": 120,
                "scheduler_enabled": False,
                "updated_at": None,
            },
        )

    def fake_run_sync_b():
        idx = counters["sync_calls"]
        counters["sync_calls"] += 1
        return sync_results[idx], {"status": "ok" if sync_results[idx] else "error"}

    def fake_sleep_b(_sec):
        counters["ticks"] += 1
        t = counters["ticks"]
        # 1. 前 35 ticks 冷启动持续读错：必须 0 采集且心跳/简报照常刷新
        if t == 35:
            assert counters["sync_calls"] == 0
            assert counters["heartbeats"] >= 2  # 进入冷错误 + tick 30
            state["status"] = "ok"
            state["enabled"] = True
            state["interval_seconds"] = 31
        # 2. round 1 在 t=35 完成后开始等 31s（36..66）；在 t=66（恰好第 31s 边界）改为 86400s -> 绝不误触发 round 2！
        elif t == 66:
            assert counters["sync_calls"] == 1
            state["interval_seconds"] = 86400
        # 3. 再等 15s（t=81）仍只有 1 次采集，证明短转长平滑推迟；此时改为 45s（已等 46s >= 45s）触发 round 2（失败 -> 退避 10s）
        elif t == 81:
            assert counters["sync_calls"] == 1
            state["interval_seconds"] = 45
        # round 2 在 t=81 失败 -> 退避 10s（82..91）-> t=91 触发 round 3（失败 -> 退避 20s：92..111）-> t=111 触发 round 4（失败 -> 退避 40s：112..151）
        # 4. 在 round 4 退避第 30s（t=141）将 interval 从 45 调短为 30 -> min(30, 40)=30，在 t=141 立即触发 round 5
        elif t == 141:
            assert counters["sync_calls"] == 4
            state["interval_seconds"] = 30
        # 5. round 5 失败进入退避后，在 t=146 切暂停，确认不再触发 round 6
        elif t == 146:
            assert counters["sync_calls"] == 5
            state["enabled"] = False
        # 6. 在 t=155（暂停 sleep 期间）收到 SIGTERM，立即退出且无多余采集
        elif t == 155:
            assert counters["sync_calls"] == 5
            worker._STOP = True
        if t > 200:
            worker._STOP = True

    monkeypatch.setattr(worker, "_STOP", False)
    monkeypatch.setattr(worker, "read_rss_sync_settings_state", fake_read_state_b)
    monkeypatch.setattr(worker, "run_sync_iteration", fake_run_sync_b)
    monkeypatch.setattr(worker, "_safe_write_heartbeat", lambda _p: counters.__setitem__("heartbeats", counters["heartbeats"] + 1))
    monkeypatch.setattr(digest_mod, "maybe_run_scheduled_digests", lambda: (counters.__setitem__("digests", counters["digests"] + 1) or {"skipped": True}))
    monkeypatch.setattr(worker.time, "sleep", fake_sleep_b)

    try:
        worker.run_worker_loop(hb_file)
    finally:
        worker._STOP = False

    assert counters["sync_calls"] == 5
    assert counters["ticks"] == 155
    assert counters["heartbeats"] >= 5
    assert counters["digests"] >= 4


def test_worker_blocking_config_read_keeps_heartbeat_alive_and_exits_promptly_on_sigterm(
    tmp_path, monkeypatch
):
    """P1-5 收尾：查库永久阻塞时，Worker 不堆积线程、持续刷新心跳且不启动采集，收到 SIGTERM 后 <2s 立即退出。"""
    import threading
    import time as time_mod
    from app import digest as digest_mod

    hb_file = tmp_path / "worker_blocked_poll.heartbeat"
    monkeypatch.setenv("SYNC_INTERVAL_SECONDS", "120")

    block_event = threading.Event()
    entered_read = threading.Event()
    read_calls = {"count": 0}
    sync_calls = {"count": 0}
    heartbeats = {"count": 0}
    ticks = {"count": 0}
    enough_heartbeats = threading.Event()

    def blocking_read_state():
        read_calls["count"] += 1
        entered_read.set()
        block_event.wait()
        return (
            "ok",
            {
                "enabled": True,
                "interval_seconds": 120,
                "source": "db",
                "env_default_interval_seconds": 120,
                "scheduler_enabled": False,
                "updated_at": None,
            },
        )

    real_sleep = time_mod.sleep

    def fast_real_sleep(_sec):
        ticks["count"] += 1
        real_sleep(0.005)

    def count_heartbeat(_path):
        heartbeats["count"] += 1
        if heartbeats["count"] >= 3:
            enough_heartbeats.set()

    monkeypatch.setattr(worker, "_STOP", False)
    monkeypatch.setattr(worker, "CONFIG_POLL_FAST_WAIT_SECONDS", 0.02)
    monkeypatch.setattr(worker, "read_rss_sync_settings_state", blocking_read_state)
    monkeypatch.setattr(
        worker,
        "run_sync_iteration",
        lambda: (sync_calls.__setitem__("count", sync_calls["count"] + 1) or True, {"status": "ok"}),
    )
    monkeypatch.setattr(worker, "_safe_write_heartbeat", count_heartbeat)
    monkeypatch.setattr(digest_mod, "maybe_run_scheduled_digests", lambda: {"skipped": True})
    monkeypatch.setattr(worker.time, "sleep", fast_real_sleep)

    worker_thread = threading.Thread(
        target=worker.run_worker_loop,
        args=(hb_file,),
        daemon=True,
    )
    try:
        worker_thread.start()
        assert entered_read.wait(timeout=2.0) is True
        # 阻塞期间：至少完成 3 次心跳刷新（初始 + 第 30 tick + 第 60 tick），且 0 次采集、仅 1 个在途查询线程
        assert enough_heartbeats.wait(timeout=3.0) is True
        assert sync_calls["count"] == 0
        assert read_calls["count"] == 1
        assert ticks["count"] >= 60

        # 仍在阻塞态（block_event 未释放）下触发 SIGTERM（_STOP=True）：2 秒内立刻退出
        t0 = time_mod.monotonic()
        worker._STOP = True
        worker_thread.join(timeout=2.0)
        elapsed = time_mod.monotonic() - t0
        assert not worker_thread.is_alive()
        assert elapsed < 2.0
        assert sync_calls["count"] == 0
        assert read_calls["count"] == 1
    finally:
        worker._STOP = True
        block_event.set()
        worker_thread.join(timeout=2.0)
        worker._STOP = False


def test_worker_both_config_and_digest_blocked_still_refreshes_heartbeat_and_exits_fast(
    tmp_path, monkeypatch
):
    """配置读取与定时简报巡检同时永久阻塞时，Worker 仍持续刷新心跳、不堆积线程、不采集，且 SIGTERM 在 <=1.5s 内退出。"""
    import threading
    import time as time_mod
    from app import digest as digest_mod

    init_db()
    hb_file = tmp_path / "worker_dual_block.heartbeat"
    monkeypatch.setenv("SYNC_INTERVAL_SECONDS", "120")

    cfg_block = threading.Event()
    digest_block = threading.Event()
    entered_cfg = threading.Event()
    entered_digest = threading.Event()
    enough_heartbeats = threading.Event()

    counts = {"cfg_reads": 0, "digest_runs": 0, "syncs": 0, "heartbeats": 0, "ticks": 0}

    def blocking_cfg_read():
        counts["cfg_reads"] += 1
        entered_cfg.set()
        cfg_block.wait()
        return (
            "ok",
            {
                "enabled": True,
                "interval_seconds": 120,
                "source": "db",
                "env_default_interval_seconds": 120,
                "scheduler_enabled": False,
                "updated_at": None,
            },
        )

    def blocking_digest_run():
        counts["digest_runs"] += 1
        entered_digest.set()
        digest_block.wait()
        return {"skipped": True}

    real_sleep = time_mod.sleep

    def short_real_sleep(_sec):
        counts["ticks"] += 1
        real_sleep(0.005)

    def on_heartbeat(_path):
        counts["heartbeats"] += 1
        if counts["heartbeats"] >= 4:
            enough_heartbeats.set()

    monkeypatch.setattr(worker, "_STOP", False)
    monkeypatch.setattr(worker, "CONFIG_POLL_FAST_WAIT_SECONDS", 0.02)
    monkeypatch.setattr(worker, "read_rss_sync_settings_state", blocking_cfg_read)
    monkeypatch.setattr(digest_mod, "maybe_run_scheduled_digests", blocking_digest_run)
    monkeypatch.setattr(
        worker,
        "run_sync_iteration",
        lambda: (counts.__setitem__("syncs", counts["syncs"] + 1) or True, {"status": "ok"}),
    )
    monkeypatch.setattr(worker, "_safe_write_heartbeat", on_heartbeat)
    monkeypatch.setattr(worker.time, "sleep", short_real_sleep)

    t = threading.Thread(target=worker.run_worker_loop, args=(hb_file,), daemon=True)
    try:
        t.start()
        assert entered_cfg.wait(timeout=2.0) is True
        assert entered_digest.wait(timeout=2.0) is True
        # 经历 >=90 ticks（涵盖第 60s 简报触发点与多次 30s 心跳刷新），均不阻塞且不堆积多线程
        assert enough_heartbeats.wait(timeout=3.0) is True
        assert counts["syncs"] == 0
        assert counts["cfg_reads"] == 1
        assert counts["digest_runs"] == 1
        assert counts["ticks"] >= 90

        # 双阻塞均未解除时置 _STOP=True -> <= 1.5s 立即退出
        t0 = time_mod.monotonic()
        worker._STOP = True
        t.join(timeout=1.5)
        elapsed = time_mod.monotonic() - t0
        assert not t.is_alive()
        assert elapsed <= 1.5
        assert counts["syncs"] == 0
        assert counts["cfg_reads"] == 1
        assert counts["digest_runs"] == 1
    finally:
        worker._STOP = True
        cfg_block.set()
        digest_block.set()
        t.join(timeout=2.0)
        worker._STOP = False


@pytest.mark.parametrize(
    "next_enabled,next_interval",
    [
        (True, 86400),
        (False, 31),
    ],
)
def test_worker_deadline_slow_config_read_defers_sync_without_extra_round(
    tmp_path, monkeypatch, next_enabled, next_interval
):
    """到达 31s 截止时间时配置查询耗时 150ms（>50ms）返回改长或暂停，Worker 延后等待新结果绝不按旧配置多跑一轮。"""
    import time as time_mod
    from app import digest as digest_mod

    init_db()
    hb_file = tmp_path / f"worker_slow_deadline_{next_enabled}_{next_interval}.heartbeat"
    monkeypatch.setenv("SYNC_INTERVAL_SECONDS", "120")

    real_sleep = time_mod.sleep
    state = {"slow_deadline_triggered": False, "slow_done": False, "ticks": 0, "syncs": 0}

    def fake_read_state():
        # 第 31 tick 到达截止时间触发刷新：模拟 150ms 慢查询返回新配置（86400s 或暂停）
        if state["ticks"] >= 31:
            state["slow_deadline_triggered"] = True
            real_sleep(0.15)
            state["slow_done"] = True
            return (
                "ok",
                {
                    "enabled": next_enabled,
                    "interval_seconds": next_interval,
                    "source": "db",
                    "env_default_interval_seconds": 120,
                    "scheduler_enabled": False,
                    "updated_at": None,
                },
            )
        return (
            "ok",
            {
                "enabled": True,
                "interval_seconds": 31,
                "source": "db",
                "env_default_interval_seconds": 120,
                "scheduler_enabled": False,
                "updated_at": None,
            },
        )

    def short_real_sleep(_sec):
        state["ticks"] += 1
        real_sleep(0.01)
        # 慢查询完成之后再走至少 10 个 tick，确认不会按旧配置误触发第 2 轮采集
        if state["slow_done"] and state["ticks"] >= 60:
            worker._STOP = True
        if state["ticks"] >= 120:
            worker._STOP = True

    monkeypatch.setattr(worker, "_STOP", False)
    monkeypatch.setattr(worker, "CONFIG_POLL_FAST_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(worker, "read_rss_sync_settings_state", fake_read_state)
    monkeypatch.setattr(
        worker,
        "run_sync_iteration",
        lambda: (state.__setitem__("syncs", state["syncs"] + 1) or True, {"status": "ok"}),
    )
    monkeypatch.setattr(worker, "_safe_write_heartbeat", lambda _p: None)
    monkeypatch.setattr(digest_mod, "maybe_run_scheduled_digests", lambda: {"skipped": True})
    monkeypatch.setattr(worker.time, "sleep", short_real_sleep)

    try:
        worker.run_worker_loop(hb_file)
    finally:
        worker._STOP = False

    assert state["slow_deadline_triggered"] is True
    assert state["slow_done"] is True
    # 仅执行启动后的第 1 轮，第 31s 慢查询返回 86400s 或暂停后绝不多跑第 2 轮！
    assert state["syncs"] == 1


def test_runtime_rss_url_hot_reload_and_fetch_ssrf_redirect_protection(tmp_path, monkeypatch):
    import socket as _socket
    from app import admin_store as _admin_store
    from app.admin_store import AdminValidationError, save_runtime_settings

    db_path = tmp_path / "runtime_rss_ssrf.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("NOTIFY_ALLOW_PRIVATE_URLS", "0")
    dispose_all_engines()
    init_db(db_path)

    # 1. 热更新 runtime_settings.rss_url 后，sync_rss_once() 立即抓取新地址
    save_runtime_settings(
        {
            "median_window_days": 30,
            "rss_url": "https://custom-rss.example.com/feed.xml",
            "display_timezone": "Asia/Shanghai",
            "session_ttl_hours": 168,
        },
        db_path=db_path,
    )

    fetched_urls: list[str] = []

    def fake_fetch(url: str, _headers: dict[str, str]) -> httpx.Response:
        fetched_urls.append(url)
        return httpx.Response(200, text=SAMPLE_RSS, request=httpx.Request("GET", url))

    with monkeypatch.context() as mp:
        mp.setattr(collector, "_fetch_rss_response", fake_fetch)
        res = collector.sync_rss_once(db_path=db_path)
    assert res["status"] == "ok"
    assert fetched_urls == ["https://custom-rss.example.com/feed.xml"]

    # 保持 conftest 环境隔离，使用真实 _fetch_rss_response 测试严格 SSRF 与重定向拦截
    monkeypatch.setenv("NOTIFY_ALLOW_PRIVATE_URLS", "0")
    monkeypatch.setattr(collector, "_RSS_RETRY_DELAYS", (0.0, 0.0))

    # 2. 直连私网/环回/元数据 IP 必须被直接拦截（不触发真实网络）
    for blocked in (
        "http://127.0.0.1/rss",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/feed.xml",
        "http://localhost:8000/rss",
    ):
        with pytest.raises(AdminValidationError):
            collector._fetch_rss_response(blocked, {"User-Agent": "test"})

    # 3. 公网 URL 返回 302 重定向到私网/环回地址必须被拦截 + IP 绑定直连 + 流式有界读取
    import gzip as _gzip

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host in {"pub.example.com", "pub2.example.com", "loop.example.com", "big.example.com", "slow.example.com"}:
            return [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))]
        if host == "rebind.example.com":
            return [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port or 443)))]
        raise OSError("unexpected dns lookup")

    monkeypatch.setattr(_admin_store.socket, "getaddrinfo", fake_getaddrinfo)

    redirect_body_consumed = {"flag": False}

    class _NoReadRedirectStream(httpx.SyncByteStream):
        def __iter__(self):
            redirect_body_consumed["flag"] = True
            yield b"should-never-be-read"

    visited: list[tuple[str, str, str, str | None]] = []

    def redirect_and_limits_handler(request: httpx.Request) -> httpx.Response:
        host_hdr = request.headers.get("host", "")
        sni = request.extensions.get("sni_hostname")
        visited.append((str(request.url.host), host_hdr, str(request.url.path), sni))

        # 强断言：实际拨号目标为已验 IP，非原始域名
        assert request.url.host == "93.184.216.34"
        if request.url.scheme == "https":
            assert sni == host_hdr

        if host_hdr == "pub.example.com" and request.url.path == "/rss":
            return httpx.Response(
                302,
                headers={"Location": "http://169.254.169.254/latest/meta-data/"},
                stream=_NoReadRedirectStream(),
                request=request,
            )
        if host_hdr == "pub.example.com" and request.url.path == "/to-rebind":
            return httpx.Response(
                302,
                headers={"Location": "https://rebind.example.com/secret"},
                stream=_NoReadRedirectStream(),
                request=request,
            )
        if host_hdr == "pub.example.com" and request.url.path == "/ok-redirect":
            return httpx.Response(
                302,
                headers={"Location": "https://pub2.example.com/final.xml"},
                stream=_NoReadRedirectStream(),
                request=request,
            )
        if host_hdr == "pub2.example.com" and request.url.path == "/final.xml":
            return httpx.Response(200, text=SAMPLE_RSS, request=request)
        if host_hdr == "loop.example.com":
            return httpx.Response(
                302,
                headers={"Location": "https://loop.example.com/next"},
                stream=_NoReadRedirectStream(),
                request=request,
            )
        if host_hdr == "big.example.com" and request.url.path == "/raw":
            return httpx.Response(200, stream=httpx.ByteStream(b"A" * 2048), request=request)
        if host_hdr == "big.example.com" and request.url.path == "/gzip-bomb":
            bomb = _gzip.compress(b"B" * 4096)
            assert len(bomb) < 1024
            return httpx.Response(
                200,
                stream=httpx.ByteStream(bomb),
                headers={"Content-Encoding": "gzip"},
                request=request,
            )
        if host_hdr == "slow.example.com" and request.url.path == "/slow":
            class _SlowStream(httpx.SyncByteStream):
                def __iter__(self):
                    yield b"<rss>"
                    time.sleep(0.08)
                    yield b"</rss>"

            return httpx.Response(200, stream=_SlowStream(), request=request)
        return httpx.Response(404, request=request)

    transport = httpx.MockTransport(redirect_and_limits_handler)
    orig_client = httpx.Client

    def mock_client(*args, **kwargs):
        assert kwargs.get("follow_redirects") is False
        assert kwargs.get("trust_env") is False
        kwargs["transport"] = transport
        return orig_client(*args, **kwargs)

    monkeypatch.setattr(collector.httpx, "Client", mock_client)

    with pytest.raises(AdminValidationError):
        collector._fetch_rss_response("https://pub.example.com/rss", {"User-Agent": "test"})
    assert visited == [("93.184.216.34", "pub.example.com", "/rss", "pub.example.com")]
    assert redirect_body_consumed["flag"] is False

    # 公网 302 跳转到 DNS 解析为 127.0.0.1 的域名也必须被拦截
    visited.clear()
    with pytest.raises(AdminValidationError):
        collector._fetch_rss_response("https://pub.example.com/to-rebind", {"User-Agent": "test"})
    assert visited == [("93.184.216.34", "pub.example.com", "/to-rebind", "pub.example.com")]
    assert redirect_body_consumed["flag"] is False

    # 合法公网 302 跳转可正常跟随并返回 200，且重定向响应体未被消费
    visited.clear()
    resp_ok = collector._fetch_rss_response("https://pub.example.com/ok-redirect", {"User-Agent": "test"})
    assert resp_ok.status_code == 200
    assert visited == [
        ("93.184.216.34", "pub.example.com", "/ok-redirect", "pub.example.com"),
        ("93.184.216.34", "pub2.example.com", "/final.xml", "pub2.example.com"),
    ]
    assert redirect_body_consumed["flag"] is False

    # 超过 3 跳重定向循环必须拒绝
    visited.clear()
    with pytest.raises(RuntimeError, match="重定向次数超过上限"):
        collector._fetch_rss_response("https://loop.example.com/start", {"User-Agent": "test"})
    assert len(visited) == 4
    assert redirect_body_consumed["flag"] is False

    # 超限响应体（原始字节数 & gzip 解压炸弹）均拦截报错
    monkeypatch.setattr(collector, "RSS_MAX_RESPONSE_BYTES", 1024)
    with pytest.raises(ValueError, match="超过大小限制"):
        collector._fetch_rss_response("https://big.example.com/raw", {"User-Agent": "test"})
    with pytest.raises(ValueError, match="解压后超过大小限制"):
        collector._fetch_rss_response("https://big.example.com/gzip-bomb", {"User-Agent": "test"})

    # 超过全链路总耗时预算必须报错
    monkeypatch.setattr(collector, "RSS_FETCH_TOTAL_TIMEOUT_SECONDS", 0.03)
    with pytest.raises(httpx.ReadTimeout, match="超过总耗时上限"):
        collector._fetch_rss_response("https://slow.example.com/slow", {"User-Agent": "test"})


def test_sync_rss_feedparser_never_reads_local_file_or_secondary_url(tmp_path, monkeypatch):
    """P1-2 回归：使用 io.BytesIO(resp.content) 传入 feedparser，绝不把响应体当作本地文件路径或二次 URL 抓取。"""
    import urllib.request as _urllib_request

    db_path = tmp_path / "feedparser_bytesio.db"
    dispose_all_engines()
    init_db(db_path)

    # 在本地创建一个真实包含有效条目的 XML 文件，若 feedparser 被传入 str 路径则会直接读取入库
    local_xml = tmp_path / "secret_local.xml"
    local_xml.write_text(SAMPLE_RSS, encoding="utf-8")

    # 禁止 urllib 与 feedparser.http.get 发生任何二次外网/本地请求并显式计数
    secondary_calls = {"urlopen": 0, "feedparser_http_get": 0}

    def forbid_urlopen(*args, **kwargs):
        secondary_calls["urlopen"] += 1
        raise AssertionError(f"feedparser 不应发起二次 URL 请求: {args!r}")

    def forbid_fp_http_get(*args, **kwargs):
        secondary_calls["feedparser_http_get"] += 1
        raise AssertionError(f"feedparser.http.get 不应被调用: {args!r}")

    monkeypatch.setattr(_urllib_request, "urlopen", forbid_urlopen)
    if hasattr(collector.feedparser, "http") and hasattr(collector.feedparser.http, "get"):
        monkeypatch.setattr(collector.feedparser.http, "get", forbid_fp_http_get)

    # 1. 上游返回本地文件路径作为响应体
    monkeypatch.setattr(
        collector,
        "_fetch_rss_response",
        lambda url, _headers: httpx.Response(
            200,
            content=str(local_xml).encode("utf-8"),
            request=httpx.Request("GET", url),
        ),
    )
    res_file = collector.sync_rss_once(db_path=db_path, rss_url="https://rss.example.com/")
    assert res_file["status"] == "error"

    # 2. 上游返回内网 URL 字符串作为响应体
    monkeypatch.setattr(
        collector,
        "_fetch_rss_response",
        lambda url, _headers: httpx.Response(
            200,
            content=b"http://127.0.0.1:9999/ssrf.xml",
            request=httpx.Request("GET", url),
        ),
    )
    res_url = collector.sync_rss_once(db_path=db_path, rss_url="https://rss.example.com/")
    assert res_url["status"] == "error"

    # 数据库必须保持 0 条帖子入库，且二次抓取调用次数均为 0
    with get_conn(db_path) as conn:
        assert len(conn.execute(select(raw_posts.c.post_id)).all()) == 0
    assert secondary_calls["urlopen"] == 0
    assert secondary_calls["feedparser_http_get"] == 0


def test_fetch_rss_hard_total_deadline_interrupts_blocking_dns_and_stream(monkeypatch):
    """P1-A 回归：硬总截止覆盖阻塞 DNS 与阻塞流读，均在 0.6s 内准时超时并关闭底层流与客户端。"""
    import socket as _socket
    import threading as _threading
    import time as _time
    from app import admin_store as _admin_store

    monkeypatch.setenv("NOTIFY_ALLOW_PRIVATE_URLS", "0")
    monkeypatch.setattr(collector, "_RSS_RETRY_DELAYS", ())
    monkeypatch.setattr(collector, "RSS_FETCH_TOTAL_TIMEOUT_SECONDS", 0.15)

    # 1. 阻塞 5 秒的 DNS 解析必须在 0.6s 内被硬总截止中断
    dns_release = _threading.Event()

    def slow_dns(host, port, *args, **kwargs):
        dns_release.wait(5.0)
        return [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))]

    monkeypatch.setattr(_admin_store.socket, "getaddrinfo", slow_dns)
    t0 = _time.monotonic()
    try:
        with pytest.raises(httpx.ReadTimeout, match="DNS 解析超过总耗时上限"):
            collector._fetch_rss_response("https://slow-dns.example.com/rss", {"User-Agent": "test"})
        elapsed_dns = _time.monotonic() - t0
        assert elapsed_dns < 0.6, f"DNS 超时耗时过长: {elapsed_dns:.3f}s"
    finally:
        dns_release.set()

    # 2. 阻塞 5 秒不吐字节的 HTTP 流必须在 0.6s 内中断，且底层 stream.close() 与 client.close() 均被调用
    monkeypatch.setattr(
        _admin_store.socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [
            (_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))
        ],
    )
    stream_release = _threading.Event()
    cleanup_state = {"stream_closed": False, "client_closed": False}

    class _HangingStream(httpx.SyncByteStream):
        def __iter__(self):
            stream_release.wait(5.0)
            yield b"<rss/>"

        def close(self) -> None:
            cleanup_state["stream_closed"] = True
            stream_release.set()

    transport = httpx.MockTransport(
        lambda req: httpx.Response(200, stream=_HangingStream(), request=req)
    )
    orig_client = httpx.Client

    class _TrackedClient(orig_client):
        def close(self) -> None:
            cleanup_state["client_closed"] = True
            super().close()

    monkeypatch.setattr(
        collector.httpx,
        "Client",
        lambda *args, **kwargs: _TrackedClient(*args, transport=transport, **kwargs),
    )

    t1 = _time.monotonic()
    try:
        with pytest.raises(httpx.ReadTimeout, match="超过总耗时上限"):
            collector._fetch_rss_response("https://slow-stream.example.com/rss", {"User-Agent": "test"})
        elapsed_stream = _time.monotonic() - t1
        assert elapsed_stream < 0.6, f"流式读取超时耗时过长: {elapsed_stream:.3f}s"
        assert cleanup_state["stream_closed"] is True
        assert cleanup_state["client_closed"] is True
    finally:
        stream_release.set()


def test_fetch_rss_rejects_disallowed_content_encoding_and_locationless_3xx(tmp_path, monkeypatch):
    """P1-B 回归：严格编码白名单拒绝多重编码/未知编码且不读体，无 Location 的 302 不进入解析。"""
    import socket as _socket
    from app import admin_store as _admin_store

    db_path = tmp_path / "rss_encoding_3xx.db"
    dispose_all_engines()
    init_db(db_path)

    monkeypatch.setenv("NOTIFY_ALLOW_PRIVATE_URLS", "0")
    monkeypatch.setattr(collector, "_RSS_RETRY_DELAYS", ())
    monkeypatch.setattr(
        _admin_store.socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [
            (_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))
        ],
    )

    body_read_count = {"n": 0}
    seen_accept_encodings: list[str] = []

    class _StrictUnreadStream(httpx.SyncByteStream):
        def __iter__(self):
            body_read_count["n"] += 1
            yield b"must-not-be-read"

    def handler(request: httpx.Request) -> httpx.Response:
        seen_accept_encodings.append(request.headers.get("accept-encoding", ""))
        if request.url.path == "/double-gzip":
            return httpx.Response(
                200,
                headers={"Content-Encoding": "gzip, gzip"},
                stream=_StrictUnreadStream(),
                request=request,
            )
        if request.url.path == "/brotli":
            return httpx.Response(
                200,
                headers={"Content-Encoding": "br"},
                stream=_StrictUnreadStream(),
                request=request,
            )
        if request.url.path == "/302-no-loc":
            return httpx.Response(
                302,
                headers={},
                stream=_StrictUnreadStream(),
                request=request,
            )
        return httpx.Response(404, request=request)

    transport = httpx.MockTransport(handler)
    orig_client = httpx.Client
    monkeypatch.setattr(
        collector.httpx,
        "Client",
        lambda *args, **kwargs: orig_client(*args, transport=transport, **kwargs),
    )

    with pytest.raises(ValueError, match="不支持的 RSS 响应编码"):
        collector._fetch_rss_response("https://enc.example.com/double-gzip", {"User-Agent": "test"})
    with pytest.raises(ValueError, match="不支持的 RSS 响应编码"):
        collector._fetch_rss_response("https://enc.example.com/brotli", {"User-Agent": "test"})

    assert seen_accept_encodings == ["gzip, deflate", "gzip, deflate"]
    assert body_read_count["n"] == 0

    # 无 Location 的 302 不得消费响应体，也不得进入 feedparser 解析，sync_rss_once 必须报 error
    res_302 = collector.sync_rss_once(db_path=db_path, rss_url="https://enc.example.com/302-no-loc")
    assert res_302["status"] == "error"
    assert body_read_count["n"] == 0


def test_rss_system_proxy_mode_matrix_and_ssrf_guards(monkeypatch):
    """验证 RSS_USE_SYSTEM_PROXY 策略矩阵：公网模式严格直连；本地代理模式兼容 Fake-IP 但仍拦截字面私网与私网重定向。"""
    import socket as _socket
    from app import admin_store as _admin_store
    from app.admin_store import AdminValidationError
    from app.config import get_rss_use_system_proxy

    monkeypatch.setenv("NOTIFY_ALLOW_PRIVATE_URLS", "0")
    monkeypatch.setattr(collector, "_RSS_RETRY_DELAYS", ())

    # 1. 配置策略矩阵断言
    monkeypatch.setenv("PUBLIC_MODE", "1")
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:7890")
    monkeypatch.delenv("RSS_USE_SYSTEM_PROXY", raising=False)
    assert get_rss_use_system_proxy() is False  # 公网模式 auto 默认严格关闭

    monkeypatch.setenv("RSS_USE_SYSTEM_PROXY", "1")
    assert get_rss_use_system_proxy() is False  # P1-1 收尾：公网模式即便设 RSS_USE_SYSTEM_PROXY=1 也始终禁用代理绕过

    monkeypatch.setenv("PUBLIC_MODE", "0")
    assert get_rss_use_system_proxy() is True  # 本地模式显式开启生效

    monkeypatch.setenv("RSS_USE_SYSTEM_PROXY", "0")
    assert get_rss_use_system_proxy() is False  # 显式关闭即使本地有代理也不走代理

    monkeypatch.delenv("RSS_USE_SYSTEM_PROXY", raising=False)
    assert get_rss_use_system_proxy() is True  # 本地模式检测到 ALL_PROXY 自动开启

    # 2. PUBLIC_MODE=1 即使存在 ALL_PROXY，仍走 trust_env=False + 直连已验公网 IP
    monkeypatch.setenv("PUBLIC_MODE", "1")
    monkeypatch.delenv("RSS_USE_SYSTEM_PROXY", raising=False)
    monkeypatch.setattr(
        _admin_store.socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [
            (_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))
        ],
    )
    observed_public: list[tuple[bool, str, str]] = []
    orig_client = httpx.Client

    def make_client_spy(records, handler):
        transport = httpx.MockTransport(handler)

        def _factory(*args, **kwargs):
            records.append(bool(kwargs.get("trust_env")))
            kwargs["transport"] = transport
            return orig_client(*args, **kwargs)

        return _factory

    trust_envs_pub: list[bool] = []

    def pub_handler(request: httpx.Request) -> httpx.Response:
        observed_public.append((True, str(request.url.host), request.headers.get("host", "")))
        return httpx.Response(200, text=SAMPLE_RSS, request=request)

    monkeypatch.setattr(collector.httpx, "Client", make_client_spy(trust_envs_pub, pub_handler))
    resp_pub = collector._fetch_rss_response("https://rss.nodeseek.com/", {"User-Agent": "test"})
    assert resp_pub.status_code == 200
    assert trust_envs_pub == [False]
    assert observed_public == [(True, "93.184.216.34", "rss.nodeseek.com")]

    # 3. PUBLIC_MODE=0 + ALL_PROXY（即使本地 DNS 将域名解析为 Clash Fake-IP 198.18.14.91），
    #    自动走 trust_env=True 代理路径，跳过本地 DNS 校验并保留字面私网与私网重定向拦截
    monkeypatch.setenv("PUBLIC_MODE", "0")
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:7890")
    monkeypatch.delenv("RSS_USE_SYSTEM_PROXY", raising=False)

    def fake_clash_dns(*args, **kwargs):
        raise AssertionError("本地代理模式下不应执行本地 DNS 校验")

    monkeypatch.setattr(_admin_store.socket, "getaddrinfo", fake_clash_dns)

    trust_envs_proxy: list[bool] = []
    proxy_visited: list[str] = []

    def proxy_handler(request: httpx.Request) -> httpx.Response:
        proxy_visited.append(str(request.url))
        if str(request.url) == "https://rss.nodeseek.com/":
            return httpx.Response(200, text=SAMPLE_RSS, request=request)
        if str(request.url) == "https://rss.nodeseek.com/redir-private":
            return httpx.Response(
                302,
                headers={"Location": "http://169.254.169.254/latest/meta-data/"},
                request=request,
            )
        return httpx.Response(404, request=request)

    monkeypatch.setattr(collector.httpx, "Client", make_client_spy(trust_envs_proxy, proxy_handler))
    resp_proxy = collector._fetch_rss_response("https://rss.nodeseek.com/", {"User-Agent": "test"})
    assert resp_proxy.status_code == 200
    assert trust_envs_proxy == [True]
    assert proxy_visited == ["https://rss.nodeseek.com/"]

    # 代理模式下依然严格拦截字面私网/环回 IP 与凭据/非法 scheme
    for blocked in (
        "http://127.0.0.1:8080/rss",
        "http://169.254.169.254/latest",
        "http://10.0.0.1/feed",
        "https://user:pass@rss.nodeseek.com/",
    ):
        with pytest.raises(AdminValidationError):
            collector._fetch_rss_response(blocked, {"User-Agent": "test"})

    # 代理模式下重定向至字面私网 IP 也依然被拦截
    proxy_visited.clear()
    with pytest.raises(AdminValidationError):
        collector._fetch_rss_response("https://rss.nodeseek.com/redir-private", {"User-Agent": "test"})
    assert proxy_visited == ["https://rss.nodeseek.com/redir-private"]


def test_env_fixed_rss_url_fetch_ip_pinning_redirect_block_and_metadata_guard(tmp_path, monkeypatch):
    """固定 NODESEEK_RSS_URL 单源内网反代抓取：允许精确首跳直连已验私网 IP，拦截重定向跳其他内网及云元数据段。"""
    import socket as _socket
    from app import admin_store as _admin_store
    from app.admin_store import AdminValidationError

    db_path = tmp_path / "env_fixed_rss_fetch.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("PUBLIC_MODE", "1")
    monkeypatch.setenv("NOTIFY_ALLOW_PRIVATE_URLS", "0")
    monkeypatch.delenv("RSS_USE_SYSTEM_PROXY", raising=False)
    monkeypatch.setattr(collector, "_RSS_RETRY_DELAYS", ())
    dispose_all_engines()
    init_db(db_path)

    # 1. 字面内网 IP 精准匹配 NODESEEK_RSS_URL -> 允许 sync_rss_once 直连已验 IP + trust_env=False
    monkeypatch.setenv("NODESEEK_RSS_URL", "http://10.0.0.5:8080/nodeseek")
    observed: list[tuple[bool, str, str, str]] = []
    orig_client = httpx.Client

    def make_client(handler):
        transport = httpx.MockTransport(handler)

        def _factory(*args, **kwargs):
            observed.append(
                (bool(kwargs.get("trust_env")), "client", "", "")
            )
            kwargs["transport"] = transport
            return orig_client(*args, **kwargs)

        return _factory

    def ip_proxy_handler(request: httpx.Request) -> httpx.Response:
        observed.append(
            (False, str(request.url.host), request.headers.get("host", ""), str(request.url.path))
        )
        return httpx.Response(200, text=SAMPLE_RSS, request=request)

    monkeypatch.setattr(collector.httpx, "Client", make_client(ip_proxy_handler))
    res = collector.sync_rss_once(db_path=db_path)
    assert res["status"] == "ok"
    assert res["fetched"] >= 1
    assert observed == [
        (False, "client", "", ""),
        (False, "10.0.0.5", "10.0.0.5:8080", "/nodeseek"),
    ]

    # 2. 解析到私网 IP 10.0.0.5 的内网域名精确匹配 NODESEEK_RSS_URL -> DNS 解析后直连 10.0.0.5 并保留 Host
    monkeypatch.setenv("NODESEEK_RSS_URL", "http://rss-proxy.internal:8080/nodeseek")
    monkeypatch.setattr(
        _admin_store.socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: (
            [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("10.0.0.5", int(port or 8080)))]
            if host == "rss-proxy.internal"
            else [(_socket.AF_INET, _socket.SOCK_STREAM, 6, "", ("169.254.169.254", int(port or 80)))]
        ),
    )
    observed.clear()
    res_domain = collector.sync_rss_once(db_path=db_path)
    assert res_domain["status"] == "ok"
    assert observed == [
        (False, "client", "", ""),
        (False, "10.0.0.5", "rss-proxy.internal:8080", "/nodeseek"),
    ]

    # 3. 固定内网反代返回 302 重定向到另一私网地址或重定向回自身固定私网 URL -> 均在 hop > 0 严格拦截拒绝
    for redir_target in (
        "http://10.0.0.99/secret",
        "http://rss-proxy.internal:8080/nodeseek",
        "http://10.0.0.5:8080/nodeseek",
    ):
        def _make_redir_handler(loc: str):
            def _h(request: httpx.Request) -> httpx.Response:
                return httpx.Response(302, headers={"Location": loc}, request=request)
            return _h

        monkeypatch.setattr(collector.httpx, "Client", make_client(_make_redir_handler(redir_target)))
        with pytest.raises(AdminValidationError) as exc_redir:
            collector._fetch_rss_response("http://rss-proxy.internal:8080/nodeseek", {"User-Agent": "test"})
        assert "NOTIFY_ALLOW_PRIVATE_URLS" not in str(exc_redir.value)

    # 3b. 即便开启 NOTIFY_ALLOW_PRIVATE_URLS=1，重定向（hop > 0）跳转私网也必须严格拦截
    monkeypatch.setenv("NOTIFY_ALLOW_PRIVATE_URLS", "1")
    monkeypatch.setattr(
        collector.httpx,
        "Client",
        make_client(lambda req: httpx.Response(302, headers={"Location": "http://10.0.0.99/secret"}, request=req)),
    )
    with pytest.raises(AdminValidationError):
        collector._fetch_rss_response("http://rss-proxy.internal:8080/nodeseek", {"User-Agent": "test"})
    monkeypatch.setenv("NOTIFY_ALLOW_PRIVATE_URLS", "0")

    # 3c. P1-2：本地存在 ALL_PROXY（PUBLIC_MODE=0）时，固定私网 NODESEEK_RSS_URL 仍强制直连已验 IP（trust_env=False），绝不进代理绕过 DNS 校验
    monkeypatch.setenv("PUBLIC_MODE", "0")
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:7890")
    monkeypatch.delenv("RSS_USE_SYSTEM_PROXY", raising=False)
    monkeypatch.setenv("NODESEEK_RSS_URL", "http://rss-proxy.internal:8080/nodeseek")
    observed.clear()
    monkeypatch.setattr(collector.httpx, "Client", make_client(ip_proxy_handler))
    res_proxy_bypass_guard = collector.sync_rss_once(db_path=db_path)
    assert res_proxy_bypass_guard["status"] == "ok"
    assert observed == [
        (False, "client", "", ""),
        (False, "10.0.0.5", "rss-proxy.internal:8080", "/nodeseek"),
    ]
    monkeypatch.delenv("ALL_PROXY", raising=False)
    monkeypatch.setenv("PUBLIC_MODE", "1")

    # 4. P1-1：云元数据地址（含阿里云/AWS IPv6/Oracle/IPv4-mapped IPv6）无论写在 NODESEEK_RSS_URL
    #    还是开启 NOTIFY_ALLOW_PRIVATE_URLS=1，字面 IP 与 DNS 解析一律硬拒绝
    metadata_urls = (
        "http://169.254.169.254/latest/meta-data",
        "http://100.100.100.200/latest/meta-data",
        "http://192.0.0.192/opc/v2/instance/",
        "http://[fd00:ec2::254]/latest/meta-data",
        "http://[::ffff:169.254.169.254]/latest/meta-data",
        "http://[::ffff:100.100.100.200]/latest/meta-data",
        "http://[::ffff:0.0.0.0]/rss",
    )
    for allow_priv in ("0", "1"):
        monkeypatch.setenv("NOTIFY_ALLOW_PRIVATE_URLS", allow_priv)
        for m_url in metadata_urls:
            monkeypatch.setenv("NODESEEK_RSS_URL", m_url)
            with pytest.raises(AdminValidationError):
                collector._fetch_rss_response(m_url, {"User-Agent": "test"})

        # DNS 解析到阿里云/AWS 元数据 IP 同样在任何开关下硬拒绝
        monkeypatch.setenv("NODESEEK_RSS_URL", "http://meta-alias.internal/latest")
        for resolved_meta_ip in ("169.254.169.254", "100.100.100.200", "fd00:ec2::254", "::ffff:100.100.100.200"):
            monkeypatch.setattr(
                _admin_store.socket,
                "getaddrinfo",
                lambda host, port, *a, _ip=resolved_meta_ip, **kw: [
                    (_socket.AF_INET6 if ":" in _ip else _socket.AF_INET, _socket.SOCK_STREAM, 6, "", (_ip, int(port or 80)))
                ],
            )
            with pytest.raises(AdminValidationError):
                collector._fetch_rss_response("http://meta-alias.internal/latest", {"User-Agent": "test"})
    monkeypatch.setenv("NOTIFY_ALLOW_PRIVATE_URLS", "0")


def test_worker_db_heartbeat_lifecycle_web_yield_and_multi_web_lease_failover(tmp_path, monkeypatch):
    """验证独立 Worker 共享 DB 心跳写入/退出清理、Web 调度器自动退让与多 Web Worker 单实例租约竞争及接管。"""
    import asyncio
    from app import admin_store as _admin_store
    from app import digest as digest_mod
    from app import main as main_mod

    db_path = tmp_path / "scheduler_coord.db"
    hb_file = tmp_path / "worker_coord.heartbeat"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("ENABLE_SCHEDULER", "1")
    dispose_all_engines()
    init_db(db_path)

    # 1. worker.main() 启动写共享 DB 心跳，优雅退出 finally 时清理该键
    seen_alive_during_worker = {"alive": False, "ts_iso": None}

    def fake_worker_loop(path):
        alive, ts_iso = _admin_store.is_external_worker_alive(db_path=db_path)
        seen_alive_during_worker["alive"] = alive
        seen_alive_during_worker["ts_iso"] = ts_iso

    monkeypatch.setattr(worker, "_STOP", False)
    monkeypatch.setattr(worker, "run_worker_loop", fake_worker_loop)
    monkeypatch.setattr(worker, "dispose_all_engines", lambda: None)
    rc = worker.main(["--heartbeat-file", str(hb_file)])
    assert rc == 0
    assert seen_alive_during_worker["alive"] is True
    assert isinstance(seen_alive_during_worker["ts_iso"], str) and seen_alive_during_worker["ts_iso"]
    alive_after_exit, _ = _admin_store.is_external_worker_alive(db_path=db_path)
    assert alive_after_exit is False

    # 2. worker_heartbeat 活跃时：Web _rss_scheduler_loop 自动退让不执行 sync_rss_once()
    _admin_store.save_rss_sync_settings({"enabled": True, "interval_seconds": 30}, db_path=db_path)
    assert _admin_store.write_worker_heartbeat_db(pid=22222, db_path=db_path) is True
    web_sync_calls: list[str] = []
    monkeypatch.setattr(digest_mod, "maybe_run_scheduled_digests", lambda: {"skipped": True})

    async def _run_yield_check():
        stop_ev = asyncio.Event()
        wake_ev = asyncio.Event()
        monkeypatch.setattr(
            main_mod,
            "sync_rss_once",
            lambda: (web_sync_calls.append("ran") or {"status": "ok"}),
        )
        task = asyncio.create_task(
            main_mod._rss_scheduler_loop(
                stop_ev,
                wake_ev,
                poll_interval=0.03,
                standby_interval=0.03,
                owner_id="web:yield:1",
            )
        )
        try:
            await asyncio.sleep(0.12)
        finally:
            stop_ev.set()
            wake_ev.set()
            await asyncio.wait_for(task, timeout=2.0)

    asyncio.run(_run_yield_check())
    assert web_sync_calls == []

    # 3. 无活跃 worker 时：两个 Web Worker 竞争租约仅 1 个执行，主释放后备用自动接管
    _admin_store.clear_worker_heartbeat_db(db_path=db_path)
    assert _admin_store.acquire_or_renew_web_scheduler_lease("web:w1", ttl_seconds=90, db_path=db_path) is True
    assert _admin_store.acquire_or_renew_web_scheduler_lease("web:w2", ttl_seconds=90, db_path=db_path) is False
    # 自己续约仍返回 True
    assert _admin_store.acquire_or_renew_web_scheduler_lease("web:w1", ttl_seconds=90, db_path=db_path) is True
    # 非持有者释放不能删掉持有者的租约
    _admin_store.release_web_scheduler_lease("web:w2", db_path=db_path)
    assert _admin_store.acquire_or_renew_web_scheduler_lease("web:w2", ttl_seconds=90, db_path=db_path) is False
    # 持有者释放后，备用立即抢占接管
    _admin_store.release_web_scheduler_lease("web:w1", db_path=db_path)
    assert _admin_store.acquire_or_renew_web_scheduler_lease("web:w2", ttl_seconds=90, db_path=db_path) is True
    _admin_store.release_web_scheduler_lease("web:w2", db_path=db_path)

    # 双并发 _rss_scheduler_loop 实测：仅 1 个拿到租约执行采集；主停止释放后备用自动接管执行
    async def _run_dual_web_failover():
        stop1, wake1 = asyncio.Event(), asyncio.Event()
        stop2, wake2 = asyncio.Event(), asyncio.Event()
        first_done = asyncio.Event()
        second_done = asyncio.Event()
        loop = asyncio.get_running_loop()
        runs: list[int] = []

        def tracked_sync():
            runs.append(1)
            if len(runs) == 1:
                loop.call_soon_threadsafe(first_done.set)
            elif len(runs) == 2:
                loop.call_soon_threadsafe(second_done.set)
            return {"status": "ok"}

        monkeypatch.setattr(main_mod, "sync_rss_once", tracked_sync)
        _admin_store.save_rss_sync_settings({"enabled": True, "interval_seconds": 3600}, db_path=db_path)

        t1 = asyncio.create_task(
            main_mod._rss_scheduler_loop(
                stop1,
                wake1,
                poll_interval=0.03,
                standby_interval=0.03,
                owner_id="web:proc1",
            )
        )
        try:
            await asyncio.wait_for(first_done.wait(), timeout=2.0)
            # 启动第 2 个 Web 进程：应因租约被 proc1 持有而待命，绝不重复抓取
            t2 = asyncio.create_task(
                main_mod._rss_scheduler_loop(
                    stop2,
                    wake2,
                    poll_interval=0.03,
                    standby_interval=0.03,
                    owner_id="web:proc2",
                )
            )
            try:
                await asyncio.sleep(0.12)
                assert len(runs) == 1

                # 停止主 Web 进程（释放租约）-> 备用 Web 进程自动接管并执行新一轮采集
                stop1.set()
                wake1.set()
                await asyncio.wait_for(t1, timeout=2.0)
                await asyncio.wait_for(second_done.wait(), timeout=2.0)
                assert len(runs) == 2
            finally:
                stop2.set()
                wake2.set()
                await asyncio.wait_for(t2, timeout=2.0)
        finally:
            if not t1.done():
                stop1.set()
                wake1.set()
                await asyncio.wait_for(t1, timeout=2.0)

    asyncio.run(_run_dual_web_failover())


def test_worker_async_db_heartbeat_nonblocking_multi_instance_and_web_lease_hardening(tmp_path, monkeypatch):
    """
    P1-4 & P1-5 回归：
    1) DB 心跳写入与清理永久阻塞时，Worker 本地心跳文件持续推进且 _STOP=True 后 <=1.5s 退出；
    2) 多 Worker 实例共享 DB 心跳互不误删；
    3) 缺表/DB 异常时 acquire_or_renew_web_scheduler_lease 严格返回 False；
    4) 独立 Worker 心跳出现时，Web 续约立即失权并删除自身旧租约；
    5) 长耗时采集期间后台续约保活租约，另一 Web 无法误抢占。
    """
    import asyncio
    import threading
    import time as time_mod
    from sqlalchemy import text
    from app import admin_store as _admin_store
    from app.db import app_settings
    from app import digest as digest_mod
    from app import main as main_mod

    db_path = tmp_path / "p14_p15.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    dispose_all_engines()
    init_db(db_path)

    # 1. 多 Worker 实例隔离：两个实例写入心跳，退出清理其一后另一个仍保持 worker_alive=True
    assert _admin_store.write_worker_heartbeat_db(instance_id="worker:inst-a", pid=1001, db_path=db_path) is True
    assert _admin_store.write_worker_heartbeat_db(instance_id="worker:inst-b", pid=1002, db_path=db_path) is True
    _admin_store.clear_worker_heartbeat_db(instance_id="worker:inst-a", db_path=db_path)
    alive_b, ts_b = _admin_store.is_external_worker_alive(db_path=db_path)
    assert alive_b is True and ts_b is not None
    _admin_store.clear_worker_heartbeat_db(instance_id="worker:inst-b", db_path=db_path)
    alive_none, _ = _admin_store.is_external_worker_alive(db_path=db_path)
    assert alive_none is False

    # 2. P1-4：DB 心跳写/清永久阻塞时，本地心跳文件仍准时推进且 SIGTERM (_STOP=True) 在 <=1.5s 内退出
    hb_file = tmp_path / "blocked_db_hb.heartbeat"
    write_block = threading.Event()
    clear_block = threading.Event()
    write_entered = threading.Event()
    clear_entered = threading.Event()
    file_writes = {"count": 0}
    enough_file_writes = threading.Event()

    def blocking_write_db(**_kw):
        write_entered.set()
        write_block.wait(5.0)
        return False

    def blocking_clear_db(**_kw):
        clear_entered.set()
        clear_block.wait(5.0)

    orig_write_file = worker.write_heartbeat

    def tracked_write_file(path=None, **kw):
        res = orig_write_file(path, **kw)
        file_writes["count"] += 1
        if file_writes["count"] >= 3:
            enough_file_writes.set()
        return res

    real_sleep = time_mod.sleep
    monkeypatch.setattr(worker, "_STOP", False)
    monkeypatch.setattr(worker, "DB_HEARTBEAT_CLEAR_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(worker, "_DB_HEARTBEAT_WRITER", worker._AsyncWorkerDbHeartbeat(fast_wait_seconds=0.02))
    monkeypatch.setattr(worker, "write_worker_heartbeat_db", blocking_write_db)
    monkeypatch.setattr(worker, "clear_worker_heartbeat_db", blocking_clear_db)
    monkeypatch.setattr(worker, "write_heartbeat", tracked_write_file)
    monkeypatch.setattr(worker, "dispose_all_engines", lambda: None)
    monkeypatch.setattr(worker.signal, "signal", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        worker,
        "read_rss_sync_settings_state",
        lambda: (
            "ok",
            {
                "enabled": False,
                "interval_seconds": 120,
                "source": "db",
                "env_default_interval_seconds": 120,
                "scheduler_enabled": False,
                "updated_at": None,
            },
        ),
    )
    monkeypatch.setattr(digest_mod, "maybe_run_scheduled_digests", lambda: {"skipped": True})
    monkeypatch.setattr(worker.time, "sleep", lambda _s: real_sleep(0.003))

    worker_thread = threading.Thread(
        target=worker.main,
        args=(["--heartbeat-file", str(hb_file)],),
        daemon=True,
    )
    try:
        worker_thread.start()
        assert write_entered.wait(timeout=2.0) is True
        assert enough_file_writes.wait(timeout=3.0) is True
        assert hb_file.is_file()

        t0 = time_mod.monotonic()
        worker._STOP = True
        worker_thread.join(timeout=1.5)
        elapsed = time_mod.monotonic() - t0
        assert not worker_thread.is_alive(), "Worker 应在 <=1.5s 内退出而不被 DB 清理阻塞"
        assert elapsed <= 1.5
        # 串行收尾：释放阻塞写入后，收尾线程紧接着执行清理
        write_block.set()
        assert clear_entered.wait(timeout=1.0) is True
    finally:
        worker._STOP = True
        write_block.set()
        clear_block.set()
        worker_thread.join(timeout=2.0)
        worker._STOP = False

    # 3. P1-5：app_settings 缺表时 acquire_or_renew_web_scheduler_lease 严格返回 False
    with get_conn(db_path) as conn:
        conn.execute(text("ALTER TABLE app_settings RENAME TO app_settings_bak"))
        conn.commit()
    try:
        assert _admin_store.acquire_or_renew_web_scheduler_lease("web:missing_tbl", db_path=db_path) is False
    finally:
        with get_conn(db_path) as conn:
            conn.execute(text("ALTER TABLE app_settings_bak RENAME TO app_settings"))
            conn.commit()

    # 4. P1-5：原子 Worker 优先交接 —— Web 持有租约期间 Worker 上线，Web 续约立即返回 False 并删除自身旧租约
    assert _admin_store.acquire_or_renew_web_scheduler_lease("web:holder", ttl_seconds=90, db_path=db_path) is True
    assert _admin_store.write_worker_heartbeat_db(instance_id="worker:takeover", pid=3333, db_path=db_path) is True
    assert _admin_store.acquire_or_renew_web_scheduler_lease("web:holder", ttl_seconds=90, db_path=db_path) is False
    with get_conn(db_path) as conn:
        lease_row = conn.execute(
            select(app_settings.c.value_json).where(app_settings.c.key == _admin_store.WEB_SCHEDULER_LEASE_KEY)
        ).first()
        assert lease_row is None
    _admin_store.clear_worker_heartbeat_db(instance_id="worker:takeover", db_path=db_path)

    # 5. P1-5：长耗时采集超过租约 TTL（0.25s）时，后台续约线程持续保活租约，另一 Web 进程无法抢占
    _admin_store.save_rss_sync_settings({"enabled": True, "interval_seconds": 3600}, db_path=db_path)
    monkeypatch.setattr(digest_mod, "maybe_run_scheduled_digests", lambda: {"skipped": True})

    async def _run_long_sync_lease_renewal():
        stop_ev = asyncio.Event()
        wake_ev = asyncio.Event()
        sync_started = threading.Event()
        sync_done = asyncio.Event()
        loop = asyncio.get_running_loop()

        def slow_sync():
            sync_started.set()
            # 超过 0.25s 的租约 TTL，依赖 0.05s 后台续约线程保活
            real_sleep(0.42)
            loop.call_soon_threadsafe(sync_done.set)
            return {"status": "ok"}

        monkeypatch.setattr(main_mod, "sync_rss_once", slow_sync)
        task = asyncio.create_task(
            main_mod._rss_scheduler_loop(
                stop_ev,
                wake_ev,
                poll_interval=0.05,
                standby_interval=0.05,
                lease_ttl_seconds=0.25,
                lease_renew_interval=0.05,
                owner_id="web:long_sync_owner",
            )
        )
        try:
            assert await asyncio.to_thread(sync_started.wait, 2.0) is True
            # 等超过单次 TTL（0.32s > 0.25s），确认另一个 Web 进程仍抢不到租约（证明后台续约生效）
            await asyncio.sleep(0.32)
            assert (
                _admin_store.acquire_or_renew_web_scheduler_lease(
                    "web:challenger", ttl_seconds=0.25, db_path=db_path
                )
                is False
            )
            await asyncio.wait_for(sync_done.wait(), timeout=2.0)
        finally:
            stop_ev.set()
            wake_ev.set()
            await asyncio.wait_for(task, timeout=2.0)

    asyncio.run(_run_long_sync_lease_renewal())


def test_p14_p15_serial_heartbeat_cleanup_unified_lease_recheck_and_lease_lost_write_guard(
    tmp_path, monkeypatch
):
    """
    P1-4 & P1-5 收尾回归：
    1) _AsyncWorkerDbHeartbeat 串行收尾：在途 DB 写入阻塞期间调 clear_bounded(timeout=0.05) 准时返回，
       放行阻塞写入后收尾线程将其清理干净，绝不残留在库中；
    2) 旧 Web 在读配置期间被另一 Web 接管租约 -> 恢复后因派发前复验失败绝不调用 sync_rss_once()；
    3) 独立 Worker 在 Web 持有有效租约期间不抢占重叠，待 Web 释放后平滑接管执行；
    4) sync_rss_once(..., lease_check=lambda: False) 跳过写库与通知投递并返回 lease_lost=True。
    """
    import asyncio
    import threading
    import time as time_mod
    from app import admin_store as _admin_store
    from app import digest as digest_mod
    from app import main as main_mod
    from app import notifier as notifier_mod

    db_path = tmp_path / "p14_p15_final.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    dispose_all_engines()
    init_db(db_path)

    # 1. P1-4 收尾：在途 DB 写入被阻塞 -> clear_bounded(timeout=0.05) 准时返回 -> 放行写入后仍被收尾清理干净
    writer = worker._AsyncWorkerDbHeartbeat(fast_wait_seconds=0.01)
    write_started = threading.Event()
    release_write = threading.Event()
    orig_write_db = _admin_store.write_worker_heartbeat_db

    def delayed_real_write_db(*args, **kwargs):
        write_started.set()
        release_write.wait(5.0)
        return orig_write_db(*args, db_path=db_path, **kwargs)

    monkeypatch.setattr(worker, "write_worker_heartbeat_db", delayed_real_write_db)
    monkeypatch.setattr(
        worker,
        "clear_worker_heartbeat_db",
        lambda instance_id=None: _admin_store.clear_worker_heartbeat_db(
            instance_id=instance_id, db_path=db_path
        ),
    )
    monkeypatch.setattr(
        worker,
        "release_scheduler_lease",
        lambda owner_id: _admin_store.release_scheduler_lease(owner_id, db_path=db_path),
    )
    monkeypatch.setattr(
        worker,
        "acquire_or_renew_scheduler_lease",
        lambda owner_id, runner_type, ttl_seconds=90: _admin_store.acquire_or_renew_scheduler_lease(
            owner_id, runner_type, ttl_seconds=ttl_seconds, db_path=db_path
        ),
    )

    inst_id = "worker:race-test:01"
    assert writer.trigger(inst_id, pid=4242, now_ts=time_mod.time(), wait_seconds=0.0) is True
    assert write_started.wait(timeout=2.0) is True

    t0 = time_mod.monotonic()
    finished = writer.clear_bounded(inst_id, timeout=0.05)
    assert finished is False
    assert (time_mod.monotonic() - t0) < 0.5
    # 关闭中不再接受新写入
    assert writer.trigger(inst_id, pid=4242, now_ts=time_mod.time(), wait_seconds=0.0) is False

    # 放行延迟的在途写入并等待串行收尾线程执行完毕 -> 最终库中既无心跳也无租约
    release_write.set()
    assert writer._cleanup_thread is not None
    writer._cleanup_thread.join(timeout=2.0)
    assert not writer._cleanup_thread.is_alive()
    alive_after, _ = _admin_store.is_external_worker_alive(db_path=db_path)
    assert alive_after is False
    assert _admin_store.get_scheduler_runtime_status(db_path=db_path)["effective_runner"] == "none"

    # 2. P1-5 收尾：旧 Web 在读配置期间被另一 Web 接管租约 -> 派发前复验失败绝不调用 sync_rss_once()
    sync_calls_old_web: list[int] = []
    config_read_once = {"done": False}

    def hijack_lease_during_config_read():
        if not config_read_once["done"]:
            config_read_once["done"] = True
            # 模拟旧 Web 释放/租约过期并被另一 Web 接管
            _admin_store.release_scheduler_lease("web:old", db_path=db_path)
            assert (
                _admin_store.acquire_or_renew_scheduler_lease(
                    "web:new", "web_scheduler", ttl_seconds=90, db_path=db_path
                )
                is True
            )
        return (
            "ok",
            {
                "enabled": True,
                "interval_seconds": 30,
                "source": "db",
                "env_default_interval_seconds": 120,
                "scheduler_enabled": True,
                "updated_at": None,
            },
        )

    monkeypatch.setattr(main_mod, "read_rss_sync_settings_state", hijack_lease_during_config_read)
    monkeypatch.setattr(
        main_mod,
        "sync_rss_once",
        lambda **_kw: (sync_calls_old_web.append(1) or {"status": "ok"}),
    )
    monkeypatch.setattr(digest_mod, "maybe_run_scheduled_digests", lambda: {"skipped": True})

    async def _run_pre_dispatch_recheck():
        stop_ev = asyncio.Event()
        wake_ev = asyncio.Event()
        task = asyncio.create_task(
            main_mod._rss_scheduler_loop(
                stop_ev,
                wake_ev,
                poll_interval=0.03,
                standby_interval=0.03,
                owner_id="web:old",
            )
        )
        try:
            await asyncio.sleep(0.12)
        finally:
            stop_ev.set()
            wake_ev.set()
            await asyncio.wait_for(task, timeout=2.0)

    asyncio.run(_run_pre_dispatch_recheck())
    assert config_read_once["done"] is True
    assert sync_calls_old_web == []
    _admin_store.release_scheduler_lease("web:new", db_path=db_path)

    # 3. P1-5 收尾：独立 Worker 在 Web 持有有效租约期间不抢占重叠，待 Web 释放后平滑接管执行
    assert (
        _admin_store.acquire_or_renew_scheduler_lease(
            "web:inflight", "web_scheduler", ttl_seconds=90, db_path=db_path
        )
        is True
    )
    assert (
        _admin_store.acquire_or_renew_scheduler_lease(
            "worker:handover", "external_worker", ttl_seconds=90, db_path=db_path
        )
        is False
    )
    worker_runs: list[int] = []
    worker_ticks = {"n": 0}
    monkeypatch.setattr(worker, "_STOP", False)
    monkeypatch.setattr(
        worker,
        "read_rss_sync_settings_state",
        lambda: (
            "ok",
            {
                "enabled": True,
                "interval_seconds": 3600,
                "source": "db",
                "env_default_interval_seconds": 120,
                "scheduler_enabled": False,
                "updated_at": None,
            },
        ),
    )

    def worker_sync_stub(*, lease_check=None):
        worker_runs.append(1)
        worker._STOP = True
        return True, {"status": "ok"}

    def worker_tick_sleep(_s):
        worker_ticks["n"] += 1
        # 前 3 个 tick Web 仍持有有效租约：Worker 必须 0 次采集
        if worker_ticks["n"] == 3:
            assert worker_runs == []
            _admin_store.release_scheduler_lease("web:inflight", db_path=db_path)
        if worker_ticks["n"] > 10:
            worker._STOP = True

    monkeypatch.setattr(worker, "run_sync_iteration", worker_sync_stub)
    monkeypatch.setattr(worker, "_safe_write_heartbeat", lambda _p: None)
    monkeypatch.setattr(worker.time, "sleep", worker_tick_sleep)
    try:
        worker.run_worker_loop(tmp_path / "handover.heartbeat", instance_id="worker:handover")
    finally:
        worker._STOP = False
    assert worker_runs == [1]
    assert _admin_store.get_scheduler_runtime_status(db_path=db_path)["effective_runner"] == "external_worker"
    _admin_store.release_scheduler_lease("worker:handover", db_path=db_path)

    # 4. P1-5 收尾：sync_rss_once 收到 lease_check() == False 时跳过写库与通知投递并返回 lease_lost=True
    notify_calls: list[int] = []
    monkeypatch.setattr(
        notifier_mod,
        "dispatch_notifications",
        lambda *a, **kw: (notify_calls.append(1) or {}),
    )
    monkeypatch.setattr(
        notifier_mod,
        "retry_due_notifications",
        lambda *a, **kw: (notify_calls.append(1) or {}),
    )
    monkeypatch.setattr(
        collector,
        "_fetch_rss_response",
        lambda url, _headers: httpx.Response(200, text=SAMPLE_RSS, request=httpx.Request("GET", url)),
    )
    res_lost = collector.sync_rss_once(
        db_path=db_path,
        rss_url="https://rss.example.com/",
        lease_check=lambda: False,
    )
    assert res_lost["status"] == "ok"
    assert res_lost["lease_lost"] is True
    assert res_lost["added"] == 0
    assert notify_calls == []
    with get_conn(db_path) as conn:
        assert len(conn.execute(select(raw_posts.c.post_id)).all()) == 0


def test_round3_active_run_handoff_fencing_rollback_async_lease_block_and_digest_guard(
    tmp_path, monkeypatch
):
    """
    Round 3 四项精修回归：
    1) Web 采集期间 Worker 上线 -> Web 后台续约 (for_active_run=True) 保活租约直至当前轮次完成，
       期间 Worker 拿不到租约不重叠；Web 本轮完成后立即释放租约，Worker 平滑接管；
    2) sync_rss_once 写事务提交前租约被他人接管（generation 递增）-> 主动回滚整笔事务、未触发推送且返回 lease_lost=True；
    3) Worker 派发前租约操作永久阻塞 -> 不派发采集/简报、本地心跳文件持续刷新且 _STOP=True 后 <=1.5s 退出；
    4) 未持有统一执行租约时，Worker（含暂停期）与 Web 均跳过 maybe_run_scheduled_digests()。
    """
    import asyncio
    import threading
    import time as time_mod
    from app import admin_store as _admin_store
    from app import digest as digest_mod
    from app import main as main_mod
    from app import notifier as notifier_mod

    db_path = tmp_path / "round3_fencing.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    dispose_all_engines()
    init_db(db_path)

    # 1. Web 在途采集期间 Worker 上线 -> for_active_run=True 保活不删租约，Worker 不重叠，Web 完成后平稳交接
    _admin_store.save_rss_sync_settings({"enabled": True, "interval_seconds": 3600}, db_path=db_path)
    monkeypatch.setattr(digest_mod, "maybe_run_scheduled_digests", lambda: {"skipped": True})

    async def _run_smooth_handoff():
        stop_ev = asyncio.Event()
        wake_ev = asyncio.Event()
        in_sync = threading.Event()
        finish_sync = threading.Event()
        sync_done = asyncio.Event()
        loop = asyncio.get_running_loop()

        def long_web_sync(**_kw):
            in_sync.set()
            finish_sync.wait(5.0)
            loop.call_soon_threadsafe(sync_done.set)
            return {"status": "ok"}

        monkeypatch.setattr(main_mod, "sync_rss_once", long_web_sync)
        task = asyncio.create_task(
            main_mod._rss_scheduler_loop(
                stop_ev,
                wake_ev,
                poll_interval=0.04,
                standby_interval=0.04,
                lease_ttl_seconds=0.25,
                lease_renew_interval=0.05,
                owner_id="web:active_handoff",
            )
        )
        try:
            assert await asyncio.to_thread(in_sync.wait, 2.0) is True
            # 采集进行中 Worker 上线写入心跳
            assert _admin_store.write_worker_heartbeat_db(
                instance_id="worker:waiter", pid=8888, db_path=db_path
            ) is True
            # 等超过单次 TTL（0.32s > 0.25s），Web 的 for_active_run=True 后台续约必须持续保活，Worker 拿不到租约！
            await asyncio.sleep(0.32)
            assert (
                _admin_store.acquire_or_renew_scheduler_lease(
                    "worker:waiter", "external_worker", ttl_seconds=90, db_path=db_path
                )
                is False
            )
            assert _admin_store.get_scheduler_runtime_status(db_path=db_path)["effective_runner"] == "web_scheduler"

            # Web 本轮完成 -> 下一拍 post_role (for_active_run=False) 检测到 Worker 心跳并立即释放租约
            finish_sync.set()
            await asyncio.wait_for(sync_done.wait(), timeout=2.0)
            await asyncio.sleep(0.12)
            # Worker 立即平滑接管同一把执行租约，且 generation 严格递增！
            ok_w, gen_w = _admin_store.acquire_or_renew_scheduler_lease_with_generation(
                "worker:waiter", "external_worker", ttl_seconds=90, db_path=db_path
            )
            assert ok_w is True and gen_w is not None and gen_w >= 2
        finally:
            finish_sync.set()
            stop_ev.set()
            wake_ev.set()
            await asyncio.wait_for(task, timeout=2.0)
            _admin_store.release_scheduler_lease("worker:waiter", db_path=db_path)
            _admin_store.clear_worker_heartbeat_db(instance_id="worker:waiter", db_path=db_path)

    asyncio.run(_run_smooth_handoff())

    # 2. Fencing 提交前回滚：sync_rss_once 写事务中途租约被他人接管（generation 递增）-> 回滚不入库、不推送、lease_lost=True
    ok_a, gen_a = _admin_store.acquire_or_renew_scheduler_lease_with_generation(
        "web:fenced_a", "web_scheduler", ttl_seconds=90, db_path=db_path
    )
    assert ok_a is True and gen_a is not None

    notify_calls: list[int] = []
    monkeypatch.setattr(
        notifier_mod,
        "dispatch_notifications",
        lambda *a, **kw: (notify_calls.append(1) or {}),
    )
    monkeypatch.setattr(
        notifier_mod,
        "retry_due_notifications",
        lambda *a, **kw: (notify_calls.append(1) or {}),
    )
    monkeypatch.setattr(
        collector,
        "_fetch_rss_response",
        lambda url, _headers: httpx.Response(200, text=SAMPLE_RSS, request=httpx.Request("GET", url)),
    )

    orig_upsert = collector.upsert_posts_and_analyze
    hijacked_mid_tx = {"done": False}

    def hijack_lease_before_commit(conn, *args, **kwargs):
        stats = orig_upsert(conn, *args, **kwargs)
        # 在同一事务提交前篡改/接管 lease（模拟另一进程接管使 generation 递增）
        hijacked_mid_tx["done"] = True
        import json as _json
        from app.db import app_settings as _app_settings, dialect_insert as _dialect_insert

        new_payload = {
            "owner": "worker:hijacker",
            "runner_type": "external_worker",
            "generation": gen_a + 1,
            "ts": round(time_mod.time(), 3),
            "expires_at": round(time_mod.time() + 90.0, 3),
            "updated_at": _admin_store._now_iso(),
        }
        stmt = _dialect_insert(conn, _app_settings).values(
            key=_admin_store.SCHEDULER_LEASE_KEY,
            value_json=_json.dumps(new_payload),
            updated_at=new_payload["updated_at"],
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["key"],
            set_={"value_json": stmt.excluded.value_json, "updated_at": stmt.excluded.updated_at},
        )
        conn.execute(stmt)
        return stats

    with monkeypatch.context() as mp:
        mp.setattr(collector, "upsert_posts_and_analyze", hijack_lease_before_commit)
        res_fenced = collector.sync_rss_once(
            db_path=db_path,
            rss_url="https://rss.example.com/",
            scheduler_lease=("web:fenced_a", gen_a),
        )
    assert hijacked_mid_tx["done"] is True
    assert res_fenced["status"] == "ok"
    assert res_fenced["lease_lost"] is True
    assert res_fenced["added"] == 0
    assert notify_calls == []
    # 关键强断言：整笔写事务已回滚，raw_posts 仍为空！
    with get_conn(db_path) as conn:
        assert len(conn.execute(select(raw_posts.c.post_id)).all()) == 0
    _admin_store.release_scheduler_lease("web:fenced_a", db_path=db_path)

    # 3. P1-4 收尾：Worker 租约获取永久阻塞 -> 不派发采集/简报、本地心跳持续刷新且 _STOP=True 后 <=1.5s 退出
    lease_block = threading.Event()
    lease_entered = threading.Event()
    hb_blocked_file = tmp_path / "worker_lease_blocked.heartbeat"
    blocked_counts = {"syncs": 0, "digests": 0, "file_hbs": 0}
    enough_hbs = threading.Event()
    real_sleep = time_mod.sleep
    orig_write_hb = worker.write_heartbeat

    def blocking_lease(*_a, **_kw):
        lease_entered.set()
        lease_block.wait(5.0)
        return False

    def tracked_hb_file(path=None, **kw):
        res = orig_write_hb(path, **kw)
        blocked_counts["file_hbs"] += 1
        if blocked_counts["file_hbs"] >= 3:
            enough_hbs.set()
        return res

    with monkeypatch.context() as mp:
        mp.setattr(worker, "_STOP", False)
        mp.setattr(worker, "CONFIG_POLL_FAST_WAIT_SECONDS", 0.02)
        mp.setattr(worker, "acquire_or_renew_scheduler_lease", blocking_lease)
        mp.setattr(worker, "write_heartbeat", tracked_hb_file)
        mp.setattr(worker, "write_worker_heartbeat_db", lambda **_kw: True)
        mp.setattr(
            worker,
            "read_rss_sync_settings_state",
            lambda: (
                "ok",
                {
                    "enabled": True,
                    "interval_seconds": 60,
                    "source": "db",
                    "env_default_interval_seconds": 120,
                    "scheduler_enabled": False,
                    "updated_at": None,
                },
            ),
        )
        mp.setattr(
            worker,
            "run_sync_iteration",
            lambda **_kw: (blocked_counts.__setitem__("syncs", blocked_counts["syncs"] + 1) or True, {"status": "ok"}),
        )
        mp.setattr(
            digest_mod,
            "maybe_run_scheduled_digests",
            lambda: (blocked_counts.__setitem__("digests", blocked_counts["digests"] + 1) or {"skipped": True}),
        )
        mp.setattr(worker.time, "sleep", lambda _s: real_sleep(0.003))

        th = threading.Thread(
            target=worker.run_worker_loop,
            args=(hb_blocked_file,),
            kwargs={"instance_id": "worker:blocked_lease"},
            daemon=True,
        )
        try:
            th.start()
            assert lease_entered.wait(timeout=2.0) is True
            assert enough_hbs.wait(timeout=3.0) is True
            assert blocked_counts["syncs"] == 0
            assert blocked_counts["digests"] == 0

            t0 = time_mod.monotonic()
            worker._STOP = True
            th.join(timeout=1.5)
            assert not th.is_alive()
            assert (time_mod.monotonic() - t0) <= 1.5
        finally:
            worker._STOP = True
            lease_block.set()
            th.join(timeout=2.0)
            worker._STOP = False

    # 4. P1-5 收尾 B：未持有统一执行租约时，Worker（含暂停期）与 Web 均跳过 maybe_run_scheduled_digests()
    assert _admin_store.acquire_or_renew_scheduler_lease(
        "web:other_holder", "web_scheduler", ttl_seconds=90, db_path=db_path
    ) is True
    digest_skipped_counts = {"worker": 0, "web": 0}

    # 4a. Worker 处于暂停期且租约被他人持有 -> 绝不调用 maybe_run_scheduled_digests
    w_ticks = {"n": 0}
    with monkeypatch.context() as mp:
        mp.setattr(worker, "_STOP", False)
        mp.setattr(
            worker,
            "read_rss_sync_settings_state",
            lambda: (
                "ok",
                {
                    "enabled": False,
                    "interval_seconds": 120,
                    "source": "db",
                    "env_default_interval_seconds": 120,
                    "scheduler_enabled": False,
                    "updated_at": None,
                },
            ),
        )
        mp.setattr(worker, "_safe_write_heartbeat", lambda _p: None)
        mp.setattr(
            digest_mod,
            "maybe_run_scheduled_digests",
            lambda: (digest_skipped_counts.__setitem__("worker", digest_skipped_counts["worker"] + 1) or {"skipped": True}),
        )

        def _short_sleep(_s):
            w_ticks["n"] += 1
            if w_ticks["n"] >= 65:
                worker._STOP = True

        mp.setattr(worker.time, "sleep", _short_sleep)
        try:
            worker.run_worker_loop(tmp_path / "paused_no_lease.heartbeat", instance_id="worker:no_lease")
        finally:
            worker._STOP = False
    assert digest_skipped_counts["worker"] == 0

    # 4b. Web 处于备机态（租约被他人持有）-> 绝不调用 maybe_run_scheduled_digests
    async def _run_web_no_lease_digest_guard():
        stop_ev = asyncio.Event()
        wake_ev = asyncio.Event()
        task = asyncio.create_task(
            main_mod._rss_scheduler_loop(
                stop_ev,
                wake_ev,
                poll_interval=0.03,
                standby_interval=0.03,
                digest_interval=1.0,
                owner_id="web:standby_no_digest",
            )
        )
        try:
            await asyncio.sleep(0.12)
        finally:
            stop_ev.set()
            wake_ev.set()
            await asyncio.wait_for(task, timeout=2.0)

    with monkeypatch.context() as mp:
        mp.setattr(
            digest_mod,
            "maybe_run_scheduled_digests",
            lambda: (digest_skipped_counts.__setitem__("web", digest_skipped_counts["web"] + 1) or {"skipped": True}),
        )
        asyncio.run(_run_web_no_lease_digest_guard())
    assert digest_skipped_counts["web"] == 0
    _admin_store.release_scheduler_lease("web:other_holder", db_path=db_path)















