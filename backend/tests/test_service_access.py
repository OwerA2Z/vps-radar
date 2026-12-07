from __future__ import annotations

import json
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import admin_cli
from app.admin_auth import create_initial_admin
from app.cache import api_cache
from app.db import app_settings, dialect_insert, dispose_all_engines, get_conn, init_db
from app.main import app
from app.service_access import (
    SERVICE_ACCESS_POLICY_KEY,
    SERVICE_ACCESS_REVISION_KEY,
    invalidate_service_access_cache,
)


def _setup_env(tmp_path, monkeypatch, *, public_mode: str = "1", admin_token: str = "ops-token"):
    db_path = tmp_path / "service_access.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", public_mode)
    monkeypatch.setenv("ADMIN_TOKEN", admin_token)
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "0")
    dispose_all_engines()
    invalidate_service_access_cache()
    api_cache.clear()
    init_db(db_path)
    return db_path


def test_all_api_routes_are_registered_and_mapped(tmp_path, monkeypatch):
    _setup_env(tmp_path, monkeypatch, public_mode="0", admin_token="")

    live_api_routes: set[tuple[str, str]] = set()
    for route in app.routes:
        if isinstance(route, APIRoute) and route.path.startswith("/api/"):
            for m in route.methods or ():
                if m not in {"HEAD", "OPTIONS"}:
                    live_api_routes.add((m, route.path))

    with TestClient(app) as client:
        resp = client.get("/api/admin/settings/services")
        assert resp.status_code == 200
        data = resp.json()

    managed_routes = {(r["method"], r["path"]) for r in data["routes"]}
    assert managed_routes == live_api_routes
    # 所有内置路由均已显式归类，不应落入 unclassified
    assert all(r["module_id"] != "unclassified" for r in data["routes"])
    module_ids = {m["module_id"] for m in data["modules"]}
    for r in data["routes"]:
        assert r["module_id"] in module_ids
        assert r["effective_access"] in {"public", "admin_only", "disabled"}
        assert r["min_access"] in {"public", "admin_only"}


def test_module_toggle_disables_and_restores_routes_with_503(tmp_path, monkeypatch):
    _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="secret-tok")
    headers = {"Authorization": "Bearer secret-tok"}

    with TestClient(app) as client:
        assert client.get("/api/traders").status_code == 200

        # 关闭 traders 模块
        r_off = client.patch(
            "/api/admin/settings/services/modules/traders",
            json={"enabled": False},
            headers=headers,
        )
        assert r_off.status_code == 200
        snap = r_off.json()
        assert snap["summary"]["disabled_modules"] == 1
        assert snap["revision"] >= 1

        # 再次请求 /api/traders 返回 503 且带清晰中文 detail
        r_blocked = client.get("/api/traders")
        assert r_blocked.status_code == 503
        assert "临时停用" in r_blocked.json()["detail"]

        # 即使管理员访问也被 503 拦截
        assert client.get("/api/traders", headers=headers).status_code == 503

        # /api/services/status 同步反映模块关闭
        st = client.get("/api/services/status").json()
        assert st["modules"]["traders"]["enabled"] is False
        assert st["modules"]["traders"]["accessible"] is False
        assert st["modules"]["traders"]["effective_access"] == "disabled"

        # 恢复开启后立即热生效
        r_on = client.patch(
            "/api/admin/settings/services/modules/traders",
            json={"enabled": True},
            headers=headers,
        )
        assert r_on.status_code == 200
        assert client.get("/api/traders").status_code == 200


def test_route_level_access_modes_and_session_csrf(tmp_path, monkeypatch):
    _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="secret-tok")
    create_initial_admin("admin", "StrongPass#2026")
    tok_headers = {"Authorization": "Bearer secret-tok"}

    with TestClient(app) as client:
        # 将公开查询接口 GET /api/skus 设为 admin_only
        r_set = client.patch(
            "/api/admin/settings/services/routes",
            json={"method": "GET", "path": "/api/skus", "access_mode": "admin_only"},
            headers=tok_headers,
        )
        assert r_set.status_code == 200

        # 匿名请求返 401
        assert client.get("/api/skus").status_code == 401
        # Token 管理员请求返 200
        assert client.get("/api/skus", headers=tok_headers).status_code == 200

        # 登录管理员账号（Session Cookie）同样可访问 GET /api/skus
        r_login = client.post(
            "/api/admin/auth/login",
            json={"username": "admin", "password": "StrongPass#2026"},
        )
        assert r_login.status_code == 200
        assert client.get("/api/skus").status_code == 200

        # 将 GET /api/skus 设为 disabled -> 管理员与匿名均 503
        r_dis = client.patch(
            "/api/admin/settings/services/routes",
            json={"method": "GET", "path": "/api/skus", "access_mode": "disabled"},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert r_dis.status_code == 200
        assert client.get("/api/skus").status_code == 503
        assert client.get("/api/skus", headers=tok_headers).status_code == 503

        # 传 access_mode=None 恢复默认（public）
        r_restore = client.patch(
            "/api/admin/settings/services/routes",
            json={"method": "GET", "path": "/api/skus", "access_mode": None},
            headers=tok_headers,
        )
        assert r_restore.status_code == 200
        # 退出登录后匿名也可访问
        client.post("/api/admin/auth/logout", headers={"X-Requested-With": "XMLHttpRequest"})
        assert client.get("/api/skus").status_code == 200


def test_public_mode_watchlist_and_alerts_write_overrides(tmp_path, monkeypatch):
    _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="secret-tok")
    create_initial_admin("admin", "StrongPass#2026")
    tok_headers = {"Authorization": "Bearer secret-tok"}

    with TestClient(app) as client:
        # 1. 默认无覆盖时，严格保持原有 PUBLIC_MODE=1 行为
        assert client.get("/api/watchlist").json() == {"items": [], "storage": "browser_local"}
        assert (
            client.post(
                "/api/watchlist",
                json={"target_type": "user", "target_value": "alice"},
                headers=tok_headers,
            ).status_code
            == 403
        )
        assert client.post("/api/alerts/read-all", headers=tok_headers).status_code == 403

        # 2. 将关注写接口与已读写接口覆盖为 admin_only
        for method, path in (
            ("POST", "/api/watchlist"),
            ("POST", "/api/watchlist/import"),
            ("DELETE", "/api/watchlist"),
            ("POST", "/api/alerts/read-all"),
            ("POST", "/api/alerts/{alert_id}/read"),
        ):
            r = client.patch(
                "/api/admin/settings/services/routes",
                json={"method": method, "path": path, "access_mode": "admin_only"},
                headers=tok_headers,
            )
            assert r.status_code == 200

        # 匿名调用写接口返 401；GET /api/watchlist 对匿名仍返 browser_local 空数组
        assert (
            client.post(
                "/api/watchlist",
                json={"target_type": "user", "target_value": "alice"},
            ).status_code
            == 401
        )
        assert client.get("/api/watchlist").json() == {"items": [], "storage": "browser_local"}

        # 管理员持 Token 可正常写入与读取服务端关注列表
        r_add = client.post(
            "/api/watchlist",
            json={"target_type": "user", "target_value": "alice", "note": "admin note"},
            headers=tok_headers,
        )
        assert r_add.status_code == 200
        r_wl_admin = client.get("/api/watchlist", headers=tok_headers).json()
        assert r_wl_admin["storage"] == "server"
        assert len(r_wl_admin["items"]) == 1
        assert r_wl_admin["items"][0]["target_value"] == "alice"

        # 管理员使用 Session Cookie 时必须通过 CSRF 校验，通过后同样可写
        assert (
            client.post(
                "/api/admin/auth/login",
                json={"username": "admin", "password": "StrongPass#2026"},
            ).status_code
            == 200
        )
        # 缺少 X-Requested-With 被 CSRF 拦截 403
        assert (
            client.post(
                "/api/watchlist",
                json={"target_type": "sku", "target_value": "dmit:lax-eb-wee"},
            ).status_code
            == 403
        )
        # 带上 X-Requested-With 写入成功
        assert (
            client.post(
                "/api/watchlist",
                json={"target_type": "sku", "target_value": "dmit:lax-eb-wee"},
                headers={"X-Requested-With": "XMLHttpRequest"},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/alerts/read-all",
                headers={"X-Requested-With": "XMLHttpRequest"},
            ).status_code
            == 200
        )

        # 退出登录
        client.post("/api/admin/auth/logout", headers={"X-Requested-With": "XMLHttpRequest"})

        # 3. 覆盖为 public 后，匿名也可读写服务端关注列表
        r_pub = client.patch(
            "/api/admin/settings/services/routes",
            json={"method": "POST", "path": "/api/watchlist", "access_mode": "public"},
            headers=tok_headers,
        )
        assert r_pub.status_code == 200
        assert (
            client.post(
                "/api/watchlist",
                json={"target_type": "user", "target_value": "bob"},
            ).status_code
            == 200
        )
        r_wl_pub = client.get("/api/watchlist").json()
        assert r_wl_pub["storage"] == "server"
        assert {it["target_value"] for it in r_wl_pub["items"]} >= {"alice", "bob"}

        # 4. 覆盖为 disabled 后统一返回 503
        r_dis = client.patch(
            "/api/admin/settings/services/routes",
            json={"method": "POST", "path": "/api/watchlist", "access_mode": "disabled"},
            headers=tok_headers,
        )
        assert r_dis.status_code == 200
        assert (
            client.post(
                "/api/watchlist",
                json={"target_type": "user", "target_value": "charlie"},
                headers=tok_headers,
            ).status_code
            == 503
        )


