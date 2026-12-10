from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import sqlite3

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app.admin_auth import create_initial_admin
from app.admin_store import (
    bump_trade_records_revision_in_conn,
    get_persisted_trade_records_revision,
    list_admin_vendors,
    update_admin_vendor,
)
from app.analyzer import get_parser_quality_report
from app.cache import api_cache
from app.collector import reparse_existing_posts, upsert_posts_and_analyze
from app.db import (
    analytics_lock_id,
    dispose_all_engines,
    get_conn,
    get_write_conn,
    init_db,
    raw_posts,
    trade_records,
)
from app.main import app
from app.service_access import invalidate_service_access_cache


def _setup_env(
    tmp_path,
    monkeypatch,
    *,
    public_mode: str = "1",
    admin_token: str = "manual-ops-token",
    cache_ttl: str = "0",
):
    db_path = tmp_path / "manual_override.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", public_mode)
    monkeypatch.setenv("ADMIN_TOKEN", admin_token)
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", cache_ttl)
    dispose_all_engines()
    invalidate_service_access_cache()
    api_cache.clear()
    init_db(db_path)
    return db_path


def _seed_sample_posts(db_path, extra_posts=None, *, is_demo: int = 0):
    now_iso = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc).isoformat()
    posts = [
        {
            "post_id": "10001",
            "title": "出 DMIT LAX.Pro.WEE 年付36.9刀 溢价80出",
            "description": "明盘 溢价80 带原邮 2026-10-01到期",
            "category": "trade",
            "creator": "seller_a",
            "link": "https://www.nodeseek.com/post-10001-1",
            "pub_date": "2026-03-08T10:00:00+00:00",
            "fetched_at": now_iso,
        },
        {
            "post_id": "10002",
            "title": "出 DMIT LAX.Pro.WEE 年付36.9刀 溢价100出",
            "description": "明盘 溢价100 2026-11-01到期",
            "category": "trade",
            "creator": "seller_b",
            "link": "https://www.nodeseek.com/post-10002-1",
            "pub_date": "2026-03-09T10:00:00+00:00",
            "fetched_at": now_iso,
        },
        {
            "post_id": "ext/2026/10003",
            "title": "出 DMIT LAX.Pro.WEE 溢价120出",
            "description": "明盘 溢价120",
            "category": "trade",
            "creator": "seller_c",
            "link": "https://www.nodeseek.com/post-10003-1",
            "pub_date": "2026-03-10T08:00:00+00:00",
            "fetched_at": now_iso,
        },
    ]
    if extra_posts:
        posts.extend(extra_posts)
    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(conn, posts, is_demo=is_demo, allow_llm=False)


def test_auth_and_admin_only_manual_meta_visibility_and_cache_isolation(tmp_path, monkeypatch):
    db_path = _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="secret-tok", cache_ttl="60")
    _seed_sample_posts(db_path)
    admin_headers = {"Authorization": "Bearer secret-tok"}

    with TestClient(app) as client:
        # 1. 非管理员调用 GET manual / PATCH override / POST reset 均返回 401
        assert client.get("/api/admin/trade-records/manual").status_code == 401
        assert (
            client.patch(
                "/api/admin/trade-records/override",
                json={"post_id": "10001", "net_premium_cny": 150},
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/admin/trade-records/reset",
                json={"post_id": "10001"},
            ).status_code
            == 401
        )

        # 2. 管理员修改价格并写备注
        r_patch = client.patch(
            "/api/admin/trade-records/override",
            json={
                "post_id": "10001",
                "net_premium_cny": 150,
                "manual_note": "正文实为溢价150",
            },
            headers=admin_headers,
        )
        assert r_patch.status_code == 200
        patched = r_patch.json()["record"]
        assert patched["manual_override"] is True
        assert patched["net_premium_cny"] == 150.0
        assert patched["manual_note"] == "正文实为溢价150"
        assert patched["manual_edited_by"] == "token"
        assert "net_premium_cny" in patched["manual_fields"]
        assert patched["parse_source"] == "rules"

        # 3. 管理员先请求 trend（写入 adm=1 缓存）-> 含 manual_* 字段、Vary 与 Cache-Control: no-store
        def _vary_tokens(resp) -> set[str]:
            return {tok.strip().lower() for tok in (resp.headers.get("vary") or "").split(",") if tok.strip()}

        r_admin_trend = client.get(
            "/api/skus/dmit:lax-pro-wee/trend?mode=real",
            headers=admin_headers,
        )
        assert r_admin_trend.status_code == 200
        assert r_admin_trend.headers.get("cache-control") == "no-store"
        assert {"authorization", "cookie"}.issubset(_vary_tokens(r_admin_trend))
        admin_recs = {r["post_id"]: r for r in r_admin_trend.json()["records"]}
        assert admin_recs["10001"]["manual_override"] is True
        assert admin_recs["10001"]["manual_note"] == "正文实为溢价150"
        assert admin_recs["10001"]["manual_edited_by"] == "token"
        assert admin_recs["10001"]["manual_edited_at"] is not None
        assert admin_recs["10002"]["manual_override"] is False

        # 4. 普通用户紧随其后请求同一 trend -> 严禁命中管理员缓存，绝不泄露任何 manual_* 字段，且带 Vary
        r_pub_trend = client.get("/api/skus/dmit:lax-pro-wee/trend?mode=real")
        assert r_pub_trend.status_code == 200
        assert {"authorization", "cookie"}.issubset(_vary_tokens(r_pub_trend))
        for rec in r_pub_trend.json()["records"]:
            assert "manual_override" not in rec
            assert "manual_fields" not in rec
            assert "manual_note" not in rec
            assert "manual_edited_by" not in rec
            assert "manual_edited_at" not in rec

        # 5. 清空缓存后普通用户先访、管理员后访 -> 管理员依然拿到完整 manual_* 元数据
        api_cache.clear()
        r_pub_first = client.get("/api/skus/dmit:lax-pro-wee/trend?mode=real")
        assert r_pub_first.status_code == 200
        assert {"authorization", "cookie"}.issubset(_vary_tokens(r_pub_first))
        assert all("manual_override" not in r for r in r_pub_first.json()["records"])

        r_admin_second = client.get(
            "/api/skus/dmit:lax-pro-wee/trend?mode=real",
            headers=admin_headers,
        )
        assert r_admin_second.status_code == 200
        assert {"authorization", "cookie"}.issubset(_vary_tokens(r_admin_second))
        assert r_admin_second.headers.get("cache-control") == "no-store"
        admin_recs_2 = {r["post_id"]: r for r in r_admin_second.json()["records"]}
        assert admin_recs_2["10001"]["manual_override"] is True


