from __future__ import annotations

import json
import socket

import httpx
import pytest

from app import admin_store as admin_store_mod
from app import parser as parser_mod
from app.parser import LLMRefineOutput, close_llm_client, parse_trade_post


def _mock_public_dns(monkeypatch, ip: str = "93.184.216.34") -> None:
    monkeypatch.setattr(
        admin_store_mod.socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, int(port or 443)))
        ],
    )


def test_parse_dmit_skus_and_pricing():
    p1 = {
        "post_id": "1001",
        "creator": "alice_user",
        "category": "trade",
        "pub_date": "2026-04-01T10:00:00+00:00",
        "title": "【出】DMIT LAX.EB.WEE 年付39.9刀 剩余价值+120出 带原油",
        "description": "到期 2026-10-01，续费 39.9 USD/年，剩余价值+120元出，带原油。",
    }
    r1 = parse_trade_post(p1, allow_llm=False)
    assert r1 is not None
    assert r1["asset_type"] == "vps"
    assert r1["vendor"] == "DMIT"
    assert r1["sku_key"] == "dmit:lax-eb-wee"
    assert r1["direction"] == "sell"
    assert r1["price_mode"] == "residual_plus"
    assert r1["net_premium_cny"] == 120.0
    assert r1["residual_value_cny"] is not None and r1["residual_value_cny"] > 100
    assert r1["ask_price_cny"] == round(r1["residual_value_cny"] + 120.0, 2)
    assert "原油" in r1["transfer_type"]

    p2 = {
        "post_id": "1002",
        "creator": "bob_user",
        "category": "trade",
        "pub_date": "2026-04-01T10:00:00+00:00",
        "title": "【收】大妈 LAX.Pro.MALIBU 溢价150收",
        "description": "诚心收一台马里布 49.9刀年付",
    }
    r2 = parse_trade_post(p2, allow_llm=False)
    assert r2 is not None
    assert r2["vendor"] == "DMIT"
    assert r2["sku_key"] == "dmit:lax-pro-malibu"
    assert r2["direction"] == "buy"
    assert r2["price_mode"] == "premium"
    assert r2["net_premium_cny"] == 150.0


def test_parse_bwh_biggerbox_vs_pro_and_total_residual():
    p_pro = {
        "post_id": "2001",
        "creator": "bwh_seller",
        "category": "trade",
        "pub_date": "2026-04-01T00:00:00+00:00",
        "title": "【出】搬瓦工 BiggerBox Pro 年付39刀 到期2026-10-01 明盘300元 原油",
        "description": "瓦工 BiggerBox Pro 续费39刀/年，到期 2026-10-01，明盘300元出。",
    }
    r_pro = parse_trade_post(p_pro, allow_llm=False)
    assert r_pro is not None
    assert r_pro["vendor"] == "BandwagonHost"
    assert r_pro["sku_key"] == "bwh:biggerbox-pro"
    assert r_pro["price_mode"] == "total"
    assert r_pro["ask_price_cny"] == 300.0
    # 39 * 7.25 = 282.75; 183 / 365 * 282.75 ≈ 141.76; net_premium ≈ 158.24
    assert r_pro["residual_value_cny"] == pytest.approx(141.76, abs=1.5)
    assert r_pro["net_premium_cny"] == pytest.approx(158.24, abs=1.5)

    p_plain = {
        "post_id": "2002",
        "creator": "bwh_buyer",
        "category": "trade",
        "pub_date": "2026-04-01T00:00:00+00:00",
        "title": "【收】瓦工 BiggerBox 37刀年付 溢价80收",
        "description": "普通大盒子非 pro",
    }
    r_plain = parse_trade_post(p_plain, allow_llm=False)
    assert r_plain is not None
    assert r_plain["sku_key"] == "bwh:biggerbox"
    assert r_plain["direction"] == "buy"
    assert r_plain["net_premium_cny"] == 80.0


def test_parse_vmiss_cad_currency():
    p = {
        "post_id": "3001",
        "creator": "vmiss_owner",
        "category": "trade",
        "pub_date": "2026-04-01T00:00:00+00:00",
        "title": "【出】VMISS LA.9929 年付40CAD 到期2026-10-01 一口价160元 改邮",
        "description": "VMISS 美西 9929，续费40CAD/年，到期 2026-10-01，一口价160r出。",
    }
    r = parse_trade_post(p, allow_llm=False)
    assert r is not None
    assert r["vendor"] == "VMISS"
    assert r["sku_key"] == "vmiss:la-9929"
    assert r["renew_currency"] == "CAD"
    # 40 CAD * 5.25 = 210 CNY; ~183/365 * 210 ≈ 105.29; net_premium ≈ 54.71
    assert r["residual_value_cny"] == pytest.approx(105.29, abs=1.5)
    assert r["net_premium_cny"] == pytest.approx(54.71, abs=1.5)


def test_non_vps_filtering():
    non_vps_posts = [
        {
            "post_id": "4001",
            "creator": "u1",
            "category": "trade",
            "pub_date": "2026-04-01T00:00:00+00:00",
            "title": "【出】美区苹果余额礼品卡 100刀 680元",
            "description": "官方礼品卡，安全可靠",
        },
        {
            "post_id": "4002",
            "creator": "u2",
            "category": "trade",
            "pub_date": "2026-04-01T00:00:00+00:00",
            "title": "【出】1Password 家庭组车位 35元/年 拼车",
            "description": "稳定老车",
        },
        {
            "post_id": "4003",
            "creator": "u3",
            "category": "trade",
            "pub_date": "2026-04-01T00:00:00+00:00",
            "title": "【出】优质四字母 .com 域名 明盘500元",
            "description": "注册商 push 过户",
        },
    ]
    for post in non_vps_posts:
        rec = parse_trade_post(post, allow_llm=False)
        assert rec is not None
        assert rec["asset_type"] == "non_vps"


def test_llm_graceful_fallback_on_failure(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("LLM_API_KEY", "fake-key")
    monkeypatch.setenv("LLM_MODEL", "fake-model")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "0.5")

    post = {
        "post_id": "5001",
        "creator": "u5",
        "category": "trade",
        "pub_date": "2026-04-01T00:00:00+00:00",
        "title": "【出】DMIT 某绝版神秘小鸡 私聊询价",
        "description": "大妈老款机器，带原油出",
    }
    rec = parse_trade_post(post, allow_llm=True)
    assert rec is not None
    assert rec["vendor"] == "DMIT"
    assert rec["parse_source"] == "rules"


def test_parse_nodeseek_calculator_template():
    post = {
        "post_id": "1106772",
        "creator": "real_seller",
        "category": "trade",
        "pub_date": "2026-12-04T13:50:00+00:00",
        "title": "【出】+1100出 DMIT LAX.AN4.EB.WEE 1.15T",
        "description": (
            "1225出📅交易日期：2026-12-04💹外币汇率：1USD≈6.6734CNY"
            "💰续费价格：39.9USD/年付（约266.27元）⏳剩余天数：172天（2027-05-25到期）"
            "💎剩余价值：125.47元（约18.80USD）🧾溢价/总价：1100.00元/1225.47元"
        ),
    }
    rec = parse_trade_post(post, allow_llm=False)
    assert rec is not None
    assert rec["vendor"] == "DMIT"
    assert rec["sku_key"] == "dmit:lax-eb-wee"
    assert rec["price_mode"] == "residual_plus"
    assert rec["expire_date"] == "2027-05-25"
    assert rec["residual_value_cny"] == 125.47
    assert rec["net_premium_cny"] == 1100.0
    assert rec["ask_price_cny"] == 1225.47


def test_no_vendor_generic_route_words_do_not_misattribute():
    generic_posts = [
        "【出】美西 CN2 GIA 小鸡 溢价50出 原油",
        "【出】洛杉矶 9929 年付VPS 明盘200元",
        "【出】美西 CMIN2 优化机 溢价80出",
        "【出】日本 IIJ 小鸡 剩余价值+30出",
        "【出】香港 BGP 建站机 明盘180元",
    ]
    for idx, title in enumerate(generic_posts, start=1):
        rec = parse_trade_post(
            {
                "post_id": f"gen-{idx}",
                "creator": "u_gen",
                "category": "trade",
                "pub_date": "2026-04-01T10:00:00+00:00",
                "title": title,
                "description": "自用吃灰出，线路稳。",
            },
            allow_llm=False,
        )
        assert rec is not None
        assert rec["vendor"] == "Unknown"
        assert rec["sku_key"] == "unknown"

    # 高独占型号无商家名、即使不含额外 VPS 上下文词时仍能准确匹配
    standalone_cases = [
        ("【出】BiggerBox Pro 溢价140出 原油", "BandwagonHost", "bwh:biggerbox-pro"),
        ("出 LAX.EB.WEE 200元", "DMIT", "dmit:lax-eb-wee"),
        ("出 BiggerBox Pro 300元", "BandwagonHost", "bwh:biggerbox-pro"),
    ]
    for idx, (title, exp_vendor, exp_sku) in enumerate(standalone_cases, start=1):
        standalone = parse_trade_post(
            {
                "post_id": f"standalone-{idx}",
                "creator": "u_s",
                "category": "trade",
                "pub_date": "2026-04-01T10:00:00+00:00",
                "title": title,
                "description": "",
            },
            allow_llm=False,
        )
        assert standalone is not None
        assert standalone["asset_type"] == "vps"
        assert standalone["vendor"] == exp_vendor
        assert standalone["sku_key"] == exp_sku