def test_lockout_protection_and_privilege_downgrade_guardrails(tmp_path, monkeypatch):
    db_path = _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="secret-tok")
    headers = {"Authorization": "Bearer secret-tok"}

    with TestClient(app) as client:
        # 1. 防锁死硬保护：禁用 core_system 返 422
        assert (
            client.patch(
                "/api/admin/settings/services/modules/core_system",
                json={"enabled": False},
                headers=headers,
            ).status_code
            == 422
        )
        assert (
            client.put(
                "/api/admin/settings/services",
                json={"modules": {"core_system": False}, "routes": {}},
                headers=headers,
            ).status_code
            == 422
        )

        # 尝试修改受保护核心路由均返 422
        for method, path in (
            ("GET", "/api/healthz"),
            ("GET", "/api/health"),
            ("GET", "/api/services/status"),
            ("POST", "/api/admin/auth/login"),
            ("GET", "/api/admin/auth/status"),
            ("GET", "/api/admin/settings/services"),
            ("PATCH", "/api/admin/settings/services/routes"),
            ("POST", "/api/admin/settings/services/reset"),
        ):
            r = client.patch(
                "/api/admin/settings/services/routes",
                json={"method": method, "path": path, "access_mode": "disabled"},
                headers=headers,
            )
            assert r.status_code == 422, f"expected 422 for {method} {path}"

        # 2. 权限防降级硬约束：严禁将 /api/admin/*、POST /api/sync、POST /api/demo/load、DELETE /api/demo 设为 public
        for method, path in (
            ("GET", "/api/admin/settings/ai"),
            ("PUT", "/api/admin/settings/ai"),
            ("GET", "/api/admin/vendors"),
            ("POST", "/api/admin/reparse"),
            ("POST", "/api/sync"),
            ("POST", "/api/demo/load"),
            ("DELETE", "/api/demo"),
        ):
            r = client.patch(
                "/api/admin/settings/services/routes",
                json={"method": method, "path": path, "access_mode": "public"},
                headers=headers,
            )
            assert r.status_code == 422, f"expected 422 for downgrade on {method} {path}"

        # 允许将这些管理接口设为 disabled（停用不降级）
        r_dis_demo = client.patch(
            "/api/admin/settings/services/routes",
            json={"method": "POST", "path": "/api/demo/load", "access_mode": "disabled"},
            headers=headers,
        )
        assert r_dis_demo.status_code == 200
        assert client.post("/api/demo/load", headers=headers).status_code == 503

        # 3. 即使数据库被手工篡改为 public 与关闭 core_system，运行时也绝不降级或锁死
        tampered = json.dumps(
            {
                "modules": {"core_system": False},
                "routes": {
                    "POST /api/sync": "public",
                    "GET /api/admin/settings/ai": "public",
                    "GET /api/healthz": "disabled",
                },
            }
        )
        with get_conn(db_path) as conn:
            stmt = dialect_insert(conn, app_settings).values(
                key=SERVICE_ACCESS_POLICY_KEY,
                value_json=tampered,
                updated_at="2026-12-07T00:00:00+00:00",
            ).on_conflict_do_update(
                index_elements=["key"],
                set_={"value_json": tampered},
            )
            conn.execute(stmt)
        invalidate_service_access_cache()

        assert client.get("/api/healthz").status_code == 200
        assert client.post("/api/sync").status_code == 401
        assert client.get("/api/admin/settings/ai").status_code == 401


