from __future__ import annotations

from contextlib import contextmanager
import json
import socket

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app import admin_store, analyzer as analyzer_mod, collector as collector_mod, db as db_mod, main as main_mod, parser as parser_mod
from app.admin_store import (
    create_admin_vendor,
    get_effective_ai_config,
    get_effective_vendor_catalog_with_revision,
    get_vendor_catalog_revision_from_conn,
    read_vendor_catalog_with_revision_from_conn,
)
from app.cache import api_cache
from app.collector import reparse_existing_posts, upsert_posts_and_analyze
from app.db import (
    ADVISORY_LOCK_ADMIN,
    analytics_lock_id,
    app_settings,
    dispose_all_engines,
    get_conn,
    init_db,
    trade_records,
    vendor_catalog,
)
from app.main import app
from app.parser import is_registered_concrete_sku, parse_trade_post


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


def _setup_env(tmp_path, monkeypatch, db_name: str = "admin_test.db", public_mode: str = "0", admin_token: str = ""):
    db_path = tmp_path / db_name
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", public_mode)
    monkeypatch.setenv("ADMIN_TOKEN", admin_token)
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "0")
    for k in (
        "LLM_BASE_URL",
        "LLM_API_KEY",
        "LLM_MODEL",
        "LLM_TIMEOUT_SECONDS",
        "LLM_ALLOW_PRIVATE_URLS",
        "LLM_ALLOW_INSECURE_HTTP",
    ):
        monkeypatch.delenv(k, raising=False)
    dispose_all_engines()
    api_cache.clear()
    init_db(db_path)
    return db_path


def test_admin_auth_matrix_local_token_and_non_ascii_token(tmp_path, monkeypatch):
    _setup_env(tmp_path, monkeypatch, db_name="auth.db", public_mode="1", admin_token="")
    monkeypatch.setenv("ADMIN_AUTO_BOOTSTRAP", "0")

    with TestClient(app) as client:
        # 1. 公开模式未配置 ADMIN_TOKEN 且关闭自动初始化：状态可读，全部受保护接口统一 403
        st = client.get("/api/admin/auth/status")
        assert st.status_code == 200
        assert st.headers.get("cache-control") == "private, no-store"
        assert st.json() == {
            "public_mode": True,
            "admin_token_configured": False,
            "admin_account_configured": False,
            "authenticated": False,
            "auth_method": None,
            "username": None,
            "can_setup_account": False,
            "must_change_password": False,
        }
        assert client.post("/api/admin/auth/verify").status_code == 403
        assert client.get("/api/admin/settings/ai").status_code == 403
        assert client.get("/api/admin/vendors").status_code == 403
        assert client.post("/api/admin/reparse").status_code == 403
        assert client.post("/api/sync").status_code == 403
        assert client.post("/api/demo/load").status_code == 403
        assert client.delete("/api/demo").status_code == 403

        # 2. 公开模式配置 ADMIN_TOKEN：所有受保护写/管理接口缺失或错令牌统一返回 401
        monkeypatch.setenv("ADMIN_TOKEN", "s3cr3t-admin-token")

        st2 = client.get("/api/admin/auth/status").json()
        assert st2 == {
            "public_mode": True,
            "admin_token_configured": True,
            "admin_account_configured": False,
            "authenticated": False,
            "auth_method": None,
            "username": None,
            "can_setup_account": False,
            "must_change_password": False,
        }
        for call in (
            lambda: client.post("/api/admin/auth/verify"),
            lambda: client.get("/api/admin/settings/ai"),
            lambda: client.get("/api/admin/settings/ai", headers={"Authorization": "Bearer wrong-token"}),
            lambda: client.get("/api/admin/vendors", headers={"X-Admin-Token": "wrong-token"}),
            lambda: client.post("/api/sync"),
            lambda: client.post("/api/sync", headers={"X-Admin-Token": "wrong-token"}),
            lambda: client.post("/api/demo/load"),
            lambda: client.delete("/api/demo"),
        ):
            assert call().status_code == 401

        # 3. 非 ASCII 令牌绝不触发 TypeError 500，统一返回 401
        assert main_mod._tokens_match("中文令牌-🚀", "s3cr3t-admin-token") is False
        assert main_mod._tokens_match("中文令牌-🚀", "中文令牌-🚀") is True
        with pytest.raises(main_mod.HTTPException) as exc_non_ascii:
            main_mod._require_admin(x_admin_token="中文令牌-🚀", authorization=None)
        assert exc_non_ascii.value.status_code == 401

        monkeypatch.setenv("ADMIN_TOKEN", "管理员-秘密口令")
        assert client.post("/api/admin/auth/verify", headers={"X-Admin-Token": "wrong-ascii"}).status_code == 401
        assert client.post("/api/sync", headers={"Authorization": "Bearer wrong-ascii"}).status_code == 401
        monkeypatch.setenv("ADMIN_TOKEN", "s3cr3t-admin-token")

        # 4. 正确 Bearer / X-Admin-Token 放行
        bearer_headers = {"Authorization": "Bearer s3cr3t-admin-token"}
        assert client.get("/api/admin/auth/status", headers=bearer_headers).json()["authenticated"] is True
        assert client.post("/api/admin/auth/verify", headers=bearer_headers).json() == {"authenticated": True}
        assert client.get("/api/admin/settings/ai", headers=bearer_headers).status_code == 200
        assert client.get("/api/admin/vendors", headers=bearer_headers).status_code == 200

        x_headers = {"X-Admin-Token": "s3cr3t-admin-token"}
        assert client.post("/api/admin/auth/verify", headers=x_headers).status_code == 200

        # 5. 【二轮 P1-5】PUBLIC_MODE=0 且配置 ADMIN_TOKEN 时同样强制校验令牌（无/错 401，正确 200）
        monkeypatch.setenv("PUBLIC_MODE", "0")
        monkeypatch.setenv("ADMIN_TOKEN", "local-protected-token")
        assert client.get("/api/admin/auth/status").json() == {
            "public_mode": False,
            "admin_token_configured": True,
            "admin_account_configured": False,
            "authenticated": False,
            "auth_method": None,
            "username": None,
            "can_setup_account": False,
            "must_change_password": False,
        }
        assert client.post("/api/sync").status_code == 401
        assert client.post("/api/demo/load").status_code == 401
        assert client.delete("/api/demo").status_code == 401
        assert client.get("/api/admin/settings/ai").status_code == 401
        assert client.get("/api/admin/settings/ai", headers={"X-Admin-Token": "bad"}).status_code == 401

        local_ok_headers = {"Authorization": "Bearer local-protected-token"}
        assert client.get("/api/admin/auth/status", headers=local_ok_headers).json()["authenticated"] is True
        assert client.get("/api/admin/settings/ai", headers=local_ok_headers).status_code == 200
        assert client.post("/api/demo/load", headers=local_ok_headers).status_code == 200
        assert client.delete("/api/demo", headers=local_ok_headers).status_code == 200

        # 6. PUBLIC_MODE=0 且未配置 ADMIN_TOKEN：本地免登录直通
        monkeypatch.setenv("ADMIN_TOKEN", "")
        assert client.get("/api/admin/auth/status").json() == {
            "public_mode": False,
            "admin_token_configured": False,
            "admin_account_configured": False,
            "authenticated": True,
            "auth_method": "local_bypass",
            "username": None,
            "can_setup_account": True,
            "must_change_password": False,
        }
        assert client.post("/api/admin/auth/verify").status_code == 200
        assert client.get("/api/admin/settings/ai").status_code == 200


def test_ai_settings_dns_stream_limits_and_credential_isolation(tmp_path, monkeypatch):
    db_path = _setup_env(tmp_path, monkeypatch, db_name="ai_cfg.db", public_mode="0")
    _mock_dns(monkeypatch, ["93.184.216.34"])

    # 【二轮 P1-2】环境变量 LLM_BASE_URL 含凭据与查询串时，对外 GET /api/admin/settings/ai 剥离凭据绝不泄露
    monkeypatch.setenv("LLM_BASE_URL", "https://envuser:supersecret@env.example.com/v1?leak=1")
    monkeypatch.setenv("LLM_API_KEY", "sk-env-secret-9999")
    monkeypatch.setenv("LLM_MODEL", "env-gpt")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "12")

    with TestClient(app) as client:
        r0 = client.get("/api/admin/settings/ai")
        assert r0.status_code == 200
        d0 = r0.json()
        assert "api_key" not in d0
        assert d0["source"] == "env"
        assert d0["base_url"] == "https://env.example.com/v1"
        assert "supersecret" not in json.dumps(d0)
        assert "envuser" not in json.dumps(d0)
        assert "leak=1" not in json.dumps(d0)
        assert d0["api_key_masked"] == "sk-****9999"

        # 切回干净 env URL 继续后续测试
        monkeypatch.setenv("LLM_BASE_URL", "https://env.example.com/v1")

        # DB 显式保存 enabled=False 时强制禁用
        r_dis = client.put(
            "/api/admin/settings/ai",
            json={"enabled": False, "base_url": "", "api_key": None, "model": "", "timeout_seconds": 15},
        )
        assert r_dis.status_code == 200
        assert r_dis.json()["enabled"] is False
        assert get_effective_ai_config(db_path=db_path)["enabled"] is False

        # 保存 DB 配置覆盖环境变量
        r_save = client.put(
            "/api/admin/settings/ai",
            json={
                "enabled": True,
                "base_url": "https://db-ai.example.com/v1/",
                "api_key": "sk-db-verysecret-1234",
                "model": "deepseek-chat",
                "timeout_seconds": 25,
            },
        )
        assert r_save.status_code == 200
        assert r_save.json()["api_key_masked"] == "sk-****1234"

        # 相同 base_url 留空 api_key 保留旧密钥
        r_keep = client.put(
            "/api/admin/settings/ai",
            json={
                "enabled": True,
                "base_url": "https://db-ai.example.com/v1",
                "api_key": "",
                "model": "gpt-4o-mini",
                "timeout_seconds": 20,
            },
        )
        assert r_keep.status_code == 200
        assert get_effective_ai_config(db_path=db_path)["api_key"] == "sk-db-verysecret-1234"

        # 【二轮 P1-2】清空 DB base_url 回退到不同环境变量 LLM_BASE_URL 且未传新 Key -> 返回 422 拒绝复用旧密钥
        r_clear_url_fallback = client.put(
            "/api/admin/settings/ai",
            json={
                "enabled": True,
                "base_url": "",
                "api_key": None,
                "clear_api_key": False,
                "model": "gpt-4o-mini",
                "timeout_seconds": 20,
            },
        )
        assert r_clear_url_fallback.status_code == 422

        # 变更 base_url 且未传新 Key -> 保存与测试均返回 422
        assert (
            client.put(
                "/api/admin/settings/ai",
                json={
                    "enabled": True,
                    "base_url": "https://attacker.example.com/v1",
                    "api_key": "",
                    "clear_api_key": False,
                    "model": "gpt-4o-mini",
                    "timeout_seconds": 20,
                },
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/admin/settings/ai/test",
                json={"base_url": "https://attacker.example.com/v1", "model": "gpt-4o-mini", "timeout_seconds": 15},
            ).status_code
            == 422
        )

        # 【二轮 P1-1】DNS 解析到私网 IP（127.0.0.1 / 10.0.0.1）默认拦截，且严禁真正发出 HTTP 请求
        stream_called = {"count": 0}

        class _NeverCalledClient:
            def stream(self, *args, **kwargs):
                stream_called["count"] += 1
                raise AssertionError("DNS 拦截后不应发起出站 HTTP 请求")

        monkeypatch.setattr(parser_mod, "_get_llm_client", lambda: _NeverCalledClient())
        for private_ip in ("127.0.0.1", "10.0.0.1", "169.254.169.254"):
            _mock_dns(monkeypatch, [private_ip])
            r_dns_blk = client.post("/api/admin/settings/ai/test", json={})
            assert r_dns_blk.status_code == 422
        assert stream_called["count"] == 0

        # 恢复公网 DNS，针对真实 client.stream() 分支验证：正常成功 / 超 64KB 中止 / 超总时限中止
        _mock_dns(monkeypatch, ["93.184.216.34"])

        # (a) 正常流式 200 响应（不回传上游 body 与 model）
        captured: dict = {}

        class _StreamOkResp:
            status_code = 200

            def iter_bytes(self):
                body = json.dumps(
                    {
                        "id": "1",
                        "model": "upstream-secret-sk-db-verysecret-1234",
                        "choices": [{"message": {"role": "assistant", "content": "pong"}}],
                    }
                ).encode("utf-8")
                yield body[:20]
                yield body[20:]

        class _StreamOkClient:
            @contextmanager
            def stream(self, method, url, headers=None, json=None, timeout=None):
                captured["method"] = method
                captured["url"] = url
                captured["json"] = json
                yield _StreamOkResp()

        monkeypatch.setattr(parser_mod, "_get_llm_client", lambda: _StreamOkClient())
        r_ok = client.post("/api/admin/settings/ai/test", json={})
        assert r_ok.status_code == 200
        tok = r_ok.json()
        assert tok["ok"] is True
        assert tok["model"] == "gpt-4o-mini"
        assert tok["message"] == "连接成功，模型已返回有效响应"
        assert "upstream-secret" not in json.dumps(tok)
        assert captured["json"]["max_tokens"] == 32

        # (b) 流式响应超过 64KB 立即中止并报错
        chunks_yielded = {"n": 0}

        class _OversizedResp:
            status_code = 200

            def iter_bytes(self):
                for _ in range(20):
                    chunks_yielded["n"] += 1
                    yield b"x" * 16384  # 每块 16KB，第 5 块达 80KB > 64KB 立即中止

        class _OversizedClient:
            @contextmanager
            def stream(self, method, url, headers=None, json=None, timeout=None):
                yield _OversizedResp()

        monkeypatch.setattr(parser_mod, "_get_llm_client", lambda: _OversizedClient())
        r_big = client.post("/api/admin/settings/ai/test", json={})
        assert r_big.status_code == 200
        assert r_big.json()["ok"] is False
        assert r_big.json()["message"] == "上游响应体超过大小限制"
        assert chunks_yielded["n"] <= 5

        # (c) 流式响应跨多块超过端到端总时限 timeout_seconds 立即中止并报错
        fake_clock = {"t": 100.0}
        monkeypatch.setattr(admin_store.time, "monotonic", lambda: fake_clock["t"])

        class _SlowResp:
            status_code = 200

            def iter_bytes(self):
                yield b'{"id":'
                fake_clock["t"] += 25.0  # 累计耗时超过 5s 总时限
                yield b'"slow"}'

        class _SlowClient:
            @contextmanager
            def stream(self, method, url, headers=None, json=None, timeout=None):
                yield _SlowResp()

        monkeypatch.setattr(parser_mod, "_get_llm_client", lambda: _SlowClient())
        r_slow = client.post("/api/admin/settings/ai/test", json={"timeout_seconds": 5})
        assert r_slow.status_code == 200
        assert r_slow.json()["ok"] is False
        assert r_slow.json()["message"] == "请求超时"

        # (d) 上游 401 响应仅返回固定本地文案
        class _Fail401Resp:
            status_code = 401

            def iter_bytes(self):
                yield b'{"error":{"message":"sk-db-verysecret-1234"}}'

        class _Fail401Client:
            @contextmanager
            def stream(self, method, url, headers=None, json=None, timeout=None):
                yield _Fail401Resp()

        monkeypatch.setattr(parser_mod, "_get_llm_client", lambda: _Fail401Client())
        r_401 = client.post("/api/admin/settings/ai/test", json={})
        assert r_401.status_code == 200
        assert r_401.json()["ok"] is False
        assert r_401.json()["message"] == "鉴权失败 (HTTP 401)"
        assert "sk-db-verysecret-1234" not in r_401.json()["message"]

        # 清空密钥（即使 env 有 LLM_API_KEY 也不再回退使用）
        r_clr = client.put(
            "/api/admin/settings/ai",
            json={
                "enabled": True,
                "base_url": "https://db-ai.example.com/v1",
                "clear_api_key": True,
                "model": "gpt-4o-mini",
                "timeout_seconds": 20,
            },
        )
        assert r_clr.status_code == 200
        assert r_clr.json()["has_api_key"] is False
        assert r_clr.json()["enabled"] is False
        assert get_effective_ai_config(db_path=db_path)["api_key"] == ""

        # 出站 URL 静态策略校验 + LLM_ALLOW_PRIVATE_URLS=1 放行
        for bad_url in (
            "http://public-api.example.com/v1",
            "http://127.0.0.1:11434/v1",
            "http://169.254.169.254/latest/meta-data",
            "https://user:pass@api.example.com/v1",
            "https://api.example.com/v1?token=1",
            "https://api.example.com/v1#frag",
            "https://api.example.com:99999/v1",
            "ftp://bad.example.com/v1",
        ):
            assert (
                client.put(
                    "/api/admin/settings/ai",
                    json={"enabled": True, "base_url": bad_url, "api_key": "sk-new-1234", "model": "m", "timeout_seconds": 15},
                ).status_code
                == 422
            )

        monkeypatch.setenv("LLM_ALLOW_PRIVATE_URLS", "1")
        assert (
            client.put(
                "/api/admin/settings/ai",
                json={
                    "enabled": True,
                    "base_url": "http://127.0.0.1:11434/v1",
                    "api_key": "sk-ollama-local",
                    "model": "qwen2.5",
                    "timeout_seconds": 15,
                },
            ).status_code
            == 200
        )


def test_db_read_error_fail_closes_llm_without_env_fallback(tmp_path, monkeypatch):
    """DB 读取 app_settings 发生异常时安全降级禁用 LLM，绝不回退开启环境变量 LLM。"""
    db_path = _setup_env(tmp_path, monkeypatch, db_name="ai_err.db", public_mode="0")
    monkeypatch.setenv("LLM_BASE_URL", "https://env.example.com/v1")
    monkeypatch.setenv("LLM_API_KEY", "sk-env-secret-9999")
    monkeypatch.setenv("LLM_MODEL", "env-gpt")

    class _BrokenEngine:
        def connect(self):
            raise OperationalError("SELECT 1", {}, Exception("database is locked"))

    with monkeypatch.context() as mp:
        mp.setattr(admin_store, "get_engine", lambda db_path=None: _BrokenEngine())
        eff_err = get_effective_ai_config(db_path=db_path)
        assert eff_err["enabled"] is False
        assert eff_err["source"] == "error"
        assert eff_err["api_key"] == ""

    with get_conn(db_path) as conn:
        conn.execute(
            app_settings.insert().values(
                key="llm_config",
                value_json="{corrupted-json",
                updated_at="2026-05-01T00:00:00+00:00",
            )
        )
    eff_corrupt = get_effective_ai_config(db_path=db_path)
    assert eff_corrupt["enabled"] is False
    assert eff_corrupt["source"] == "error"


def test_vendor_catalog_single_sql_snapshot_empty_restart_and_merge_conflict(tmp_path, monkeypatch):
    db_path = _setup_env(tmp_path, monkeypatch, db_name="vendors.db", public_mode="0")

    # 写入历史帖子（初始无法识别 QuantumCloud）
    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "qc-1001",
                    "creator": "QCTrader",
                    "category": "trade",
                    "pub_date": "2026-05-01T10:00:00+00:00",
                    "title": "【出】QuantumCloud HK-Turbo 溢价120出 原油 VPS",
                    "description": "香港优化线路小鸡，年付40刀",
                    "link": "https://www.nodeseek.com/post-qc-1001-1",
                }
            ],
            is_demo=0,
            allow_llm=False,
        )

    with TestClient(app) as client:
        # 1. 非空目录单 SQL 快照读取返回准确 revision 与厂家列表
        with get_conn(db_path) as conn:
            rev0, cat0 = read_vendor_catalog_with_revision_from_conn(conn, include_disabled=False)
            assert rev0 == 1
            assert len(cat0["vendors"]) >= 10

        # 新增自定义厂家 + revision 单调递增 + 实时解析 + 历史重解析
        r_create = client.post(
            "/api/admin/vendors",
            json={
                "vendor_id": "quantumcloud",
                "name": "QuantumCloud",
                "display_name": "QuantumCloud（量子云）",
                "priority": 1,
                "enabled": True,
                "aliases": ["quantumcloud", "量子云"],
                "skus": [
                    {
                        "sku_key": "quantumcloud:hk-turbo",
                        "label": "QuantumCloud HK Turbo",
                        "region": "HKG",
                        "patterns": [r"hk[\s._-]?turbo", r"香港[\s]?turbo"],
                        "standalone_patterns": [],
                        "negative_patterns": [],
                    }
                ],
            },
        )
        assert r_create.status_code == 200
        rev1, _ = get_effective_vendor_catalog_with_revision(db_path=db_path)
        assert rev1 == rev0 + 1

        rec_live = parse_trade_post(
            {
                "post_id": "qc-live",
                "creator": "u1",
                "category": "trade",
                "pub_date": "2026-05-02T10:00:00+00:00",
                "title": "【出】量子云 HK-Turbo 溢价90出 原油",
                "description": "",
            },
            allow_llm=False,
            db_path=db_path,
        )
        assert rec_live is not None and rec_live["sku_key"] == "quantumcloud:hk-turbo"
        assert is_registered_concrete_sku("quantumcloud:hk-turbo", "QuantumCloud", db_path=db_path) is True

        r_reparse = client.post("/api/admin/reparse", json={"allow_llm": False})
        assert r_reparse.status_code == 200
        assert r_reparse.json()["stale_catalog"] is False
        assert r_reparse.json()["applied"] == 1

        # 2. 【二轮 P1-4】删空全部厂家后：单 SQL 读取空目录仍返回准确递增 revision，且重启 init_db 不回灌
        all_vids = [v["vendor_id"] for v in client.get("/api/admin/vendors").json()["vendors"]]
        for vid in all_vids:
            assert client.delete(f"/api/admin/vendors/{vid}").status_code == 200

        with get_conn(db_path) as conn:
            rev_empty, cat_empty = read_vendor_catalog_with_revision_from_conn(conn, include_disabled=False)
            assert rev_empty == rev1 + len(all_vids)
            assert cat_empty["vendors"] == []

        init_db(db_path)
        assert client.get("/api/admin/vendors").json()["vendors"] == []

        # 3. 【小建议】reset-defaults(mode="merge") 遇全目录 SKU 冲突返回 422
        with get_conn(db_path) as conn:
            conn.execute(
                vendor_catalog.insert().values(
                    vendor_id="customconflict",
                    name="CustomConflict",
                    display_name="CustomConflict",
                    priority=2,
                    enabled=1,
                    aliases_json="[]",
                    skus_json=json.dumps([{"sku_key": "alice:hk-free", "label": "Conflict", "patterns": ["hk"]}]),
                    updated_at="2026-05-01T00:00:00+00:00",
                )
            )
        r_merge_conflict = client.post("/api/admin/vendors/reset-defaults", json={"mode": "merge"})
        assert r_merge_conflict.status_code == 422

        # replace 全量恢复正常成功
        r_replace = client.post("/api/admin/vendors/reset-defaults", json={"mode": "replace"})
        assert r_replace.status_code == 200
        assert len(r_replace.json()["vendors"]) >= 10


def test_vendor_validation_strict_linear_regex_and_reserved_bwh(tmp_path, monkeypatch):
    db_path = _setup_env(tmp_path, monkeypatch, db_name="val.db", public_mode="0")

    with TestClient(app) as client:
        # 1. 禁止新建 vendor_id == "bwh"
        assert (
            client.post(
                "/api/admin/vendors",
                json={"vendor_id": "bwh", "name": "Fake BWH", "priority": 2, "enabled": True},
            ).status_code
            == 422
        )

        # 2. 跨厂家重复 sku_key 返回 422
        with get_conn(db_path) as conn:
            conn.execute(
                vendor_catalog.insert().values(
                    vendor_id="legacyholder",
                    name="LegacyHolder",
                    display_name="LegacyHolder",
                    priority=2,
                    enabled=1,
                    aliases_json="[]",
                    skus_json=json.dumps([{"sku_key": "myhost:dup-box", "label": "Dup", "patterns": ["dup"]}]),
                    updated_at="2026-05-01T00:00:00+00:00",
                )
            )
        assert (
            client.post(
                "/api/admin/vendors",
                json={
                    "vendor_id": "myhost",
                    "name": "MyHost",
                    "priority": 2,
                    "enabled": True,
                    "aliases": ["myhost"],
                    "skus": [{"sku_key": "myhost:dup-box", "label": "My Dup", "patterns": ["dup"]}],
                },
            ).status_code
            == 422
        )

        # 3. 【二轮 P1-3】严格线性安全正则子集：
        # 禁止 {,n}、{m,}、{999999999}、上界>16、多项式回溯 .*a.*a.*a、分组重复、环视、反向引用、叠加量词
        for bad_pattern in (
            "[unclosed",
            "a{,5}",
            "a{2,}",
            "a{999999999}",
            "a{1,17}",
            ".*a.*a.*a",
            "a+b+c+",
            "a{0,2}b{0,2}c{0,2}",
            "(.+)+",
            "(.*)*",
            "(a|aa)+",
            "(foo){2,}",
            "(?:bar)*",
            "(?=lookahead)foo",
            "(?!neg)foo",
            "(?<=behind)foo",
            r"(a)\1",
            "(?P<x>a)(?P=x)",
            "a++",
            "a*+",
            "a" * 121,
        ):
            r = client.post(
                "/api/admin/vendors",
                json={
                    "vendor_id": "myhost",
                    "name": "MyHost",
                    "priority": 2,
                    "enabled": True,
                    "aliases": ["myhost"],
                    "skus": [{"sku_key": "myhost:box", "label": "Box", "patterns": [bad_pattern]}],
                },
            )
            assert r.status_code == 422, f"Expected 422 for unsafe pattern: {bad_pattern}"

        # 合法安全子集正则（如最多 2 个不确定量词或上界 <= 16）放行
        r_ok = client.post(
            "/api/admin/vendors",
            json={
                "vendor_id": "myhost",
                "name": "MyHost",
                "priority": 2,
                "enabled": True,
                "aliases": ["myhost"],
                "skus": [
                    {
                        "sku_key": "myhost:box",
                        "label": "MyHost Box",
                        "patterns": [r"lax[\s._-]{0,3}pro[\s._-]?v2", r"hk.*4刀.*月付"],
                    }
                ],
            },
        )
        assert r_ok.status_code == 200


