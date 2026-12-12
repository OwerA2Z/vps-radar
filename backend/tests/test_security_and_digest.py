from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import threading

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import admin_store, digest as digest_mod, main as main_mod, notifier
from app.admin_store import (
    AI_SETTINGS_KEY,
    NOTIFY_SETTINGS_KEY,
    get_digest_settings,
    get_effective_ai_config,
    get_effective_notify_config,
    save_ai_settings,
    save_digest_settings,
    save_notify_settings,
)
from app.analyzer import OVERVIEW_ALERT_KEYS_LIMIT, get_overview
from app.collector import upsert_posts_and_analyze
from app.crypto import ENCRYPTED_PREFIX
from app.db import (
    alert_deliveries,
    alerts,
    app_settings,
    flip_pairs,
    get_conn,
    init_db,
    llm_usage_daily,
    market_digests,
    raw_posts,
    trader_scores,
)
from app.digest import generate_market_digest, maybe_run_scheduled_digests
from app.main import app
from app.notifier import push_market_digest
from app.rate_limit import reset_rate_limiter

_REAL_HTTPX_CLIENT = httpx.Client


def _mock_dns_public(monkeypatch, ips: list[str] | None = None) -> None:
    ip_list = ips or ["93.184.216.34"]
    monkeypatch.setattr(
        admin_store.socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [(2, 1, 6, "", (ip, port)) for ip in ip_list],
    )


def _mock_notifier_httpx(monkeypatch, handler):
    def _transport(request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-8", errors="replace")
        payload = json.loads(body) if body else {}
        status, resp_bytes = handler(url=str(request.url), headers=dict(request.headers), payload=payload)
        return httpx.Response(status, content=resp_bytes)

    def _make_client(*args, **kwargs):
        return _REAL_HTTPX_CLIENT(*args, transport=httpx.MockTransport(_transport), **kwargs)

    monkeypatch.setattr(notifier.httpx, "Client", _make_client)


def test_notifier_mock_does_not_replace_rss_client(monkeypatch):
    from app import collector

    rss_client = collector.httpx.Client
    _mock_notifier_httpx(monkeypatch, lambda **kw: (500, b"boom"))
    assert notifier.httpx.Client is not rss_client
    assert collector.httpx.Client is rss_client


def test_overview_truncates_alert_keys_at_500_with_total_and_flag(tmp_path):
    """D-1: /api/overview 超过 500 条预警时截断至 500，并返回 alert_keys_total 与 alert_keys_truncated。"""
    db_path = tmp_path / "overview_limit.db"
    init_db(db_path)

    base_dt = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    rows = [
        {
            "alert_key": f"bargain_drop:0:p{i:04d}",
            "alert_type": "bargain_drop",
            "severity": "medium",
            "creator": f"u{i}",
            "sku_key": "dmit:lax-eb-wee",
            "post_id": f"p{i:04d}",
            "title": f"告警 {i}",
            "summary": "summary",
            "detail_json": "{}",
            "is_read": 0,
            "created_at": (base_dt + timedelta(minutes=i)).isoformat(),
            "is_demo": 0,
        }
        for i in range(520)
    ]
    with get_conn(db_path) as conn:
        conn.execute(alerts.insert(), rows)
        ov = get_overview(conn, mode="real", public_mode=True)

    assert len(ov["alert_keys"]) == OVERVIEW_ALERT_KEYS_LIMIT == 500
    assert ov["alert_keys_total"] == 520
    assert ov["alert_keys_truncated"] is True
    # 最新的一条排在最前面
    assert ov["alert_keys"][0] == "bargain_drop:0:p0519"

    # 验证 API 响应同样透出两个字段
    with TestClient(app) as client:
        # 使用隔离默认库时（0 条预警）不截断
        resp = client.get("/api/overview?mode=real")
        assert resp.status_code == 200
        body = resp.json()
        assert body["alert_keys_total"] == 0
        assert body["alert_keys_truncated"] is False


def test_traders_api_pagination_sorting_risk_creators_and_compat(tmp_path, monkeypatch):
    """D-1: /api/traders 支持分页、5 种排序、risk_level、creators 精准筛选（>200 返 422）并兼容无分页调用。"""
    db_path = tmp_path / "traders_paging.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    init_db(db_path)

    now_iso = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc).isoformat()
    sample_traders = [
        {
            "creator": "alpha",
            "is_demo": 0,
            "score": 90,
            "risk_level": "high",
            "flip_count": 3,
            "est_profit_cny": 300.0,
            "total_posts": 10,
            "vps_trade_posts": 8,
            "trade_ratio": 0.8,
            "recent_30d_buys": 3,
            "recent_30d_sells": 5,
            "avg_premium_deviation": 50.0,
            "tags_json": '["高频低收高出"]',
            "top_vendors_json": '["DMIT"]',
            "latest_pub_date": "2026-12-02T10:00:00+00:00",
            "updated_at": now_iso,
        },
        {
            "creator": "bravo",
            "is_demo": 0,
            "score": 80,
            "risk_level": "high",
            "flip_count": 6,
            "est_profit_cny": 500.0,
            "total_posts": 12,
            "vps_trade_posts": 10,
            "trade_ratio": 0.83,
            "recent_30d_buys": 4,
            "recent_30d_sells": 2,
            "avg_premium_deviation": 15.0,
            "tags_json": '["高频低收高出"]',
            "top_vendors_json": '["BWH"]',
            "latest_pub_date": "2026-12-05T09:00:00+00:00",
            "updated_at": now_iso,
        },
        {
            "creator": "charlie",
            "is_demo": 0,
            "score": 55,
            "risk_level": "medium",
            "flip_count": 1,
            "est_profit_cny": 40.0,
            "total_posts": 15,
            "vps_trade_posts": 9,
            "trade_ratio": 0.6,
            "recent_30d_buys": 1,
            "recent_30d_sells": 9,
            "avg_premium_deviation": 120.0,
            "tags_json": '["高溢价挂单"]',
            "top_vendors_json": '["DMIT"]',
            "latest_pub_date": "2026-12-04T08:00:00+00:00",
            "updated_at": now_iso,
        },
        {
            "creator": "delta",
            "is_demo": 0,
            "score": 20,
            "risk_level": "low",
            "flip_count": 0,
            "est_profit_cny": 0.0,
            "total_posts": 5,
            "vps_trade_posts": 1,
            "trade_ratio": 0.2,
            "recent_30d_buys": 0,
            "recent_30d_sells": 1,
            "avg_premium_deviation": -10.0,
            "tags_json": "[]",
            "top_vendors_json": '["VMISS"]',
            "latest_pub_date": "2026-12-01T08:00:00+00:00",
            "updated_at": now_iso,
        },
    ]
    with get_conn(db_path) as conn:
        conn.execute(trader_scores.insert(), sample_traders)

    with TestClient(app) as client:
        # 1. 无分页兼容调用 -> 返回全量 4 条 + total/page/page_size/total_pages
        r_all = client.get("/api/traders?mode=real")
        assert r_all.status_code == 200
        d_all = r_all.json()
        assert d_all["total"] == 4
        assert d_all["page"] == 1
        assert d_all["total_pages"] == 1
        assert [it["creator"] for it in d_all["items"]] == ["alpha", "bravo", "charlie", "delta"]

        # 2. 服务端分页
        r_p1 = client.get("/api/traders?mode=real&page=1&page_size=2")
        r_p2 = client.get("/api/traders?mode=real&page=2&page_size=2")
        assert r_p1.status_code == 200 and r_p2.status_code == 200
        assert r_p1.json()["total"] == 4 and r_p1.json()["total_pages"] == 2
        assert [it["creator"] for it in r_p1.json()["items"]] == ["alpha", "bravo"]
        assert [it["creator"] for it in r_p2.json()["items"]] == ["charlie", "delta"]

        # 3. 其余 4 种排序
        assert [it["creator"] for it in client.get("/api/traders?mode=real&sort=flip_desc").json()["items"]][:2] == [
            "bravo",
            "alpha",
        ]
        assert client.get("/api/traders?mode=real&sort=sells_desc").json()["items"][0]["creator"] == "charlie"
        assert client.get("/api/traders?mode=real&sort=premium_desc").json()["items"][0]["creator"] == "charlie"
        assert client.get("/api/traders?mode=real&sort=active_desc").json()["items"][0]["creator"] == "bravo"

        # 4. risk_level 筛选
        r_med = client.get("/api/traders?mode=real&risk_level=medium")
        assert [it["creator"] for it in r_med.json()["items"]] == ["charlie"]

        # 5. creators 精准筛选
        r_cre = client.get("/api/traders?mode=real&creators=delta, alpha ,delta")
        assert r_cre.status_code == 200
        assert [it["creator"] for it in r_cre.json()["items"]] == ["alpha", "delta"]

        # 6. creators > 200 返回 422；非法 sort / risk_level 返回 422
        too_many = ",".join(f"u{i}" for i in range(201))
        assert client.get(f"/api/traders?mode=real&creators={too_many}").status_code == 422
        assert client.get("/api/traders?mode=real&sort=invalid").status_code == 422
        assert client.get("/api/traders?mode=real&risk_level=critical").status_code == 422