def test_services_status_silent_admin_check_does_not_trigger_rate_limit(tmp_path, monkeypatch):
    _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="real-secret-token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "1")
    create_initial_admin("admin", "StrongPass#2026")

    with TestClient(app) as client:
        # 匿名调用
        r_anon = client.get("/api/services/status")
        assert r_anon.status_code == 200
        assert r_anon.json()["is_admin"] is False

        # 连续 25 次携带无效令牌与无效 Cookie 调用 /api/services/status：绝不 401、绝不 429、绝不污染防爆破桶
        for i in range(25):
            client.cookies.set("vps_radar_admin_session", f"fake-cookie-{i}")
            r_bad = client.get(
                "/api/services/status",
                headers={"Authorization": f"Bearer wrong-token-{i}"},
            )
            assert r_bad.status_code == 200
            assert r_bad.json()["is_admin"] is False
        client.cookies.clear()

        # 防爆破桶未被污染：随后正常管理员登录与令牌校验应直接 200
        r_verify = client.post(
            "/api/admin/auth/verify",
            headers={"Authorization": "Bearer real-secret-token"},
        )
        assert r_verify.status_code == 200

        # 携带正确令牌时 is_admin=True
        r_tok = client.get(
            "/api/services/status",
            headers={"Authorization": "Bearer real-secret-token"},
        )
        assert r_tok.status_code == 200
        assert r_tok.json()["is_admin"] is True

        # 登录后携带有效 Session Cookie 时 is_admin=True
        assert (
            client.post(
                "/api/admin/auth/login",
                json={"username": "admin", "password": "StrongPass#2026"},
            ).status_code
            == 200
        )
        r_sess = client.get("/api/services/status")
        assert r_sess.status_code == 200
        assert r_sess.json()["is_admin"] is True


def test_reset_api_and_admin_cli_reset_service_policy(tmp_path, monkeypatch, capsys):
    _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="secret-tok")
    headers = {"Authorization": "Bearer secret-tok"}

    with TestClient(app) as client:
        # 先通过 PUT 批量修改策略
        r_put = client.put(
            "/api/admin/settings/services",
            json={
                "modules": {"traders": False, "calculator": False},
                "routes": {"GET /api/skus": "admin_only"},
            },
            headers=headers,
        )
        assert r_put.status_code == 200
        assert client.get("/api/traders").status_code == 503
        assert client.get("/api/calculator/meta").status_code == 503
        assert client.get("/api/skus").status_code == 401

        # API 一键重置
        r_reset = client.post("/api/admin/settings/services/reset", headers=headers)
        assert r_reset.status_code == 200
        assert r_reset.json()["summary"]["customized_total"] == 0
        assert client.get("/api/traders").status_code == 200
        assert client.get("/api/calculator/meta").status_code == 200
        assert client.get("/api/skus").status_code == 200

        # 再次停用模块后使用 admin_cli reset-service-policy 恢复
        assert (
            client.patch(
                "/api/admin/settings/services/modules/traders",
                json={"enabled": False},
                headers=headers,
            ).status_code
            == 200
        )
        assert client.get("/api/traders").status_code == 503

        exit_code = admin_cli.main(["reset-service-policy"])
        assert exit_code == 0
        out = capsys.readouterr().out
        assert "已重置为系统默认" in out

        assert client.get("/api/traders").status_code == 200


def test_corrupted_policy_json_fails_safe_without_overwriting_db(tmp_path, monkeypatch, caplog):
    db_path = _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="secret-tok")
    corrupted_raw = "{not-valid-json!!!"
    headers = {"Authorization": "Bearer secret-tok"}

    with get_conn(db_path) as conn:
        stmt = dialect_insert(conn, app_settings).values(
            key=SERVICE_ACCESS_POLICY_KEY,
            value_json=corrupted_raw,
            updated_at="2026-12-07T00:00:00+00:00",
        ).on_conflict_do_update(
            index_elements=["key"],
            set_={"value_json": corrupted_raw},
        )
        conn.execute(stmt)
    invalidate_service_access_cache()

    with TestClient(app) as client:
        with caplog.at_level("WARNING"):
            # 前台正常可用（回退默认策略），管理接口仍严格受保护
            assert client.get("/api/traders").status_code == 200
            assert client.get("/api/admin/settings/ai").status_code == 401
            snap = client.get("/api/admin/settings/services", headers=headers)
            assert snap.status_code == 200
            assert snap.json()["source"] == "error"
            assert snap.json()["corrupted"] is True

    # 验证数据库原损坏内容未被静默覆写
    with get_conn(db_path) as conn:
        row = conn.execute(
            select(app_settings.c.value_json).where(app_settings.c.key == SERVICE_ACCESS_POLICY_KEY)
        ).first()
    assert row is not None
    assert row[0] == corrupted_raw


def test_cross_worker_revision_refresh(tmp_path, monkeypatch):
    db_path = _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="secret-tok")

    with TestClient(app) as client:
        # 预热缓存
        assert client.get("/api/traders").status_code == 200

        # 模拟另一 worker 直接写入 DB 并递增 revision
        payload = json.dumps({"modules": {"traders": False}, "routes": {}})
        with get_conn(db_path) as conn:
            conn.execute(
                dialect_insert(conn, app_settings)
                .values(
                    key=SERVICE_ACCESS_POLICY_KEY,
                    value_json=payload,
                    updated_at="2026-12-07T01:00:00+00:00",
                )
                .on_conflict_do_update(index_elements=["key"], set_={"value_json": payload})
            )
            conn.execute(
                dialect_insert(conn, app_settings)
                .values(
                    key=SERVICE_ACCESS_REVISION_KEY,
                    value_json="99",
                    updated_at="2026-12-07T01:00:00+00:00",
                )
                .on_conflict_do_update(index_elements=["key"], set_={"value_json": "99"})
            )

        # 过期当前缓存 TTL（把 checked_at 设为过去），触发 revision 校验热刷新
        from app import service_access as sa_mod

        with sa_mod._POLICY_CACHE_LOCK:
            for entry in sa_mod._POLICY_CACHE.values():
                entry.checked_at -= 10.0

        assert client.get("/api/traders").status_code == 503


def test_unclassified_route_auto_discovery_defaults():
    from app.service_access import _infer_route_def

    r_pub = _infer_route_def("GET", "/api/future/demo-widget")
    assert r_pub.module_id == "unclassified"
    assert r_pub.min_access == "public"
    assert r_pub.default_access == "public"
    assert r_pub.protected is False

    r_adm = _infer_route_def("POST", "/api/admin/future/action")
    assert r_adm.module_id == "unclassified"
    assert r_adm.min_access == "admin_only"
    assert r_adm.default_access == "admin_only"
    assert r_adm.protected is False


