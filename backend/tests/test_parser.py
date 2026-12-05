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


def test_llm_dirty_output_validation_and_sanitization(monkeypatch):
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


def test_llm_rejects_nul_bytes_and_downgrades_unregistered_sku(monkeypatch):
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


def test_llm_sku_change_syncs_catalog_region(monkeypatch):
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
        )
        assert rec is not None
        assert rec["parse_source"] == "llm"
        assert rec["vendor"] == "DMIT"
        assert rec["sku_key"] == "dmit:hkg-eb"
        assert rec["region"] == "HKG"
    finally:
        mock_client.close()
        close_llm_client()


def test_llm_downgrade_clears_stale_region(monkeypatch):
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
            )
            assert rec is not None
            assert rec["parse_source"] == "llm"
            assert rec["sku_key"] == expected_sku
            assert rec["region"] is None
        finally:
            mock_client.close()
            close_llm_client()