def test_reparse_holds_admin_and_analytics_locks_and_analyzer_reuses_conn(tmp_path, monkeypatch):
    """
    【二轮 P1-4 + P1-8】验证：
    1. recompute_analytics / list_skus / get_overview 持连接期间严禁另开新 DB 连接；
    2. reparse_existing_posts 写回阶段同时持有 ADVISORY_LOCK_ADMIN 与分析域锁并在锁内复核 revision；
    3. 锁外解析期间词典发生变更时跳过陈旧写回并标记 stale_catalog=True。
    """
    db_path = _setup_env(tmp_path, monkeypatch, db_name="p1_locks.db", public_mode="0")

    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "p8-1",
                    "creator": "TraderA",
                    "category": "trade",
                    "pub_date": "2026-05-01T10:00:00+00:00",
                    "title": "【收】DMIT LAX.EB.WEE 溢价50收",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-p8-1-1",
                },
                {
                    "post_id": "p8-2",
                    "creator": "TraderA",
                    "category": "trade",
                    "pub_date": "2026-05-03T10:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 溢价180出 原油",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-p8-2-1",
                },
            ],
            is_demo=0,
            allow_llm=False,
        )

    # 1. 验证分析器持连接期间不新开连接
    with get_conn(db_path) as conn:
        def _forbid_new_engine(*args, **kwargs):
            raise AssertionError("分析器持锁期间严禁另开新 DB 连接")

        with monkeypatch.context() as mp:
            mp.setattr(admin_store, "get_engine", _forbid_new_engine)
            mp.setattr(db_mod, "get_engine", _forbid_new_engine)
            stats = analyzer_mod.recompute_analytics(conn, is_demo=0)
            assert stats["flip_pairs"] == 1
            assert any(s["sku_key"] == "dmit:lax-eb-wee" for s in analyzer_mod.list_skus(conn, mode="real"))
            assert analyzer_mod.get_overview(conn, mode="real")["stats"]["vps_trades"] == 2

    # 2. 验证 reparse_existing_posts 写回阶段获取 ADVISORY_LOCK_ADMIN + analytics_lock_id(0) 且锁内复核 revision
    orig_get_write_conn = collector_mod.get_write_conn
    lock_calls: list[tuple[int, tuple[int, ...]]] = []

    @contextmanager
    def _spy_get_write_conn(*args, **kwargs):
        lock_calls.append((kwargs.get("lock_id"), tuple(kwargs.get("extra_lock_ids", ()))))
        with orig_get_write_conn(*args, **kwargs) as c:
            yield c

    orig_parse = collector_mod.parse_trade_post
    mutated = {"done": False}

    def _hook_parse(post, allow_llm=False):
        rec = orig_parse(post, allow_llm=allow_llm)
        if not mutated["done"]:
            mutated["done"] = True
            create_admin_vendor(
                {
                    "vendor_id": "midchange",
                    "name": "MidChange",
                    "priority": 2,
                    "enabled": True,
                    "aliases": ["midchange"],
                    "skus": [],
                },
                db_path=db_path,
            )
        if rec is not None:
            rec = {**rec, "vendor": "STALE_SHOULD_NOT_WRITE"}
        return rec

    with monkeypatch.context() as mp:
        mp.setattr(collector_mod, "get_write_conn", _spy_get_write_conn)
        mp.setattr(collector_mod, "parse_trade_post", _hook_parse)
        res = reparse_existing_posts(db_path=db_path, is_demo=0, allow_llm=False)

    assert lock_calls == [(ADVISORY_LOCK_ADMIN, (analytics_lock_id(0),))]
    assert res["stale_catalog"] is True
    assert res["updated_trades"] == 0
    assert res["applied"] == 0

    with get_conn(db_path) as conn:
        rows = conn.execute(select(trade_records.c.vendor)).all()
        assert rows and all(r[0] == "DMIT" for r in rows)
        assert get_vendor_catalog_revision_from_conn(conn) > res["catalog_revision"]


def test_admin_ops_prevent_concurrent_duplicate_and_report_status(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    _setup_env(tmp_path, monkeypatch, db_name="ops_status.db", public_mode="1", admin_token="ops-secret")
    main_mod._reset_admin_ops_state()

    sync_started = threading.Event()
    sync_release = threading.Event()
    reparse_started = threading.Event()
    reparse_release = threading.Event()

    def _blocking_sync():
        sync_started.set()
        assert sync_release.wait(timeout=5)
        return {"status": "ok", "fetched": 12, "added": 3, "parsed_trades": 2}

    def _blocking_reparse(is_demo=0, allow_llm=False):
        reparse_started.set()
        assert reparse_release.wait(timeout=5)
        return {
            "parser_version": "v-test",
            "total": 10,
            "applied": 10,
            "updated_trades": 4,
            "skipped_stale": 0,
            "stale_catalog": False,
            "catalog_revision": 1,
            "parsed_trades": 4,
            "removed_trades": 0,
            "flip_pairs": 1,
            "alerts": 1,
            "traders": 2,
        }

    monkeypatch.setattr(main_mod, "sync_rss_once", _blocking_sync)
    monkeypatch.setattr(main_mod, "reparse_existing_posts", _blocking_reparse)

    auth_headers = {"Authorization": "Bearer ops-secret"}

    with TestClient(app) as client:
        # 1. /api/admin/ops/status 受管理员鉴权保护
        assert client.get("/api/admin/ops/status").status_code == 401
        r_idle = client.get("/api/admin/ops/status", headers=auth_headers)
        assert r_idle.status_code == 200
        assert r_idle.json()["sync"]["running"] is False
        assert r_idle.json()["reparse"]["running"] is False

        # 2. 并发调用 POST /api/sync：第二个请求返回 409，运行期间 ops/status 反映 running=True
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_sync = pool.submit(client.post, "/api/sync", headers=auth_headers)
            assert sync_started.wait(timeout=3)

            r_status_running = client.get("/api/admin/ops/status", headers=auth_headers)
            assert r_status_running.status_code == 200
            assert r_status_running.json()["sync"]["running"] is True
            assert r_status_running.json()["sync"]["status"] == "running"

            r_dup_sync = client.post("/api/sync", headers=auth_headers)
            assert r_dup_sync.status_code == 409

            sync_release.set()
            r_first_sync = fut_sync.result(timeout=5)
            assert r_first_sync.status_code == 200
            assert r_first_sync.json()["added"] == 3

        r_status_done = client.get("/api/admin/ops/status", headers=auth_headers)
        assert r_status_done.status_code == 200
        assert r_status_done.json()["sync"]["running"] is False
        assert r_status_done.json()["sync"]["status"] == "ok"
        assert r_status_done.json()["sync"]["result"]["added"] == 3

        # 3. 并发调用 POST /api/admin/reparse：第二个请求返回 409，运行中与完成态均准确
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_reparse = pool.submit(
                client.post,
                "/api/admin/reparse",
                json={"allow_llm": False, "is_demo": 0},
                headers=auth_headers,
            )
            assert reparse_started.wait(timeout=3)

            r_rep_running = client.get("/api/admin/ops/status", headers=auth_headers)
            assert r_rep_running.status_code == 200
            assert r_rep_running.json()["reparse"]["running"] is True

            r_dup_reparse = client.post(
                "/api/admin/reparse",
                json={"allow_llm": False, "is_demo": 0},
                headers=auth_headers,
            )
            assert r_dup_reparse.status_code == 409

            reparse_release.set()
            r_first_reparse = fut_reparse.result(timeout=5)
            assert r_first_reparse.status_code == 200
            assert r_first_reparse.json()["applied"] == 10

        r_rep_done = client.get("/api/admin/ops/status", headers=auth_headers)
        assert r_rep_done.status_code == 200
        assert r_rep_done.json()["reparse"]["running"] is False
        assert r_rep_done.json()["reparse"]["status"] == "ok"
        assert r_rep_done.json()["reparse"]["result"]["applied"] == 10

    main_mod._reset_admin_ops_state()


def test_admin_ops_cross_process_shared_db_lock_and_status(tmp_path, monkeypatch):
    import os as os_mod
    import select as select_mod
    import subprocess
    import sys as sys_mod
    from datetime import datetime, timedelta, timezone
    from pathlib import Path
    from app.admin_store import get_ops_status, try_acquire_op
    from app.db import ADVISORY_LOCK_ADMIN, app_settings, get_write_conn

    def _readline_with_timeout(stream, timeout: float = 10.0) -> str:
        ready, _, _ = select_mod.select([stream], [], [], timeout)
        assert ready, f"等待子进程输出超过 {timeout}s 超时"
        return stream.readline().strip()

    db_path = _setup_env(tmp_path, monkeypatch, db_name="ops_cross_proc.db", public_mode="1", admin_token="cross-tok")
    auth_headers = {"Authorization": "Bearer cross-tok"}
    backend_dir = Path(__file__).resolve().parents[1]

    child_env = {
        k: v
        for k, v in os_mod.environ.items()
        if k not in {"DATABASE_URL", "POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"}
    }
    child_env["RADAR_DB_PATH"] = str(db_path)

    child_script = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from app.admin_store import finish_op, try_acquire_op\n"
        "op_name = sys.argv[1]\n"
        "db_path = Path(sys.argv[2])\n"
        "ok, state = try_acquire_op(op_name, db_path=db_path)\n"
        "assert ok, f'acquire failed: {state}'\n"
        "print(json.dumps({'op_id': state['op_id']}), flush=True)\n"
        "line = sys.stdin.readline().strip()\n"
        "assert line == 'FINISH'\n"
        "finish_op(op_name, state['op_id'], status='ok', message=f'{op_name} done in child', result={'worker': 'child', 'op': op_name}, db_path=db_path)\n"
        "print('DONE', flush=True)\n"
    )

    with TestClient(app) as client:
        for op_name, endpoint, post_kwargs in (
            ("sync", "/api/sync", {}),
            ("reparse", "/api/admin/reparse", {"json": {"allow_llm": False, "is_demo": 0}}),
        ):
            proc = subprocess.Popen(
                [sys_mod.executable, "-c", child_script, op_name, str(db_path)],
                cwd=str(backend_dir),
                env=child_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert proc.stdout is not None and proc.stdin is not None
                first_line = _readline_with_timeout(proc.stdout, timeout=10.0)
                assert first_line, f"child exited early: {proc.stderr.read() if proc.stderr else ''}"
                child_op_id = json.loads(first_line)["op_id"]

                # 1. 父进程通过 HTTP 查询 ops/status 能直接看到子进程的 running=True 与 op_id
                r_running = client.get("/api/admin/ops/status", headers=auth_headers)
                assert r_running.status_code == 200
                assert r_running.json()[op_name]["running"] is True
                assert r_running.json()[op_name]["op_id"] == child_op_id

                # 2. 父进程重复提交同类任务应被 DB 原子占位拒绝并返回 409
                r_dup = client.post(endpoint, headers=auth_headers, **post_kwargs)
                assert r_dup.status_code == 409

                # 3. 通知子进程释放并写入终态，父进程能查到同一 op_id 的终态 running=False
                proc.stdin.write("FINISH\n")
                proc.stdin.flush()
                done_line = _readline_with_timeout(proc.stdout, timeout=10.0)
                assert done_line == "DONE"
                assert proc.wait(timeout=5) == 0

                r_done = client.get("/api/admin/ops/status", headers=auth_headers)
                assert r_done.status_code == 200
                done_state = r_done.json()[op_name]
                assert done_state["running"] is False
                assert done_state["op_id"] == child_op_id
                assert done_state["status"] == "ok"
                assert done_state["result"] == {"worker": "child", "op": op_name}
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)

    # 4. 校验租约失联（heartbeat_at 过期）状态的自愈（展示标注 error 且允许新任务接管）
    old_iso = (datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()
    stale_payload = json.dumps(
        {
            "running": True,
            "op_id": "stale-op-1",
            "started_at": old_iso,
            "heartbeat_at": old_iso,
            "finished_at": None,
            "status": "running",
            "message": "任务正在后台执行中...",
            "result": None,
            "recent_ops": [],
        }
    )
    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_ADMIN) as conn:
        conn.execute(
            app_settings.update()
            .where(app_settings.c.key == "ops_state:sync")
            .values(value_json=stale_payload, updated_at=old_iso)
        )

    stale_view = get_ops_status(db_path=db_path, lease_seconds=120)
    assert stale_view["sync"]["running"] is False
    assert stale_view["sync"]["status"] == "error"

    acquired_new, new_state = try_acquire_op("sync", db_path=db_path, lease_seconds=120)
    assert acquired_new is True
    assert new_state["op_id"] != "stale-op-1"
    main_mod._reset_admin_ops_state()


def test_admin_op_heartbeat_lease_renewal_and_takeover_blocks_old_reparse_writeback(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from app import collector as collector_mod
    from app.admin_store import get_ops_status, renew_op_heartbeat, try_acquire_op
    from app.collector import reparse_existing_posts, upsert_posts_and_analyze
    from app.db import ADVISORY_LOCK_ADMIN, app_settings, get_conn, get_write_conn, trade_records

    db_path = _setup_env(tmp_path, monkeypatch, db_name="ops_lease.db", public_mode="1", admin_token="lease-tok")
    auth_headers = {"Authorization": "Bearer lease-tok"}

    # 准备一条真实交易记录供重解析测试
    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "lease_post_1",
                    "title": "【出】DMIT LAX.EB.WEE 溢价 120 出",
                    "description": "",
                    "category": "trade",
                    "creator": "lease_seller",
                    "link": "https://www.nodeseek.com/post-lease-1",
                    "pub_date": "2026-05-01T10:00:00+00:00",
                }
            ],
            is_demo=0,
            allow_llm=False,
        )

    # 1. 占用 reparse 并将 started_at 拨到 1000s 之前，但持续通过 renew_op_heartbeat 续期 heartbeat_at
    ok, state_a = try_acquire_op("reparse", db_path=db_path, lease_seconds=120, op_id="reparse_old_0001")
    assert ok is True
    old_started = (datetime.now(timezone.utc) - timedelta(seconds=1000)).isoformat()
    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_ADMIN) as conn:
        row = conn.execute(select(app_settings.c.value_json).where(app_settings.c.key == "ops_state:reparse")).scalar_one()
        data = json.loads(row)
        data["started_at"] = old_started
        conn.execute(
            app_settings.update()
            .where(app_settings.c.key == "ops_state:reparse")
            .values(value_json=json.dumps(data), updated_at=old_started)
        )

    assert renew_op_heartbeat("reparse", "reparse_old_0001", db_path=db_path) is True

    # 只要 heartbeat_at 仍在 120s 租约内，即使 started_at 已超 15 分钟仍保持 running=True 且拒绝 409
    ops_alive = get_ops_status(db_path=db_path, lease_seconds=120)
    assert ops_alive["reparse"]["running"] is True
    assert ops_alive["reparse"]["op_id"] == "reparse_old_0001"
    with TestClient(app) as client:
        r_409 = client.post(
            "/api/admin/reparse",
            json={"allow_llm": False, "is_demo": 0},
            headers=auth_headers,
        )
        assert r_409.status_code == 409

    # 2. 模拟心跳失联后被新任务接管：旧执行者续期失败，且带旧 op_guard 的 reparse_existing_posts 必须放弃写回
    expired_hb = (datetime.now(timezone.utc) - timedelta(seconds=300)).isoformat()
    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_ADMIN) as conn:
        row = conn.execute(select(app_settings.c.value_json).where(app_settings.c.key == "ops_state:reparse")).scalar_one()
        data = json.loads(row)
        data["heartbeat_at"] = expired_hb
        conn.execute(
            app_settings.update()
            .where(app_settings.c.key == "ops_state:reparse")
            .values(value_json=json.dumps(data), updated_at=expired_hb)
        )

    ok_new, state_b = try_acquire_op("reparse", db_path=db_path, lease_seconds=120, op_id="reparse_new_0002")
    assert ok_new is True
    assert state_b["op_id"] == "reparse_new_0002"
    assert renew_op_heartbeat("reparse", "reparse_old_0001", db_path=db_path) is False

    orig_parse = collector_mod.parse_trade_post

    def _tampered_old_parse(post, allow_llm=False):
        rec = orig_parse(post, allow_llm=allow_llm)
        return {**rec, "vendor": "STALE_LEASE_SHOULD_NOT_WRITE"} if rec else None

    monkeypatch.setattr(collector_mod, "parse_trade_post", _tampered_old_parse)
    res_old = reparse_existing_posts(
        db_path=db_path,
        is_demo=0,
        allow_llm=False,
        op_guard=("reparse", "reparse_old_0001"),
    )
    assert res_old["lease_lost"] is True
    assert res_old["applied"] == 0
    assert res_old["updated_trades"] == 0

    with get_conn(db_path) as conn:
        vendors_in_db = [r[0] for r in conn.execute(select(trade_records.c.vendor)).all()]
        assert vendors_in_db == ["DMIT"]

    main_mod._reset_admin_ops_state()


def test_admin_ops_tracked_op_id_preserves_exact_terminal_state_across_subsequent_runs(tmp_path, monkeypatch):
    _setup_env(tmp_path, monkeypatch, db_name="ops_tracked.db", public_mode="1", admin_token="track-tok")
    auth_headers = {"Authorization": "Bearer track-tok"}

    sync_results = [
        {"status": "ok", "fetched": 5, "added": 2, "parsed_trades": 1},
        {"status": "error", "error": "upstream-rss-503"},
    ]

    def _seq_sync(op_guard=None):
        assert op_guard is not None and op_guard[0] == "sync"
        return sync_results.pop(0)

    monkeypatch.setattr(main_mod, "sync_rss_once", _seq_sync)

    with TestClient(app) as client:
        # 1. A 任务使用客户端指定 X-Operation-Id 完成（成功）
        r_a = client.post(
            "/api/sync",
            headers={**auth_headers, "X-Operation-Id": "sync_run_a_0001"},
        )
        assert r_a.status_code == 200
        assert r_a.json()["op_id"] == "sync_run_a_0001"
        assert r_a.json()["added"] == 2

        # 2. B 任务随后运行并失败
        r_b = client.post(
            "/api/sync",
            headers={**auth_headers, "X-Operation-Id": "sync_run_b_0002"},
        )
        assert r_b.status_code == 200
        assert r_b.json()["op_id"] == "sync_run_b_0002"
        assert r_b.json()["status"] == "error"

        # 3. 按 A.op_id 查询 /api/admin/ops/status：顶层最新为 B，但 tracked 精确返回 A 的成功终态
        r_track_a = client.get(
            "/api/admin/ops/status",
            params={"sync_op_id": "sync_run_a_0001"},
            headers=auth_headers,
        )
        assert r_track_a.status_code == 200
        sync_view = r_track_a.json()["sync"]
        assert sync_view["op_id"] == "sync_run_b_0002"
        assert sync_view["status"] == "error"
        tracked_a = sync_view["tracked"]
        assert tracked_a["found"] is True
        assert tracked_a["running"] is False
        assert tracked_a["op_id"] == "sync_run_a_0001"
        assert tracked_a["status"] == "ok"
        assert tracked_a["result"]["added"] == 2

        # 4. 查询不存在的 op_id -> found=False，绝不把 B 冒充为该次结果
        r_missing = client.get(
            "/api/admin/ops/status",
            params={"sync_op_id": "sync_missing_9999"},
            headers=auth_headers,
        )
        assert r_missing.status_code == 200
        tracked_missing = r_missing.json()["sync"]["tracked"]
        assert tracked_missing["found"] is False
        assert tracked_missing["running"] is False
        assert tracked_missing["status"] == "not_found"

    main_mod._reset_admin_ops_state()


def test_ai_base_url_strips_chat_completions_suffix_and_preserves_target_identity(tmp_path, monkeypatch):
    from app import admin_store as admin_store_mod
    from app.admin_store import (
        AdminValidationError,
        _normalize_target_url,
        save_ai_settings,
        test_ai_connection,
        validate_ai_base_url,
    )

    db_path = _setup_env(tmp_path, monkeypatch, db_name="ai_url_strip.db", public_mode="0", admin_token="")

    # 1. 自动剥离末尾 /chat/completions（含大小写与多余尾斜杠）
    assert validate_ai_base_url("https://api.deepseek.com/chat/completions/") == "https://api.deepseek.com"
    assert validate_ai_base_url("https://api.openai.com/v1/CHAT/COMPLETIONS///") == "https://api.openai.com/v1"
    assert validate_ai_base_url("https://open.bigmodel.cn/api/paas/v4/chat/completions") == "https://open.bigmodel.cn/api/paas/v4"
    assert _normalize_target_url("https://api.deepseek.com") == _normalize_target_url(
        "https://api.deepseek.com/chat/completions/"
    )

    # 2. 原有安全限制绝不放松（HTTPS、私网、userinfo、query/fragment）
    for bad_url in (
        "http://api.deepseek.com/chat/completions",
        "https://127.0.0.1/v1/chat/completions",
        "https://user:pass@api.deepseek.com/chat/completions",
        "https://api.deepseek.com/chat/completions?foo=1",
        "https://api.deepseek.com/chat/completions#frag",
    ):
        with pytest.raises(AdminValidationError):
            validate_ai_base_url(bad_url)

    # 3. 与裸 Base URL 视为同一目标，不误判为换址；真正换址仍严格拒绝复用旧密钥
    saved = save_ai_settings(
        {
            "enabled": True,
            "base_url": "https://api.deepseek.com",
            "api_key": "sk-deepseek-secret-9999",
            "model": "deepseek-chat",
            "timeout_seconds": 15.0,
        },
        db_path=db_path,
    )
    assert saved["base_url"] == "https://api.deepseek.com"

    # 粘贴带 /chat/completions 尾缀保存且未重填 Key -> 视为同一目标，自动规范化且保留原密钥
    saved_again = save_ai_settings(
        {
            "enabled": True,
            "base_url": "https://api.deepseek.com/chat/completions/",
            "model": "deepseek-chat",
            "timeout_seconds": 20.0,
        },
        db_path=db_path,
    )
    assert saved_again["base_url"] == "https://api.deepseek.com"
    assert saved_again["has_api_key"] is True

    # 测试连通性传入带 /chat/completions 尾缀且未重填 Key -> 正常复用已保存密钥且目标 URL 已规范化
    captured_urls: list[str] = []

    def _fake_post(*, base_url, api_key, payload, timeout_seconds, max_bytes):
        captured_urls.append(base_url)
        assert api_key == "sk-deepseek-secret-9999"
        return {"choices": [{"message": {"content": "pong"}}]}, 12

    monkeypatch.setattr(admin_store_mod, "post_ai_chat_completion", _fake_post)
    res_test = test_ai_connection(
        {"base_url": "https://api.deepseek.com/CHAT/COMPLETIONS/", "model": "deepseek-chat"},
        db_path=db_path,
    )
    assert res_test["ok"] is True
    assert captured_urls == ["https://api.deepseek.com"]

    # 真正切换到其他服务商且未传新 Key -> 依然拒绝复用旧密钥
    with pytest.raises(AdminValidationError):
        save_ai_settings(
            {
                "enabled": True,
                "base_url": "https://api.openai.com/v1/chat/completions",
                "model": "gpt-4o-mini",
            },
            db_path=db_path,
        )