def test_concurrent_patch_preserves_both_updates_without_lost_restrictions(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="secret-tok")
    headers = {"Authorization": "Bearer secret-tok"}

    def _patch_mod():
        with TestClient(app) as c:
            return c.patch(
                "/api/admin/settings/services/modules/traders",
                json={"enabled": False},
                headers=headers,
            )

    def _patch_route():
        with TestClient(app) as c:
            return c.patch(
                "/api/admin/settings/services/routes",
                json={"method": "GET", "path": "/api/skus", "access_mode": "admin_only"},
                headers=headers,
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_patch_mod)
        f2 = pool.submit(_patch_route)
        r1 = f1.result()
        r2 = f2.result()

    assert r1.status_code == 200
    assert r2.status_code == 200

    with TestClient(app) as client:
        snap = client.get("/api/admin/settings/services", headers=headers).json()
        assert snap["revision"] == 2
        traders_mod = next(m for m in snap["modules"] if m["module_id"] == "traders")
        skus_route = next(r for r in snap["routes"] if r["key"] == "GET /api/skus")
        assert traders_mod["enabled"] is False
        assert skus_route["override_access"] == "admin_only"
        assert client.get("/api/traders").status_code == 503
        assert client.get("/api/skus").status_code == 401


def test_corrupted_policy_blocks_incremental_patch_with_409_until_reset_or_put(
    tmp_path, monkeypatch
):
    db_path = _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="secret-tok")
    headers = {"Authorization": "Bearer secret-tok"}
    corrupted_raw = "{corrupted_json_keep_intact"

    with get_conn(db_path) as conn:
        conn.execute(
            dialect_insert(conn, app_settings)
            .values(
                key=SERVICE_ACCESS_POLICY_KEY,
                value_json=corrupted_raw,
                updated_at="2026-12-07T00:00:00+00:00",
            )
            .on_conflict_do_update(index_elements=["key"], set_={"value_json": corrupted_raw})
        )
        conn.execute(
            dialect_insert(conn, app_settings)
            .values(
                key=SERVICE_ACCESS_REVISION_KEY,
                value_json="7",
                updated_at="2026-12-07T00:00:00+00:00",
            )
            .on_conflict_do_update(index_elements=["key"], set_={"value_json": "7"})
        )
    invalidate_service_access_cache()

    with TestClient(app) as client:
        r_mod = client.patch(
            "/api/admin/settings/services/modules/traders",
            json={"enabled": False},
            headers=headers,
        )
        assert r_mod.status_code == 409

        r_route = client.patch(
            "/api/admin/settings/services/routes",
            json={"method": "GET", "path": "/api/skus", "access_mode": "admin_only"},
            headers=headers,
        )
        assert r_route.status_code == 409

        # 原损坏记录与 revision 均原封不动
        with get_conn(db_path) as conn:
            row_pol = conn.execute(
                select(app_settings.c.value_json).where(
                    app_settings.c.key == SERVICE_ACCESS_POLICY_KEY
                )
            ).first()
            row_rev = conn.execute(
                select(app_settings.c.value_json).where(
                    app_settings.c.key == SERVICE_ACCESS_REVISION_KEY
                )
            ).first()
        assert row_pol is not None and row_pol[0] == corrupted_raw
        assert row_rev is not None and row_rev[0] == "7"

        # 通过 PUT 显式全量覆盖可恢复
        r_put = client.put(
            "/api/admin/settings/services",
            json={"modules": {"traders": False}, "routes": {}},
            headers=headers,
        )
        assert r_put.status_code == 200
        assert r_put.json()["revision"] == 8
        assert r_put.json()["corrupted"] is False
        assert client.get("/api/traders").status_code == 503


def test_strict_payload_validation_rejects_missing_or_unknown_fields(tmp_path, monkeypatch):
    _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="secret-tok")
    headers = {"Authorization": "Bearer secret-tok"}

    with TestClient(app) as client:
        # 先设置一条访问限制
        assert (
            client.patch(
                "/api/admin/settings/services/routes",
                json={"method": "GET", "path": "/api/skus", "access_mode": "admin_only"},
                headers=headers,
            ).status_code
            == 200
        )
        assert client.get("/api/skus").status_code == 401

        # 1. PATCH 路由漏传 access_mode 或拼错字段名 -> 422 且不解除已有访问限制
        assert (
            client.patch(
                "/api/admin/settings/services/routes",
                json={"method": "GET", "path": "/api/skus"},
                headers=headers,
            ).status_code
            == 422
        )
        assert (
            client.patch(
                "/api/admin/settings/services/routes",
                json={"method": "GET", "path": "/api/skus", "accessMode": "public"},
                headers=headers,
            ).status_code
            == 422
        )
        assert (
            client.patch(
                "/api/admin/settings/services/routes",
                json={
                    "method": "GET",
                    "path": "/api/skus",
                    "access_mode": "public",
                    "unknown": 1,
                },
                headers=headers,
            ).status_code
            == 422
        )

        # 2. PATCH 模块漏传或多余字段 -> 422
        assert (
            client.patch(
                "/api/admin/settings/services/modules/traders",
                json={},
                headers=headers,
            ).status_code
            == 422
        )
        assert (
            client.patch(
                "/api/admin/settings/services/modules/traders",
                json={"enabled": False, "extra": True},
                headers=headers,
            ).status_code
            == 422
        )

        # 3. PUT 传空对象、缺字段或未知字段 -> 422 且不清空已有策略
        for bad_body in (
            {},
            {"modules": {}},
            {"routes": {}},
            {"modules": {}, "routes": {}, "extra": 1},
        ):
            assert (
                client.put(
                    "/api/admin/settings/services",
                    json=bad_body,
                    headers=headers,
                ).status_code
                == 422
            )

        # 原限制仍然有效
        assert client.get("/api/skus").status_code == 401