def test_rebind_unlink_mark_non_vps_and_manual_list_recovery(tmp_path, monkeypatch):
    db_path = _setup_env(tmp_path, monkeypatch, public_mode="0", admin_token="")
    _seed_sample_posts(db_path)

    with TestClient(app) as client:
        # 1. 改绑到具体 SKU（dmit:lax-pro-malibu）
        rev_before = get_persisted_trade_records_revision(db_path)
        r_rebind = client.patch(
            "/api/admin/trade-records/override",
            json={"post_id": "10001", "association_action": "rebind", "sku_key": "dmit:lax-pro-malibu"},
        )
        assert r_rebind.status_code == 200
        rec = r_rebind.json()["record"]
        assert rec["asset_type"] == "vps"
        assert rec["vendor"] == "DMIT"
        assert rec["sku_key"] == "dmit:lax-pro-malibu"
        assert "sku" in rec["manual_fields"]
        assert get_persisted_trade_records_revision(db_path) > rev_before

        # 原 SKU 少 1 条，目标 SKU 多 1 条
        old_trend = client.get("/api/skus/dmit:lax-pro-wee/trend?mode=real").json()
        new_trend = client.get("/api/skus/dmit:lax-pro-malibu/trend?mode=real").json()
        assert old_trend["sku"]["total_count"] == 2
        assert new_trend["sku"]["total_count"] == 1
        assert new_trend["records"][0]["post_id"] == "10001"

        # 2. 改绑到厂家通用项 dmit:general
        r_gen = client.patch(
            "/api/admin/trade-records/override",
            json={"post_id": "10001", "association_action": "rebind", "sku_key": "dmit:general"},
        )
        assert r_gen.status_code == 200
        gen_rec = r_gen.json()["record"]
        assert gen_rec["sku_key"] == "dmit:general"
        assert gen_rec["sku_label"] == "DMIT 通用机型"
        assert gen_rec["vendor"] == "DMIT"
        assert gen_rec["region"] == ""

        # 3. 改绑到不存在的 SKU 或已停用厂家返回 422
        assert (
            client.patch(
                "/api/admin/trade-records/override",
                json={"post_id": "10001", "association_action": "rebind", "sku_key": "nonexistent:sku"},
            ).status_code
            == 422
        )

        all_vendors = list_admin_vendors(db_path=db_path)
        target_vendor = next(v for v in all_vendors if v["vendor_id"] != "dmit" and v["skus"])
        disabled_sku_key = target_vendor["skus"][0]["sku_key"]
        update_admin_vendor(
            target_vendor["vendor_id"],
            {
                "name": target_vendor["name"],
                "display_name": target_vendor["display_name"],
                "priority": target_vendor["priority"],
                "enabled": False,
                "aliases": target_vendor["aliases"],
                "skus": target_vendor["skus"],
            },
            db_path=db_path,
        )
        assert (
            client.patch(
                "/api/admin/trade-records/override",
                json={"post_id": "10001", "association_action": "rebind", "sku_key": disabled_sku_key},
            ).status_code
            == 422
        )
        assert (
            client.patch(
                "/api/admin/trade-records/override",
                json={
                    "post_id": "10001",
                    "association_action": "rebind",
                    "sku_key": f"{target_vendor['vendor_id']}:general",
                },
            ).status_code
            == 422
        )

        # 4. 将剩余两条依次解除关联（unknown）与标记非 VPS（non_vps），使原 SKU 记录彻底归零
        r_unlink = client.patch(
            "/api/admin/trade-records/override",
            json={"post_id": "10002", "association_action": "unlink"},
        )
        assert r_unlink.status_code == 200
        u_rec = r_unlink.json()["record"]
        assert u_rec["asset_type"] == "vps"
        assert u_rec["vendor"] == "Unknown"
        assert u_rec["sku_key"] == "unknown"
        assert u_rec["sku_label"] == "未知机型"

        r_non_vps = client.patch(
            "/api/admin/trade-records/override",
            json={
                "post_id": "ext/2026/10003",
                "association_action": "mark_non_vps",
                "manual_note": "实为域名交易",
            },
        )
        assert r_non_vps.status_code == 200
        nv_rec = r_non_vps.json()["record"]
        assert nv_rec["post_id"] == "ext/2026/10003"
        assert nv_rec["asset_type"] == "non_vps"
        assert nv_rec["sku_key"] == "non_vps"
        assert nv_rec["vendor"] == "NonVPS"

        wee_empty = client.get("/api/skus/dmit:lax-pro-wee/trend?mode=real").json()
        assert wee_empty["sku"]["total_count"] == 0

        # 5. 即使原 SKU 已清空，管理员仍可通过 GET /api/admin/trade-records/manual 查到全部已校准记录（按修改时间倒序）
        r_manual = client.get("/api/admin/trade-records/manual?mode=real")
        assert r_manual.status_code == 200
        assert r_manual.headers.get("cache-control") == "private, no-store"
        manual_data = r_manual.json()
        assert manual_data["total"] == 3
        manual_ids = [item["post_id"] for item in manual_data["items"]]
        assert manual_ids == ["ext/2026/10003", "10002", "10001"]
        assert manual_data["items"][0]["asset_type"] == "non_vps"
        assert manual_data["items"][0]["title"] == "出 DMIT LAX.Pro.WEE 溢价120出"
        assert manual_data["items"][1]["sku_key"] == "unknown"
        assert manual_data["items"][2]["sku_key"] == "dmit:general"

        # 6. 从已校准记录中恢复最后一条标记非 VPS 的记录，原 SKU 走势自动恢复
        r_reset = client.post(
            "/api/admin/trade-records/reset",
            json={"post_id": "ext/2026/10003"},
        )
        assert r_reset.status_code == 200
        reset_data = r_reset.json()
        assert reset_data["post_id"] == "ext/2026/10003"
        assert reset_data["deleted"] is False
        assert reset_data["record"]["sku_key"] == "dmit:lax-pro-wee"
        assert reset_data["record"]["manual_override"] is False
        assert reset_data["record"]["manual_fields"] == []
        assert reset_data["record"]["manual_note"] is None
        assert reset_data["record"]["manual_edited_by"] is None
        assert reset_data["record"]["manual_edited_at"] is None

        wee_restored = client.get("/api/skus/dmit:lax-pro-wee/trend?mode=real").json()
        assert wee_restored["sku"]["total_count"] == 1
        assert wee_restored["records"][0]["post_id"] == "ext/2026/10003"

        r_manual_after = client.get("/api/admin/trade-records/manual?mode=real").json()
        assert r_manual_after["total"] == 2
        assert [item["post_id"] for item in r_manual_after["items"]] == ["10002", "10001"]