def test_ai_test_connection_max_tokens_32_and_reasoning_model_omits_temperature(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from app import admin_store as admin_store_mod
    from app import parser as parser_mod
    from app.admin_store import (
        is_openai_nextgen_gpt_model,
        is_openai_o_series_model,
        is_reasoning_model,
        save_ai_settings,
        supports_reasoning_effort_none,
        test_ai_connection,
    )

    db_path = _setup_env(tmp_path, monkeypatch, db_name="ai_reasoning.db", public_mode="0", admin_token="")

    assert is_openai_o_series_model("o1") is True
    assert is_openai_o_series_model("o3-mini") is True
    assert is_openai_o_series_model("o4-mini") is True
    assert is_openai_o_series_model("openai/o3-mini") is True
    assert is_openai_o_series_model("gpt-6-luna") is False
    assert is_openai_nextgen_gpt_model("gpt-6-luna") is True
    assert is_openai_nextgen_gpt_model("gpt-6.2-sol") is True
    assert is_openai_nextgen_gpt_model("gpt-6.2-astra") is True
    assert is_openai_nextgen_gpt_model("openai/gpt-6-luna") is True
    assert is_openai_nextgen_gpt_model("gpt-5-mini") is True
    assert is_openai_nextgen_gpt_model("gpt-4o-mini") is False
    assert supports_reasoning_effort_none("gpt-6-luna") is True
    assert supports_reasoning_effort_none("openai/gpt-6-luna") is True
    assert supports_reasoning_effort_none("gpt-6.2-sol") is False
    assert supports_reasoning_effort_none("gpt-6.2-astra") is False
    assert supports_reasoning_effort_none("gpt-5-mini") is False
    assert is_reasoning_model("deepseek-reasoner") is True
    assert is_reasoning_model("deepseek-ai/DeepSeek-R1") is True
    assert is_reasoning_model("deepseek-flash") is False
    assert is_reasoning_model("gpt-6-luna") is False

    # 1. 用真实 OpenAI 地址测试 o3-mini / o4-mini / gpt-6-luna / gpt-6.2-sol：
    #    - 出现 max_tokens 或 temperature 一律 400；
    #    - gpt-6-luna 必须带 reasoning_effort='none'；
    #    - gpt-6.2-sol 若带 reasoning_effort='none' 直接 400
    _mock_dns(monkeypatch, ["104.18.6.192"])
    strict_captured: list[dict] = []

    class _StrictOpenAIResp:
        def __init__(self, status_code: int, body: dict):
            self.status_code = status_code
            self._raw = json.dumps(body).encode("utf-8")

        def iter_bytes(self):
            yield self._raw

    class _StrictOpenAIClient:
        @contextmanager
        def stream(self, method, url, headers=None, json=None, timeout=None):
            strict_captured.append({"url": url, "json": dict(json or {})})
            req_json = json or {}
            if "max_tokens" in req_json or "temperature" in req_json:
                yield _StrictOpenAIResp(400, {"error": {"message": "unsupported param"}})
                return
            if req_json.get("max_completion_tokens") != 32:
                yield _StrictOpenAIResp(400, {"error": {"message": "missing max_completion_tokens"}})
                return
            model_s = str(req_json.get("model", ""))
            if model_s == "gpt-6-luna" and req_json.get("reasoning_effort") != "none":
                yield _StrictOpenAIResp(400, {"error": {"message": "missing reasoning_effort=none"}})
                return
            if model_s == "gpt-6.2-sol" and "reasoning_effort" in req_json:
                yield _StrictOpenAIResp(400, {"error": {"message": "reasoning_effort=none rejected for gpt-6.2-sol"}})
                return
            yield _StrictOpenAIResp(200, {"choices": [{"message": {"content": "pong"}}]})

    monkeypatch.setattr(parser_mod, "_get_llm_client", lambda: _StrictOpenAIClient())
    for o_model in ("o3-mini", "o4-mini"):
        res_o = test_ai_connection(
            {
                "base_url": "https://api.openai.com/v1",
                "api_key": "sk-openai-strict",
                "model": o_model,
            },
            db_path=db_path,
        )
        assert res_o["ok"] is True
        assert res_o["message"] == "连接成功，模型已返回有效响应"
        last_sent = strict_captured[-1]["json"]
        assert strict_captured[-1]["url"] == "https://api.openai.com/v1/chat/completions"
        assert last_sent["max_completion_tokens"] == 32
        assert "max_tokens" not in last_sent
        assert "temperature" not in last_sent

    res_g6 = test_ai_connection(
        {
            "base_url": "https://api.openai.com/v1",
            "api_key": "sk-openai-gpt6",
            "model": "gpt-6-luna",
        },
        db_path=db_path,
    )
    assert res_g6["ok"] is True
    assert res_g6["message"] == "连接成功，模型已返回有效响应"
    last_g6 = strict_captured[-1]["json"]
    assert last_g6["reasoning_effort"] == "none"
    assert last_g6["max_completion_tokens"] == 32
    assert "max_tokens" not in last_g6
    assert "temperature" not in last_g6

    res_sol = test_ai_connection(
        {
            "base_url": "https://api.openai.com/v1",
            "api_key": "sk-openai-sol",
            "model": "gpt-6.2-sol",
        },
        db_path=db_path,
    )
    assert res_sol["ok"] is True
    assert res_sol["message"] == "连接成功，模型已返回有效响应"
    last_sol = strict_captured[-1]["json"]
    assert last_sol["max_completion_tokens"] == 32
    assert "reasoning_effort" not in last_sol
    assert "max_tokens" not in last_sol
    assert "temperature" not in last_sol

    # 2. DeepSeek 官方域名 + deepseek-flash / deepseek-v4-pro 显式附带 thinking.type=disabled；
    #    同时验证返回空正文 / 空 choices 时 test_ai_connection 判 ok=False
    captured_payloads: list[dict] = []
    next_response_body: dict = {"choices": [{"message": {"content": '{"vendor": "DMIT"}'}}]}

    def _fake_post(*, base_url, api_key, payload, timeout_seconds, max_bytes):
        captured_payloads.append(dict(payload))
        return next_response_body, 15

    monkeypatch.setattr(admin_store_mod, "post_ai_chat_completion", _fake_post)
    monkeypatch.setattr(parser_mod, "post_ai_chat_completion", _fake_post)

    for ds_model in ("deepseek-flash", "deepseek-v4-pro"):
        r_ds = test_ai_connection(
            {
                "base_url": "https://api.deepseek.com",
                "api_key": "sk-test-deepseek",
                "model": ds_model,
            },
            db_path=db_path,
        )
        assert r_ds["ok"] is True
        assert captured_payloads[-1]["max_tokens"] == 32
        assert captured_payloads[-1]["temperature"] == 0
        assert captured_payloads[-1]["thinking"] == {"type": "disabled"}

    # 空正文或缺少 choices 时必须返回 ok=False，不得误报可用
    for empty_resp in (
        {"choices": [{"message": {"content": ""}}]},
        {"choices": [{"message": {"content": "   "}}]},
        {"choices": []},
        {"id": "no-choices"},
    ):
        next_response_body = empty_resp
        r_empty = test_ai_connection(
            {
                "base_url": "https://api.deepseek.com",
                "api_key": "sk-test-empty",
                "model": "deepseek-flash",
            },
            db_path=db_path,
        )
        assert r_empty["ok"] is False
        assert "未返回有效正文" in r_empty["message"]

    next_response_body = {"choices": [{"message": {"content": '{"vendor": "DMIT"}'}}]}

    # 3. _refine_with_llm：DeepSeek 官方 deepseek-flash 带 thinking disabled + temperature=0.1；
    #    OpenAI o3-mini 省略 temperature
    save_ai_settings(
        {
            "enabled": True,
            "base_url": "https://api.deepseek.com",
            "api_key": "sk-test-refine-ds",
            "model": "deepseek-flash",
            "timeout_seconds": 15.0,
        },
        db_path=db_path,
    )
    dummy_post = {"post_id": "p_r1", "title": "出大妈机", "description": "溢价100", "category": "trade"}
    dummy_rule = {
        "post_id": "p_r1",
        "creator": "u",
        "direction": "sell",
        "asset_type": "vps",
        "vendor": "DMIT",
        "sku_key": "dmit:general",
        "sku_label": "DMIT 通用机型",
        "region": "",
        "price_mode": "premium",
        "ask_price_cny": None,
        "renew_price": None,
        "renew_currency": None,
        "billing_cycle": None,
        "expire_date": None,
        "residual_value_cny": None,
        "net_premium_cny": 100.0,
        "transfer_type": "",
        "parse_source": "rules",
        "confidence": 0.65,
        "pub_date": "2026-05-01T10:00:00+00:00",
        "is_demo": 0,
    }
    parser_mod._refine_with_llm(dummy_post, dummy_rule, db_path=db_path)
    assert captured_payloads[-1]["temperature"] == 0.1
    assert captured_payloads[-1]["thinking"] == {"type": "disabled"}

    save_ai_settings(
        {
            "enabled": True,
            "base_url": "https://api.openai.com/v1",
            "api_key": "sk-test-refine-oa",
            "model": "o3-mini",
            "timeout_seconds": 15.0,
        },
        db_path=db_path,
    )
    parser_mod._refine_with_llm(dummy_post, dummy_rule, db_path=db_path)
    assert "temperature" not in captured_payloads[-1]
    assert "thinking" not in captured_payloads[-1]

    save_ai_settings(
        {
            "enabled": True,
            "base_url": "https://api.openai.com/v1",
            "model": "gpt-6-luna",
            "timeout_seconds": 15.0,
        },
        db_path=db_path,
    )
    parser_mod._refine_with_llm(dummy_post, dummy_rule, db_path=db_path)
    assert captured_payloads[-1]["reasoning_effort"] == "none"
    assert "temperature" not in captured_payloads[-1]
    assert "max_tokens" not in captured_payloads[-1]

    save_ai_settings(
        {
            "enabled": True,
            "base_url": "https://api.openai.com/v1",
            "model": "gpt-6.2-sol",
            "timeout_seconds": 15.0,
        },
        db_path=db_path,
    )
    parser_mod._refine_with_llm(dummy_post, dummy_rule, db_path=db_path)
    assert "reasoning_effort" not in captured_payloads[-1]
    assert "temperature" not in captured_payloads[-1]
    assert "max_tokens" not in captured_payloads[-1]


def test_admin_notify_endpoints_auth_and_crud(tmp_path, monkeypatch):
    _setup_env(tmp_path, monkeypatch, db_name="admin_notify.db", public_mode="1", admin_token="")
    monkeypatch.setenv("ADMIN_AUTO_BOOTSTRAP", "0")
    _mock_dns(monkeypatch, ["93.184.216.34"])

    with TestClient(app) as client:
        # 1. 公开模式未配置 ADMIN_TOKEN -> 403
        assert client.get("/api/admin/settings/notify").status_code == 403
        assert client.put("/api/admin/settings/notify", json={"enabled": True}).status_code == 403
        assert client.post("/api/admin/settings/notify/test", json={"channel": "webhook"}).status_code == 403
        assert client.get("/api/admin/notify/logs").status_code == 403

        # 2. 配置 ADMIN_TOKEN 后无令牌 -> 401，携带正确令牌 -> 200
        monkeypatch.setenv("ADMIN_TOKEN", "notify-admin-tok")
        assert client.get("/api/admin/settings/notify").status_code == 401
        assert client.get("/api/admin/notify/logs").status_code == 401

        headers = {"Authorization": "Bearer notify-admin-tok"}
        r_get = client.get("/api/admin/settings/notify", headers=headers)
        assert r_get.status_code == 200
        assert r_get.json()["enabled"] is False

        # 私网 URL 保存返回 422
        r_ssrf = client.put(
            "/api/admin/settings/notify",
            headers=headers,
            json={"enabled": True, "channels": {"webhook": {"enabled": True, "url": "http://127.0.0.1:9000/hook"}}},
        )
        assert r_ssrf.status_code == 422

        # 正常保存并脱敏返回
        r_put = client.put(
            "/api/admin/settings/notify",
            headers=headers,
            json={
                "enabled": True,
                "channels": {
                    "webhook": {
                        "enabled": True,
                        "url": "https://hooks.example.com/radar",
                        "bearer_token": "tok-super-secret-4321",
                    }
                },
                "rules": {
                    "alert_types": ["bargain_drop", "price_spike"],
                    "min_severity": "medium",
                    "max_per_round": 8,
                    "quiet_hours_enabled": False,
                    "quiet_hours_start": "23:00",
                    "quiet_hours_end": "08:00",
                    "custom_subscriptions": [],
                },
            },
        )
        assert r_put.status_code == 200
        data = r_put.json()
        assert data["enabled"] is True
        assert "url" not in data["channels"]["webhook"]
        assert data["channels"]["webhook"]["has_url"] is True
        assert data["channels"]["webhook"]["url_masked"] == "https://hooks.example.com/****"
        assert data["channels"]["webhook"]["has_bearer_token"] is True
        assert "tok-super-secret-4321" not in json.dumps(data)

        # 日志接口正常返回
        r_logs = client.get("/api/admin/notify/logs?limit=20", headers=headers)
        assert r_logs.status_code == 200
        assert r_logs.json() == {"items": []}


def test_route_b_admin_endpoints_ai_usage_parser_quality_sandbox_and_targeted_reparse(tmp_path, monkeypatch):
    from sqlalchemy import func

    db_path = _setup_env(tmp_path, monkeypatch, db_name="route_b_admin.db", public_mode="1", admin_token="route-b-secret")
    _mock_dns(monkeypatch, ["93.184.216.34"])

    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "rb1",
                    "creator": "u1",
                    "category": "trade",
                    "pub_date": "2026-06-10T10:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 溢价120出",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-rb1-1",
                },
                {
                    "post_id": "rb2",
                    "creator": "u2",
                    "category": "trade",
                    "pub_date": "2026-06-11T10:00:00+00:00",
                    "title": "【出】DMIT 未知神秘款 私聊",
                    "description": "大妈老机器",
                    "link": "https://www.nodeseek.com/post-rb2-1",
                },
                {
                    "post_id": "rb3",
                    "creator": "u3",
                    "category": "trade",
                    "pub_date": "2026-06-12T10:00:00+00:00",
                    "title": "【出】极光云 AuroraX1 99元出 VPS小鸡",
                    "description": "三网直连小鸡",
                    "link": "https://www.nodeseek.com/post-rb3-1",
                },
            ],
            is_demo=0,
            allow_llm=False,
        )

    headers = {"Authorization": "Bearer route-b-secret"}
    with TestClient(app) as client:
        # 1. 新接口全部严格鉴权（未带令牌返回 401）
        assert client.get("/api/admin/ai/usage").status_code == 401
        assert client.get("/api/admin/parser/quality").status_code == 401
        assert client.post("/api/admin/parser/test", json={"title": "test"}).status_code == 401

        # 2. AI 新配置字段（json_mode / max_calls_per_round / max_calls_per_day）保存与校验 + 清除降级缓存
        admin_store.mark_llm_json_mode_unsupported("https://api.example.com/v1", "gpt-4o-mini")
        assert admin_store.is_llm_json_mode_unsupported("https://api.example.com/v1", "gpt-4o-mini") is True

        r_ai_put = client.put(
            "/api/admin/settings/ai",
            headers=headers,
            json={
                "enabled": True,
                "base_url": "https://api.example.com/v1",
                "api_key": "sk-route-b-9999",
                "model": "gpt-4o-mini",
                "timeout_seconds": 18,
                "json_mode": "on",
                "max_calls_per_round": 15,
                "max_calls_per_day": 150,
            },
        )
        assert r_ai_put.status_code == 200
        ai_data = r_ai_put.json()
        assert ai_data["json_mode"] == "on"
        assert ai_data["max_calls_per_round"] == 15
        assert ai_data["max_calls_per_day"] == 150
        # save_ai_settings 后进程内 JSON Mode 降级缓存已清除
        assert admin_store.is_llm_json_mode_unsupported("https://api.example.com/v1", "gpt-4o-mini") is False

        # 非法配额/枚举拦截 422
        assert (
            client.put(
                "/api/admin/settings/ai",
                headers=headers,
                json={"enabled": True, "json_mode": "invalid"},
            ).status_code
            == 422
        )
        assert (
            client.put(
                "/api/admin/settings/ai",
                headers=headers,
                json={"enabled": True, "max_calls_per_round": 999},
            ).status_code
            == 422
        )

        # 3. GET /api/admin/ai/usage
        r_usage = client.get("/api/admin/ai/usage?days=7", headers=headers)
        assert r_usage.status_code == 200
        u_data = r_usage.json()
        assert u_data["days"] == 7
        assert u_data["limits"]["json_mode"] == "on"
        assert u_data["limits"]["max_calls_per_round"] == 15
        assert u_data["limits"]["max_calls_per_day"] == 150
        assert len(u_data["daily"]) == 7

        # 4. GET /api/admin/parser/quality
        r_q = client.get("/api/admin/parser/quality?days=30&is_demo=0&issue=all&limit=20", headers=headers)
        assert r_q.status_code == 200
        q_data = r_q.json()
        assert q_data["funnel"]["total_posts"] == 3
        assert q_data["quality"]["concrete_sku_count"] == 1
        assert q_data["quality"]["general_count"] == 1
        assert q_data["quality"]["unknown_sku_count"] == 1
        assert {s["post_id"] for s in q_data["samples"]} == {"rb2", "rb3"}

        # 5. POST /api/admin/parser/test（空白标题 422；正常测试纯只读无副作用）
        assert client.post("/api/admin/parser/test", headers=headers, json={"title": "   "}).status_code == 422
        r_sb = client.post(
            "/api/admin/parser/test",
            headers=headers,
            json={
                "title": "【已出】DMIT LAX.EB.WEE 溢价130",
                "description": "",
                "category": "trade",
                "allow_llm": False,
            },
        )
        assert r_sb.status_code == 200
        sb_data = r_sb.json()
        assert sb_data["is_trade_post"] is True
        assert sb_data["result"]["sku_key"] == "dmit:lax-eb-wee"
        assert sb_data["result"]["direction"] == "sell"
        assert sb_data["result"]["trade_status"] == "closed"
        assert sb_data["trace"]["vendor"]["matched"] == "DMIT"
        # 验证沙箱未往 raw_posts / trade_records 写入新记录
        with get_conn(db_path) as conn:
            assert conn.execute(select(func.count()).select_from(trade_records)).scalar_one() == 3

        # 6. POST /api/admin/reparse 定向参数透传（scope="unknown" 仅扫 rb3）
        r_rep = client.post(
            "/api/admin/reparse",
            headers=headers,
            json={"allow_llm": False, "is_demo": 0, "scope": "unknown", "days": 30, "limit": 10},
        )
        assert r_rep.status_code == 200
        rep_data = r_rep.json()
        assert rep_data["scope"] == "unknown"
        assert rep_data["total"] == 1
        assert rep_data["applied"] == 1


def test_admin_dynamic_fx_and_non_vps_keywords_lifecycle(tmp_path, monkeypatch):
    from sqlalchemy.exc import OperationalError
    from app import admin_store as admin_store_mod
    from app.admin_store import (
        FX_SETTINGS_KEY,
        NON_VPS_KEYWORDS_KEY,
        get_effective_vendor_catalog_with_revision,
        invalidate_fx_rates_cache,
        invalidate_vendor_catalog_cache,
    )
    from app.db import app_settings, dialect_insert
    from app.parser import parse_trade_post

    db_path = tmp_path / "admin_fx_nvk.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", "0")
    monkeypatch.setenv("ADMIN_TOKEN", "secret-token-c2")
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "0")
    dispose_all_engines()
    api_cache.clear()
    init_db(db_path)

    headers = {"Authorization": "Bearer secret-token-c2"}

    with TestClient(app) as client:
        # 1. 未鉴权拒绝
        assert client.get("/api/admin/settings/fx").status_code == 401
        assert client.get("/api/admin/settings/non-vps-keywords").status_code == 401

        # 2. 初始默认汇率与过滤词读取
        r_fx0 = client.get("/api/admin/settings/fx", headers=headers)
        assert r_fx0.status_code == 200
        fx0 = r_fx0.json()
        assert fx0["source"] in {"default", "env"}
        assert fx0["rates"]["CNY"] == 1.0

        rev_before, _ = get_effective_vendor_catalog_with_revision(db_path=db_path)

        # 3. 汇率参数边界校验（bool / 未知币种 / 超出范围 / 修改 CNY != 1 均 422）
        bad_payloads = [
            {"rates": {"USD": True, "CAD": 5.2, "EUR": 7.8, "HKD": 0.9, "JPY": 0.05}},
            {"rates": {"USD": 7.0, "CAD": 5.2, "EUR": 7.8, "HKD": 0.9, "JPY": 0.05, "BTC": 50.0}},
            {"rates": {"USD": 0.0001, "CAD": 5.2, "EUR": 7.8, "HKD": 0.9, "JPY": 0.05}},
            {"rates": {"USD": 150.0, "CAD": 5.2, "EUR": 7.8, "HKD": 0.9, "JPY": 0.05}},
            {"rates": {"CNY": 2.0, "USD": 7.0, "CAD": 5.2, "EUR": 7.8, "HKD": 0.9, "JPY": 0.05}},
        ]
        for bp in bad_payloads:
            assert client.put("/api/admin/settings/fx", headers=headers, json=bp).status_code == 422

        # 4. 保存自定义汇率 -> revision 递增且 parse_trade_post 立即按新汇率换算
        r_fx_save = client.put(
            "/api/admin/settings/fx",
            headers=headers,
            json={"rates": {"USD": 8.0, "CAD": 5.5, "EUR": 8.5, "HKD": 0.95, "JPY": 0.05}},
        )
        assert r_fx_save.status_code == 200
        assert r_fx_save.json()["source"] == "db"
        assert r_fx_save.json()["rates"]["USD"] == 8.0

        rev_after_fx, _ = get_effective_vendor_catalog_with_revision(db_path=db_path)
        assert rev_after_fx > rev_before

        parsed_usd = parse_trade_post(
            {
                "post_id": "fx-live-1",
                "creator": "seller_fx",
                "category": "trade",
                "pub_date": "2026-04-01T00:00:00+00:00",
                "title": "【出】DMIT LAX.EB.WEE 溢价10刀出",
                "description": "",
            },
            allow_llm=False,
            db_path=db_path,
        )
        assert parsed_usd is not None
        assert parsed_usd["net_premium_cny"] == 80.0

        # 5. 一键恢复默认汇率 -> parse_trade_post 回到默认汇率 (7.25)
        r_fx_reset = client.post("/api/admin/settings/fx/reset", headers=headers)
        assert r_fx_reset.status_code == 200
        assert r_fx_reset.json()["source"] in {"default", "env"}
        parsed_default = parse_trade_post(
            {
                "post_id": "fx-live-2",
                "creator": "seller_fx",
                "category": "trade",
                "pub_date": "2026-04-01T00:00:00+00:00",
                "title": "【出】DMIT LAX.EB.WEE 溢价10刀出",
                "description": "",
            },
            allow_llm=False,
            db_path=db_path,
        )
        assert parsed_default is not None
        assert parsed_default["net_premium_cny"] == 72.5

        # 6. 非 VPS 过滤词校验边界与热生效（含允许保存空数组 []）
        assert (
            client.put(
                "/api/admin/settings/non-vps-keywords",
                headers=headers,
                json={"keywords": ["bad\x00word"]},
            ).status_code
            == 422
        )
        assert (
            client.put(
                "/api/admin/settings/non-vps-keywords",
                headers=headers,
                json={"keywords": [f"kw{i}" for i in range(301)]},
            ).status_code
            == 422
        )

        # 保存新自定义非 VPS 过滤词 -> 立即拦截
        r_nvk_save = client.put(
            "/api/admin/settings/non-vps-keywords",
            headers=headers,
            json={"keywords": ["  CustomGadget  ", "customgadget", "茶具套装"]},
        )
        assert r_nvk_save.status_code == 200
        assert r_nvk_save.json()["keywords"] == ["customgadget", "茶具套装"]
        assert r_nvk_save.json()["source"] == "db"

        rec_blocked = parse_trade_post(
            {
                "post_id": "nvk-1",
                "creator": "u_nvk",
                "category": "trade",
                "pub_date": "2026-04-01T00:00:00+00:00",
                "title": "【出】限量茶具套装 明盘300元",
                "description": "全新未拆",
            },
            allow_llm=False,
            db_path=db_path,
        )
        assert rec_blocked is not None
        assert rec_blocked["asset_type"] == "non_vps"

        # 显式保存空数组 []
        r_nvk_empty = client.put(
            "/api/admin/settings/non-vps-keywords",
            headers=headers,
            json={"keywords": []},
        )
        assert r_nvk_empty.status_code == 200
        assert r_nvk_empty.json()["keywords"] == []
        assert r_nvk_empty.json()["source"] == "db"

        # 一键恢复默认
        r_nvk_reset = client.post("/api/admin/settings/non-vps-keywords/reset", headers=headers)
        assert r_nvk_reset.status_code == 200
        assert r_nvk_reset.json()["source"] == "default"
        assert len(r_nvk_reset.json()["keywords"]) > 0

        # 7. source="error" 降级测试（损坏 JSON 时安全回退默认且标记 source="error"）
        with get_conn(db_path) as conn:
            for k in (FX_SETTINGS_KEY, NON_VPS_KEYWORDS_KEY):
                stmt = dialect_insert(conn, app_settings).values(
                    key=k, value_json="{corrupted_json", updated_at="2026-04-01T00:00:00+00:00"
                )
                stmt = stmt.on_conflict_do_update(
                    index_elements=["key"],
                    set_={"value_json": stmt.excluded.value_json},
                )
                conn.execute(stmt)
        invalidate_fx_rates_cache()
        invalidate_vendor_catalog_cache()
        assert client.get("/api/admin/settings/fx", headers=headers).json()["source"] == "error"
        assert client.get("/api/admin/settings/non-vps-keywords", headers=headers).json()["source"] == "error"

        # 8. DB 写异常映射为 HTTP 503（不泄内部 SQL 错误）
        def _boom_write(*args, **kwargs):
            raise OperationalError("SELECT 1", {}, Exception("sensitive_sql_error"))

        monkeypatch.setattr(admin_store_mod, "get_write_conn", _boom_write)
        r_503_fx = client.put(
            "/api/admin/settings/fx",
            headers=headers,
            json={"rates": {"USD": 7.3, "CAD": 5.2, "EUR": 7.8, "HKD": 0.93, "JPY": 0.048}},
        )
        assert r_503_fx.status_code == 503
        assert "sensitive_sql_error" not in r_503_fx.text

        r_503_nvk = client.put(
            "/api/admin/settings/non-vps-keywords",
            headers=headers,
            json={"keywords": ["test"]},
        )
        assert r_503_nvk.status_code == 503
        assert "sensitive_sql_error" not in r_503_nvk.text


