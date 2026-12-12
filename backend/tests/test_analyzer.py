from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import inspect, select, update

from app.analyzer import (
    _compute_sku_sell_medians,
    _market_pulse,
    market_offers,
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

        # dmit:general 仍可在 SKU 列表与趋势页展示，但明确不参与预警基准（ineligible）
        skus = list_skus(conn, mode="real")
        gen_sku = next(s for s in skus if s["sku_key"] == "dmit:general")
        assert gen_sku["baseline_fallback"] == "ineligible"
        assert gen_sku["baseline_sample_count"] == 0
        assert gen_sku["median_ask_premium_cny"] is None
        trend = get_sku_trend(conn, "dmit:general", mode="real")
        assert trend["sku"]["total_count"] == 3
        assert trend["sku"]["baseline_median_cny"] is None
        assert trend["sku"]["baseline_fallback"] == "ineligible"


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
        assert target["baseline_fallback"] == "ineligible"
        assert target["baseline_sample_count"] == 0
        assert target["median_ask_premium_cny"] is None


def test_iqr_outlier_filter_and_zero_iqr_guard():
    from app.analyzer import _filter_iqr_outliers

    # 样本 < 4 不裁剪
    vals, removed = _filter_iqr_outliers([100.0, 110.0, 9999.0])
    assert vals == [100.0, 110.0, 9999.0]
    assert removed == 0

    # 常规 IQR 剔除极端高价
    vals2, removed2 = _filter_iqr_outliers([100.0, 110.0, 120.0, 130.0, 5000.0])
    assert vals2 == [100.0, 110.0, 120.0, 130.0]
    assert removed2 == 1

    # 零 IQR 保护：正常小幅波动不被误杀，极端脏数据被剔除
    vals3, removed3 = _filter_iqr_outliers([100.0, 100.0, 100.0, 100.0, 120.0])
    assert vals3 == [100.0, 100.0, 100.0, 100.0, 120.0]
    assert removed3 == 0

    vals4, removed4 = _filter_iqr_outliers([100.0, 100.0, 100.0, 100.0, 9999.0])
    assert vals4 == [100.0, 100.0, 100.0, 100.0]
    assert removed4 == 1


def test_windowed_baseline_fallback_and_full_pipeline_alignment(tmp_path, monkeypatch):
    import json
    from app.analyzer import _compute_windowed_baseline, get_overview
    from app.config import get_median_window_days

    # 验证 MEDIAN_WINDOW_DAYS 范围裁剪 [7, 365]
    monkeypatch.setenv("MEDIAN_WINDOW_DAYS", "3")
    assert get_median_window_days() == 7
    monkeypatch.setenv("MEDIAN_WINDOW_DAYS", "999")
    assert get_median_window_days() == 365
    monkeypatch.setenv("MEDIAN_WINDOW_DAYS", "30")
    assert get_median_window_days() == 30

    ref = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)

    # 1) 30D 样本 >= 3 直接采用 30D 窗口且自动剔除极端异常值
    b30 = _compute_windowed_baseline(
        [
            (ref - timedelta(days=120), 10.0),
            (ref - timedelta(days=10), 100.0),
            (ref - timedelta(days=5), 110.0),
            (ref - timedelta(days=2), 120.0),
            (ref - timedelta(days=1), 9999.0),
        ],
        ref_dt=ref,
        window_days=30,
    )
    assert b30["window_days"] == 30
    assert b30["fallback"] is None
    assert b30["outliers_removed"] == 1
    assert b30["median"] == 110.0

    # 2) 30D 样本 < 3 但 90D >= 3 -> 回退 90d
    b90 = _compute_windowed_baseline(
        [
            (ref - timedelta(days=150), 10.0),
            (ref - timedelta(days=60), 80.0),
            (ref - timedelta(days=45), 90.0),
            (ref - timedelta(days=5), 100.0),
        ],
        ref_dt=ref,
        window_days=30,
    )
    assert b90["window_days"] == 90
    assert b90["fallback"] == "90d"
    assert b90["median"] == 90.0

    # 3) 90D 也不足 3 条 -> 回退 all
    ball = _compute_windowed_baseline(
        [
            (ref - timedelta(days=200), 60.0),
            (ref - timedelta(days=5), 100.0),
        ],
        ref_dt=ref,
        window_days=30,
    )
    assert ball["window_days"] == 0
    assert ball["fallback"] == "all"
    assert ball["median"] == 80.0

    # 端到端对齐：recompute_analytics / list_skus / get_sku_trend / get_overview
    db_path = tmp_path / "window_align.db"
    init_db(db_path)
    posts = [
        {
            "post_id": "old1",
            "creator": "u0",
            "category": "trade",
            "pub_date": (ref - timedelta(days=120)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价20出",
            "description": "",
            "link": "https://www.nodeseek.com/post-old1-1",
        },
        {
            "post_id": "cur1",
            "creator": "u1",
            "category": "trade",
            "pub_date": (ref - timedelta(days=15)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价100出",
            "description": "",
            "link": "https://www.nodeseek.com/post-cur1-1",
        },
        {
            "post_id": "cur2",
            "creator": "u2",
            "category": "trade",
            "pub_date": (ref - timedelta(days=10)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价110出",
            "description": "",
            "link": "https://www.nodeseek.com/post-cur2-1",
        },
        {
            "post_id": "cur3",
            "creator": "u3",
            "category": "trade",
            "pub_date": (ref - timedelta(days=3)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价120出",
            "description": "",
            "link": "https://www.nodeseek.com/post-cur3-1",
        },
        {
            "post_id": "cur4",
            "creator": "u4",
            "category": "trade",
            "pub_date": ref.isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价900出 传家宝",
            "description": "",
            "link": "https://www.nodeseek.com/post-cur4-1",
        },
    ]

    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(conn, posts, is_demo=0, allow_llm=False)

        skus = list_skus(conn, mode="real")
        dmit_sku = next(s for s in skus if s["sku_key"] == "dmit:lax-eb-wee")
        assert dmit_sku["median_ask_premium_cny"] == 110.0
        assert dmit_sku["baseline_window_days"] == 30
        assert dmit_sku["baseline_sample_count"] == 3
        assert dmit_sku["baseline_fallback"] is None
        assert dmit_sku["outliers_removed"] == 1

        trend = get_sku_trend(conn, "dmit:lax-eb-wee", mode="real", days=7)
        assert trend["sku"]["baseline_median_cny"] == 110.0
        assert trend["sku"]["baseline_window_days"] == 30
        assert trend["sku"]["outliers_removed"] == 1
        # ask_daily_median 字典结构保持精确 4 键
        for pt in trend["ask_daily_median"]:
            assert set(pt.keys()) == {"date", "midday_iso", "median", "count"}

        ov = get_overview(conn, mode="real")
        dmit_card = next(c for c in ov["featured_vendors"] if c["vendor"] == "DMIT")
        assert dmit_card["median_premium_cny"] == 110.0

        spike_alert = conn.execute(
            select(alerts).where(alerts.c.alert_key == "price_spike:0:cur4")
        ).mappings().first()
        assert spike_alert is not None
        detail = json.loads(spike_alert["detail_json"])
        assert detail["post_link"] == "https://www.nodeseek.com/post-cur4-1"
        assert detail["baseline_window_days"] == 30
        assert detail["outliers_removed"] == 1


def test_unified_domain_baseline_across_multi_sku_non_vps_mixed_tz_and_bad_dates(tmp_path):
    """P1-4: 多 SKU 跨度差 40 天 + 非 VPS 新帖 + 混合时区(+08:00/Z) + 坏日期 -> 列表/趋势/预警/订阅基准 100% 一致。"""
    import json

    db_path = tmp_path / "unified_anchor.db"
    init_db(db_path)

    # 域内最新有效 VPS 交易为 SKU B: 2026-06-20T12:00:00Z
    # SKU A 有 3 条 40~45 天前的交易（距离域锚点 40~45 天，落在 90D 回退窗口，不在 30D 窗口）+ 1 条 150 天前交易
    # 同时存在 1 条比 SKU B 还晚 20 天的非 VPS 日常水帖 + 1 条坏日期交易记录，均不得污染基准锚点
    with get_conn(db_path) as conn:
        conn.execute(
            raw_posts.insert(),
            [
                # SKU A 历史 150 天前（溢价 10）
                {
                    "post_id": "ua_a0",
                    "title": "【出】DMIT LAX.EB.WEE 溢价10出",
                    "description": "",
                    "category": "trade",
                    "creator": "u0",
                    "link": "https://www.nodeseek.com/post-ua_a0-1",
                    "pub_date": "2026-01-20T10:00:00Z",
                    "fetched_at": "2026-01-20T10:00:00Z",
                    "is_demo": 0,
                },
                # SKU A 3 条位于 40~45 天前（混合 +08:00 与 Z 时区；溢价 100 / 120 / 260 -> 中位数 120，260 触发 price_spike）
                {
                    "post_id": "ua_a1",
                    "title": "【出】DMIT LAX.EB.WEE 溢价100出",
                    "description": "",
                    "category": "trade",
                    "creator": "u1",
                    "link": "https://www.nodeseek.com/post-ua_a1-1",
                    "pub_date": "2026-05-06T18:00:00+08:00",
                    "fetched_at": "2026-05-06T10:00:00Z",
                    "is_demo": 0,
                },
                {
                    "post_id": "ua_a2",
                    "title": "【出】DMIT LAX.EB.WEE 溢价120出",
                    "description": "",
                    "category": "trade",
                    "creator": "u2",
                    "link": "https://www.nodeseek.com/post-ua_a2-1",
                    "pub_date": "2026-05-08T10:00:00Z",
                    "fetched_at": "2026-05-08T10:00:00Z",
                    "is_demo": 0,
                },
                {
                    "post_id": "ua_a3",
                    "title": "【出】DMIT LAX.EB.WEE 溢价260出",
                    "description": "",
                    "category": "trade",
                    "creator": "u3",
                    "link": "https://www.nodeseek.com/post-ua_a3-1",
                    "pub_date": "2026-05-10T10:00:00+00:00",
                    "fetched_at": "2026-05-10T10:00:00Z",
                    "is_demo": 0,
                },
                # SKU B 最新有效 VPS 交易（2026-06-20T12:00:00Z，比 SKU A 晚 41 天）
                {
                    "post_id": "ua_b1",
                    "title": "【出】VMISS LA.9929 溢价50出",
                    "description": "",
                    "category": "trade",
                    "creator": "ub1",
                    "link": "https://www.nodeseek.com/post-ua_b1-1",
                    "pub_date": "2026-06-20T12:00:00Z",
                    "fetched_at": "2026-06-20T12:00:00Z",
                    "is_demo": 0,
                },
                # 坏日期 VPS 记录（不得导致锚点退化为 datetime.now()）
                {
                    "post_id": "ua_bad",
                    "title": "【出】VMISS LA.9929 溢价60出",
                    "description": "",
                    "category": "trade",
                    "creator": "ubad",
                    "link": "https://www.nodeseek.com/post-ua_bad-1",
                    "pub_date": "not-a-valid-iso-date",
                    "fetched_at": "2026-06-20T12:00:00Z",
                    "is_demo": 0,
                },
                # 比 SKU B 更晚 60 天的非 VPS 日常帖（不得把域锚点拉偏导致 SKU A 跌出 90D）
                {
                    "post_id": "ua_nonvps",
                    "title": "日常水帖无关 VPS",
                    "description": "",
                    "category": "daily",
                    "creator": "daily_u",
                    "link": "https://www.nodeseek.com/post-ua_nonvps-1",
                    "pub_date": "2026-08-25T12:00:00Z",
                    "fetched_at": "2026-08-25T12:00:00Z",
                    "is_demo": 0,
                },
            ],
        )
        conn.execute(
            trade_records.insert(),
            [
                {
                    "post_id": "ua_a0",
                    "creator": "u0",
                    "direction": "sell",
                    "asset_type": "vps",
                    "vendor": "DMIT",
                    "sku_key": "dmit:lax-eb-wee",
                    "sku_label": "DMIT LAX.EB.WEE",
                    "region": "LAX",
                    "price_mode": "premium",
                    "net_premium_cny": 10.0,
                    "pub_date": "2026-01-20T10:00:00Z",
                    "is_demo": 0,
                },
                {
                    "post_id": "ua_a1",
                    "creator": "u1",
                    "direction": "sell",
                    "asset_type": "vps",
                    "vendor": "DMIT",
                    "sku_key": "dmit:lax-eb-wee",
                    "sku_label": "DMIT LAX.EB.WEE",
                    "region": "LAX",
                    "price_mode": "premium",
                    "net_premium_cny": 100.0,
                    "pub_date": "2026-05-06T18:00:00+08:00",
                    "is_demo": 0,
                },
                {
                    "post_id": "ua_a2",
                    "creator": "u2",
                    "direction": "sell",
                    "asset_type": "vps",
                    "vendor": "DMIT",
                    "sku_key": "dmit:lax-eb-wee",
                    "sku_label": "DMIT LAX.EB.WEE",
                    "region": "LAX",
                    "price_mode": "premium",
                    "net_premium_cny": 120.0,
                    "pub_date": "2026-05-08T10:00:00Z",
                    "is_demo": 0,
                },
                {
                    "post_id": "ua_a3",
                    "creator": "u3",
                    "direction": "sell",
                    "asset_type": "vps",
                    "vendor": "DMIT",
                    "sku_key": "dmit:lax-eb-wee",
                    "sku_label": "DMIT LAX.EB.WEE",
                    "region": "LAX",
                    "price_mode": "premium",
                    "net_premium_cny": 260.0,
                    "pub_date": "2026-05-10T10:00:00+00:00",
                    "is_demo": 0,
                },
                {
                    "post_id": "ua_b1",
                    "creator": "ub1",
                    "direction": "sell",
                    "asset_type": "vps",
                    "vendor": "VMISS",
                    "sku_key": "vmiss:la-9929",
                    "sku_label": "VMISS LA.9929",
                    "region": "LAX",
                    "price_mode": "premium",
                    "net_premium_cny": 50.0,
                    "pub_date": "2026-06-20T12:00:00Z",
                    "is_demo": 0,
                },
                {
                    "post_id": "ua_bad",
                    "creator": "ubad",
                    "direction": "sell",
                    "asset_type": "vps",
                    "vendor": "VMISS",
                    "sku_key": "vmiss:la-9929",
                    "sku_label": "VMISS LA.9929",
                    "region": "LAX",
                    "price_mode": "premium",
                    "net_premium_cny": 60.0,
                    "pub_date": "not-a-valid-iso-date",
                    "is_demo": 0,
                },
            ],
        )

        recompute_analytics(conn, is_demo=0)

        # 域锚点应为 2026-06-20T12:00:00Z -> SKU A 30D 无样本、回退 90D 命中 3 条 (100, 120, 260) -> 中位数 120.0
        skus = list_skus(conn, mode="real")
        dmit_list = next(s for s in skus if s["sku_key"] == "dmit:lax-eb-wee")
        trend = get_sku_trend(conn, "dmit:lax-eb-wee", mode="real", days=30)
        medians = _compute_sku_sell_medians(conn, trade_records.c.is_demo == 0)
        spike = conn.execute(
            select(alerts).where(alerts.c.alert_key == "price_spike:0:ua_a3")
        ).mappings().first()
        assert spike is not None
        spike_detail = json.loads(spike["detail_json"])

        # 四处基准中位数与回退口径 100% 一致
        assert dmit_list["median_ask_premium_cny"] == 120.0
        assert dmit_list["baseline_fallback"] == "90d"
        assert trend["sku"]["baseline_median_cny"] == 120.0
        assert trend["sku"]["baseline_fallback"] == "90d"
        assert medians["dmit:lax-eb-wee"] == (120.0, 3)
        assert spike_detail["median_premium_cny"] == 120.0
        assert spike_detail["baseline_fallback"] == "90d"
        # 且图表展示区间 days=30 沿用 SKU A 自身最新时间锚点，仍能看到 SKU A 近 30 天内的 3 条数据
        assert len(trend["ask_points"]) == 3


def test_sku_trend_limit_truncates_points_but_preserves_full_daily_medians(tmp_path):
    """P1-5: 超过 limit 条记录时，日线必须覆盖所选时段全部样本（截断当天不失真），散点与明细遵循 limit 且 truncated=True。"""
    db_path = tmp_path / "trend_trunc.db"
    init_db(db_path)

    # 连续 6 天每天 2 条卖出帖（共 12 条）；第 4 天两条价格分别为 100 与 200（完整日中位数应为 150.0）
    base = datetime(2026, 6, 1, 4, 0, tzinfo=timezone.utc)
    posts = []
    for day_idx in range(6):
        d = base + timedelta(days=day_idx)
        p_low = 100 if day_idx == 3 else (80 + day_idx * 10)
        p_high = 200 if day_idx == 3 else (100 + day_idx * 10)
        posts.append(
            {
                "post_id": f"tr_{day_idx}_a",
                "creator": f"u{day_idx}a",
                "category": "trade",
                "pub_date": d.isoformat(),
                "title": f"【出】DMIT LAX.EB.WEE 溢价{p_low}出",
                "description": "",
                "link": f"https://www.nodeseek.com/post-tr_{day_idx}_a-1",
            }
        )
        posts.append(
            {
                "post_id": f"tr_{day_idx}_b",
                "creator": f"u{day_idx}b",
                "category": "trade",
                "pub_date": (d + timedelta(hours=4)).isoformat(),
                "title": f"【出】DMIT LAX.EB.WEE 溢价{p_high}出",
                "description": "",
                "link": f"https://www.nodeseek.com/post-tr_{day_idx}_b-1",
            }
        )

    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(conn, posts, is_demo=0, allow_llm=False)

        # limit=5 会落在第 4 天中间（最新 5 条 = 第 5 天 2 条 + 第 4 天 2 条? 不：索引 0..5 共 6 天，最新 5 条 = day5(2) + day4(2) + day3_b(1)）
        trend = get_sku_trend(conn, "dmit:lax-eb-wee", mode="real", days=0, limit=5)
        assert trend["total_records_in_window"] == 12
        assert trend["returned_records"] == 5
        assert trend["truncated"] is True
        assert len(trend["ask_points"]) == 5
        assert len(trend["records"]) == 5
        # 日线覆盖全部 6 天，且被截断边界日（2026-06-04，即 day_idx=3）仍使用当天全部 2 条计算中位数 150.0
        assert len(trend["ask_daily_median"]) == 6
        day3 = next(d for d in trend["ask_daily_median"] if d["date"] == "2026-06-04")
        assert day3["count"] == 2
        assert day3["median"] == 150.0
        assert set(day3.keys()) == {"date", "midday_iso", "median", "count"}


def test_sku_trend_empty_limited_points_still_returns_nonempty_daily_medians(tmp_path):
    """P1-5: 最新 limit 条无价格（散点为空）但窗口内更早记录有价格时，仍返回非空日线且 truncated=True。"""
    db_path = tmp_path / "trend_empty_points_nonempty_daily.db"
    init_db(db_path)

    base = datetime(2026, 6, 1, 6, 0, tzinfo=timezone.utc)
    with get_conn(db_path) as conn:
        conn.execute(
            raw_posts.insert(),
            [
                {
                    "post_id": f"ep_{i}",
                    "title": f"post {i}",
                    "description": "",
                    "category": "trade",
                    "creator": f"u{i}",
                    "link": f"https://www.nodeseek.com/post-ep_{i}-1",
                    "pub_date": (base + timedelta(days=i)).isoformat(),
                    "fetched_at": (base + timedelta(days=i)).isoformat(),
                    "is_demo": 0,
                }
                for i in range(5)
            ],
        )
        conn.execute(
            trade_records.insert(),
            [
                {
                    "post_id": f"ep_{i}",
                    "creator": f"u{i}",
                    "direction": "sell",
                    "asset_type": "vps",
                    "vendor": "DMIT",
                    "sku_key": "dmit:lax-eb-wee",
                    "sku_label": "DMIT LAX.EB.WEE",
                    "region": "LAX",
                    "price_mode": "premium" if i < 3 else "unknown",
                    "net_premium_cny": (100.0 + i * 10.0) if i < 3 else None,
                    "pub_date": (base + timedelta(days=i)).isoformat(),
                    "is_demo": 0,
                }
                for i in range(5)
            ],
        )

        trend = get_sku_trend(conn, "dmit:lax-eb-wee", mode="real", days=0, limit=2)
        assert trend["truncated"] is True
        assert trend["total_records_in_window"] == 5
        assert trend["returned_records"] == 2
        assert trend["ask_points"] == []
        assert trend["bid_points"] == []
        assert len(trend["records"]) == 2
        assert len(trend["ask_daily_median"]) == 3


def test_rss_bad_or_missing_pub_date_does_not_advance_baseline_ref_dt(tmp_path, monkeypatch):
    """P1-4: RSS 缺日期或坏日期帖子入库为空 pub_date，绝不伪造 now() 推进域基准锚点。"""
    import httpx
    from app import collector
    from app.analyzer import _resolve_domain_baseline_ref_dt

    db_path = tmp_path / "rss_bad_date.db"
    init_db(db_path)

    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <title>NodeSeek</title>
    <item>
      <title>【出】DMIT LAX.EB.WEE 溢价100出</title>
      <link>https://www.nodeseek.com/post-92001-1</link>
      <guid>https://www.nodeseek.com/post-92001-1</guid>
      <pubDate>Mon, 06 Apr 2026 10:00:00 GMT</pubDate>
      <dc:creator>s1</dc:creator>
      <category>trade</category>
      <description>溢价100出</description>
    </item>
    <item>
      <title>【出】DMIT LAX.EB.WEE 溢价110出</title>
      <link>https://www.nodeseek.com/post-92002-1</link>
      <guid>https://www.nodeseek.com/post-92002-1</guid>
      <pubDate>Tue, 07 Apr 2026 10:00:00 GMT</pubDate>
      <dc:creator>s2</dc:creator>
      <category>trade</category>
      <description>溢价110出</description>
    </item>
    <item>
      <title>【出】DMIT LAX.EB.WEE 溢价120出</title>
      <link>https://www.nodeseek.com/post-92003-1</link>
      <guid>https://www.nodeseek.com/post-92003-1</guid>
      <pubDate>Wed, 08 Apr 2026 10:00:00 GMT</pubDate>
      <dc:creator>s3</dc:creator>
      <category>trade</category>
      <description>溢价120出</description>
    </item>
    <item>
      <title>【出】DMIT LAX.EB.WEE 溢价130出 缺日期</title>
      <link>https://www.nodeseek.com/post-92004-1</link>
      <guid>https://www.nodeseek.com/post-92004-1</guid>
      <dc:creator>s4</dc:creator>
      <category>trade</category>
      <description>溢价130出</description>
    </item>
    <item>
      <title>【出】DMIT LAX.EB.WEE 溢价140出 坏日期</title>
      <link>https://www.nodeseek.com/post-92005-1</link>
      <guid>https://www.nodeseek.com/post-92005-1</guid>
      <pubDate>totally-broken-date-format</pubDate>
      <dc:creator>s5</dc:creator>
      <category>trade</category>
      <description>溢价140出</description>
    </item>
  </channel>
</rss>
"""

    monkeypatch.setattr(
        collector,
        "_fetch_rss_response",
        lambda _url, _hdrs: httpx.Response(
            200, text=rss_xml, request=httpx.Request("GET", "https://rss.example.test/")
        ),
    )

    res = collector.sync_rss_once(db_path=db_path, rss_url="https://rss.example.test/")
    assert res["status"] == "ok" and res["added"] == 5

    with get_conn(db_path) as conn:
        rows = {
            r["post_id"]: r
            for r in conn.execute(select(raw_posts.c.post_id, raw_posts.c.pub_date, raw_posts.c.fetched_at)).mappings()
        }
        assert rows["92004"]["pub_date"] == ""
        assert rows["92005"]["pub_date"] == ""
        assert rows["92004"]["fetched_at"] != ""
        assert rows["92005"]["fetched_at"] != ""

        # 域基准锚点严格停留在 2026-04-08T10:00:00+00:00，不被 now() 推进
        ref_dt = _resolve_domain_baseline_ref_dt(conn, trade_records.c.is_demo == 0)
        assert ref_dt == datetime(2026, 4, 8, 10, 0, tzinfo=timezone.utc)

        skus = list_skus(conn, mode="real")
        dmit = next(s for s in skus if s["sku_key"] == "dmit:lax-eb-wee")
        assert dmit["baseline_window_days"] == 30
        assert dmit["baseline_fallback"] is None
        assert dmit["median_ask_premium_cny"] == 110.0


def test_rss_invalid_calendar_date_not_rolled_over_by_feedparser(tmp_path, monkeypatch):
    """P1-3: 真实 RSS XML 含非法日历日期 2026-02-30T12:00:00Z 时，严禁被 feedparser 进位成 2026-03-02 污染基准锚点。"""
    import httpx
    from app import collector
    from app.analyzer import _resolve_domain_baseline_ref_dt

    db_path = tmp_path / "rss_invalid_calendar_date.db"
    init_db(db_path)

    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <title>NodeSeek</title>
    <item>
      <title>【出】DMIT LAX.EB.WEE 溢价100出</title>
      <link>https://www.nodeseek.com/post-93001-1</link>
      <guid>https://www.nodeseek.com/post-93001-1</guid>
      <pubDate>Mon, 01 Feb 2026 10:00:00 GMT</pubDate>
      <dc:creator>s1</dc:creator>
      <category>trade</category>
      <description>溢价100出</description>
    </item>
    <item>
      <title>【出】DMIT LAX.EB.WEE 溢价120出</title>
      <link>https://www.nodeseek.com/post-93002-1</link>
      <guid>https://www.nodeseek.com/post-93002-1</guid>
      <pubDate>Tue, 10 Feb 2026 10:00:00 GMT</pubDate>
      <dc:creator>s2</dc:creator>
      <category>trade</category>
      <description>溢价120出</description>
    </item>
    <item>
      <title>【出】DMIT LAX.EB.WEE 溢价150出 非法2月30日</title>
      <link>https://www.nodeseek.com/post-93003-1</link>
      <guid>https://www.nodeseek.com/post-93003-1</guid>
      <pubDate>2026-02-30T12:00:00Z</pubDate>
      <dc:creator>s3</dc:creator>
      <category>trade</category>
      <description>溢价150出</description>
    </item>
    <item>
      <title>【出】DMIT LAX.EB.WEE 溢价160出 非法RFC2822</title>
      <link>https://www.nodeseek.com/post-93004-1</link>
      <guid>https://www.nodeseek.com/post-93004-1</guid>
      <pubDate>Sat, 30 Feb 2026 12:00:00 GMT</pubDate>
      <dc:creator>s4</dc:creator>
      <category>trade</category>
      <description>溢价160出</description>
    </item>
  </channel>
</rss>
"""

    monkeypatch.setattr(
        collector,
        "_fetch_rss_response",
        lambda _url, _hdrs: httpx.Response(
            200, text=rss_xml, request=httpx.Request("GET", "https://rss.example.test/")
        ),
    )

    res = collector.sync_rss_once(db_path=db_path, rss_url="https://rss.example.test/")
    assert res["status"] == "ok" and res["added"] == 4

    with get_conn(db_path) as conn:
        raw_map = {
            r["post_id"]: r["pub_date"]
            for r in conn.execute(select(raw_posts.c.post_id, raw_posts.c.pub_date)).mappings()
        }
        tr_map = {
            r["post_id"]: r["pub_date"]
            for r in conn.execute(select(trade_records.c.post_id, trade_records.c.pub_date)).mappings()
        }
        # 绝不能被 feedparser 宽松进位为 2026-03-02T12:00:00+00:00
        assert raw_map["93003"] == ""
        assert tr_map["93003"] == ""
        assert raw_map["93004"] == ""
        assert tr_map["93004"] == ""

        # 域基准锚点严格停留在 2026-02-10T10:00:00+00:00，不被进位成 2026-03-02
        ref_dt = _resolve_domain_baseline_ref_dt(conn, trade_records.c.is_demo == 0)
        assert ref_dt == datetime(2026, 2, 10, 10, 0, tzinfo=timezone.utc)


def test_reparse_missing_pub_date_preserves_fetched_at_pricing_and_empty_pub_date(tmp_path, monkeypatch):
    """P1-4: 缺 pub_date 的帖子在后续不同日期执行 reparse_existing_posts 时，沿用原始 fetched_at 计算价格且保持 pub_date=''。"""
    from app import collector
    import app.parser as parser_mod

    db_path = tmp_path / "reparse_fetched_at_pricing.db"
    init_db(db_path)

    hist_fetched_at = "2026-03-01T00:00:00+00:00"
    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "94001",
                    "creator": "seller_a",
                    "category": "trade",
                    "pub_date": "",
                    "fetched_at": hist_fetched_at,
                    "title": "【出】DMIT LAX.EB.WEE 年付39.9刀 2026-06-01到期 180元出",
                    "description": "明盘180元出，原油",
                    "link": "https://www.nodeseek.com/post-94001-1",
                },
                {
                    "post_id": "94002",
                    "creator": "seller_b",
                    "category": "trade",
                    "pub_date": "",
                    "fetched_at": hist_fetched_at,
                    "title": "【出】DMIT LAX.EB.WEE 年付39.9刀 剩余30天 120元出",
                    "description": "明盘120元出，原油",
                    "link": "https://www.nodeseek.com/post-94002-1",
                },
            ],
            is_demo=0,
            allow_llm=False,
        )
        before_rows = {
            r["post_id"]: dict(r)
            for r in conn.execute(select(trade_records)).mappings().all()
        }

    assert before_rows["94001"]["pub_date"] == ""
    assert before_rows["94001"]["expire_date"] == "2026-06-01"
    assert before_rows["94001"]["residual_value_cny"] is not None
    assert before_rows["94001"]["net_premium_cny"] is not None
    assert before_rows["94002"]["pub_date"] == ""
    assert before_rows["94002"]["expire_date"] == "2026-03-31"
    assert before_rows["94002"]["residual_value_cny"] is not None
    assert before_rows["94002"]["net_premium_cny"] is not None

    # 模拟两个月后的未来日期执行历史重解析（若错误回退到 now() 会大幅改写残值/到期日）
    class _FutureDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 5, 15, 0, 0, tzinfo=tz or timezone.utc)

    monkeypatch.setattr(parser_mod, "datetime", _FutureDatetime)

    reparse_res = collector.reparse_existing_posts(db_path=db_path, is_demo=0, allow_llm=False)
    assert reparse_res["applied"] == 2

    with get_conn(db_path) as conn:
        after_rows = {
            r["post_id"]: dict(r)
            for r in conn.execute(select(trade_records)).mappings().all()
        }
        raw_after = {
            r["post_id"]: dict(r)
            for r in conn.execute(select(raw_posts)).mappings().all()
        }

    for pid in ("94001", "94002"):
        assert raw_after[pid]["pub_date"] == ""
        assert raw_after[pid]["fetched_at"] == hist_fetched_at
        assert after_rows[pid]["pub_date"] == ""
        assert after_rows[pid]["expire_date"] == before_rows[pid]["expire_date"]
        assert after_rows[pid]["residual_value_cny"] == before_rows[pid]["residual_value_cny"]
        assert after_rows[pid]["net_premium_cny"] == before_rows[pid]["net_premium_cny"]