def test_short_english_aliases_require_vps_context():
    # 非 VPS 帖子不应因包含 rn / alice / claw 被误判为 VPS
    non_vps_cases = [
        ("【出】React Native 实战课程与组件库 80元", "RN 移动端开发全套源码资料"),
        ("【出】Alice 限量绘本电子书 30元", "正版授权合集"),
        ("【出】Claw 客制化机械键盘 260元", "全新未拆封，顺丰包邮"),
    ]
    for idx, (title, desc) in enumerate(non_vps_cases, start=1):
        rec = parse_trade_post(
            {
                "post_id": f"short-neg-{idx}",
                "creator": "u_neg",
                "category": "trade",
                "pub_date": "2026-04-01T10:00:00+00:00",
                "title": title,
                "description": desc,
            },
            allow_llm=False,
        )
        assert rec is not None
        assert rec["vendor"] == "Unknown"
        assert rec["asset_type"] != "vps"

    # 具备 VPS 上下文的合法样本正常命中
    rn_vps = parse_trade_post(
        {
            "post_id": "short-pos-1",
            "creator": "u_pos",
            "category": "trade",
            "pub_date": "2026-04-01T10:00:00+00:00",
            "title": "【出】RN DC02 10.98刀年付 50元出 原油",
            "description": "洛杉矶机房小鸡，带原油出",
        },
        allow_llm=False,
    )
    assert rn_vps is not None
    assert rn_vps["vendor"] == "RackNerd"
    assert rn_vps["sku_key"] == "racknerd:dc02"
    assert rn_vps["asset_type"] == "vps"

    claw_vps = parse_trade_post(
        {
            "post_id": "short-pos-2",
            "creator": "u_pos",
            "category": "trade",
            "pub_date": "2026-04-01T10:00:00+00:00",
            "title": "【出】Claw HK 4刀月付 溢价35出 原油",
            "description": "香港优化小鸡",
        },
        allow_llm=False,
    )
    assert claw_vps is not None
    assert claw_vps["vendor"] == "ClawCloud"
    assert claw_vps["sku_key"] == "clawcloud:hk-4u"

    alice_vps = parse_trade_post(
        {
            "post_id": "short-pos-3",
            "creator": "u_pos",
            "category": "trade",
            "pub_date": "2026-04-01T10:00:00+00:00",
            "title": "【出】Alice HK EPYC 25元出 改邮",
            "description": "香港 VPS 小鸡",
        },
        allow_llm=False,
    )
    assert alice_vps is not None
    assert alice_vps["vendor"] == "Alice"
    assert alice_vps["sku_key"] == "alice:hk-free"


def test_past_date_not_treated_as_expire_and_expired_residual_is_none():
    # 正文仅包含过去购买日期：兜底日期应过滤，expire_date 与 residual_value_cny 均为 None
    p_buy_date = {
        "post_id": "date-1",
        "creator": "u_date",
        "category": "trade",
        "pub_date": "2026-04-01T10:00:00+00:00",
        "title": "【出】DMIT LAX.EB.WEE 明盘350元 原油",
        "description": "2025-11-28 黑五抢购入手，一直吃灰，明盘350元出。",
    }
    r1 = parse_trade_post(p_buy_date, allow_llm=False)
    assert r1 is not None
    assert r1["expire_date"] is None
    assert r1["residual_value_cny"] is None
    assert r1["net_premium_cny"] is None

    # 即使显式写明一个已过期的到期日，residual_value_cny 也应保持 None 而非 0.0
    p_expired = {
        "post_id": "date-2",
        "creator": "u_date",
        "category": "trade",
        "pub_date": "2026-04-01T10:00:00+00:00",
        "title": "【出】DMIT LAX.EB.WEE 年付39.9刀 到期2026-03-01 明盘350元",
        "description": "到期时间：2026-03-01，明盘350元出。",
    }
    r2 = parse_trade_post(p_expired, allow_llm=False)
    assert r2 is not None
    assert r2["expire_date"] == "2026-03-01"
    assert r2["residual_value_cny"] is None
    assert r2["net_premium_cny"] is None


def test_llm_dirty_output_validation_and_sanitization(tmp_path, monkeypatch):
    from app.db import init_db

    db_path = tmp_path / "llm_dirty.db"
    init_db(db_path)
    # 直接测试 Pydantic 校验模型对脏值的防御
    dirty = LLMRefineOutput.model_validate(
        {
            "asset_type": "invalid_asset",
            "direction": "SIDEWAYS",
            "vendor": "D" * 200,
            "sku_key": "k" * 300,
            "sku_label": "L" * 300,
            "price_mode": "hacked_mode",
            "ask_price_cny": True,
            "net_premium_cny": float("nan"),
            "renew_price": float("inf"),
            "renew_currency": "BTC",
            "billing_cycle": "century",
            "expire_date": "2026-99-99",
            "transfer_type": "原油 / push / 非法标签 / 改邮",
        }
    )
    cleaned = dirty.model_dump(exclude_none=True)
    assert "asset_type" not in cleaned
    assert "direction" not in cleaned
    assert "price_mode" not in cleaned
    assert "ask_price_cny" not in cleaned
    assert "net_premium_cny" not in cleaned
    assert "renew_price" not in cleaned
    assert "renew_currency" not in cleaned
    assert "billing_cycle" not in cleaned
    assert "expire_date" not in cleaned
    assert len(cleaned["vendor"]) == 64
    assert len(cleaned["sku_key"]) == 128
    assert len(cleaned["sku_label"]) == 160
    assert cleaned["transfer_type"] == "原油/Push/改邮"

    # 端到端 mock LLM HTTP 响应返回混合合法与脏字段
    _mock_public_dns(monkeypatch)
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example.test/v1")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "5")
    close_llm_client()

    llm_body = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "asset_type": "vps",
                            "direction": "sell",
                            "vendor": "DMIT",
                            "sku_key": "dmit:lax-eb-wee",
                            "sku_label": "DMIT LAX.EB.WEE",
                            "ask_price_cny": True,
                            "net_premium_cny": 135.5,
                            "renew_price": -10,
                            "transfer_type": "原邮/Push/恶意<script>",
                        },
                        ensure_ascii=False,
                    )
                }
            }
        ]
    }
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=llm_body, request=req))
    mock_client = httpx.Client(transport=transport)
    monkeypatch.setattr(parser_mod, "_get_llm_client", lambda: mock_client)

    try:
        rec = parse_trade_post(
            {
                "post_id": "llm-dirty-1",
                "creator": "u_llm",
                "category": "trade",
                "pub_date": "2026-04-01T10:00:00+00:00",
                "title": "【出】DMIT 神秘款 私聊询价",
                "description": "大妈老款机器，私聊详谈",
            },
            allow_llm=True,
            db_path=db_path,
        )
        assert rec is not None
        assert rec["parse_source"] == "llm"
        assert rec["sku_key"] == "dmit:lax-eb-wee"
        assert rec["ask_price_cny"] is None  # bool True 被拒绝
        assert rec["net_premium_cny"] == 135.5
        assert rec["renew_price"] is None  # 负数续费价被拒绝
        assert rec["transfer_type"] == "原油/Push"
    finally:
        mock_client.close()
        close_llm_client()


