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

    with TestClient(app) as client:
        # 1. 公开模式未配置 ADMIN_TOKEN：状态可读，全部受保护接口统一 403
        st = client.get("/api/admin/auth/status")
        assert st.status_code == 200
        assert st.json() == {
            "public_mode": True,
            "admin_token_configured": False,
            "authenticated": False,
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
            "authenticated": False,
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
            "authenticated": False,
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
            "authenticated": True,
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