def test_fx_overflow_env_inf_error_cache_guard_and_readback_status(tmp_path, monkeypatch):
    """P1-4 & P1-6：超大整数 10**400 校验 422/DB 降级 error、FX_USD_CNY=inf 回退默认、错误不缓存、写成功读回失败返回 write_committed=True。"""
    from app import admin_store as admin_store_mod
    from app.admin_store import FX_SETTINGS_KEY, invalidate_fx_rates_cache
    from app.config import DEFAULT_FX_RATES, get_fx_rates
    from app.db import app_settings, dialect_insert

    db_path = tmp_path / "fx_p14_p16.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", "0")
    monkeypatch.setenv("ADMIN_TOKEN", "tok-p14")
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "60")
    dispose_all_engines()
    api_cache.clear()
    init_db(db_path)

    headers = {"Authorization": "Bearer tok-p14"}

    # 1. 环境变量 inf / nan / 超范围必须安全回退默认值
    monkeypatch.setenv("FX_USD_CNY", "inf")
    monkeypatch.setenv("FX_EUR_CNY", "nan")
    monkeypatch.setenv("FX_CAD_CNY", "999999")
    rates_env = get_fx_rates()
    assert rates_env["USD"] == DEFAULT_FX_RATES["USD"]
    assert rates_env["EUR"] == DEFAULT_FX_RATES["EUR"]
    assert rates_env["CAD"] == DEFAULT_FX_RATES["CAD"]
    monkeypatch.delenv("FX_USD_CNY", raising=False)
    monkeypatch.delenv("FX_EUR_CNY", raising=False)
    monkeypatch.delenv("FX_CAD_CNY", raising=False)

    with TestClient(app) as client:
        # 2. 超大整数 10**400 提交返回 422（不抛 OverflowError 500）
        huge_int = 10**400
        r_huge = client.put(
            "/api/admin/settings/fx",
            headers={**headers, "Content-Type": "application/json"},
            content=f'{{"rates":{{"USD":{huge_int},"CAD":5.25,"EUR":7.85,"HKD":0.93,"JPY":0.048}}}}',
        )
        assert r_huge.status_code == 422

        # 3. DB 存入 10**400 时降级 source="error"，且 /api/calculator/meta 不写入 api_cache
        with get_conn(db_path) as conn:
            stmt = dialect_insert(conn, app_settings).values(
                key=FX_SETTINGS_KEY,
                value_json=f'{{"rates":{{"USD":{huge_int},"CAD":5.25,"EUR":7.85,"HKD":0.93,"JPY":0.048}}}}',
                updated_at="2026-06-10T00:00:00+00:00",
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["key"],
                set_={"value_json": stmt.excluded.value_json},
            )
            conn.execute(stmt)
        invalidate_fx_rates_cache()
        api_cache.clear()

        r_err_fx = client.get("/api/admin/settings/fx", headers=headers)
        assert r_err_fx.status_code == 200
        assert r_err_fx.json()["source"] == "error"

        r_calc_err = client.get("/api/calculator/meta")
        assert r_calc_err.status_code == 200
        assert r_calc_err.json()["fx_source"] == "error"
        assert len(api_cache) == 0

        # 4. P1-6：写入成功但读回失败返回 HTTP 200 + source="error" + write_committed=True（非 503）
        monkeypatch.setattr(
            admin_store_mod,
            "get_fx_settings_detail",
            lambda db_path=None: {
                "rates": dict(DEFAULT_FX_RATES),
                "defaults": dict(DEFAULT_FX_RATES),
                "source": "error",
                "updated_at": None,
            },
        )
        r_rb_fx = client.put(
            "/api/admin/settings/fx",
            headers=headers,
            json={"rates": {"USD": 7.35, "CAD": 5.25, "EUR": 7.85, "HKD": 0.93, "JPY": 0.048}},
        )
        assert r_rb_fx.status_code == 200
        assert r_rb_fx.json()["source"] == "error"
        assert r_rb_fx.json()["write_committed"] is True

        r_rb_fx_reset = client.post("/api/admin/settings/fx/reset", headers=headers)
        assert r_rb_fx_reset.status_code == 200
        assert r_rb_fx_reset.json()["source"] == "error"
        assert r_rb_fx_reset.json()["write_committed"] is True

        monkeypatch.setattr(
            admin_store_mod,
            "get_non_vps_keywords_detail",
            lambda db_path=None: {
                "keywords": ["礼品卡"],
                "defaults": ["礼品卡"],
                "source": "error",
                "updated_at": None,
            },
        )
        r_rb_nvk = client.put(
            "/api/admin/settings/non-vps-keywords",
            headers=headers,
            json={"keywords": ["测试词"]},
        )
        assert r_rb_nvk.status_code == 200
        assert r_rb_nvk.json()["source"] == "error"
        assert r_rb_nvk.json()["write_committed"] is True


def test_admin_account_bootstrap_env_rules_and_no_overwrite(tmp_path, monkeypatch, caplog):
    """环境变量首次启动引导：残缺跳过、仅空库创建、已存在绝不覆盖且密码哈希独立于 APP_SECRET_KEY。"""
    from app.admin_auth import (
        bootstrap_admin_from_env,
        get_admin_account,
        verify_admin_credentials,
    )
    from app.db import admin_accounts

    db_path = _setup_env(tmp_path, monkeypatch, db_name="bootstrap_auth.db", public_mode="1", admin_token="")

    # 1. 仅配置 ADMIN_USERNAME 未配置 ADMIN_PASSWORD：打 WARNING 跳过，不崩溃
    monkeypatch.setenv("ADMIN_USERNAME", "ops_admin")
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    caplog.clear()
    res_partial = bootstrap_admin_from_env(db_path=db_path)
    assert res_partial["status"] == "incomplete"
    assert get_admin_account(db_path=db_path) is None

    # 2. 同时配置合法账号密码，通过 FastAPI lifespan 自动引导创建
    monkeypatch.setenv("ADMIN_USERNAME", "ops_admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "InitPass#2026")
    with TestClient(app) as client:
        st = client.get("/api/admin/auth/status")
        assert st.status_code == 200
        assert st.headers.get("cache-control") == "private, no-store"
        data = st.json()
        assert data == {
            "public_mode": True,
            "admin_token_configured": False,
            "admin_account_configured": True,
            "authenticated": False,
            "auth_method": None,
            "username": None,
            "can_setup_account": False,
            "must_change_password": False,
        }
        # 未登录绝不泄露用户名
        assert "ops_admin" not in st.text

    # 验证落库为 scrypt 加盐哈希（绝不明文、不依赖 APP_SECRET_KEY）
    with get_conn(db_path) as conn:
        raw_row = conn.execute(select(admin_accounts).where(admin_accounts.c.id == 1)).mappings().first()
        assert raw_row is not None
        assert raw_row["username"] == "ops_admin"
        assert str(raw_row["password_hash"]).startswith("scrypt:16384:8:1$")
        assert "InitPass#2026" not in str(raw_row["password_hash"])

    assert verify_admin_credentials("ops_admin", "InitPass#2026", db_path=db_path) is not None

    # 3. 修改环境变量再次重启/引导：绝不覆盖已有密码与用户名
    monkeypatch.setenv("ADMIN_USERNAME", "attacker_admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "NewEnvPass#9999")
    res_skip = bootstrap_admin_from_env(db_path=db_path)
    assert res_skip["status"] == "skipped_existing"
    assert verify_admin_credentials("ops_admin", "InitPass#2026", db_path=db_path) is not None
    assert verify_admin_credentials("attacker_admin", "NewEnvPass#9999", db_path=db_path) is None


def test_admin_account_setup_anti_hijack_and_local_auto_session(tmp_path, monkeypatch):
    """防公网抢注（PUBLIC_MODE=1 匿名 /setup 403）+ 本地直通 /setup 自动签发 Cookie 并开启鉴权 + 重复创建 409。"""
    from app.admin_auth import ADMIN_SESSION_COOKIE_NAME

    _setup_env(tmp_path, monkeypatch, db_name="setup_flow.db", public_mode="1", admin_token="")
    monkeypatch.setenv("ADMIN_AUTO_BOOTSTRAP", "0")

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        # 1. PUBLIC_MODE=1 且未配 ADMIN_TOKEN：匿名 /setup 必须 403，且 status.can_setup_account=False
        st_pub = client.get("/api/admin/auth/status")
        assert st_pub.status_code == 200
        assert st_pub.json()["can_setup_account"] is False
        r_hijack = client.post(
            "/api/admin/auth/setup",
            json={"username": "hacker", "password": "StrongPassword!1"},
        )
        assert r_hijack.status_code == 403
        assert r_hijack.headers.get("cache-control") == "private, no-store"

        # 2. 切为本地模式免登录直通：can_setup_account=True，调用 /setup 创建账号并立即签发 HttpOnly Cookie
        monkeypatch.setenv("PUBLIC_MODE", "0")
        st_local = client.get("/api/admin/auth/status").json()
        assert st_local["authenticated"] is True
        assert st_local["auth_method"] == "local_bypass"
        assert st_local["can_setup_account"] is True

        r_setup = client.post(
            "/api/admin/auth/setup",
            headers={"X-Requested-With": "XMLHttpRequest"},
            json={"username": "local_boss", "password": "LocalSecret!2026"},
        )
        assert r_setup.status_code == 200
        assert r_setup.headers.get("cache-control") == "private, no-store"
        set_cookie_hdr = r_setup.headers.get("set-cookie", "")
        assert f"{ADMIN_SESSION_COOKIE_NAME}=" in set_cookie_hdr
        assert "httponly" in set_cookie_hdr.lower()
        assert "path=/api" in set_cookie_hdr.lower()
        assert "samesite=lax" in set_cookie_hdr.lower()
        assert r_setup.json() == {
            "public_mode": False,
            "admin_token_configured": False,
            "admin_account_configured": True,
            "authenticated": True,
            "auth_method": "session",
            "username": "local_boss",
            "can_setup_account": False,
            "must_change_password": False,
        }

        # 当前持有 Cookie 可直接访问受保护 GET 与带 CSRF 头的写接口
        assert client.get("/api/admin/settings/ai").status_code == 200
        assert (
            client.post(
                "/api/admin/auth/setup",
                headers={"X-Requested-With": "XMLHttpRequest"},
                json={"username": "second_admin", "password": "AnotherPassword!1"},
            ).status_code
            == 409
        )

    # 3. 新的无 Cookie 客户端在本地模式下也必须被 401 拦截（不能再免登录直通）
    with TestClient(app) as anon_client:
        st_anon = anon_client.get("/api/admin/auth/status").json()
        assert st_anon["admin_account_configured"] is True
        assert st_anon["authenticated"] is False
        assert st_anon["username"] is None
        assert st_anon["can_setup_account"] is False
        assert anon_client.get("/api/admin/settings/ai").status_code == 401
        assert anon_client.post("/api/sync").status_code == 401
        assert anon_client.post("/api/demo/load").status_code == 401

        # 兼容直接调用 _require_admin(x_admin_token=..., authorization=None)
        with pytest.raises(main_mod.HTTPException) as exc_direct:
            main_mod._require_admin(x_admin_token="wrong-token", authorization=None)
        assert exc_direct.value.status_code == 401


def test_admin_session_login_logout_expiry_change_password_and_rate_limit(tmp_path, monkeypatch):
    """登录/退出/会话过期/在线改密吊销旧会话/Token重置密码/共享失败限流桶。"""
    from app.admin_auth import ADMIN_SESSION_COOKIE_NAME, create_initial_admin, hash_session_token
    from app.db import admin_sessions
    from app.rate_limit import reset_rate_limiter

    db_path = _setup_env(tmp_path, monkeypatch, db_name="session_lifecycle.db", public_mode="1", admin_token="ops-tok-123")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "1")
    reset_rate_limiter()

    # 1. 未创建管理员前调用 /login 返回 400
    with TestClient(app) as client:
        r_no_acc = client.post(
            "/api/admin/auth/login",
            json={"username": "admin", "password": "AnyPassword!123"},
        )
        assert r_no_acc.status_code == 400
        assert r_no_acc.headers.get("cache-control") == "private, no-store"

    # 创建单管理员账号
    create_initial_admin("admin_user", "OldPass#2026!", db_path=db_path)

    # 2. 两台设备分别登录（两个独立 Session Cookie）
    with TestClient(app) as dev1, TestClient(app) as dev2:
        r_l1 = dev1.post(
            "/api/admin/auth/login",
            json={"username": "admin_user", "password": "OldPass#2026!"},
        )
        assert r_l1.status_code == 200
        assert r_l1.headers.get("cache-control") == "private, no-store"
        assert r_l1.json()["auth_method"] == "session"
        assert r_l1.json()["username"] == "admin_user"
        tok1 = dev1.cookies.get(ADMIN_SESSION_COOKIE_NAME)
        assert tok1

        # 数据库仅存 SHA-256 摘要，绝不落明文
        with get_conn(db_path) as conn:
            s_rows = conn.execute(select(admin_sessions.c.token_hash)).all()
            hashes = {r[0] for r in s_rows}
            assert hash_session_token(tok1) in hashes
            assert tok1 not in hashes

        r_l2 = dev2.post(
            "/api/admin/auth/login",
            json={"username": "admin_user", "password": "OldPass#2026!"},
        )
        assert r_l2.status_code == 200
        assert dev2.get("/api/admin/settings/ai").status_code == 200

        # 3. 在线改密：旧密码错误返回 401 且不踢出 dev1；正确旧密码则更新密码、吊销 dev2、为 dev1 签发新 Cookie
        r_bad_old = dev1.post(
            "/api/admin/auth/change-password",
            headers={"X-Requested-With": "XMLHttpRequest"},
            json={"current_password": "WrongOldPassword!", "new_password": "NewPass#2026!"},
        )
        assert r_bad_old.status_code == 401
        assert r_bad_old.headers.get("cache-control") == "private, no-store"
        assert dev1.get("/api/admin/settings/ai").status_code == 200

        r_chg = dev1.post(
            "/api/admin/auth/change-password",
            headers={"X-Requested-With": "XMLHttpRequest"},
            json={"current_password": "OldPass#2026!", "new_password": "NewPass#2026!"},
        )
        assert r_chg.status_code == 200
        assert r_chg.json()["sessions_revoked"] is True
        new_tok1 = dev1.cookies.get(ADMIN_SESSION_COOKIE_NAME)
        assert new_tok1 and new_tok1 != tok1

        # dev1 新 Cookie 立即生效，dev2 旧会话已被吊销返回 401
        assert dev1.get("/api/admin/settings/ai").status_code == 200
        assert dev2.get("/api/admin/settings/ai").status_code == 401

        # 4. 退出登录：Cookie 吊销 + 清除 Cookie，之后受保护接口返回 401
        r_out = dev1.post(
            "/api/admin/auth/logout",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert r_out.status_code == 200
        assert r_out.json() == {"authenticated": False}
        assert dev1.get("/api/admin/settings/ai").status_code == 401

        # 旧密码无法再登录，新密码可登录
        assert (
            dev1.post(
                "/api/admin/auth/login",
                json={"username": "admin_user", "password": "OldPass#2026!"},
            ).status_code
            == 401
        )
        r_relogin = dev1.post(
            "/api/admin/auth/login",
            json={"username": "admin_user", "password": "NewPass#2026!"},
        )
        assert r_relogin.status_code == 200

        # 5. 过期会话自动拒绝
        active_tok = dev1.cookies.get(ADMIN_SESSION_COOKIE_NAME)
        assert active_tok
        with get_conn(db_path) as conn:
            conn.execute(
                admin_sessions.update()
                .where(admin_sessions.c.token_hash == hash_session_token(active_tok))
                .values(expires_at="2000-01-01T00:00:00.000000+00:00")
            )
        assert dev1.get("/api/admin/settings/ai").status_code == 401

        # 6. ADMIN_TOKEN 与账号密码并存：Token 认证无需旧密码即可重置密码并吊销所有会话
        r_l3 = dev2.post(
            "/api/admin/auth/login",
            json={"username": "admin_user", "password": "NewPass#2026!"},
        )
        assert r_l3.status_code == 200
        assert dev2.get("/api/admin/settings/ai").status_code == 200

        with TestClient(app) as tok_client:
            tok_headers = {"Authorization": "Bearer ops-tok-123"}
            st_tok = tok_client.get("/api/admin/auth/status", headers=tok_headers).json()
            assert st_tok["authenticated"] is True
            assert st_tok["auth_method"] == "token"
            assert st_tok["username"] == "admin_user"
            assert st_tok["can_setup_account"] is False

            r_reset = tok_client.post(
                "/api/admin/auth/change-password",
                headers=tok_headers,
                json={"new_password": "TokenReset#2026!"},
            )
            assert r_reset.status_code == 200
            assert r_reset.json()["sessions_revoked"] is True

        # dev2 的旧会话已被 Token 重置吊销，且新密码生效
        assert dev2.get("/api/admin/settings/ai").status_code == 401
        assert (
            dev2.post(
                "/api/admin/auth/login",
                json={"username": "admin_user", "password": "TokenReset#2026!"},
            ).status_code
            == 200
        )

    # 7. 共享 admin_auth_fail 防爆破桶：混合 /login、/verify、伪造 Cookie 连续 10 次失败后第 11 次触发 429
    reset_rate_limiter()
    with TestClient(app, client=("198.51.100.88", 52000)) as brute:
        for _ in range(5):
            assert (
                brute.post(
                    "/api/admin/auth/login",
                    json={"username": "admin_user", "password": "WrongPassword!"},
                ).status_code
                == 401
            )
        brute.cookies.set(ADMIN_SESSION_COOKIE_NAME, "forged-invalid-cookie")
        for _ in range(3):
            assert brute.get("/api/admin/settings/ai").status_code == 401
        brute.cookies.clear()
        for _ in range(2):
            assert (
                brute.post(
                    "/api/admin/auth/verify",
                    headers={"X-Admin-Token": "wrong-tok"},
                ).status_code
                == 401
            )

        # 第 11 次即便传正确密码或正确 Token 均返回 429 + Retry-After + Cache-Control: no-store
        r_blk = brute.post(
            "/api/admin/auth/login",
            json={"username": "admin_user", "password": "TokenReset#2026!"},
        )
        assert r_blk.status_code == 429
        assert int(r_blk.headers["Retry-After"]) >= 1
        assert r_blk.headers.get("cache-control") == "private, no-store"


def test_admin_cookie_csrf_and_secure_flag_proxy_matrix(tmp_path, monkeypatch):
    """CSRF 校验（Cookie 写请求缺头/跨源 403、同源/显式白名单 200、Token 豁免）+ Cookie Secure 属性矩阵。"""
    from app.admin_auth import ADMIN_SESSION_COOKIE_NAME, create_initial_admin

    db_path = _setup_env(tmp_path, monkeypatch, db_name="csrf_secure.db", public_mode="1", admin_token="csrf-exempt-tok")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "0")
    create_initial_admin("sec_admin", "SecurePass#2026!", db_path=db_path)

    with TestClient(app, base_url="http://radar.local") as client:
        # 1. HTTP + SESSION_COOKIE_SECURE=auto → Secure 标志未设置
        monkeypatch.setenv("SESSION_COOKIE_SECURE", "auto")
        r_http = client.post(
            "/api/admin/auth/login",
            json={"username": "sec_admin", "password": "SecurePass#2026!"},
        )
        assert r_http.status_code == 200
        assert "secure" not in r_http.headers.get("set-cookie", "").lower()

        # 2. Cookie 写请求缺少 X-Requested-With → 403
        r_no_hdr = client.put(
            "/api/admin/settings/non-vps-keywords",
            json={"keywords": ["测试词"]},
        )
        assert r_no_hdr.status_code == 403

        # 3. Cookie 写请求跨源 Origin / Origin: null / 跨源 Referer → 403（即使 CORS_ALLOW_ORIGINS=*）
        monkeypatch.setenv("CORS_ALLOW_ORIGINS", "*")
        for bad_headers in (
            {"X-Requested-With": "XMLHttpRequest", "Origin": "https://evil.example.com"},
            {"X-Requested-With": "XMLHttpRequest", "Origin": "null"},
            {"X-Requested-With": "XMLHttpRequest", "Referer": "https://evil.example.com/attack.html"},
        ):
            r_bad = client.put(
                "/api/admin/settings/non-vps-keywords",
                headers=bad_headers,
                json={"keywords": ["测试词"]},
            )
            assert r_bad.status_code == 403

        # logout 也受 CSRF 保护
        assert client.post("/api/admin/auth/logout").status_code == 403
        assert (
            client.post(
                "/api/admin/auth/logout",
                headers={"X-Requested-With": "XMLHttpRequest", "Origin": "https://evil.example.com"},
            ).status_code
            == 403
        )

        # 4. 同源 Origin + X-Requested-With → 200
        r_same = client.put(
            "/api/admin/settings/non-vps-keywords",
            headers={"X-Requested-With": "XMLHttpRequest", "Origin": "http://radar.local"},
            json={"keywords": ["测试词"]},
        )
        assert r_same.status_code == 200

        # 5. 显式非 '*' 的 CORS_ALLOW_ORIGINS 白名单 + X-Requested-With → 200
        monkeypatch.setenv("CORS_ALLOW_ORIGINS", "https://console.example.com")
        r_cors_ok = client.put(
            "/api/admin/settings/non-vps-keywords",
            headers={"X-Requested-With": "XMLHttpRequest", "Origin": "https://console.example.com"},
            json={"keywords": ["白名单测试"]},
        )
        assert r_cors_ok.status_code == 200
        monkeypatch.setenv("CORS_ALLOW_ORIGINS", "*")

        # 6. ADMIN_TOKEN 头部鉴权豁免 CSRF（无 X-Requested-With 亦可正常写操作）
        r_tok_write = client.put(
            "/api/admin/settings/non-vps-keywords",
            headers={"Authorization": "Bearer csrf-exempt-tok"},
            json={"keywords": ["令牌写入"]},
        )
        assert r_tok_write.status_code == 200

        # 7. SESSION_COOKIE_SECURE=true / false 显式覆盖
        monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")
        r_force_true = client.post(
            "/api/admin/auth/login",
            json={"username": "sec_admin", "password": "SecurePass#2026!"},
        )
        assert "secure" in r_force_true.headers.get("set-cookie", "").lower()

        monkeypatch.setenv("SESSION_COOKIE_SECURE", "false")
        r_force_false = client.post(
            "/api/admin/auth/login",
            json={"username": "sec_admin", "password": "SecurePass#2026!"},
        )
        assert "secure" not in r_force_false.headers.get("set-cookie", "").lower()

    # 8. SESSION_COOKIE_SECURE=auto + TRUST_PROXY_HEADERS=1：可信代理 X-Forwarded-Proto=https → Secure=True；非可信代理 → False
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "auto")
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "1")
    monkeypatch.setenv("TRUSTED_PROXY_IPS", "127.0.0.0/8,::1/128")

    with TestClient(app, base_url="http://radar.example.com", client=("127.0.0.1", 53000)) as trusted_proxy:
        r_px_https = trusted_proxy.post(
            "/api/admin/auth/login",
            headers={"X-Forwarded-Proto": "https, http"},
            json={"username": "sec_admin", "password": "SecurePass#2026!"},
        )
        assert r_px_https.status_code == 200
        assert "secure" in r_px_https.headers.get("set-cookie", "").lower()
        # 可信代理透传 X-Forwarded-Proto: https 时，Origin: https://radar.example.com 判定为同源
        tok_https = r_px_https.cookies.get(ADMIN_SESSION_COOKIE_NAME)
        assert tok_https
        r_px_csrf = trusted_proxy.put(
            "/api/admin/settings/non-vps-keywords",
            headers={
                "Cookie": f"{ADMIN_SESSION_COOKIE_NAME}={tok_https}",
                "X-Forwarded-Proto": "https",
                "X-Requested-With": "XMLHttpRequest",
                "Origin": "https://radar.example.com",
            },
            json={"keywords": ["反代同源测试"]},
        )
        assert r_px_csrf.status_code == 200

    with TestClient(app, base_url="http://radar.example.com", client=("203.0.113.9", 53001)) as untrusted_proxy:
        r_untrusted = untrusted_proxy.post(
            "/api/admin/auth/login",
            headers={"X-Forwarded-Proto": "https"},
            json={"username": "sec_admin", "password": "SecurePass#2026!"},
        )
        assert r_untrusted.status_code == 200
        assert "secure" not in r_untrusted.headers.get("set-cookie", "").lower()


