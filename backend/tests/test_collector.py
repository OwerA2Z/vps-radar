from __future__ import annotations

import threading
import time

import httpx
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