def test_special_post_ids_do_not_normalize_or_affect_neighboring_records(tmp_path, monkeypatch):
    db_path = _setup_env(tmp_path, monkeypatch, public_mode="0", admin_token="")
    now_iso = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc).isoformat()
    special_ids = [
        "10001/../10002",
        "foo/./bar",
        "raw%2Fid",
        "10001/reset",
    ]
    extra_posts = [
        {
            "post_id": pid,
            "title": f"出 DMIT LAX.Pro.WEE 溢价90出 [{idx}]",
            "description": "明盘 溢价90",
            "category": "trade",
            "creator": f"special_user_{idx}",
            "link": f"https://www.nodeseek.com/post-99{idx}-1",
            "pub_date": f"2026-03-10T0{idx}:00:00+00:00",
            "fetched_at": now_iso,
        }
        for idx, pid in enumerate(special_ids, start=1)
    ]
    _seed_sample_posts(db_path, extra_posts=extra_posts)

    with TestClient(app) as client:
        # 先分别修正每个含 ./../%2F//reset 的特殊 post_id
        for idx, pid in enumerate(special_ids, start=1):
            r_up = client.patch(
                "/api/admin/trade-records/override",
                json={
                    "post_id": pid,
                    "net_premium_cny": 200 + idx,
                    "manual_note": f"special-{idx}",
                },
            )
            assert r_up.status_code == 200
            rec = r_up.json()["record"]
            assert rec["post_id"] == pid
            assert rec["net_premium_cny"] == float(200 + idx)
            assert rec["manual_override"] is True

        # 显式断言相邻普通记录 10001 与 10002 丝毫未被误改
        with get_conn(db_path) as conn:
            r1 = conn.execute(select(trade_records).where(trade_records.c.post_id == "10001")).mappings().first()
            r2 = conn.execute(select(trade_records).where(trade_records.c.post_id == "10002")).mappings().first()
        assert r1["manual_override"] == 0
        assert r1["net_premium_cny"] == 80.0
        assert r2["manual_override"] == 0
        assert r2["net_premium_cny"] == 100.0

        # 同时把 10001 也设为人工校准，再逐个 reset 特殊 post_id，验证 10001 不会被 10001/reset 或 10001/../10002 误恢复
        assert (
            client.patch(
                "/api/admin/trade-records/override",
                json={"post_id": "10001", "net_premium_cny": 333.0},
            ).status_code
            == 200
        )

        for pid in special_ids:
            r_rst = client.post(
                "/api/admin/trade-records/reset",
                json={"post_id": pid},
            )
            assert r_rst.status_code == 200
            assert r_rst.json()["post_id"] == pid
            assert r_rst.json()["record"]["manual_override"] is False
            assert r_rst.json()["record"]["net_premium_cny"] == 90.0

        # 10001 仍保持人工校准 333.0，10002 仍保持 100.0
        with get_conn(db_path) as conn:
            r1_after = conn.execute(select(trade_records).where(trade_records.c.post_id == "10001")).mappings().first()
            r2_after = conn.execute(select(trade_records).where(trade_records.c.post_id == "10002")).mappings().first()
        assert r1_after["manual_override"] == 1
        assert r1_after["net_premium_cny"] == 333.0
        assert r2_after["manual_override"] == 0
        assert r2_after["net_premium_cny"] == 100.0


