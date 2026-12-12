from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import socket
import threading
import time

import httpx
import pytest
from sqlalchemy import select

from app import admin_store, collector, notifier
from app.admin_store import (
    AdminValidationError,
    get_effective_notify_config,
    get_public_notify_settings,
    save_notify_settings,
    validate_notify_url,
)
from app.db import alert_deliveries, get_conn, init_db, raw_posts, watchlist
from app.notifier import (
    _finalize_deliveries,
    compute_feishu_sign,
    dispatch_notifications,
    is_in_quiet_hours,
    list_notify_logs,
    retry_due_notifications,
)
from app.seed import load_demo_data


def _mock_dns(monkeypatch, ips: list[str]):
    monkeypatch.setattr(
        admin_store.socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [
            (
                socket.AF_INET6 if ":" in ip else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (ip, int(port or 443)),
            )
            for ip in ips
        ],
    )


_REAL_HTTPX_CLIENT = httpx.Client


def _mock_httpx_post(monkeypatch, handler):
    """基于真实 httpx.Client + httpx.MockTransport 拦截出站推送，透传全部真实连接参数与流式响应生命周期。"""

    def wrapped_client(*args, **kwargs):
        trust_env = kwargs.get("trust_env")
        follow_redirects = kwargs.get("follow_redirects")
        verify = kwargs.get("verify")

        def transport_handler(request: httpx.Request) -> httpx.Response:
            raw_body = request.content
            try:
                parsed_payload = json.loads(raw_body.decode("utf-8")) if raw_body else None
            except Exception:
                parsed_payload = None
            headers_ci = {k: v for k, v in request.headers.items()}
            # 兼容测试里用大小写键名如 "Host" / "Authorization" 读取
            if "host" in headers_ci and "Host" not in headers_ci:
                headers_ci["Host"] = headers_ci["host"]
            if "authorization" in headers_ci and "Authorization" not in headers_ci:
                headers_ci["Authorization"] = headers_ci["authorization"]

            status_code, body = handler(
                method=request.method,
                url=str(request.url),
                headers=headers_ci,
                payload=parsed_payload,
                extensions=dict(request.extensions),
                follow_redirects=follow_redirects,
                trust_env=trust_env,
                verify=verify,
            )
            return httpx.Response(status_code, content=body or b"")

        return _REAL_HTTPX_CLIENT(*args, transport=httpx.MockTransport(transport_handler), **kwargs)

    monkeypatch.setattr(notifier.httpx, "Client", wrapped_client)


def test_validate_notify_url_ssrf_and_allow_private(monkeypatch):
    monkeypatch.delenv("NOTIFY_ALLOW_PRIVATE_URLS", raising=False)
    _mock_dns(monkeypatch, ["93.184.216.34"])

    assert (
        validate_notify_url("https://hooks.example.com/v1/notify?token=abc&k=1")
        == "https://hooks.example.com/v1/notify?token=abc&k=1"
    )
    assert validate_notify_url("http://hooks.example.com:8080/push/") == "http://hooks.example.com:8080/push"

    for bad in (
        "ftp://hooks.example.com/a",
        "file:///etc/passwd",
        "https://user:pass@hooks.example.com/hook",
        "https://hooks.example.com/hook#frag",
        "https://127.0.0.1:8080/hook",
        "http://localhost:8080/hook",
        "http://10.0.0.5/hook",
        "http://100.64.0.10/hook",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]:8080/hook",
        "http://[::ffff:127.0.0.1]/hook",
    ):
        with pytest.raises(AdminValidationError):
            validate_notify_url(bad, allow_private=False)

    with pytest.raises(AdminValidationError):
        validate_notify_url("https://api.telegram.org?x=1", allow_query=False)

    # DNS 重绑定：域名解析到私网 IP 时拦截
    _mock_dns(monkeypatch, ["127.0.0.1"])
    with pytest.raises(AdminValidationError):
        validate_notify_url("https://rebind.example.com/hook", allow_private=False, verify_dns=True)

    # allow_private=True 放行内网自建服务
    assert (
        validate_notify_url("http://192.168.1.50:8080/bark?foo=1", allow_private=True, verify_dns=True)
        == "http://192.168.1.50:8080/bark?foo=1"
    )


def test_ssrf_pinned_ip_sni_host_and_trust_env_false(tmp_path, monkeypatch):
    """P1-1: 验证发包与测试均禁用环境代理、直接连接已验 IP、并保留 Host 头与 TLS SNI。"""
    db_path = tmp_path / "notify_pin.db"
    init_db(db_path)
    monkeypatch.delenv("NOTIFY_ALLOW_PRIVATE_URLS", raising=False)
    _mock_dns(monkeypatch, ["93.184.216.34"])

    captured: list[dict] = []

    def fake_handler(**kw):
        captured.append(kw)
        return 200, b'{"ok":true}'

    _mock_httpx_post(monkeypatch, fake_handler)

    # 1. 草稿测试走 IP 固定 + trust_env=False + verify=True + SNI + Host
    res = notifier.test_notify_channel(
        "webhook",
        {"url": "https://hooks.example.com:8443/v1/hook?token=abc", "bearer_token": "tok-1"},
        db_path=db_path,
    )
    assert res["ok"] is True
    call = captured[-1]
    assert call["trust_env"] is False
    assert call["verify"] is True
    assert call["follow_redirects"] is False
    assert call["url"] == "https://93.184.216.34:8443/v1/hook?token=abc"
    assert call["headers"]["Host"] == "hooks.example.com:8443"
    assert call["extensions"]["sni_hostname"] == "hooks.example.com"

    # 2. 生产分发同样走同一套 IP 固定边界
    save_notify_settings(
        {
            "enabled": True,
            "channels": {
                "webhook": {"enabled": True, "url": "https://hooks.example.com/prod-hook"},
            },
        },
        db_path=db_path,
    )
    captured.clear()
    dispatch_notifications(
        [
            {
                "alert_key": "bargain_drop:0:pin1",
                "alert_type": "bargain_drop",
                "severity": "medium",
                "title": "t",
                "summary": "s",
                "detail": {},
            }
        ],
        is_demo=False,
        db_path=db_path,
    )
    assert len(captured) == 1
    assert captured[0]["trust_env"] is False
    assert captured[0]["verify"] is True
    assert captured[0]["url"] == "https://93.184.216.34/prod-hook"
    assert captured[0]["headers"]["Host"] == "hooks.example.com"
    assert captured[0]["extensions"]["sni_hostname"] == "hooks.example.com"

    # 3. 域名解析含私网 IP 时测试直接拦截（422 / AdminValidationError）
    _mock_dns(monkeypatch, ["93.184.216.34", "10.0.0.8"])
    with pytest.raises(AdminValidationError):
        notifier.test_notify_channel("webhook", {"url": "https://rebind.example.com/hook"}, db_path=db_path)


def test_notify_settings_masking_retention_clear_and_url_change_guard(tmp_path, monkeypatch):
    db_path = tmp_path / "notify_cfg.db"
    init_db(db_path)
    monkeypatch.delenv("NOTIFY_ALLOW_PRIVATE_URLS", raising=False)

    saved = save_notify_settings(
        {
            "enabled": True,
            "channels": {
                "telegram": {
                    "enabled": True,
                    "api_base": "https://api.telegram.org",
                    "chat_id": "123456",
                    "bot_token": "123456:ABCDEF-very-secret-token-9999",
                },
                "bark": {
                    "enabled": True,
                    "server_url": "https://api.day.app",
                    "device_key": "bark-device-secret-8888",
                    "group": "VPS",
                    "sound": "bell",
                },
                "feishu": {
                    "enabled": True,
                    "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/secret-hook-7777",
                    "secret": "feishu-sign-secret-6666",
                },
                "webhook": {
                    "enabled": True,
                    "url": "https://hooks.example.com/secret-path/radar?token=wh-query-secret-1111",
                    "bearer_token": "wh-bearer-secret-5555",
                },
            },
            "rules": {
                "alert_types": ["bargain_drop", "high_freq"],
                "min_severity": "medium",
                "max_per_round": 5,
                "quiet_hours_enabled": True,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "custom_subscriptions": [
                    {
                        "id": "sub_dmit",
                        "name": "DMIT 漏油监控",
                        "enabled": True,
                        "sku_key": "dmit:lax-eb-wee",
                        "direction": "sell",
                        "max_net_premium_cny": 100,
                        "min_discount_below_median_cny": 20,
                    }
                ],
            },
        },
        db_path=db_path,
    )

    # P1-2: 返回必须全面脱敏，绝不泄露明文密钥、飞书路径 token 或 Webhook 路径/query token
    dumped = json.dumps(saved)
    for forbidden in (
        "very-secret-token",
        "bark-device-secret",
        "secret-hook-7777",
        "feishu-sign-secret",
        "wh-bearer-secret",
        "wh-query-secret-1111",
        "secret-path",
    ):
        assert forbidden not in dumped

    assert saved["channels"]["telegram"]["has_bot_token"] is True
    assert saved["channels"]["bark"]["has_device_key"] is True
    assert saved["channels"]["feishu"]["has_webhook_url"] is True
    assert saved["channels"]["feishu"]["webhook_url_masked"] == "https://open.feishu.cn/****"
    assert saved["channels"]["feishu"]["has_secret"] is True
    assert "url" not in saved["channels"]["webhook"]
    assert saved["channels"]["webhook"]["has_url"] is True
    assert saved["channels"]["webhook"]["url_masked"] == "https://hooks.example.com/****"
    assert saved["channels"]["webhook"]["has_bearer_token"] is True
    assert saved["rules"]["alert_types"] == ["bargain_drop", "high_freq_trader"]

    # 留空提交保留所有旧密钥与旧 URL
    save_notify_settings(
        {
            "enabled": True,
            "channels": {
                "telegram": {"enabled": True, "api_base": "https://api.telegram.org", "chat_id": "654321", "bot_token": ""},
                "bark": {"enabled": True, "server_url": "https://api.day.app", "device_key": "", "group": "Radar", "sound": ""},
                "feishu": {"enabled": True, "webhook_url": "", "secret": ""},
                "webhook": {"enabled": True, "url": "", "bearer_token": ""},
            },
            "rules": saved["rules"],
        },
        db_path=db_path,
    )
    eff = get_effective_notify_config(db_path=db_path)
    assert eff["channels"]["telegram"]["bot_token"] == "123456:ABCDEF-very-secret-token-9999"
    assert eff["channels"]["telegram"]["chat_id"] == "654321"
    assert eff["channels"]["bark"]["device_key"] == "bark-device-secret-8888"
    assert eff["channels"]["feishu"]["webhook_url"] == "https://open.feishu.cn/open-apis/bot/v2/hook/secret-hook-7777"
    assert eff["channels"]["feishu"]["secret"] == "feishu-sign-secret-6666"
    assert eff["channels"]["webhook"]["url"] == "https://hooks.example.com/secret-path/radar?token=wh-query-secret-1111"
    assert eff["channels"]["webhook"]["bearer_token"] == "wh-bearer-secret-5555"

    # 修改目标 URL 但不提供新密钥 -> 4 个通道全部拒绝（防凭据外泄）
    with pytest.raises(AdminValidationError):
        save_notify_settings(
            {"enabled": True, "channels": {"telegram": {"enabled": True, "api_base": "https://evil.example.com"}}},
            db_path=db_path,
        )
    with pytest.raises(AdminValidationError):
        save_notify_settings(
            {"enabled": True, "channels": {"bark": {"enabled": True, "server_url": "https://evil.example.com"}}},
            db_path=db_path,
        )
    with pytest.raises(AdminValidationError):
        save_notify_settings(
            {
                "enabled": True,
                "channels": {"feishu": {"enabled": True, "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/other"}},
            },
            db_path=db_path,
        )
    with pytest.raises(AdminValidationError):
        save_notify_settings(
            {"enabled": True, "channels": {"webhook": {"enabled": True, "url": "https://evil.example.com/steal"}}},
            db_path=db_path,
        )
    with pytest.raises(AdminValidationError):
        notifier.test_notify_channel("webhook", {"url": "https://evil.example.com/steal"}, db_path=db_path)

    # 显式 clear_* 清空凭据与 URL
    cleared = save_notify_settings(
        {
            "enabled": True,
            "channels": {
                "telegram": {"enabled": False, "clear_bot_token": True},
                "bark": {"enabled": False, "clear_device_key": True},
                "feishu": {"enabled": False, "clear_webhook_url": True, "clear_secret": True},
                "webhook": {"enabled": False, "clear_url": True, "clear_bearer_token": True},
            },
        },
        db_path=db_path,
    )
    assert cleared["channels"]["telegram"]["has_bot_token"] is False
    assert cleared["channels"]["bark"]["has_device_key"] is False
    assert cleared["channels"]["feishu"]["has_webhook_url"] is False
    assert cleared["channels"]["feishu"]["has_secret"] is False
    assert cleared["channels"]["webhook"]["has_url"] is False
    assert cleared["channels"]["webhook"]["has_bearer_token"] is False
    assert get_public_notify_settings(db_path=db_path)["channels"]["webhook"]["url_masked"] == ""