def test_closed_posts_keep_baseline_but_skip_and_cleanup_active_price_alerts(tmp_path):
    from app.analyzer import get_user_profile

    db_path = tmp_path / "closed_alerts.db"
    init_db(db_path)

    base = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    posts = [
        {
            "post_id": "cl1",
            "creator": "s1",
            "category": "trade",
            "pub_date": (base - timedelta(days=5)).isoformat(),
            "title": "【已出】DMIT LAX.EB.WEE 溢价100",
            "description": "",
            "link": "https://www.nodeseek.com/post-cl1-1",
        },
        {
            "post_id": "cl2",
            "creator": "s2",
            "category": "trade",
            "pub_date": (base - timedelta(days=4)).isoformat(),
            "title": "【已出】DMIT LAX.EB.WEE 溢价110",
            "description": "",
            "link": "https://www.nodeseek.com/post-cl2-1",
        },
        {
            "post_id": "cl3",
            "creator": "s3",
            "category": "trade",
            "pub_date": (base - timedelta(days=3)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价120出",
            "description": "",
            "link": "https://www.nodeseek.com/post-cl3-1",
        },
        # 已完结的低价帖 -> 保留在历史中位数中，但绝不生成 bargain_drop 活跃预警
        {
            "post_id": "cl_closed_low",
            "creator": "s4",
            "category": "trade",
            "pub_date": (base - timedelta(days=2)).isoformat(),
            "title": "【已出】DMIT LAX.EB.WEE 溢价20",
            "description": "",
            "link": "https://www.nodeseek.com/post-cl_closed_low-1",
        },
        # 活跃低价帖 -> 初始应生成 bargain_drop 预警
        {
            "post_id": "cl_active_low",
            "creator": "s5",
            "category": "trade",
            "pub_date": (base - timedelta(days=1)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价30出",
            "description": "",
            "link": "https://www.nodeseek.com/post-cl_active_low-1",
        },
        # 活跃高溢价帖 -> 初始应生成 price_spike 预警
        {
            "post_id": "cl_active_high",
            "creator": "s6",
            "category": "trade",
            "pub_date": base.isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价350出",
            "description": "",
            "link": "https://www.nodeseek.com/post-cl_active_high-1",
        },
    ]

    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(conn, posts, is_demo=0, allow_llm=False)

        alert_keys = {
            r["alert_key"]
            for r in conn.execute(
                select(alerts.c.alert_key).where(alerts.c.alert_type.in_(["bargain_drop", "price_spike"]))
            ).mappings().all()
        }
        assert "bargain_drop:0:cl_closed_low" not in alert_keys
        assert "bargain_drop:0:cl_active_low" in alert_keys
        assert "price_spike:0:cl_active_high" in alert_keys

        # 走势页与用户时间线均透出 trade_status，且 ask_daily_median 保持精确 4 键
        trend = get_sku_trend(conn, "dmit:lax-eb-wee", mode="real")
        rec_by_id = {r["post_id"]: r for r in trend["records"]}
        assert rec_by_id["cl1"]["trade_status"] == "closed"
        assert rec_by_id["cl_active_low"]["trade_status"] == "active"
        for pt in trend["ask_daily_median"]:
            assert set(pt.keys()) == {"date", "midday_iso", "median", "count"}

        prof = get_user_profile(conn, "s1", mode="real")
        assert prof["timeline"][0]["trade_status"] == "closed"

        # 当 cl_active_low 改标题加上【已出】重新入库重算后，旧 bargain_drop 预警必须自动清理
        upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "cl_active_low",
                    "creator": "s5",
                    "category": "trade",
                    "pub_date": (base - timedelta(days=1)).isoformat(),
                    "title": "【已出】DMIT LAX.EB.WEE 溢价30",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-cl_active_low-1",
                }
            ],
            is_demo=0,
            allow_llm=False,
        )
        alert_keys_after = {
            r["alert_key"]
            for r in conn.execute(
                select(alerts.c.alert_key).where(alerts.c.alert_type.in_(["bargain_drop", "price_spike"]))
            ).mappings().all()
        }
        assert "bargain_drop:0:cl_active_low" not in alert_keys_after
        assert "price_spike:0:cl_active_high" in alert_keys_after