def test_common_goods_words_not_misclassified_as_vps():
    common_goods = [
        ("出 Corona 啤酒两箱，明盘 120 元", "全新未开封，同城自提或包邮"),
        ("【出】Malibu 朗姆酒一瓶 180元", "免税店带回"),
        ("【出】收纳小盒子一套 30元", "桌面整理盒"),
        ("【出】The Plan 英文原版书 60元", "九成新包邮"),
        ("【出】Alice 烤鸡兑换券 45元", "附近门店可用"),
        ("【出】Mini Box 迷你主机 500元", "准系统 N100 迷你主机，顺丰包邮"),
        ("Mini Box 迷你主机", "明盘 600 元出，自提优惠"),
        ("Alice 键盘 香港自提", "客制化 Alice 配列机械键盘，香港自提 300 元"),
    ]
    for idx, (title, desc) in enumerate(common_goods, start=1):
        rec = parse_trade_post(
            {
                "post_id": f"goods-{idx}",
                "creator": "u_goods",
                "category": "trade",
                "pub_date": "2026-04-01T10:00:00+00:00",
                "title": title,
                "description": desc,
            },
            allow_llm=False,
        )
        assert rec is not None
        assert rec["vendor"] == "Unknown"
        assert rec["sku_key"] == "unknown"
        assert rec["asset_type"] != "vps"

    # 带明确商家名时，科罗娜 / The Plan 仍能正确命中
    dmit_corona = parse_trade_post(
        {
            "post_id": "goods-pos-1",
            "creator": "u_vps",
            "category": "trade",
            "pub_date": "2026-04-01T10:00:00+00:00",
            "title": "【出】大妈 科罗娜 49.9刀年付 溢价140出 原油",
            "description": "DMIT LAX.EB.CORONA",
        },
        allow_llm=False,
    )
    assert dmit_corona is not None
    assert dmit_corona["vendor"] == "DMIT"
    assert dmit_corona["sku_key"] == "dmit:lax-eb-corona"

    bwh_plan = parse_trade_post(
        {
            "post_id": "goods-pos-2",
            "creator": "u_vps",
            "category": "trade",
            "pub_date": "2026-04-01T10:00:00+00:00",
            "title": "【出】搬瓦工 The Plan v2 溢价200出 原油",
            "description": "92.8刀年付",
        },
        allow_llm=False,
    )
    assert bwh_plan is not None
    assert bwh_plan["vendor"] == "BandwagonHost"
    assert bwh_plan["sku_key"] == "bwh:the-plan"


def test_llm_rejects_nul_bytes_and_downgrades_unregistered_sku(tmp_path, monkeypatch):
    from app.db import init_db

    db_path = tmp_path / "llm_nul.db"
    init_db(db_path)
    # 直接校验 NUL 字节与孤立 surrogate 全部被拒绝
    nul_out = LLMRefineOutput.model_validate(
        {
            "vendor": "DMIT\x00injected",
            "sku_key": "dmit:lax-eb-wee\x00",
            "sku_label": "Bad\ud800Label",
            "direction": "sell\x00",
            "transfer_type": "原油\x00",
        }
    )
    assert nul_out.model_dump(exclude_none=True) == {}

    _mock_public_dns(monkeypatch)
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example.test/v1")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "5")
    close_llm_client()

    llm_body = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "asset_type": "vps",
                            "direction": "sell",
                            "vendor": "DMIT",
                            "sku_key": "dmit:hallucinated-super-999",
                            "sku_label": "DMIT\x00Hallucinated",
                            "net_premium_cny": 160,
                        },
                        ensure_ascii=False,
                    )
                }
            }
        ]
    }
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=llm_body, request=req))
    mock_client = httpx.Client(transport=transport)
    monkeypatch.setattr(parser_mod, "_get_llm_client", lambda: mock_client)

    try:
        rec = parse_trade_post(
            {
                "post_id": "llm-hallucinated-1",
                "creator": "u_llm",
                "category": "trade",
                "pub_date": "2026-04-01T10:00:00+00:00",
                "title": "【出】DMIT 绝版神秘款 私聊询价",
                "description": "大妈老款机器",
            },
            allow_llm=True,
            db_path=db_path,
        )
        assert rec is not None
        assert rec["vendor"] == "DMIT"
        # 非目录臆造 SKU 必须降级为 dmit:general，且不含 NUL 字符
        assert rec["sku_key"] == "dmit:general"
        assert "\x00" not in rec["sku_label"]
        assert rec["net_premium_cny"] == 160.0
    finally:
        mock_client.close()
        close_llm_client()


def test_llm_sku_change_syncs_catalog_region(tmp_path, monkeypatch):
    from app.db import init_db

    db_path = tmp_path / "llm_region.db"
    init_db(db_path)
    _mock_public_dns(monkeypatch)
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example.test/v1")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "5")
    close_llm_client()

    # 规则初解析会把无明确标价的 DMIT LAX.EB.WEE（region="LAX"）送入 LLM；
    # LLM 纠正为 dmit:hkg-eb 后，region 必须同步更新为 "HKG" 而非残留 "LAX"
    llm_body = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "asset_type": "vps",
                            "direction": "sell",
                            "vendor": "DMIT",
                            "sku_key": "dmit:hkg-eb",
                            "sku_label": "DMIT HKG.EB",
                            "net_premium_cny": 180,
                        },
                        ensure_ascii=False,
                    )
                }
            }
        ]
    }
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=llm_body, request=req))
    mock_client = httpx.Client(transport=transport)
    monkeypatch.setattr(parser_mod, "_get_llm_client", lambda: mock_client)

    try:
        rec = parse_trade_post(
            {
                "post_id": "llm-region-sync-1",
                "creator": "u_llm",
                "category": "trade",
                "pub_date": "2026-04-01T10:00:00+00:00",
                "title": "【出】DMIT LAX.EB.WEE 实际为香港机器 私聊询价",
                "description": "标题写错地区了，其实是 HKG.EB，私聊报价",
            },
            allow_llm=True,
            db_path=db_path,
        )
        assert rec is not None
        assert rec["parse_source"] == "llm"
        assert rec["vendor"] == "DMIT"
        assert rec["sku_key"] == "dmit:hkg-eb"
        assert rec["region"] == "HKG"
    finally:
        mock_client.close()
        close_llm_client()


def test_llm_downgrade_clears_stale_region(tmp_path, monkeypatch):
    from app.db import init_db

    db_path = tmp_path / "llm_downgrade.db"
    init_db(db_path)
    _mock_public_dns(monkeypatch)
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example.test/v1")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "5")
    close_llm_client()

    downgrade_payloads = [
        (
            {"asset_type": "vps", "vendor": "Unknown", "sku_key": "unknown"},
            "unknown",
        ),
        (
            {"asset_type": "vps", "vendor": "DMIT", "sku_key": "dmit:general"},
            "dmit:general",
        ),
        (
            {"asset_type": "non_vps", "vendor": "NonVPS", "sku_key": "non_vps"},
            "non_vps",
        ),
    ]

    for idx, (llm_fields, expected_sku) in enumerate(downgrade_payloads, start=1):
        llm_body = {"choices": [{"message": {"content": json.dumps(llm_fields, ensure_ascii=False)}}]}
        transport = httpx.MockTransport(lambda req, body=llm_body: httpx.Response(200, json=body, request=req))
        mock_client = httpx.Client(transport=transport)
        monkeypatch.setattr(parser_mod, "_get_llm_client", lambda c=mock_client: c)
        try:
            # 规则初解析命中 dmit:lax-eb-wee（region="LAX"），无价格触发 LLM 提纯
            rec = parse_trade_post(
                {
                    "post_id": f"llm-downgrade-{idx}",
                    "creator": "u_llm",
                    "category": "trade",
                    "pub_date": "2026-04-01T10:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 私聊询价",
                    "description": "具体看私聊",
                },
                allow_llm=True,
                db_path=db_path,
            )
            assert rec is not None
            assert rec["parse_source"] == "llm"
            assert rec["sku_key"] == expected_sku
            assert rec["region"] is None
        finally:
            mock_client.close()
            close_llm_client()