def test_price_and_attribute_validation_and_trend_sync(tmp_path, monkeypatch):
    db_path = _setup_env(tmp_path, monkeypatch, public_mode="0", admin_token="")
    _seed_sample_posts(db_path)

    with TestClient(app) as client:
        # 1. 修正价格（负数溢价、非负总价与残值、方向、状态、价格模式）
        r_ok = client.patch(
            "/api/admin/trade-records/override",
            json={
                "post_id": "10001",
                "price_mode": "residual_plus",
                "net_premium_cny": -25.5,
                "ask_price_cny": 200.0,
                "residual_value_cny": 225.5,
                "direction": "sell",
                "trade_status": "closed",
            },
        )
        assert r_ok.status_code == 200
        rec = r_ok.json()["record"]
        assert rec["price_mode"] == "residual_plus"
        assert rec["net_premium_cny"] == -25.5
        assert rec["ask_price_cny"] == 200.0
        assert rec["residual_value_cny"] == 225.5
        assert rec["trade_status"] == "closed"

        # 趋势散点与日中位数同步更新
        trend = client.get("/api/skus/dmit:lax-pro-wee/trend?mode=real").json()
        pt_10001 = next(p for p in trend["ask_points"] if p["post_id"] == "10001")
        assert pt_10001["value"] == -25.5
        assert pt_10001["trade_status"] == "closed"
        day_med = next(d for d in trend["ask_daily_median"] if d["date"] == "2026-03-08")
        assert day_med["median"] == -25.5

        # 2. 显式传 null 清空价格 & 传 0 净溢价
        r_clear = client.patch(
            "/api/admin/trade-records/override",
            json={
                "post_id": "10001",
                "net_premium_cny": 0,
                "ask_price_cny": None,
                "residual_value_cny": None,
            },
        )
        assert r_clear.status_code == 200
        rec2 = r_clear.json()["record"]
        assert rec2["net_premium_cny"] == 0.0
        assert rec2["ask_price_cny"] is None
        assert rec2["residual_value_cny"] is None

        # 3. 无实质变更返回 422
        assert (
            client.patch(
                "/api/admin/trade-records/override",
                json={"post_id": "10001", "net_premium_cny": 0},
            ).status_code
            == 422
        )

        # 4. 非法负数 / 布尔 / 无效枚举 / 空白 post_id 返回 422
        assert (
            client.patch(
                "/api/admin/trade-records/override",
                json={"post_id": "10001", "ask_price_cny": -10},
            ).status_code
            == 422
        )
        assert (
            client.patch(
                "/api/admin/trade-records/override",
                json={"post_id": "10001", "residual_value_cny": -1},
            ).status_code
            == 422
        )
        assert (
            client.patch(
                "/api/admin/trade-records/override",
                json={"post_id": "10001", "net_premium_cny": True},
            ).status_code
            == 422
        )
        assert (
            client.patch(
                "/api/admin/trade-records/override",
                json={"post_id": "10001", "price_mode": "invalid"},
            ).status_code
            == 422
        )
        assert (
            client.patch(
                "/api/admin/trade-records/override",
                json={"post_id": "10001", "direction": "hold"},
            ).status_code
            == 422
        )
        assert (
            client.patch(
                "/api/admin/trade-records/override",
                json={"post_id": "10001", "trade_status": "done"},
            ).status_code
            == 422
        )
        assert (
            client.patch(
                "/api/admin/trade-records/override",
                json={"post_id": "   ", "net_premium_cny": 10},
            ).status_code
            == 422
        )

        # 5. 非法 NaN 与超大整数（10**400 触发 float OverflowError）均稳定返回 422 而非 500
        r_nan = client.patch(
            "/api/admin/trade-records/override",
            content='{"post_id": "10001", "net_premium_cny": NaN}',
            headers={"Content-Type": "application/json"},
        )
        assert r_nan.status_code == 422

        huge_int_str = "1" + ("0" * 400)
        r_huge = client.patch(
            "/api/admin/trade-records/override",
            content=f'{{"post_id": "10001", "net_premium_cny": {huge_int_str}}}',
            headers={"Content-Type": "application/json"},
        )
        assert r_huge.status_code == 422

        # 6. parse_source 语义未被破坏，get_parser_quality_report 正常统计
        with get_conn(db_path) as conn:
            report = get_parser_quality_report(days=30, is_demo=0, conn=conn)
        assert report["by_source"]["rules"]["count"] >= 3