def test_admin_cli_init_status_and_reset_password(tmp_path, monkeypatch, capsys):
    """运维 CLI：init-admin / status / reset-password 及吊销会话、脱敏输出与错误退出码。"""
    from app import admin_cli
    from app.admin_auth import create_admin_session, get_admin_session, verify_admin_credentials

    db_path = _setup_env(tmp_path, monkeypatch, db_name="cli_auth.db", public_mode="1", admin_token="")

    # 1. 未初始化时 status 返回 0 且显示未初始化；reset-password 返回 1
    assert admin_cli.main(["status"]) == 0
    out0 = capsys.readouterr().out
    assert "未初始化" in out0

    assert admin_cli.main(["reset-password", "--password", "NewCliPass#2026"]) == 1
    capsys.readouterr()

    # 2. init-admin 使用 --password-env 成功创建，重复执行返回 1
    monkeypatch.setenv("TEST_INIT_PWD", "CliInitPass#2026")
    assert admin_cli.main(["init-admin", "--username", "cli_root", "--password-env", "TEST_INIT_PWD"]) == 0
    out_init = capsys.readouterr().out
    assert "cli_root" in out_init
    assert "CliInitPass#2026" not in out_init
    assert "scrypt:" not in out_init

    assert admin_cli.main(["init-admin", "--username", "cli_root", "--password", "AnotherPass#2026"]) == 1
    capsys.readouterr()

    # 3. 创建一个活跃会话，验证 status 输出活跃会话数且绝不打印密码/哈希
    raw_sess, _ = create_admin_session("cli_root", db_path=db_path)
    assert get_admin_session(raw_sess, db_path=db_path) is not None

    assert admin_cli.main(["status"]) == 0
    out_st = capsys.readouterr().out
    assert "已初始化" in out_st
    assert "cli_root" in out_st
    assert "当前活跃会话数: 1" in out_st
    assert "CliInitPass#2026" not in out_st
    assert "scrypt:" not in out_st

    # 4. reset-password 重置密码并强制吊销全部存量会话
    assert admin_cli.main(["reset-password", "--password", "CliResetPass#2026"]) == 0
    out_rst = capsys.readouterr().out
    assert "cli_root" in out_rst
    assert "CliResetPass#2026" not in out_rst
    assert "scrypt:" not in out_rst

    assert get_admin_session(raw_sess, db_path=db_path) is None
    assert verify_admin_credentials("cli_root", "CliInitPass#2026", db_path=db_path) is None
    assert verify_admin_credentials("cli_root", "CliResetPass#2026", db_path=db_path) is not None

    assert admin_cli.main(["status"]) == 0
    out_st2 = capsys.readouterr().out
    assert "当前活跃会话数: 0" in out_st2

    # 5. 非 TTY 环境未传 --password / --password-env 时明确报错退出，不挂死或回显
    class _NonTtyStdin:
        def isatty(self) -> bool:
            return False

    monkeypatch.setattr(admin_cli.sys, "stdin", _NonTtyStdin())
    assert admin_cli.main(["reset-password"]) == 1
    err_non_tty = capsys.readouterr().err
    assert "TTY" in err_non_tty or "--password-env" in err_non_tty


def test_admin_login_race_password_changed_mid_verify_rejects_session(tmp_path, monkeypatch):
    """P1-1: 验密通过后、签发会话写事务前若发生改密/重置，必须拒绝签发旧密码会话。"""
    from app import admin_auth
    from app.admin_auth import ADMIN_SESSION_COOKIE_NAME, change_admin_password, create_initial_admin
    from app.db import admin_sessions

    db_path = _setup_env(tmp_path, monkeypatch, db_name="race_login.db", public_mode="1", admin_token="")
    create_initial_admin("race_admin", "OldRacePass#1", db_path=db_path)

    orig_verify = admin_auth.verify_password
    injected = {"done": False}

    def _race_verify(password: str, stored_hash: str) -> bool:
        ok = orig_verify(password, stored_hash)
        if ok and not injected["done"] and password == "OldRacePass#1":
            injected["done"] = True
            # 模拟并发改密在 scrypt 验密完成后、签发会话写事务前提交
            change_admin_password(
                "OldRacePass#1",
                "NewRacePass#2",
                issue_new_session=False,
                db_path=db_path,
            )
        return ok

    monkeypatch.setattr(admin_auth, "verify_password", _race_verify)

    with TestClient(app) as client:
        r_race = client.post(
            "/api/admin/auth/login",
            json={"username": "race_admin", "password": "OldRacePass#1"},
        )
        assert r_race.status_code == 401
        assert injected["done"] is True
        assert not client.cookies.get(ADMIN_SESSION_COOKIE_NAME)

    with get_conn(db_path) as conn:
        rows = conn.execute(select(admin_sessions)).all()
        assert rows == []


def test_admin_local_setup_and_login_origin_csrf_guards(tmp_path, monkeypatch):
    """P1-2: local_bypass 调用 /setup 强制要求 X-Requested-With + 严格同源；Token 豁免；/login 校验 Origin。"""
    _setup_env(tmp_path, monkeypatch, db_name="setup_origin.db", public_mode="0", admin_token="")
    monkeypatch.setenv("CORS_ALLOW_ORIGINS", "https://allowed-cors.example.com")

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        # 1. local_bypass 缺少 X-Requested-With → 403
        assert (
            client.post(
                "/api/admin/auth/setup",
                json={"username": "local_adm", "password": "SetupPass#2026"},
            ).status_code
            == 403
        )
        # 2. local_bypass 跨源 Origin（即使命中 CORS_ALLOW_ORIGINS 白名单）→ 403（严格同源）
        assert (
            client.post(
                "/api/admin/auth/setup",
                headers={
                    "X-Requested-With": "XMLHttpRequest",
                    "Origin": "https://allowed-cors.example.com",
                },
                json={"username": "local_adm", "password": "SetupPass#2026"},
            ).status_code
            == 403
        )
        # 3. Origin: null → 403
        assert (
            client.post(
                "/api/admin/auth/setup",
                headers={
                    "X-Requested-With": "XMLHttpRequest",
                    "Origin": "null",
                },
                json={"username": "local_adm", "password": "SetupPass#2026"},
            ).status_code
            == 403
        )

    # 3.5. P1-2 收尾：DNS 重绑定防护（外部域名解析到 127.0.0.1，Host 与 Origin 同为外部域名仍必须 403，即使 CORS_ALLOW_ORIGINS=*）
    monkeypatch.setenv("CORS_ALLOW_ORIGINS", "*")
    with TestClient(app, base_url="http://evil.example.com") as rebind_client:
        r_rebind = rebind_client.post(
            "/api/admin/auth/setup",
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Origin": "http://evil.example.com",
            },
            json={"username": "rebind_adm", "password": "SetupPass#2026"},
        )
        assert r_rebind.status_code == 403
        assert "回环" in r_rebind.json()["detail"]

    monkeypatch.setenv("CORS_ALLOW_ORIGINS", "https://allowed-cors.example.com")
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        # 4. 严格同源回环主机 + X-Requested-With → 200
        r_ok = client.post(
            "/api/admin/auth/setup",
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Origin": "http://127.0.0.1:8000",
            },
            json={"username": "local_adm", "password": "SetupPass#2026"},
        )
        assert r_ok.status_code == 200

        # 5. /login 来源校验：非法/跨源 Origin → 403；同源、显式白名单、无 Origin → 200
        assert (
            client.post(
                "/api/admin/auth/login",
                headers={"Origin": "https://evil.example.com"},
                json={"username": "local_adm", "password": "SetupPass#2026"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/admin/auth/login",
                headers={"Origin": "null"},
                json={"username": "local_adm", "password": "SetupPass#2026"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/admin/auth/login",
                headers={"Origin": "https://allowed-cors.example.com"},
                json={"username": "local_adm", "password": "SetupPass#2026"},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/admin/auth/login",
                headers={"Origin": "http://127.0.0.1:8000"},
                json={"username": "local_adm", "password": "SetupPass#2026"},
            ).status_code
            == 200
        )

    # 6. 有效 ADMIN_TOKEN 调用 /setup 豁免 X-Requested-With 与严格同源/回环限制
    _setup_env(tmp_path, monkeypatch, db_name="setup_token_exempt.db", public_mode="1", admin_token="setup-tok-ok")
    with TestClient(app, base_url="http://evil.example.com") as tok_client:
        r_tok_setup = tok_client.post(
            "/api/admin/auth/setup",
            headers={
                "Authorization": "Bearer setup-tok-ok",
                "Origin": "https://other-origin.example.com",
            },
            json={"username": "tok_adm", "password": "TokSetupPass#2026"},
        )
        assert r_tok_setup.status_code == 200

    # 7. 显式非 '*' CORS_ALLOW_ORIGINS 完整源白名单下，同源非回环本地访问允许初始化
    _setup_env(tmp_path, monkeypatch, db_name="setup_explicit_origin.db", public_mode="0", admin_token="")
    monkeypatch.setenv("CORS_ALLOW_ORIGINS", "http://lan-radar.local:8000")
    with TestClient(app, base_url="http://lan-radar.local:8000") as lan_client:
        r_lan_ok = lan_client.post(
            "/api/admin/auth/setup",
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "Origin": "http://lan-radar.local:8000",
            },
            json={"username": "lan_adm", "password": "LanSetupPass#2026"},
        )
        assert r_lan_ok.status_code == 200


def test_admin_db_shared_rate_limit_cross_worker_and_session_cookie_exempt(tmp_path, monkeypatch):
    """P1-3: 跨 Worker 数据库共享原子预占防爆破 + 同 IP 密码爆破不误封已持有有效 Session Cookie 的合法管理员。"""
    from app.admin_auth import create_initial_admin
    from app.db import admin_auth_attempts
    from app.rate_limit import reset_rate_limiter

    db_path = _setup_env(tmp_path, monkeypatch, db_name="shared_rl.db", public_mode="1", admin_token="tok-p13")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "1")
    reset_rate_limiter()
    create_initial_admin("nat_admin", "GoodPass#2026!", db_path=db_path)

    shared_ip = ("198.51.100.77", 54000)
    with TestClient(app, client=shared_ip) as legit_client, TestClient(app, client=shared_ip) as attacker:
        # 1. 合法管理员正常登录，成功登录应释放预占记录（不残留失败计数）
        r_ok_login = legit_client.post(
            "/api/admin/auth/login",
            json={"username": "nat_admin", "password": "GoodPass#2026!"},
        )
        assert r_ok_login.status_code == 200
        with get_conn(db_path) as conn:
            assert conn.execute(select(admin_auth_attempts)).all() == []

        # 2. 同 NAT IP 下攻击者连续输错密码 10 次
        for _ in range(10):
            r_fail = attacker.post(
                "/api/admin/auth/login",
                json={"username": "nat_admin", "password": "WrongPass!"},
            )
            assert r_fail.status_code == 401

        # 3. 模拟另一 Uvicorn Worker（清空进程内存桶）：DB 共享表仍立即拦截第 11 次登录（429）
        reset_rate_limiter()
        r_cross_worker_blk = attacker.post(
            "/api/admin/auth/login",
            json={"username": "nat_admin", "password": "GoodPass#2026!"},
        )
        assert r_cross_worker_blk.status_code == 429
        assert int(r_cross_worker_blk.headers["Retry-After"]) >= 1

        # 4. 同一 IP 下已持有有效 Session Cookie 的合法管理员不受密码爆破 429 误封！
        st_legit = legit_client.get("/api/admin/auth/status")
        assert st_legit.status_code == 200
        assert st_legit.json()["authenticated"] is True
        assert st_legit.json()["auth_method"] == "session"
        assert legit_client.get("/api/admin/settings/ai").status_code == 200
        assert (
            legit_client.put(
                "/api/admin/settings/non-vps-keywords",
                headers={"X-Requested-With": "XMLHttpRequest"},
                json={"keywords": ["同IP合法会话放行"]},
            ).status_code
            == 200
        )

        # 5. 即使持有会话，尝试在被爆破封锁的 IP 上通过 change-password 爆破旧密码仍受 DB 共享预占拦截 429
        r_chg_blk = legit_client.post(
            "/api/admin/auth/change-password",
            headers={"X-Requested-With": "XMLHttpRequest"},
            json={"current_password": "WrongOldPassword!", "new_password": "BrandNew#2026!"},
        )
        assert r_chg_blk.status_code == 429


def test_admin_stale_token_falls_back_to_valid_session_except_verify(tmp_path, monkeypatch):
    """P1-4: 残留失效/错误 Authorization Bearer + 有效 Session Cookie 访问普通接口与 /status 自动回退会话，/verify 严格 401。"""
    from app.admin_auth import create_initial_admin

    db_path = _setup_env(tmp_path, monkeypatch, db_name="stale_tok_fallback.db", public_mode="1", admin_token="real-ops-token")
    create_initial_admin("fallback_admin", "FallBack#2026!", db_path=db_path)

    with TestClient(app) as client:
        r_login = client.post(
            "/api/admin/auth/login",
            json={"username": "fallback_admin", "password": "FallBack#2026!"},
        )
        assert r_login.status_code == 200

        stale_headers = {"Authorization": "Bearer stale-wrong-token"}

        # 1. /status 回退到有效 Session Cookie
        st = client.get("/api/admin/auth/status", headers=stale_headers)
        assert st.status_code == 200
        assert st.json()["authenticated"] is True
        assert st.json()["auth_method"] == "session"
        assert st.json()["username"] == "fallback_admin"

        # 2. 受保护只读接口回退到有效 Session Cookie
        assert client.get("/api/admin/settings/ai", headers=stale_headers).status_code == 200

        # 3. 受保护写接口回退到 Session Cookie 且照常执行 CSRF 校验
        assert (
            client.put(
                "/api/admin/settings/non-vps-keywords",
                headers=stale_headers,
                json={"keywords": ["缺CSRF头应403"]},
            ).status_code
            == 403
        )
        assert (
            client.put(
                "/api/admin/settings/non-vps-keywords",
                headers={**stale_headers, "X-Requested-With": "XMLHttpRequest"},
                json={"keywords": ["带CSRF头回退会话成功"]},
            ).status_code
            == 200
        )

        # 4. /api/admin/auth/verify 绝不回退到 Cookie，错误令牌必须 401
        assert (
            client.post(
                "/api/admin/auth/verify",
                headers={**stale_headers, "X-Requested-With": "XMLHttpRequest"},
            ).status_code
            == 401
        )
        # 正确令牌访问 /verify 正常 200
        assert (
            client.post(
                "/api/admin/auth/verify",
                headers={"Authorization": "Bearer real-ops-token"},
            ).status_code
            == 200
        )


def test_admin_auth_422_redacts_password_and_500_sets_no_store(tmp_path, monkeypatch):
    """P1-6: 认证接口 422 彻底脱敏（绝不回显密码明文与 input/ctx）且带 no-store；未捕获 500 同样带 no-store。"""
    _setup_env(tmp_path, monkeypatch, db_name="redact_422_500.db", public_mode="0", admin_token="tok-p16")
    oversized_secret = "SUPER_SECRET_PASSWORD_LEAK_CHECK_" + ("X" * 260)

    with TestClient(app, raise_server_exceptions=False) as client:
        for path, headers, payload in (
            (
                "/api/admin/auth/login",
                {"X-Requested-With": "XMLHttpRequest"},
                {"username": "admin", "password": oversized_secret},
            ),
            (
                "/api/admin/auth/setup",
                {"Authorization": "Bearer tok-p16"},
                {"username": "admin", "password": oversized_secret},
            ),
            (
                "/api/admin/auth/change-password",
                {"Authorization": "Bearer tok-p16"},
                {"current_password": oversized_secret, "new_password": oversized_secret},
            ),
        ):
            resp = client.post(path, headers=headers, json=payload)
            assert resp.status_code == 422
            assert resp.headers.get("cache-control") == "private, no-store"
            assert "SUPER_SECRET_PASSWORD_LEAK_CHECK_" not in resp.text
            body = resp.json()
            assert isinstance(body.get("detail"), list) and len(body["detail"]) >= 1
            for item in body["detail"]:
                assert "input" not in item
                assert "ctx" not in item
                assert set(item.keys()) == {"loc", "msg", "type"}

        # 模拟 /api/admin/auth/* 内部未捕获异常 → 500 JSON + Cache-Control: no-store 且不泄露堆栈
        def _boom(*_args, **_kwargs):
            raise RuntimeError("internal-db-secret-dsn-failure")

        monkeypatch.setattr(main_mod, "get_admin_account", _boom)
        r_500 = client.get("/api/admin/auth/status")
        assert r_500.status_code == 500
        assert r_500.headers.get("cache-control") == "private, no-store"
        assert "internal-db-secret-dsn-failure" not in r_500.text


def test_admin_auth_attempts_random_attempt_id_prevents_late_release_collision_and_migrates_legacy(
    tmp_path, monkeypatch
):
    """P1-3 收尾：不可复用随机 attempt_id 防迟到释放误删新占位 + 旧结构表自动迁移重建 + created_at 单列索引。"""
    from sqlalchemy import inspect as sa_inspect, text as sa_text
    from app.admin_auth import release_admin_auth_attempt, reserve_admin_auth_attempt
    from app.db import admin_auth_attempts

    db_path = _setup_env(tmp_path, monkeypatch, db_name="attempt_id_safe.db", public_mode="1", admin_token="")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "1")

    # 1. 模拟旧版整型自增表结构，验证 init_db 自动安全重建为 attempt_id 主键并建时间索引
    with get_conn(db_path) as conn:
        conn.execute(sa_text("DROP TABLE admin_auth_attempts"))
        conn.execute(
            sa_text(
                "CREATE TABLE admin_auth_attempts ("
                "id INTEGER PRIMARY KEY, "
                "bucket_key VARCHAR(128) NOT NULL, "
                "created_at VARCHAR(64) NOT NULL)"
            )
        )
        conn.execute(
            sa_text(
                "INSERT INTO admin_auth_attempts (id, bucket_key, created_at) "
                "VALUES (1, 'admin_auth_fail:1.2.3.4', '2026-01-01T00:00:00.000000+00:00')"
            )
        )

    init_db(db_path)
    with get_conn(db_path) as conn:
        insp = sa_inspect(conn)
        cols = {c["name"] for c in insp.get_columns("admin_auth_attempts")}
        idx_names = {idx["name"] for idx in insp.get_indexes("admin_auth_attempts")}
        assert "attempt_id" in cols
        assert "id" not in cols
        assert "idx_admin_auth_attempts_created_at" in idx_names
        assert "idx_admin_auth_attempts_bucket_created" in idx_names

    # 2. 旧占位过期被清理后写入新占位：迟到调用 release_admin_auth_attempt(old_id) 绝不误删新占位
    ok1, _, old_id = reserve_admin_auth_attempt("203.0.113.10", db_path=db_path)
    assert ok1 is True and isinstance(old_id, str) and len(old_id) == 32

    with get_conn(db_path) as conn:
        conn.execute(
            admin_auth_attempts.update()
            .where(admin_auth_attempts.c.attempt_id == old_id)
            .values(created_at="2000-01-01T00:00:00.000000+00:00")
        )

    ok2, _, new_id = reserve_admin_auth_attempt("203.0.113.10", db_path=db_path)
    assert ok2 is True and isinstance(new_id, str) and new_id != old_id

    # 模拟旧请求迟到释放
    release_admin_auth_attempt(old_id, db_path=db_path)

    with get_conn(db_path) as conn:
        remaining = [r[0] for r in conn.execute(select(admin_auth_attempts.c.attempt_id)).all()]
        assert remaining == [new_id]