def test_no_secret_leak_in_logs_deliveries_or_public_api(tmp_path, monkeypatch, caplog):
    """P1-2: 断言成功与失败推送的日志、alert_deliveries.error_message、测试响应和公开配置均不泄漏任何凭据或上游原样响应。"""
    db_path = tmp_path / "notify_noleak.db"
    init_db(db_path)
    _mock_dns(monkeypatch, ["93.184.216.34"])

    secrets_list = [
        "999999:SUPER_TG_BOT_SECRET",
        "SUPER_BARK_DEVICE_KEY",
        "SUPER_FEISHU_HOOK_TOKEN",
        "SUPER_FEISHU_SIGN_SECRET",
        "SUPER_WH_QUERY_SECRET",
        "SUPER_WH_BEARER_SECRET",
        "RAW_UPSTREAM_SENSITIVE_BODY",
    ]

    save_notify_settings(
        {
            "enabled": True,
            "channels": {
                "telegram": {
                    "enabled": True,
                    "api_base": "https://api.telegram.org",
                    "chat_id": "1001",
                    "bot_token": "999999:SUPER_TG_BOT_SECRET",
                },
                "bark": {
                    "enabled": True,
                    "server_url": "https://api.day.app",
                    "device_key": "SUPER_BARK_DEVICE_KEY",
                },
                "feishu": {
                    "enabled": True,
                    "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/SUPER_FEISHU_HOOK_TOKEN",
                    "secret": "SUPER_FEISHU_SIGN_SECRET",
                },
                "webhook": {
                    "enabled": True,
                    "url": "https://hooks.example.com/notify?key=SUPER_WH_QUERY_SECRET",
                    "bearer_token": "SUPER_WH_BEARER_SECRET",
                },
            },
        },
        db_path=db_path,
    )

    # 模拟上游业务错误返回含敏感词的原始 body
    def error_handler(**kw):
        host = kw["headers"].get("Host", "")
        if "api.telegram.org" in host:
            return 200, json.dumps({"ok": False, "description": "RAW_UPSTREAM_SENSITIVE_BODY"}).encode()
        if "api.day.app" in host:
            return 200, json.dumps({"code": 400, "message": "RAW_UPSTREAM_SENSITIVE_BODY"}).encode()
        if "open.feishu.cn" in host:
            return 200, json.dumps({"code": 19021, "msg": "RAW_UPSTREAM_SENSITIVE_BODY"}).encode()
        return 502, b"RAW_UPSTREAM_SENSITIVE_BODY"

    _mock_httpx_post(monkeypatch, error_handler)

    with caplog.at_level(logging.DEBUG):
        test_res_all = [
            notifier.test_notify_channel(ch, db_path=db_path)
            for ch in ("telegram", "bark", "feishu", "webhook")
        ]
        dispatch_notifications(
            [
                {
                    "alert_key": "bargain_drop:0:leak1",
                    "alert_type": "bargain_drop",
                    "severity": "high",
                    "title": "t",
                    "summary": "s",
                    "detail": {},
                }
            ],
            is_demo=False,
            db_path=db_path,
        )

    assert logging.getLogger("httpx").level >= logging.WARNING
    assert logging.getLogger("httpcore").level >= logging.WARNING
    assert all(r["ok"] is False for r in test_res_all)
    logs_rows = list_notify_logs(limit=20, db_path=db_path)
    assert len(logs_rows) == 4
    public_cfg = get_public_notify_settings(db_path=db_path)

    combined_surface = "\n".join(
        [
            caplog.text,
            json.dumps(test_res_all, ensure_ascii=False),
            json.dumps(logs_rows, ensure_ascii=False),
            json.dumps(public_cfg, ensure_ascii=False),
        ]
    )
    for sec in secrets_list:
        assert sec not in combined_surface


def test_feishu_signature_and_four_channel_payloads(tmp_path, monkeypatch):
    db_path = tmp_path / "notify_channels.db"
    init_db(db_path)
    _mock_dns(monkeypatch, ["93.184.216.34"])

    ts = "1700000000"
    sec = "my-feishu-secret"
    expected_sign = base64.b64encode(
        hmac.new(f"{ts}\n{sec}".encode("utf-8"), digestmod=hashlib.sha256).digest()
    ).decode("utf-8")
    assert compute_feishu_sign(ts, sec) == expected_sign

    captured: list[dict] = []

    def fake_handler(**kw):
        captured.append(kw)
        host = kw["headers"].get("Host", "")
        if "api.telegram.org" in host:
            return 200, json.dumps({"ok": True}).encode()
        if "api.day.app" in host:
            return 200, json.dumps({"code": 200, "message": "success"}).encode()
        if "open.feishu.cn" in host:
            return 200, json.dumps({"code": 0, "msg": "success"}).encode()
        return 200, b'{"status":"accepted"}'

    _mock_httpx_post(monkeypatch, fake_handler)

    r_tg = notifier.test_notify_channel(
        "telegram",
        {"api_base": "https://api.telegram.org", "bot_token": "tok123456789", "chat_id": "98765"},
        db_path=db_path,
    )
    assert r_tg["ok"] is True
    assert captured[-1]["url"] == "https://93.184.216.34/bottok123456789/sendMessage"
    assert captured[-1]["headers"]["Host"] == "api.telegram.org"
    assert captured[-1]["payload"]["chat_id"] == "98765"
    assert captured[-1]["follow_redirects"] is False

    r_bark = notifier.test_notify_channel(
        "bark",
        {"server_url": "https://api.day.app", "device_key": "devkey999", "group": "VPS", "sound": "bell"},
        db_path=db_path,
    )
    assert r_bark["ok"] is True
    assert captured[-1]["url"] == "https://93.184.216.34/devkey999"
    assert captured[-1]["payload"]["group"] == "VPS"
    assert captured[-1]["payload"]["sound"] == "bell"

    r_fs = notifier.test_notify_channel(
        "feishu",
        {"webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc123", "secret": sec},
        db_path=db_path,
    )
    assert r_fs["ok"] is True
    fs_payload = captured[-1]["payload"]
    assert fs_payload["msg_type"] == "interactive"
    assert fs_payload["sign"] == compute_feishu_sign(fs_payload["timestamp"], sec)

    r_wh = notifier.test_notify_channel(
        "webhook",
        {"url": "https://hooks.example.com/vps", "bearer_token": "bearer-xyz"},
        db_path=db_path,
    )
    assert r_wh["ok"] is True
    assert captured[-1]["headers"]["Authorization"] == "Bearer bearer-xyz"
    assert captured[-1]["payload"]["event"] == "test"

    # 重定向必须拒绝跟随
    _mock_httpx_post(monkeypatch, lambda **_kw: (302, b""))
    r_redir = notifier.test_notify_channel("webhook", {"url": "https://hooks.example.com/redir"}, db_path=db_path)
    assert r_redir["ok"] is False
    assert "重定向" in r_redir["message"]