def test_llm_dynamic_catalog_injection_json_mode_fallback_and_quotas(tmp_path, monkeypatch):
    from sqlalchemy import select

    from app.admin_store import (
        clear_llm_json_mode_fallback_cache,
        create_admin_vendor,
        get_llm_usage_summary,
        save_ai_settings,
    )
    from app.db import dispose_all_engines, get_conn, init_db, llm_usage_daily
    from app.parser import llm_round_budget

    db_path = tmp_path / "llm_route_b.db"
    dispose_all_engines()
    init_db(db_path)
    clear_llm_json_mode_fallback_cache()
    _mock_public_dns(monkeypatch)

    # 新增一个自定义厂家与 SKU，验证动态注入进 LLM Prompt 且匹配商家置顶
    create_admin_vendor(
        {
            "vendor_id": "nebulavps",
            "name": "NebulaVPS",
            "display_name": "NebulaVPS",
            "priority": 3,
            "enabled": True,
            "aliases": ["nebulavps", "星云vps"],
            "skus": [
                {
                    "sku_key": "nebulavps:sjc-pro",
                    "label": "NebulaVPS SJC Pro",
                    "region": "SJC",
                    "patterns": [r"sjc[\s._-]*pro"],
                    "standalone_patterns": [],
                    "negative_patterns": [],
                }
            ],
        },
        db_path=db_path,
    )

    save_ai_settings(
        {
            "enabled": True,
            "base_url": "https://llm.example.test/v1",
            "api_key": "sk-test-route-b-1234",
            "model": "gpt-4o-mini",
            "timeout_seconds": 10,
            "json_mode": "auto",
            "max_calls_per_round": 2,
            "max_calls_per_day": 3,
        },
        db_path=db_path,
    )

    captured_requests: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        captured_requests.append(body)
        # 第 1 次带 response_format 返回 400 -> 触发自动去 response_format 重试 + 写入降级缓存
        if len(captured_requests) == 1 and body.get("response_format") == {"type": "json_object"}:
            return httpx.Response(400, json={"error": {"message": "response_format not supported"}}, request=req)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "asset_type": "vps",
                                    "direction": "sell",
                                    "trade_status": "active",
                                    "vendor": "NebulaVPS",
                                    "sku_key": "nebulavps:sjc-pro",
                                    "sku_label": "NebulaVPS SJC Pro",
                                    "net_premium_cny": 66.0,
                                },
                                ensure_ascii=False,
                            )
                        }
                    }
                ],
                "usage": {
                    "prompt_tokens": 120,
                    "completion_tokens": 30,
                    "total_tokens": 150,
                },
            },
            request=req,
        )

    mock_client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(parser_mod, "_get_llm_client", lambda: mock_client)

    try:
        post_tpl = {
            "creator": "u_neb",
            "category": "trade",
            "pub_date": "2026-06-01T10:00:00+00:00",
            "title": "【出】星云VPS 神秘款 私聊报价",
            "description": "自带原油，私聊看价",
        }

        # 单轮上限 = 2：前 2 条触发 LLM，第 3 条命中单轮配额跳过
        with llm_round_budget(2):
            r1 = parse_trade_post({**post_tpl, "post_id": "q1"}, allow_llm=True, db_path=db_path)
            r2 = parse_trade_post({**post_tpl, "post_id": "q2"}, allow_llm=True, db_path=db_path)
            r3 = parse_trade_post({**post_tpl, "post_id": "q3"}, allow_llm=True, db_path=db_path)

        assert r1 is not None and r1["parse_source"] == "llm" and r1["sku_key"] == "nebulavps:sjc-pro"
        assert r2 is not None and r2["parse_source"] == "llm"
        assert r3 is not None and r3["parse_source"] == "rules"  # 单轮超限跳过

        # 共发了 3 次 HTTP：第 1 次 400（含 response_format），第 2 次降级重试（无 response_format），
        # 第 3 次为 r2（命中降级缓存，直接不带 response_format）
        assert len(captured_requests) == 3
        assert captured_requests[0]["response_format"] == {"type": "json_object"}
        assert "response_format" not in captured_requests[1]
        assert "response_format" not in captured_requests[2]

        # 验证动态词典注入：包含 JSON 字样、包含新增 NebulaVPS 且因规则命中 NebulaVPS 而被置顶
        user_prompt = captured_requests[0]["messages"][1]["content"]
        assert "JSON" in user_prompt
        assert "nebulavps:sjc-pro" in user_prompt
        catalog_part = user_prompt.split("当前已启用厂家与标准 SKU 清单：\n", 1)[1].split("\n\n标题:", 1)[0]
        assert catalog_part.startswith("- NebulaVPS ")
        assert len(catalog_part) <= 2650

        # 再开启新的一轮（每日上限 = 3，已用 2）：r4 允许，r5 触发每日配额熔断
        with llm_round_budget(10):
            r4 = parse_trade_post({**post_tpl, "post_id": "q4"}, allow_llm=True, db_path=db_path)
            r5 = parse_trade_post({**post_tpl, "post_id": "q5"}, allow_llm=True, db_path=db_path)

        assert r4 is not None and r4["parse_source"] == "llm"
        assert r5 is not None and r5["parse_source"] == "rules"  # 每日配额超限跳过
        assert len(captured_requests) == 4

        # 核对 llm_usage_daily 与 get_llm_usage_summary
        with get_conn(db_path) as conn:
            rows = conn.execute(select(llm_usage_daily)).mappings().all()
            assert len(rows) == 1
            row = rows[0]
            assert row["calls"] == 3
            assert row["success_calls"] == 3
            assert row["failed_calls"] == 0
            assert row["json_fallback_calls"] == 1
            assert row["quota_skipped"] == 2  # r3 单轮跳过 + r5 每日跳过
            assert row["prompt_tokens"] == 360
            assert row["completion_tokens"] == 90
            assert row["total_tokens"] == 450

        summary = get_llm_usage_summary(days=7, db_path=db_path)
        assert summary["today"]["calls"] == 3
        assert summary["today"]["remaining_calls_today"] == 0
        assert summary["summary"]["success_rate"] == 1.0
        assert summary["summary"]["json_fallback_calls"] == 1
        assert summary["summary"]["quota_skipped"] == 2
    finally:
        mock_client.close()
        close_llm_client()
        clear_llm_json_mode_fallback_cache()


def test_trade_status_detection_and_negative_guards():
    # 1. 完结态与方向解耦：【已出】-> sell+closed，【已收】-> buy+closed
    r_sold = parse_trade_post(
        {
            "post_id": "st-1",
            "creator": "u1",
            "category": "trade",
            "pub_date": "2026-06-01T10:00:00+00:00",
            "title": "【已出】DMIT LAX.EB.WEE 溢价120",
            "description": "",
        },
        allow_llm=False,
    )
    assert r_sold is not None
    assert r_sold["direction"] == "sell"
    assert r_sold["trade_status"] == "closed"

    r_bought = parse_trade_post(
        {
            "post_id": "st-2",
            "creator": "u2",
            "category": "trade",
            "pub_date": "2026-06-01T10:00:00+00:00",
            "title": "【已收】搬瓦工 BiggerBox Pro 溢价90",
            "description": "",
        },
        allow_llm=False,
    )
    assert r_bought is not None
    assert r_bought["direction"] == "buy"
    assert r_bought["trade_status"] == "closed"

    # 正文末尾编辑完结声明 -> closed
    r_tail = parse_trade_post(
        {
            "post_id": "st-3",
            "creator": "u3",
            "category": "trade",
            "pub_date": "2026-06-01T10:00:00+00:00",
            "title": "【出】DMIT LAX.EB.WEE 溢价120出",
            "description": "配置1C1G，美西优化线路，原油带走。" + ("测试内容介绍。" * 20) + "更新：已出勿扰，谢谢大家。",
        },
        allow_llm=False,
    )
    assert r_tail is not None
    assert r_tail["trade_status"] == "closed"

    # 2. 守卫一：将来/条件句不判 closed
    for idx, phrase in enumerate(("出完封帖", "收到封帖", "出了就删", "秒出即停", "出掉即封"), start=1):
        r_fut = parse_trade_post(
            {
                "post_id": f"st-fut-{idx}",
                "creator": "uf",
                "category": "trade",
                "pub_date": "2026-06-01T10:00:00+00:00",
                "title": f"【出】DMIT LAX.EB.WEE 溢价120出 {phrase}",
                "description": f"带原油，{phrase}",
            },
            allow_llm=False,
        )
        assert r_fut is not None
        assert r_fut["trade_status"] == "active", f"将来/条件句 {phrase} 不应判为 closed"

    # 3. 守卫二：多台/再出语境不判 closed
    multi_cases = (
        ("【出】之前已出，现再出一台 DMIT LAX.EB.WEE 溢价120", ""),
        ("【出】DMIT LAX.EB.WEE 两台，第一台已出，还剩一台 溢价120", ""),
        ("【出】DMIT LAX.EB.WEE 第一台已出，再出第二台 溢价120", ""),
        ("【出】DMIT LAX.EB.WEE 溢价120", "已出一台，还有一台同款带原油"),
    )
    for idx, (title, desc) in enumerate(multi_cases, start=1):
        r_mul = parse_trade_post(
            {
                "post_id": f"st-mul-{idx}",
                "creator": "um",
                "category": "trade",
                "pub_date": "2026-06-01T10:00:00+00:00",
                "title": title,
                "description": desc,
            },
            allow_llm=False,
        )
        assert r_mul is not None
        assert r_mul["trade_status"] == "active", f"多台语境 {title} 不应判为 closed"

    # 4. 守卫三：正文中段历史回忆不误伤（首尾 80 字外）
    middle_desc = (
        "这台机器是今年初购入的 DMIT LAX.EB.WEE，线路表现一直非常稳定，延迟低丢包少，适合个人建站和日常使用，带原邮支持改密。"
        "顺便提一句去年手里那台老款已经已出掉了，现在这台是因为最近换了别的区机房闲置吃灰所以挂出来回血。"
        "续费39.9刀年付，2026-10-01到期，支持先款或论坛中介交易，价格已经非常合理，欢迎有需要的朋友私聊联系，非诚勿扰，谢谢！"
    )
    r_mid = parse_trade_post(
        {
            "post_id": "st-mid-1",
            "creator": "umid",
            "category": "trade",
            "pub_date": "2026-06-01T10:00:00+00:00",
            "title": "【出】DMIT LAX.EB.WEE 溢价120出 原油",
            "description": middle_desc,
        },
        allow_llm=False,
    )
    assert r_mid is not None
    assert r_mid["trade_status"] == "active"


