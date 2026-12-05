from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import inspect, select, update

from app.analyzer import (
    _compute_sku_sell_medians,
    compute_trader_scores,
    get_sku_trend,
    list_skus,
    recompute_analytics,
)
from app.collector import upsert_posts_and_analyze
from app.db import alerts, flip_pairs, get_conn, get_engine, init_db, raw_posts, trade_records, trader_scores


def test_flip_pair_no_duplicate_and_30d_limit(tmp_path):
    db_path = tmp_path / "flip.db"
    init_db(db_path)

    base = datetime(2026, 4, 1, 10, 0, tzinfo=timezone.utc)
    posts = [
        {
            "post_id": "p1",
            "creator": "flipper",
            "category": "trade",
            "pub_date": base.isoformat(),
            "title": "【收】DMIT LAX.EB.WEE 溢价80收",
            "description": "",
        },
        {
            "post_id": "p2",
            "creator": "flipper",
            "category": "trade",
            "pub_date": (base + timedelta(days=5)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价180出",
            "description": "",
        },
        {
            "post_id": "p3",
            "creator": "flipper",
            "category": "trade",
            "pub_date": (base + timedelta(days=8)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价210出",
            "description": "",
        },
        {
            "post_id": "p4",
            "creator": "slow_holder",
            "category": "trade",
            "pub_date": base.isoformat(),
            "title": "【收】搬瓦工 BiggerBox Pro 溢价90收",
            "description": "",
        },
        {
            "post_id": "p5",
            "creator": "slow_holder",
            "category": "trade",
            "pub_date": (base + timedelta(days=35)).isoformat(),
            "title": "【出】搬瓦工 BiggerBox Pro 溢价220出",
            "description": "",
        },
    ]

    with get_conn(db_path) as conn:
        stats = upsert_posts_and_analyze(conn, posts, is_demo=0, allow_llm=False)
        assert stats["flip_pairs"] == 1

        flips = conn.execute(select(flip_pairs).where(flip_pairs.c.is_demo == 0)).mappings().all()
        assert len(flips) == 1
        assert flips[0]["creator"] == "flipper"
        assert flips[0]["buy_post_id"] == "p1"
        assert flips[0]["sell_post_id"] == "p2"
        assert flips[0]["profit_cny"] == 100.0
        assert flips[0]["hold_days"] == 5.0

        # 验证物化表 trader_scores 已写入
        mat_rows = conn.execute(select(trader_scores).where(trader_scores.c.is_demo == 0)).mappings().all()
        assert len(mat_rows) == 2

        scores = compute_trader_scores(conn, mode="real")
        by_user = {s["creator"]: s for s in scores}
        assert by_user["flipper"]["score"] > by_user["slow_holder"]["score"]
        assert "同机低收高出" in by_user["flipper"]["tags"]
        assert "短期快转" in by_user["flipper"]["tags"]


def test_alert_read_state_preserved_on_recompute(tmp_path):
    db_path = tmp_path / "alerts.db"
    init_db(db_path)

    base = datetime(2026, 4, 1, 10, 0, tzinfo=timezone.utc)
    posts = [
        {
            "post_id": "a1",
            "creator": "trader_x",
            "category": "trade",
            "pub_date": base.isoformat(),
            "title": "【收】VMISS LA.9929 溢价20收",
            "description": "",
        },
        {
            "post_id": "a2",
            "creator": "trader_x",
            "category": "trade",
            "pub_date": (base + timedelta(days=2)).isoformat(),
            "title": "【出】VMISS LA.9929 溢价140出",
            "description": "",
        },
    ]

    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(conn, posts, is_demo=0, allow_llm=False)
        alert_id = conn.execute(
            select(alerts.c.id).where(alerts.c.alert_type == "flip_loop")
        ).scalar_one()
        conn.execute(update(alerts).where(alerts.c.id == alert_id).values(is_read=1))

        recompute_analytics(conn, is_demo=0)
        is_read_after = conn.execute(
            select(alerts.c.is_read).where(alerts.c.id == alert_id)
        ).scalar_one()
        assert is_read_after == 1


def test_sku_trend_aggregation(tmp_path):
    db_path = tmp_path / "trend.db"
    init_db(db_path)

    posts = [
        {
            "post_id": "t1",
            "creator": "u1",
            "category": "trade",
            "pub_date": "2026-04-01T08:00:00+00:00",
            "title": "【出】DMIT LAX.EB.WEE 溢价100出",
            "description": "",
        },
        {
            "post_id": "t2",
            "creator": "u2",
            "category": "trade",
            "pub_date": "2026-04-01T14:00:00+00:00",
            "title": "【出】DMIT LAX.EB.WEE 溢价140出",
            "description": "",
        },
        {
            "post_id": "t3",
            "creator": "u3",
            "category": "trade",
            "pub_date": "2026-04-01T15:00:00+00:00",
            "title": "【收】DMIT LAX.EB.WEE 溢价90收",
            "description": "",
        },
    ]
    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(conn, posts, is_demo=0, allow_llm=False)
        trend = get_sku_trend(conn, "dmit:lax-eb-wee", mode="real", metric="net_premium")
        assert trend["timezone"] == "Asia/Shanghai"
        assert len(trend["ask_points"]) == 2
        assert len(trend["bid_points"]) == 1
        assert trend["ask_daily_median"] == [
            {
                "date": "2026-04-01",
                "midday_iso": "2026-04-01T12:00:00+08:00",
                "median": 120.0,
                "count": 2,
            }
        ]
        assert trend["bid_daily_median"] == [
            {
                "date": "2026-04-01",
                "midday_iso": "2026-04-01T12:00:00+08:00",
                "median": 90.0,
                "count": 1,
            }
        ]


def test_sku_trend_beijing_timezone_day_boundary_and_invalid_tz_fallback(tmp_path, monkeypatch):
    db_path = tmp_path / "trend_tz.db"
    init_db(db_path)

    # 2026-04-01T17:30:00+00:00 == 北京时间 2026-04-02T01:30:00+08:00
    # 2026-04-02T03:00:00+00:00 == 北京时间 2026-04-02T11:00:00+08:00
    posts = [
        {
            "post_id": "tz1",
            "creator": "night_owl",
            "category": "trade",
            "pub_date": "2026-04-01T17:30:00+00:00",
            "title": "【出】DMIT LAX.EB.WEE 溢价100出",
            "description": "",
        },
        {
            "post_id": "tz2",
            "creator": "day_trader",
            "category": "trade",
            "pub_date": "2026-04-02T03:00:00+00:00",
            "title": "【出】DMIT LAX.EB.WEE 溢价160出",
            "description": "",
        },
    ]

    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(conn, posts, is_demo=0, allow_llm=False)

        # 默认 Asia/Shanghai：北京时间 00:00-08:00 归入 2026-04-02 而非 2026-04-01
        monkeypatch.delenv("DISPLAY_TIMEZONE", raising=False)
        trend_cn = get_sku_trend(conn, "dmit:lax-eb-wee", mode="real", metric="net_premium")
        assert trend_cn["timezone"] == "Asia/Shanghai"
        assert [p["date"] for p in trend_cn["ask_points"]] == ["2026-04-02", "2026-04-02"]
        assert trend_cn["ask_daily_median"] == [
            {
                "date": "2026-04-02",
                "midday_iso": "2026-04-02T12:00:00+08:00",
                "median": 130.0,
                "count": 2,
            }
        ]

        # 显式切换为 UTC 时拆分到两天且 midday_iso 带 +00:00
        monkeypatch.setenv("DISPLAY_TIMEZONE", "UTC")
        trend_utc = get_sku_trend(conn, "dmit:lax-eb-wee", mode="real", metric="net_premium")
        assert trend_utc["timezone"] == "UTC"
        assert trend_utc["ask_daily_median"] == [
            {
                "date": "2026-04-01",
                "midday_iso": "2026-04-01T12:00:00+00:00",
                "median": 100.0,
                "count": 1,
            },
            {
                "date": "2026-04-02",
                "midday_iso": "2026-04-02T12:00:00+00:00",
                "median": 160.0,
                "count": 1,
            },
        ]

        # 非法 DISPLAY_TIMEZONE 安全回退 Asia/Shanghai (+08:00)，不抛异常
        monkeypatch.setenv("DISPLAY_TIMEZONE", "Mars/Invalid_Zone")
        trend_fallback = get_sku_trend(conn, "dmit:lax-eb-wee", mode="real", metric="net_premium")
        assert trend_fallback["timezone"] == "Asia/Shanghai"
        assert len(trend_fallback["ask_daily_median"]) == 1
        assert trend_fallback["ask_daily_median"][0]["date"] == "2026-04-02"
        assert trend_fallback["ask_daily_median"][0]["midday_iso"] == "2026-04-02T12:00:00+08:00"


def test_general_sku_excluded_from_flips_medians_and_price_alerts_but_visible_in_list(tmp_path):
    db_path = tmp_path / "general_exclude.db"
    init_db(db_path)

    base = datetime(2026, 4, 1, 10, 0, tzinfo=timezone.utc)
    posts = [
        # 同用户在 dmit:general 上先收后出且有巨大价差 -> 不应形成 flip_pairs
        {
            "post_id": "g1",
            "creator": "gen_trader",
            "category": "trade",
            "pub_date": base.isoformat(),
            "title": "【收】DMIT 某未收录机型A 溢价20收",
            "description": "大妈老款机器",
        },
        {
            "post_id": "g2",
            "creator": "gen_trader",
            "category": "trade",
            "pub_date": (base + timedelta(days=2)).isoformat(),
            "title": "【出】DMIT 某未收录机型B 溢价300出",
            "description": "大妈高配机器",
        },
        {
            "post_id": "g3",
            "creator": "other_seller",
            "category": "trade",
            "pub_date": (base + timedelta(days=3)).isoformat(),
            "title": "【出】DMIT 某未收录机型C 溢价30出",
            "description": "大妈入门机器",
        },
    ]

    with get_conn(db_path) as conn:
        stats = upsert_posts_and_analyze(conn, posts, is_demo=0, allow_llm=False)
        assert stats["flip_pairs"] == 0

        flips = conn.execute(select(flip_pairs)).mappings().all()
        assert len(flips) == 0

        medians = _compute_sku_sell_medians(conn, trade_records.c.is_demo == 0)
        assert "dmit:general" not in medians

        price_alerts = conn.execute(
            select(alerts).where(alerts.c.alert_type.in_(["price_spike", "bargain_drop"]))
        ).mappings().all()
        assert len(price_alerts) == 0

        # dmit:general 仍可在 SKU 列表与趋势页展示
        skus = list_skus(conn, mode="real")
        assert any(s["sku_key"] == "dmit:general" for s in skus)
        trend = get_sku_trend(conn, "dmit:general", mode="real")
        assert trend["sku"]["total_count"] == 3


def test_sku_trend_days_window_limit_and_composite_index(tmp_path):
    db_path = tmp_path / "trend_window.db"
    init_db(db_path)

    # 校验复合索引已创建
    engine = get_engine(db_path)
    idx_names = {idx["name"] for idx in inspect(engine).get_indexes("trade_records")}
    assert "idx_trade_demo_asset_dir_pub" in idx_names

    latest = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    posts = [
        {
            "post_id": "w1",
            "creator": "u1",
            "category": "trade",
            "pub_date": (latest - timedelta(days=150)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价60出",
            "description": "",
        },
        {
            "post_id": "w2",
            "creator": "u2",
            "category": "trade",
            "pub_date": (latest - timedelta(days=20)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价100出",
            "description": "",
        },
        {
            "post_id": "w3",
            "creator": "u3",
            "category": "trade",
            "pub_date": (latest - timedelta(days=10)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价120出",
            "description": "",
        },
        {
            "post_id": "w4",
            "creator": "u4",
            "category": "trade",
            "pub_date": latest.isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价140出",
            "description": "",
        },
    ]

    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(conn, posts, is_demo=0, allow_llm=False)

        # 默认 days=90 排除 150 天前的 w1
        t90 = get_sku_trend(conn, "dmit:lax-eb-wee", mode="real", days=90, limit=500)
        assert [p["post_id"] for p in t90["ask_points"]] == ["w2", "w3", "w4"]

        # days=0 返回全量 4 条
        t_all = get_sku_trend(conn, "dmit:lax-eb-wee", mode="real", days=0, limit=500)
        assert [p["post_id"] for p in t_all["ask_points"]] == ["w1", "w2", "w3", "w4"]

        # limit=2 截取最新 2 条并保持时间升序
        t_lim = get_sku_trend(conn, "dmit:lax-eb-wee", mode="real", days=0, limit=2)
        assert [p["post_id"] for p in t_lim["ask_points"]] == ["w3", "w4"]


def test_unregistered_or_mismatched_sku_excluded_from_analytics_and_list_skus_uses_latest_meta(tmp_path):
    db_path = tmp_path / "unreg_sku.db"
    init_db(db_path)

    base = datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc)
    with get_conn(db_path) as conn:
        # 构造原始帖子和含臆造 SKU + 跨商家错配 SKU 的交易记录
        conn.execute(
            raw_posts.insert(),
            [
                {
                    "post_id": "u1",
                    "title": "买臆造机",
                    "description": "",
                    "category": "trade",
                    "creator": "fake_flipper",
                    "link": "https://www.nodeseek.com/post-u1-1",
                    "pub_date": base.isoformat(),
                    "fetched_at": base.isoformat(),
                    "is_demo": 0,
                },
                {
                    "post_id": "u2",
                    "title": "卖臆造机",
                    "description": "",
                    "category": "trade",
                    "creator": "fake_flipper",
                    "link": "https://www.nodeseek.com/post-u2-1",
                    "pub_date": (base + timedelta(days=2)).isoformat(),
                    "fetched_at": (base + timedelta(days=2)).isoformat(),
                    "is_demo": 0,
                },
                {
                    "post_id": "u3",
                    "title": "卖臆造机低价",
                    "description": "",
                    "category": "trade",
                    "creator": "other_u",
                    "link": "https://www.nodeseek.com/post-u3-1",
                    "pub_date": (base + timedelta(days=3)).isoformat(),
                    "fetched_at": (base + timedelta(days=3)).isoformat(),
                    "is_demo": 0,
                },
                {
                    "post_id": "m1",
                    "title": "错配商家买",
                    "description": "",
                    "category": "trade",
                    "creator": "mismatch_u",
                    "link": "https://www.nodeseek.com/post-m1-1",
                    "pub_date": base.isoformat(),
                    "fetched_at": base.isoformat(),
                    "is_demo": 0,
                },
                {
                    "post_id": "m2",
                    "title": "错配商家卖",
                    "description": "",
                    "category": "trade",
                    "creator": "mismatch_u",
                    "link": "https://www.nodeseek.com/post-m2-1",
                    "pub_date": (base + timedelta(days=1)).isoformat(),
                    "fetched_at": (base + timedelta(days=1)).isoformat(),
                    "is_demo": 0,
                },
            ],
        )
        conn.execute(
            trade_records.insert(),
            [
                {
                    "post_id": "u1",
                    "creator": "fake_flipper",
                    "direction": "buy",
                    "asset_type": "vps",
                    "vendor": "DMIT",
                    "sku_key": "dmit:hallucinated-999",
                    "sku_label": "Old Label ZZZ",
                    "region": "ZZZ",
                    "price_mode": "premium",
                    "net_premium_cny": 10.0,
                    "pub_date": base.isoformat(),
                    "is_demo": 0,
                },
                {
                    "post_id": "u2",
                    "creator": "fake_flipper",
                    "direction": "sell",
                    "asset_type": "vps",
                    "vendor": "DMIT",
                    "sku_key": "dmit:hallucinated-999",
                    "sku_label": "Latest Label AAA",
                    "region": "LAX",
                    "price_mode": "premium",
                    "net_premium_cny": 300.0,
                    "pub_date": (base + timedelta(days=2)).isoformat(),
                    "is_demo": 0,
                },
                {
                    "post_id": "u3",
                    "creator": "other_u",
                    "direction": "sell",
                    "asset_type": "vps",
                    "vendor": "DMIT",
                    "sku_key": "dmit:hallucinated-999",
                    "sku_label": "Latest Label AAA",
                    "region": "LAX",
                    "price_mode": "premium",
                    "net_premium_cny": 20.0,
                    "pub_date": (base + timedelta(days=3)).isoformat(),
                    "is_demo": 0,
                },
                # 跨商家错配：vendor 为 BandwagonHost，sku_key 却是 dmit:lax-eb-wee
                {
                    "post_id": "m1",
                    "creator": "mismatch_u",
                    "direction": "buy",
                    "asset_type": "vps",
                    "vendor": "BandwagonHost",
                    "sku_key": "dmit:lax-eb-wee",
                    "sku_label": "错配机型",
                    "region": "LAX",
                    "price_mode": "premium",
                    "net_premium_cny": 20.0,
                    "pub_date": base.isoformat(),
                    "is_demo": 0,
                },
                {
                    "post_id": "m2",
                    "creator": "mismatch_u",
                    "direction": "sell",
                    "asset_type": "vps",
                    "vendor": "BandwagonHost",
                    "sku_key": "dmit:lax-eb-wee",
                    "sku_label": "错配机型",
                    "region": "LAX",
                    "price_mode": "premium",
                    "net_premium_cny": 250.0,
                    "pub_date": (base + timedelta(days=1)).isoformat(),
                    "is_demo": 0,
                },
            ],
        )

        res = recompute_analytics(conn, is_demo=0)
        assert res["flip_pairs"] == 0
        assert _compute_sku_sell_medians(conn, trade_records.c.is_demo == 0) == {}
        price_alerts = conn.execute(
            select(alerts).where(alerts.c.alert_type.in_(["price_spike", "bargain_drop"]))
        ).mappings().all()
        assert len(price_alerts) == 0

        # list_skus 应按最新行（pub_date DESC）取展示元数据，而不是字典序 MAX("Old Label ZZZ")
        skus = list_skus(conn, mode="real")
        target = next(s for s in skus if s["sku_key"] == "dmit:hallucinated-999")
        assert target["sku_label"] == "Latest Label AAA"
        assert target["region"] == "LAX"