def test_atomic_concurrent_claim_sent_immutable_and_due_retry(tmp_path, monkeypatch):
    """P1-3: 验证并发原子认领不重复发包、sent 不可被晚到失败覆盖、以及到期 failed 独立退避重试。"""
    db_path = tmp_path / "notify_atomic.db"
    init_db(db_path)
    _mock_dns(monkeypatch, ["93.184.216.34"])

    save_notify_settings(
        {
            "enabled": True,
            "channels": {
                "webhook": {"enabled": True, "url": "https://hooks.example.com/atomic"},
            },
        },
        db_path=db_path,
    )

    send_count = {"n": 0}
    lock = threading.Lock()

    def slow_ok_handler(**_kw):
        time.sleep(0.08)
        with lock:
            send_count["n"] += 1
        return 200, b'{"ok":true}'

    _mock_httpx_post(monkeypatch, slow_ok_handler)

    alert_item = [
        {
            "alert_key": "bargain_drop:0:race1",
            "alert_type": "bargain_drop",
            "severity": "high",
            "title": "并发测试",
            "summary": "仅发一次",
            "detail": {},
        }
    ]

    t0 = datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc)
    barrier = threading.Barrier(2)
    results: list[dict] = []

    def worker():
        barrier.wait()
        r = dispatch_notifications(alert_item, is_demo=False, db_path=db_path, now_dt=t0)
        results.append(r)

    threads = [threading.Thread(target=worker), threading.Thread(target=worker)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    # 两条并发分发严格只发出 1 次 HTTP 请求
    assert send_count["n"] == 1
    assert sum(r["sent"] for r in results) == 1
    assert sum(r["deduped"] for r in results) == 1

    # 晚到的 failed 回写绝不可覆盖已 sent 状态
    _finalize_deliveries(
        "webhook",
        [{"alert_key": "bargain_drop:0:race1", "status": "failed", "error_message": "晚到失败", "attempt_count": 1}],
        now_dt=t0 + timedelta(seconds=10),
        db_path=db_path,
    )
    with get_conn(db_path) as conn:
        row = conn.execute(
            select(alert_deliveries).where(alert_deliveries.c.alert_key == "bargain_drop:0:race1")
        ).mappings().first()
        assert row["status"] == "sent"
        assert row["error_message"] is None

    # 独立失败重试：初始失败 -> 退避未到不重试 -> 到期重试成功
    fail_mode = {"fail": True}
    retry_hits = {"n": 0}

    def flaky_handler(**_kw):
        retry_hits["n"] += 1
        if fail_mode["fail"]:
            return 503, b"unavailable"
        return 200, b'{"ok":true}'

    _mock_httpx_post(monkeypatch, flaky_handler)

    t1 = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
    r_fail = dispatch_notifications(
        [
            {
                "alert_key": "bargain_drop:0:retry1",
                "alert_type": "bargain_drop",
                "severity": "medium",
                "title": "待重试",
                "summary": "首次失败",
                "detail": {},
            }
        ],
        is_demo=False,
        db_path=db_path,
        now_dt=t1,
    )
    assert r_fail["failed"] == 1
    assert retry_hits["n"] == 1

    # 1 分钟后未到 2 分钟退避窗口：不应触发重试
    r_early = retry_due_notifications(db_path=db_path, now_dt=t1 + timedelta(seconds=60))
    assert r_early["retried"] == 0
    assert retry_hits["n"] == 1

    # 2 分 1 秒后到达退避窗口且上游恢复：独立重试成功（不依赖帖子变动）
    fail_mode["fail"] = False
    r_due = retry_due_notifications(db_path=db_path, now_dt=t1 + timedelta(seconds=121))
    assert r_due["retried"] == 1
    assert r_due["sent"] == 1
    assert retry_hits["n"] == 2

    with get_conn(db_path) as conn:
        row2 = conn.execute(
            select(alert_deliveries).where(alert_deliveries.c.alert_key == "bargain_drop:0:retry1")
        ).mappings().first()
        assert row2["status"] == "sent"
        assert row2["attempt_count"] == 2
        assert row2["next_retry_at"] is None


def test_quiet_hours_dedup_retry_max_per_round_and_custom_subscriptions(tmp_path, monkeypatch):
    db_path = tmp_path / "notify_dispatch.db"
    init_db(db_path)
    _mock_dns(monkeypatch, ["93.184.216.34"])
    monkeypatch.setenv("DISPLAY_TIMEZONE", "Asia/Shanghai")

    qh_rules = {"quiet_hours_enabled": True, "quiet_hours_start": "23:00", "quiet_hours_end": "08:00"}
    assert is_in_quiet_hours(qh_rules, now_dt=datetime(2026, 4, 5, 16, 30, tzinfo=timezone.utc)) is True
    assert is_in_quiet_hours(qh_rules, now_dt=datetime(2026, 4, 5, 4, 0, tzinfo=timezone.utc)) is False

    with get_conn(db_path) as conn:
        conn.execute(
            watchlist.insert().values(
                target_type="sku",
                target_value="dmit:lax-eb-wee",
                note="关注",
                created_at="2026-04-01T00:00:00+00:00",
            )
        )

    save_notify_settings(
        {
            "enabled": True,
            "channels": {
                "webhook": {"enabled": True, "url": "https://hooks.example.com/ok"},
                "bark": {"enabled": True, "server_url": "https://api.day.app", "device_key": "dev123456"},
            },
            "rules": {
                "alert_types": ["bargain_drop", "price_spike", "flip_loop", "high_freq_trader"],
                "min_severity": "info",
                "max_per_round": 2,
                "quiet_hours_enabled": False,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "custom_subscriptions": [
                    {
                        "id": "sub_watch",
                        "name": "关注机低溢价",
                        "enabled": True,
                        "sku_key": "watched",
                        "direction": "sell",
                        "max_net_premium_cny": 80,
                        "min_discount_below_median_cny": None,
                    }
                ],
            },
        },
        db_path=db_path,
    )

    sent_calls: list[tuple[str, dict]] = []
    fail_bark = {"flag": True}

    def fake_handler(**kw):
        host = kw["headers"].get("Host", "")
        sent_calls.append((host, kw["payload"]))
        if "api.day.app" in host and fail_bark["flag"]:
            return 500, b"boom"
        if "api.day.app" in host:
            return 200, b'{"code":200}'
        return 200, b'{"ok":true}'

    _mock_httpx_post(monkeypatch, fake_handler)

    alerts_batch = [
        {
            "alert_key": "bargain_drop:0:p1",
            "alert_type": "bargain_drop",
            "severity": "medium",
            "title": "漏油 1",
            "summary": "s1",
            "detail": {"post_link": "https://www.nodeseek.com/post-1-1"},
        },
        {
            "alert_key": "bargain_drop:0:p2",
            "alert_type": "bargain_drop",
            "severity": "medium",
            "title": "漏油 2",
            "summary": "s2",
            "detail": {},
        },
    ]
    trades_batch = [
        {
            "post_id": "p3",
            "sku_key": "dmit:lax-eb-wee",
            "sku_label": "DMIT LAX.EB.WEE",
            "direction": "sell",
            "net_premium_cny": 60.0,
            "ask_price_cny": 350.0,
            "title": "【出】DMIT LAX.EB.WEE 溢价60出",
            "creator": "good_seller",
            "link": "https://www.nodeseek.com/post-3-1",
            "pub_date": "2026-04-05T10:00:00+00:00",
        },
        {
            "post_id": "p4",
            "sku_key": "dmit:lax-eb-wee",
            "sku_label": "DMIT LAX.EB.WEE",
            "direction": "sell",
            "net_premium_cny": 150.0,
            "ask_price_cny": 450.0,
            "title": "【出】DMIT LAX.EB.WEE 溢价150出",
            "creator": "high_seller",
            "link": "https://www.nodeseek.com/post-4-1",
            "pub_date": "2026-04-05T10:05:00+00:00",
        },
    ]

    t0 = datetime(2026, 4, 5, 10, 10, tzinfo=timezone.utc)
    res1 = dispatch_notifications(alerts_batch, trades_batch, is_demo=False, db_path=db_path, now_dt=t0)
    assert res1["skipped"] is False
    webhook_calls_r1 = [p for h, p in sent_calls if "hooks.example.com" in h]
    assert len(webhook_calls_r1) == 2
    assert webhook_calls_r1[0]["alert_key"] == "bargain_drop:0:p1"
    assert webhook_calls_r1[1]["event"] == "summary"
    assert webhook_calls_r1[1]["detail"]["merged_count"] == 2
    assert set(webhook_calls_r1[1]["detail"]["alert_keys"]) == {"bargain_drop:0:p2", "sub:sub_watch:post:p3"}

    # 3 分钟后重发：webhook 全部已 sent 去重跳过；bark 到期重试成功
    sent_calls.clear()
    fail_bark["flag"] = False
    res2 = dispatch_notifications(
        alerts_batch,
        trades_batch,
        is_demo=False,
        db_path=db_path,
        now_dt=t0 + timedelta(minutes=3),
    )
    assert res2["deduped"] == 3
    webhook_calls_r2 = [p for h, p in sent_calls if "hooks.example.com" in h]
    bark_calls_r2 = [p for h, p in sent_calls if "api.day.app" in h]
    assert len(webhook_calls_r2) == 0
    assert len(bark_calls_r2) == 2

    logs = list_notify_logs(limit=20, db_path=db_path)
    assert len(logs) == 6
    assert all(log["status"] == "sent" for log in logs)

    # is_demo=True 直接跳过
    sent_calls.clear()
    res_demo = dispatch_notifications(alerts_batch, trades_batch, is_demo=True, db_path=db_path)
    assert res_demo["skipped"] is True and res_demo["reason"] == "demo"
    assert len(sent_calls) == 0


def test_collector_cold_start_post_commit_and_non_trigger_paths(tmp_path, monkeypatch):
    db_path = tmp_path / "notify_collector.db"
    init_db(db_path)

    rss_round1 = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <title>NodeSeek</title>
    <item>
      <title>【出】DMIT LAX.EB.WEE 溢价120出</title>
      <link>https://www.nodeseek.com/post-81001-1</link>
      <guid>https://www.nodeseek.com/post-81001-1</guid>
      <pubDate>Fri, 04 Dec 2026 10:00:00 GMT</pubDate>
      <dc:creator>seller_a</dc:creator>
      <category>trade</category>
      <description>溢价120出</description>
    </item>
    <item>
      <title>【出】DMIT LAX.EB.WEE 溢价130出</title>
      <link>https://www.nodeseek.com/post-81002-1</link>
      <guid>https://www.nodeseek.com/post-81002-1</guid>
      <pubDate>Fri, 04 Dec 2026 11:00:00 GMT</pubDate>
      <dc:creator>seller_b</dc:creator>
      <category>trade</category>
      <description>溢价130出</description>
    </item>
  </channel>
</rss>
"""

    rss_round2 = rss_round1.replace(
        "</channel>",
        """    <item>
      <title>【出】DMIT LAX.EB.WEE 溢价40出 急出漏油</title>
      <link>https://www.nodeseek.com/post-81003-1</link>
      <guid>https://www.nodeseek.com/post-81003-1</guid>
      <pubDate>Fri, 04 Dec 2026 12:00:00 GMT</pubDate>
      <dc:creator>seller_c</dc:creator>
      <category>trade</category>
      <description>急出漏油 溢价40出</description>
    </item>
  </channel>""",
    )

    dispatch_calls: list[dict] = []
    retry_calls: list[int] = []

    def spy_dispatch(new_alerts, new_trades=None, *, is_demo=False, db_path=None, now_dt=None):
        with get_conn(db_path) as check_conn:
            committed = check_conn.execute(
                select(raw_posts.c.post_id).where(raw_posts.c.post_id == "81003")
            ).scalar_one_or_none()
        dispatch_calls.append(
            {
                "alerts": list(new_alerts),
                "trades": list(new_trades or []),
                "is_demo": is_demo,
                "post_81003_committed": committed == "81003",
            }
        )
        return {"skipped": False, "sent": 1, "failed": 0, "deduped": 0}

    def spy_retry(*, db_path=None, now_dt=None):
        retry_calls.append(1)
        return {"skipped": True, "retried": 0, "sent": 0, "failed": 0}

    monkeypatch.setattr(notifier, "dispatch_notifications", spy_dispatch)
    monkeypatch.setattr(notifier, "retry_due_notifications", spy_retry)

    responses = [
        httpx.Response(200, text=rss_round1, request=httpx.Request("GET", "https://rss.example.test/")),
        httpx.Response(200, text=rss_round2, request=httpx.Request("GET", "https://rss.example.test/")),
        httpx.Response(200, text=rss_round2, request=httpx.Request("GET", "https://rss.example.test/")),
    ]
    monkeypatch.setattr(collector, "_fetch_rss_response", lambda _url, _hdrs: responses.pop(0))

    # 1. 首次冷启动同步：严禁触发推送与重试
    r1 = collector.sync_rss_once(db_path=db_path, rss_url="https://rss.example.test/")
    assert r1["status"] == "ok" and r1["added"] == 2
    assert len(dispatch_calls) == 0
    assert len(retry_calls) == 0

    # 2. 第二轮增量同步：在事务提交后触发推送及到期失败重试
    r2 = collector.sync_rss_once(db_path=db_path, rss_url="https://rss.example.test/")
    assert r2["status"] == "ok" and r2["added"] == 1
    assert len(dispatch_calls) == 1
    assert len(retry_calls) == 1
    assert dispatch_calls[0]["post_81003_committed"] is True
    assert any(a["alert_key"] == "bargain_drop:0:81003" for a in dispatch_calls[0]["alerts"])
    assert any(t["post_id"] == "81003" for t in dispatch_calls[0]["trades"])

    # 3. force_recompute=True 严禁触发推送与重试
    r3 = collector.sync_rss_once(db_path=db_path, rss_url="https://rss.example.test/", force_recompute=True)
    assert r3["status"] == "ok"
    assert len(dispatch_calls) == 1
    assert len(retry_calls) == 1

    # 4. reparse_existing_posts 严禁触发推送
    collector.reparse_existing_posts(db_path=db_path, is_demo=0, allow_llm=False)
    assert len(dispatch_calls) == 1

    # 5. load_demo_data 严禁触发推送
    load_demo_data(db_path=db_path)
    assert len(dispatch_calls) == 1


def test_custom_subscription_min_discount_below_median(tmp_path, monkeypatch):
    db_path = tmp_path / "notify_discount_sub.db"
    init_db(db_path)
    _mock_dns(monkeypatch, ["93.184.216.34"])

    with get_conn(db_path) as conn:
        collector.upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "m1",
                    "creator": "s1",
                    "category": "trade",
                    "pub_date": "2026-05-01T10:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 溢价110出",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-m1-1",
                },
                {
                    "post_id": "m2",
                    "creator": "s2",
                    "category": "trade",
                    "pub_date": "2026-05-02T10:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 溢价120出",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-m2-1",
                },
                {
                    "post_id": "m3",
                    "creator": "s3",
                    "category": "trade",
                    "pub_date": "2026-05-03T10:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 溢价130出",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-m3-1",
                },
            ],
            is_demo=0,
            allow_llm=False,
        )

    save_notify_settings(
        {
            "enabled": True,
            "channels": {
                "webhook": {"enabled": True, "url": "https://hooks.example.com/sub"},
            },
            "rules": {
                "alert_types": [],
                "min_severity": "info",
                "max_per_round": 10,
                "quiet_hours_enabled": False,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "custom_subscriptions": [
                    {
                        "id": "sub_disc",
                        "name": "全机型折价 35 以上",
                        "enabled": True,
                        "sku_key": "*",
                        "direction": "sell",
                        "max_net_premium_cny": None,
                        "min_discount_below_median_cny": 35,
                    }
                ],
            },
        },
        db_path=db_path,
    )

    sent_payloads: list[dict] = []
    _mock_httpx_post(monkeypatch, lambda **kw: (sent_payloads.append(kw["payload"]) or 200, b'{"ok":true}'))

    res = dispatch_notifications(
        [],
        [
            {
                "post_id": "m4",
                "sku_key": "dmit:lax-eb-wee",
                "sku_label": "DMIT LAX.EB.WEE",
                "direction": "sell",
                "net_premium_cny": 80.0,
                "ask_price_cny": 360.0,
                "title": "【出】DMIT LAX.EB.WEE 溢价80出",
                "creator": "bargain_u",
                "link": "https://www.nodeseek.com/post-m4-1",
                "pub_date": "2026-05-04T10:00:00+00:00",
            },
            {
                "post_id": "m5",
                "sku_key": "dmit:lax-eb-wee",
                "sku_label": "DMIT LAX.EB.WEE",
                "direction": "sell",
                "net_premium_cny": 100.0,
                "ask_price_cny": 380.0,
                "title": "【出】DMIT LAX.EB.WEE 溢价100出",
                "creator": "normal_u",
                "link": "https://www.nodeseek.com/post-m5-1",
                "pub_date": "2026-05-04T11:00:00+00:00",
            },
        ],
        is_demo=False,
        db_path=db_path,
    )
    assert res["sent"] == 1
    assert len(sent_payloads) == 1
    assert sent_payloads[0]["alert_key"] == "sub:sub_disc:post:m4"
    assert sent_payloads[0]["detail"]["discount_cny"] == 40.0


def test_real_httpx_client_mock_transport_streaming_and_pinning(tmp_path, monkeypatch):
    """P1-1: 使用真实 httpx.Client + httpx.MockTransport 验证流式发送不抛 TypeError、16KB 截断、禁代理/重定向与 IP/SNI 绑定。"""
    db_path = tmp_path / "notify_real_httpx.db"
    init_db(db_path)
    monkeypatch.delenv("NOTIFY_ALLOW_PRIVATE_URLS", raising=False)
    _mock_dns(monkeypatch, ["93.184.216.34"])

    real_client_cls = httpx.Client
    client_inits: list[dict] = []
    seen_requests: list[httpx.Request] = []
    mode = {"resp": "ok"}

    def transport_handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if mode["resp"] == "redirect":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/steal"})
        if mode["resp"] == "oversized":
            return httpx.Response(200, content=b"{" + b" " * 40000 + b"}")
        return httpx.Response(200, json={"ok": True})

    def wrapped_client(*args, **kwargs):
        client_inits.append(dict(kwargs))
        return real_client_cls(*args, transport=httpx.MockTransport(transport_handler), **kwargs)

    monkeypatch.setattr(notifier.httpx, "Client", wrapped_client)

    # 1. 草稿测试走真实 httpx.Client + Response.close()
    res_test = notifier.test_notify_channel(
        "webhook",
        {"url": "https://hooks.example.com:8443/v1/hook?token=abc", "bearer_token": "tok-real"},
        db_path=db_path,
    )
    assert res_test["ok"] is True
    assert client_inits[-1]["trust_env"] is False
    assert client_inits[-1]["follow_redirects"] is False
    assert client_inits[-1]["verify"] is True
    req0 = seen_requests[-1]
    assert str(req0.url) == "https://93.184.216.34:8443/v1/hook?token=abc"
    assert req0.headers["host"] == "hooks.example.com:8443"
    assert req0.headers["authorization"] == "Bearer tok-real"
    assert req0.extensions["sni_hostname"] == "hooks.example.com"

    # 2. 生产分发同样走真实 httpx.Client
    save_notify_settings(
        {
            "enabled": True,
            "channels": {
                "webhook": {"enabled": True, "url": "https://hooks.example.com/prod"},
            },
        },
        db_path=db_path,
    )
    res_disp = dispatch_notifications(
        [
            {
                "alert_key": "bargain_drop:0:real_httpx_1",
                "alert_type": "bargain_drop",
                "severity": "medium",
                "title": "real httpx",
                "summary": "summary",
                "detail": {},
            }
        ],
        is_demo=False,
        db_path=db_path,
    )
    assert res_disp["sent"] == 1
    assert str(seen_requests[-1].url) == "https://93.184.216.34/prod"
    assert seen_requests[-1].extensions["sni_hostname"] == "hooks.example.com"

    # 3. 302 重定向严格拦截
    mode["resp"] = "redirect"
    res_redir = notifier.test_notify_channel("webhook", {"url": "https://hooks.example.com/r"}, db_path=db_path)
    assert res_redir["ok"] is False
    assert "重定向" in res_redir["message"]

    # 4. 超大流式响应被截断在 16KB 且正常关闭连接（不抛异常、不 OOM）
    mode["resp"] = "oversized"
    status_code, body, _lat = notifier._post_notify_json(
        "https://hooks.example.com/big",
        {"hello": "world"},
        allow_private=False,
    )
    assert status_code == 200
    assert len(body) == notifier.MAX_NOTIFY_RESPONSE_BYTES


def test_db_write_error_hides_credentials_in_response_and_logs(tmp_path, monkeypatch, caplog):
    """P1-2: 数据库写 app_settings 失败时，hide_parameters=True 且 HTTP 503 与日志均不泄露任何凭据。"""
    from fastapi.testclient import TestClient
    from sqlalchemy.exc import OperationalError
    from app.db import dispose_all_engines, get_engine
    from app.main import app

    db_path = tmp_path / "notify_db_err.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", "0")
    monkeypatch.setenv("ADMIN_TOKEN", "")
    dispose_all_engines()
    init_db(db_path)

    # Engine 统一开启 hide_parameters=True
    assert get_engine(db_path).hide_parameters is True

    secrets_vals = [
        "123456:DB_ERR_TG_SECRET",
        "DB_ERR_BARK_KEY",
        "DB_ERR_FEISHU_HOOK_TOK",
        "DB_ERR_FEISHU_SIGN",
        "DB_ERR_WH_QUERY_TOK",
        "DB_ERR_WH_BEARER_TOK",
    ]

    def boom_write_conn(*_args, **_kwargs):
        raise OperationalError(
            "INSERT INTO app_settings VALUES (:v)",
            {"v": " ".join(secrets_vals)},
            Exception("disk I/O error"),
        )

    monkeypatch.setattr(admin_store, "get_write_conn", boom_write_conn)

    with TestClient(app) as client, caplog.at_level(logging.DEBUG):
        resp = client.put(
            "/api/admin/settings/notify",
            json={
                "enabled": True,
                "channels": {
                    "telegram": {
                        "enabled": True,
                        "api_base": "https://api.telegram.org",
                        "chat_id": "100",
                        "bot_token": "123456:DB_ERR_TG_SECRET",
                    },
                    "bark": {
                        "enabled": True,
                        "server_url": "https://api.day.app",
                        "device_key": "DB_ERR_BARK_KEY",
                    },
                    "feishu": {
                        "enabled": True,
                        "webhook_url": "https://open.feishu.cn/open-apis/bot/v2/hook/DB_ERR_FEISHU_HOOK_TOK",
                        "secret": "DB_ERR_FEISHU_SIGN",
                    },
                    "webhook": {
                        "enabled": True,
                        "url": "https://hooks.example.com/hook?token=DB_ERR_WH_QUERY_TOK",
                        "bearer_token": "DB_ERR_WH_BEARER_TOK",
                    },
                },
            },
        )

    assert resp.status_code == 503
    assert resp.json()["detail"] == "保存推送配置失败，请检查数据库连接后重试"
    surface = resp.text + "\n" + caplog.text
    for sec in secrets_vals:
        assert sec not in surface


def test_stale_pending_reclaim_cas_generation_and_shared_round_budget(tmp_path, monkeypatch):
    """P1-3: 验证过期 pending 独立回收、旧代次 failed 不覆盖新代次 pending、以及新增与重试共享 max_per_round 预算。"""
    db_path = tmp_path / "notify_cas_budget.db"
    init_db(db_path)
    _mock_dns(monkeypatch, ["93.184.216.34"])

    save_notify_settings(
        {
            "enabled": True,
            "channels": {
                "webhook": {"enabled": True, "url": "https://hooks.example.com/cas"},
            },
            "rules": {
                "alert_types": ["bargain_drop", "price_spike", "flip_loop", "high_freq_trader"],
                "min_severity": "info",
                "max_per_round": 2,
                "quiet_hours_enabled": False,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "custom_subscriptions": [],
            },
        },
        db_path=db_path,
    )

    t0 = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    stale_ts = (t0 - timedelta(seconds=360)).isoformat()

    # 1. 预置一条超期 6 分钟的 pending 记录 + 一条已被新代次(attempt=2)接管的 pending 记录
    with get_conn(db_path) as conn:
        conn.execute(
            alert_deliveries.insert(),
            [
                {
                    "alert_key": "bargain_drop:0:stale_p1",
                    "channel_id": "webhook",
                    "channel_type": "webhook",
                    "status": "pending",
                    "error_message": None,
                    "attempt_count": 1,
                    "next_retry_at": None,
                    "payload_json": json.dumps(
                        {
                            "event": "alert",
                            "alert_key": "bargain_drop:0:stale_p1",
                            "alert_type": "bargain_drop",
                            "severity": "medium",
                            "title": "过期 pending",
                            "summary": "应被回收重发",
                            "link": "",
                            "detail": {},
                        },
                        ensure_ascii=False,
                    ),
                    "created_at": stale_ts,
                    "updated_at": stale_ts,
                },
                {
                    "alert_key": "bargain_drop:0:cas_p2",
                    "channel_id": "webhook",
                    "channel_type": "webhook",
                    "status": "pending",
                    "error_message": None,
                    "attempt_count": 2,
                    "next_retry_at": None,
                    "payload_json": None,
                    "created_at": t0.isoformat(),
                    "updated_at": t0.isoformat(),
                },
            ],
        )

    # 2. 旧代次 (attempt_count=1) 回写 failed 绝不能覆盖新代次 (attempt_count=2) 的 pending
    _finalize_deliveries(
        "webhook",
        [
            {
                "alert_key": "bargain_drop:0:cas_p2",
                "status": "failed",
                "error_message": "stale attempt 1 failed",
                "attempt_count": 1,
            }
        ],
        now_dt=t0,
        db_path=db_path,
    )
    with get_conn(db_path) as conn:
        cas_row = conn.execute(
            select(alert_deliveries).where(alert_deliveries.c.alert_key == "bargain_drop:0:cas_p2")
        ).mappings().first()
        assert cas_row["status"] == "pending"
        assert cas_row["attempt_count"] == 2
        assert cas_row["error_message"] is None

    # 3. 过期 pending 记录被 retry_due_notifications 独立回收并发送成功
    sent_keys: list[str] = []
    _mock_httpx_post(
        monkeypatch,
        lambda **kw: (sent_keys.append(str(kw["payload"].get("alert_key"))) or 200, b'{"ok":true}'),
    )
    r_reclaim = retry_due_notifications(db_path=db_path, now_dt=t0)
    assert r_reclaim["retried"] == 1
    assert r_reclaim["sent"] == 1
    assert sent_keys == ["bargain_drop:0:stale_p1"]

    with get_conn(db_path) as conn:
        reclaimed_row = conn.execute(
            select(alert_deliveries).where(alert_deliveries.c.alert_key == "bargain_drop:0:stale_p1")
        ).mappings().first()
        assert reclaimed_row["status"] == "sent"
        assert reclaimed_row["attempt_count"] == 2

    # 4. 新增分发与到期重试共享单通道 max_per_round=2 预算（绝不超发）
    due_ts = (t0 - timedelta(seconds=10)).isoformat()
    with get_conn(db_path) as conn:
        conn.execute(
            alert_deliveries.insert(),
            [
                {
                    "alert_key": f"bargain_drop:0:due_f{i}",
                    "channel_id": "webhook",
                    "channel_type": "webhook",
                    "status": "failed",
                    "error_message": "prev err",
                    "attempt_count": 1,
                    "next_retry_at": due_ts,
                    "payload_json": json.dumps(
                        {
                            "event": "alert",
                            "alert_key": f"bargain_drop:0:due_f{i}",
                            "alert_type": "bargain_drop",
                            "severity": "medium",
                            "title": f"待重试 {i}",
                            "summary": "s",
                            "link": "",
                            "detail": {},
                        },
                        ensure_ascii=False,
                    ),
                    "created_at": stale_ts,
                    "updated_at": stale_ts,
                }
                for i in (1, 2)
            ],
        )

    sent_keys.clear()
    # 本轮新增 1 条 -> 消耗 1 预算，剩余 1 预算
    disp_res = dispatch_notifications(
        [
            {
                "alert_key": "bargain_drop:0:new_b1",
                "alert_type": "bargain_drop",
                "severity": "medium",
                "title": "新提醒",
                "summary": "s",
                "detail": {},
            }
        ],
        is_demo=False,
        db_path=db_path,
        now_dt=t0,
    )
    assert disp_res["sent_by_channel"]["webhook"] == 1
    assert disp_res["remaining_budget_by_channel"]["webhook"] == 1

    # 同轮重试使用剩余预算 -> 仅重试 1 条（总发包 1 + 1 = 2 == max_per_round）
    retry_res = retry_due_notifications(
        db_path=db_path,
        now_dt=t0,
        remaining_budget_by_channel=disp_res["remaining_budget_by_channel"],
    )
    assert retry_res["retried"] == 1
    assert retry_res["sent"] == 1
    assert len(sent_keys) == 2


def test_budget_deducted_before_send_not_refunded_on_finalize_db_error(tmp_path, monkeypatch, caplog):
    """P1-1: max_per_round=1 下发包已执行但终态写库抛错时，共享预算仍为 0，同轮重试绝不再发第 2 次。"""
    db_path = tmp_path / "notify_budget_finalize_err.db"
    init_db(db_path)
    _mock_dns(monkeypatch, ["93.184.216.34"])

    save_notify_settings(
        {
            "enabled": True,
            "channels": {"webhook": {"enabled": True, "url": "https://hooks.example.com/budget"}},
            "rules": {
                "alert_types": ["bargain_drop"],
                "min_severity": "info",
                "max_per_round": 1,
                "quiet_hours_enabled": False,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "custom_subscriptions": [],
            },
        },
        db_path=db_path,
    )

    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    due_ts = (t0 - timedelta(seconds=10)).isoformat()
    old_ts = (t0 - timedelta(minutes=10)).isoformat()
    with get_conn(db_path) as conn:
        conn.execute(
            alert_deliveries.insert(),
            {
                "alert_key": "bargain_drop:0:due_existing",
                "channel_id": "webhook",
                "channel_type": "webhook",
                "status": "failed",
                "error_message": "prev err",
                "attempt_count": 1,
                "next_retry_at": due_ts,
                "payload_json": json.dumps(
                    {
                        "event": "alert",
                        "alert_key": "bargain_drop:0:due_existing",
                        "alert_type": "bargain_drop",
                        "severity": "medium",
                        "title": "待重试旧告警",
                        "summary": "s",
                        "link": "",
                        "detail": {},
                    },
                    ensure_ascii=False,
                ),
                "created_at": old_ts,
                "updated_at": old_ts,
            },
        )

    sent_keys: list[str] = []
    _mock_httpx_post(
        monkeypatch,
        lambda **kw: (sent_keys.append(str(kw["payload"].get("alert_key"))) or 200, b'{"ok":true}'),
    )

    def broken_finalize(*args, **kwargs):
        raise RuntimeError("simulated sqlite disk full")

    monkeypatch.setattr(notifier, "_finalize_deliveries", broken_finalize)

    with caplog.at_level(logging.WARNING):
        disp_res = dispatch_notifications(
            [
                {
                    "alert_key": "bargain_drop:0:new_budget_1",
                    "alert_type": "bargain_drop",
                    "severity": "high",
                    "title": "新低价告警",
                    "summary": "s",
                    "detail": {},
                }
            ],
            is_demo=False,
            db_path=db_path,
            now_dt=t0,
        )

    assert disp_res["sent"] == 1
    assert disp_res["sent_by_channel"]["webhook"] == 1
    assert disp_res["remaining_budget_by_channel"]["webhook"] == 0
    assert sent_keys == ["bargain_drop:0:new_budget_1"]
    assert any("推送结果落库失败" in rec.getMessage() for rec in caplog.records)

    # 同轮紧接着执行 retry_due_notifications，预算已为 0，绝不会再发第 2 次 HTTP 请求
    retry_res = retry_due_notifications(
        db_path=db_path,
        now_dt=t0,
        remaining_budget_by_channel=disp_res["remaining_budget_by_channel"],
    )
    assert retry_res["retried"] == 0
    assert retry_res["sent"] == 0
    assert len(sent_keys) == 1


def test_just_in_time_claim_and_exhausted_stale_pending_convergence(tmp_path, monkeypatch):
    """P1-2: 临近发包再逐条认领避免慢批次后半段超时双发 + 耗尽次数的过期 pending 收敛为明确 failed 终态。"""
    db_path = tmp_path / "notify_jit_and_sweep.db"
    init_db(db_path)
    _mock_dns(monkeypatch, ["93.184.216.34"])

    save_notify_settings(
        {
            "enabled": True,
            "channels": {"webhook": {"enabled": True, "url": "https://hooks.example.com/jit"}},
            "rules": {
                "alert_types": ["bargain_drop"],
                "min_severity": "info",
                "max_per_round": 4,
                "quiet_hours_enabled": False,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "custom_subscriptions": [],
            },
        },
        db_path=db_path,
    )

    t0 = datetime(2026, 6, 1, 13, 0, tzinfo=timezone.utc)
    seen_mid_flight_states: dict[str, str | None] = {}
    sent_keys: list[str] = []

    def handler(**kw):
        akey = str(kw["payload"].get("alert_key"))
        sent_keys.append(akey)
        if akey == "bargain_drop:0:jit_1":
            # 在第 1 条 HTTP 发包进行中时检查数据库：第 2 条尚未被提前认领为 pending，
            # 模拟另一并发轮次抢先完成第 2 条并标记 sent 后，原批次轮到第 2 条时不会双发！
            with get_conn(db_path) as conn:
                r1 = conn.execute(
                    select(alert_deliveries.c.status).where(alert_deliveries.c.alert_key == "bargain_drop:0:jit_1")
                ).scalar_one_or_none()
                r2 = conn.execute(
                    select(alert_deliveries.c.status).where(alert_deliveries.c.alert_key == "bargain_drop:0:jit_2")
                ).scalar_one_or_none()
                seen_mid_flight_states["jit_1"] = r1
                seen_mid_flight_states["jit_2"] = r2
                # 并发轮次已发送并提交 jit_2 为 sent
                conn.execute(
                    alert_deliveries.insert(),
                    {
                        "alert_key": "bargain_drop:0:jit_2",
                        "channel_id": "webhook",
                        "channel_type": "webhook",
                        "status": "sent",
                        "error_message": None,
                        "attempt_count": 1,
                        "next_retry_at": None,
                        "payload_json": "{}",
                        "created_at": t0.isoformat(),
                        "updated_at": t0.isoformat(),
                    },
                )
        return 200, b'{"ok":true}'

    _mock_httpx_post(monkeypatch, handler)

    res = dispatch_notifications(
        [
            {
                "alert_key": "bargain_drop:0:jit_1",
                "alert_type": "bargain_drop",
                "severity": "medium",
                "title": "JIT 1",
                "summary": "s1",
                "detail": {},
            },
            {
                "alert_key": "bargain_drop:0:jit_2",
                "alert_type": "bargain_drop",
                "severity": "medium",
                "title": "JIT 2",
                "summary": "s2",
                "detail": {},
            },
            {
                "alert_key": "bargain_drop:0:jit_3",
                "alert_type": "bargain_drop",
                "severity": "medium",
                "title": "JIT 3",
                "summary": "s3",
                "detail": {},
            },
        ],
        is_demo=False,
        db_path=db_path,
        now_dt=t0,
    )

    assert seen_mid_flight_states["jit_1"] == "pending"
    assert seen_mid_flight_states["jit_2"] is None  # 未被提前认领！
    assert sent_keys == ["bargain_drop:0:jit_1", "bargain_drop:0:jit_3"]  # jit_2 已被并发置 sent，跳过不双发
    assert res["sent"] == 2
    assert res["deduped"] == 1

    # 2. 末次尝试（attempt_count == MAX_TOTAL_ATTEMPTS）滞留在过期 pending -> retry_due_notifications 自动收敛为 failed 终态
    stale_ts = (t0 - timedelta(seconds=360)).isoformat()
    fresh_ts = (t0 - timedelta(seconds=30)).isoformat()
    with get_conn(db_path) as conn:
        conn.execute(
            alert_deliveries.insert(),
            [
                {
                    "alert_key": "bargain_drop:0:exhausted_stale",
                    "channel_id": "webhook",
                    "channel_type": "webhook",
                    "status": "pending",
                    "error_message": None,
                    "attempt_count": notifier.MAX_TOTAL_ATTEMPTS,
                    "next_retry_at": None,
                    "payload_json": json.dumps({"alert_key": "bargain_drop:0:exhausted_stale", "title": "x"}),
                    "created_at": stale_ts,
                    "updated_at": stale_ts,
                },
                {
                    "alert_key": "bargain_drop:0:exhausted_fresh",
                    "channel_id": "webhook",
                    "channel_type": "webhook",
                    "status": "pending",
                    "error_message": None,
                    "attempt_count": notifier.MAX_TOTAL_ATTEMPTS,
                    "next_retry_at": None,
                    "payload_json": json.dumps({"alert_key": "bargain_drop:0:exhausted_fresh", "title": "y"}),
                    "created_at": fresh_ts,
                    "updated_at": fresh_ts,
                },
            ],
        )

    sent_keys.clear()
    # 即使本轮出站预算为 0，也应完成耗尽次数的过期 pending 终态收敛且不发任何 HTTP 请求
    r_sweep = retry_due_notifications(
        db_path=db_path,
        now_dt=t0,
        remaining_budget_by_channel={"webhook": 0},
    )
    assert r_sweep["swept_expired_pending"] == 1
    assert r_sweep["retried"] == 0
    assert sent_keys == []

    with get_conn(db_path) as conn:
        row_stale = conn.execute(
            select(alert_deliveries).where(alert_deliveries.c.alert_key == "bargain_drop:0:exhausted_stale")
        ).mappings().first()
        row_fresh = conn.execute(
            select(alert_deliveries).where(alert_deliveries.c.alert_key == "bargain_drop:0:exhausted_fresh")
        ).mappings().first()
        assert row_stale["status"] == "failed"
        assert row_stale["next_retry_at"] is None
        assert row_stale["error_message"] == notifier.EXHAUSTED_PENDING_ERROR_MESSAGE
        # 未过期的末次 pending 仍保持 pending 等待完成
        assert row_fresh["status"] == "pending"

    # 3. 验证 retry_due_notifications 同样采用临近发包前逐条 CAS 认领（第 1 条在途时第 2 条仍为 failed）
    due_ts = (t0 - timedelta(seconds=30)).isoformat()
    with get_conn(db_path) as conn:
        conn.execute(
            alert_deliveries.insert(),
            [
                {
                    "alert_key": f"bargain_drop:0:retry_jit_{i}",
                    "channel_id": "webhook",
                    "channel_type": "webhook",
                    "status": "failed",
                    "error_message": "prev",
                    "attempt_count": 1,
                    "next_retry_at": due_ts,
                    "payload_json": json.dumps(
                        {
                            "event": "alert",
                            "alert_key": f"bargain_drop:0:retry_jit_{i}",
                            "alert_type": "bargain_drop",
                            "severity": "medium",
                            "title": f"Retry JIT {i}",
                            "summary": "s",
                            "link": "",
                            "detail": {},
                        },
                        ensure_ascii=False,
                    ),
                    "created_at": stale_ts,
                    "updated_at": stale_ts,
                }
                for i in (1, 2)
            ],
        )

    retry_mid_states: dict[str, str | None] = {}
    retry_sent: list[str] = []

    def retry_handler(**kw):
        akey = str(kw["payload"].get("alert_key"))
        retry_sent.append(akey)
        if akey == "bargain_drop:0:retry_jit_1":
            with get_conn(db_path) as conn:
                retry_mid_states["r1"] = conn.execute(
                    select(alert_deliveries.c.status).where(
                        alert_deliveries.c.alert_key == "bargain_drop:0:retry_jit_1"
                    )
                ).scalar_one_or_none()
                retry_mid_states["r2"] = conn.execute(
                    select(alert_deliveries.c.status).where(
                        alert_deliveries.c.alert_key == "bargain_drop:0:retry_jit_2"
                    )
                ).scalar_one_or_none()
        return 200, b'{"ok":true}'

    _mock_httpx_post(monkeypatch, retry_handler)
    r_jit = retry_due_notifications(db_path=db_path, now_dt=t0)
    assert r_jit["retried"] == 2
    assert r_jit["sent"] == 2
    assert retry_mid_states["r1"] == "pending"
    assert retry_mid_states["r2"] == "failed"  # 第 1 条发送中时第 2 条尚未提前认领
    assert retry_sent == ["bargain_drop:0:retry_jit_1", "bargain_drop:0:retry_jit_2"]


def test_retry_due_sql_where_pushdown_not_starved_by_future_rows(tmp_path, monkeypatch):
    """建议 5: SQL WHERE 下推到期/超期条件并按到期时间排序，大量较早但未到期记录不会占满 LIMIT 挡住已到期任务。"""
    db_path = tmp_path / "notify_sql_pushdown.db"
    init_db(db_path)
    _mock_dns(monkeypatch, ["93.184.216.34"])

    save_notify_settings(
        {
            "enabled": True,
            "channels": {"webhook": {"enabled": True, "url": "https://hooks.example.com/pushdown"}},
            "rules": {
                "alert_types": ["bargain_drop"],
                "min_severity": "info",
                "max_per_round": 2,
                "quiet_hours_enabled": False,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "custom_subscriptions": [],
            },
        },
        db_path=db_path,
    )

    t0 = datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc)
    future_retry = (t0 + timedelta(hours=1)).isoformat()
    due_retry = (t0 - timedelta(seconds=15)).isoformat()

    rows_to_insert = []
    # 先插入 50 条更早创建但 next_retry_at 在未来 1 小时的 failed 记录
    for i in range(50):
        created = (t0 - timedelta(hours=2) + timedelta(seconds=i)).isoformat()
        rows_to_insert.append(
            {
                "alert_key": f"bargain_drop:0:future_{i}",
                "channel_id": "webhook",
                "channel_type": "webhook",
                "status": "failed",
                "error_message": "err",
                "attempt_count": 1,
                "next_retry_at": future_retry,
                "payload_json": json.dumps(
                    {
                        "event": "alert",
                        "alert_key": f"bargain_drop:0:future_{i}",
                        "alert_type": "bargain_drop",
                        "severity": "medium",
                        "title": f"未来 {i}",
                        "summary": "s",
                        "link": "",
                        "detail": {},
                    },
                    ensure_ascii=False,
                ),
                "created_at": created,
                "updated_at": created,
            }
        )
    # 再插入 1 条较晚创建但已经到期的 failed 记录
    rows_to_insert.append(
        {
            "alert_key": "bargain_drop:0:due_late_created",
            "channel_id": "webhook",
            "channel_type": "webhook",
            "status": "failed",
            "error_message": "err",
            "attempt_count": 1,
            "next_retry_at": due_retry,
            "payload_json": json.dumps(
                {
                    "event": "alert",
                    "alert_key": "bargain_drop:0:due_late_created",
                    "alert_type": "bargain_drop",
                    "severity": "medium",
                    "title": "已到期记录",
                    "summary": "s",
                    "link": "",
                    "detail": {},
                },
                ensure_ascii=False,
            ),
            "created_at": (t0 - timedelta(minutes=1)).isoformat(),
            "updated_at": (t0 - timedelta(minutes=1)).isoformat(),
        }
    )

    with get_conn(db_path) as conn:
        conn.execute(alert_deliveries.insert(), rows_to_insert)

    sent_keys: list[str] = []
    _mock_httpx_post(
        monkeypatch,
        lambda **kw: (sent_keys.append(str(kw["payload"].get("alert_key"))) or 200, b'{"ok":true}'),
    )

    res = retry_due_notifications(db_path=db_path, now_dt=t0)
    assert res["retried"] == 1
    assert res["sent"] == 1
    assert sent_keys == ["bargain_drop:0:due_late_created"]


def test_closed_trade_posts_skip_custom_subscription_push(tmp_path, monkeypatch):
    """B-2: trade_status == 'closed' 帖在 collector 采集侧与 notifier 订阅侧双层拦截，绝不推送。"""
    db_path = tmp_path / "notify_closed_skip.db"
    init_db(db_path)
    _mock_dns(monkeypatch, ["93.184.216.34"])

    save_notify_settings(
        {
            "enabled": True,
            "channels": {
                "webhook": {"enabled": True, "url": "https://hooks.example.com/sub-closed"},
            },
            "rules": {
                "alert_types": [],
                "min_severity": "info",
                "max_per_round": 10,
                "quiet_hours_enabled": False,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "custom_subscriptions": [
                    {
                        "id": "sub_wee_all",
                        "name": "WEE 低价订阅",
                        "enabled": True,
                        "sku_key": "dmit:lax-eb-wee",
                        "direction": "sell",
                        "max_net_premium_cny": 150,
                        "min_discount_below_median_cny": None,
                    }
                ],
            },
        },
        db_path=db_path,
    )

    sent_payloads: list[dict] = []
    _mock_httpx_post(monkeypatch, lambda **kw: (sent_payloads.append(kw["payload"]) or 200, b'{"ok":true}'))

    # 1. 直调 dispatch_notifications：closed 帖被跳过，active 帖正常推送
    res = dispatch_notifications(
        [],
        [
            {
                "post_id": "closed_tr_1",
                "sku_key": "dmit:lax-eb-wee",
                "sku_label": "DMIT LAX.EB.WEE",
                "direction": "sell",
                "trade_status": "closed",
                "net_premium_cny": 50.0,
                "ask_price_cny": 300.0,
                "title": "【已出】DMIT LAX.EB.WEE 溢价50",
                "creator": "seller_c",
                "link": "https://www.nodeseek.com/post-closed_tr_1-1",
                "pub_date": "2026-06-05T10:00:00+00:00",
            },
            {
                "post_id": "active_tr_2",
                "sku_key": "dmit:lax-eb-wee",
                "sku_label": "DMIT LAX.EB.WEE",
                "direction": "sell",
                "trade_status": "active",
                "net_premium_cny": 80.0,
                "ask_price_cny": 330.0,
                "title": "【出】DMIT LAX.EB.WEE 溢价80出",
                "creator": "seller_a",
                "link": "https://www.nodeseek.com/post-active_tr_2-1",
                "pub_date": "2026-06-05T10:05:00+00:00",
            },
        ],
        is_demo=False,
        db_path=db_path,
    )
    assert res["sent"] == 1
    assert len(sent_payloads) == 1
    assert sent_payloads[0]["alert_key"] == "sub:sub_wee_all:post:active_tr_2"

    # 2. collector.upsert_posts_and_analyze 收集 collect_new_trades 时也不收集 closed 帖
    collected: list[dict] = []
    with get_conn(db_path) as conn:
        collector.upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "col_closed",
                    "creator": "sc",
                    "category": "trade",
                    "pub_date": "2026-06-06T10:00:00+00:00",
                    "title": "【已出】DMIT LAX.EB.WEE 溢价60",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-col_closed-1",
                },
                {
                    "post_id": "col_active",
                    "creator": "sa",
                    "category": "trade",
                    "pub_date": "2026-06-06T10:05:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 溢价90出",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-col_active-1",
                },
            ],
            is_demo=0,
            allow_llm=False,
            collect_new_trades=collected,
        )
    assert [t["post_id"] for t in collected] == ["col_active"]
    assert collected[0]["trade_status"] == "active"


def test_retry_due_notifications_cancels_closed_post_without_consuming_budget(tmp_path, monkeypatch):
    from app.notifier import CLOSED_POST_CANCEL_ERROR_MESSAGE

    db_path = tmp_path / "retry_cancel_closed.db"
    init_db(db_path)
    _mock_dns(monkeypatch, ["93.184.216.34"])

    def _save_budget(max_per_round: int):
        save_notify_settings(
            {
                "enabled": True,
                "channels": {
                    "webhook": {
                        "enabled": True,
                        "url": "https://hooks.example.com/cancel-closed",
                    }
                },
                "rules": {
                    "alert_types": ["bargain_drop"],
                    "min_severity": "info",
                    "max_per_round": max_per_round,
                    "quiet_hours_enabled": False,
                    "quiet_hours_start": "23:00",
                    "quiet_hours_end": "08:00",
                    "custom_subscriptions": [
                        {
                            "id": "sub_cancel_test",
                            "name": "DMIT 低价监控",
                            "enabled": True,
                            "sku_key": "dmit:lax-eb-wee",
                            "direction": "sell",
                            "max_net_premium_cny": 100.0,
                            "min_discount_below_median_cny": None,
                        }
                    ],
                },
            },
            db_path=db_path,
        )

    _save_budget(10)

    # 先写入 3 条活跃基线卖帖 + 2 条待重试活跃低价帖（p_to_close 与 p_keep_active）
    t0 = datetime(2026, 6, 10, 10, 0, tzinfo=timezone.utc)
    base_posts = [
        {
            "post_id": f"base_{i}",
            "creator": f"seller_{i}",
            "category": "trade",
            "pub_date": (t0 - timedelta(days=3 - i)).isoformat(),
            "title": f"【出】DMIT LAX.EB.WEE 溢价{130 + i * 10}出",
            "description": "",
            "link": f"https://www.nodeseek.com/post-base_{i}-1",
        }
        for i in range(3)
    ]
    with get_conn(db_path) as conn:
        collector.upsert_posts_and_analyze(conn, base_posts, is_demo=0, allow_llm=False)

    new_alerts: list[dict] = []
    new_trades: list[dict] = []
    with get_conn(db_path) as conn:
        collector.upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "p_to_close",
                    "creator": "s_close",
                    "category": "trade",
                    "pub_date": (t0 + timedelta(minutes=1)).isoformat(),
                    "title": "【出】DMIT LAX.EB.WEE 溢价40出 急出",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-p_to_close-1",
                },
                {
                    "post_id": "p_keep_active",
                    "creator": "s_active",
                    "category": "trade",
                    "pub_date": (t0 + timedelta(minutes=2)).isoformat(),
                    "title": "【出】DMIT LAX.EB.WEE 溢价50出 急出",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-p_keep_active-1",
                },
            ],
            is_demo=0,
            allow_llm=False,
            collect_new_alerts=new_alerts,
            collect_new_trades=new_trades,
        )

    # 先对两条分别单独派发且返回 500，让两条的自定义订阅/价格预警都进入重试队列
    fail_mode = {"fail": True}
    sent_payloads: list[dict] = []

    def handler(**kw):
        sent_payloads.append(kw["payload"])
        if fail_mode["fail"]:
            return 500, b"temporary failure"
        return 200, b'{"ok":true}'

    _mock_httpx_post(monkeypatch, handler)

    p_close_alerts = [a for a in new_alerts if a.get("post_id") == "p_to_close"]
    p_close_trades = [t for t in new_trades if t.get("post_id") == "p_to_close"]
    assert p_close_alerts and p_close_trades
    dispatch_notifications(p_close_alerts, p_close_trades, is_demo=False, db_path=db_path, now_dt=t0 + timedelta(minutes=3))

    p_active_trades = [t for t in new_trades if t.get("post_id") == "p_keep_active"]
    dispatch_notifications([], p_active_trades, is_demo=False, db_path=db_path, now_dt=t0 + timedelta(minutes=4))

    # 帖子 p_to_close 在退避到期前变更为已出完结
    with get_conn(db_path) as conn:
        collector.upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "p_to_close",
                    "creator": "s_close",
                    "category": "trade",
                    "pub_date": (t0 + timedelta(minutes=1)).isoformat(),
                    "title": "【已出】DMIT LAX.EB.WEE 溢价40",
                    "description": "已出封帖",
                    "link": "https://www.nodeseek.com/post-p_to_close-1",
                }
            ],
            is_demo=0,
            allow_llm=False,
        )

    # 调回 max_per_round=1，恢复通道正常，触发到期重试
    _save_budget(1)
    sent_payloads.clear()
    fail_mode["fail"] = False

    retry_res = retry_due_notifications(db_path=db_path, now_dt=t0 + timedelta(minutes=15))
    # p_to_close 的 bargain_drop 与 sub 两条均被自动取消，0 发包且不消耗通道 1 条预算；
    # p_keep_active 成功使用唯一 1 条通道预算完成补发
    assert retry_res["cancelled"] == 2
    assert retry_res["sent"] == 1
    assert len(sent_payloads) == 1
    assert sent_payloads[0]["alert_key"] == "sub:sub_cancel_test:post:p_keep_active"

    with get_conn(db_path) as conn:
        rows = conn.execute(select(alert_deliveries)).mappings().all()
        by_key = {str(r["alert_key"]): dict(r) for r in rows}
        for closed_key in ("bargain_drop:0:p_to_close", "sub:sub_cancel_test:post:p_to_close"):
            row = by_key[closed_key]
            assert row["status"] == "failed"
            assert row["next_retry_at"] is None
            assert row["error_message"] == CLOSED_POST_CANCEL_ERROR_MESSAGE
        assert by_key["sub:sub_cancel_test:post:p_keep_active"]["status"] == "sent"


def test_concurrent_retry_and_post_closed_cancel_prevents_reclaim_with_barrier(tmp_path, monkeypatch):
    from app.notifier import (
        CLOSED_POST_CANCEL_ERROR_MESSAGE,
        MAX_TOTAL_ATTEMPTS,
        _recheck_and_claim_or_cancel_retry_row,
    )

    db_path = tmp_path / "retry_concurrent_cancel.db"
    init_db(db_path)
    _mock_dns(monkeypatch, ["93.184.216.34"])

    save_notify_settings(
        {
            "enabled": True,
            "channels": {
                "webhook": {"enabled": True, "url": "https://hooks.example.com/concurrent-cancel"},
            },
            "rules": {
                "alert_types": ["bargain_drop"],
                "min_severity": "info",
                "max_per_round": 10,
                "quiet_hours_enabled": False,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "custom_subscriptions": [
                    {
                        "id": "sub_conc",
                        "name": "并发取消测试订阅",
                        "enabled": True,
                        "sku_key": "dmit:lax-eb-wee",
                        "direction": "sell",
                        "max_net_premium_cny": 100.0,
                        "min_discount_below_median_cny": None,
                    }
                ],
            },
        },
        db_path=db_path,
    )

    t0 = datetime(2026, 6, 10, 10, 0, tzinfo=timezone.utc)
    new_trades: list[dict] = []
    with get_conn(db_path) as conn:
        collector.upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "conc_p1",
                    "creator": "s_conc",
                    "category": "trade",
                    "pub_date": t0.isoformat(),
                    "title": "【出】DMIT LAX.EB.WEE 溢价50出",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-conc_p1-1",
                }
            ],
            is_demo=0,
            allow_llm=False,
            collect_new_trades=new_trades,
        )

    sent_payloads: list[dict] = []
    fail_flag = {"fail": True}

    def fake_handler(**kw):
        sent_payloads.append(kw["payload"])
        if fail_flag["fail"]:
            return 500, b"boom"
        return 200, b'{"ok":true}'

    _mock_httpx_post(monkeypatch, fake_handler)

    # 首轮发包失败进入重试队列（attempt_count=1, status='failed', next_retry_at=due）
    dispatch_notifications([], new_trades, is_demo=False, db_path=db_path, now_dt=t0 + timedelta(minutes=1))
    with get_conn(db_path) as conn:
        row_before = conn.execute(select(alert_deliveries)).mappings().one()
        orig_row_id = int(row_before["id"])
        orig_next_retry = row_before["next_retry_at"]
        orig_item = json.loads(str(row_before["payload_json"]))
        assert row_before["status"] == "failed"
        assert int(row_before["attempt_count"]) == 1
        assert orig_next_retry is not None

    # 恢复通道正常；两线程并发进入 retry_due_notifications，均先读出同一条 failed 候选行，
    # 在进入短事务复核/认领前用 Barrier(2) 精确同步，并在同步点将帖子置为已出完结，验证绝无二次认领或发包
    sent_payloads.clear()
    fail_flag["fail"] = False

    barrier = threading.Barrier(2, timeout=5.0)
    post_closed_done = threading.Event()
    orig_recheck = notifier._recheck_and_claim_or_cancel_retry_row

    def synced_recheck(*args, **kwargs):
        idx = barrier.wait()
        if idx == 0:
            with get_conn(db_path) as c2:
                collector.upsert_posts_and_analyze(
                    c2,
                    [
                        {
                            "post_id": "conc_p1",
                            "creator": "s_conc",
                            "category": "trade",
                            "pub_date": t0.isoformat(),
                            "title": "【已出】DMIT LAX.EB.WEE 溢价50",
                            "description": "已出封帖",
                            "link": "https://www.nodeseek.com/post-conc_p1-1",
                        }
                    ],
                    is_demo=0,
                    allow_llm=False,
                )
            post_closed_done.set()
        else:
            assert post_closed_done.wait(timeout=5.0)
        return orig_recheck(*args, **kwargs)

    monkeypatch.setattr(notifier, "_recheck_and_claim_or_cancel_retry_row", synced_recheck)

    results: list[dict] = []
    errors: list[Exception] = []

    def worker():
        try:
            results.append(retry_due_notifications(db_path=db_path, now_dt=t0 + timedelta(minutes=10)))
        except Exception as exc:
            errors.append(exc)

    th1 = threading.Thread(target=worker)
    th2 = threading.Thread(target=worker)
    th1.start()
    th2.start()
    th1.join(timeout=10.0)
    th2.join(timeout=10.0)

    assert not errors
    assert len(results) == 2
    assert len(sent_payloads) == 0
    assert sum(int(r.get("sent", 0)) for r in results) == 0
    assert sum(int(r.get("retried", 0)) for r in results) == 0
    assert sum(int(r.get("cancelled", 0)) for r in results) == 1

    with get_conn(db_path) as conn:
        row_after = conn.execute(select(alert_deliveries)).mappings().one()
        assert row_after["status"] == "failed"
        assert row_after["next_retry_at"] is None
        assert int(row_after["attempt_count"]) == MAX_TOTAL_ATTEMPTS
        assert row_after["error_message"] == CLOSED_POST_CANCEL_ERROR_MESSAGE

    # 即使有晚到旧线程拿旧快照尝试重新认领，也绝不会成功
    action, claimed = _recheck_and_claim_or_cancel_retry_row(
        "webhook",
        orig_row_id,
        "failed",
        1,
        orig_next_retry,
        orig_item,
        now_dt=t0 + timedelta(minutes=11),
        db_path=db_path,
    )
    assert action == "skipped" and claimed is None


def test_retry_recheck_holds_analytics_and_notify_locks_and_serializes_with_collector(tmp_path, monkeypatch):
    from app.db import ADVISORY_LOCK_ANALYTICS_REAL, ADVISORY_LOCK_NOTIFY, get_write_conn
    from app.notifier import CLOSED_POST_CANCEL_ERROR_MESSAGE

    db_path = tmp_path / "retry_cross_lock_domain.db"
    init_db(db_path)
    _mock_dns(monkeypatch, ["93.184.216.34"])

    save_notify_settings(
        {
            "enabled": True,
            "channels": {
                "webhook": {"enabled": True, "url": "https://hooks.example.com/cross-lock"},
            },
            "rules": {
                "alert_types": ["bargain_drop"],
                "min_severity": "info",
                "max_per_round": 10,
                "quiet_hours_enabled": False,
                "quiet_hours_start": "23:00",
                "quiet_hours_end": "08:00",
                "custom_subscriptions": [
                    {
                        "id": "sub_xlock",
                        "name": "跨锁域测试订阅",
                        "enabled": True,
                        "sku_key": "dmit:lax-eb-wee",
                        "direction": "sell",
                        "max_net_premium_cny": 100.0,
                        "min_discount_below_median_cny": None,
                    }
                ],
            },
        },
        db_path=db_path,
    )

    t0 = datetime(2026, 6, 10, 10, 0, tzinfo=timezone.utc)
    new_trades: list[dict] = []
    with get_conn(db_path) as conn:
        collector.upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "xlock_p1",
                    "creator": "s_xl",
                    "category": "trade",
                    "pub_date": t0.isoformat(),
                    "title": "【出】DMIT LAX.EB.WEE 溢价50出",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-xlock_p1-1",
                }
            ],
            is_demo=0,
            allow_llm=False,
            collect_new_trades=new_trades,
        )

    sent_payloads: list[dict] = []
    fail_flag = {"fail": True}

    def handler(**kw):
        sent_payloads.append(kw["payload"])
        if fail_flag["fail"]:
            return 500, b"boom"
        return 200, b'{"ok":true}'

    _mock_httpx_post(monkeypatch, handler)
    dispatch_notifications([], new_trades, is_demo=False, db_path=db_path, now_dt=t0 + timedelta(minutes=1))

    # 观测 notifier.get_write_conn 收到的锁组合，验证复核认领事务显式按升序持有 ANALYTICS_REAL + NOTIFY 两把锁
    observed_lock_sets: list[tuple[int, ...]] = []
    orig_get_write_conn = notifier.get_write_conn

    def spy_get_write_conn(*args, **kwargs):
        lid = kwargs.get("lock_id", ADVISORY_LOCK_ANALYTICS_REAL)
        extra = kwargs.get("extra_lock_ids", ())
        observed_lock_sets.append(tuple(sorted({int(lid), *(int(x) for x in extra)})))
        return orig_get_write_conn(*args, **kwargs)

    monkeypatch.setattr(notifier, "get_write_conn", spy_get_write_conn)

    # 线程 1 先持 ADVISORY_LOCK_ANALYTICS_REAL 模拟采集写事务将帖子改为【已出】并短暂停顿；
    # 线程 2 在此期间并发触发 retry_due_notifications，必须阻塞至采集提交后才读到最新 closed 状态并取消，0 发包
    sent_payloads.clear()
    fail_flag["fail"] = False
    tx_entered = threading.Event()
    events: list[str] = []
    retry_out: list[dict] = []

    def collector_close_worker():
        with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_ANALYTICS_REAL) as wconn:
            events.append("collector_locked")
            tx_entered.set()
            time.sleep(0.15)
            collector.upsert_posts_and_analyze(
                wconn,
                [
                    {
                        "post_id": "xlock_p1",
                        "creator": "s_xl",
                        "category": "trade",
                        "pub_date": t0.isoformat(),
                        "title": "【已出】DMIT LAX.EB.WEE 溢价50",
                        "description": "已出封帖",
                        "link": "https://www.nodeseek.com/post-xlock_p1-1",
                    }
                ],
                is_demo=0,
                allow_llm=False,
            )
            events.append("collector_committing")

    def retry_worker():
        assert tx_entered.wait(timeout=5.0)
        res = retry_due_notifications(db_path=db_path, now_dt=t0 + timedelta(minutes=10))
        events.append("retry_done")
        retry_out.append(res)

    t1 = threading.Thread(target=collector_close_worker)
    t2 = threading.Thread(target=retry_worker)
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert len(retry_out) == 1
    assert retry_out[0]["cancelled"] == 1
    assert retry_out[0]["sent"] == 0
    assert len(sent_payloads) == 0
    assert (ADVISORY_LOCK_ANALYTICS_REAL, ADVISORY_LOCK_NOTIFY) in observed_lock_sets
    assert events.index("collector_committing") < events.index("retry_done")

    with get_conn(db_path) as conn:
        row_after = conn.execute(select(alert_deliveries)).mappings().one()
        assert row_after["status"] == "failed"
        assert row_after["next_retry_at"] is None
        assert row_after["error_message"] == CLOSED_POST_CANCEL_ERROR_MESSAGE


def test_post_notify_json_enforces_streaming_total_deadline(monkeypatch):
    """路线 A 边缘清零：慢速分块滴答流超过总 deadline 必须及时中止并关闭响应，不得拖垮 300s 租约。"""
    _mock_dns(monkeypatch, ["93.184.216.34"])

    closed_flag = {"closed": False}

    class SlowTrickleStream(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(30):
                time.sleep(0.03)
                yield b"x"

        def close(self) -> None:
            closed_flag["closed"] = True

    def transport_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=SlowTrickleStream(), request=req)

    real_client = httpx.Client

    def patched_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(transport_handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(notifier.httpx, "Client", patched_client)

    with pytest.raises(notifier.NotifyOutboundError) as exc_info:
        notifier._post_notify_json(
            "https://hooks.example.com/slow-stream",
            {"hello": "world"},
            allow_private=False,
            timeout_seconds=5.0,
            total_timeout_seconds=0.10,
        )
    assert exc_info.value.code == "timeout"
    assert closed_flag["closed"] is True


def test_post_notify_json_rejects_late_empty_204_and_tightens_timeout_from_entry(monkeypatch):
    """P1-1: 全链路总预算（覆盖 DNS/建连/响应头/读流）超预算准时返回超时并关闭晚到响应不泄漏句柄。"""
    _mock_dns(monkeypatch, ["93.184.216.34"])

    seen_timeouts: list[httpx.Timeout] = []
    closed_event = threading.Event()

    class EmptyTrackedStream(httpx.SyncByteStream):
        def __iter__(self):
            return iter(())

        def close(self) -> None:
            closed_event.set()

    def late_204_handler(req: httpx.Request) -> httpx.Response:
        time.sleep(0.18)
        return httpx.Response(204, stream=EmptyTrackedStream(), request=req)

    real_client = httpx.Client

    def patched_client(*args, **kwargs):
        if "timeout" in kwargs and isinstance(kwargs["timeout"], httpx.Timeout):
            seen_timeouts.append(kwargs["timeout"])
        kwargs["transport"] = httpx.MockTransport(late_204_handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(notifier.httpx, "Client", patched_client)

    t_start = time.monotonic()
    with pytest.raises(notifier.NotifyOutboundError) as exc_info:
        notifier._post_notify_json(
            "https://hooks.example.com/late-204",
            {"hello": "world"},
            allow_private=False,
            timeout_seconds=5.0,
            total_timeout_seconds=0.05,
        )
    elapsed_204 = time.monotonic() - t_start
    assert exc_info.value.code == "timeout"
    # 调用方必须按 50ms 预算准时返回（显著小于 180ms 响应阻塞时长）
    assert elapsed_204 < 0.13
    # 后台晚到响应到达后必须被安全关闭，绝不泄漏句柄
    assert closed_event.wait(timeout=1.0) is True
    assert len(seen_timeouts) == 1
    assert seen_timeouts[0].read is not None and seen_timeouts[0].read <= 0.06
    assert seen_timeouts[0].connect is not None and seen_timeouts[0].connect <= 0.06

    # 慢 DNS（200ms 阻塞）遇 50ms 总预算：必须准时超时返回（< 120ms）且绝不发起任何 HTTP 请求
    http_calls = {"n": 0}

    def slow_dns(*_args, **_kwargs):
        time.sleep(0.20)
        return ["93.184.216.34"]

    def count_handler(req: httpx.Request) -> httpx.Response:
        http_calls["n"] += 1
        return httpx.Response(200, json={"ok": True}, request=req)

    monkeypatch.setattr(notifier, "resolve_and_verify_notify_host", slow_dns)
    monkeypatch.setattr(
        notifier.httpx,
        "Client",
        lambda *args, **kwargs: real_client(*args, **{**kwargs, "transport": httpx.MockTransport(count_handler)}),
    )
    t_dns = time.monotonic()
    with pytest.raises(notifier.NotifyOutboundError) as dns_exc:
        notifier._post_notify_json(
            "https://hooks.example.com/slow-dns",
            {"hello": "world"},
            allow_private=False,
            timeout_seconds=5.0,
            total_timeout_seconds=0.05,
        )
    elapsed_dns = time.monotonic() - t_dns
    assert dns_exc.value.code == "timeout"
    assert elapsed_dns < 0.12
    assert http_calls["n"] == 0










def test_historical_low_and_same_post_drop(tmp_path):
    from app.db import trade_records

    path = tmp_path / "low.db"
    init_db(path)
    sub = dict(id="low", name="低价", enabled=True, sku_key="test:plan", direction="sell",
               historical_low=True, max_net_premium_cny=90)
    save_notify_settings({"rules": {"custom_subscriptions": [sub]}}, db_path=path)
    rules = get_effective_notify_config(db_path=path)["rules"]["custom_subscriptions"]
    assert rules[0]["historical_low"]
    tr = dict(post_id="post", creator="a", sku_key="test:plan", vendor="Test", direction="sell",
              asset_type="vps", price_mode="premium", pub_date="2026-05-10T00:00:00+00:00",
              net_premium_cny=90)
    with get_conn(path) as conn:
        for i in range(4):
            conn.execute(trade_records.insert().values(
                **{**tr, "creator": f"seller{i}", "post_id": str(i), "pub_date": "2026-05-01T00:00:00+00:00",
                   "net_premium_cny": 1 if i == 3 else 90 + i, "is_demo": int(i == 3)}
            ))
        for price in (120, 90):
            collector.upsert_posts_and_analyze(conn, [{**tr, "title": f"出 {price}", "link": "https://example.com"}],
                preparsed_records={"post": {**tr, "net_premium_cny": price}}, allow_llm=False)
        # 后台按原价重解析，不应创建新事件或抹掉已采集的降价。
        collector._upsert_trade_record(conn, tr)
        assert conn.execute(select(trade_records.c.previous_quote_cny).where(
            trade_records.c.post_id == "post")).scalar_one() == 120
        history = json.loads(conn.scalar(select(trade_records.c.quote_history_json).where(
            trade_records.c.post_id == "post")))
        assert [(r["before"], r["after"]) for r in history] == [(120, 90)]
        item = {"alert_key": "sub:low:post:post", "post_id": "post", "event": "subscription"}
        assert notifier._refresh_subscription(conn, item, {"custom_subscriptions": rules})
        assert item["detail"]["net_premium_cny"] == 90
        assert not notifier._refresh_subscription(conn, item, {"custom_subscriptions": [{**sub, "max_net_premium_cny": 80}]})
        assert not notifier._refresh_subscription(conn, item, {"custom_subscriptions": []})
    assert notifier._valid_history([-1000, 100, 105, 110, 120]) == [100, 105, 110, 120]
    assert len(notifier._match_custom_subscriptions([tr], rules, db_path=path)) == 1
    assert not notifier._match_custom_subscriptions([{**tr, "expire_date": "2000-01-01"}], rules, db_path=path)
    assert not notifier._match_custom_subscriptions([{**tr, "creator": "seller1"}], rules, db_path=path)
    with get_conn(path) as conn:
        conn.execute(trade_records.update().where(trade_records.c.post_id == "1").values(creator="seller0"))
    assert not notifier._match_custom_subscriptions([tr], rules, db_path=path)
    assert not notifier._match_custom_subscriptions([{**tr, "net_premium_cny": 91}], rules, db_path=path)
    assert not notifier._match_custom_subscriptions([{**tr, "pub_date": "2026-04-01T00:00:00Z"}], rules, db_path=path)


def test_quick_target_preserves_settings(tmp_path, monkeypatch):
    path = tmp_path / "targets.db"
    init_db(path)
    _mock_dns(monkeypatch, ["8.8.8.8"])
    target = {"sku_key": "dmit:lax-eb-wee", "ceiling": 100}
    with pytest.raises(AdminValidationError):
        save_notify_settings({}, db_path=path, price_target=target)
    save_notify_settings({"enabled": True, "channels": {"webhook": {
        "enabled": True, "url": "https://hooks.example.com/target"}},
        "rules": {"max_per_round": 6, "custom_subscriptions": [
            {"name": "保留", "sku_key": "*", "direction": "sell"}]}}, db_path=path)
    for value in (100, 50):
        cfg = save_notify_settings({}, db_path=path, price_target={**target, "ceiling": value})
    assert cfg["enabled"] and cfg["channels"]["webhook"]["enabled"]
    assert cfg["rules"]["max_per_round"] == 6
    first, second = cfg["rules"]["custom_subscriptions"]
    assert first["name"] == "保留" and second["max_net_premium_cny"] == 50


def test_renewals_and_combined_conditions(tmp_path, monkeypatch):
    from app.db import owned_assets

    path = tmp_path / "renew.db"
    init_db(path)
    _mock_dns(monkeypatch, ["8.8.8.8"])
    sent = []
    _mock_httpx_post(monkeypatch, lambda **kw: (sent.append(kw["payload"]) or 200, b"ok"))
    rule = {"name": "洛杉矶", "sku_key": "*", "direction": "sell", "region": "LAX",
            "min_net_premium_cny": 10, "max_net_premium_cny": 50, "min_residual_cny": 80}
    cfg = save_notify_settings({"enabled": True, "channels": {"webhook": {
        "enabled": True, "url": "https://hooks.example.com/target"}},
        "rules": {"quiet_hours_enabled": False, "custom_subscriptions": [rule]}}, db_path=path)
    rules = cfg["rules"]["custom_subscriptions"]
    tr = dict(post_id="abc", sku_key="dmit:wee", direction="sell", region="lax",
              net_premium_cny=10, residual_value_cny=80)
    assert notifier._match_custom_subscriptions([tr], rules)
    for patch in ({"region":"HKG"}, {"residual_value_cny":None}, {"net_premium_cny":9}, {"net_premium_cny":51}):
        assert not notifier._match_custom_subscriptions([{**tr, **patch}], rules)
    with pytest.raises(AdminValidationError):
        save_notify_settings({"rules":{"custom_subscriptions":[{**rule,"min_net_premium_cny":60}]}}, db_path=path)

    expiry = datetime(2027, 3, 10, 12, tzinfo=timezone.utc)
    with get_conn(path) as conn:
        conn.execute(owned_assets.insert().values(id="a", name="演示主机", sku_key="dmit:wee", cost=300,
            renew_price=39, renew_currency="USD", billing_cycle="yearly", expire_date="2027-03-10", remind=1))
    for days in (31, 30, 14, 7, 3, 1, 0):
        for _ in range(2):
            notifier.check_asset_renewals(db_path=path, now_dt=expiry-timedelta(days=days))
    assert [item["alert_key"] for item in sent] == [f"renew:a:2027-03-10:{d}" for d in (30,7,3,1)]
    assert all("cost" not in str(item) for item in sent)
    with get_conn(path) as conn:
        conn.execute(owned_assets.update().values(expire_date="2027-04-10", remind=0))
    later = datetime(2027,4,9,12,tzinfo=timezone.utc)
    notifier.check_asset_renewals(db_path=path, now_dt=later)
    assert len(sent) == 4
    with get_conn(path) as conn:
        conn.execute(owned_assets.update().values(remind=1))
    notifier.check_asset_renewals(db_path=path, now_dt=later)
    assert len(sent) == 5 and sent[-1]["alert_key"] == "renew:a:2027-04-10:1"