def test_public_mode_alerts_watchlist_and_capabilities_end_to_end(tmp_path, monkeypatch):
    from app.collector import upsert_posts_and_analyze
    from app.db import alerts as alerts_table

    db_path = _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="secret-tok")
    headers = {"Authorization": "Bearer secret-tok"}

    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "99001",
                    "creator": "TraderAlpha",
                    "category": "trade",
                    "pub_date": "2026-04-05T12:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 溢价110出 原油",
                    "description": "测试帖子",
                    "link": "https://www.nodeseek.com/post-99001-1",
                }
            ],
            is_demo=0,
            allow_llm=False,
        )
        conn.execute(
            dialect_insert(conn, alerts_table).values(
                alert_key="test:alert:1",
                alert_type="price_spike",
                severity="high",
                creator="TraderAlpha",
                sku_key="dmit:lax-eb-wee",
                post_id="99001",
                title="测试预警",
                summary="测试摘要",
                detail_json="{}",
                is_read=0,
                created_at="2026-04-05T12:05:00+00:00",
                is_demo=0,
            )
        )

    with TestClient(app) as client:
        # 1. /api/services/status 不暴露后台运维模块，带 Cache-Control: no-store
        r_st_anon = client.get("/api/services/status")
        assert r_st_anon.status_code == 200
        assert r_st_anon.headers.get("cache-control") == "no-store"
        st_anon = r_st_anon.json()
        assert "sync_ops" not in st_anon["modules"]
        assert "core_system" not in st_anon["modules"]
        assert "overview" in st_anon["modules"]
        assert st_anon["capabilities"]["watchlist"]["use_server_storage"] is False
        assert st_anon["capabilities"]["alerts_read"]["use_server_storage"] is False
        assert st_anon["capabilities"]["digest_card_visible"] is True

        # 2. 将关注写入与预警已读写入覆盖为 admin_only
        for method, path in (
            ("POST", "/api/watchlist"),
            ("DELETE", "/api/watchlist"),
            ("POST", "/api/alerts/{alert_id}/read"),
            ("POST", "/api/alerts/read-all"),
        ):
            assert (
                client.patch(
                    "/api/admin/settings/services/routes",
                    json={"method": method, "path": path, "access_mode": "admin_only"},
                    headers=headers,
                ).status_code
                == 200
            )

        # 管理员看到服务端存储能力开启，匿名仍为浏览器本地模式
        st_admin = client.get("/api/services/status", headers=headers).json()
        assert st_admin["capabilities"]["watchlist"]["use_server_storage"] is True
        assert st_admin["capabilities"]["watchlist"]["can_create"] is True
        assert st_admin["capabilities"]["watchlist"]["can_import"] is False
        assert st_admin["capabilities"]["alerts_read"]["use_server_storage"] is True
        assert st_admin["capabilities"]["alerts_read"]["can_mark_read"] is True

        st_anon2 = client.get("/api/services/status").json()
        assert st_anon2["capabilities"]["watchlist"]["use_server_storage"] is False
        assert st_anon2["capabilities"]["alerts_read"]["use_server_storage"] is False

        # 管理员标记单条预警已读 -> GET /api/alerts 对管理员回显 is_read=True，且匿名不泄露
        alerts_admin_before = client.get("/api/alerts?mode=real", headers=headers)
        assert alerts_admin_before.status_code == 200
        assert alerts_admin_before.headers.get("cache-control") == "no-store"
        alert_id = alerts_admin_before.json()["items"][0]["id"]
        assert alerts_admin_before.json()["items"][0]["is_read"] is False

        assert (
            client.post(
                f"/api/alerts/{alert_id}/read",
                json={"is_read": True},
                headers=headers,
            ).status_code
            == 200
        )

        alerts_admin_after = client.get("/api/alerts?mode=real", headers=headers).json()
        assert alerts_admin_after["items"][0]["is_read"] is True
        assert alerts_admin_after["unread_count"] == 0

        # 匿名调用 GET /api/alerts 仍按公网本地模式返回 is_read=False
        alerts_anon_after = client.get("/api/alerts?mode=real").json()
        assert alerts_anon_after["items"][0]["is_read"] is False

        # 管理员写入关注 -> GET /api/watchlist 与 GET /api/traders?only_watched=true 联动生效
        assert (
            client.post(
                "/api/watchlist",
                json={"target_type": "user", "target_value": "TraderAlpha"},
                headers=headers,
            ).status_code
            == 200
        )
        r_wl = client.get("/api/watchlist", headers=headers)
        assert r_wl.headers.get("cache-control") == "no-store"
        assert r_wl.json()["storage"] == "server"
        assert len(r_wl.json()["items"]) == 1

        traders_watched = client.get(
            "/api/traders?mode=real&only_watched=true", headers=headers
        ).json()
        assert [t["creator"] for t in traders_watched["items"]] == ["TraderAlpha"]
        assert traders_watched["items"][0]["is_watched"] is True

        # digest_card_visible 精准跟随 GET /api/digests
        assert (
            client.patch(
                "/api/admin/settings/services/routes",
                json={"method": "GET", "path": "/api/digests/latest", "access_mode": "disabled"},
                headers=headers,
            ).status_code
            == 200
        )
        assert client.get("/api/services/status").json()["capabilities"]["digest_card_visible"] is True

        assert (
            client.patch(
                "/api/admin/settings/services/routes",
                json={"method": "GET", "path": "/api/digests", "access_mode": "admin_only"},
                headers=headers,
            ).status_code
            == 200
        )
        assert client.get("/api/services/status").json()["capabilities"]["digest_card_visible"] is False
        assert (
            client.get("/api/services/status", headers=headers).json()["capabilities"][
                "digest_card_visible"
            ]
            is True
        )


def test_must_change_password_cookie_blocked_on_dynamic_admin_only_route(tmp_path, monkeypatch):
    from app.admin_auth import reset_admin_password

    _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="secret-tok")
    create_initial_admin("admin", "InitPass#2026")
    reset_admin_password(
        "InitPass#2026",
        must_change_password=True,
        issue_new_session=False,
    )
    tok_headers = {"Authorization": "Bearer secret-tok"}

    with TestClient(app) as client:
        assert (
            client.patch(
                "/api/admin/settings/services/routes",
                json={"method": "GET", "path": "/api/skus", "access_mode": "admin_only"},
                headers=tok_headers,
            ).status_code
            == 200
        )

        r_login = client.post(
            "/api/admin/auth/login",
            json={"username": "admin", "password": "InitPass#2026"},
        )
        assert r_login.status_code == 200
        assert r_login.json()["must_change_password"] is True

        # 未改密会话访问动态 admin_only 接口被 403 拦截，且 /api/services/status 视为未就绪管理员
        r_skus = client.get("/api/skus")
        assert r_skus.status_code == 403
        assert "修改初始密码" in r_skus.json()["detail"]
        assert client.get("/api/services/status").json()["is_admin"] is False