def test_public_auto_bootstrap_forced_first_login_change_password_and_username(
    tmp_path, monkeypatch, caplog
):
    """公网空库自动生成 admin + 一次性随机初始密码 + 首次登录强制改密拦截（403）与同时修改用户名。"""
    import logging
    import re
    from app.admin_auth import bootstrap_admin_from_env, get_admin_account

    db_path = _setup_env(tmp_path, monkeypatch, db_name="auto_bootstrap.db", public_mode="1", admin_token="")
    monkeypatch.setenv("ADMIN_AUTO_BOOTSTRAP", "1")
    monkeypatch.delenv("ADMIN_USERNAME", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="app.admin_auth"):
        with TestClient(app) as client:
            # 1. 启动自动创建 admin + 随机初始密码，日志中输出一次且未登录 /status 不泄露状态
            acc = get_admin_account(db_path=db_path)
            assert acc is not None
            assert acc["username"] == "admin"
            assert acc["must_change_password"] is True

            m = re.search(r"一次性随机初始密码:\s*(\S+)", caplog.text)
            assert m is not None, f"未在启动日志中找到随机初始密码: {caplog.text}"
            initial_pwd = m.group(1)
            assert len(initial_pwd) >= 20

            # 匿名请求受保护接口统一返回 401（已建账号）
            assert client.get("/api/admin/settings/ai").status_code == 401
            assert client.post("/api/sync").status_code == 401
            assert client.post("/api/demo/load").status_code == 401

            # 未登录 /status 绝不泄露 must_change_password=True 或 username
            st_anon = client.get("/api/admin/auth/status").json()
            assert st_anon["admin_account_configured"] is True
            assert st_anon["authenticated"] is False
            assert st_anon["username"] is None
            assert st_anon["must_change_password"] is False

            # 2. 二次调用引导绝不覆盖密码、不重复打印初始密码
            caplog.clear()
            res_second = bootstrap_admin_from_env(db_path=db_path)
            assert res_second["status"] == "skipped_existing"
            assert "一次性随机初始密码" not in caplog.text

            # 3. 首次登录返回 must_change_password=True
            r_login = client.post(
                "/api/admin/auth/login",
                json={"username": "admin", "password": initial_pwd},
            )
            assert r_login.status_code == 200
            assert r_login.json()["authenticated"] is True
            assert r_login.json()["must_change_password"] is True
            assert r_login.json()["username"] == "admin"

            st_authed = client.get("/api/admin/auth/status").json()
            assert st_authed["authenticated"] is True
            assert st_authed["must_change_password"] is True

            # 4. 处于首次改密状态时：其他受保护接口全部 403，/logout 放行
            for r_blk in (
                client.get("/api/admin/settings/ai"),
                client.get("/api/admin/vendors"),
                client.post("/api/sync", headers={"X-Requested-With": "XMLHttpRequest"}),
                client.post("/api/demo/load", headers={"X-Requested-With": "XMLHttpRequest"}),
            ):
                assert r_blk.status_code == 403
                assert "初始密码" in r_blk.json()["detail"]

            # 若同时配了 ADMIN_TOKEN，通过 ADMIN_TOKEN 认证不受首次改密阻塞
            monkeypatch.setenv("ADMIN_TOKEN", "ops-bypass-tok")
            assert (
                client.get(
                    "/api/admin/settings/ai",
                    headers={"Authorization": "Bearer ops-bypass-tok"},
                ).status_code
                == 200
            )
            monkeypatch.setenv("ADMIN_TOKEN", "")

            # /logout 正常放行
            r_out = client.post(
                "/api/admin/auth/logout",
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            assert r_out.status_code == 200
            assert r_out.json() == {"authenticated": False}

            # 5. 重新登录，尝试把新密码设为与初始密码相同 → 422 且不回显密码
            assert (
                client.post(
                    "/api/admin/auth/login",
                    json={"username": "admin", "password": initial_pwd},
                ).status_code
                == 200
            )
            r_same = client.post(
                "/api/admin/auth/change-password",
                headers={"X-Requested-With": "XMLHttpRequest"},
                json={
                    "current_password": initial_pwd,
                    "new_password": initial_pwd,
                    "new_username": "radar_owner",
                },
            )
            assert r_same.status_code == 422
            assert initial_pwd not in r_same.text

            # 6. 首次改密同时修改 new_username + new_password → 200，解除限制且新会话生效
            r_done = client.post(
                "/api/admin/auth/change-password",
                headers={"X-Requested-With": "XMLHttpRequest"},
                json={
                    "current_password": initial_pwd,
                    "new_password": "BrandNewStrong#2026!",
                    "new_username": "radar_owner",
                },
            )
            assert r_done.status_code == 200
            assert r_done.json()["must_change_password"] is False
            assert r_done.json()["username"] == "radar_owner"
            assert r_done.json()["authenticated"] is True

            # 其他受保护管理接口立即恢复 200
            assert client.get("/api/admin/settings/ai").status_code == 200
            assert client.get("/api/admin/vendors").status_code == 200

            # 旧用户名 admin 登录失败，新用户名 radar_owner + 新密码登录成功且 must_change_password=False
            assert (
                client.post(
                    "/api/admin/auth/login",
                    json={"username": "admin", "password": "BrandNewStrong#2026!"},
                ).status_code
                == 401
            )
            r_new_login = client.post(
                "/api/admin/auth/login",
                json={"username": "radar_owner", "password": "BrandNewStrong#2026!"},
            )
            assert r_new_login.status_code == 200
            assert r_new_login.json()["must_change_password"] is False
            assert r_new_login.json()["username"] == "radar_owner"


def test_auto_bootstrap_guards_local_mode_token_mode_and_disabled_flag(tmp_path, monkeypatch):
    """本地模式、已配 ADMIN_TOKEN 或 ADMIN_AUTO_BOOTSTRAP=0 时绝不自动生成随机管理员账号。"""
    from app.admin_auth import get_admin_account

    # 1. PUBLIC_MODE=1 + 已配 ADMIN_TOKEN → 不自动建号
    db1 = _setup_env(tmp_path, monkeypatch, db_name="auto_guard_tok.db", public_mode="1", admin_token="exist-tok")
    monkeypatch.setenv("ADMIN_AUTO_BOOTSTRAP", "1")
    with TestClient(app) as c1:
        assert get_admin_account(db_path=db1) is None
        st1 = c1.get("/api/admin/auth/status").json()
        assert st1["admin_account_configured"] is False
        assert st1["admin_token_configured"] is True

    # 2. PUBLIC_MODE=0（本地模式）+ ADMIN_AUTO_BOOTSTRAP=1 → 不自动建号，保持免登录直通
    db2 = _setup_env(tmp_path, monkeypatch, db_name="auto_guard_local.db", public_mode="0", admin_token="")
    monkeypatch.setenv("ADMIN_AUTO_BOOTSTRAP", "1")
    with TestClient(app) as c2:
        assert get_admin_account(db_path=db2) is None
        st2 = c2.get("/api/admin/auth/status").json()
        assert st2["authenticated"] is True
        assert st2["auth_method"] == "local_bypass"
        assert c2.get("/api/admin/settings/ai").status_code == 200

    # 3. PUBLIC_MODE=1 + ADMIN_AUTO_BOOTSTRAP=0 + 无 ADMIN_TOKEN → 不自动建号，全部受保护接口返回 403
    db3 = _setup_env(tmp_path, monkeypatch, db_name="auto_guard_off.db", public_mode="1", admin_token="")
    monkeypatch.setenv("ADMIN_AUTO_BOOTSTRAP", "0")
    with TestClient(app) as c3:
        assert get_admin_account(db_path=db3) is None
        assert c3.get("/api/admin/settings/ai").status_code == 403
        assert c3.post("/api/sync").status_code == 403


def test_admin_accounts_legacy_migration_and_cli_force_change(tmp_path, monkeypatch, capsys):
    """旧库缺少 must_change_password 列时的 init_db 幂等迁移 + CLI --force-change 与 status 展示。"""
    from sqlalchemy import inspect as sa_inspect, text as sa_text
    from app import admin_cli
    from app.admin_auth import get_admin_account, hash_password

    db_path = _setup_env(tmp_path, monkeypatch, db_name="legacy_must_change.db", public_mode="1", admin_token="")
    monkeypatch.setenv("ADMIN_AUTO_BOOTSTRAP", "0")

    # 1. 模拟旧版 admin_accounts 表（缺少 must_change_password 列）
    pwd_hash = hash_password("LegacyPass#2026")
    with get_conn(db_path) as conn:
        conn.execute(sa_text("DROP TABLE admin_accounts"))
        conn.execute(
            sa_text(
                "CREATE TABLE admin_accounts ("
                "id INTEGER PRIMARY KEY, "
                "username VARCHAR(64) NOT NULL UNIQUE, "
                "password_hash TEXT NOT NULL, "
                "created_at VARCHAR(64) NOT NULL, "
                "updated_at VARCHAR(64) NOT NULL)"
            )
        )
        conn.execute(
            sa_text(
                "INSERT INTO admin_accounts (id, username, password_hash, created_at, updated_at) "
                "VALUES (1, 'legacy_admin', :ph, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
            ),
            {"ph": pwd_hash},
        )

    # 幂等迁移补齐 must_change_password（默认 0）
    init_db(db_path)
    init_db(db_path)
    with get_conn(db_path) as conn:
        cols = {c["name"] for c in sa_inspect(conn).get_columns("admin_accounts")}
        assert "must_change_password" in cols
    acc = get_admin_account(db_path=db_path)
    assert acc is not None
    assert acc["username"] == "legacy_admin"
    assert acc["must_change_password"] is False

    # 2. CLI reset-password --force-change 设置 must_change_password=True，普通 reset-password 清除
    assert admin_cli.main(["reset-password", "--password", "ForcedReset#2026", "--force-change"]) == 0
    capsys.readouterr()
    assert get_admin_account(db_path=db_path)["must_change_password"] is True
    assert admin_cli.main(["status"]) == 0
    out_forced = capsys.readouterr().out
    assert "must_change_password" in out_forced and "是" in out_forced

    assert admin_cli.main(["reset-password", "--password", "NormalReset#2026"]) == 0
    capsys.readouterr()
    assert get_admin_account(db_path=db_path)["must_change_password"] is False
    assert admin_cli.main(["status"]) == 0
    out_clear = capsys.readouterr().out
    assert "must_change_password" in out_clear and "否" in out_clear


def test_change_password_rechecks_initiating_session_inside_write_tx(tmp_path, monkeypatch):
    """P1-B: _require_admin 放行后、change_admin_password 写锁前若并发重置吊销了会话，必须 401 且不改密、不签新会话。"""
    from app import admin_auth
    from app.admin_auth import (
        ADMIN_SESSION_COOKIE_NAME,
        create_initial_admin,
        reset_admin_password,
        verify_admin_credentials,
    )
    from app.db import admin_sessions

    db_path = _setup_env(tmp_path, monkeypatch, db_name="chg_pwd_session_revoked.db", public_mode="1", admin_token="")
    create_initial_admin("sess_guard_admin", "SamePass#2026!", db_path=db_path)

    with TestClient(app) as client:
        r_login = client.post(
            "/api/admin/auth/login",
            json={"username": "sess_guard_admin", "password": "SamePass#2026!"},
        )
        assert r_login.status_code == 200
        old_cookie = client.cookies.get(ADMIN_SESSION_COOKIE_NAME)
        assert old_cookie

        orig_verify = admin_auth.verify_password
        revoked = {"done": False}

        def _race_revoke_during_verify(password: str, stored_hash: str) -> bool:
            ok = orig_verify(password, stored_hash)
            if ok and not revoked["done"] and password == "SamePass#2026!":
                revoked["done"] = True
                # 模拟并发 CLI 使用相同密码重置并吊销全部会话
                reset_admin_password("SamePass#2026!", issue_new_session=False, db_path=db_path)
            return ok

        monkeypatch.setattr(admin_auth, "verify_password", _race_revoke_during_verify)

        r_chg = client.post(
            "/api/admin/auth/change-password",
            headers={"X-Requested-With": "XMLHttpRequest"},
            json={
                "current_password": "SamePass#2026!",
                "new_password": "HijackedNewPass#999!",
            },
        )
        assert r_chg.status_code == 401
        assert revoked["done"] is True
        assert f"{ADMIN_SESSION_COOKIE_NAME}=" not in r_chg.headers.get("set-cookie", "")

    # 密码未被修改为 HijackedNewPass#999!，且未签发任何新会话
    assert verify_admin_credentials("sess_guard_admin", "SamePass#2026!", db_path=db_path) is not None
    assert verify_admin_credentials("sess_guard_admin", "HijackedNewPass#999!", db_path=db_path) is None
    with get_conn(db_path) as conn:
        assert conn.execute(select(admin_sessions)).all() == []


def test_public_auto_bootstrap_writes_initial_password_to_stderr_when_log_level_error(
    tmp_path, monkeypatch, capsys
):
    """P1-C: LOG_LEVEL=ERROR / CRITICAL 下唯一一次随机初始密码仍通过 stderr 必达，二次调用不重复输出。"""
    import logging
    import re
    from app import admin_auth
    from app.config import configure_logging

    root_logger = logging.getLogger()
    app_logger = logging.getLogger("app")
    auth_logger = admin_auth.logger
    orig_levels = (root_logger.level, app_logger.level, auth_logger.level)
    try:
        for level_name, level_val, db_file in (
            ("ERROR", logging.ERROR, "auto_bootstrap_errlog.db"),
            ("CRITICAL", logging.CRITICAL, "auto_bootstrap_critlog.db"),
        ):
            db_path = _setup_env(tmp_path, monkeypatch, db_name=db_file, public_mode="1", admin_token="")
            monkeypatch.setenv("ADMIN_AUTO_BOOTSTRAP", "1")
            monkeypatch.setenv("LOG_LEVEL", level_name)
            monkeypatch.delenv("ADMIN_USERNAME", raising=False)
            monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

            configure_logging()
            auth_logger.setLevel(level_val)
            capsys.readouterr()

            with TestClient(app) as client:
                captured_err = capsys.readouterr().err
                m = re.search(r"一次性随机初始密码:\s*(\S+)", captured_err)
                assert m is not None, f"LOG_LEVEL={level_name} 下未在 stderr 中输出初始密码: {captured_err!r}"
                initial_pwd = m.group(1)
                assert len(initial_pwd) >= 20

                # 二次调用引导绝不重复输出到 stderr
                res_again = admin_auth.bootstrap_admin_from_env(db_path=db_path)
                assert res_again["status"] == "skipped_existing"
                assert capsys.readouterr().err == ""

                r_login = client.post(
                    "/api/admin/auth/login",
                    json={"username": "admin", "password": initial_pwd},
                )
                assert r_login.status_code == 200
                assert r_login.json()["must_change_password"] is True
    finally:
        root_logger.setLevel(orig_levels[0])
        app_logger.setLevel(orig_levels[1])
        auth_logger.setLevel(orig_levels[2])


def test_change_password_rejects_session_expired_before_write_lock(tmp_path, monkeypatch):
    """P1-B 收尾：写锁内实时取当前时间复核会话有效期，若拿锁前会话已过期（记录仍在表中）必须 401 且不改密。"""
    from datetime import datetime, timedelta, timezone
    from app import admin_auth
    from app.admin_auth import (
        ADMIN_SESSION_COOKIE_NAME,
        create_initial_admin,
        verify_admin_credentials,
    )
    from app.db import admin_sessions

    db_path = _setup_env(tmp_path, monkeypatch, db_name="chg_pwd_session_expired.db", public_mode="1", admin_token="")
    monkeypatch.setenv("SESSION_TTL_HOURS", "1")
    create_initial_admin("exp_guard_admin", "OrigPass#2026!", db_path=db_path)

    base_now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    clock = {"now": base_now}
    monkeypatch.setattr(admin_auth, "_utc_now", lambda: clock["now"])

    with TestClient(app) as client:
        r_login = client.post(
            "/api/admin/auth/login",
            json={"username": "exp_guard_admin", "password": "OrigPass#2026!"},
        )
        assert r_login.status_code == 200
        orig_cookie = client.cookies.get(ADMIN_SESSION_COOKIE_NAME)
        assert orig_cookie

        orig_verify = admin_auth.verify_password
        advanced = {"done": False}

        def _advance_clock_before_write_lock(password: str, stored_hash: str) -> bool:
            ok = orig_verify(password, stored_hash)
            if ok and not advanced["done"] and password == "OrigPass#2026!":
                advanced["done"] = True
                # 模拟在 _require_admin 放行并完成锁外验密后、拿到写锁前，时钟推进超过 1h 会话过期时间
                clock["now"] = base_now + timedelta(hours=2)
            return ok

        monkeypatch.setattr(admin_auth, "verify_password", _advance_clock_before_write_lock)

        r_chg = client.post(
            "/api/admin/auth/change-password",
            headers={"X-Requested-With": "XMLHttpRequest"},
            json={
                "current_password": "OrigPass#2026!",
                "new_password": "ExpiredAttempt#2026!",
            },
        )
        assert r_chg.status_code == 401
        assert advanced["done"] is True
        assert f"{ADMIN_SESSION_COOKIE_NAME}=" not in r_chg.headers.get("set-cookie", "")

    # 密码未被修改，且原过期记录未被替换为新会话
    assert verify_admin_credentials("exp_guard_admin", "OrigPass#2026!", db_path=db_path) is not None
    assert verify_admin_credentials("exp_guard_admin", "ExpiredAttempt#2026!", db_path=db_path) is None
    with get_conn(db_path) as conn:
        rows = conn.execute(select(admin_sessions.c.token_hash)).all()
        assert len(rows) == 1
        assert rows[0][0] == admin_auth.hash_session_token(orig_cookie)


def test_verify_endpoint_returns_403_for_must_change_session_cookie_without_token(
    tmp_path, monkeypatch
):
    """P1-D: /api/admin/auth/verify 仅带强制改密 Session Cookie 返回 403；带有效 Token 返回 200；普通 Cookie 返回 401。"""
    from app.admin_auth import create_initial_admin, reset_admin_password

    db_path = _setup_env(tmp_path, monkeypatch, db_name="verify_must_change.db", public_mode="1", admin_token="verify-tok-ok")
    create_initial_admin("v_admin", "InitPass#2026!", db_path=db_path)
    reset_admin_password("InitPass#2026!", must_change_password=True, issue_new_session=False, db_path=db_path)

    with TestClient(app) as client:
        assert (
            client.post(
                "/api/admin/auth/login",
                json={"username": "v_admin", "password": "InitPass#2026!"},
            ).status_code
            == 200
        )

        # 1. 仅携带强制改密 Session Cookie（无令牌）调 /verify → 403（不计入失败桶）
        r_403 = client.post(
            "/api/admin/auth/verify",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert r_403.status_code == 403
        assert "初始密码" in r_403.json()["detail"]

        # 2. 同时携带有效 ADMIN_TOKEN 调 /verify → 200
        r_200 = client.post(
            "/api/admin/auth/verify",
            headers={"Authorization": "Bearer verify-tok-ok"},
        )
        assert r_200.status_code == 200
        assert r_200.json() == {"authenticated": True}

        # 3. 携带错误 ADMIN_TOKEN 调 /verify → 严格 401（绝不用 Cookie 替代令牌）
        assert (
            client.post(
                "/api/admin/auth/verify",
                headers={"Authorization": "Bearer wrong-tok"},
            ).status_code
            == 401
        )

        # 4. 完成改密后（普通非强制改密 Session Cookie），不带令牌调 /verify → 仍返回 401
        assert (
            client.post(
                "/api/admin/auth/change-password",
                headers={"X-Requested-With": "XMLHttpRequest"},
                json={"current_password": "InitPass#2026!", "new_password": "FinalPass#2026!"},
            ).status_code
            == 200
        )
        r_401 = client.post(
            "/api/admin/auth/verify",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert r_401.status_code == 401


def test_rss_sync_settings_api_auth_validation_overview_and_fallback(tmp_path, monkeypatch):
    from app.config import get_sync_interval_seconds
    from app.db import dialect_insert, get_write_conn

    db_path = _setup_env(
        tmp_path,
        monkeypatch,
        db_name="rss_sync_settings.db",
        public_mode="1",
        admin_token="",
    )
    monkeypatch.setenv("ADMIN_AUTO_BOOTSTRAP", "0")
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "60")
    monkeypatch.delenv("SYNC_INTERVAL_SECONDS", raising=False)

    # 1. config.get_sync_interval_seconds 边界夹逼验证 [30, 86400]
    assert get_sync_interval_seconds() == 120
    monkeypatch.setenv("SYNC_INTERVAL_SECONDS", "10")
    assert get_sync_interval_seconds() == 30
    monkeypatch.setenv("SYNC_INTERVAL_SECONDS", "99999999")
    assert get_sync_interval_seconds() == 86400
    monkeypatch.setenv("SYNC_INTERVAL_SECONDS", "not-an-int")
    assert get_sync_interval_seconds() == 120
    monkeypatch.delenv("SYNC_INTERVAL_SECONDS", raising=False)

    wakeup_calls: list[int] = []
    orig_notify = main_mod._notify_scheduler_config_changed

    def spy_notify():
        wakeup_calls.append(1)
        return orig_notify()

    monkeypatch.setattr(main_mod, "_notify_scheduler_config_changed", spy_notify)

    with TestClient(app) as client:
        # 2. 公开模式未配置令牌且禁用自动引导 -> 403
        assert client.get("/api/admin/settings/rss-sync").status_code == 403
        assert (
            client.put(
                "/api/admin/settings/rss-sync",
                json={"enabled": True, "interval_seconds": 300},
            ).status_code
            == 403
        )
        assert client.delete("/api/admin/settings/rss-sync").status_code == 403

        # 3. 配置 ADMIN_TOKEN -> 无/错令牌返回 401，有效令牌返回 200
        monkeypatch.setenv("ADMIN_TOKEN", "rss-sync-admin-token")
        assert client.get("/api/admin/settings/rss-sync").status_code == 401
        assert (
            client.get(
                "/api/admin/settings/rss-sync",
                headers={"Authorization": "Bearer wrong-token"},
            ).status_code
            == 401
        )
        assert (
            client.put(
                "/api/admin/settings/rss-sync",
                json={"enabled": True, "interval_seconds": 300},
            ).status_code
            == 401
        )
        assert client.delete("/api/admin/settings/rss-sync").status_code == 401

        auth_headers = {"Authorization": "Bearer rss-sync-admin-token"}

        # 4. 默认未配置且无环境变量 -> source="default"
        r_def = client.get("/api/admin/settings/rss-sync", headers=auth_headers)
        assert r_def.status_code == 200
        d_def = r_def.json()
        assert d_def["enabled"] is True
        assert d_def["interval_seconds"] == 120
        assert d_def["source"] == "default"
        assert d_def["env_default_interval_seconds"] == 120
        assert d_def["scheduler_enabled"] is False
        assert d_def["updated_at"] is None

        # 5. 设置环境变量 SYNC_INTERVAL_SECONDS=180 -> source="env"
        monkeypatch.setenv("SYNC_INTERVAL_SECONDS", "180")
        r_env = client.get("/api/admin/settings/rss-sync", headers=auth_headers)
        assert r_env.status_code == 200
        d_env = r_env.json()
        assert d_env["enabled"] is True
        assert d_env["interval_seconds"] == 180
        assert d_env["source"] == "env"
        assert d_env["env_default_interval_seconds"] == 180
        assert d_env["updated_at"] is None

        # 预热 /api/overview 缓存，验证后续 PUT/DELETE 能立即清缓存同步刷新
        ov0 = client.get("/api/overview").json()
        assert ov0["sync_interval_seconds"] == 180
        assert ov0["rss_sync_enabled"] is True

        # 6. 边界、必填项与类型严格校验 -> 全部返回 422（P1-4：缺任一字段必须 422）
        invalid_payloads = [
            {},
            {"interval_seconds": 300},
            {"enabled": False},
            {"enabled": True, "interval_seconds": 29},
            {"enabled": True, "interval_seconds": 86401},
            {"enabled": True, "interval_seconds": True},
            {"enabled": True, "interval_seconds": False},
            {"enabled": True, "interval_seconds": "120"},
            {"enabled": True, "interval_seconds": 120.5},
            {"enabled": "true", "interval_seconds": 120},
            {"enabled": 1, "interval_seconds": 120},
        ]
        for bad in invalid_payloads:
            resp = client.put("/api/admin/settings/rss-sync", headers=auth_headers, json=bad)
            assert resp.status_code == 422, f"expected 422 for payload={bad!r}, got {resp.status_code}"

        # 7. 保存合法配置（暂停 + 300s）-> 落库、唤醒调度器、清缓存并同步 /api/overview & /api/health
        r_put = client.put(
            "/api/admin/settings/rss-sync",
            headers=auth_headers,
            json={"enabled": False, "interval_seconds": 300},
        )
        assert r_put.status_code == 200
        d_put = r_put.json()
        assert d_put["enabled"] is False
        assert d_put["interval_seconds"] == 300
        assert d_put["source"] == "db"
        assert d_put["env_default_interval_seconds"] == 180
        assert isinstance(d_put["updated_at"], str) and d_put["updated_at"]
        assert len(wakeup_calls) == 1

        ov1 = client.get("/api/overview").json()
        assert ov1["sync_interval_seconds"] == 300
        assert ov1["rss_sync_enabled"] is False

        h1 = client.get("/api/health").json()
        assert h1["sync_interval_seconds"] == 300
        assert h1["rss_sync_enabled"] is False

        # 直接在库内模拟多进程更新（不清理 api_cache）：/api/overview 仍应立即返回实时配置
        with get_write_conn(db_path=db_path) as conn:
            stmt = dialect_insert(conn, app_settings).values(
                key=admin_store.RSS_SYNC_SETTINGS_KEY,
                value_json=json.dumps({"enabled": True, "interval_seconds": 600}),
                updated_at="2026-12-06T01:00:00+00:00",
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["key"],
                set_={"value_json": stmt.excluded.value_json, "updated_at": stmt.excluded.updated_at},
            )
            conn.execute(stmt)
        ov_live = client.get("/api/overview").json()
        assert ov_live["sync_interval_seconds"] == 600
        assert ov_live["rss_sync_enabled"] is True

        # 8. 恢复默认（DELETE）-> 删除 DB 覆盖，回退 env，唤醒调度器并刷新 /api/overview
        r_del = client.delete("/api/admin/settings/rss-sync", headers=auth_headers)
        assert r_del.status_code == 200
        d_del = r_del.json()
        assert d_del["enabled"] is True
        assert d_del["interval_seconds"] == 180
        assert d_del["source"] == "env"
        assert d_del["updated_at"] is None
        assert len(wakeup_calls) == 2

        ov2 = client.get("/api/overview").json()
        assert ov2["sync_interval_seconds"] == 180
        assert ov2["rss_sync_enabled"] is True

        # 9. P1-1：DB 脏数据 / 损坏 JSON / 非法 bool 混入 int -> 三态返回 ("error", None)，管理 GET 返回 503，只读探针安全降级
        for bad_raw in (
            "{not-valid-json",
            json.dumps(["not-a-dict"]),
            json.dumps({"enabled": "yes", "interval_seconds": 60}),
            json.dumps({"enabled": True, "interval_seconds": True}),
            json.dumps({"enabled": True, "interval_seconds": 10}),
            json.dumps({"enabled": True, "interval_seconds": 99999}),
        ):
            with get_write_conn(db_path=db_path) as conn:
                stmt = dialect_insert(conn, app_settings).values(
                    key=admin_store.RSS_SYNC_SETTINGS_KEY,
                    value_json=bad_raw,
                    updated_at="2026-12-06T00:00:00+00:00",
                )
                stmt = stmt.on_conflict_do_update(
                    index_elements=["key"],
                    set_={"value_json": stmt.excluded.value_json},
                )
                conn.execute(stmt)
            st_bad, cfg_bad = admin_store.read_rss_sync_settings_state(db_path=db_path)
            assert st_bad == "error"
            assert cfg_bad is None
            r_bad_rss = client.get("/api/admin/settings/rss-sync", headers=auth_headers)
            assert r_bad_rss.status_code == 503
            assert r_bad_rss.json().get("error_code") == "config_corrupted"
            fallback = admin_store.get_rss_sync_settings(db_path=db_path)
            assert fallback["enabled"] is True
            assert fallback["interval_seconds"] == 180
            assert fallback["source"] == "env"
            assert fallback["updated_at"] is None
            # /api/overview 仍安全降级不崩溃
            assert client.get("/api/overview").status_code == 200

        # 10. P1-1：DB 连接异常 -> 三态返回 ("error", None)，管理 GET 返回 503
        monkeypatch.setattr(
            admin_store,
            "get_engine",
            lambda **_kwargs: (_ for _ in ()).throw(OperationalError("SELECT 1", {}, Exception("db down"))),
        )
        st_err, cfg_err = admin_store.read_rss_sync_settings_state(db_path=db_path)
        assert st_err == "error"
        assert cfg_err is None
        r_down_rss = client.get("/api/admin/settings/rss-sync", headers=auth_headers)
        assert r_down_rss.status_code == 503
        assert r_down_rss.json().get("error_code") == "storage_unavailable"
        err_fallback = admin_store.get_rss_sync_settings(db_path=db_path)
        assert err_fallback["enabled"] is True
        assert err_fallback["interval_seconds"] == 180
        assert err_fallback["source"] == "env"


def test_rss_sync_settings_sqlite_url_with_query_params(tmp_path, monkeypatch):
    """P1-2: DATABASE_URL 携带 ?timeout=5 等查询参数时，SQLite 路径判定与读写必须一致。"""
    db_file = tmp_path / "param_test.db"
    monkeypatch.delenv("RADAR_DB_PATH", raising=False)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}?timeout=5")
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", "0")
    monkeypatch.setenv("ADMIN_TOKEN", "")
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "0")
    dispose_all_engines()
    api_cache.clear()
    init_db()

    try:
        with TestClient(app) as client:
            r_put = client.put(
                "/api/admin/settings/rss-sync",
                json={"enabled": False, "interval_seconds": 300},
            )
            assert r_put.status_code == 200
            d_put = r_put.json()
            assert d_put["enabled"] is False
            assert d_put["interval_seconds"] == 300
            assert d_put["source"] == "db"

            r_get = client.get("/api/admin/settings/rss-sync")
            assert r_get.status_code == 200
            d_get = r_get.json()
            assert d_get["enabled"] is False
            assert d_get["interval_seconds"] == 300
            assert d_get["source"] == "db"

            state, cfg = admin_store.read_rss_sync_settings_state()
            assert state == "ok"
            assert cfg is not None
            assert cfg["enabled"] is False
            assert cfg["interval_seconds"] == 300
            assert cfg["source"] == "db"
    finally:
        dispose_all_engines()