def test_rate_limiter_429_and_trust_proxy_headers_spoof_protection(tmp_path, monkeypatch):
    """P1-1: 管理员失败限流共享覆盖 /verify、/status 与受保护接口 + 可信代理网段校验与 XFF 右侧剥离。"""
    db_path = tmp_path / "ratelimit.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("PUBLIC_MODE", "1")
    monkeypatch.setenv("ADMIN_TOKEN", "strong-secret-token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "1")
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "0")
    init_db(db_path)
    reset_rate_limiter()

    # 1. TRUST_PROXY_HEADERS=False：伪造 X-Forwarded-For 无法绕过；跨 /verify、/status(错令牌)、受保护接口共享计数
    with TestClient(app, client=("198.51.100.5", 50000)) as client:
        # 正常已认证管理请求不会误伤防爆破桶
        for _ in range(15):
            ok_r = client.get("/api/admin/settings/ai", headers={"Authorization": "Bearer strong-secret-token"})
            assert ok_r.status_code == 200
        # 无令牌探针 /status 不计入爆破失败
        for _ in range(5):
            probe = client.get("/api/admin/auth/status")
            assert probe.status_code == 200 and probe.json()["authenticated"] is False

        # 混合 3 个入口连续 10 次错令牌认证失败
        for i in range(4):
            r1 = client.post(
                "/api/admin/auth/verify",
                headers={"Authorization": "Bearer wrong", "X-Forwarded-For": f"203.0.113.{i + 1}"},
            )
            assert r1.status_code == 401
        for i in range(3):
            r2 = client.get(
                "/api/admin/auth/status",
                headers={"Authorization": "Bearer wrong", "X-Forwarded-For": f"203.0.113.{i + 20}"},
            )
            assert r2.status_code == 200 and r2.json()["authenticated"] is False
        for i in range(3):
            r3 = client.get(
                "/api/admin/settings/ai",
                headers={"Authorization": "Bearer wrong", "X-Real-IP": f"203.0.113.{i + 40}"},
            )
            assert r3.status_code == 401

        # 第 11 次无论走 /verify、带令牌的 /status 还是受保护接口（即使换对令牌）均被 429 封锁
        b_verify = client.post(
            "/api/admin/auth/verify",
            headers={"Authorization": "Bearer strong-secret-token", "X-Forwarded-For": "203.0.113.99"},
        )
        assert b_verify.status_code == 429 and int(b_verify.headers["Retry-After"]) >= 1
        b_status = client.get(
            "/api/admin/auth/status",
            headers={"Authorization": "Bearer wrong"},
        )
        assert b_status.status_code == 429 and int(b_status.headers["Retry-After"]) >= 1
        b_admin = client.get(
            "/api/admin/settings/ai",
            headers={"Authorization": "Bearer strong-secret-token"},
        )
        assert b_admin.status_code == 429

    # 2. TRUST_PROXY_HEADERS=True 但直连对端非可信代理公网 IP（198.51.100.5）：一律忽略代理头
    reset_rate_limiter()
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "1")
    with TestClient(app, client=("198.51.100.5", 50000)) as untrusted_client:
        for i in range(10):
            r = untrusted_client.post(
                "/api/admin/auth/verify",
                headers={"Authorization": "Bearer wrong", "X-Forwarded-For": f"203.0.113.{i + 1}"},
            )
            assert r.status_code == 401
        blocked = untrusted_client.post(
            "/api/admin/auth/verify",
            headers={"Authorization": "Bearer wrong", "X-Forwarded-For": "203.0.113.200"},
        )
        assert blocked.status_code == 429

    # 3. TRUST_PROXY_HEADERS=True 且显式配置多级可信代理（127.0.0.1 + 10.0.0.2）：
    #    多级 XFF "fake_spoof, real_client, trusted_proxy" 从右侧剥离可信代理，准确提取 real_client！
    reset_rate_limiter()
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "127.0.0.0/8,::1/128,10.0.0.2/32")
    with TestClient(app, client=("127.0.0.1", 50000)) as proxy_client:
        for i in range(10):
            # 客户端每次伪造不同的首段 fake IP，但真实客户端都是 203.0.113.55（右侧 10.0.0.2 是内网反代）
            r = proxy_client.post(
                "/api/admin/auth/verify",
                headers={
                    "Authorization": "Bearer wrong",
                    "X-Forwarded-For": f"198.51.100.{i + 1}, 203.0.113.55, 10.0.0.2",
                },
            )
            assert r.status_code == 401
        # 203.0.113.55 已被封锁，换伪造首段依然 429
        assert (
            proxy_client.post(
                "/api/admin/auth/verify",
                headers={
                    "Authorization": "Bearer wrong",
                    "X-Forwarded-For": "198.51.100.250, 203.0.113.55, 10.0.0.2",
                },
            ).status_code
            == 429
        )
        # 另一真实客户端 203.0.113.66 不受影响
        assert (
            proxy_client.post(
                "/api/admin/auth/verify",
                headers={
                    "Authorization": "Bearer strong-secret-token",
                    "X-Forwarded-For": "198.51.100.1, 203.0.113.66, 10.0.0.2",
                },
            ).status_code
            == 200
        )


def test_app_secret_key_encryption_upgrade_rotation_and_fail_closed(tmp_path, monkeypatch, caplog):
    """D-1: APP_SECRET_KEY 静态加密落库、透明解密、旧明文升级、密钥轮换与缺/错密钥严格降级 error。"""
    db_path = tmp_path / "crypto_settings.db"
    init_db(db_path)
    _mock_dns_public(monkeypatch)

    # 1. 未配置 APP_SECRET_KEY 时兼容明文写入
    monkeypatch.delenv("APP_SECRET_KEY", raising=False)
    monkeypatch.delenv("APP_SECRET_KEY_PREVIOUS", raising=False)

    save_ai_settings(
        {
            "enabled": True,
            "base_url": "https://api.example.com/v1",
            "api_key": "sk-legacy-plain-1234",
            "model": "gpt-4o-mini",
            "timeout_seconds": 15.0,
        },
        db_path=db_path,
    )
    save_notify_settings(
        {
            "enabled": True,
            "channels": {
                "telegram": {"enabled": True, "bot_token": "111:tg-plain-secret", "chat_id": "999"},
                "bark": {"enabled": True, "device_key": "bark-plain-key"},
                "feishu": {
                    "enabled": True,
                    "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/plain-hook-id",
                    "secret": "fs-plain-sign",
                },
                "webhook": {
                    "enabled": True,
                    "url": "https://hooks.example.com/in?token=plain-qtok",
                    "bearer_token": "wh-plain-bearer",
                },
            },
            "rules": {
                "alert_types": ["bargain_drop"],
                "min_severity": "info",
                "max_per_round": 5,
                "quiet_hours_enabled": False,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "custom_subscriptions": [],
            },
        },
        db_path=db_path,
    )

    # 2. 启用 APP_SECRET_KEY 后，可直接透明读取旧明文，并在下次保存时自动升级为 enc:v1: 密文
    monkeypatch.setenv("APP_SECRET_KEY", "master-key-v1-super-secret")
    assert get_effective_ai_config(db_path=db_path)["api_key"] == "sk-legacy-plain-1234"
    assert get_effective_notify_config(db_path=db_path)["channels"]["telegram"]["bot_token"] == "111:tg-plain-secret"

    # 不改密钥再次保存 -> 触发自动加密升级
    save_ai_settings(
        {
            "enabled": True,
            "base_url": "https://api.example.com/v1",
            "model": "gpt-4o-mini",
            "timeout_seconds": 15.0,
        },
        db_path=db_path,
    )
    save_notify_settings(
        {
            "enabled": True,
            "channels": {
                "telegram": {"enabled": True, "chat_id": "999"},
                "bark": {"enabled": True},
                "feishu": {"enabled": True},
                "webhook": {"enabled": True},
            },
            "rules": {
                "alert_types": ["bargain_drop"],
                "min_severity": "info",
                "max_per_round": 5,
                "quiet_hours_enabled": False,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "custom_subscriptions": [],
            },
        },
        db_path=db_path,
    )

    # 检查数据库原始行：绝不含任何明文凭据，且 6 个敏感字段均为 enc:v1: 前缀
    with get_conn(db_path) as conn:
        ai_raw = conn.execute(
            select(app_settings.c.value_json).where(app_settings.c.key == AI_SETTINGS_KEY)
        ).scalar_one()
        notify_raw = conn.execute(
            select(app_settings.c.value_json).where(app_settings.c.key == NOTIFY_SETTINGS_KEY)
        ).scalar_one()

    for secret in (
        "sk-legacy-plain-1234",
        "111:tg-plain-secret",
        "bark-plain-key",
        "plain-hook-id",
        "fs-plain-sign",
        "plain-qtok",
        "wh-plain-bearer",
    ):
        assert secret not in ai_raw
        assert secret not in notify_raw

    ai_json = json.loads(ai_raw)
    notify_json = json.loads(notify_raw)
    assert ai_json["api_key"].startswith(ENCRYPTED_PREFIX)
    assert notify_json["channels"]["telegram"]["bot_token"].startswith(ENCRYPTED_PREFIX)
    assert notify_json["channels"]["bark"]["device_key"].startswith(ENCRYPTED_PREFIX)
    assert notify_json["channels"]["feishu"]["webhook_url"].startswith(ENCRYPTED_PREFIX)
    assert notify_json["channels"]["feishu"]["secret"].startswith(ENCRYPTED_PREFIX)
    assert notify_json["channels"]["webhook"]["url"].startswith(ENCRYPTED_PREFIX)
    assert notify_json["channels"]["webhook"]["bearer_token"].startswith(ENCRYPTED_PREFIX)

    # 3. 透明解密正常
    assert get_effective_ai_config(db_path=db_path)["api_key"] == "sk-legacy-plain-1234"
    eff_n = get_effective_notify_config(db_path=db_path)
    assert eff_n["enabled"] is True
    assert eff_n["channels"]["webhook"]["bearer_token"] == "wh-plain-bearer"
    assert eff_n["channels"]["feishu"]["webhook_url"].endswith("plain-hook-id")

    # 4. 密钥轮换（APP_SECRET_KEY 切换为 v2，旧密钥放 APP_SECRET_KEY_PREVIOUS）
    monkeypatch.setenv("APP_SECRET_KEY", "master-key-v2-rotated")
    monkeypatch.setenv("APP_SECRET_KEY_PREVIOUS", "master-key-v1-super-secret")
    assert get_effective_ai_config(db_path=db_path)["api_key"] == "sk-legacy-plain-1234"
    assert get_effective_notify_config(db_path=db_path)["channels"]["bark"]["device_key"] == "bark-plain-key"
    # 保存后以新主密钥重加密，随后移除 PREVIOUS 仍可解密
    save_ai_settings(
        {
            "enabled": True,
            "base_url": "https://api.example.com/v1",
            "model": "gpt-4o-mini",
            "timeout_seconds": 15.0,
        },
        db_path=db_path,
    )
    monkeypatch.delenv("APP_SECRET_KEY_PREVIOUS", raising=False)
    assert get_effective_ai_config(db_path=db_path)["api_key"] == "sk-legacy-plain-1234"

    # 5. 缺失或错误 APP_SECRET_KEY 读到 enc:v1: 必须严格降级为 source="error", enabled=False，且日志无密文/密钥
    for wrong_key in ("", "completely-wrong-key"):
        if wrong_key:
            monkeypatch.setenv("APP_SECRET_KEY", wrong_key)
        else:
            monkeypatch.delenv("APP_SECRET_KEY", raising=False)

        caplog.clear()
        with caplog.at_level(logging.WARNING):
            ai_err = get_effective_ai_config(db_path=db_path)
            notify_err = get_effective_notify_config(db_path=db_path)

        assert ai_err["source"] == "error"
        assert ai_err["enabled"] is False
        assert ai_err["api_key"] == ""
        assert notify_err["source"] == "error"
        assert notify_err["enabled"] is False
        assert notify_err["channels"]["telegram"]["bot_token"] == ""
        assert notify_err["channels"]["webhook"]["url"] == ""
        log_text = "\n".join(rec.getMessage() for rec in caplog.records)
        assert ENCRYPTED_PREFIX not in log_text
        assert "master-key" not in log_text
        assert "sk-legacy-plain-1234" not in log_text