def test_atomic_trade_records_revision_across_real_and_demo_domains(tmp_path, monkeypatch):
    db_path = _setup_env(tmp_path, monkeypatch, public_mode="0", admin_token="")
    assert get_persisted_trade_records_revision(db_path) == 0

    # 1. 真实域（is_demo=0）与演示域（is_demo=1）交替写入：每次递增 +1
    with get_write_conn(db_path, lock_id=analytics_lock_id(0)) as conn_real:
        rev1 = bump_trade_records_revision_in_conn(conn_real)
    with get_write_conn(db_path, lock_id=analytics_lock_id(1)) as conn_demo:
        rev2 = bump_trade_records_revision_in_conn(conn_demo)
    assert rev1 == 1
    assert rev2 == 2
    assert get_persisted_trade_records_revision(db_path) == 2

    # 2. 跨写域并发执行多次原子递增（模拟 real 与 demo 各自持不同 advisory lock 并发提交）
    def _bump_in_domain(domain: int) -> int:
        with get_write_conn(db_path, lock_id=analytics_lock_id(domain)) as conn:
            return bump_trade_records_revision_in_conn(conn)

    domains = [0, 1, 0, 1, 0, 1, 0, 1]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_bump_in_domain, domains))

    assert len(results) == len(domains)
    assert len(set(results)) == len(domains)
    assert get_persisted_trade_records_revision(db_path) == 2 + len(domains)