def test_short_window_duplicate_post_dedupe_and_window_reset(tmp_path):
    from app.analyzer import _dedupe_short_window_trades

    db_path = tmp_path / "dedupe.db"
    init_db(db_path)

    base = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    posts = [
        # 1) 同一用户 7 天内连续 4 次顶帖卖同一台 DMIT LAX.EB.WEE -> 合并为 1 次卖出事件，不触发 high_freq_trader
        {
            "post_id": "dd1",
            "creator": "bumper_u",
            "category": "trade",
            "pub_date": base.isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价150出",
            "description": "",
        },
        {
            "post_id": "dd2",
            "creator": "bumper_u",
            "category": "trade",
            "pub_date": (base + timedelta(days=2)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价140出",
            "description": "",
        },
        {
            "post_id": "dd3",
            "creator": "bumper_u",
            "category": "trade",
            "pub_date": (base + timedelta(days=4)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价130出",
            "description": "",
        },
        {
            "post_id": "dd4",
            "creator": "bumper_u",
            "category": "trade",
            "pub_date": (base + timedelta(days=6)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价120出",
            "description": "",
        },
        # 2) 同一用户短窗内穿插反向交易：卖 -> 收 -> 卖 -> 隔 10 天卖 -> 共 3 次独立卖出事件，应触发 high_freq_trader
        {
            "post_id": "rw1",
            "creator": "active_flipper",
            "category": "trade",
            "pub_date": base.isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价150出",
            "description": "",
        },
        {
            "post_id": "rw2",
            "creator": "active_flipper",
            "category": "trade",
            "pub_date": (base + timedelta(days=1)).isoformat(),
            "title": "【收】DMIT LAX.EB.WEE 溢价90收",
            "description": "",
        },
        {
            "post_id": "rw3",
            "creator": "active_flipper",
            "category": "trade",
            "pub_date": (base + timedelta(days=2)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价160出",
            "description": "",
        },
        {
            "post_id": "rw4",
            "creator": "active_flipper",
            "category": "trade",
            "pub_date": (base + timedelta(days=12)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价170出",
            "description": "",
        },
        # 3) general / unknown SKU 不合并：同一用户 3 天内 3 次 dmit:general 保持独立计数为 3
        {
            "post_id": "gn1",
            "creator": "gen_seller",
            "category": "trade",
            "pub_date": base.isoformat(),
            "title": "【出】DMIT 未收录机型A 溢价100出",
            "description": "",
        },
        {
            "post_id": "gn2",
            "creator": "gen_seller",
            "category": "trade",
            "pub_date": (base + timedelta(days=1)).isoformat(),
            "title": "【出】DMIT 未收录机型B 溢价110出",
            "description": "",
        },
        {
            "post_id": "gn3",
            "creator": "gen_seller",
            "category": "trade",
            "pub_date": (base + timedelta(days=2)).isoformat(),
            "title": "【出】DMIT 未收录机型C 溢价120出",
            "description": "",
        },
    ]

    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(conn, posts, is_demo=0, allow_llm=False)

        scores = {s["creator"]: s for s in compute_trader_scores(conn, mode="real")}
        assert scores["bumper_u"]["vps_trade_posts"] == 4
        assert scores["bumper_u"]["recent_30d_sells"] == 1
        assert scores["active_flipper"]["recent_30d_sells"] == 3
        assert scores["active_flipper"]["recent_30d_buys"] == 1
        assert scores["gen_seller"]["recent_30d_sells"] == 3

        hf_creators = {
            r["creator"]
            for r in conn.execute(
                select(alerts.c.creator).where(alerts.c.alert_type == "high_freq_trader")
            ).mappings().all()
        }
        assert "bumper_u" not in hf_creators
        assert "active_flipper" in hf_creators
        assert "gen_seller" in hf_creators

    # 直接核对 _dedupe_short_window_trades 保留的是窗口内最新一条报价
    merged = _dedupe_short_window_trades(
        [
            {"post_id": "1", "creator": "u", "sku_key": "dmit:lax-eb-wee", "direction": "sell", "net_premium_cny": 150.0, "pub_date": base.isoformat()},
            {"post_id": "2", "creator": "u", "sku_key": "dmit:lax-eb-wee", "direction": "sell", "net_premium_cny": 120.0, "pub_date": (base + timedelta(days=3)).isoformat()},
        ],
        window_days=7,
    )
    assert len(merged) == 1
    assert merged[0]["post_id"] == "2"
    assert merged[0]["net_premium_cny"] == 120.0


def test_parser_quality_report_funnel_metrics_and_unmatched_terms(tmp_path):
    from app.analyzer import get_parser_quality_report

    db_path = tmp_path / "parser_quality.db"
    init_db(db_path)

    base = datetime(2026, 6, 10, 10, 0, tzinfo=timezone.utc)
    posts = [
        # 精确 SKU + 有价
        {
            "post_id": "pq1",
            "creator": "u1",
            "category": "trade",
            "pub_date": base.isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价120出 原油",
            "description": "",
        },
        # 精确 SKU + 已出
        {
            "post_id": "pq2",
            "creator": "u2",
            "category": "trade",
            "pub_date": (base - timedelta(days=1)).isoformat(),
            "title": "【已出】搬瓦工 BiggerBox Pro 溢价90",
            "description": "",
        },
        # 通用兜底 general + 缺价 + 高频词 HyperBox99
        {
            "post_id": "pq3",
            "creator": "u3",
            "category": "trade",
            "pub_date": (base - timedelta(days=2)).isoformat(),
            "title": "【出】DMIT HyperBox99 私聊报价",
            "description": "大妈新款小鸡",
        },
        # 未识别 SKU + 高频词 HyperBox99 + 蓝鲸云
        {
            "post_id": "pq4",
            "creator": "u4",
            "category": "trade",
            "pub_date": (base - timedelta(days=3)).isoformat(),
            "title": "【出】蓝鲸云 HyperBox99 50元出 VPS小鸡",
            "description": "三网直连小鸡，带原油",
        },
        # 未识别 SKU + 蓝鲸云
        {
            "post_id": "pq5",
            "creator": "u5",
            "category": "trade",
            "pub_date": (base - timedelta(days=4)).isoformat(),
            "title": "【出】蓝鲸云 香港VPS 80元出",
            "description": "CN2 小鸡",
        },
        # 非 VPS
        {
            "post_id": "pq6",
            "creator": "u6",
            "category": "trade",
            "pub_date": (base - timedelta(days=5)).isoformat(),
            "title": "【出】美区苹果余额礼品卡 100刀 680元",
            "description": "",
        },
        # 非交易日常帖
        {
            "post_id": "pq7",
            "creator": "u7",
            "category": "daily",
            "pub_date": (base - timedelta(days=6)).isoformat(),
            "title": "今天天气真好随便聊聊",
            "description": "",
        },
    ]

    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(conn, posts, is_demo=0, allow_llm=False)

        rep_all = get_parser_quality_report(days=30, is_demo=0, issue="all", limit=20, conn=conn)
        assert rep_all["health"]["complete"] == 2
        assert rep_all["funnel"]["total_posts"] == 7
        assert rep_all["funnel"]["trade_posts"] == 6
        assert rep_all["funnel"]["non_vps_posts"] == 1
        assert rep_all["funnel"]["closed_posts"] == 1
        assert rep_all["quality"]["concrete_sku_count"] == 2
        assert rep_all["quality"]["general_count"] == 1
        assert rep_all["quality"]["unknown_sku_count"] == 2
        assert rep_all["quality"]["missing_price_count"] == 1
        assert rep_all["by_source"]["rules"]["count"] == 5

        terms_map = {t["term"]: t["count"] for t in rep_all["top_unmatched_terms"]}
        assert terms_map.get("HyperBox99") == 2
        assert terms_map.get("蓝鲸云") == 2

        rep_unknown = get_parser_quality_report(days=30, is_demo=0, issue="unknown", limit=20, conn=conn)
        assert {s["post_id"] for s in rep_unknown["samples"]} == {"pq4", "pq5"}

        rep_general = get_parser_quality_report(days=30, is_demo=0, issue="general", limit=20, conn=conn)
        assert [s["post_id"] for s in rep_general["samples"]] == ["pq3"]

        rep_missing = get_parser_quality_report(days=30, is_demo=0, issue="missing_price", limit=20, conn=conn)
        assert [s["post_id"] for s in rep_missing["samples"]] == ["pq3"]

        # 标题重复只标记同作者的帖子；筛选总数不受分页影响。
        conn.execute(update(raw_posts).where(raw_posts.c.post_id.in_(["pq1", "pq2", "pq3"]))
                     .values(title="同一标题"))
        conn.execute(update(raw_posts).where(raw_posts.c.post_id.in_(["pq1", "pq2"])).values(creator="u1"))
        dup = get_parser_quality_report(issue="duplicate", limit=1, offset=1, conn=conn)
        assert dup["health"]["duplicates"] == dup["sample_total"] == 2
        assert dup["samples"][0]["post_id"] == "pq2"
        assert dup["samples"][0]["manual_fields"] == []
        conn.execute(alerts.insert().values(alert_key="review", alert_type="price_spike",
                     post_id="pq1", title="异常", summary="", severity="high", created_at=base.isoformat()))
        assert get_parser_quality_report(issue="price_alert", conn=conn)["samples"][0]["post_id"] == "pq1"
        assert get_parser_quality_report(is_demo=1, conn=conn)["sample_total"] == 0


def test_overflow_date_and_finite_window_no_anchor_alignment(tmp_path):
    from app import collector
    from app.analyzer import _try_parse_utc_datetime, get_parser_quality_report
    from app.parser import _try_parse_iso_datetime, parse_trade_post

    # 极端边界日期 0001-01-01+08:00 换算 UTC 溢出，不得抛 OverflowError
    overflow_iso = "0001-01-01T00:00:00+08:00"
    assert _try_parse_utc_datetime(overflow_iso) is None
    assert _try_parse_iso_datetime(overflow_iso) is None

    rec = parse_trade_post(
        {
            "post_id": "ov1",
            "creator": "u_ov",
            "category": "trade",
            "pub_date": overflow_iso,
            "title": "【出】DMIT LAX.EB.WEE 溢价100出",
            "description": "",
        },
        allow_llm=False,
    )
    assert rec is not None

    db_path = tmp_path / "overflow_window.db"
    init_db(db_path)

    bad_posts = [
        {
            "post_id": "bad_ov_1",
            "creator": "u1",
            "category": "trade",
            "pub_date": overflow_iso,
            "title": "【出】DMIT 神秘未知款 私聊",
            "description": "",
            "link": "https://www.nodeseek.com/post-bad_ov_1-1",
        },
        {
            "post_id": "bad_txt_2",
            "creator": "u2",
            "category": "trade",
            "pub_date": "not-a-valid-date",
            "title": "【出】某未知小厂机 80元出 VPS小鸡",
            "description": "",
            "link": "https://www.nodeseek.com/post-bad_txt_2-1",
        },
    ]

    with get_conn(db_path) as conn:
        collector.upsert_posts_and_analyze(conn, bad_posts, is_demo=0, allow_llm=False)

        # 有限时间窗（days=30）且域内无有效日期锚点：看板与定向重解析均返回空集
        rep_30 = get_parser_quality_report(days=30, is_demo=0, issue="all", limit=20, conn=conn)
        assert rep_30["funnel"]["total_posts"] == 0
        assert rep_30["samples"] == []

        # 全量窗口（days=0）：返回全部坏日期记录
        rep_all = get_parser_quality_report(days=0, is_demo=0, issue="all", limit=20, conn=conn)
        assert rep_all["funnel"]["total_posts"] == 2

    reparse_30 = collector.reparse_existing_posts(db_path=db_path, is_demo=0, scope="all", days=30, allow_llm=False)
    assert reparse_30["total"] == 0
    assert reparse_30["applied"] == 0

    reparse_all = collector.reparse_existing_posts(db_path=db_path, is_demo=0, scope="all", days=0, allow_llm=False)
    assert reparse_all["total"] == 2
    assert reparse_all["applied"] == 2


def test_dedupe_numeric_post_id_tiebreaker_and_quality_registered_sku_check(tmp_path):
    from app.analyzer import _dedupe_short_window_trades, get_parser_quality_report

    # 1. 同秒同用户同机重复发帖："9" vs "10" 按数值序保留更新的 "10"
    same_ts = "2026-06-10T10:00:00+00:00"
    deduped = _dedupe_short_window_trades(
        [
            {
                "post_id": "10",
                "creator": "alice",
                "sku_key": "dmit:lax-eb-wee",
                "direction": "sell",
                "net_premium_cny": 80.0,
                "pub_date": same_ts,
            },
            {
                "post_id": "9",
                "creator": "alice",
                "sku_key": "dmit:lax-eb-wee",
                "direction": "sell",
                "net_premium_cny": 100.0,
                "pub_date": same_ts,
            },
        ],
        window_days=7,
    )
    assert len(deduped) == 1
    assert deduped[0]["post_id"] == "10"
    assert deduped[0]["net_premium_cny"] == 80.0

    # 2. high_freq_trader 最新时间按 UTC datetime 比较（避免 +08:00 字典序大于同日更晚 UTC）
    #    同时验证 get_parser_quality_report 对未注册 SKU 不计入 concrete_sku_count
    db_path = tmp_path / "polish8_check.db"
    init_db(db_path)

    with get_conn(db_path) as conn:
        # 3 条不同 SKU 卖出帖触发 high_freq_trader：+08:00 的 10:00 实际为 02:00Z，早于 05:00Z
        posts_data = [
            ("hf1", "trader_tz", "dmit:lax-eb-wee", "DMIT", "2026-06-08T10:00:00+00:00"),
            ("hf2", "trader_tz", "dmit:lax-pro-wee", "DMIT", "2026-06-10T10:00:00+08:00"),  # = 02:00Z
            ("hf3", "trader_tz", "dmit:hkg-eb", "DMIT", "2026-06-10T05:00:00+00:00"),      # = 05:00Z (真正最晚)
            ("ghost1", "trader_ghost", "dmit:unregistered-legacy", "DMIT", "2026-06-10T06:00:00+00:00"),
        ]
        for pid, creator, sk, vendor, pub in posts_data:
            conn.execute(
                raw_posts.insert().values(
                    post_id=pid,
                    title=f"【出】{vendor} {sk} 溢价100出",
                    description="",
                    category="trade",
                    creator=creator,
                    link=f"https://www.nodeseek.com/post-{pid}-1",
                    pub_date=pub,
                    fetched_at=pub,
                    is_demo=0,
                )
            )
            conn.execute(
                trade_records.insert().values(
                    post_id=pid,
                    creator=creator,
                    direction="sell",
                    trade_status="active",
                    asset_type="vps",
                    vendor=vendor,
                    sku_key=sk,
                    sku_label=sk,
                    region="LAX",
                    price_mode="premium",
                    net_premium_cny=100.0,
                    confidence=0.9,
                    parse_source="rules",
                    pub_date=pub,
                    is_demo=0,
                )
            )

        recompute_analytics(conn, is_demo=0)
        hf_alert = conn.execute(
            select(alerts).where(alerts.c.alert_key == "high_freq_trader:0:trader_tz")
        ).mappings().first()
        assert hf_alert is not None
        assert hf_alert["created_at"] == "2026-06-10T05:00:00+00:00"

        rep = get_parser_quality_report(days=30, is_demo=0, issue="unknown", limit=20, conn=conn)
        assert rep["quality"]["concrete_sku_count"] == 3
        assert rep["quality"]["unknown_sku_count"] == 1
        assert [s["post_id"] for s in rep["samples"]] == ["ghost1"]


def test_min_year_0001_utc_date_never_raises_overflow_in_all_windows(tmp_path, monkeypatch):
    from app import collector
    from app.analyzer import get_parser_quality_report

    # 故意设置负偏移时区，验证 0001-01-01T00:00:00Z 在窗口减法与展示时区换算全链路均不抛 OverflowError
    monkeypatch.setenv("DISPLAY_TIMEZONE", "America/New_York")
    db_path = tmp_path / "min_year_0001.db"
    init_db(db_path)

    min_utc = "0001-01-01T00:00:00Z"
    posts = [
        {
            "post_id": f"min_{i}",
            "creator": "min_seller",
            "category": "trade",
            "pub_date": min_utc,
            "title": f"【出】DMIT LAX.EB.WEE 溢价{100 + i * 10}出",
            "description": "",
            "link": f"https://www.nodeseek.com/post-min_{i}-1",
        }
        for i in range(3)
    ]

    with get_conn(db_path) as conn:
        collector.upsert_posts_and_analyze(conn, posts, is_demo=0, allow_llm=False)

        res_recompute = recompute_analytics(conn, is_demo=0)
        assert res_recompute["traders"] >= 1

        skus = list_skus(conn, mode="real")
        assert any(s["sku_key"] == "dmit:lax-eb-wee" for s in skus)

        trend = get_sku_trend(conn, "dmit:lax-eb-wee", mode="real", days=30)
        assert len(trend["records"]) == 3
        assert len(trend["ask_daily_median"]) >= 1

        rep = get_parser_quality_report(days=30, is_demo=0, issue="all", limit=20, conn=conn)
        assert rep["funnel"]["total_posts"] == 3

    reparsed = collector.reparse_existing_posts(db_path=db_path, is_demo=0, scope="all", days=30, allow_llm=False)
    assert reparsed["total"] == 3
    assert reparsed["applied"] == 3










def test_market_pulse_local_calendar_and_mode(tmp_path, monkeypatch):
    path = tmp_path / "pulse.db"
    init_db(path)
    now = datetime(2026, 12, 11, 17, tzinfo=timezone.utc)
    tz = timezone(timedelta(hours=8))
    catalog = {"test:plan": {"vendor": "Test"}}
    with get_conn(path) as conn:
        # 本地 12 日 01:00，跨零点的两条挂单应分属两天。
        for i, (hours, price) in enumerate([(0, 90), (2, 100), (3, 120), (168, 200), (-1, 1), (0, 400)]):
            conn.execute(trade_records.insert().values(
                post_id=str(i), creator="a", vendor="Test", sku_key="test:plan",
                sku_label="Plan", asset_type="vps", direction="sell", net_premium_cny=price,
                pub_date=(now - timedelta(hours=hours)).isoformat(), is_demo=int(i == 5),
            ))
        conn.execute(alerts.insert().values(
            alert_key="low", alert_type="bargain_drop", severity="low", post_id="0",
            title="low", summary="", created_at=now.isoformat(),
        ))
        class Clock(datetime):
            @classmethod
            def now(cls, zone=None):
                return now.astimezone(zone)

        monkeypatch.setattr("app.analyzer.datetime", Clock)
        for i in range(6):
            conn.execute(raw_posts.insert().values(
                post_id=str(i), title="Plan", creator="a", description="", category="trade",
                link=f"https://example.com/{i}", pub_date=now.isoformat(), fetched_at=now.isoformat(),
            ))
        trend = get_sku_trend(conn, "test:plan", mode="real", days=7, calendar_week=True,
                              runtime_settings={"display_tz": tz, "display_timezone": "Asia/Shanghai",
                                                "median_window_days": 30})
        assert trend["sku"]["delta_cny"] == -20
        assert trend["market"]["ask"] == 90 and trend["market"]["count"] == 4
        assert trend["market"]["bid"] is None
        assert trend["market"]["rank"] == 12
        summary = list_skus(conn, mode="real")[0]
        assert summary["active_low"] == 90 and summary["week_posts"] == 3
        detail = get_sku_trend(conn, "test:plan", mode="real", days=0, record_day="2026-12-11",
                               runtime_settings={"display_tz": tz, "display_timezone": "Asia/Shanghai",
                                                 "median_window_days": 30})
        assert {item["post_id"] for item in detail["records"]} == {"1", "2"}
        assert trend["daily_ranges"]["ask"]["2026-12-11"]["high"] == 120
        pulse = _market_pulse(conn, "real", tz, now, catalog)
        assert pulse["bargains"][0]["link"] == "https://example.com/0"
        assert [d["count"] for d in pulse["days"]] == [0, 0, 0, 0, 0, 2, 1]
        assert pulse["hot"][0]["value"] == 3
        assert pulse["movers"][0]["value"] == -20
        assert pulse["changes"]["168"][0]["value"] == -100
        assert pulse["changes"]["24"][0]["heat"] == 3
        assert [item["link"] for item in pulse["latest"]] == [f"https://example.com/{i}" for i in range(3)]
        assert pulse["bargains"][0]["value"] == 90
        conn.execute(update(trade_records).where(trade_records.c.post_id == "0").values(trade_status="closed"))
        assert _market_pulse(conn, "real", tz, now, catalog)["bargains"] == []
        assert list_skus(conn, mode="real")[0]["active_low"] == 100
        demo = _market_pulse(conn, "demo", tz, now, catalog)
        assert demo["hot"][0]["value"] == 1
        assert not demo["movers"] and not demo["bargains"]


def test_market_offers_independent_sellers_and_modes(tmp_path, monkeypatch):
    path = tmp_path / "offers.db"
    init_db(path)
    monkeypatch.setattr("app.analyzer.get_sku_catalog_from_conn", lambda _: {"test:plan": {"vendor": "Test"}})
    now = datetime.now(timezone.utc)
    with get_conn(path) as conn:
        # 同卖家旧帖、演示、过旧、未来和求购均不能改变这条挂单的独立参考价。
        for i, (creator, price, days) in enumerate([
            ("seller", 60, 1), ("seller", 20, 35), ("a", 100, 2), ("b", 120, 3), ("c", 140, 4),
            ("a", 600, 10), ("demo", 1, 1), ("stale", 1, 92), ("future", 1, -1), ("buyer", 1, 1)
        ]):
            dt = (now - timedelta(days=days)).isoformat()
            conn.execute(raw_posts.insert().values(post_id=str(i), title="Test", creator=creator, description="",
                category="trade", link="https://example.com", pub_date=dt, fetched_at=dt, is_demo=int(i == 6)))
            conn.execute(trade_records.insert().values(post_id=str(i), creator=creator, vendor="Test",
                sku_key="test:plan", sku_label="Plan", asset_type="vps", direction="buy" if i == 9 else "sell",
                trade_status="active" if i in (0, 1, 6, 7, 8, 9) else "closed",
                net_premium_cny=price, pub_date=dt, is_demo=int(i == 6)))
        deal, = market_offers(conn, "all")["items"]
        assert (deal["post_id"], deal["count"], deal["median"], deal["discount"]) == ("0", 3, 120, 50)
        band, = market_offers(conn, "real", "test:plan", "0")["estimates"]
        assert (band["low"], band["median"], band["high"]) == (110, 120, 130)
        assert [r["creator"] for r in band["refs"]] == ["a", "b", "c"]
        demo, = market_offers(conn, "demo", "test:plan")["estimates"]
        assert demo["count"] == 1 and demo["median"] is None
        assert band["prices"] == [100, 120, 140]
        conn.execute(update(trade_records).where(trade_records.c.post_id == "0").values(
            price_mode="premium", renew_price=365, renew_currency="CNY", billing_cycle="yearly",
            ask_price_cny=999, expire_date=(now + timedelta(days=10)).date().isoformat()))
        recalculated, = market_offers(conn, "real", fx_rates={"CNY": 1})["items"]
        assert 69 <= recalculated["ask_price_cny"] <= 70
        for price, expected in [(119, 0), (109, 0), (108, 1)]:
            conn.execute(update(trade_records).where(trade_records.c.post_id == "0").values(net_premium_cny=price))
            assert len(market_offers(conn, "real")["items"]) == expected
        conn.execute(update(trade_records).where(trade_records.c.post_id == "0").values(
            expire_date=now.date().isoformat()))
        assert not market_offers(conn, "real")["items"]
        assert list_skus(conn, mode="real")[0]["active_low"] is None
        assert not _market_pulse(conn, "real", timezone.utc, now, {"test:plan":{"vendor":"Test"}})["latest"]