def test_market_digest_rules_ai_polish_fallback_push_settings_and_scheduler(tmp_path, monkeypatch):
    """D-2: 行情日报/周报纯规则聚合、AI 润色与回退、digest_key 幂等 UPSERT、push_market_digest、定时配置与调度幂等。"""
    db_path = tmp_path / "digest_full.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    init_db(db_path)
    _mock_dns_public(monkeypatch)

    ref = datetime(2026, 12, 5, 13, 0, tzinfo=timezone.utc)  # 北京时间 2026-12-05 21:00 (周六 weekday=5)
    posts = [
        # 15 天前的历史基准样本（溢价 100 / 110 / 120 -> 基准中位 110）
        {
            "post_id": "d_hist1",
            "creator": "h1",
            "category": "trade",
            "pub_date": (ref - timedelta(days=15)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价100出",
            "description": "",
            "link": "https://www.nodeseek.com/post-d_hist1-1",
        },
        {
            "post_id": "d_hist2",
            "creator": "h2",
            "category": "trade",
            "pub_date": (ref - timedelta(days=12)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价110出",
            "description": "",
            "link": "https://www.nodeseek.com/post-d_hist2-1",
        },
        {
            "post_id": "d_hist3",
            "creator": "h3",
            "category": "trade",
            "pub_date": (ref - timedelta(days=10)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价120出",
            "description": "",
            "link": "https://www.nodeseek.com/post-d_hist3-1",
        },
        # 近 24h 内 3 条 DMIT 溢价上行（170 / 190 / 260 -> 窗口中位 190 > 基准中位）+ 1 条已出完结
        {
            "post_id": "d_cur1",
            "creator": "seller_a",
            "category": "trade",
            "pub_date": (ref - timedelta(hours=6)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价170出",
            "description": "",
            "link": "https://www.nodeseek.com/post-d_cur1-1",
        },
        {
            "post_id": "d_cur2",
            "creator": "seller_b",
            "category": "trade",
            "pub_date": (ref - timedelta(hours=4)).isoformat(),
            "title": "【已出】DMIT LAX.EB.WEE 溢价190出",
            "description": "",
            "link": "https://www.nodeseek.com/post-d_cur2-1",
        },
        {
            "post_id": "d_cur3",
            "creator": "seller_c",
            "category": "trade",
            "pub_date": (ref - timedelta(hours=2)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价260出",
            "description": "",
            "link": "https://www.nodeseek.com/post-d_cur3-1",
        },
        # 倒手闭环：同用户先收后出
        {
            "post_id": "d_buy1",
            "creator": "flipper_x",
            "category": "trade",
            "pub_date": (ref - timedelta(days=2)).isoformat(),
            "title": "【收】DMIT LAX.EB.WEE 溢价90收",
            "description": "",
            "link": "https://www.nodeseek.com/post-d_buy1-1",
        },
        {
            "post_id": "d_sell1",
            "creator": "flipper_x",
            "category": "trade",
            "pub_date": (ref - timedelta(hours=3)).isoformat(),
            "title": "【出】DMIT LAX.EB.WEE 溢价180出",
            "description": "",
            "link": "https://www.nodeseek.com/post-d_sell1-1",
        },
    ]
    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(conn, posts, is_demo=0, allow_llm=False)

    # 1. 纯规则生成日报
    daily = generate_market_digest("daily", is_demo=0, use_ai=False, now_dt=ref, db_path=db_path)
    assert daily["digest_key"] == "daily:0:2026-12-05"
    assert daily["source"] == "rules"
    assert daily["stats"]["volume"]["total_trades"] == 4
    assert daily["stats"]["volume"]["closed_count"] == 1
    assert daily["stats"]["hot_skus"][0]["sku_key"] == "dmit:lax-eb-wee"
    assert len(daily["stats"]["price_movers"]["risers"]) == 1
    assert daily["stats"]["price_movers"]["risers"][0]["delta_cny"] > 0
    assert len(daily["stats"]["top_flips"]) == 1

    # 2. 同日再次生成触发幂等 UPSERT（不产生重复行）
    daily_2 = generate_market_digest("daily", is_demo=0, use_ai=False, now_dt=ref, db_path=db_path)
    assert daily_2["id"] == daily["id"]
    with get_conn(db_path) as conn:
        cnt = len(conn.execute(select(market_digests).where(market_digests.c.digest_key == "daily:0:2026-12-05")).all())
        assert cnt == 1

    # 3. 启用 AI 润色成功路径（走配额预占 + 结算）
    save_ai_settings(
        {
            "enabled": True,
            "base_url": "https://api.example.com/v1",
            "api_key": "sk-digest-ai-test",
            "model": "gpt-4o-mini",
            "timeout_seconds": 15.0,
            "max_calls_per_day": 1,
        },
        db_path=db_path,
    )
    monkeypatch.setattr(
        digest_mod,
        "post_ai_chat_completion",
        lambda **kw: (
            {
                "choices": [{"message": {"content": "## AI 行情日报\n- 今日 DMIT 交投活跃，溢价走强。"}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 40, "total_tokens": 160},
            },
            180,
        ),
    )
    ai_daily = generate_market_digest("daily", is_demo=0, use_ai=True, now_dt=ref, db_path=db_path)
    assert ai_daily["source"] == "llm"
    assert ai_daily["ai_model"] == "gpt-4o-mini"
    assert "AI 行情日报" in ai_daily["summary_md"]
    assert ai_daily["ai_fallback_reason"] is None

    # 4. 超每日配额（max_calls_per_day=1 已耗尽）-> 平滑回退纯规则简报且记录 quota_exceeded
    fallback_weekly = generate_market_digest("weekly", is_demo=0, use_ai=True, now_dt=ref, db_path=db_path)
    assert fallback_weekly["digest_key"] == "weekly:0:2026-W49"
    assert fallback_weekly["source"] == "rules"
    assert fallback_weekly["ai_fallback_reason"] == "quota_exceeded"
    with get_conn(db_path) as conn:
        usage_rows = conn.execute(select(llm_usage_daily)).mappings().all()
        assert len(usage_rows) == 1
        assert usage_rows[0]["calls"] == 1
        assert usage_rows[0]["success_calls"] == 1
        assert usage_rows[0]["quota_skipped"] == 1

    # 5. push_market_digest（真实 httpx.Client + MockTransport）-> 写 alert_deliveries 并回填 pushed_at
    save_notify_settings(
        {
            "enabled": True,
            "channels": {
                "webhook": {"enabled": True, "url": "https://hooks.example.com/digest"},
                "bark": {"enabled": True, "device_key": "bark-digest-key"},
            },
            "rules": {
                "alert_types": ["bargain_drop"],
                "min_severity": "info",
                "max_per_round": 10,
                "quiet_hours_enabled": False,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "custom_subscriptions": [],
            },
        },
        db_path=db_path,
    )
    sent_requests: list[dict] = []
    _mock_notifier_httpx(
        monkeypatch,
        lambda **kw: (sent_requests.append(kw) or 200, b'{"code":200,"ok":true}'),
    )
    push_res = push_market_digest(ai_daily, db_path=db_path, now_dt=ref)
    assert push_res["ok"] is True
    assert push_res["sent"] == 2
    assert push_res["failed"] == 0
    assert push_res["pushed_at"] == ref.isoformat()
    webhook_req = next(r for r in sent_requests if r["headers"].get("host") == "hooks.example.com")
    assert webhook_req["payload"]["event"] == "digest"
    assert webhook_req["payload"]["alert_type"] == "digest"
    bark_req = next(r for r in sent_requests if r["headers"].get("host") == "api.day.app")
    assert len(bark_req["payload"]["body"]) <= 500

    with get_conn(db_path) as conn:
        d_row = conn.execute(select(market_digests).where(market_digests.c.id == ai_daily["id"])).mappings().first()
        assert d_row["pushed_at"] == ref.isoformat()
        assert d_row["push_status"] == "sent"
        deliv_rows = conn.execute(
            select(alert_deliveries).where(alert_deliveries.c.alert_key.like(f"digest:{ai_daily['id']}:%"))
        ).mappings().all()
        assert len(deliv_rows) == 2
        assert all(r["status"] == "sent" for r in deliv_rows)

    # 6. digest_settings 读回失败返回 source="error", write_committed=True
    saved_cfg = save_digest_settings(
        {
            "auto_daily_enabled": True,
            "daily_hour": 21,
            "auto_weekly_enabled": False,
            "weekly_weekday": 6,
            "weekly_hour": 21,
            "auto_use_ai": False,
            "auto_push": False,
        },
        db_path=db_path,
    )
    assert saved_cfg["source"] == "db"
    assert saved_cfg["write_committed"] is True

    monkeypatch.setattr(admin_store, "get_digest_settings", lambda db_path=None: (_ for _ in ()).throw(RuntimeError("readback fail")))
    readback_err = save_digest_settings(
        {
            "auto_daily_enabled": True,
            "daily_hour": 20,
            "auto_weekly_enabled": False,
            "weekly_weekday": 6,
            "weekly_hour": 21,
            "auto_use_ai": False,
            "auto_push": False,
        },
        db_path=db_path,
    )
    assert readback_err["source"] == "error"
    assert readback_err["write_committed"] is True
    monkeypatch.undo()

    # 恢复隔离环境变量后验证 maybe_run_scheduled_digests 幂等跳过已存在期次，并在次日生成新期次
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    assert get_digest_settings(db_path=db_path)["daily_hour"] == 20
    # 2026-12-05 已存在 -> 幂等跳过
    sched_same_day = maybe_run_scheduled_digests(now_dt=ref, db_path=db_path)
    assert sched_same_day["generated"] == []
    # 次日 2026-12-06 21:00 北京时间 -> 自动生成 1 份，再次调用幂等跳过
    next_day_ref = ref + timedelta(days=1)
    sched_next_1 = maybe_run_scheduled_digests(now_dt=next_day_ref, db_path=db_path)
    assert sched_next_1["generated"] == ["daily:0:2026-12-06"]
    sched_next_2 = maybe_run_scheduled_digests(now_dt=next_day_ref, db_path=db_path)
    assert sched_next_2["generated"] == []

    # 7. 公开只读接口与管理接口联调
    with TestClient(app) as client:
        r_latest = client.get("/api/digests/latest?period=daily&mode=real")
        assert r_latest.status_code == 200
        assert r_latest.json()["item"]["digest_key"] == "daily:0:2026-12-06"

        r_list = client.get("/api/digests?period=all&mode=real&limit=10")
        assert r_list.status_code == 200
        assert len(r_list.json()["items"]) == 3


def test_users_search_escapes_sql_like_wildcards(tmp_path, monkeypatch):
    """D-3 捎带微调: /api/users/search 正确转义 % 与 _ 通配符，防止通配匹配全站用户。"""
    db_path = tmp_path / "users_search_escape.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    init_db(db_path)

    now_iso = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc).isoformat()
    with get_conn(db_path) as conn:
        conn.execute(
            raw_posts.insert(),
            [
                {
                    "post_id": "u1",
                    "title": "t1",
                    "description": "",
                    "category": "trade",
                    "creator": "alice_100%",
                    "link": "https://www.nodeseek.com/post-u1-1",
                    "pub_date": now_iso,
                    "fetched_at": now_iso,
                    "is_demo": 0,
                },
                {
                    "post_id": "u2",
                    "title": "t2",
                    "description": "",
                    "category": "trade",
                    "creator": "bobNormal",
                    "link": "https://www.nodeseek.com/post-u2-1",
                    "pub_date": now_iso,
                    "fetched_at": now_iso,
                    "is_demo": 0,
                },
            ],
        )

    with TestClient(app) as client:
        r_pct = client.get("/api/users/search", params={"mode": "real", "q": "%"})
        assert r_pct.status_code == 200
        assert [it["creator"] for it in r_pct.json()["items"]] == ["alice_100%"]

        r_under = client.get("/api/users/search", params={"mode": "real", "q": "_100"})
        assert r_under.status_code == 200
        assert [it["creator"] for it in r_under.json()["items"]] == ["alice_100%"]


def test_admin_digest_endpoints_auth_and_ai_outbound_error_fallback(tmp_path, monkeypatch):
    """D-2: 管理简报路由鉴权校验（401/200/404）+ AI 出站超时平滑回退纯规则并记账 failed_calls。"""
    db_path = tmp_path / "admin_digest_auth.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("PUBLIC_MODE", "1")
    monkeypatch.setenv("ADMIN_TOKEN", "digest-admin-secret")
    init_db(db_path)
    _mock_dns_public(monkeypatch)

    save_ai_settings(
        {
            "enabled": True,
            "base_url": "https://api.example.com/v1",
            "api_key": "sk-timeout-test",
            "model": "gpt-4o-mini",
            "timeout_seconds": 10.0,
            "max_calls_per_day": 10,
        },
        db_path=db_path,
    )
    monkeypatch.setattr(
        digest_mod,
        "post_ai_chat_completion",
        lambda **kw: (_ for _ in ()).throw(admin_store.AIOutboundError("timeout", "请求超时", latency_ms=10000)),
    )

    auth_headers = {"Authorization": "Bearer digest-admin-secret"}
    with TestClient(app) as client:
        # 未带管理员令牌全部 401
        assert client.get("/api/admin/settings/digest").status_code == 401
        assert client.put("/api/admin/settings/digest", json={"auto_daily_enabled": True}).status_code == 401
        assert client.post("/api/admin/digests/generate", json={"period_type": "daily"}).status_code == 401
        assert client.post("/api/admin/digests/999/push").status_code == 401

        # 带令牌读写配置
        r_get = client.get("/api/admin/settings/digest", headers=auth_headers)
        assert r_get.status_code == 200
        assert r_get.json()["auto_daily_enabled"] is False

        r_put = client.put(
            "/api/admin/settings/digest",
            headers=auth_headers,
            json={
                "auto_daily_enabled": True,
                "daily_hour": 22,
                "auto_weekly_enabled": True,
                "weekly_weekday": 6,
                "weekly_hour": 21,
                "auto_use_ai": True,
                "auto_push": False,
            },
        )
        assert r_put.status_code == 200
        assert r_put.json()["daily_hour"] == 22

        # 生成简报：AI 超时后平滑回退纯规则，并记录 failed_calls == 1
        r_gen = client.post(
            "/api/admin/digests/generate",
            headers=auth_headers,
            json={"period_type": "daily", "mode": "real", "use_ai": True},
        )
        assert r_gen.status_code == 200
        item = r_gen.json()["item"]
        assert item["source"] == "rules"
        assert item["ai_fallback_reason"] == "ai_timeout"

        # 推送不存在的 ID -> 404；推送刚生成的简报（未启用推送通道）-> ok=False, skipped=True
        assert client.post("/api/admin/digests/999999/push", headers=auth_headers).status_code == 404
        r_push = client.post(f"/api/admin/digests/{item['id']}/push", headers=auth_headers)
        assert r_push.status_code == 200
        assert r_push.json()["skipped"] is True

    with get_conn(db_path) as conn:
        usage = conn.execute(select(llm_usage_daily)).mappings().first()
        assert usage is not None
        assert usage["calls"] == 1
        assert usage["failed_calls"] == 1
        assert usage["success_calls"] == 0


def test_ai_outbound_ip_pinning_sni_host_trust_env_false_and_redirect_block(tmp_path, monkeypatch):
    """P1-2: AI 出站（含简报 AI 润色）显式 trust_env=False、绑定已校验 IP、保留 Host/sni_hostname 并拦截重定向。"""
    from app import parser as parser_mod

    db_path = tmp_path / "ai_pinning.db"
    init_db(db_path)
    _mock_dns_public(monkeypatch, ["93.184.216.34"])

    # 验证生产共享 _get_llm_client 配置 trust_env=False / follow_redirects=False
    parser_mod.close_llm_client()
    prod_client = parser_mod._get_llm_client()
    assert prod_client._trust_env is False
    assert prod_client.follow_redirects is False
    parser_mod.close_llm_client()

    seen_reqs: list[httpx.Request] = []
    mode = {"resp": "ok"}

    def transport_handler(request: httpx.Request) -> httpx.Response:
        seen_reqs.append(request)
        if mode["resp"] == "redirect":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/steal"})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "## 简报 AI 润色\n- 正常完成"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    mock_client = _REAL_HTTPX_CLIENT(
        transport=httpx.MockTransport(transport_handler),
        trust_env=False,
        follow_redirects=False,
        verify=True,
    )
    monkeypatch.setattr(parser_mod, "_get_llm_client", lambda: mock_client)

    save_ai_settings(
        {
            "enabled": True,
            "base_url": "https://api.example.com:8443/v1",
            "api_key": "sk-pin-test",
            "model": "gpt-4o-mini",
            "timeout_seconds": 15.0,
        },
        db_path=db_path,
    )

    # 通过简报 AI 润色触发完整真实 post_ai_chat_completion 链路
    d = generate_market_digest(
        "daily",
        is_demo=0,
        use_ai=True,
        now_dt=datetime(2026, 12, 5, 13, 0, tzinfo=timezone.utc),
        db_path=db_path,
    )
    assert d["source"] == "llm"
    assert len(seen_reqs) == 1
    req = seen_reqs[0]
    assert str(req.url) == "https://93.184.216.34:8443/v1/chat/completions"
    assert req.headers.get("host") == "api.example.com:8443"
    assert req.extensions.get("sni_hostname") == "api.example.com"

    # 重定向被严格拦截（绝不跟随跳转到内网）
    mode["resp"] = "redirect"
    try:
        admin_store.post_ai_chat_completion(
            base_url="https://api.example.com:8443/v1",
            api_key="sk-pin-test",
            payload={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
            timeout_seconds=10.0,
        )
        assert False, "应拦截 302 重定向"
    except admin_store.AIOutboundError as exc:
        assert exc.code == "redirect_blocked"
    finally:
        mock_client.close()


def test_plaintext_mode_rejects_reserved_enc_prefix_and_encrypted_mode_roundtrips(tmp_path, monkeypatch):
    """P1-3: 未启用静态加密时提交 enc:v1: 前缀凭据返回 422 且不污染配置；启用加密时原文含 enc:v1: 可正常往返。"""
    db_path = tmp_path / "enc_prefix_guard.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.delenv("APP_SECRET_KEY", raising=False)
    init_db(db_path)
    _mock_dns_public(monkeypatch)

    with TestClient(app) as client:
        # 1. 明文模式下提交 enc:v1: 开头 AI api_key -> 422 且不污染配置
        r_ai = client.put(
            "/api/admin/settings/ai",
            json={
                "enabled": True,
                "base_url": "https://api.example.com/v1",
                "api_key": "enc:v1:fake-plaintext-token",
                "model": "gpt-4o-mini",
                "timeout_seconds": 15.0,
            },
        )
        assert r_ai.status_code == 422
        assert "enc:v1:" in r_ai.json()["detail"]
        assert get_effective_ai_config(db_path=db_path)["source"] != "error"

        # 2. 明文模式下提交 enc:v1: 开头通知凭据 -> 422 且不污染配置
        r_notify = client.put(
            "/api/admin/settings/notify",
            json={
                "enabled": True,
                "channels": {
                    "telegram": {
                        "enabled": True,
                        "bot_token": "enc:v1:fake-tg-token",
                        "chat_id": "12345",
                    }
                },
                "rules": {
                    "alert_types": ["bargain_drop"],
                    "min_severity": "info",
                    "max_per_round": 5,
                    "quiet_hours_enabled": False,
                    "quiet_hours_start": "23:00",
                    "quiet_hours_end": "08:00",
                    "custom_subscriptions": [],
                },
            },
        )
        assert r_notify.status_code == 422
        assert get_effective_notify_config(db_path=db_path)["source"] != "error"

        # 3. 配置 APP_SECRET_KEY 后，原文以 enc:v1: 开头可正常加密落库并精准还原
        monkeypatch.setenv("APP_SECRET_KEY", "roundtrip-master-key")
        r_ai_ok = client.put(
            "/api/admin/settings/ai",
            json={
                "enabled": True,
                "base_url": "https://api.example.com/v1",
                "api_key": "enc:v1:literal-user-secret",
                "model": "gpt-4o-mini",
                "timeout_seconds": 15.0,
            },
        )
        assert r_ai_ok.status_code == 200
        eff = get_effective_ai_config(db_path=db_path)
        assert eff["source"] == "db"
        assert eff["api_key"] == "enc:v1:literal-user-secret"


def test_scheduled_digest_concurrent_claim_and_quiet_hours_deferred_push(tmp_path, monkeypatch):
    """P1-4: 并发认领同一 digest_key 仅生成 1 次 + 静默期保留 pending 并在静默结束后自动推送。"""
    import threading

    db_path = tmp_path / "digest_concurrent_and_quiet.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    init_db(db_path)
    _mock_dns_public(monkeypatch)

    save_digest_settings(
        {
            "auto_daily_enabled": True,
            "daily_hour": 21,
            "auto_weekly_enabled": False,
            "weekly_weekday": 6,
            "weekly_hour": 21,
            "auto_use_ai": True,
            "auto_push": True,
        },
        db_path=db_path,
    )
    save_ai_settings(
        {
            "enabled": True,
            "base_url": "https://api.example.com/v1",
            "api_key": "sk-concurrent-test",
            "model": "gpt-4o-mini",
            "timeout_seconds": 15.0,
            "max_calls_per_day": 10,
        },
        db_path=db_path,
    )
    # 静默时段 20:00~22:00（北京时间），21:00 处于静默期内
    save_notify_settings(
        {
            "enabled": True,
            "channels": {"webhook": {"enabled": True, "url": "https://hooks.example.com/sched"}},
            "rules": {
                "alert_types": ["bargain_drop"],
                "min_severity": "info",
                "max_per_round": 10,
                "quiet_hours_enabled": True,
                "quiet_hours_start": "20:00",
                "quiet_hours_end": "22:00",
                "custom_subscriptions": [],
            },
        },
        db_path=db_path,
    )

    ai_calls = {"count": 0}
    in_gen_started = threading.Event()
    allow_gen_finish = threading.Event()
    public_seen_during_gen: list = []

    def slow_ai(**kw):
        ai_calls["count"] += 1
        in_gen_started.set()
        allow_gen_finish.wait(timeout=3.0)
        return (
            {
                "choices": [{"message": {"content": "## 并发定时日报\n- 唯一生成"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
            50,
        )

    monkeypatch.setattr(digest_mod, "post_ai_chat_completion", slow_ai)

    sent_payloads: list[dict] = []
    _mock_notifier_httpx(
        monkeypatch,
        lambda **kw: (sent_payloads.append(kw["payload"]) or 200, b'{"ok":true}'),
    )

    quiet_dt = datetime(2026, 12, 5, 13, 0, tzinfo=timezone.utc)  # 北京 21:00（静默中）
    results: list[dict] = []

    def worker_a():
        results.append(maybe_run_scheduled_digests(now_dt=quiet_dt, db_path=db_path))

    t_a = threading.Thread(target=worker_a)
    t_a.start()
    assert in_gen_started.wait(timeout=3.0)

    # 在 Worker A 正在生成（status='generating'）期间：
    # 1) 公开只读接口绝不暴露 generating 占位行
    with get_conn(db_path) as conn:
        public_seen_during_gen.extend(digest_mod.list_market_digests(conn, period="all", mode="real"))
    assert public_seen_during_gen == []

    # 2) Worker B 并发执行 maybe_run_scheduled_digests -> 原子认领跳过，不触发第 2 次生成与 AI 调用
    res_b = maybe_run_scheduled_digests(now_dt=quiet_dt, db_path=db_path)
    assert res_b["generated"] == []

    allow_gen_finish.set()
    t_a.join(timeout=5.0)

    assert ai_calls["count"] == 1
    assert len(results) == 1 and results[0]["generated"] == ["daily:0:2026-12-05"]
    # 静默期内不推送，状态保持 status='ready', push_status='pending'
    assert sent_payloads == []
    with get_conn(db_path) as conn:
        row = conn.execute(
            select(market_digests).where(market_digests.c.digest_key == "daily:0:2026-12-05")
        ).mappings().first()
        assert row["status"] == "ready"
        assert row["push_status"] == "pending"
        assert row["pushed_at"] is None

    # 3) 静默时段结束后（北京 22:10 = UTC 14:10）再次调用 maybe_run_scheduled_digests -> 自动补推并置 sent
    after_quiet_dt = datetime(2026, 12, 5, 14, 10, tzinfo=timezone.utc)
    res_after = maybe_run_scheduled_digests(now_dt=after_quiet_dt, db_path=db_path)
    assert res_after["generated"] == []
    assert res_after["pushed"] == ["daily:0:2026-12-05"]
    assert len(sent_payloads) == 1
    with get_conn(db_path) as conn:
        row2 = conn.execute(
            select(market_digests).where(market_digests.c.digest_key == "daily:0:2026-12-05")
        ).mappings().first()
        assert row2["push_status"] == "sent"
        assert row2["pushed_at"] == after_quiet_dt.isoformat()


def test_digest_push_independent_audit_logs_and_regenerate_resets_pushed_at(tmp_path, monkeypatch):
    """P1-5: 简报多次推送留存独立 alert_deliveries（失败绝不覆盖历史 sent），重生成重置 pushed_at。"""
    db_path = tmp_path / "digest_push_audit.db"
    init_db(db_path)
    _mock_dns_public(monkeypatch)

    save_notify_settings(
        {
            "enabled": True,
            "channels": {"webhook": {"enabled": True, "url": "https://hooks.example.com/audit"}},
            "rules": {
                "alert_types": ["bargain_drop"],
                "min_severity": "info",
                "max_per_round": 10,
                "quiet_hours_enabled": False,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "custom_subscriptions": [],
            },
        },
        db_path=db_path,
    )

    ref = datetime(2026, 12, 5, 13, 0, tzinfo=timezone.utc)
    d1 = generate_market_digest("daily", is_demo=0, use_ai=False, now_dt=ref, db_path=db_path)

    # 第 1 次推送成功
    _mock_notifier_httpx(monkeypatch, lambda **kw: (200, b'{"ok":true}'))
    p1 = push_market_digest(d1, db_path=db_path, now_dt=ref)
    assert p1["ok"] is True and p1["sent"] == 1

    # 第 2 次推送模拟上游 500 失败
    _mock_notifier_httpx(monkeypatch, lambda **kw: (500, b"err"))
    p2 = push_market_digest(d1, db_path=db_path, now_dt=ref + timedelta(minutes=1))
    assert p2["ok"] is False and p2["failed"] == 1

    # alert_deliveries 同时保留第 1 次 sent 与第 2 次 failed 两条独立记录，且 pushed_at 仍保留第 1 次成功时间
    with get_conn(db_path) as conn:
        logs = conn.execute(
            select(alert_deliveries)
            .where(alert_deliveries.c.alert_key.like(f"digest:{d1['id']}:%"))
            .order_by(alert_deliveries.c.id.asc())
        ).mappings().all()
        assert len(logs) == 2
        assert logs[0]["alert_key"] != logs[1]["alert_key"]
        assert [r["status"] for r in logs] == ["sent", "failed"]
        d_row = conn.execute(select(market_digests).where(market_digests.c.id == d1["id"])).mappings().first()
        assert d_row["pushed_at"] == ref.isoformat()

    # 重新生成同一 digest_key -> pushed_at 必须重置为 None，push_status 重置为 idle
    d2 = generate_market_digest(
        "daily",
        is_demo=0,
        use_ai=False,
        now_dt=ref + timedelta(minutes=5),
        db_path=db_path,
    )
    assert d2["id"] == d1["id"]
    assert d2["pushed_at"] is None
    assert d2["push_status"] == "idle"


def test_traders_repeated_creator_param_supports_comma_and_rejects_over_200(tmp_path, monkeypatch):
    """P1-7: GET /api/traders?creator=a,b&creator=c 精确匹配含逗号用户名，超过 200 个返回 422。"""
    db_path = tmp_path / "traders_comma_creator.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    init_db(db_path)

    now_iso = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc).isoformat()
    with get_conn(db_path) as conn:
        conn.execute(
            trader_scores.insert(),
            [
                {
                    "creator": "a,b",
                    "is_demo": 0,
                    "score": 88,
                    "risk_level": "high",
                    "updated_at": now_iso,
                },
                {
                    "creator": "c",
                    "is_demo": 0,
                    "score": 60,
                    "risk_level": "medium",
                    "updated_at": now_iso,
                },
                {
                    "creator": "a",
                    "is_demo": 0,
                    "score": 50,
                    "risk_level": "medium",
                    "updated_at": now_iso,
                },
            ],
        )

    with TestClient(app) as client:
        r = client.get("/api/traders", params=[("mode", "real"), ("creator", "a,b"), ("creator", "c")])
        assert r.status_code == 200
        assert [it["creator"] for it in r.json()["items"]] == ["a,b", "c"]

        too_many = [("mode", "real")] + [("creator", f"user_{i}") for i in range(201)]
        assert client.get("/api/traders", params=too_many).status_code == 422


def test_ai_ip_pinning_isolates_connection_pool_across_domains_sharing_same_ip(monkeypatch):
    """Round2 P1-1: 不同 HTTPS 域名解析到同一 IP:port 时，绝不跨域名复用同一 HTTPcore 连接池与 TLS 连接。"""
    from app import parser as parser_mod

    _mock_dns_public(monkeypatch, ["93.184.216.34"])
    parser_mod.close_llm_client()

    created_clients: list[httpx.Client] = []
    seen_calls: list[tuple[int, str, str, str]] = []

    def fake_build_client() -> httpx.Client:
        holder: dict[str, int] = {"cid": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            seen_calls.append(
                (
                    holder["cid"],
                    str(request.url),
                    str(request.headers.get("host") or ""),
                    str(request.extensions.get("sni_hostname") or ""),
                )
            )
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

        c = _REAL_HTTPX_CLIENT(
            transport=httpx.MockTransport(handler),
            trust_env=False,
            follow_redirects=False,
            verify=True,
        )
        holder["cid"] = id(c)
        created_clients.append(c)
        return c

    monkeypatch.setattr(parser_mod, "_build_llm_http_client", fake_build_client)

    try:
        payload = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]}
        admin_store.post_ai_chat_completion(
            base_url="https://a.example.com/v1",
            api_key="sk-a",
            payload=payload,
            timeout_seconds=10.0,
        )
        admin_store.post_ai_chat_completion(
            base_url="https://a.example.com/v1",
            api_key="sk-a",
            payload=payload,
            timeout_seconds=10.0,
        )
        admin_store.post_ai_chat_completion(
            base_url="https://b.example.com/v1",
            api_key="sk-b",
            payload=payload,
            timeout_seconds=10.0,
        )

        assert len(created_clients) == 2
        assert len(seen_calls) == 3
        # 同域名复用同一连接池
        assert seen_calls[0][0] == seen_calls[1][0]
        assert seen_calls[0][1] == "https://93.184.216.34/v1/chat/completions"
        assert seen_calls[0][2] == "a.example.com"
        assert seen_calls[0][3] == "a.example.com"
        # 另一域名即使解析到完全相同的 IP:443，也必须使用独立连接池与各自 Host/SNI
        assert seen_calls[2][0] != seen_calls[0][0]
        assert seen_calls[2][1] == "https://93.184.216.34/v1/chat/completions"
        assert seen_calls[2][2] == "b.example.com"
        assert seen_calls[2][3] == "b.example.com"
    finally:
        parser_mod.close_llm_client()

    assert all(c.is_closed for c in created_clients)


def test_trusted_proxy_default_loopback_only_and_uvicorn_no_proxy_headers(tmp_path, monkeypatch):
    """Round2 P1-2: 默认仅信任环回代理、非显式配置内网客户端不可伪造 XFF，且 Dockerfile/start.sh 显式禁 Uvicorn 代理头。"""
    from pathlib import Path
    from app.config import DEFAULT_TRUSTED_PROXY_IPS

    assert DEFAULT_TRUSTED_PROXY_IPS == "127.0.0.0/8,::1/128"

    repo_root = Path(__file__).resolve().parents[2]
    dockerfile_text = (repo_root / "Dockerfile").read_text(encoding="utf-8")
    start_sh_text = (repo_root / "start.sh").read_text(encoding="utf-8")
    assert "--no-proxy-headers" in dockerfile_text
    assert " --proxy-headers" not in dockerfile_text
    assert "--no-proxy-headers" in start_sh_text
    assert " --proxy-headers" not in start_sh_text

    db_path = tmp_path / "proxy_loopback_only.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("PUBLIC_MODE", "1")
    monkeypatch.setenv("ADMIN_TOKEN", "loopback-proxy-secret")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "1")
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "1")
    monkeypatch.delenv("TRUSTED_PROXY_IPS", raising=False)
    init_db(db_path)

    # 1. 默认仅信任环回：来自私网 192.168.1.50 直连伪造不同 XFF 头仍被归为 192.168.1.50 并触发 429
    with TestClient(app, client=("192.168.1.50", 51000)) as lan_client:
        for i in range(10):
            r = lan_client.post(
                "/api/admin/auth/verify",
                headers={
                    "X-Admin-Token": "wrong",
                    "X-Forwarded-For": f"198.51.100.{i + 1}",
                },
            )
            assert r.status_code == 401
        r_blocked = lan_client.post(
            "/api/admin/auth/verify",
            headers={"X-Admin-Token": "wrong", "X-Forwarded-For": "203.0.113.250"},
        )
        assert r_blocked.status_code == 429

    reset_rate_limiter()

    # 2. 来自默认环回代理 127.0.0.1：从 XFF 右侧剥离可信代理取真实客户端 IP
    with TestClient(app, client=("127.0.0.1", 51001)) as loopback_proxy:
        for i in range(10):
            r = loopback_proxy.post(
                "/api/admin/auth/verify",
                headers={
                    "X-Admin-Token": "wrong",
                    "X-Forwarded-For": f"1.1.1.{i}, 203.0.113.42, 127.0.0.1",
                },
            )
            assert r.status_code == 401
        assert (
            loopback_proxy.post(
                "/api/admin/auth/verify",
                headers={"X-Admin-Token": "wrong", "X-Forwarded-For": "9.9.9.9, 203.0.113.42"},
            ).status_code
            == 429
        )

    reset_rate_limiter()

    # 3. 显式配置 TRUSTED_PROXY_IPS 后，对应反代网段才可透传 XFF
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "127.0.0.0/8,::1/128,192.168.1.50/32")
    with TestClient(app, client=("192.168.1.50", 51002)) as trusted_lan_proxy:
        for i in range(10):
            r = trusted_lan_proxy.post(
                "/api/admin/auth/verify",
                headers={
                    "X-Admin-Token": "wrong",
                    "X-Forwarded-For": f"8.8.8.{i}, 198.51.100.77, 192.168.1.50",
                },
            )
            assert r.status_code == 401
        assert (
            trusted_lan_proxy.post(
                "/api/admin/auth/verify",
                headers={"X-Admin-Token": "wrong", "X-Forwarded-For": "198.51.100.77, 192.168.1.50"},
            ).status_code
            == 429
        )
        # 不同真实客户端 IP 不受影响
        assert (
            trusted_lan_proxy.post(
                "/api/admin/auth/verify",
                headers={"X-Admin-Token": "loopback-proxy-secret", "X-Forwarded-For": "198.51.100.88"},
            ).status_code
            == 200
        )


def test_digest_generation_and_push_full_chain_cas_prevents_stale_overwrite(tmp_path, monkeypatch):
    """Round2 P1-3: 定时生成与投递全链路 CAS 代次绑定，旧任务/旧推送绝不覆盖新正文或新状态。"""
    db_path = tmp_path / "digest_cas_full.db"
    init_db(db_path)
    _mock_dns_public(monkeypatch)

    save_notify_settings(
        {
            "enabled": True,
            "channels": {"webhook": {"enabled": True, "url": "https://hooks.example.com/cas"}},
            "rules": {
                "alert_types": ["bargain_drop"],
                "min_severity": "info",
                "max_per_round": 10,
                "quiet_hours_enabled": False,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "custom_subscriptions": [],
            },
        },
        db_path=db_path,
    )

    ref_t0 = datetime(2026, 12, 5, 13, 0, tzinfo=timezone.utc)
    dkey, _ = digest_mod.compute_digest_key("daily", 0, ref_t0)

    # 1. 定时生成 CAS：Worker 1 认领占位后中途被管理员手动重生成，Worker 1 回写必须静默放弃
    claimed1, claim_ts_1 = digest_mod._try_claim_scheduled_digest_generation(
        dkey, "daily", 0, now_dt=ref_t0, db_path=db_path
    )
    assert claimed1 is True

    # 管理员中途手动重生成
    manual_d = generate_market_digest(
        "daily",
        is_demo=0,
        use_ai=False,
        now_dt=ref_t0 + timedelta(minutes=2),
        db_path=db_path,
    )
    assert manual_d["status"] == "ready"
    assert manual_d["content_version"] == 2
    manual_created_at = manual_d["created_at"]

    # 旧定时任务延迟回写 -> CAS 命中 0 行，静默放弃，不覆盖管理员重生成的新正文与版本
    stale_res = generate_market_digest(
        "daily",
        is_demo=0,
        use_ai=False,
        now_dt=ref_t0,
        initial_push_status="pending",
        expected_generating_claim_ts=claim_ts_1,
        db_path=db_path,
    )
    assert stale_res["committed"] is False
    assert stale_res["stale_claim_aborted"] is True

    with get_conn(db_path) as conn:
        row = conn.execute(select(market_digests).where(market_digests.c.digest_key == dkey)).mappings().first()
        assert row["status"] == "ready"
        assert row["content_version"] == 2
        assert row["created_at"] == manual_created_at
        assert row["push_status"] == "idle"

    # 2. 超期接管 CAS：Worker A 占位超 10 分钟被 Worker B 接管，Worker A 返回绝不覆盖 Worker B
    dkey_w, _ = digest_mod.compute_digest_key("weekly", 0, ref_t0)
    ok_a, claim_a = digest_mod._try_claim_scheduled_digest_generation(
        dkey_w, "weekly", 0, now_dt=ref_t0, db_path=db_path
    )
    assert ok_a is True
    ok_b, claim_b = digest_mod._try_claim_scheduled_digest_generation(
        dkey_w, "weekly", 0, now_dt=ref_t0 + timedelta(minutes=11), db_path=db_path
    )
    assert ok_b is True and claim_b != claim_a
    # Worker A 过期回写被拒绝
    res_a = generate_market_digest(
        "weekly",
        is_demo=0,
        use_ai=False,
        now_dt=ref_t0,
        expected_generating_claim_ts=claim_a,
        db_path=db_path,
    )
    assert res_a["committed"] is False
    # Worker B 正常提交成功
    res_b = generate_market_digest(
        "weekly",
        is_demo=0,
        use_ai=False,
        now_dt=ref_t0 + timedelta(minutes=11),
        expected_generating_claim_ts=claim_b,
        db_path=db_path,
    )
    assert res_b["status"] == "ready"
    assert res_b["content_version"] == 2

    # 3. 在途推送期间重生成同一期简报：旧推送成功后审计日志保留，但新正文的 pushed_at 保持 None、push_status 不被标成 sent
    regenerated_mid_flight = {"done": False}

    def mid_flight_regen_send(**kw):
        if not regenerated_mid_flight["done"]:
            regenerated_mid_flight["done"] = True
            generate_market_digest(
                "daily",
                is_demo=0,
                use_ai=False,
                now_dt=ref_t0 + timedelta(minutes=5),
                db_path=db_path,
            )
        return 200, b'{"ok":true}'

    _mock_notifier_httpx(monkeypatch, mid_flight_regen_send)
    p_old = push_market_digest(manual_d, db_path=db_path, now_dt=ref_t0 + timedelta(minutes=4))
    assert p_old["ok"] is True and p_old["sent"] == 1
    assert p_old["pushed_at"] is None  # 版本已升至 3，CAS 拒绝污染新正文

    with get_conn(db_path) as conn:
        latest_row = conn.execute(select(market_digests).where(market_digests.c.digest_key == dkey)).mappings().first()
        assert latest_row["content_version"] == 3
        assert latest_row["pushed_at"] is None
        assert latest_row["push_status"] == "idle"
        audit_rows = conn.execute(
            select(alert_deliveries).where(alert_deliveries.c.alert_key.like(f"digest:{manual_d['id']}:%"))
        ).mappings().all()
        assert len(audit_rows) == 1
        assert audit_rows[0]["status"] == "sent"


def test_digest_push_queue_sql_pushdown_prevents_starvation_and_converges_terminal_failed(tmp_path, monkeypatch):
    """Round2 P1-4: SQL 下推到期过滤防止 12 条退避中 failed 饿死旧 pending，且失败退避与超限终态严格收敛。"""
    db_path = tmp_path / "digest_push_queue.db"
    init_db(db_path)
    _mock_dns_public(monkeypatch)

    save_notify_settings(
        {
            "enabled": True,
            "channels": {"webhook": {"enabled": True, "url": "https://hooks.example.com/queue"}},
            "rules": {
                "alert_types": ["bargain_drop"],
                "min_severity": "info",
                "max_per_round": 10,
                "quiet_hours_enabled": False,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "custom_subscriptions": [],
            },
        },
        db_path=db_path,
    )

    now_dt = datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)
    future_retry_iso = (now_dt + timedelta(minutes=10)).isoformat()
    old_created_iso = (now_dt - timedelta(days=2)).isoformat()
    stale_pushing_iso = (now_dt - timedelta(minutes=10)).isoformat()

    with get_conn(db_path) as conn:
        # 1 条较早的 pending 简报
        conn.execute(
            market_digests.insert().values(
                digest_key="daily:0:2026-12-08",
                period_type="daily",
                is_demo=0,
                period_start=old_created_iso,
                period_end=old_created_iso,
                title="旧 pending 简报",
                summary_md="旧 pending 正文",
                stats_json="{}",
                source="rules",
                status="ready",
                push_status="pending",
                content_version=1,
                push_attempt_count=0,
                next_push_retry_at=None,
                pushed_at=None,
                created_at=old_created_iso,
                updated_at=old_created_iso,
            )
        )
        # 12 条更新但处于退避期未到期的 failed 简报
        for i in range(12):
            c_iso = (now_dt - timedelta(hours=12 - i)).isoformat()
            conn.execute(
                market_digests.insert().values(
                    digest_key=f"daily:0:2026-12-fail-{i:02d}",
                    period_type="daily",
                    is_demo=0,
                    period_start=c_iso,
                    period_end=c_iso,
                    title=f"退避中简报 {i}",
                    summary_md="退避正文",
                    stats_json="{}",
                    source="rules",
                    status="ready",
                    push_status="failed",
                    content_version=1,
                    push_attempt_count=1,
                    next_push_retry_at=future_retry_iso,
                    pushed_at=None,
                    created_at=c_iso,
                    updated_at=c_iso,
                )
            )
        # 1 条超期（>5 分钟）且已耗尽最大尝试次数的 pushing 记录 -> 应自动收敛为终态 failed 且不发包
        conn.execute(
            market_digests.insert().values(
                digest_key="daily:0:2026-12-exhausted-pushing",
                period_type="daily",
                is_demo=0,
                period_start=stale_pushing_iso,
                period_end=stale_pushing_iso,
                title="耗尽 pushing 简报",
                summary_md="正文",
                stats_json="{}",
                source="rules",
                status="ready",
                push_status="pushing",
                content_version=1,
                push_attempt_count=digest_mod.DIGEST_MAX_PUSH_ATTEMPTS,
                next_push_retry_at=None,
                pushed_at=None,
                created_at=stale_pushing_iso,
                updated_at=stale_pushing_iso,
            )
        )

    sent_titles: list[str] = []
    _mock_notifier_httpx(
        monkeypatch,
        lambda **kw: (sent_titles.append(kw["payload"].get("title", "")) or 200, b'{"ok":true}'),
    )

    cfg = {"auto_push": True}
    pushed = digest_mod._advance_scheduled_digest_pushes(cfg, ref_dt=now_dt, db_path=db_path)
    assert pushed == ["daily:0:2026-12-08"]
    assert sent_titles == ["旧 pending 简报"]

    with get_conn(db_path) as conn:
        exhausted = conn.execute(
            select(market_digests).where(market_digests.c.digest_key == "daily:0:2026-12-exhausted-pushing")
        ).mappings().first()
        assert exhausted["push_status"] == "failed"
        assert exhausted["next_push_retry_at"] is None

    # 2. 验证单条简报连续失败按退避推进并在第 4 次达到终态后不再被重复拉起
    fail_key = "daily:0:2026-12-always-fail"
    t0 = datetime(2026, 12, 11, 14, 0, tzinfo=timezone.utc)
    with get_conn(db_path) as conn:
        # 清理前面 12 条测试数据以免到期干扰计数
        conn.execute(
            market_digests.delete().where(market_digests.c.digest_key.like("daily:0:2026-12-fail-%"))
        )
        conn.execute(
            market_digests.insert().values(
                digest_key=fail_key,
                period_type="daily",
                is_demo=0,
                period_start=t0.isoformat(),
                period_end=t0.isoformat(),
                title="持续失败简报",
                summary_md="正文",
                stats_json="{}",
                source="rules",
                status="ready",
                push_status="pending",
                content_version=1,
                push_attempt_count=0,
                next_push_retry_at=None,
                pushed_at=None,
                created_at=t0.isoformat(),
                updated_at=t0.isoformat(),
            )
        )

    fail_calls = {"count": 0}
    _mock_notifier_httpx(
        monkeypatch,
        lambda **kw: (fail_calls.__setitem__("count", fail_calls["count"] + 1) or 500, b"boom"),
    )

    # 第 1 次失败 -> 退避 120s
    digest_mod._advance_scheduled_digest_pushes(cfg, ref_dt=t0, db_path=db_path)
    assert fail_calls["count"] == 1
    # 未到退避时间（+60s）绝不拉起
    digest_mod._advance_scheduled_digest_pushes(cfg, ref_dt=t0 + timedelta(seconds=60), db_path=db_path)
    assert fail_calls["count"] == 1

    # 第 2 次失败（+121s）-> 退避 600s
    t1 = t0 + timedelta(seconds=121)
    digest_mod._advance_scheduled_digest_pushes(cfg, ref_dt=t1, db_path=db_path)
    assert fail_calls["count"] == 2

    # 第 3 次失败（+601s）-> 退避 1800s
    t2 = t1 + timedelta(seconds=601)
    digest_mod._advance_scheduled_digest_pushes(cfg, ref_dt=t2, db_path=db_path)
    assert fail_calls["count"] == 3

    # 第 4 次失败（+1801s）-> 达到最大次数，收敛为终态 failed（next_push_retry_at=None）
    t3 = t2 + timedelta(seconds=1801)
    digest_mod._advance_scheduled_digest_pushes(cfg, ref_dt=t3, db_path=db_path)
    assert fail_calls["count"] == 4

    with get_conn(db_path) as conn:
        f_row = conn.execute(select(market_digests).where(market_digests.c.digest_key == fail_key)).mappings().first()
        assert f_row["push_status"] == "failed"
        assert f_row["push_attempt_count"] == digest_mod.DIGEST_MAX_PUSH_ATTEMPTS
        assert f_row["next_push_retry_at"] is None

    # 1 天后再巡检也不再触发任何发包
    digest_mod._advance_scheduled_digest_pushes(cfg, ref_dt=t3 + timedelta(days=1), db_path=db_path)
    assert fail_calls["count"] == 4


def test_digest_manual_generation_out_of_order_never_overwrites_newer(tmp_path, monkeypatch):
    """路线 D 边缘清零：两次手动生成逆序完成，早启动慢任务绝不覆盖后启动已提交的新正文。"""
    db_path = tmp_path / "digest_manual_race.db"
    init_db(db_path)

    t1 = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 12, 10, 0, 5, tzinfo=timezone.utc)

    slow_entered = threading.Event()
    fast_committed = threading.Event()

    def fake_ai_polish(period_type, period_label, stats, *, db_path=None):
        # 根据当前 stats 或线程名区分快慢两次生成
        if threading.current_thread().name == "slow-gen":
            slow_entered.set()
            assert fast_committed.wait(timeout=5.0)
            return "旧的慢生成正文（绝不应覆盖）", "mock-slow", None
        return "新的快生成正文（应保留）", "mock-fast", None

    monkeypatch.setattr(digest_mod, "_try_polish_digest_with_ai", fake_ai_polish)

    res_holder: dict[str, dict] = {}

    def run_slow():
        res_holder["slow"] = digest_mod.generate_market_digest(
            "daily", is_demo=0, use_ai=True, now_dt=t1, db_path=db_path
        )

    def run_fast():
        assert slow_entered.wait(timeout=5.0)
        res_holder["fast"] = digest_mod.generate_market_digest(
            "daily", is_demo=0, use_ai=True, now_dt=t2, db_path=db_path
        )
        fast_committed.set()

    th_slow = threading.Thread(target=run_slow, name="slow-gen")
    th_fast = threading.Thread(target=run_fast, name="fast-gen")
    th_slow.start()
    th_fast.start()
    th_slow.join(timeout=10.0)
    th_fast.join(timeout=10.0)

    assert res_holder["fast"]["summary_md"] == "新的快生成正文（应保留）"
    assert res_holder["slow"].get("committed") is False
    assert res_holder["slow"].get("stale_generation_aborted") is True

    with get_conn(db_path) as conn:
        latest = digest_mod.get_latest_market_digest(conn, period="daily", mode="real")
        assert latest is not None
        assert latest["summary_md"] == "新的快生成正文（应保留）"
        assert latest["ai_model"] == "mock-fast"


def test_digest_manual_push_out_of_order_monotonic_pushed_at_and_realtime_clock(tmp_path, monkeypatch):
    """路线 D 边缘清零：
    1. 同版本两次手动推送逆序完成，绝不覆盖新代次且 pushed_at 单调不倒退；
    2. 定时补推慢前序任务后，下一条认领与失败退避使用实时新时钟而非首条巡检开始时刻。
    """
    from app.notifier import push_market_digest

    db_path = tmp_path / "digest_push_monotonic_clock.db"
    init_db(db_path)
    _mock_dns_public(monkeypatch)
    save_notify_settings(
        {
            "enabled": True,
            "channels": {
                "webhook": {"enabled": True, "url": "https://hooks.example.com/digest-race"},
            },
            "rules": {
                "alert_types": [],
                "min_severity": "info",
                "max_per_round": 10,
                "quiet_hours_enabled": False,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "custom_subscriptions": [],
            },
        },
        db_path=db_path,
    )

    t0 = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
    d = digest_mod.generate_market_digest("daily", is_demo=0, use_ai=False, now_dt=t0, db_path=db_path)

    # 1. 同版本两次手动推送并发逆序完成：push_old (t+10s) 先发包但后回写，push_new (t+30s) 后发包先回写
    old_in_send = threading.Event()
    new_done = threading.Event()
    first_send_lock = threading.Lock()
    first_send_seen = {"v": False}

    def fake_send(**kw):
        is_first = False
        with first_send_lock:
            if not first_send_seen["v"]:
                first_send_seen["v"] = True
                is_first = True
        if is_first:
            old_in_send.set()
            assert new_done.wait(timeout=5.0)
        return 200, b'{"ok":true}'

    _mock_notifier_httpx(monkeypatch, fake_send)

    push_results: dict[str, dict] = {}
    t_old = t0 + timedelta(seconds=10)
    t_new = t0 + timedelta(seconds=30)

    def run_old():
        push_results["old"] = push_market_digest(d, db_path=db_path, now_dt=t_old)

    def run_new():
        assert old_in_send.wait(timeout=5.0)
        push_results["new"] = push_market_digest(d, db_path=db_path, now_dt=t_new)
        new_done.set()

    th_old = threading.Thread(target=run_old, name="push-old")
    th_new = threading.Thread(target=run_new, name="push-new")
    th_old.start()
    th_new.start()
    th_old.join(timeout=10.0)
    th_new.join(timeout=10.0)

    assert push_results["new"]["ok"] is True
    assert push_results["new"]["pushed_at"] == t_new.isoformat()
    # 旧手动推送代次已被新推送推进，CAS 拒绝覆盖，pushed_at 绝不倒退回 t_old
    assert push_results["old"]["pushed_at"] is None

    with get_conn(db_path) as conn:
        saved = digest_mod.get_market_digest_by_id(conn, d["id"])
        assert saved is not None
        assert saved["pushed_at"] == t_new.isoformat()
        # P1-4: 手动推送仅推进 push_generation，绝不消耗定时重试计数器 push_attempt_count
        assert saved["push_generation"] == 2
        assert saved["push_attempt_count"] == 0

    # 2. 定时补推每条使用实时 clock：前序慢推送耗时 200s 后，第二条失败退避基准必须基于 t_start + 200s
    t_base = datetime(2026, 12, 13, 10, 0, 0, tzinfo=timezone.utc)
    clock_state = {"now": t_base}

    with get_conn(db_path) as conn:
        for idx, key in enumerate(("daily:0:2026-12-13-a", "daily:0:2026-12-13-b")):
            c_iso = (t_base - timedelta(minutes=10 - idx)).isoformat()
            conn.execute(
                market_digests.insert().values(
                    digest_key=key,
                    period_type="daily",
                    is_demo=0,
                    period_start=c_iso,
                    period_end=c_iso,
                    title=f"实时时钟测试 {idx}",
                    summary_md="正文",
                    stats_json="{}",
                    source="rules",
                    status="ready",
                    push_status="pending",
                    content_version=1,
                    push_attempt_count=0,
                    next_push_retry_at=None,
                    pushed_at=None,
                    created_at=c_iso,
                    updated_at=c_iso,
                )
            )

    call_idx = {"n": 0}

    def slow_then_fail(**kw):
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            # 模拟第 1 条推送耗时 200 秒
            clock_state["now"] = clock_state["now"] + timedelta(seconds=200)
            return 200, b'{"ok":true}'
        # 第 2 条推送再耗时 5 秒后失败
        clock_state["now"] = clock_state["now"] + timedelta(seconds=5)
        return 500, b"fail"

    _mock_notifier_httpx(monkeypatch, slow_then_fail)
    pushed_keys = digest_mod._advance_scheduled_digest_pushes(
        {"auto_push": True},
        clock=lambda: clock_state["now"],
        db_path=db_path,
    )
    assert pushed_keys == ["daily:0:2026-12-13-a"]

    with get_conn(db_path) as conn:
        row_b = conn.execute(
            select(market_digests).where(market_digests.c.digest_key == "daily:0:2026-12-13-b")
        ).mappings().one()
        assert row_b["push_status"] == "failed"
        # 第 2 条在 t_base + 205s 失败，退避 120s 后 next_push_retry_at 必须为 t_base + 325s（而非 t_base + 120s）
        assert row_b["next_push_retry_at"] == (t_base + timedelta(seconds=325)).isoformat()
        assert row_b["updated_at"] == (t_base + timedelta(seconds=205)).isoformat()


def test_digest_manual_push_does_not_exhaust_scheduled_retries_and_aborts_stale_version(tmp_path, monkeypatch):
    """P1-4: 手动推送失败 5 次不消耗定时重试额度；过期 content_version 手动推送直接跳过且 0 发包。"""
    from app.notifier import push_market_digest

    db_path = tmp_path / "digest_p1_4.db"
    init_db(db_path)
    _mock_dns_public(monkeypatch)
    save_notify_settings(
        {
            "enabled": True,
            "channels": {
                "webhook": {"enabled": True, "url": "https://hooks.example.com/digest-p1-4"},
            },
            "rules": {
                "alert_types": [],
                "min_severity": "info",
                "max_per_round": 10,
                "quiet_hours_enabled": False,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "custom_subscriptions": [],
            },
        },
        db_path=db_path,
    )

    t0 = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
    # 写入一条待定时推送（push_status='pending'）的简报
    with get_conn(db_path) as conn:
        c_iso = t0.isoformat()
        conn.execute(
            market_digests.insert().values(
                digest_key="daily:0:2026-12-14",
                period_type="daily",
                is_demo=0,
                period_start=c_iso,
                period_end=c_iso,
                title="定时待推简报",
                summary_md="v1 正文",
                stats_json="{}",
                source="rules",
                status="ready",
                push_status="pending",
                content_version=1,
                push_generation=0,
                push_attempt_count=0,
                next_push_retry_at=None,
                pushed_at=None,
                created_at=c_iso,
                updated_at=c_iso,
            )
        )
        d_v1 = digest_mod.get_latest_market_digest(conn, period="daily", mode="real")
        assert d_v1 is not None

    # 1. 连续 5 次失败手动推送：推进 push_generation=5，但 push_attempt_count 始终为 0
    _mock_notifier_httpx(monkeypatch, lambda **_kw: (500, b"fail"))
    for i in range(5):
        res = push_market_digest(d_v1, db_path=db_path, now_dt=t0 + timedelta(seconds=10 * (i + 1)))
        assert res["ok"] is False

    with get_conn(db_path) as conn:
        mid = digest_mod.get_market_digest_by_id(conn, d_v1["id"])
        assert mid is not None
        assert mid["push_generation"] == 5
        assert mid["push_attempt_count"] == 0
        assert mid["push_status"] == "pending"

    # 2. 随后定时补推仍可正常认领并成功推送
    _mock_notifier_httpx(monkeypatch, lambda **_kw: (200, b'{"ok":true}'))
    pushed = digest_mod._advance_scheduled_digest_pushes(
        {"auto_push": True},
        clock=lambda: t0 + timedelta(minutes=2),
        db_path=db_path,
    )
    assert pushed == ["daily:0:2026-12-14"]
    with get_conn(db_path) as conn:
        after_sched = digest_mod.get_market_digest_by_id(conn, d_v1["id"])
        assert after_sched is not None
        assert after_sched["push_status"] == "sent"
        assert after_sched["push_attempt_count"] == 1
        assert after_sched["push_generation"] == 6

    # 3. 重生成简报升级到 content_version=2 后，持旧版本 d_v1 (content_version=1) 手动推送必须直接跳过且 0 出站
    d_v2 = digest_mod.generate_market_digest(
        "daily", is_demo=0, use_ai=False, now_dt=t0 + timedelta(minutes=5), db_path=db_path
    )
    assert d_v2["content_version"] == 2

    outbound_calls = {"n": 0}

    def count_send(**_kw):
        outbound_calls["n"] += 1
        return 200, b'{"ok":true}'

    _mock_notifier_httpx(monkeypatch, count_send)
    stale_res = push_market_digest(d_v1, db_path=db_path, now_dt=t0 + timedelta(minutes=6))
    assert stale_res["ok"] is False
    assert stale_res["skipped"] is True
    assert stale_res["reason"] == "stale_digest_version"
    assert outbound_calls["n"] == 0


def test_digest_manual_push_rejected_while_scheduled_push_in_progress_preserves_settlement(tmp_path, monkeypatch):
    """P1-3: 自动推送认领在途 (pushing 未超时) 时，手动推送礼貌拒绝 (push_in_progress, 0 发包、代次不变)，保障自动结算变为 sent。"""
    from app.notifier import push_market_digest

    db_path = tmp_path / "digest_push_in_progress.db"
    init_db(db_path)
    _mock_dns_public(monkeypatch)
    save_notify_settings(
        {
            "enabled": True,
            "channels": {
                "webhook": {"enabled": True, "url": "https://hooks.example.com/digest-in-flight"},
            },
            "rules": {
                "alert_types": [],
                "min_severity": "info",
                "max_per_round": 10,
                "quiet_hours_enabled": False,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "custom_subscriptions": [],
            },
        },
        db_path=db_path,
    )

    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
    with get_conn(db_path) as conn:
        c_iso = t0.isoformat()
        conn.execute(
            market_digests.insert().values(
                digest_key="daily:0:2026-12-15",
                period_type="daily",
                is_demo=0,
                period_start=c_iso,
                period_end=c_iso,
                title="在途自动推送互斥测试",
                summary_md="自动推送正文",
                stats_json="{}",
                source="rules",
                status="ready",
                push_status="pending",
                content_version=1,
                push_generation=0,
                push_attempt_count=0,
                next_push_retry_at=None,
                pushed_at=None,
                created_at=c_iso,
                updated_at=c_iso,
            )
        )
        digest_row = digest_mod.get_latest_market_digest(conn, period="daily", mode="real")
        assert digest_row is not None

    sched_in_flight = threading.Event()
    allow_sched_finish = threading.Event()
    http_calls = {"n": 0}

    def blocked_send(**_kw):
        http_calls["n"] += 1
        sched_in_flight.set()
        assert allow_sched_finish.wait(timeout=5.0)
        return 200, b'{"ok":true}'

    _mock_notifier_httpx(monkeypatch, blocked_send)

    sched_result: list[list[str]] = []

    def run_sched():
        sched_result.append(
            digest_mod._advance_scheduled_digest_pushes(
                {"auto_push": True},
                clock=lambda: t0 + timedelta(seconds=10),
                db_path=db_path,
            )
        )

    th_sched = threading.Thread(target=run_sched, name="sched-push-inflight")
    th_sched.start()
    assert sched_in_flight.wait(timeout=5.0)

    # 在途租约内（距认领仅 20 秒 < 300 秒）发起手动推送 -> 必须拒绝、0 额外发包、代次不变
    manual_res = push_market_digest(
        digest_row,
        db_path=db_path,
        now_dt=t0 + timedelta(seconds=30),
    )
    assert manual_res["ok"] is False
    assert manual_res["skipped"] is True
    assert manual_res["reason"] == "push_in_progress"
    assert http_calls["n"] == 1

    with get_conn(db_path) as conn:
        mid = digest_mod.get_market_digest_by_id(conn, digest_row["id"])
        assert mid is not None
        assert mid["push_status"] == "pushing"
        assert mid["push_generation"] == 1
        assert mid["push_attempt_count"] == 1

    # 放行自动推送完成 -> 顺利结算为 sent，不被滞留在 pushing
    allow_sched_finish.set()
    th_sched.join(timeout=10.0)
    assert sched_result == [["daily:0:2026-12-15"]]

    with get_conn(db_path) as conn:
        final = digest_mod.get_market_digest_by_id(conn, digest_row["id"])
        assert final is not None
        assert final["push_status"] == "sent"
        assert final["push_generation"] == 1
        assert final["push_attempt_count"] == 1
        assert final["pushed_at"] is not None

    # 额外验证：若某行滞留 pushing 超过 5 分钟租约（300s），手动推送允许接管递增代次并完成发送
    with get_conn(db_path) as conn:
        stale_iso = t0.isoformat()
        conn.execute(
            market_digests.insert().values(
                digest_key="daily:0:2026-12-16-stale",
                period_type="daily",
                is_demo=0,
                period_start=stale_iso,
                period_end=stale_iso,
                title="超时 pushing 接管测试",
                summary_md="正文",
                stats_json="{}",
                source="rules",
                status="ready",
                push_status="pushing",
                content_version=1,
                push_generation=2,
                push_attempt_count=1,
                next_push_retry_at=None,
                pushed_at=None,
                created_at=stale_iso,
                updated_at=stale_iso,
            )
        )
        stale_row = conn.execute(
            select(market_digests).where(market_digests.c.digest_key == "daily:0:2026-12-16-stale")
        ).mappings().one()
        stale_digest = digest_mod._row_to_digest_dict(stale_row)

    _mock_notifier_httpx(monkeypatch, lambda **_kw: (200, b'{"ok":true}'))
    takeover_res = push_market_digest(
        stale_digest,
        db_path=db_path,
        now_dt=t0 + timedelta(seconds=digest_mod.DIGEST_PUSHING_STALE_SECONDS + 5),
    )
    assert takeover_res["ok"] is True
    with get_conn(db_path) as conn:
        after_takeover = digest_mod.get_market_digest_by_id(conn, stale_digest["id"])
        assert after_takeover is not None
        assert after_takeover["push_status"] == "sent"
        assert after_takeover["push_generation"] == 3
        assert after_takeover["push_attempt_count"] == 1