def test_debug_parse_trade_post_readonly_and_full_trace(tmp_path):
    from sqlalchemy import func, select

    from app.cache import api_cache
    from app.db import dispose_all_engines, get_conn, init_db, raw_posts, trade_records
    from app.parser import debug_parse_trade_post

    db_path = tmp_path / "sandbox_ro.db"
    dispose_all_engines()
    init_db(db_path)
    api_cache.clear()
    api_cache.get_or_set("sentinel_key", lambda: {"v": 1})

    # 测试带 negative_patterns 排除（BiggerBox 普通版会命中 bwh:biggerbox-pro 的匹配或反向排除验证）与将来条件守卫
    out = debug_parse_trade_post(
        {
            "title": "【出】搬瓦工 BiggerBox 37刀年付 溢价80出 出完封帖",
            "description": "非 Pro 普通版大盒子，带原油出。",
            "category": "trade",
            "pub_date": "2026-06-01T10:00:00+00:00",
        },
        allow_llm=False,
        db_path=db_path,
    )
    assert out["is_trade_post"] is True
    assert out["result"] is not None
    assert out["result"]["vendor"] == "BandwagonHost"
    assert out["result"]["sku_key"] == "bwh:biggerbox"
    assert out["result"]["trade_status"] == "active"

    tr = out["trace"]
    assert tr["is_trade_post"]["matched"] is True
    assert tr["vendor"]["matched"] == "BandwagonHost"
    assert tr["vendor"]["alias"] == "搬瓦工"
    assert tr["sku"]["match_type"] == "pattern"
    assert tr["sku"]["matched_pattern"] is not None
    assert tr["trade_status"]["value"] == "active"
    assert tr["trade_status"]["reason"] == "guard:future_conditional"
    assert tr["pricing"]["price_mode"] == "premium"
    assert tr["pricing"]["net_premium_cny"] == 80.0
    assert tr["llm_called"] is False
    assert isinstance(tr["latency_ms"], int)

    # 严格纯只读：绝不写库、绝不清缓存
    assert len(api_cache) == 1
    with get_conn(db_path) as conn:
        assert conn.execute(select(func.count()).select_from(raw_posts)).scalar_one() == 0
        assert conn.execute(select(func.count()).select_from(trade_records)).scalar_one() == 0


def test_llm_daily_quota_storage_error_fails_closed(tmp_path, monkeypatch):
    from sqlalchemy import text

    from app.admin_store import clear_llm_json_mode_fallback_cache, save_ai_settings
    from app.db import dispose_all_engines, get_conn, init_db
    from app.parser import debug_parse_trade_post

    db_path = tmp_path / "llm_quota_fail_closed.db"
    dispose_all_engines()
    init_db(db_path)
    clear_llm_json_mode_fallback_cache()
    _mock_public_dns(monkeypatch)

    save_ai_settings(
        {
            "enabled": True,
            "base_url": "https://llm.example.test/v1",
            "api_key": "sk-test-fail-closed-1234",
            "model": "gpt-4o-mini",
            "timeout_seconds": 10,
            "json_mode": "auto",
            "max_calls_per_round": 10,
            "max_calls_per_day": 5,
        },
        db_path=db_path,
    )

    # 删除 llm_usage_daily 表模拟配额存储故障
    with get_conn(db_path) as conn:
        conn.execute(text("DROP TABLE llm_usage_daily"))

    outbound_calls: list[int] = []

    def handler(req: httpx.Request) -> httpx.Response:
        outbound_calls.append(1)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"vendor":"DMIT","sku_key":"dmit:lax-eb-wee"}'}}]},
            request=req,
        )

    mock_client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(parser_mod, "_get_llm_client", lambda: mock_client)

    try:
        post = {
            "post_id": "fc-1",
            "creator": "u_fc",
            "category": "trade",
            "pub_date": "2026-06-01T10:00:00+00:00",
            "title": "【出】DMIT 神秘款 私聊询价",
            "description": "具体私聊",
        }
        rec = parse_trade_post(post, allow_llm=True, db_path=db_path)
        assert rec is not None
        assert rec["parse_source"] == "rules"
        assert len(outbound_calls) == 0

        dbg = debug_parse_trade_post(post, allow_llm=True, db_path=db_path)
        assert dbg["trace"]["llm_called"] is False
        assert dbg["trace"]["llm_status"] == "quota_storage_error"
        assert len(outbound_calls) == 0

        # 额外回归：SQLite 文件完全不存在且配置有限日配额（max_calls_per_day=5）时同样必须 fail-closed
        missing_db = tmp_path / "nonexistent_subdir" / "missing.db"
        monkeypatch.setattr(
            parser_mod,
            "get_effective_ai_config",
            lambda db_path=None: {
                "enabled": True,
                "base_url": "https://llm.example.test/v1",
                "api_key": "sk-test-missing-db-1234",
                "model": "gpt-4o-mini",
                "timeout": 10.0,
                "timeout_seconds": 10.0,
                "json_mode": "auto",
                "max_calls_per_round": 10,
                "max_calls_per_day": 5,
                "source": "env",
                "updated_at": None,
            },
        )
        rec_missing = parse_trade_post(post, allow_llm=True, db_path=missing_db)
        assert rec_missing is not None
        assert rec_missing["parse_source"] == "rules"
        dbg_missing = debug_parse_trade_post(post, allow_llm=True, db_path=missing_db)
        assert dbg_missing["trace"]["llm_called"] is False
        assert dbg_missing["trace"]["llm_status"] == "quota_storage_error"
        assert len(outbound_calls) == 0
        assert not missing_db.exists()
    finally:
        mock_client.close()
        close_llm_client()


def test_trade_status_cross_title_body_guards_and_llm_locks(tmp_path, monkeypatch):
    from app.db import init_db
    from app.parser import debug_parse_trade_post

    db_path = tmp_path / "trade_status_guards.db"
    init_db(db_path)
    _mock_public_dns(monkeypatch)
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example.test/v1")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "gpt-4o-mini")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "5")
    close_llm_client()

    # 1. 否定词守卫：尚未封帖 -> active (guard:negated_close)
    d1 = debug_parse_trade_post(
        {
            "title": "出 DMIT VPS，尚未封帖",
            "description": "39.9刀年付 溢价100出",
            "category": "trade",
            "pub_date": "2026-06-01T10:00:00+00:00",
        },
        allow_llm=False,
        db_path=db_path,
    )
    assert d1["result"] is not None
    assert d1["result"]["trade_status"] == "active"
    assert d1["trace"]["trade_status"]["reason"] == "guard:negated_close"

    # 2. 标题【已出】+ 正文多台剩余库存（无全部完结）-> 跨标题正文守卫仍判 active (guard:multi_item_remaining)
    d2 = debug_parse_trade_post(
        {
            "title": "【已出】DMIT VPS 溢价100",
            "description": "第一台已出，还剩一台在售，继续同价出。",
            "category": "trade",
            "pub_date": "2026-06-01T10:00:00+00:00",
        },
        allow_llm=False,
        db_path=db_path,
    )
    assert d2["result"] is not None
    assert d2["result"]["trade_status"] == "active"
    assert d2["trace"]["trade_status"]["reason"] == "guard:multi_item_remaining"

    # 2b. 多台全部完结：标题「两台均已出」+ 正文「第一台已出，第二台也已出」-> 必须判 closed 而非误锁 active
    d2_all = debug_parse_trade_post(
        {
            "title": "【已出】DMIT VPS 两台均已出",
            "description": "第一台已出，第二台也已出，感谢支持。",
            "category": "trade",
            "pub_date": "2026-06-01T10:00:00+00:00",
        },
        allow_llm=False,
        db_path=db_path,
    )
    assert d2_all["result"] is not None
    assert d2_all["result"]["trade_status"] == "closed"

    # 2c. 正文前段保留历史「第一台已出，还剩一台」+ 末尾补「更新：两台均已出」-> 末尾全部完结覆盖旧库存说明，判 closed
    d2_tail_upd = debug_parse_trade_post(
        {
            "title": "【出】DMIT LAX.EB.WEE 溢价100",
            "description": "第一台已出，还剩一台，带原油出。\n更新：两台均已出",
            "category": "trade",
            "pub_date": "2026-06-01T10:00:00+00:00",
        },
        allow_llm=False,
        db_path=db_path,
    )
    assert d2_tail_upd["result"] is not None
    assert d2_tail_upd["result"]["trade_status"] == "closed"

    # 2d. 序数多台成交但仍有剩余：第一台已出，第二台也已出，还剩一台在售 -> 必须判 active (guard:multi_item_remaining)
    d2_still_one = debug_parse_trade_post(
        {
            "title": "【出】DMIT LAX.EB.WEE 溢价100",
            "description": "第一台已出，第二台也已出，还剩一台在售，带原油。",
            "category": "trade",
            "pub_date": "2026-06-01T10:00:00+00:00",
        },
        allow_llm=False,
        db_path=db_path,
    )
    assert d2_still_one["result"] is not None
    assert d2_still_one["result"]["trade_status"] == "active"
    assert d2_still_one["trace"]["trade_status"]["reason"] == "guard:multi_item_remaining"

    # 2e. 末尾更新语句本身仍含剩余库存：「更新：第一台已出，还剩一台在售」-> 绝不误判 closed，保留 active
    d2_upd_still_active = debug_parse_trade_post(
        {
            "title": "【出】DMIT LAX.EB.WEE 溢价100",
            "description": "手上有两台小鸡。\n更新：第一台已出，还剩一台在售",
            "category": "trade",
            "pub_date": "2026-06-01T10:00:00+00:00",
        },
        allow_llm=False,
        db_path=db_path,
    )
    assert d2_upd_still_active["result"] is not None
    assert d2_upd_still_active["result"]["trade_status"] == "active"
    assert d2_upd_still_active["trace"]["trade_status"]["reason"] == "guard:multi_item_remaining"

    # 3. 规则已触发守卫时，LLM 返回 trade_status="closed" 不得覆写为 closed
    llm_try_close = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "asset_type": "vps",
                            "direction": "sell",
                            "trade_status": "closed",
                            "vendor": "DMIT",
                            "sku_key": "dmit:lax-eb-wee",
                            "net_premium_cny": 100.0,
                        }
                    )
                }
            }
        ]
    }
    mock_client_1 = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=llm_try_close, request=req))
    )
    monkeypatch.setattr(parser_mod, "_get_llm_client", lambda: mock_client_1)
    try:
        r_guard_lock = parse_trade_post(
            {
                "post_id": "guard-lock-1",
                "creator": "u1",
                "category": "trade",
                "pub_date": "2026-06-01T10:00:00+00:00",
                "title": "出 DMIT 神秘款，尚未封帖 私聊",
                "description": "出完封帖",
            },
            allow_llm=True,
            db_path=db_path,
        )
        assert r_guard_lock is not None
        assert r_guard_lock["parse_source"] == "llm"
        assert r_guard_lock["trade_status"] == "active"
    finally:
        mock_client_1.close()
        close_llm_client()

    # 4. 标题明确【已出】且无守卫时，LLM 返回 direction="buy" 与 trade_status="active" 均不得覆写
    llm_flip_dir = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "asset_type": "vps",
                            "direction": "buy",
                            "trade_status": "active",
                            "vendor": "DMIT",
                            "sku_key": "dmit:lax-eb-wee",
                            "net_premium_cny": 90.0,
                        }
                    )
                }
            }
        ]
    }
    mock_client_2 = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=llm_flip_dir, request=req))
    )
    monkeypatch.setattr(parser_mod, "_get_llm_client", lambda: mock_client_2)
    try:
        r_title_lock = parse_trade_post(
            {
                "post_id": "title-lock-1",
                "creator": "u2",
                "category": "trade",
                "pub_date": "2026-06-01T10:00:00+00:00",
                "title": "【已出】DMIT 神秘款 私聊",
                "description": "老款机器",
            },
            allow_llm=True,
            db_path=db_path,
        )
        assert r_title_lock is not None
        assert r_title_lock["parse_source"] == "llm"
        assert r_title_lock["trade_status"] == "closed"
        assert r_title_lock["direction"] == "sell"
    finally:
        mock_client_2.close()
        close_llm_client()