def test_protection_against_upsert_and_reparse(tmp_path, monkeypatch):
    db_path = _setup_env(tmp_path, monkeypatch, public_mode="0", admin_token="")
    _seed_sample_posts(db_path)

    with TestClient(app) as client:
        # 10001：人工改价（不锁 trade_status）
        r1 = client.patch(
            "/api/admin/trade-records/override",
            json={"post_id": "10001", "net_premium_cny": 188.0, "manual_note": "锁定溢价188"},
        )
        assert r1.status_code == 200
        assert "trade_status" not in r1.json()["record"]["manual_fields"]

        # 10002：人工解除关联（unknown）且锁定 trade_status="active"
        r2 = client.patch(
            "/api/admin/trade-records/override",
            json={
                "post_id": "10002",
                "association_action": "unlink",
                "net_premium_cny": 66.0,
            },
        )
        assert r2.status_code == 200
        assert (
            client.patch(
                "/api/admin/trade-records/override",
                json={"post_id": "10002", "trade_status": "closed"},
            ).status_code
            == 200
        )
        r2c = client.patch(
            "/api/admin/trade-records/override",
            json={"post_id": "10002", "trade_status": "active"},
        )
        assert r2c.status_code == 200
        assert "trade_status" in r2c.json()["record"]["manual_fields"]

    # 1. upsert_posts_and_analyze 模拟原帖编辑：
    now_iso = datetime(2026, 3, 11, 12, 0, tzinfo=timezone.utc).isoformat()
    edited_posts = [
        {
            "post_id": "10001",
            "title": "【已出】出 BandwagonHost The Plan 溢价500出",
            "description": "已出封帖 溢价500",
            "category": "trade",
            "creator": "seller_a",
            "link": "https://www.nodeseek.com/post-10001-1",
            "pub_date": "2026-03-08T10:00:00+00:00",
            "fetched_at": now_iso,
        },
        {
            "post_id": "10002",
            "title": "已出，今天天气不错聊聊天",
            "description": "删帖水一下",
            "category": "daily",
            "creator": "seller_b",
            "link": "https://www.nodeseek.com/post-10002-1",
            "pub_date": "2026-03-09T10:00:00+00:00",
            "fetched_at": now_iso,
        },
    ]
    with get_conn(db_path) as conn:
        up_stats = upsert_posts_and_analyze(conn, edited_posts, is_demo=0, allow_llm=False)
        assert up_stats["skipped_manual"] == 2
        row1 = conn.execute(select(trade_records).where(trade_records.c.post_id == "10001")).mappings().first()
        row2 = conn.execute(select(trade_records).where(trade_records.c.post_id == "10002")).mappings().first()

    assert row1 is not None
    assert row1["sku_key"] == "dmit:lax-pro-wee"
    assert row1["net_premium_cny"] == 188.0
    assert row1["trade_status"] == "closed"
    assert row1["manual_override"] == 1

    assert row2 is not None
    assert row2["sku_key"] == "unknown"
    assert row2["net_premium_cny"] == 66.0
    assert row2["trade_status"] == "active"
    assert row2["manual_override"] == 1

    # 2. reparse_existing_posts(scope="all") 与 scope="unknown" 均跳过人工校准记录
    rep_all = reparse_existing_posts(db_path=db_path, is_demo=0, allow_llm=False, scope="all")
    assert rep_all["skipped_manual"] == 2

    rep_unknown = reparse_existing_posts(db_path=db_path, is_demo=0, allow_llm=False, scope="unknown")
    assert rep_unknown["skipped_manual"] >= 1

    with get_conn(db_path) as conn:
        row1_after = conn.execute(select(trade_records).where(trade_records.c.post_id == "10001")).mappings().first()
        row2_after = conn.execute(select(trade_records).where(trade_records.c.post_id == "10002")).mappings().first()
    assert row1_after["net_premium_cny"] == 188.0
    assert row1_after["sku_key"] == "dmit:lax-pro-wee"
    assert row2_after is not None
    assert row2_after["sku_key"] == "unknown"
    assert row2_after["net_premium_cny"] == 66.0


def test_reset_deletes_when_reparsed_as_non_trade_and_404_cases(tmp_path, monkeypatch):
    db_path = _setup_env(tmp_path, monkeypatch, public_mode="0", admin_token="")
    _seed_sample_posts(db_path)

    with TestClient(app) as client:
        assert (
            client.patch(
                "/api/admin/trade-records/override",
                json={"post_id": "10002", "net_premium_cny": 99.0},
            ).status_code
            == 200
        )
        with get_conn(db_path) as conn:
            conn.execute(
                update(raw_posts)
                .where(raw_posts.c.post_id == "10002")
                .values(title="今天下雨了", description="随便聊聊天气", category="daily")
            )

        r_reset = client.post(
            "/api/admin/trade-records/reset",
            json={"post_id": "10002"},
        )
        assert r_reset.status_code == 200
        data = r_reset.json()
        assert data["deleted"] is True
        assert data["record"] is None

        # 再次 reset 或 PATCH 不存在的记录返回 404
        assert (
            client.post(
                "/api/admin/trade-records/reset",
                json={"post_id": "10002"},
            ).status_code
            == 404
        )
        assert (
            client.patch(
                "/api/admin/trade-records/override",
                json={"post_id": "not-exist", "net_premium_cny": 10},
            ).status_code
            == 404
        )