def test_native_admin_route_single_failure_counted_once_and_head_case_consistency(
    tmp_path, monkeypatch
):
    from app import rate_limit as rl_mod
    from app.service_access import evaluate_route_access

    _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="secret-tok")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "1")
    headers = {"Authorization": "Bearer secret-tok"}

    with TestClient(app) as client:
        # 1. 单次错误令牌调用原生已挂 Depends(_require_admin) 接口仅记 1 次失败，绝不翻倍
        calls: list[int] = []
        orig_record = rl_mod.record_admin_auth_failure

        def _spy_record(req):
            calls.append(1)
            return orig_record(req)

        monkeypatch.setattr("app.main.record_admin_auth_failure", _spy_record)
        r_bad = client.get(
            "/api/admin/settings/ai",
            headers={"Authorization": "Bearer wrong-token"},
        )
        assert r_bad.status_code == 401
        assert len(calls) == 1

        # 2. 小写 method 正常归一，大小写错误路径拒绝 404，HEAD 与 GET 策略一致
        r_lower = client.patch(
            "/api/admin/settings/services/routes",
            json={"method": "get", "path": "/api/skus", "access_mode": "disabled"},
            headers=headers,
        )
        assert r_lower.status_code == 200
        assert evaluate_route_access("HEAD", "/api/skus").effective_access == "disabled"
        assert evaluate_route_access("GET", "/api/skus").effective_access == "disabled"

        r_bad_case = client.patch(
            "/api/admin/settings/services/routes",
            json={"method": "GET", "path": "/API/skus", "access_mode": "disabled"},
            headers=headers,
        )
        assert r_bad_case.status_code == 404


def test_watchlist_import_redacts_items_when_watchlist_read_is_restricted(tmp_path, monkeypatch):
    _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="secret-tok")
    headers = {"Authorization": "Bearer secret-tok"}

    with TestClient(app) as client:
        # 1. 管理员先写入一条带私密备注的全局关注项
        for m, p, mode in (
            ("POST", "/api/watchlist", "admin_only"),
            ("GET", "/api/watchlist", "admin_only"),
            ("POST", "/api/watchlist/import", "public"),
        ):
            assert (
                client.patch(
                    "/api/admin/settings/services/routes",
                    json={"method": m, "path": p, "access_mode": mode},
                    headers=headers,
                ).status_code
                == 200
            )

        assert (
            client.post(
                "/api/watchlist",
                json={
                    "target_type": "user",
                    "target_value": "SecretVIP",
                    "note": "top-secret-admin-note",
                },
                headers=headers,
            ).status_code
            == 200
        )

        # 2. 匿名调用公开的 POST /api/watchlist/import：导入计数正常，但绝不回显全局关注列表与私密备注
        r_anon_imp = client.post(
            "/api/watchlist/import",
            json={"mode": "merge", "users": ["PublicUser"], "skus": []},
        )
        assert r_anon_imp.status_code == 200
        assert r_anon_imp.headers.get("cache-control") == "no-store"
        body_anon = r_anon_imp.json()
        assert body_anon["items"] == []
        assert body_anon["items_redacted"] is True
        assert body_anon["imported_users"] == 1
        assert "SecretVIP" not in json.dumps(body_anon)
        assert "top-secret-admin-note" not in json.dumps(body_anon)

        # 3. 管理员具备 GET /api/watchlist 读权限，导入可正常回显最新列表
        r_adm_imp = client.post(
            "/api/watchlist/import",
            json={"mode": "merge", "users": ["AdminAdded"], "skus": []},
            headers=headers,
        )
        assert r_adm_imp.status_code == 200
        body_adm = r_adm_imp.json()
        assert body_adm["items_redacted"] is False
        assert {it["target_value"] for it in body_adm["items"]} >= {
            "SecretVIP",
            "PublicUser",
            "AdminAdded",
        }

        # 4. 若 GET /api/watchlist 设为 disabled，则即使管理员导入也不返回全局列表
        assert (
            client.patch(
                "/api/admin/settings/services/routes",
                json={"method": "GET", "path": "/api/watchlist", "access_mode": "disabled"},
                headers=headers,
            ).status_code
            == 200
        )
        r_dis_imp = client.post(
            "/api/watchlist/import",
            json={"mode": "merge", "users": ["AnotherUser"], "skus": []},
            headers=headers,
        )
        assert r_dis_imp.status_code == 200
        assert r_dis_imp.json()["items"] == []
        assert r_dis_imp.json()["items_redacted"] is True


def test_cache_publish_rejects_stale_normal_and_corrupted_snapshots(tmp_path, monkeypatch):
    import time
    from app import service_access as sa_mod

    db_path = _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="secret-tok")
    cache_key = sa_mod._db_cache_key(db_path)

    # 先发布 revision=2 的健康快照（traders 已停用）
    rev2 = sa_mod._PolicyCacheEntry(
        checked_at=time.monotonic(),
        revision=2,
        modules={"traders": False},
        routes={},
        updated_at="2026-12-07T02:00:00+00:00",
        source="db",
        corrupted=False,
        revision_known=True,
    )
    published = sa_mod._publish_cached_snapshot(cache_key, rev2)
    assert published.revision == 2
    assert published.modules == {"traders": False}

    # 迟到到达的 revision=1 正常快照（traders 未停用）必须被拒绝，不得回退缓存
    stale_ok = sa_mod._PolicyCacheEntry(
        checked_at=time.monotonic(),
        revision=1,
        modules={},
        routes={},
        updated_at="2026-12-07T01:00:00+00:00",
        source="default",
        corrupted=False,
        revision_known=True,
    )
    res1 = sa_mod._publish_cached_snapshot(cache_key, stale_ok)
    assert res1.revision == 2
    assert res1.modules == {"traders": False}

    # 迟到到达的 revision=1 损坏快照同样必须被拒绝，不得覆写 revision=2
    stale_corrupted = sa_mod._PolicyCacheEntry(
        checked_at=time.monotonic(),
        revision=1,
        modules={},
        routes={},
        updated_at="2026-12-07T01:00:00+00:00",
        source="error",
        corrupted=True,
        revision_known=True,
    )
    res2 = sa_mod._publish_cached_snapshot(cache_key, stale_corrupted)
    assert res2.revision == 2
    assert res2.corrupted is False
    assert res2.modules == {"traders": False}