def test_llm_json_mode_on_reasoning_retry_cache_guard_and_catalog_budget(tmp_path, monkeypatch):
    from app.admin_store import (
        clear_llm_json_mode_fallback_cache,
        get_llm_usage_summary,
        is_llm_json_mode_unsupported,
        save_ai_settings,
    )
    from app.db import dispose_all_engines, init_db
    from app.parser import _build_compact_sku_catalog_prompt

    db_path = tmp_path / "llm_polish7.db"
    dispose_all_engines()
    init_db(db_path)
    clear_llm_json_mode_fallback_cache()
    _mock_public_dns(monkeypatch)

    # 1. json_mode="on" 时即使推理模型也必须显式尝试 json_object；且若去 response_format 重试仍失败，不污染降级缓存
    save_ai_settings(
        {
            "enabled": True,
            "base_url": "https://llm.example.test/v1",
            "api_key": "sk-test-polish7-1234",
            "model": "deepseek-reasoner",
            "timeout_seconds": 10,
            "json_mode": "on",
            "max_calls_per_round": 10,
            "max_calls_per_day": 20,
        },
        db_path=db_path,
    )

    seen_bodies: list[dict] = []

    def handler_retry_fail(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_bodies.append(body)
        if "response_format" in body:
            return httpx.Response(400, json={"error": {"message": "bad request"}}, request=req)
        return httpx.Response(500, json={"error": {"message": "upstream 500"}}, request=req)

    mock_client = httpx.Client(transport=httpx.MockTransport(handler_retry_fail))
    monkeypatch.setattr(parser_mod, "_get_llm_client", lambda: mock_client)
    try:
        post = {
            "post_id": "p7-1",
            "creator": "u7",
            "category": "trade",
            "pub_date": "2026-06-01T10:00:00+00:00",
            "title": "【出】DMIT 神秘款 私聊",
            "description": "私聊",
        }
        rec = parse_trade_post(post, allow_llm=True, db_path=db_path)
        assert rec is not None and rec["parse_source"] == "rules"
        assert len(seen_bodies) == 2
        assert seen_bodies[0].get("response_format") == {"type": "json_object"}
        assert "response_format" not in seen_bodies[1]
        # 重试失败不得写入降级缓存
        assert is_llm_json_mode_unsupported("https://llm.example.test/v1", "deepseek-reasoner") is False
        usage = get_llm_usage_summary(days=7, db_path=db_path)
        assert usage["today"]["calls"] == 1
        assert usage["today"]["failed_calls"] == 1
        assert usage["today"]["success_calls"] == 0
    finally:
        mock_client.close()
        close_llm_client()

    # 2. _build_compact_sku_catalog_prompt 严格 <= 2500 且不截断任何完整 sku_key
    huge_skus = [
        {"sku_key": f"mega:plan-{i:03d}-super-long-edition", "label": f"Mega Plan {i}", "region": "LAX"}
        for i in range(120)
    ]
    huge_catalog = {
        "vendors": [
            {"id": "mega", "name": "MegaHost", "priority": 1, "skus": huge_skus},
        ]
    }
    monkeypatch.setattr(parser_mod, "load_vendor_catalog", lambda db_path=None, include_disabled=False: huge_catalog)
    prompt_text = _build_compact_sku_catalog_prompt(rule_vendor="MegaHost", max_chars=2500)
    assert len(prompt_text) <= 2500
    assert "...（其余低优先级条目省略）" in prompt_text
    # 验证不含被拦腰截断的 sku_key
    first_line = prompt_text.splitlines()[0]
    tokens = first_line.split(": ", 1)[1].split(", ")
    valid_tokens = {f"{s['sku_key']}({s['label']})" for s in huge_skus}
    assert len(tokens) > 10
    assert all(tok in valid_tokens for tok in tokens)


def test_calculate_residual_value_and_no_db_default_fx():
    from datetime import datetime, timezone
    from app.parser import calculate_residual_value

    ref = datetime(2026, 4, 1, 0, 0, 0, tzinfo=timezone.utc)
    # 1. 已过期日期严格返回 None
    assert calculate_residual_value(39.9, "USD", "yearly", "2026-03-31", ref) is None
    # 2. 默认汇率（无 DB 文件零 IO）正常计算：183/365 * (39 * 7.25)
    val = calculate_residual_value(39.0, "USD", "yearly", "2026-10-01", ref)
    assert val == pytest.approx(141.76, abs=0.5)
    # 3. 显式传入 fx_rates 生效
    val_custom = calculate_residual_value(100.0, "USD", "yearly", "2027-04-01", ref, fx_rates={"USD": 8.0, "CNY": 1.0})
    assert val_custom == 800.0
    # 4. 超远期日期按 cycle_days * 2 封顶
    val_capped = calculate_residual_value(100.0, "CNY", "yearly", "2035-04-01", ref, fx_rates={"CNY": 1.0})
    assert val_capped == 200.0


def test_calculator_copied_listing_roundtrip_parse():
    """P1-3：验证计算器复制的挂单文案经 parse_trade_post 往返精准还原全部核心交易字段。"""
    # 1. 正溢价挂单文案
    pos_text = "\n".join(
        [
            "【出】DMIT LAX.EB.WEE 年付39.9USD 2026-10-01到期 剩余价值+120.00元出",
            "📅 交易日期：2026-04-01",
            "💹 参考汇率：1USD≈7.25CNY",
            "💰 续费价格：39.9USD/年付（约289.28元）",
            "⏳ 到期日期：2026-10-01（剩余183.0天）",
            "💎 剩余价值：145.04元",
            "🧾 溢价/总价：+120.00元/265.04元",
        ]
    )
    lines1 = pos_text.splitlines()
    rec1 = parse_trade_post(
        {
            "post_id": "calc-rt-1",
            "creator": "calc_seller",
            "category": "trade",
            "pub_date": "2026-04-01T00:00:00+00:00",
            "title": lines1[0],
            "description": "\n".join(lines1[1:]),
        },
        allow_llm=False,
    )
    assert rec1 is not None
    assert rec1["sku_key"] == "dmit:lax-eb-wee"
    assert rec1["direction"] == "sell"
    assert rec1["price_mode"] == "residual_plus"
    assert rec1["expire_date"] == "2026-10-01"
    assert rec1["renew_price"] == 39.9
    assert rec1["renew_currency"] == "USD"
    assert rec1["billing_cycle"] == "yearly"
    assert rec1["residual_value_cny"] == 145.04
    assert rec1["net_premium_cny"] == 120.0
    assert rec1["ask_price_cny"] == 265.04

    # 2. 折价（负溢价）挂单文案
    neg_text = "\n".join(
        [
            "【出】BandwagonHost BiggerBox Pro 年付39USD 2026-10-01到期 剩余价值-25.50元出",
            "📅 交易日期：2026-04-01",
            "💹 参考汇率：1USD≈7.25CNY",
            "💰 续费价格：39USD/年付（约282.75元）",
            "⏳ 到期日期：2026-10-01（剩余183.0天）",
            "💎 剩余价值：141.76元",
            "🧾 溢价/总价：-25.50元/116.26元",
        ]
    )
    lines2 = neg_text.splitlines()
    rec2 = parse_trade_post(
        {
            "post_id": "calc-rt-2",
            "creator": "calc_seller2",
            "category": "trade",
            "pub_date": "2026-04-01T00:00:00+00:00",
            "title": lines2[0],
            "description": "\n".join(lines2[1:]),
        },
        allow_llm=False,
    )
    assert rec2 is not None
    assert rec2["sku_key"] == "bwh:biggerbox-pro"
    assert rec2["price_mode"] == "residual_plus"
    assert rec2["expire_date"] == "2026-10-01"
    assert rec2["net_premium_cny"] == -25.5
    assert rec2["ask_price_cny"] == 116.26

    # 3. 仅计算残值（未填一口价）时绝不把残值误判为一口总价
    no_ask_text = "\n".join(
        [
            "【出】DMIT LAX.EB.WEE 年付39.9USD 2026-10-01到期",
            "📅 交易日期：2026-04-01",
            "💹 参考汇率：1USD≈7.25CNY",
            "💰 续费价格：39.9USD/年付（约289.28元）",
            "⏳ 到期日期：2026-10-01（剩余183.0天）",
            "💎 剩余价值：145.04元",
        ]
    )
    lines3 = no_ask_text.splitlines()
    rec3 = parse_trade_post(
        {
            "post_id": "calc-rt-3",
            "creator": "calc_seller3",
            "category": "trade",
            "pub_date": "2026-04-01T00:00:00+00:00",
            "title": lines3[0],
            "description": "\n".join(lines3[1:]),
        },
        allow_llm=False,
    )
    assert rec3 is not None
    assert rec3["sku_key"] == "dmit:lax-eb-wee"
    assert rec3["residual_value_cny"] == 145.04
    assert rec3["ask_price_cny"] is None
    assert rec3["net_premium_cny"] is None

    # 4. 2030-01-01 跨十年完整日期不降级误判为 2027-01-01
    rec_2030 = parse_trade_post(
        {
            "post_id": "calc-rt-2030",
            "creator": "calc_seller4",
            "category": "trade",
            "pub_date": "2027-06-01T00:00:00+00:00",
            "title": "【出】DMIT LAX.EB.WEE 三年付100USD 2030-01-01到期 明盘500元出",
            "description": "⏳ 到期日期：2030-01-01",
        },
        allow_llm=False,
    )
    assert rec_2030 is not None
    assert rec_2030["expire_date"] == "2030-01-01"
    assert rec_2030["ask_price_cny"] == 500.0

    # 5. 精确十进制 ROUND_HALF_UP 舍入边界（前后端 100% 分毫不差）：
    #    10.50 * 7.25 = 76.125 -> 76.13；1.06 * 7.25 = 7.685 -> 7.69
    from datetime import datetime, timezone
    from app.parser import calculate_residual_value

    ref_round = datetime(2026, 4, 1, 0, 0, 0, tzinfo=timezone.utc)
    res_round = calculate_residual_value(
        10.50,
        "USD",
        "yearly",
        "2027-04-01",
        ref_round,
        fx_rates={"USD": 7.25, "CNY": 1.0},
    )
    assert res_round == 76.13

    res_round_106 = calculate_residual_value(
        1.06,
        "USD",
        "yearly",
        "2027-04-01",
        ref_round,
        fx_rates={"USD": 7.25, "CNY": 1.0},
    )
    assert res_round_106 == 7.69

    # 6. 已过期但显式填写一口价的复制文案往返解析：保留明盘一口价且残值/净溢价为 None
    expired_ask_text = "\n".join(
        [
            "【出】DMIT LAX.EB.WEE 年付39.9USD 2026-03-01到期 明盘130.00元出",
            "📅 交易日期：2026-04-01",
            "💹 参考汇率：1USD≈7.25CNY",
            "💰 续费价格：39.9USD/年付（约289.28元）",
            "⏳ 到期日期：2026-03-01（已过期）",
            "🧾 明盘：¥130.00",
        ]
    )
    lines4 = expired_ask_text.splitlines()
    rec_exp = parse_trade_post(
        {
            "post_id": "calc-rt-exp",
            "creator": "calc_seller5",
            "category": "trade",
            "pub_date": "2026-04-01T00:00:00+00:00",
            "title": lines4[0],
            "description": "\n".join(lines4[1:]),
        },
        allow_llm=False,
    )
    assert rec_exp is not None
    assert rec_exp["sku_key"] == "dmit:lax-eb-wee"
    assert rec_exp["expire_date"] == "2026-03-01"
    assert rec_exp["residual_value_cny"] is None
    assert rec_exp["price_mode"] == "total"
    assert rec_exp["ask_price_cny"] == 130.0
    assert rec_exp["net_premium_cny"] is None

    # 7. 计算器标准模板显式明盘特殊金额 ¥0 与 ¥2026 精准往返（绝不放宽普通自由文本年份黑名单）
    for special_price in (0.0, 2026.0):
        sp_text = "\n".join(
            [
                f"【出】DMIT LAX.EB.WEE 年付39.9USD 2026-03-01到期 明盘{special_price:.2f}元出",
                "📅 交易日期：2026-04-01",
                "💹 参考汇率：1USD≈7.25CNY",
                "⏳ 到期日期：2026-03-01（已过期）",
                f"🧾 明盘：¥{special_price:.2f}",
            ]
        )
        sp_lines = sp_text.splitlines()
        rec_sp = parse_trade_post(
            {
                "post_id": f"calc-rt-sp-{int(special_price)}",
                "creator": "calc_sp",
                "category": "trade",
                "pub_date": "2026-04-01T00:00:00+00:00",
                "title": sp_lines[0],
                "description": "\n".join(sp_lines[1:]),
            },
            allow_llm=False,
        )
        assert rec_sp is not None
        assert rec_sp["price_mode"] == "total"
        assert rec_sp["ask_price_cny"] == special_price
        assert rec_sp["residual_value_cny"] is None

    # 普通自由文本中的年份 2026 仍被黑名单拦截，绝不误认成总价
    rec_free = parse_trade_post(
        {
            "post_id": "calc-rt-free-year",
            "creator": "free_u",
            "category": "trade",
            "pub_date": "2026-04-01T00:00:00+00:00",
            "title": "【出】DMIT LAX.EB.WEE 2026款 私聊询价",
            "description": "总价 2026 看私聊",
        },
        allow_llm=False,
    )
    assert rec_free is not None
    assert rec_free["ask_price_cny"] is None


def test_trade_status_multi_updates_after_strip_html_takes_latest():
    """路线 B 边缘清零：正文多段「更新：…」经 strip_html 折成单行后仍独立切分并取最新状态。"""
    from app.parser import strip_html

    # 1. 多段更新折成单行：前一条仍有库存，后一条明确全量完结 -> closed
    desc_html_closed = "<p>手上有两台。</p><br>更新：第一台已出，还剩一台在售。<br>更新：两台均已出。"
    rec_closed = parse_trade_post(
        {
            "post_id": "multi-upd-closed",
            "creator": "u_upd1",
            "category": "trade",
            "pub_date": "2026-06-01T10:00:00+00:00",
            "title": "【出】DMIT LAX.EB.WEE 溢价100出",
            "description": strip_html(desc_html_closed),
        },
        allow_llm=False,
    )
    assert rec_closed is not None
    assert rec_closed["trade_status"] == "closed"

    # 2. 旧标题已出，正文末尾最新更新「买家鸽了，还剩一台在售」-> 以最新更新为准判 active
    desc_html_reopen = "<p>第一台已出，第二台已出。</p><br>更新：买家鸽了，还剩一台在售"
    rec_reopen = parse_trade_post(
        {
            "post_id": "multi-upd-reopen",
            "creator": "u_upd2",
            "category": "trade",
            "pub_date": "2026-06-01T10:00:00+00:00",
            "title": "【已出】DMIT LAX.EB.WEE 两台均已出",
            "description": strip_html(desc_html_reopen),
        },
        allow_llm=False,
    )
    assert rec_reopen is not None
    assert rec_reopen["trade_status"] == "active"


def test_trade_status_future_plan_retention_note_and_desc_update_llm_lock(tmp_path, monkeypatch):
    """P1-2: 将来计划语句守卫、留帖说明不干扰已出状态，以及正文更新判 closed 锁定不被 LLM 覆写。"""
    from app.db import init_db
    from app.parser import debug_parse_trade_post

    db_path = tmp_path / "trade_status_p1_2.db"
    init_db(db_path)
    _mock_public_dns(monkeypatch)
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example.test/v1")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "gpt-4o-mini")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "5")
    close_llm_client()

    # 1. 将来计划更新语句（预计明天全部出完再封帖）-> 必须保持 active
    d_plan = debug_parse_trade_post(
        {
            "title": "【出】DMIT LAX.EB.WEE 溢价100出",
            "description": "正常在售。更新：预计明天全部出完再封帖。",
            "category": "trade",
            "pub_date": "2026-06-01T10:00:00+00:00",
        },
        allow_llm=False,
        db_path=db_path,
    )
    assert d_plan["result"] is not None
    assert d_plan["result"]["trade_status"] == "active"
    assert d_plan["trace"]["trade_status"]["reason"] == "guard:future_conditional"

    # 2. 留帖说明（「不删帖，留作参考」）不得推翻标题【已出】状态 -> 保持 closed
    d_keep = debug_parse_trade_post(
        {
            "title": "【已出】DMIT LAX.EB.WEE 溢价100",
            "description": "已给老哥。更新：不删帖，留作参考。",
            "category": "trade",
            "pub_date": "2026-06-01T10:00:00+00:00",
        },
        allow_llm=False,
        db_path=db_path,
    )
    assert d_keep["result"] is not None
    assert d_keep["result"]["trade_status"] == "closed"

    # 3. 标题未标已出但正文更新明确宣告成交（desc_update_*），即便 LLM 误返 trade_status="active" 也不得覆写
    def llm_returns_active(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": (
                                '{"vendor":"DMIT","sku_key":"dmit:lax-eb-wee",'
                                '"direction":"sell","trade_status":"active","confidence":0.95}'
                            )
                        }
                    }
                ]
            },
            request=req,
        )

    mock_client = httpx.Client(transport=httpx.MockTransport(llm_returns_active))
    monkeypatch.setattr(parser_mod, "_get_llm_client", lambda: mock_client)
    try:
        # 故意不写已知 SKU 和价格，触发 LLM 提纯
        rec_locked = parse_trade_post(
            {
                "post_id": "p1-2-lock-desc-update",
                "creator": "u_lock_upd",
                "category": "trade",
                "pub_date": "2026-06-01T10:00:00+00:00",
                "title": "【出】DMIT 神秘限量鸡 私聊",
                "description": "配置私聊。\n更新：已出封帖。",
            },
            allow_llm=True,
            db_path=db_path,
        )
        assert rec_locked is not None
        assert rec_locked["parse_source"] == "llm"
        assert rec_locked["trade_status"] == "closed"
    finally:
        mock_client.close()
        close_llm_client()