def test_legacy_db_idempotent_column_migration_and_service_access_registration(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", "0")
    monkeypatch.setenv("ADMIN_TOKEN", "")
    dispose_all_engines()
    invalidate_service_access_cache()
    api_cache.clear()

    conn_raw = sqlite3.connect(str(db_path))
    conn_raw.execute(
        """
        CREATE TABLE trade_records (
            post_id VARCHAR(120) PRIMARY KEY,
            creator VARCHAR(128) NOT NULL,
            direction VARCHAR(16) NOT NULL DEFAULT 'unknown',
            trade_status VARCHAR(16) NOT NULL DEFAULT 'active',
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
    conn_raw.execute(
        """
        INSERT INTO trade_records (post_id, creator, pub_date)
        VALUES ('legacy-1', 'old_user', '2026-03-01T00:00:00+00:00')
        """
    )
    conn_raw.commit()
    conn_raw.close()

    init_db(db_path)
    init_db(db_path)

    with get_conn(db_path) as conn:
        row = conn.execute(select(trade_records).where(trade_records.c.post_id == "legacy-1")).mappings().first()
    assert row is not None
    assert row["manual_override"] == 0
    assert row["manual_fields_json"] == "[]"
    assert row["manual_note"] is None
    assert row["manual_edited_by"] is None
    assert row["manual_edited_at"] is None

    # 验证 service_access 纳管为固定动作路径
    with TestClient(app) as client:
        snap = client.get("/api/admin/settings/services").json()
    routes_by_key = {(r["method"], r["path"]): r for r in snap["routes"]}
    manual_route = routes_by_key.get(("GET", "/api/admin/trade-records/manual"))
    patch_route = routes_by_key.get(("PATCH", "/api/admin/trade-records/override"))
    reset_route = routes_by_key.get(("POST", "/api/admin/trade-records/reset"))
    for rt in (manual_route, patch_route, reset_route):
        assert rt is not None
        assert rt["module_id"] == "trends"
        assert rt["default_access"] == "admin_only"
        assert rt["min_access"] == "admin_only"
    assert ("PATCH", "/api/admin/trade-records/{post_id:path}") not in routes_by_key
    assert ("POST", "/api/admin/trade-records/{post_id:path}/reset") not in routes_by_key


def test_session_cookie_admin_records_username_as_manual_edited_by(tmp_path, monkeypatch):
    db_path = _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="")
    _seed_sample_posts(db_path)
    create_initial_admin("radar_boss", "StrongPass#2026", db_path=db_path)

    with TestClient(app) as client:
        r_login = client.post(
            "/api/admin/auth/login",
            json={"username": "radar_boss", "password": "StrongPass#2026"},
        )
        assert r_login.status_code == 200

        r_no_csrf = client.patch(
            "/api/admin/trade-records/override",
            json={"post_id": "10001", "net_premium_cny": 135},
        )
        assert r_no_csrf.status_code == 403

        r_ok = client.patch(
            "/api/admin/trade-records/override",
            json={"post_id": "10001", "net_premium_cny": 135},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["record"]["manual_edited_by"] == "radar_boss"


def test_manual_list_server_pagination_and_search_beyond_200_records(tmp_path, monkeypatch):
    db_path = _setup_env(tmp_path, monkeypatch, public_mode="0", admin_token="")
    base_dt = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    total_count = 205
    target_pid = "manual-old-nonvps-001"

    raw_rows = []
    tr_rows = []
    for idx in range(total_count):
        ts = (base_dt + timedelta(minutes=idx)).isoformat()
        if idx == 0:
            # 最早编辑的第 1 条（倒序排列后位于第 205 位，落在第 201+ 位之后），被标为 non_vps
            pid = target_pid
            raw_rows.append(
                {
                    "post_id": pid,
                    "title": "出 DMIT LAX.Pro.WEE 年付36.9刀 溢价88出",
                    "description": "明盘 溢价88 带原邮",
                    "category": "trade",
                    "creator": "old_target_author",
                    "link": f"https://www.nodeseek.com/post-{pid}-1",
                    "pub_date": ts,
                    "fetched_at": ts,
                    "is_demo": 0,
                }
            )
            tr_rows.append(
                {
                    "post_id": pid,
                    "creator": "old_target_author",
                    "direction": "sell",
                    "trade_status": "active",
                    "asset_type": "non_vps",
                    "vendor": "NonVPS",
                    "sku_key": "non_vps",
                    "sku_label": "非 VPS 交易",
                    "region": "",
                    "price_mode": "premium",
                    "ask_price_cny": None,
                    "renew_price": None,
                    "renew_currency": None,
                    "billing_cycle": None,
                    "expire_date": None,
                    "residual_value_cny": None,
                    "net_premium_cny": 88.0,
                    "transfer_type": "",
                    "parse_source": "rules",
                    "confidence": 0.9,
                    "pub_date": ts,
                    "is_demo": 0,
                    "manual_override": 1,
                    "manual_fields_json": '["sku"]',
                    "manual_note": "误标非VPS历史记录",
                    "manual_edited_by": "admin",
                    "manual_edited_at": ts,
                }
            )
        else:
            pid = f"manual-rec-{idx:04d}"
            raw_rows.append(
                {
                    "post_id": pid,
                    "title": f"出 DMIT LAX.Pro.MALIBU 溢价{100 + idx}出",
                    "description": f"明盘 溢价{100 + idx}",
                    "category": "trade",
                    "creator": f"user_{idx}",
                    "link": f"https://www.nodeseek.com/post-{idx}-1",
                    "pub_date": ts,
                    "fetched_at": ts,
                    "is_demo": 0,
                }
            )
            tr_rows.append(
                {
                    "post_id": pid,
                    "creator": f"user_{idx}",
                    "direction": "sell",
                    "trade_status": "active",
                    "asset_type": "vps",
                    "vendor": "DMIT",
                    "sku_key": "dmit:lax-pro-malibu",
                    "sku_label": "LAX.Pro.MALIBU",
                    "region": "US-LAX",
                    "price_mode": "premium",
                    "ask_price_cny": None,
                    "renew_price": None,
                    "renew_currency": None,
                    "billing_cycle": None,
                    "expire_date": None,
                    "residual_value_cny": None,
                    "net_premium_cny": float(100 + idx),
                    "transfer_type": "",
                    "parse_source": "rules",
                    "confidence": 0.9,
                    "pub_date": ts,
                    "is_demo": 0,
                    "manual_override": 1,
                    "manual_fields_json": '["net_premium_cny"]',
                    "manual_note": None,
                    "manual_edited_by": "admin",
                    "manual_edited_at": ts,
                }
            )

    with get_conn(db_path) as conn:
        conn.execute(raw_posts.insert(), raw_rows)
        conn.execute(trade_records.insert(), tr_rows)

    with TestClient(app) as client:
        # 1. 默认首页（limit=50, offset=0）及最大单页（limit=200, offset=0）均不包含第 205 位的旧记录
        r_page1 = client.get("/api/admin/trade-records/manual?mode=real")
        assert r_page1.status_code == 200
        d1 = r_page1.json()
        assert d1["total"] == 205
        assert d1["limit"] == 50
        assert d1["offset"] == 0
        assert d1["has_more"] is True
        assert len(d1["items"]) == 50
        assert all(it["post_id"] != target_pid for it in d1["items"])

        r_first_200 = client.get("/api/admin/trade-records/manual?mode=real&limit=200&offset=0")
        assert r_first_200.status_code == 200
        d200 = r_first_200.json()
        assert d200["total"] == 205
        assert d200["has_more"] is True
        assert len(d200["items"]) == 200
        assert all(it["post_id"] != target_pid for it in d200["items"])

        # 2. 通过服务端 offset=200 翻页命中第 201~205 条（包含目标旧记录）
        r_tail = client.get("/api/admin/trade-records/manual?mode=real&limit=50&offset=200")
        assert r_tail.status_code == 200
        dtail = r_tail.json()
        assert dtail["total"] == 205
        assert dtail["offset"] == 200
        assert dtail["has_more"] is False
        assert len(dtail["items"]) == 5
        assert dtail["items"][-1]["post_id"] == target_pid
        assert dtail["items"][-1]["asset_type"] == "non_vps"

        # 3. 通过服务端搜索 q=<post_id>（以及 category=non_vps）直接精准命中第 205 位记录
        r_search = client.get(
            f"/api/admin/trade-records/manual?mode=real&category=non_vps&q={target_pid.upper()}"
        )
        assert r_search.status_code == 200
        ds = r_search.json()
        assert ds["total"] == 1
        assert ds["has_more"] is False
        assert len(ds["items"]) == 1
        assert ds["items"][0]["post_id"] == target_pid

        # 4. 恢复自动解析后，该记录离开人工校准清单并重新回到 dmit:lax-pro-wee 趋势
        assert client.get("/api/skus/dmit:lax-pro-wee/trend?mode=real").json()["sku"]["total_count"] == 0

        r_reset = client.post("/api/admin/trade-records/reset", json={"post_id": target_pid})
        assert r_reset.status_code == 200
        assert r_reset.json()["deleted"] is False
        assert r_reset.json()["record"]["sku_key"] == "dmit:lax-pro-wee"
        assert r_reset.json()["record"]["manual_override"] is False

        r_search_after = client.get(
            f"/api/admin/trade-records/manual?mode=real&category=non_vps&q={target_pid}"
        ).json()
        assert r_search_after["total"] == 0
        assert r_search_after["items"] == []

        r_trend_after = client.get("/api/skus/dmit:lax-pro-wee/trend?mode=real").json()
        assert r_trend_after["sku"]["total_count"] == 1
        assert r_trend_after["records"][0]["post_id"] == target_pid