def test_rss_sync_put_route_wakes_running_web_scheduler_in_lifespan(tmp_path, monkeypatch):
    """集成测试：真实同步路由 PUT /api/admin/settings/rss-sync 立即唤醒运行中的 Web 内置调度器。"""
    import threading

    db_path = _setup_env(tmp_path, monkeypatch, db_name="live_wakeup.db", public_mode="0", admin_token="")
    # 先在库里写入暂停态，开启内置调度器进入暂停等待
    admin_store.save_rss_sync_settings({"enabled": False, "interval_seconds": 3600}, db_path=db_path)
    monkeypatch.setenv("ENABLE_SCHEDULER", "1")
    monkeypatch.setattr(main_mod, "_SCHEDULER_CONFIG_POLL_SECONDS", 60.0)

    synced = threading.Event()
    sync_calls: list[int] = []

    def fake_sync_once():
        sync_calls.append(1)
        synced.set()
        return {"status": "ok", "fetched": 0, "added": 0}

    monkeypatch.setattr(main_mod, "sync_rss_once", fake_sync_once)

    with TestClient(app) as client:
        # 暂停态下调度器不应执行采集
        assert synced.wait(timeout=0.15) is False
        assert len(sync_calls) == 0

        # 调用真实 PUT 路由启用采集 -> 通过 call_soon_threadsafe 立即唤醒（远小于 60s 轮询周期）
        resp = client.put(
            "/api/admin/settings/rss-sync",
            json={"enabled": True, "interval_seconds": 3600},
        )
        assert resp.status_code == 200
        assert synced.wait(timeout=2.0) is True
        assert len(sync_calls) == 1


def test_rss_sync_missing_table_and_missing_file_return_503_and_preserve_pause(tmp_path, monkeypatch):
    """P1-1 收尾：app_settings 缺表或 SQLite 文件不可达归为 error（GET 503），且 Web/Worker 均绝不解除已生效暂停。"""
    import asyncio
    from sqlalchemy import text
    from app import digest as digest_mod, worker as worker_mod

    db_path = _setup_env(tmp_path, monkeypatch, db_name="missing_tbl.db", public_mode="0", admin_token="")

    # 1. 不存在的 SQLite 文件路径 -> 归为 error，且绝不自动建空文件
    absent_db = tmp_path / "absent_subdir" / "not_created.db"
    st_absent, cfg_absent = admin_store.read_rss_sync_settings_state(db_path=absent_db)
    assert st_absent == "error"
    assert cfg_absent is None
    assert not absent_db.exists()

    # 2. 正常保存暂停（enabled=False, 300s），再在应用运行中重命名 app_settings 模拟缺表
    saved = admin_store.save_rss_sync_settings({"enabled": False, "interval_seconds": 300}, db_path=db_path)
    assert saved["enabled"] is False
    assert saved["interval_seconds"] == 300

    with TestClient(app) as client:
        with get_conn(db_path) as conn:
            conn.execute(text("ALTER TABLE app_settings RENAME TO app_settings_bak"))
            conn.commit()

        try:
            st_missing, cfg_missing = admin_store.read_rss_sync_settings_state(db_path=db_path)
            assert st_missing == "error"
            assert cfg_missing is None

            assert client.get("/api/admin/settings/rss-sync").status_code == 503

            # 验证 Web 调度器：先读到暂停 -> 期间缺表 -> 仍保持暂停 0 次采集
            web_sync_calls: list[int] = []
            web_phase = {"step": 0}
            orig_read = admin_store.read_rss_sync_settings_state

            def web_read_state():
                web_phase["step"] += 1
                if web_phase["step"] == 1:
                    return (
                        "ok",
                        {
                            "enabled": False,
                            "interval_seconds": 300,
                            "source": "db",
                            "env_default_interval_seconds": 120,
                            "scheduler_enabled": True,
                            "updated_at": None,
                        },
                    )
                # 后续直接走真实缺表数据库查询 -> 返回 ("error", None)
                return orig_read(db_path=db_path)

            monkeypatch.setattr(main_mod, "read_rss_sync_settings_state", web_read_state)
            monkeypatch.setattr(main_mod, "sync_rss_once", lambda: (web_sync_calls.append(1) or {"status": "ok"}))
            monkeypatch.setattr(main_mod, "acquire_or_renew_web_scheduler_lease", lambda *_a, **_kw: True)
            monkeypatch.setattr(main_mod, "release_web_scheduler_lease", lambda *_a, **_kw: None)

            async def _run_web():
                stop_ev = asyncio.Event()
                wake_ev = asyncio.Event()
                t = asyncio.create_task(main_mod._rss_scheduler_loop(stop_ev, wake_ev, poll_interval=0.03))
                try:
                    await asyncio.sleep(0.14)
                finally:
                    stop_ev.set()
                    wake_ev.set()
                    await asyncio.wait_for(t, timeout=2.0)

            asyncio.run(_run_web())
            assert web_phase["step"] >= 3
            assert web_sync_calls == []

            # 验证 Worker：先读到暂停 -> 期间真实缺表查询返回 error -> 仍保持暂停 0 次采集
            worker_sync_calls: list[int] = []
            worker_step = {"read": 0, "ticks": 0}

            def worker_read_state():
                worker_step["read"] += 1
                if worker_step["read"] == 1:
                    return (
                        "ok",
                        {
                            "enabled": False,
                            "interval_seconds": 300,
                            "source": "db",
                            "env_default_interval_seconds": 120,
                            "scheduler_enabled": False,
                            "updated_at": None,
                        },
                    )
                return orig_read(db_path=db_path)

            def fast_sleep(_s):
                worker_step["ticks"] += 1
                if worker_step["ticks"] >= 12:
                    worker_mod._STOP = True

            monkeypatch.setattr(worker_mod, "_STOP", False)
            monkeypatch.setattr(worker_mod, "read_rss_sync_settings_state", worker_read_state)
            monkeypatch.setattr(worker_mod, "run_sync_iteration", lambda: (worker_sync_calls.append(1) or True, {"status": "ok"}))
            monkeypatch.setattr(worker_mod, "_safe_write_heartbeat", lambda _p: None)
            monkeypatch.setattr(digest_mod, "maybe_run_scheduled_digests", lambda: {"skipped": True})
            monkeypatch.setattr(worker_mod.time, "sleep", fast_sleep)
            try:
                worker_mod.run_worker_loop(tmp_path / "hb_missing_tbl.heartbeat")
            finally:
                worker_mod._STOP = False

            assert worker_step["read"] >= 3
            assert worker_sync_calls == []
        finally:
            # 恢复 app_settings 表
            with get_conn(db_path) as conn:
                conn.execute(text("ALTER TABLE app_settings_bak RENAME TO app_settings"))
                conn.commit()

        # 恢复表后 GET 恢复 200 且保留暂停配置
        monkeypatch.setattr(main_mod, "read_rss_sync_settings_state", admin_store.read_rss_sync_settings_state)
        r_ok = client.get("/api/admin/settings/rss-sync")
        assert r_ok.status_code == 200
        d_ok = r_ok.json()
        assert d_ok["enabled"] is False
        assert d_ok["interval_seconds"] == 300
        assert d_ok["source"] == "db"


def test_rss_sync_settings_sqlite_literal_file_prefix_and_uri_mode(tmp_path, monkeypatch):
    """P1-2 收尾：同时覆盖非 URI 的 file: 字面文件名与 uri=true 的 SQLite URI 模式读写一致性。"""
    monkeypatch.delenv("RADAR_DB_PATH", raising=False)
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", "0")
    monkeypatch.setenv("ADMIN_TOKEN", "")
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "0")

    # 场景 1：非 URI 模式字面文件名 file:radar.db（绝不错误剥离 file: 前缀）
    literal_file = tmp_path / "file:radar.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{literal_file}")
    dispose_all_engines()
    api_cache.clear()
    init_db()
    try:
        assert literal_file.exists()
        with TestClient(app) as client:
            r_put = client.put(
                "/api/admin/settings/rss-sync",
                json={"enabled": False, "interval_seconds": 300},
            )
            assert r_put.status_code == 200
            r_get = client.get("/api/admin/settings/rss-sync")
            assert r_get.status_code == 200
            assert r_get.json()["enabled"] is False
            assert r_get.json()["interval_seconds"] == 300
            assert r_get.json()["source"] == "db"
            st1, cfg1 = admin_store.read_rss_sync_settings_state()
            assert st1 == "ok" and cfg1 is not None
            assert cfg1["enabled"] is False and cfg1["interval_seconds"] == 300
    finally:
        dispose_all_engines()

    # 场景 2：URI 模式 sqlite:///file:<tmp_path>/uri_test.db?uri=true（跳过手工存在性预判，走真实查询）
    uri_file = tmp_path / "uri_test.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///file:{uri_file}?uri=true")
    dispose_all_engines()
    api_cache.clear()
    init_db()
    try:
        assert uri_file.exists()
        with TestClient(app) as client:
            r_put2 = client.put(
                "/api/admin/settings/rss-sync",
                json={"enabled": False, "interval_seconds": 420},
            )
            assert r_put2.status_code == 200
            r_get2 = client.get("/api/admin/settings/rss-sync")
            assert r_get2.status_code == 200
            assert r_get2.json()["enabled"] is False
            assert r_get2.json()["interval_seconds"] == 420
            assert r_get2.json()["source"] == "db"
            st2, cfg2 = admin_store.read_rss_sync_settings_state()
            assert st2 == "ok" and cfg2 is not None
            assert cfg2["enabled"] is False and cfg2["interval_seconds"] == 420
    finally:
        dispose_all_engines()


def test_admin_runtime_settings_api_validation_and_error_states(tmp_path, monkeypatch):
    from sqlalchemy import text
    from app.admin_store import RUNTIME_SETTINGS_KEY
    from app.db import dialect_insert, get_engine

    # 1. 公开模式无认证 -> 403
    db_path = _setup_env(tmp_path, monkeypatch, db_name="runtime_sec.db", public_mode="1", admin_token="")
    monkeypatch.setenv("ADMIN_AUTO_BOOTSTRAP", "0")
    with TestClient(app) as client:
        assert client.get("/api/admin/settings/runtime").status_code == 403
        assert (
            client.put(
                "/api/admin/settings/runtime",
                json={
                    "median_window_days": 30,
                    "rss_url": "https://rss.nodeseek.com/",
                    "display_timezone": "Asia/Shanghai",
                    "session_ttl_hours": 168,
                },
            ).status_code
            == 403
        )
        assert client.delete("/api/admin/settings/runtime").status_code == 403

    # 2. 带令牌鉴权：未带 401，带正确令牌 200
    db_path = _setup_env(
        tmp_path, monkeypatch, db_name="runtime_api.db", public_mode="1", admin_token="rt-secret-tok"
    )
    monkeypatch.delenv("MEDIAN_WINDOW_DAYS", raising=False)
    monkeypatch.delenv("NODESEEK_RSS_URL", raising=False)
    monkeypatch.delenv("DISPLAY_TIMEZONE", raising=False)
    monkeypatch.delenv("SESSION_TTL_HOURS", raising=False)
    monkeypatch.setenv("NOTIFY_ALLOW_PRIVATE_URLS", "0")
    headers = {"Authorization": "Bearer rt-secret-tok"}

    with TestClient(app) as client:
        assert client.get("/api/admin/settings/runtime").status_code == 401
        r0 = client.get("/api/admin/settings/runtime", headers=headers)
        assert r0.status_code == 200
        d0 = r0.json()
        assert d0["source"] == "default"
        assert d0["median_window_days"] == 30
        assert d0["rss_url"] == "https://rss.nodeseek.com/"
        assert d0["display_timezone"] == "Asia/Shanghai"
        assert d0["session_ttl_hours"] == 168
        assert d0["env_defaults"] == {
            "median_window_days": 30,
            "rss_url": "https://rss.nodeseek.com/",
            "display_timezone": "Asia/Shanghai",
            "session_ttl_hours": 168,
        }

        base_valid = {
            "median_window_days": 45,
            "rss_url": "https://rss.example.com/feed.xml?lang=zh",
            "display_timezone": "UTC",
            "session_ttl_hours": 48,
        }

        # 缺字段 / 越界 / bool 混入 / 非法时区 / 危险 URL 均返回 422
        invalid_payloads = [
            {k: v for k, v in base_valid.items() if k != "median_window_days"},
            {k: v for k, v in base_valid.items() if k != "rss_url"},
            {k: v for k, v in base_valid.items() if k != "display_timezone"},
            {k: v for k, v in base_valid.items() if k != "session_ttl_hours"},
            {**base_valid, "median_window_days": 6},
            {**base_valid, "median_window_days": 366},
            {**base_valid, "median_window_days": True},
            {**base_valid, "session_ttl_hours": 0},
            {**base_valid, "session_ttl_hours": 2161},
            {**base_valid, "session_ttl_hours": False},
            {**base_valid, "display_timezone": "Mars/Invalid_Zone"},
            {**base_valid, "display_timezone": "../UTC"},
            {**base_valid, "display_timezone": "   "},
            {**base_valid, "display_timezone": "Asia/Shan ghai"},
            {**base_valid, "display_timezone": "Asia/Shanghai\n"},
            {**base_valid, "rss_url": "http://127.0.0.1:8080/rss"},
            {**base_valid, "rss_url": "http://10.0.0.5/rss"},
            {**base_valid, "rss_url": "http://169.254.169.254/latest"},
            {**base_valid, "rss_url": "https://user:pass@rss.example.com/feed"},
            {**base_valid, "rss_url": "file:///etc/passwd"},
            {**base_valid, "rss_url": "   "},
        ]
        for bad in invalid_payloads:
            resp = client.put("/api/admin/settings/runtime", headers=headers, json=bad)
            assert resp.status_code == 422, f"expected 422 for {bad}, got {resp.status_code}: {resp.text}"

        # 合法保存
        r_save = client.put("/api/admin/settings/runtime", headers=headers, json=base_valid)
        assert r_save.status_code == 200
        saved = r_save.json()
        assert saved["source"] == "db"
        assert saved["median_window_days"] == 45
        assert saved["rss_url"] == "https://rss.example.com/feed.xml?lang=zh"
        assert saved["display_timezone"] == "UTC"
        assert saved["session_ttl_hours"] == 48
        assert saved["updated_at"] is not None

        # DB 中坏 JSON -> GET 严格返回 503（不降级伪造默认值）
        engine = get_engine(db_path=db_path)
        with engine.begin() as conn:
            stmt = dialect_insert(conn, app_settings).values(
                key=RUNTIME_SETTINGS_KEY,
                value_json="{corrupted-json",
                updated_at="2026-04-01T00:00:00+00:00",
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["key"],
                set_={"value_json": stmt.excluded.value_json, "updated_at": stmt.excluded.updated_at},
            )
            conn.execute(stmt)
        r_bad_json = client.get("/api/admin/settings/runtime", headers=headers)
        assert r_bad_json.status_code == 503
        assert r_bad_json.json().get("error_code") == "config_corrupted"

        # 缺表 -> GET 严格返回 503 且 error_code="storage_unavailable"
        with engine.connect() as conn:
            conn.execute(text("ALTER TABLE app_settings RENAME TO app_settings_bak"))
            conn.commit()
        try:
            r_missing = client.get("/api/admin/settings/runtime", headers=headers)
            assert r_missing.status_code == 503
            assert r_missing.json().get("error_code") == "storage_unavailable"
        finally:
            with engine.connect() as conn:
                conn.execute(text("ALTER TABLE app_settings_bak RENAME TO app_settings"))
                conn.commit()

        # 恢复默认
        r_del = client.delete("/api/admin/settings/runtime", headers=headers)
        assert r_del.status_code == 200
        d_del = r_del.json()
        assert d_del["source"] == "default"
        assert d_del["median_window_days"] == 30
        assert d_del["display_timezone"] == "Asia/Shanghai"
        assert d_del["session_ttl_hours"] == 168


def test_admin_runtime_settings_hot_reload_end_to_end(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from app import admin_auth as admin_auth_mod
    from app import digest as digest_mod
    from app import notifier as notifier_mod
    from app.db import admin_sessions

    db_path = _setup_env(tmp_path, monkeypatch, db_name="runtime_e2e.db", public_mode="0", admin_token="")
    monkeypatch.delenv("MEDIAN_WINDOW_DAYS", raising=False)
    monkeypatch.delenv("DISPLAY_TIMEZONE", raising=False)
    monkeypatch.delenv("SESSION_TTL_HOURS", raising=False)
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "0")

    # 写入跨 20 天的交易样本（3 条近 10 天溢价 100，3 条 20 天前溢价 300）与跨零点时间点
    posts = [
        {
            "post_id": "rt-old-1",
            "title": "【出】DMIT LAX.EB.WEE 溢价300",
            "description": "",
            "category": "trade",
            "creator": "s1",
            "link": "https://www.nodeseek.com/post-9101-1",
            "pub_date": "2026-03-01T18:00:00+00:00",
        },
        {
            "post_id": "rt-old-2",
            "title": "【出】DMIT LAX.EB.WEE 溢价300",
            "description": "",
            "category": "trade",
            "creator": "s2",
            "link": "https://www.nodeseek.com/post-9102-1",
            "pub_date": "2026-03-02T18:00:00+00:00",
        },
        {
            "post_id": "rt-old-3",
            "title": "【出】DMIT LAX.EB.WEE 溢价300",
            "description": "",
            "category": "trade",
            "creator": "s3",
            "link": "https://www.nodeseek.com/post-9103-1",
            "pub_date": "2026-03-03T18:00:00+00:00",
        },
        {
            "post_id": "rt-new-1",
            "title": "【出】DMIT LAX.EB.WEE 溢价100",
            "description": "",
            "category": "trade",
            "creator": "s4",
            "link": "https://www.nodeseek.com/post-9104-1",
            "pub_date": "2026-03-25T18:00:00+00:00",
        },
        {
            "post_id": "rt-new-2",
            "title": "【出】DMIT LAX.EB.WEE 溢价100",
            "description": "",
            "category": "trade",
            "creator": "s5",
            "link": "https://www.nodeseek.com/post-9105-1",
            "pub_date": "2026-03-26T18:00:00+00:00",
        },
        {
            "post_id": "rt-new-3",
            "title": "【出】DMIT LAX.EB.WEE 溢价100",
            "description": "",
            "category": "trade",
            "creator": "s6",
            "link": "https://www.nodeseek.com/post-9106-1",
            "pub_date": "2026-03-27T18:00:00+00:00",
        },
    ]
    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(conn, posts, is_demo=0, allow_llm=False)

    # 先创建管理员账号供登录有效期热生效验证
    admin_auth_mod.create_initial_admin("rtadmin", "StrongPass#2026", db_path=db_path)

    with TestClient(app) as client:
        # 1. 登录（默认 168h）
        r_login1 = client.post(
            "/api/admin/auth/login",
            json={"username": "rtadmin", "password": "StrongPass#2026"},
            headers={"Origin": "http://testserver"},
        )
        assert r_login1.status_code == 200
        set_cookie1 = r_login1.headers.get("set-cookie", "")
        assert "Max-Age=604800" in set_cookie1

        csrf_headers = {"X-Requested-With": "XMLHttpRequest", "Origin": "http://testserver"}

        # 默认 30 天窗口（含全部 6 条：100,100,100,300,300,300 -> 中位数 200）& Asia/Shanghai
        tr0 = client.get("/api/skus/dmit:lax-eb-wee/trend?mode=real&days=90").json()
        assert tr0["timezone"] == "Asia/Shanghai"
        assert tr0["sku"]["baseline_window_days"] == 30
        assert tr0["sku"]["baseline_median_cny"] == 200.0

        # 2. 热更新：窗口改为 7 天、时区改为 UTC、登录有效期改为 12 小时
        r_put = client.put(
            "/api/admin/settings/runtime",
            headers=csrf_headers,
            json={
                "median_window_days": 7,
                "rss_url": "https://rss.nodeseek.com/",
                "display_timezone": "UTC",
                "session_ttl_hours": 12,
            },
        )
        assert r_put.status_code == 200

        # 趋势接口立即反映新时区 UTC 与 7 天窗口（仅含近 7 天 3 条 100 -> 中位数 100）
        tr1 = client.get("/api/skus/dmit:lax-eb-wee/trend?mode=real&days=90").json()
        assert tr1["timezone"] == "UTC"
        assert tr1["sku"]["baseline_window_days"] == 7
        assert tr1["sku"]["baseline_median_cny"] == 100.0

        # 概览接口立即反映 7 天窗口（DMIT 卡片中位数变为 100）
        ov1 = client.get("/api/overview?mode=real").json()
        dmit_card = next(c for c in ov1["featured_vendors"] if c["vendor"] == "DMIT")
        assert dmit_card["median_premium_cny"] == 100.0

        # 简报自然日与推送静默时段立即按新时区 UTC 生效
        # 2026-03-27T18:00:00Z 在 UTC 是 2026-03-27 18:00，在 Asia/Shanghai 是 2026-03-28 02:00
        utc_dt = datetime(2026, 3, 27, 18, 0, 0, tzinfo=timezone.utc)
        dkey_utc, label_utc = digest_mod.compute_digest_key("daily", 0, utc_dt, db_path=db_path)
        assert dkey_utc == "daily:0:2026-03-27"
        assert label_utc == "2026-03-27"
        quiet_rules = {
            "quiet_hours_enabled": True,
            "quiet_hours_start": "01:00",
            "quiet_hours_end": "03:00",
        }
        # UTC 18:00 不在 01:00~03:00 静默窗口内
        assert notifier_mod.is_in_quiet_hours(quiet_rules, now_dt=utc_dt, db_path=db_path) is False

        # 重新登录：Cookie Max-Age 与 DB expires_at 均按 12 小时 (43200s) 生效
        r_login2 = client.post(
            "/api/admin/auth/login",
            json={"username": "rtadmin", "password": "StrongPass#2026"},
            headers={"Origin": "http://testserver"},
        )
        assert r_login2.status_code == 200
        set_cookie2 = r_login2.headers.get("set-cookie", "")
        assert "Max-Age=43200" in set_cookie2
        with get_conn(db_path) as conn:
            sess_rows = conn.execute(
                select(admin_sessions.c.created_at, admin_sessions.c.expires_at).order_by(
                    admin_sessions.c.created_at.desc()
                )
            ).mappings().all()
        latest_created = datetime.fromisoformat(sess_rows[0]["created_at"])
        latest_expires = datetime.fromisoformat(sess_rows[0]["expires_at"])
        assert int((latest_expires - latest_created).total_seconds()) == 12 * 3600

        # 恢复默认后时区回到 Asia/Shanghai（UTC 18:00 = 上海次日 02:00，落入 01:00~03:00 静默窗）
        r_reset = client.delete("/api/admin/settings/runtime", headers=csrf_headers)
        assert r_reset.status_code == 200
        dkey_sh, _ = digest_mod.compute_digest_key("daily", 0, utc_dt, db_path=db_path)
        assert dkey_sh == "daily:0:2026-03-28"
        assert notifier_mod.is_in_quiet_hours(quiet_rules, now_dt=utc_dt, db_path=db_path) is True


def test_admin_db_unreachable_returns_503_and_conn_savepoint_isolates_missing_table(tmp_path, monkeypatch):
    """P1-4 回归：全库不可达时管理鉴权返回脱敏 503；已有事务内 app_settings 缺表经 Savepoint 回滚不污染外层事务。"""
    from sqlalchemy import text
    from app.db import get_engine

    db_path = _setup_env(tmp_path, monkeypatch, db_name="db_down_503.db", public_mode="1", admin_token="tok-503")
    headers = {"Authorization": "Bearer tok-503"}

    # 1. 模拟全库不可达：get_admin_account 抛 OperationalError -> GET/PUT/DELETE 与 auth/status 均返回 503
    def broken_get_admin_account(*args, **kwargs):
        raise OperationalError("SELECT admin_accounts", {}, RuntimeError("connection refused: secret_dsn"))

    with TestClient(app) as client:
        monkeypatch.setattr(main_mod, "get_admin_account", broken_get_admin_account)
        for method, path, body in (
            ("GET", "/api/admin/settings/runtime", None),
            (
                "PUT",
                "/api/admin/settings/runtime",
                {
                    "median_window_days": 30,
                    "rss_url": "https://rss.nodeseek.com/",
                    "display_timezone": "Asia/Shanghai",
                    "session_ttl_hours": 168,
                },
            ),
            ("DELETE", "/api/admin/settings/runtime", None),
            ("GET", "/api/admin/auth/status", None),
        ):
            resp = client.request(method, path, headers=headers, json=body)
            assert resp.status_code == 503, f"{method} {path} expected 503, got {resp.status_code}: {resp.text}"
            assert "secret_dsn" not in resp.text
            assert "OperationalError" not in resp.text

    # 2. 已有事务内 app_settings 缺表：Savepoint 回滚后外层事务保持健康，后续查询/提交不中断
    engine = get_engine(db_path=db_path)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE app_settings RENAME TO app_settings_tmp_bak"))
    try:
        with engine.begin() as conn:
            assert conn.in_transaction()
            cfg = admin_store.get_effective_runtime_settings_from_conn(conn)
            assert cfg["median_window_days"] == 30
            # 外层事务必须仍可执行后续 SQL
            assert conn.execute(text("SELECT 1")).scalar_one() == 1
    finally:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE app_settings_tmp_bak RENAME TO app_settings"))