def test_local_mode_watchlist_admin_only_consistent_across_all_read_endpoints(
    tmp_path, monkeypatch
):
    from app.collector import upsert_posts_and_analyze

    db_path = _setup_env(tmp_path, monkeypatch, public_mode="0", admin_token="local-secret")
    headers = {"Authorization": "Bearer local-secret"}

    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "77001",
                    "creator": "LocalTrader01",
                    "category": "trade",
                    "pub_date": "2026-04-05T12:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 溢价110出 原油",
                    "description": "本地模式关注一致性测试",
                    "link": "https://www.nodeseek.com/post-77001-1",
                },
                {
                    "post_id": "77002",
                    "creator": "LocalTrader02",
                    "category": "trade",
                    "pub_date": "2026-04-05T13:00:00+00:00",
                    "title": "【出】瓦工 BiggerBox Pro 溢价90出 原油",
                    "description": "本地模式对比机型测试",
                    "link": "https://www.nodeseek.com/post-77002-1",
                },
            ],
            is_demo=0,
            allow_llm=False,
        )

    with TestClient(app) as client:
        # 管理员先添加关注用户与关注 SKU，再将 GET /api/watchlist 设为 admin_only
        assert (
            client.post(
                "/api/watchlist",
                json={"target_type": "user", "target_value": "LocalTrader01"},
                headers=headers,
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/watchlist",
                json={"target_type": "sku", "target_value": "dmit:lax-eb-wee"},
                headers=headers,
            ).status_code
            == 200
        )
        assert (
            client.patch(
                "/api/admin/settings/services/routes",
                json={"method": "GET", "path": "/api/watchlist", "access_mode": "admin_only"},
                headers=headers,
            ).status_code
            == 200
        )

        # 匿名调用：GET /api/watchlist 401；5 个读接口均不泄露 is_watched 且不按服务端关注过滤，并带 no-store
        assert client.get("/api/watchlist").status_code == 401

        r_skus_anon = client.get("/api/skus?mode=real")
        assert r_skus_anon.headers.get("cache-control") == "no-store"
        assert all(item["is_watched"] is False for item in r_skus_anon.json()["items"])

        r_cmp_anon = client.get("/api/skus/compare?skus=dmit:lax-eb-wee,bwh:biggerbox-pro&mode=real")
        assert r_cmp_anon.headers.get("cache-control") == "no-store"
        assert all(s["is_watched"] is False for s in r_cmp_anon.json()["series"])

        r_trend_anon = client.get("/api/skus/dmit:lax-eb-wee/trend?mode=real")
        assert r_trend_anon.headers.get("cache-control") == "no-store"
        assert r_trend_anon.json()["sku"]["is_watched"] is False

        r_traders_anon = client.get("/api/traders?mode=real&only_watched=true")
        assert r_traders_anon.headers.get("cache-control") == "no-store"
        assert len(r_traders_anon.json()["items"]) == 2
        assert all(t["is_watched"] is False for t in r_traders_anon.json()["items"])

        r_user_anon = client.get("/api/users/LocalTrader01?mode=real")
        assert r_user_anon.headers.get("cache-control") == "no-store"
        assert r_user_anon.json()["profile"]["is_watched"] is False

        # 管理员调用：全部 5 个读接口与 GET /api/watchlist 一致识别管理员，正确返回 is_watched=True 与 only_watched 过滤
        assert client.get("/api/watchlist", headers=headers).json()["storage"] == "server"

        skus_adm = {i["sku_key"]: i["is_watched"] for i in client.get("/api/skus?mode=real", headers=headers).json()["items"]}
        assert skus_adm["dmit:lax-eb-wee"] is True

        cmp_adm = {
            s["sku_key"]: s["is_watched"]
            for s in client.get(
                "/api/skus/compare?skus=dmit:lax-eb-wee,bwh:biggerbox-pro&mode=real",
                headers=headers,
            ).json()["series"]
        }
        assert cmp_adm["dmit:lax-eb-wee"] is True

        assert (
            client.get("/api/skus/dmit:lax-eb-wee/trend?mode=real", headers=headers).json()["sku"][
                "is_watched"
            ]
            is True
        )

        traders_adm = client.get("/api/traders?mode=real&only_watched=true", headers=headers).json()[
            "items"
        ]
        assert [t["creator"] for t in traders_adm] == ["LocalTrader01"]
        assert traders_adm[0]["is_watched"] is True

        assert (
            client.get("/api/users/LocalTrader01?mode=real", headers=headers).json()["profile"][
                "is_watched"
            ]
            is True
        )


def test_services_status_min_revision_forces_immediate_cross_worker_refresh(tmp_path, monkeypatch):
    db_path = _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="secret-tok")

    with TestClient(app) as client:
        # 预热本进程缓存（TTL 内 revision=0）
        r0 = client.get("/api/services/status")
        assert r0.status_code == 200
        assert r0.json()["revision"] == 0
        assert r0.json()["modules"]["traders"]["enabled"] is True

        # 模拟另一 Worker 直接更新 DB 为 revision=10（不清除本进程缓存、仍在 2 秒 TTL 内）
        payload = json.dumps({"modules": {"traders": False}, "routes": {}})
        with get_conn(db_path) as conn:
            conn.execute(
                dialect_insert(conn, app_settings)
                .values(
                    key=SERVICE_ACCESS_POLICY_KEY,
                    value_json=payload,
                    updated_at="2026-12-07T03:00:00+00:00",
                )
                .on_conflict_do_update(index_elements=["key"], set_={"value_json": payload})
            )
            conn.execute(
                dialect_insert(conn, app_settings)
                .values(
                    key=SERVICE_ACCESS_REVISION_KEY,
                    value_json="10",
                    updated_at="2026-12-07T03:00:00+00:00",
                )
                .on_conflict_do_update(index_elements=["key"], set_={"value_json": "10"})
            )

        # 携带 min_revision=10 立即强制单飞重读 DB 并返回新 revision
        r1 = client.get("/api/services/status?min_revision=10")
        assert r1.status_code == 200
        assert r1.json()["revision"] == 10
        assert r1.json()["modules"]["traders"]["enabled"] is False