def test_residual_value_single_step_exact_rational_rounding():
    """P1-3: 残值必须单步精确有理数乘除后最终 ROUND_HALF_UP 到分，杜绝中间除零点截断误差。"""
    from datetime import datetime, timezone
    from app.parser import calculate_residual_value

    # 月付 0.18 CNY，到期 2026-04-12T00:00:00Z，当前 2026-04-01T04:00:00Z
    # 精确剩余 = 10天20小时 = 936_000_000 ms，周期 30 天 = 2_592_000_000 ms
    # 精确值 = 0.18 * 936_000_000 / 2_592_000_000 = 13 / 200 = 0.065 -> ROUND_HALF_UP => 0.07
    ref_dt = datetime(2026, 4, 1, 4, 0, 0, tzinfo=timezone.utc)
    res = calculate_residual_value(
        0.18,
        "CNY",
        "monthly",
        "2026-04-12",
        ref_dt,
        fx_rates={"CNY": 1.0},
    )
    assert res == 0.07


def test_trade_status_update_post_management_remarks_never_reopen_closed_title():
    """P1-2: 更新片段仅涉及「预计明天封帖 / 暂不封帖 / 先不封帖」等管理说明时，绝不推翻标题【已出】状态。"""
    from app.parser import strip_html

    # 1. 标题【已出】+ 更新仅说何时封帖/暂不封帖 -> 保持 closed（经 strip_html 折成单行验证）
    closed_cases = (
        ("【已出】DMIT VPS 溢价100", "<p>已给老哥。</p><br>更新：预计明天封帖，留作参考"),
        ("【已出】DMIT VPS 溢价100", "<p>已给老哥。</p><br>更新：暂不封帖，留作参考"),
        ("【已出】DMIT VPS 溢价100", "<p>已给老哥。</p><br>更新：先不封帖，留作参考"),
        ("【出】DMIT VPS 溢价100", "<p>配置私聊。</p><br>更新：已出。<br>更新：暂不封帖，留作参考"),
    )
    for idx, (title, raw_html) in enumerate(closed_cases, start=1):
        rec = parse_trade_post(
            {
                "post_id": f"p1-2-mgmt-closed-{idx}",
                "creator": "u_mgmt",
                "category": "trade",
                "pub_date": "2026-06-01T10:00:00+00:00",
                "title": title,
                "description": strip_html(raw_html),
            },
            allow_llm=False,
        )
        assert rec is not None
        assert rec["trade_status"] == "closed", f"用例 {idx} 不应被纯封帖管理说明改回 active: {title} | {raw_html}"

    # 2. 明确包含成交未完成/恢复在售语义（预计明天全部出完再封帖 / 买家鸽了还剩一台在售）-> 必须保持 active
    active_cases = (
        ("【出】DMIT LAX.EB.WEE 溢价100出", "<p>正常在售。</p><br>更新：预计明天全部出完再封帖"),
        ("【已出】DMIT LAX.EB.WEE 溢价100", "<p>第一台已出。</p><br>更新：买家鸽了，还剩一台在售"),
        ("出 DMIT VPS，尚未封帖", "<p>39.9刀年付 溢价100出</p>"),
    )
    for idx, (title, raw_html) in enumerate(active_cases, start=1):
        rec = parse_trade_post(
            {
                "post_id": f"p1-2-mgmt-active-{idx}",
                "creator": "u_mgmt2",
                "category": "trade",
                "pub_date": "2026-06-01T10:00:00+00:00",
                "title": title,
                "description": strip_html(raw_html),
            },
            allow_llm=False,
        )
        assert rec is not None
        assert rec["trade_status"] == "active", f"用例 {idx} 应保持 active: {title} | {raw_html}"