def test_runtime_settings_multi_worker_cache_key_isolation_without_cache_clear(tmp_path, monkeypatch):
    """P1-5 回归：修改运行参数但模拟另一 Worker 未清空本地 api_cache，4 个核心读接口仍立刻命中新缓存键返回新窗口与新时区结果。"""
    from app.admin_store import RUNTIME_SETTINGS_KEY
    from app.db import dialect_insert, get_engine

    db_path = _setup_env(tmp_path, monkeypatch, db_name="multi_worker_cache.db", public_mode="0", admin_token="")
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "60")
    monkeypatch.delenv("MEDIAN_WINDOW_DAYS", raising=False)
    monkeypatch.delenv("DISPLAY_TIMEZONE", raising=False)

    posts = [
        # DMIT LAX.EB.WEE：3 条旧（溢价 300）+ 3 条近 7 天（溢价 100）
        {
            "post_id": "mw-d-old1",
            "title": "【出】DMIT LAX.EB.WEE 溢价300",
            "description": "",
            "category": "trade",
            "creator": "u1",
            "link": "https://www.nodeseek.com/post-9201-1",
            "pub_date": "2026-03-01T18:00:00+00:00",
        },
        {
            "post_id": "mw-d-old2",
            "title": "【出】DMIT LAX.EB.WEE 溢价300",
            "description": "",
            "category": "trade",
            "creator": "u2",
            "link": "https://www.nodeseek.com/post-9202-1",
            "pub_date": "2026-03-02T18:00:00+00:00",
        },
        {
            "post_id": "mw-d-old3",
            "title": "【出】DMIT LAX.EB.WEE 溢价300",
            "description": "",
            "category": "trade",
            "creator": "u3",
            "link": "https://www.nodeseek.com/post-9203-1",
            "pub_date": "2026-03-03T18:00:00+00:00",
        },
        {
            "post_id": "mw-d-new1",
            "title": "【出】DMIT LAX.EB.WEE 溢价100",
            "description": "",
            "category": "trade",
            "creator": "u4",
            "link": "https://www.nodeseek.com/post-9204-1",
            "pub_date": "2026-03-25T18:00:00+00:00",
        },
        {
            "post_id": "mw-d-new2",
            "title": "【出】DMIT LAX.EB.WEE 溢价100",
            "description": "",
            "category": "trade",
            "creator": "u5",
            "link": "https://www.nodeseek.com/post-9205-1",
            "pub_date": "2026-03-26T18:00:00+00:00",
        },
        {
            "post_id": "mw-d-new3",
            "title": "【出】DMIT LAX.EB.WEE 溢价100",
            "description": "",
            "category": "trade",
            "creator": "u6",
            "link": "https://www.nodeseek.com/post-9206-1",
            "pub_date": "2026-03-27T18:00:00+00:00",
        },
        # 第二个 SKU 供 compare 接口对比
        {
            "post_id": "mw-b-new1",
            "title": "【出】搬瓦工 MEGA BOX PRO 溢价50",
            "description": "",
            "category": "trade",
            "creator": "u7",
            "link": "https://www.nodeseek.com/post-9207-1",
            "pub_date": "2026-03-26T18:00:00+00:00",
        },
    ]
    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(conn, posts, is_demo=0, allow_llm=False)

    api_cache.clear()
    with TestClient(app) as client:
        # 1. 在默认 30 天 + Asia/Shanghai 下热身 4 个接口写入内存缓存
        ov0 = client.get("/api/overview?mode=real").json()
        assert next(c for c in ov0["featured_vendors"] if c["vendor"] == "DMIT")["median_premium_cny"] == 200.0

        skus0 = client.get("/api/skus?mode=real").json()["items"]
        dmit0 = next(i for i in skus0 if i["sku_key"] == "dmit:lax-eb-wee")
        assert dmit0["baseline_window_days"] == 30
        assert dmit0["median_ask_premium_cny"] == 200.0

        cmp0 = client.get("/api/skus/compare?skus=dmit:lax-eb-wee,bandwagonhost:megabox-pro&mode=real&days=90").json()
        assert cmp0["timezone"] == "Asia/Shanghai"
        cmp0_dmit = next(s for s in cmp0["series"] if s["sku_key"] == "dmit:lax-eb-wee")
        assert cmp0_dmit["baseline_window_days"] == 30
        assert cmp0_dmit["baseline_median_cny"] == 200.0

        tr0 = client.get("/api/skus/dmit:lax-eb-wee/trend?mode=real&days=90").json()
        assert tr0["timezone"] == "Asia/Shanghai"
        assert tr0["sku"]["baseline_window_days"] == 30
        assert tr0["sku"]["baseline_median_cny"] == 200.0

        # 2. 直接写数据库模拟另一个 Worker 更新了 runtime_settings（故意不调用 api_cache.clear()！）
        engine = get_engine(db_path=db_path)
        with engine.begin() as conn:
            stmt = dialect_insert(conn, app_settings).values(
                key=RUNTIME_SETTINGS_KEY,
                value_json=json.dumps(
                    {
                        "median_window_days": 7,
                        "rss_url": "https://rss.nodeseek.com/",
                        "display_timezone": "UTC",
                        "session_ttl_hours": 168,
                    }
                ),
                updated_at="2026-04-01T00:00:00+00:00",
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["key"],
                set_={"value_json": stmt.excluded.value_json, "updated_at": stmt.excluded.updated_at},
            )
            conn.execute(stmt)

        # 3. 同一进程未清缓存，4 个接口均立刻命中新缓存键并返回 7 天 / UTC 新结果
        ov1 = client.get("/api/overview?mode=real").json()
        assert next(c for c in ov1["featured_vendors"] if c["vendor"] == "DMIT")["median_premium_cny"] == 100.0

        skus1 = client.get("/api/skus?mode=real").json()["items"]
        dmit1 = next(i for i in skus1 if i["sku_key"] == "dmit:lax-eb-wee")
        assert dmit1["baseline_window_days"] == 7
        assert dmit1["median_ask_premium_cny"] == 100.0

        cmp1 = client.get("/api/skus/compare?skus=dmit:lax-eb-wee,bandwagonhost:megabox-pro&mode=real&days=90").json()
        assert cmp1["timezone"] == "UTC"
        cmp1_dmit = next(s for s in cmp1["series"] if s["sku_key"] == "dmit:lax-eb-wee")
        assert cmp1_dmit["baseline_window_days"] == 7
        assert cmp1_dmit["baseline_median_cny"] == 100.0

        tr1 = client.get("/api/skus/dmit:lax-eb-wee/trend?mode=real&days=90").json()
        assert tr1["timezone"] == "UTC"
        assert tr1["sku"]["baseline_window_days"] == 7
        assert tr1["sku"]["baseline_median_cny"] == 100.0


def test_patch_rss_sync_enabled_preserves_interval_csrf_and_rejects_corrupted_db(tmp_path, monkeypatch):
    """P1-C 回归：PATCH /api/admin/settings/rss-sync/enabled 仅原子切换 enabled、保留最新 interval_seconds、强制 CSRF 校验且不静默覆盖损坏配置。"""
    from app import admin_auth as admin_auth_mod
    from app.admin_store import RSS_SYNC_SETTINGS_KEY
    from app.db import dialect_insert, get_engine

    db_path = _setup_env(tmp_path, monkeypatch, db_name="patch_rss_enabled.db", public_mode="1", admin_token="")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "0")
    admin_auth_mod.create_initial_admin("patchadmin", "StrongPass#2026", db_path=db_path)

    with TestClient(app) as client:
        # 1. 未认证返回 401
        assert client.patch("/api/admin/settings/rss-sync/enabled", json={"enabled": False}).status_code == 401

        # 2. 登录获取 Session Cookie
        r_login = client.post(
            "/api/admin/auth/login",
            json={"username": "patchadmin", "password": "StrongPass#2026"},
            headers={"Origin": "http://testserver"},
        )
        assert r_login.status_code == 200

        csrf_headers = {"X-Requested-With": "XMLHttpRequest", "Origin": "http://testserver"}

        # 3. 缺 CSRF 头调用 PATCH 必须返回 403
        assert (
            client.patch("/api/admin/settings/rss-sync/enabled", json={"enabled": False}).status_code
            == 403
        )

        # 4. 先通过 PUT 将间隔设置为 600s、enabled=True
        r_put = client.put(
            "/api/admin/settings/rss-sync",
            headers=csrf_headers,
            json={"enabled": True, "interval_seconds": 600},
        )
        assert r_put.status_code == 200
        assert r_put.json()["interval_seconds"] == 600

        # 5. 缺 enabled 或传非布尔值必须返回 422
        for bad in ({}, {"enabled": "false"}, {"enabled": 0}, {"enabled": 1}):
            assert (
                client.patch("/api/admin/settings/rss-sync/enabled", headers=csrf_headers, json=bad).status_code
                == 422
            )

        # 6. 仅调用 PATCH 切换 enabled=False：必须完整保留 600s 间隔
        r_patch_off = client.patch(
            "/api/admin/settings/rss-sync/enabled",
            headers=csrf_headers,
            json={"enabled": False},
        )
        assert r_patch_off.status_code == 200
        d_off = r_patch_off.json()
        assert d_off["enabled"] is False
        assert d_off["interval_seconds"] == 600
        assert d_off["source"] == "db"

        # 再次开启也保留 600s
        r_patch_on = client.patch(
            "/api/admin/settings/rss-sync/enabled",
            headers=csrf_headers,
            json={"enabled": True},
        )
        assert r_patch_on.status_code == 200
        assert r_patch_on.json()["enabled"] is True
        assert r_patch_on.json()["interval_seconds"] == 600

        # 7. 数据库记录损坏时，PATCH 必须返回 503 且绝不静默覆盖损坏记录
        engine = get_engine(db_path=db_path)
        with engine.begin() as conn:
            stmt = dialect_insert(conn, app_settings).values(
                key=RSS_SYNC_SETTINGS_KEY,
                value_json="{broken-json",
                updated_at="2026-04-01T00:00:00+00:00",
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["key"],
                set_={"value_json": stmt.excluded.value_json, "updated_at": stmt.excluded.updated_at},
            )
            conn.execute(stmt)

        r_corrupt = client.patch(
            "/api/admin/settings/rss-sync/enabled",
            headers=csrf_headers,
            json={"enabled": False},
        )
        assert r_corrupt.status_code == 503
        # 确认原损坏记录未被静默覆盖
        with get_conn(db_path) as conn:
            raw_val = conn.execute(
                select(app_settings.c.value_json).where(app_settings.c.key == RSS_SYNC_SETTINGS_KEY)
            ).scalar_one()
            assert raw_val == "{broken-json"


def test_env_fixed_private_rss_url_allows_runtime_save_and_blocks_other_private_metadata_and_notify(
    tmp_path, monkeypatch
):
    """固定 NODESEEK_RSS_URL 内网反代精准放行：允许后台保留并修改其他参数，严禁其他私网、云元数据段与推送放行。"""
    db_path = _setup_env(
        tmp_path, monkeypatch, db_name="env_fixed_rss.db", public_mode="1", admin_token="fixed-rss-tok"
    )
    monkeypatch.setenv("NOTIFY_ALLOW_PRIVATE_URLS", "0")
    monkeypatch.setenv("NODESEEK_RSS_URL", "http://10.0.0.5:8080/nodeseek")
    headers = {"Authorization": "Bearer fixed-rss-tok"}

    with TestClient(app) as client:
        # 1. 未开 NOTIFY_ALLOW_PRIVATE_URLS，保留 env 固定内网反代地址并修改其他 3 项参数 -> 200 成功
        r_ok = client.put(
            "/api/admin/settings/runtime",
            headers=headers,
            json={
                "median_window_days": 14,
                "rss_url": "http://10.0.0.5:8080/nodeseek",
                "display_timezone": "UTC",
                "session_ttl_hours": 72,
            },
        )
        assert r_ok.status_code == 200, r_ok.text
        d_ok = r_ok.json()
        assert d_ok["median_window_days"] == 14
        assert d_ok["rss_url"] == "http://10.0.0.5:8080/nodeseek"
        assert d_ok["display_timezone"] == "UTC"
        assert d_ok["session_ttl_hours"] == 72

        # 2. 规范化等价（大小写 + 首尾空白）同样精确命中
        assert admin_store.is_env_configured_rss_url("  HTTP://10.0.0.5:8080/nodeseek  ") is True
        monkeypatch.setenv("NODESEEK_RSS_URL", "http://10.0.0.5:80")
        assert admin_store.is_env_configured_rss_url("http://10.0.0.5/") is True
        assert admin_store.is_env_configured_rss_url("http://10.0.0.5") is True
        monkeypatch.setenv("NODESEEK_RSS_URL", "http://10.0.0.5:8080/nodeseek")

        # 3. 后台改为其他任意私网/环回地址 -> 必须 422 拒绝，且文案绝不引导开 NOTIFY_ALLOW_PRIVATE_URLS
        for other_private in (
            "http://10.0.0.6:8080/rss",
            "http://127.0.0.1:8000/rss",
            "http://10.0.0.5:8080/other-path",
            "http://10.0.0.5:8080/nodeseek?extra=1",
        ):
            r_bad = client.put(
                "/api/admin/settings/runtime",
                headers=headers,
                json={
                    "median_window_days": 14,
                    "rss_url": other_private,
                    "display_timezone": "Asia/Shanghai",
                    "session_ttl_hours": 168,
                },
            )
            assert r_bad.status_code == 422, f"expected 422 for {other_private}, got {r_bad.status_code}"
            assert "NOTIFY_ALLOW_PRIVATE_URLS" not in r_bad.text
            assert "NODESEEK_RSS_URL" in r_bad.text

        # 4. 云元数据 / 链路本地 / 未指定段（含阿里云/AWS IPv6/Oracle/IPv4-mapped IPv6）即使写在 NODESEEK_RSS_URL
        #    或开启 NOTIFY_ALLOW_PRIVATE_URLS=1 也一律先硬拒绝 -> 422
        forbidden_metadata_urls = (
            "http://169.254.169.254/latest/meta-data",
            "http://100.100.100.200/latest/meta-data",
            "http://192.0.0.192/opc/v2/instance/",
            "http://[fd00:ec2::254]/latest/meta-data",
            "http://[::ffff:169.254.169.254]/latest/meta-data",
            "http://[::ffff:100.100.100.200]/latest/meta-data",
            "http://[::ffff:0.0.0.0]/rss",
            "http://0.0.0.0:8080/rss",
            "http://[fe80::1]/rss",
            "http://[::]/rss",
        )
        for allow_priv_flag in ("0", "1"):
            monkeypatch.setenv("NOTIFY_ALLOW_PRIVATE_URLS", allow_priv_flag)
            for forbidden_env in forbidden_metadata_urls:
                monkeypatch.setenv("NODESEEK_RSS_URL", forbidden_env)
                r_meta = client.put(
                    "/api/admin/settings/runtime",
                    headers=headers,
                    json={
                        "median_window_days": 30,
                        "rss_url": forbidden_env,
                        "display_timezone": "Asia/Shanghai",
                        "session_ttl_hours": 168,
                    },
                )
                assert r_meta.status_code == 422, (
                    f"expected 422 for forbidden env {forbidden_env} (allow_private={allow_priv_flag})"
                )
                assert "NOTIFY_ALLOW_PRIVATE_URLS" not in r_meta.text
        monkeypatch.setenv("NOTIFY_ALLOW_PRIVATE_URLS", "0")

        # 5. 推送通知 SSRF 限制完全不受 NODESEEK_RSS_URL 影响（即便目标恰好等于 NODESEEK_RSS_URL 也拒绝）
        monkeypatch.setenv("NODESEEK_RSS_URL", "http://10.0.0.5:8080/nodeseek")
        with pytest.raises(admin_store.AdminValidationError):
            admin_store.validate_notify_url(
                "http://10.0.0.5:8080/nodeseek",
                allow_private=False,
                field_name="webhook.url",
            )
        r_notify = client.put(
            "/api/admin/settings/notify",
            headers=headers,
            json={
                "enabled": True,
                "channels": {
                    "webhook": {
                        "enabled": True,
                        "url": "http://10.0.0.5:8080/nodeseek",
                    }
                },
                "rules": {
                    "alert_types": ["bargain_drop"],
                    "min_severity": "medium",
                    "max_per_round": 5,
                    "quiet_hours_enabled": False,
                    "quiet_hours_start": "23:00",
                    "quiet_hours_end": "08:00",
                    "custom_subscriptions": [],
                },
            },
        )
        assert r_notify.status_code == 422


def test_rss_sync_api_reports_effective_runner_worker_heartbeat_and_none_state(tmp_path, monkeypatch):
    """验证 /api/admin/settings/rss-sync 准确返回 external_worker / web_scheduler / none 真实执行器状态。"""
    db_path = _setup_env(
        tmp_path, monkeypatch, db_name="runner_status.db", public_mode="0", admin_token=""
    )
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")

    with TestClient(app) as client:
        # 1. ENABLE_SCHEDULER=0 且无活跃 worker、无 Web 租约 -> effective_runner="none"
        r_none = client.get("/api/admin/settings/rss-sync")
        assert r_none.status_code == 200
        d_none = r_none.json()
        assert d_none["scheduler_enabled"] is False
        assert d_none["worker_alive"] is False
        assert d_none["worker_last_heartbeat_at"] is None
        assert d_none["effective_runner"] == "none"

        # PUT / PATCH / DELETE 均包含一致的运行态字段
        r_put = client.put("/api/admin/settings/rss-sync", json={"enabled": True, "interval_seconds": 60})
        assert r_put.status_code == 200
        assert r_put.json()["effective_runner"] == "none"
        assert r_put.json()["worker_alive"] is False

        r_patch = client.patch("/api/admin/settings/rss-sync/enabled", json={"enabled": False})
        assert r_patch.status_code == 200
        assert r_patch.json()["effective_runner"] == "none"

        # 2. 仅写入 Worker 心跳但尚未持有统一执行租约时，严格按执行租约判定 -> effective_runner="none"；
        #    若此时 Web 仍持有执行租约 -> 即使 Worker 心跳在线仍如实报 "web_scheduler"；
        #    待 Worker 接管统一执行租约后 -> effective_runner="external_worker"
        assert admin_store.write_worker_heartbeat_db(instance_id="worker:12345", pid=12345, db_path=db_path) is True
        r_hb_only = client.get("/api/admin/settings/rss-sync")
        assert r_hb_only.status_code == 200
        assert r_hb_only.json()["worker_alive"] is True
        assert r_hb_only.json()["effective_runner"] == "none"

        assert (
            admin_store.acquire_or_renew_scheduler_lease(
                "worker:12345", "external_worker", ttl_seconds=90, db_path=db_path
            )
            is True
        )
        r_worker = client.get("/api/admin/settings/rss-sync")
        assert r_worker.status_code == 200
        d_worker = r_worker.json()
        assert d_worker["worker_alive"] is True
        assert isinstance(d_worker["worker_last_heartbeat_at"], str) and d_worker["worker_last_heartbeat_at"]
        assert d_worker["effective_runner"] == "external_worker"
        assert d_worker["runtime_status_error"] is False

        # DELETE 恢复默认也返回 external_worker
        r_del = client.delete("/api/admin/settings/rss-sync")
        assert r_del.status_code == 200
        assert r_del.json()["effective_runner"] == "external_worker"
        assert r_del.json()["worker_alive"] is True

        # 3. 独立 Worker 退出清理租约与心跳后，若其他 Web Worker 持有活跃调度租约 -> effective_runner="web_scheduler"
        admin_store.release_scheduler_lease("worker:12345", db_path=db_path)
        admin_store.clear_worker_heartbeat_db(db_path=db_path)
        assert admin_store.acquire_or_renew_web_scheduler_lease("web:peer:0001", ttl_seconds=90, db_path=db_path) is True
        r_lease = client.get("/api/admin/settings/rss-sync")
        assert r_lease.status_code == 200
        d_lease = r_lease.json()
        assert d_lease["worker_alive"] is False
        assert d_lease["effective_runner"] == "web_scheduler"

        # 3b. Web 持有租约期间 Worker 刚写心跳但尚未接管租约 -> 严格以有效租约 runner_type 报 "web_scheduler"
        assert admin_store.write_worker_heartbeat_db(instance_id="worker:handover", pid=23456, db_path=db_path) is True
        r_handover = client.get("/api/admin/settings/rss-sync")
        assert r_handover.status_code == 200
        assert r_handover.json()["worker_alive"] is True
        assert r_handover.json()["effective_runner"] == "web_scheduler"
        admin_store.clear_worker_heartbeat_db(db_path=db_path)

        # 4. P1-6：释放租约后，即使仅改环境变量 ENABLE_SCHEDULER=1 但无实际持租约的 Web 调度器 -> 仍严格返回 "none"！
        admin_store.release_web_scheduler_lease("web:peer:0001", db_path=db_path)
        monkeypatch.setenv("ENABLE_SCHEDULER", "1")
        r_no_lease = client.get("/api/admin/settings/rss-sync")
        assert r_no_lease.status_code == 200
        assert r_no_lease.json()["scheduler_enabled"] is True
        assert r_no_lease.json()["effective_runner"] == "none"

        # 5. P1-6 收尾：配置本身正常、仅运行态查询失败时，GET/PUT/PATCH/DELETE 均返回 200 + effective_runner="unknown" + runtime_status_error=True
        #    绝不误报 503 让前端误判配置损坏
        monkeypatch.setattr(
            main_mod,
            "get_scheduler_runtime_status",
            lambda: {
                "status_ok": False,
                "scheduler_enabled": True,
                "worker_alive": False,
                "worker_last_heartbeat_at": None,
                "web_scheduler_lease_alive": False,
                "effective_runner": "unknown",
            },
        )
        r_get_unk = client.get("/api/admin/settings/rss-sync")
        assert r_get_unk.status_code == 200
        assert r_get_unk.json()["effective_runner"] == "unknown"
        assert r_get_unk.json()["runtime_status_error"] is True

        r_put_unk = client.put("/api/admin/settings/rss-sync", json={"enabled": True, "interval_seconds": 90})
        assert r_put_unk.status_code == 200
        assert r_put_unk.json()["effective_runner"] == "unknown"
        assert r_put_unk.json()["runtime_status_error"] is True
        assert r_put_unk.json()["interval_seconds"] == 90

        r_patch_unk = client.patch("/api/admin/settings/rss-sync/enabled", json={"enabled": False})
        assert r_patch_unk.status_code == 200
        assert r_patch_unk.json()["effective_runner"] == "unknown"
        assert r_patch_unk.json()["runtime_status_error"] is True
        assert r_patch_unk.json()["enabled"] is False

        r_del_unk = client.delete("/api/admin/settings/rss-sync")
        assert r_del_unk.status_code == 200
        assert r_del_unk.json()["effective_runner"] == "unknown"
        assert r_del_unk.json()["runtime_status_error"] is True
        monkeypatch.setattr(main_mod, "get_scheduler_runtime_status", admin_store.get_scheduler_runtime_status)

    # 6. 真实 lifespan 以 ENABLE_SCHEDULER=1 启动（先暂停采集避免触发真实抓取）-> 自动持租约并返回 "web_scheduler"
    admin_store.save_rss_sync_settings({"enabled": False, "interval_seconds": 3600}, db_path=db_path)
    monkeypatch.setenv("ENABLE_SCHEDULER", "1")
    with TestClient(app) as client_live:
        r_live = client_live.get("/api/admin/settings/rss-sync")
        assert r_live.status_code == 200
        assert r_live.json()["effective_runner"] == "web_scheduler"
        assert r_live.json()["worker_alive"] is False

    # 7. P1-5 & P1-6：缺表或未初始化数据库时，get_scheduler_runtime_status 返回 status_ok=False / unknown，
    #    且 acquire_or_renew_web_scheduler_lease 严格返回 False 绝不误授租约
    absent_db = tmp_path / "never_created.db"
    st_absent = admin_store.get_scheduler_runtime_status(db_path=absent_db)
    assert st_absent["status_ok"] is False
    assert st_absent["effective_runner"] == "unknown"
    assert admin_store.acquire_or_renew_web_scheduler_lease("web:absent", db_path=absent_db) is False
    assert not absent_db.exists()

