def test_alerts_read_revision_cross_worker_cache_invalidation(tmp_path, monkeypatch):
    from app.admin_store import bump_alerts_read_revision_in_conn
    from app.analyzer import mark_all_alerts_read
    from app.db import ADVISORY_LOCK_ADMIN, alerts as alerts_table, get_write_conn

    db_path = _setup_env(tmp_path, monkeypatch, public_mode="0", admin_token="")
    # 开启 30 秒响应缓存，验证跨 Worker 标记已读时不依赖本进程 api_cache.clear()
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "30")

    with get_conn(db_path) as conn:
        conn.execute(
            dialect_insert(conn, alerts_table).values(
                alert_key="cross:worker:alert:1",
                alert_type="price_spike",
                severity="high",
                creator="WorkerUser",
                sku_key="dmit:lax-eb-wee",
                post_id="p1",
                title="跨进程已读缓存测试预警",
                summary="摘要",
                detail_json="{}",
                is_read=0,
                created_at="2026-04-05T12:00:00+00:00",
                is_demo=0,
            )
        )

    with TestClient(app) as client:
        ov1 = client.get("/api/overview?mode=real").json()
        al1 = client.get("/api/alerts?mode=real").json()
        assert ov1["stats"]["unread_alerts"] == 1
        assert al1["unread_count"] == 1
        assert al1["items"][0]["is_read"] is False

        # 模拟另一 Worker 直接更新 DB 并递增 alerts_read_revision（不调用本进程 api_cache.clear()）
        with get_write_conn(db_path, lock_id=ADVISORY_LOCK_ADMIN) as conn:
            mark_all_alerts_read(conn, mode="real")
            bump_alerts_read_revision_in_conn(conn)

        ov2 = client.get("/api/overview?mode=real").json()
        al2 = client.get("/api/alerts?mode=real").json()
        assert ov2["stats"]["unread_alerts"] == 0
        assert al2["unread_count"] == 0
        assert al2["items"][0]["is_read"] is True


def test_watchlist_import_uses_fresh_db_policy_inside_write_lock(tmp_path, monkeypatch):
    """P1-1 回归：进程内缓存仍为 public，但 DB 已收紧 GET /api/watchlist 为 admin_only 时，匿名导入不得回显全局列表。"""
    db_path = _setup_env(tmp_path, monkeypatch, public_mode="1", admin_token="secret-tok")
    headers = {"Authorization": "Bearer secret-tok"}

    with TestClient(app) as client:
        # 1. 先配置 POST import=public、POST watchlist=admin_only（此时 GET /api/watchlist 仍为 public）并预热缓存
        assert (
            client.put(
                "/api/admin/settings/services",
                json={
                    "modules": {},
                    "routes": {
                        "POST /api/watchlist": "admin_only",
                        "POST /api/watchlist/import": "public",
                    },
                },
                headers=headers,
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/watchlist",
                json={"target_type": "user", "target_value": "HiddenVIP", "note": "private-note"},
                headers=headers,
            ).status_code
            == 200
        )
        # 预热本进程缓存，此时缓存认为 GET /api/watchlist 是 public
        assert client.get("/api/watchlist").json()["storage"] == "server"

        # 2. 模拟另一 Worker 直接把 DB 中的 GET /api/watchlist 收紧为 admin_only（本进程缓存尚未过期）
        tightened = json.dumps(
            {
                "modules": {},
                "routes": {
                    "GET /api/watchlist": "admin_only",
                    "POST /api/watchlist": "admin_only",
                    "POST /api/watchlist/import": "public",
                },
            }
        )
        with get_conn(db_path) as conn:
            conn.execute(
                dialect_insert(conn, app_settings)
                .values(
                    key=SERVICE_ACCESS_POLICY_KEY,
                    value_json=tightened,
                    updated_at="2026-12-07T04:00:00+00:00",
                )
                .on_conflict_do_update(index_elements=["key"], set_={"value_json": tightened})
            )
            conn.execute(
                dialect_insert(conn, app_settings)
                .values(
                    key=SERVICE_ACCESS_REVISION_KEY,
                    value_json="20",
                    updated_at="2026-12-07T04:00:00+00:00",
                )
                .on_conflict_do_update(index_elements=["key"], set_={"value_json": "20"})
            )

        # 3. 本进程仍在 2 秒缓存 TTL 内：匿名调用导入必须在写锁内直读 DB 策略，绝不回显 HiddenVIP
        r_imp = client.post(
            "/api/watchlist/import",
            json={"mode": "merge", "users": ["AnonNew"], "skus": []},
        )
        assert r_imp.status_code == 200
        assert r_imp.headers.get("cache-control") == "no-store"
        body = r_imp.json()
        assert body["items"] == []
        assert body["items_redacted"] is True
        assert body["imported_users"] == 1
        assert "HiddenVIP" not in json.dumps(body)
        assert "private-note" not in json.dumps(body)


def test_route_guard_applies_min_revision_before_503_block(tmp_path, monkeypatch):
    """P1-2 回归：旧 Worker 缓存停用 rev=1、DB 已恢复 rev=2，带 min_revision=2 调用 GET /api/watchlist 不被 503 拦截。"""
    db_path = _setup_env(tmp_path, monkeypatch, public_mode="0", admin_token="secret-tok")
    headers = {"Authorization": "Bearer secret-tok"}

    with TestClient(app) as client:
        # 1. 先停用 watchlist 模块（rev=1），确认本进程缓存生效并拦截 503
        r_off = client.patch(
            "/api/admin/settings/services/modules/watchlist",
            json={"enabled": False},
            headers=headers,
        )
        assert r_off.status_code == 200
        assert r_off.json()["revision"] == 1
        assert client.get("/api/watchlist").status_code == 503

        # 2. 模拟另一 Worker 直接在 DB 恢复 watchlist（rev=2），本进程缓存仍停留在 rev=1 且在 2 秒 TTL 内
        restored = json.dumps({"modules": {}, "routes": {}})
        with get_conn(db_path) as conn:
            conn.execute(
                dialect_insert(conn, app_settings)
                .values(
                    key=SERVICE_ACCESS_POLICY_KEY,
                    value_json=restored,
                    updated_at="2026-12-07T04:05:00+00:00",
                )
                .on_conflict_do_update(index_elements=["key"], set_={"value_json": restored})
            )
            conn.execute(
                dialect_insert(conn, app_settings)
                .values(
                    key=SERVICE_ACCESS_REVISION_KEY,
                    value_json="2",
                    updated_at="2026-12-07T04:05:00+00:00",
                )
                .on_conflict_do_update(index_elements=["key"], set_={"value_json": "2"})
            )

        # 3. 带 min_revision=2 调用 GET /api/watchlist：路由守卫先按 min_revision 刷新，直接 200 放行并返回服务端列表
        r_ok = client.get("/api/watchlist?min_revision=2")
        assert r_ok.status_code == 200
        assert r_ok.json()["storage"] == "server"

        # 4. 请求尚不存在的 min_revision=999 时，明确返回 503 可重试错误
        r_pending_wl = client.get("/api/watchlist?min_revision=999")
        assert r_pending_wl.status_code == 503
        assert r_pending_wl.json()["error_code"] == "service_policy_revision_pending"
        assert r_pending_wl.headers.get("retry-after") == "1"

        r_pending_st = client.get("/api/services/status?min_revision=999")
        assert r_pending_st.status_code == 503
        assert r_pending_st.json()["error_code"] == "service_policy_revision_pending"