def test_only_trade_category_posts_are_tracked_for_pricing():
    """价格与交易追踪严格限定在 trade 频道，非 trade 频道即使标题含动作/价格/商家也必须忽略。"""
    non_trade_cases = [
        ("daily", "鸡的溢价回本期超过商家当前寿命的还是悠着点吧", "讨论 DMIT 溢价 300 值不值"),
        ("daily", "收个voxi优惠码，8r，等级高优先", "明盘 8 元收"),
        ("info", "【出】DMIT LAX.EB.WEE 溢价200出", "39.9刀年付 溢价200出"),
        ("review", "出掉搬瓦工 BiggerBox 之后的体验总结 溢价100", "实测记录"),
        ("carpool", "拼车 50r/月 收合租队友", "长期稳定"),
        ("tech", "求助：DMIT 39.9刀 续费 100元 出问题了", "网络不通"),
        ("", "【出】搬瓦工 BiggerBox 溢价100出", "缺少频道标记不应误判"),
    ]
    for idx, (cat, title, desc) in enumerate(non_trade_cases, start=1):
        rec = parse_trade_post(
            {
                "post_id": f"non-trade-{idx}",
                "creator": "u_chat",
                "category": cat,
                "pub_date": "2026-12-06T10:00:00+00:00",
                "title": title,
                "description": desc,
            },
            allow_llm=False,
        )
        assert rec is None, f"非 trade 频道 ({cat!r}) 不应进入交易追踪: {title}"

    # 交易频道（兼容大小写与前后空白）正常解析
    trade_rec = parse_trade_post(
        {
            "post_id": "strict-trade-ok",
            "creator": "u_seller",
            "category": " Trade ",
            "pub_date": "2026-12-06T10:00:00+00:00",
            "title": "【出】DMIT LAX.EB.WEE 溢价200出",
            "description": "39.9刀年付，带原油出。",
        },
        allow_llm=False,
    )
    assert trade_rec is not None
    assert trade_rec["vendor"] == "DMIT"
    assert trade_rec["net_premium_cny"] == 200.0













