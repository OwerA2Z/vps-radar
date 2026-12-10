from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app import main as main_mod
from app.admin_auth import (
    ADMIN_SESSION_COOKIE_NAME,
    authenticate_and_create_admin_session,
    create_initial_admin,
    hash_session_token,
    reset_admin_password,
    revoke_admin_session,
)
from app.cache import api_cache
from app.db import admin_sessions, dispose_all_engines, get_conn, init_db
from app.main import app
from app.rate_limit import reset_rate_limiter
from app.service_access import (
    get_app_relative_path,
    invalidate_service_access_cache,
    is_forced_admin_path,
    is_forced_admin_request,
    is_public_admin_auth_route,
    is_public_mode_disabled_doc_path,
    normalize_security_path,
)

BACKEND_ROOT = Path(__file__).resolve().parents[1]

EXACT_ANONYMOUS_ADMIN_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/admin/auth/status"),
        ("POST", "/api/admin/auth/login"),
        ("POST", "/api/admin/auth/logout"),
    }
)


def _setup_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    db_name: str = "fail_closed.db",
    public_mode: str = "1",
    admin_token: str = "",
    rate_limit_enabled: str = "0",
) -> Path:
    db_path = tmp_path / db_name
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", public_mode)
    monkeypatch.setenv("ADMIN_TOKEN", admin_token)
    monkeypatch.setenv("ADMIN_AUTO_BOOTSTRAP", "0")
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "0")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", rate_limit_enabled)
    dispose_all_engines()
    invalidate_service_access_cache()
    api_cache.clear()
    reset_rate_limiter()
    init_db(db_path)
    return db_path


def iter_effective_api_routes(routes: list[Any]) -> list[tuple[str, str]]:
    """展开顶层 APIRoute 与 include_router() 注册的子路由，返回去重后的 (METHOD, path) 列表。"""
    result: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for ctx in iter_route_contexts(routes):
        orig = ctx.original_route
        if not isinstance(orig, APIRoute):
            continue
        effective_path = ctx.path or orig.path
        if not effective_path:
            continue
        for raw_method in sorted(ctx.methods or orig.methods or ()):
            method = str(raw_method).upper()
            pair = (method, effective_path)
            if pair not in seen:
                seen.add(pair)
                result.append(pair)
    return result


def _materialize_path(template: str) -> str:
    return re.sub(r"\{[^}]+\}", "1", template)


@contextmanager
def _temporary_routes(register_fn: Callable[[FastAPI], None]) -> Iterator[None]:
    """在 serve_spa 之前注册临时路由，并在退出时完整还原 routes、lifespan_context 与 openapi_schema。"""
    orig_routes = list(app.router.routes)
    orig_lifespan = app.router.lifespan_context
    orig_openapi = app.openapi_schema

    spa_routes = [
        r for r in app.router.routes if getattr(r, "path", None) == "/{full_path:path}"
    ]
    non_spa_routes = [r for r in app.router.routes if r not in spa_routes]

    try:
        app.router.routes[:] = non_spa_routes
        register_fn(app)
        app.router.routes.extend(spa_routes)
        app.openapi_schema = None
        yield
    finally:
        app.router.routes[:] = orig_routes
        app.router.lifespan_context = orig_lifespan
        app.openapi_schema = orig_openapi


async def _asgi_request(
    asgi_app: Any,
    *,
    method: str,
    path: str,
    root_path: str = "",
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    client: tuple[str, int] = ("127.0.0.1", 50000),
) -> tuple[int, dict[str, str], bytes]:
    """直接向 ASGI 应用发起原始 HTTP 请求，保留未经 httpx 规范化的 path 与自定义 root_path。"""
    raw_headers: list[tuple[bytes, bytes]] = [(b"host", b"testserver")]
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    if body and not any(k == b"content-length" for k, _ in raw_headers):
        raw_headers.append((b"content-length", str(len(body)).encode("latin-1")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "root_path": root_path,
        "query_string": b"",
        "headers": raw_headers,
        "client": client,
        "server": ("testserver", 80),
    }

    body_sent = False

    async def receive() -> dict[str, Any]:
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    status_code = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
            for k, v in message.get("headers", ()):
                resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    await asgi_app(scope, receive, send)
    return status_code, resp_headers, b"".join(chunks)


def _create_admin(
    db_path: Path,
    username: str,
    password: str,
    *,
    must_change_password: bool = False,
) -> None:
    create_initial_admin(username, password, db_path=db_path)
    if must_change_password:
        reset_admin_password(
            password,
            username=username,
            must_change_password=True,
            db_path=db_path,
        )


def _create_session_cookie(db_path: Path, username: str, password: str) -> str:
    auth_res = authenticate_and_create_admin_session(username, password, db_path=db_path)
    assert auth_res is not None
    _, raw_token, _ = auth_res
    return raw_token


def test_path_and_guard_helpers_unit():
    assert normalize_security_path("//api/admin/auth/status") == "/api/admin/auth/status"
    assert normalize_security_path("///api/public/../admin/settings/ai") == "/api/admin/settings/ai"
    assert normalize_security_path("/docs/") == "/docs"

    assert is_forced_admin_path("/api/admin") is True
    assert is_forced_admin_path("/api/admin/settings/ai") is True
    assert is_forced_admin_path("/api/sync") is True
    assert is_forced_admin_path("/api/demo") is True
    assert is_forced_admin_path("/api/demo/load") is True
    assert is_forced_admin_path("/api/administrator") is False
    assert is_forced_admin_path("/api/sync-status") is False
    assert is_forced_admin_path("/api/demo-info") is False

    assert is_public_admin_auth_route("GET", "/api/admin/auth/status") is True
    assert is_public_admin_auth_route("GET", "/api/admin/auth/status/") is False
    assert is_public_admin_auth_route("HEAD", "/api/admin/auth/status") is False
    assert is_public_admin_auth_route("GET", "//api/admin/auth/status") is False
    assert is_forced_admin_request("OPTIONS", "/api/admin/_test-options") is True
    assert is_forced_admin_request("GET", "/api/admin/auth/status") is False
    assert is_forced_admin_request("GET", "/api/admin/auth/status/") is True

    assert is_public_mode_disabled_doc_path("/docs") is True
    assert is_public_mode_disabled_doc_path("/docs/") is True
    assert is_public_mode_disabled_doc_path("/docs/oauth2-redirect") is True
    assert is_public_mode_disabled_doc_path("/redoc") is True
    assert is_public_mode_disabled_doc_path("/openapi.json") is True
    assert is_public_mode_disabled_doc_path("/overview") is False

    # get_app_relative_path 与 Starlette get_route_path 逐字节一致
    assert get_app_relative_path({"path": "/radar/api/admin", "root_path": "/radar"}) == "/api/admin"
    assert (
        get_app_relative_path({"path": "/radar//api/admin", "root_path": "/radar/"}) == "/api/admin"
    )
    assert get_app_relative_path({"path": "//api/admin", "root_path": "/"}) == "/api/admin"
    assert get_app_relative_path({"path": "/api/admin", "root_path": "/"}) == "/api/admin"


def test_ac01_dynamic_unprotected_routes_fail_closed_and_plain_options(tmp_path, monkeypatch):
    """AC-01: 5 类不带 Depends(_require_admin) 的动态临时路由（含默认 APIRouter、精确 /api/admin、普通 OPTIONS）默认拒绝。"""
    db_path = _setup_env(tmp_path, monkeypatch, db_name="ac01.db", public_mode="1", admin_token="")
    called: list[str] = []

    def _register(target_app: FastAPI) -> None:
        @target_app.get("/api/admin/auth/_test-unprotected")
        def _auth_unprotected():
            called.append("auth")
            return {"ok": "auth"}

        @target_app.get("/api/admin/settings/services/_test-unprotected")
        def _services_unprotected():
            called.append("services")
            return {"ok": "services"}

        @target_app.get("/api/admin/_test-new-feature")
        def _new_feature():
            called.append("feature")
            return {"ok": "feature"}

        @target_app.options("/api/admin/_test-options")
        def _plain_options():
            called.append("options")
            return {"ok": "options"}

        plain_router = APIRouter()

        @plain_router.get("/api/admin/_test-router")
        def _router_unprotected():
            called.append("router")
            return {"ok": "router"}

        @plain_router.get("/api/admin")
        def _exact_admin():
            called.append("exact_admin")
            return {"ok": "exact_admin"}

        target_app.include_router(plain_router)

    targets = [
        ("GET", "/api/admin/auth/_test-unprotected"),
        ("GET", "/api/admin/settings/services/_test-unprotected"),
        ("GET", "/api/admin/_test-new-feature"),
        ("GET", "/api/admin/_test-router"),
        ("GET", "/api/admin"),
        ("OPTIONS", "/api/admin/_test-options"),
    ]

    with _temporary_routes(_register):
        # 1. PUBLIC_MODE=1 无账号无 Token：匿名全部 403，业务逻辑未执行
        with TestClient(app) as anon_pub:
            for method, path in targets:
                resp = anon_pub.request(method, path)
                assert resp.status_code == 403, f"{method} {path} expected 403, got {resp.status_code}"
                assert resp.headers.get("cache-control") == "private, no-store"
        assert called == []

        # 2. 创建管理员账号后：匿名全部 401（含无 ACRM 的普通 OPTIONS），业务逻辑未执行
        create_initial_admin("root_admin", "StrongPass#2026!", db_path=db_path)
        with TestClient(app) as anon_client:
            for method, path in targets:
                resp = anon_client.request(method, path)
                assert resp.status_code == 401, f"{method} {path} expected 401, got {resp.status_code}"
                assert resp.headers.get("cache-control") == "private, no-store"

            # 仅带 Origin 缺 Access-Control-Request-Method 仍属普通 OPTIONS，必须走鉴权返回 401
            r_opt_no_acrm = anon_client.options(
                "/api/admin/_test-options",
                headers={"Origin": "http://testserver"},
            )
            assert r_opt_no_acrm.status_code == 401
            assert r_opt_no_acrm.headers.get("cache-control") == "private, no-store"
            assert called == []

            # 真正 CORS 预检（OPTIONS + Origin + Access-Control-Request-Method）由 CORSMiddleware 接管，不进入业务处理器
            # 具体允许/拒绝源的 CORS 头断言由 AC-05 子进程隔离导入期 CORS_ALLOW_ORIGINS 后验证
            r_preflight = anon_client.options(
                "/api/admin/_test-options",
                headers={
                    "Origin": "https://console.example.com",
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert r_preflight.status_code in (200, 400)
            assert r_preflight.headers.get("cache-control") == "private, no-store"
            assert called == []

        # 3. 携带有效管理员会话：全部返回 200 且业务逻辑正常执行
        with TestClient(app) as admin_client:
            r_login = admin_client.post(
                "/api/admin/auth/login",
                json={"username": "root_admin", "password": "StrongPass#2026!"},
            )
            assert r_login.status_code == 200
            for method, path in targets:
                resp = admin_client.request(method, path)
                assert resp.status_code == 200, f"{method} {path} expected 200, got {resp.status_code}"
                assert resp.headers.get("cache-control") == "private, no-store"
            assert set(called) == {"auth", "services", "feature", "router", "exact_admin", "options"}


def test_ac02_exact_whitelist_and_path_method_variants_blocked(tmp_path, monkeypatch):
    """AC-02: 仅精确 3 例外允许匿名访问，任何路径或方法变形一律拦截。"""
    db_path = _setup_env(tmp_path, monkeypatch, db_name="ac02.db", public_mode="1", admin_token="tok-ac02")
    create_initial_admin("secret_admin_user", "StrongPass#2026!", db_path=db_path)

    with TestClient(app) as client:
        # 1. 精确 3 例外放行
        r_status = client.get("/api/admin/auth/status")
        assert r_status.status_code == 200
        assert r_status.headers.get("cache-control") == "private, no-store"
        st_json = r_status.json()
        assert st_json["authenticated"] is False
        assert st_json["username"] is None
        assert "secret_admin_user" not in r_status.text
        assert "tok-ac02" not in r_status.text

        r_login = client.post(
            "/api/admin/auth/login",
            json={"username": "secret_admin_user", "password": "WrongPassword!"},
        )
        assert r_login.status_code == 401
        assert "用户名或密码错误" in r_login.json()["detail"]
        assert r_login.headers.get("cache-control") == "private, no-store"

        r_logout = client.post("/api/admin/auth/logout")
        assert r_logout.status_code == 200
        assert r_logout.json() == {"authenticated": False}
        assert r_logout.headers.get("cache-control") == "private, no-store"

    # 2. 路径与方法变形（通过原始 ASGI 请求避免 httpx 客户端自动折叠 // 与 ..）
    variants = [
        ("GET", "/api/admin/auth/status/"),
        ("HEAD", "/api/admin/auth/status"),
        ("GET", "//api/admin/auth/status"),
        ("POST", "/api/admin/auth/status"),
        ("GET", "/api/admin/auth/../settings/ai"),
        ("GET", "/api/public/../admin/settings/ai"),
        ("GET", "/api/admin"),
        ("GET", "/api/admin/auth/login"),
        ("POST", "/api/admin/auth/login/"),
        ("POST", "/api/admin/auth/logout/"),
    ]
    for method, raw_path in variants:
        status, headers, _ = asyncio.run(_asgi_request(app, method=method, path=raw_path))
        assert status in (401, 403), f"{method} {raw_path} expected 401/403, got {status}"
        assert headers.get("cache-control") == "private, no-store"


def test_ac03_full_effective_routes_audit_anonymous_denied(tmp_path, monkeypatch):
    """AC-03: 展开有效路由（含 include_router 与精确 /api/admin）的全量匿名拒绝审计。"""
    db_path = _setup_env(tmp_path, monkeypatch, db_name="ac03.db", public_mode="1", admin_token="")

    # 元验证：确保有效路由枚举器确实捕获 include_router() 子路由、精确 /api/admin 及显式注册的 HEAD 路由
    def _register_meta(target_app: FastAPI) -> None:
        r = APIRouter()

        @r.get("/api/admin")
        def _meta_exact():
            return {"ok": True}

        @r.get("/api/admin/_test-router")
        def _meta_sub():
            return {"ok": True}

        @r.head("/api/admin/_test-head")
        def _meta_head():
            return None

        target_app.include_router(r)

    with _temporary_routes(_register_meta):
        expanded = set(iter_effective_api_routes(app.routes))
        assert ("GET", "/api/admin") in expanded
        assert ("GET", "/api/admin/_test-router") in expanded
        assert ("HEAD", "/api/admin/_test-head") in expanded

    admin_routes = [
        (m, p)
        for m, p in iter_effective_api_routes(app.routes)
        if is_forced_admin_path(p, method=m)
    ]
    assert len(admin_routes) >= 51
    assert ("POST", "/api/sync") in admin_routes
    assert ("POST", "/api/demo/load") in admin_routes
    assert ("DELETE", "/api/demo") in admin_routes

    guarded_routes = [pair for pair in admin_routes if pair not in EXACT_ANONYMOUS_ADMIN_ROUTES]

    # 1. PUBLIC_MODE=1 无账号无 Token：全量非白名单受管路由匿名返回 403
    with TestClient(app) as client_no_auth:
        for method, template in guarded_routes:
            path = _materialize_path(template)
            resp = client_no_auth.request(method, path)
            assert resp.status_code == 403, f"[no-auth] {method} {path} got {resp.status_code}"
            assert resp.headers.get("cache-control") == "private, no-store"

    # 2. 已建管理员账号：全量非白名单受管路由匿名返回 401
    create_initial_admin("audit_admin", "AuditPass#2026!", db_path=db_path)
    with TestClient(app) as client_auth:
        for method, template in guarded_routes:
            path = _materialize_path(template)
            resp = client_auth.request(method, path)
            assert resp.status_code == 401, f"[auth] {method} {path} got {resp.status_code}"
            assert resp.headers.get("cache-control") == "private, no-store"


def test_ac04_full_admin_write_routes_cookie_csrf_audit(tmp_path, monkeypatch):
    """AC-04: 全量管理写接口 Cookie CSRF 审计（缺 X-Requested-With / 跨源 Origin 均 403，/verify 仅认 Token 返 401）。"""
    db_path = _setup_env(tmp_path, monkeypatch, db_name="ac04.db", public_mode="1", admin_token="")
    create_initial_admin("csrf_admin", "CsrfPass#2026!", db_path=db_path)

    write_routes = [
        (m, p)
        for m, p in iter_effective_api_routes(app.routes)
        if is_forced_admin_path(p, method=m) and m in {"POST", "PUT", "PATCH", "DELETE"}
    ]
    assert len(write_routes) >= 30

    with TestClient(app, base_url="http://testserver") as client:
        r_login = client.post(
            "/api/admin/auth/login",
            json={"username": "csrf_admin", "password": "CsrfPass#2026!"},
        )
        assert r_login.status_code == 200

        for method, template in write_routes:
            path = _materialize_path(template)

            if (method, template) == ("POST", "/api/admin/auth/login"):
                r_cross = client.post(
                    path,
                    headers={"Origin": "https://evil.example.com"},
                    json={"username": "csrf_admin", "password": "CsrfPass#2026!"},
                )
                assert r_cross.status_code == 403
                assert r_cross.headers.get("cache-control") == "private, no-store"
                continue

            if (method, template) == ("POST", "/api/admin/auth/verify"):
                r_verify = client.post(
                    path,
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
                assert r_verify.status_code == 401
                assert r_verify.headers.get("cache-control") == "private, no-store"
                continue

            # 1) 缺 X-Requested-With -> 403（对 /logout 亦在吊销会话前拦截）
            r_no_hdr = client.request(method, path)
            assert r_no_hdr.status_code == 403, f"[no-xrw] {method} {path} got {r_no_hdr.status_code}"
            assert r_no_hdr.headers.get("cache-control") == "private, no-store"

            # 2) 带 X-Requested-With + 跨源 Origin -> 403
            r_evil = client.request(
                method,
                path,
                headers={
                    "X-Requested-With": "XMLHttpRequest",
                    "Origin": "https://evil.example.com",
                },
            )
            assert r_evil.status_code == 403, f"[evil-origin] {method} {path} got {r_evil.status_code}"
            assert r_evil.headers.get("cache-control") == "private, no-store"

        # 确认整个写接口 CSRF 审计过程中（含非法 /logout）会话未被吊销
        assert client.get("/api/admin/settings/ai").status_code == 200


def test_ac05_cors_preflight_and_cross_origin_error_headers(tmp_path):
    """AC-05: 显式 CORS_ALLOW_ORIGINS 下允许预检 200 / 拒绝预检 400 / 跨源 401 与 500 均带正确 CORS 与 private, no-store。"""
    db_path = tmp_path / "ac05_cors.db"
    script = """
import json
from fastapi.testclient import TestClient
from app.main import app

@app.get("/api/admin/_test-cors-500")
def _boom():
    raise RuntimeError("cors-internal-secret-boom")

# 将临时路由移到 serve_spa 之前
spa = [r for r in app.router.routes if getattr(r, "path", None) == "/{full_path:path}"]
app.router.routes[:] = [r for r in app.router.routes if r not in spa] + spa

with TestClient(app, raise_server_exceptions=False) as client:
    r_ok = client.options(
        "/api/admin/settings/ai",
        headers={
            "Origin": "https://admin.example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    r_bad = client.options(
        "/api/admin/settings/ai",
        headers={
            "Origin": "https://evil.example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    r_401 = client.get(
        "/api/admin/settings/ai",
        headers={"Origin": "https://admin.example.com"},
    )
    r_500 = client.get(
        "/api/admin/_test-cors-500",
        headers={
            "Origin": "https://admin.example.com",
            "Authorization": "Bearer cors-tok-123",
        },
    )
    print(json.dumps({
        "ok_status": r_ok.status_code,
        "ok_acao": r_ok.headers.get("access-control-allow-origin"),
        "ok_acac": r_ok.headers.get("access-control-allow-credentials"),
        "ok_cc": r_ok.headers.get("cache-control"),
        "bad_status": r_bad.status_code,
        "bad_acao": r_bad.headers.get("access-control-allow-origin"),
        "bad_cc": r_bad.headers.get("cache-control"),
        "e401_status": r_401.status_code,
        "e401_acao": r_401.headers.get("access-control-allow-origin"),
        "e401_acac": r_401.headers.get("access-control-allow-credentials"),
        "e401_cc": r_401.headers.get("cache-control"),
        "e500_status": r_500.status_code,
        "e500_acao": r_500.headers.get("access-control-allow-origin"),
        "e500_cc": r_500.headers.get("cache-control"),
        "e500_leaked": "cors-internal-secret-boom" in r_500.text,
    }))
"""
    env = os.environ.copy()
    env.update(
        {
            "RADAR_DB_PATH": str(db_path),
            "ENABLE_SCHEDULER": "0",
            "PUBLIC_MODE": "1",
            "ADMIN_TOKEN": "cors-tok-123",
            "ADMIN_AUTO_BOOTSTRAP": "0",
            "CORS_ALLOW_ORIGINS": "https://admin.example.com",
            "RATE_LIMIT_ENABLED": "0",
        }
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(BACKEND_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["ok_status"] == 200
    assert data["ok_acao"] == "https://admin.example.com"
    assert data["ok_acac"] == "true"
    assert data["ok_cc"] == "private, no-store"

    assert data["bad_status"] == 400
    assert data["bad_acao"] is None
    assert data["bad_cc"] == "private, no-store"

    assert data["e401_status"] == 401
    assert data["e401_acao"] == "https://admin.example.com"
    assert data["e401_acac"] == "true"
    assert data["e401_cc"] == "private, no-store"

    assert data["e500_status"] == 500
    assert data["e500_acao"] == "https://admin.example.com"
    assert data["e500_cc"] == "private, no-store"
    assert data["e500_leaked"] is False

    # 默认 CORS 配置（未设置 CORS_ALLOW_ORIGINS -> "*"）隔离验证
    default_script = """
import json
from fastapi.testclient import TestClient
from app.main import app

with TestClient(app) as client:
    r_pre = client.options(
        "/api/admin/settings/ai",
        headers={
            "Origin": "https://console.example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    print(json.dumps({
        "status": r_pre.status_code,
        "acao": r_pre.headers.get("access-control-allow-origin"),
        "cc": r_pre.headers.get("cache-control"),
    }))
"""
    default_env = os.environ.copy()
    default_env.pop("CORS_ALLOW_ORIGINS", None)
    default_env.update(
        {
            "RADAR_DB_PATH": str(tmp_path / "ac05_cors_default.db"),
            "ENABLE_SCHEDULER": "0",
            "PUBLIC_MODE": "1",
            "ADMIN_TOKEN": "cors-tok-123",
            "ADMIN_AUTO_BOOTSTRAP": "0",
            "RATE_LIMIT_ENABLED": "0",
        }
    )
    default_proc = subprocess.run(
        [sys.executable, "-c", default_script],
        cwd=str(BACKEND_ROOT),
        env=default_env,
        capture_output=True,
        text=True,
        check=True,
    )
    default_data = json.loads(default_proc.stdout.strip().splitlines()[-1])
    assert default_data["status"] == 200
    assert default_data["acao"] == "*"
    assert default_data["cc"] == "private, no-store"


def test_ac06_rate_limit_failure_count_not_doubled(tmp_path, monkeypatch):
    """AC-06: 统一中间件与路由级 Depends(_require_admin) 协同后，单次错误凭据仅计数 1 次，第 11 次返 429 + Retry-After。"""
    _setup_env(
        tmp_path,
        monkeypatch,
        db_name="ac06.db",
        public_mode="1",
        admin_token="real-secret-tok",
        rate_limit_enabled="1",
    )
    fail_calls = 0
    orig_record = main_mod.record_admin_auth_failure

    def _spy_record(request):
        nonlocal fail_calls
        fail_calls += 1
        return orig_record(request)

    monkeypatch.setattr(main_mod, "record_admin_auth_failure", _spy_record)

    def _register(target_app: FastAPI) -> None:
        @target_app.get("/api/admin/_test-rl")
        def _rl_unprotected():
            return {"ok": True}

    with _temporary_routes(_register):
        with TestClient(app, client=("198.51.100.21", 51000)) as client:
            r1 = client.get("/api/admin/settings/ai", headers={"X-Admin-Token": "wrong-1"})
            assert r1.status_code == 401
            assert fail_calls == 1

            r2 = client.get("/api/admin/_test-rl", headers={"X-Admin-Token": "wrong-2"})
            assert r2.status_code == 401
            assert fail_calls == 2

        # 独立 IP 连续 10 次失败均返回 401（绝不因翻倍提前 429），第 11 次返回 429 + Retry-After + private, no-store
        reset_rate_limiter()
        fail_calls = 0
        with TestClient(app, client=("198.51.100.22", 51001)) as brute:
            for idx in range(10):
                r = brute.get("/api/admin/settings/ai", headers={"X-Admin-Token": f"bad-{idx}"})
                assert r.status_code == 401, f"attempt {idx + 1} expected 401, got {r.status_code}"
                assert r.headers.get("cache-control") == "private, no-store"
            assert fail_calls == 10

            r_11 = brute.get("/api/admin/settings/ai", headers={"X-Admin-Token": "real-secret-tok"})
            assert r_11.status_code == 429
            assert int(r_11.headers["Retry-After"]) >= 1
            assert r_11.headers.get("cache-control") == "private, no-store"


def test_ac07_verify_state_matrix_and_security_semantics(tmp_path, monkeypatch):
    """AC-07: /verify 全状态矩阵、must_change_password 拦截新未保护路由、直接调用 _require_admin(request=None)。"""
    db_path = _setup_env(tmp_path, monkeypatch, db_name="ac07.db", public_mode="0", admin_token="")

    with TestClient(app) as client:
        # 1. PUBLIC_MODE=0 无账号无 Token：本地免登分支 /verify 返 200
        r_local = client.post("/api/admin/auth/verify")
        assert r_local.status_code == 200
        assert r_local.json() == {"authenticated": True}
        assert r_local.headers.get("cache-control") == "private, no-store"

        # 2. PUBLIC_MODE=1 无账号无 Token：/verify 与 /setup 均返 403
        monkeypatch.setenv("PUBLIC_MODE", "1")
        assert client.post("/api/admin/auth/verify").status_code == 403
        assert (
            client.post(
                "/api/admin/auth/setup",
                json={"username": "u1", "password": "StrongPassword!1"},
            ).status_code
            == 403
        )

    # 3. 启用鉴权（账号 + ADMIN_TOKEN），并设置 must_change_password=True
    monkeypatch.setenv("ADMIN_TOKEN", "verify-tok-777")
    _create_admin(db_path, "mcp_admin", "InitPass#2026!", must_change_password=True)

    fail_calls = 0
    orig_record = main_mod.record_admin_auth_failure

    def _spy_record(request):
        nonlocal fail_calls
        fail_calls += 1
        return orig_record(request)

    monkeypatch.setattr(main_mod, "record_admin_auth_failure", _spy_record)

    def _register(target_app: FastAPI) -> None:
        @target_app.get("/api/admin/_test-mcp-unprotected")
        def _mcp_unprotected():
            return {"ok": True}

    with _temporary_routes(_register):
        with TestClient(app) as client:
            # 有效 ADMIN_TOKEN -> 200
            r_tok = client.post(
                "/api/admin/auth/verify",
                headers={"Authorization": "Bearer verify-tok-777"},
            )
            assert r_tok.status_code == 200
            assert r_tok.json() == {"authenticated": True}

            # 登录获得 must_change_password=True 会话
            r_login = client.post(
                "/api/admin/auth/login",
                json={"username": "mcp_admin", "password": "InitPass#2026!"},
            )
            assert r_login.status_code == 200
            assert r_login.json()["must_change_password"] is True

            # 仅带强制改密 Cookie 调 /verify -> 403 且不记失败桶
            r_v_mcp = client.post(
                "/api/admin/auth/verify",
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            assert r_v_mcp.status_code == 403
            assert fail_calls == 0

            # 强制改密会话拦截原生管理接口与新未保护管理接口
            assert client.get("/api/admin/settings/ai").status_code == 403
            assert client.get("/api/admin/_test-mcp-unprotected").status_code == 403

            # 改密解除强制改密后，普通有效 Session Cookie 访问管理接口 200，但访问 /verify 仍 401（不回退 Cookie）
            r_chg = client.post(
                "/api/admin/auth/change-password",
                headers={"X-Requested-With": "XMLHttpRequest"},
                json={"current_password": "InitPass#2026!", "new_password": "NewStrong#2026!"},
            )
            assert r_chg.status_code == 200
            assert client.get("/api/admin/_test-mcp-unprotected").status_code == 200

            r_v_cookie = client.post(
                "/api/admin/auth/verify",
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            assert r_v_cookie.status_code == 401
            assert fail_calls == 1

            r_v_bad_tok = client.post(
                "/api/admin/auth/verify",
                headers={
                    "X-Requested-With": "XMLHttpRequest",
                    "Authorization": "Bearer wrong-token",
                },
            )
            assert r_v_bad_tok.status_code == 401
            assert fail_calls == 2

    # 4. 直接调用 _require_admin(request=None, ...) 保持兼容
    with pytest.raises(HTTPException) as exc_info:
        main_mod._require_admin(request=None, x_admin_token="wrong", authorization=None)  # type: ignore[arg-type]
    assert exc_info.value.status_code == 401


@pytest.mark.parametrize(
    ("root_path", "prefix"),
    [
        ("/radar", "/radar"),
        ("/radar/", "/radar/"),
        ("/", "/"),
    ],
)
def test_ac08_asgi_root_path_consistency(tmp_path, monkeypatch, root_path, prefix):
    """AC-08: ASGI root_path（含无尾斜杠 /radar、带尾斜杠 /radar/ 及 /）下守卫与路由器路径解析完全一致。"""
    db_path = _setup_env(
        tmp_path,
        monkeypatch,
        db_name=f"ac08_{root_path.strip('/').replace('/', '_') or 'root'}.db",
        public_mode="1",
        admin_token="root-tok-888",
    )
    create_initial_admin("rootpath_admin", "RootPass#2026!", db_path=db_path)
    valid_cookie = _create_session_cookie(db_path, "rootpath_admin", "RootPass#2026!")

    def _full_path(app_path: str) -> str:
        # 复现 Uvicorn 在带尾斜杠 root_path 下的原始拼接（例如 root_path="/radar/" + "/api/..." -> "/radar//api/..."）
        return f"{prefix}{app_path}"

    def _register(target_app: FastAPI) -> None:
        r = APIRouter()

        @r.get("/api/admin/_test-router")
        def _rp_router():
            return {"ok": "router"}

        target_app.include_router(r)

    with _temporary_routes(_register):
        # 1. APIRouter 无依赖管理路由：匿名 401，带有效 Cookie 200（证明有效 Cookie 确实到达应用）
        st_anon, hdr_anon, _ = asyncio.run(
            _asgi_request(
                app,
                method="GET",
                path=_full_path("/api/admin/_test-router"),
                root_path=root_path,
            )
        )
        assert st_anon == 401
        assert hdr_anon.get("cache-control") == "private, no-store"

        cookie_header = f"{ADMIN_SESSION_COOKIE_NAME}={valid_cookie}"
        st_ok, hdr_ok, body_ok = asyncio.run(
            _asgi_request(
                app,
                method="GET",
                path=_full_path("/api/admin/_test-router"),
                root_path=root_path,
                headers={"Cookie": cookie_header},
            )
        )
        assert st_ok == 200
        assert json.loads(body_ok.decode("utf-8")) == {"ok": "router"}
        assert hdr_ok.get("cache-control") == "private, no-store"

        # 2. 已启用鉴权下 /verify：同一有效 Cookie 仍返 401（绝不误入普通会话分支），有效 ADMIN_TOKEN 返 200
        st_v_cookie, hdr_v_cookie, _ = asyncio.run(
            _asgi_request(
                app,
                method="POST",
                path=_full_path("/api/admin/auth/verify"),
                root_path=root_path,
                headers={
                    "Cookie": cookie_header,
                    "X-Requested-With": "XMLHttpRequest",
                },
            )
        )
        assert st_v_cookie == 401
        assert hdr_v_cookie.get("cache-control") == "private, no-store"

        st_v_tok, hdr_v_tok, body_v_tok = asyncio.run(
            _asgi_request(
                app,
                method="POST",
                path=_full_path("/api/admin/auth/verify"),
                root_path=root_path,
                headers={"Authorization": "Bearer root-tok-888"},
            )
        )
        assert st_v_tok == 200
        assert json.loads(body_v_tok.decode("utf-8")) == {"authenticated": True}
        assert hdr_v_tok.get("cache-control") == "private, no-store"

        # 3. PUBLIC_MODE=1 下文档入口全部返回 404
        for doc_path in ("/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"):
            st_doc, _, _ = asyncio.run(
                _asgi_request(
                    app,
                    method="GET",
                    path=_full_path(doc_path),
                    root_path=root_path,
                )
            )
            assert st_doc == 404, f"root_path={root_path!r} {doc_path} expected 404, got {st_doc}"

    # 4. must_change_password=True 会话：/change-password 放行（到密码校验 401 而非 403），普通管理接口 403
    db_mcp = _setup_env(
        tmp_path,
        monkeypatch,
        db_name=f"ac08_mcp_{root_path.strip('/').replace('/', '_') or 'root'}.db",
        public_mode="1",
        admin_token="",
    )
    _create_admin(db_mcp, "mcp_rp", "InitPass#2026!", must_change_password=True)
    mcp_cookie = _create_session_cookie(db_mcp, "mcp_rp", "InitPass#2026!")
    mcp_cookie_hdr = f"{ADMIN_SESSION_COOKIE_NAME}={mcp_cookie}"

    st_blocked, _, _ = asyncio.run(
        _asgi_request(
            app,
            method="GET",
            path=_full_path("/api/admin/settings/ai"),
            root_path=root_path,
            headers={"Cookie": mcp_cookie_hdr},
        )
    )
    assert st_blocked == 403

    payload = json.dumps(
        {"current_password": "WrongOldPassword!", "new_password": "NewStrong#2026!"}
    ).encode("utf-8")
    st_allowed, _, _ = asyncio.run(
        _asgi_request(
            app,
            method="POST",
            path=_full_path("/api/admin/auth/change-password"),
            root_path=root_path,
            headers={
                "Cookie": mcp_cookie_hdr,
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/json",
            },
            body=payload,
        )
    )
    assert st_allowed == 401  # 放行过 must_change_password 守卫，进入业务逻辑旧密码校验


def test_ac09_unified_no_store_uncaught_500_and_public_isolation(tmp_path, monkeypatch):
    """AC-09: 全量 GET /api/admin/*、/api/sync、/api/demo* 及未捕获 500 统一 private, no-store；公开接口不被改写。"""
    _setup_env(tmp_path, monkeypatch, db_name="ac09.db", public_mode="0", admin_token="tok-ac09")
    auth_headers = {"Authorization": "Bearer tok-ac09"}

    def _register(target_app: FastAPI) -> None:
        @target_app.get("/api/admin/_test-uncaught-500")
        def _uncaught():
            raise RuntimeError("secret-internal-dsn-password-ac09")

    get_admin_routes = [
        p
        for m, p in iter_effective_api_routes(app.routes)
        if m == "GET" and is_forced_admin_path(p, method=m)
    ]
    assert len(get_admin_routes) >= 12

    with _temporary_routes(_register):
        with TestClient(app, raise_server_exceptions=False) as client:
            # 1. 全量 GET /api/admin/* 正常响应均带 private, no-store
            for template in get_admin_routes:
                path = _materialize_path(template)
                resp = client.get(path, headers=auth_headers)
                assert resp.status_code == 200, f"GET {path} expected 200, got {resp.status_code}"
                assert resp.headers.get("cache-control") == "private, no-store"

            # 2. /api/sync 拦截响应与 /api/demo 正常响应均带 private, no-store
            r_sync_401 = client.post("/api/sync")
            assert r_sync_401.status_code == 401
            assert r_sync_401.headers.get("cache-control") == "private, no-store"

            r_demo = client.delete("/api/demo", headers=auth_headers)
            assert r_demo.status_code == 200
            assert r_demo.headers.get("cache-control") == "private, no-store"

            # 3. 422 参数校验错误响应带 private, no-store（同时覆盖 auth 与普通管理接口）
            r_422_auth = client.post("/api/admin/auth/login", json={})
            assert r_422_auth.status_code == 422
            assert r_422_auth.headers.get("cache-control") == "private, no-store"

            r_422 = client.post("/api/admin/vendors", headers=auth_headers, json={})
            assert r_422.status_code == 422
            assert r_422.headers.get("cache-control") == "private, no-store"

            # 4. 未捕获异常返回脱敏 500 + private, no-store
            r_500 = client.get("/api/admin/_test-uncaught-500", headers=auth_headers)
            assert r_500.status_code == 500
            assert r_500.headers.get("cache-control") == "private, no-store"
            assert "secret-internal-dsn-password-ac09" not in r_500.text

            # 5. 公开业务接口原有响应头不被改写为 private, no-store
            r_status = client.get("/api/services/status")
            assert r_status.status_code == 200
            assert r_status.headers.get("cache-control") == "no-store"

            r_overview = client.get("/api/overview")
            assert r_overview.status_code == 200
            assert r_overview.headers.get("cache-control") != "private, no-store"

            r_skus = client.get("/api/skus")
            assert r_skus.status_code == 200
            assert r_skus.headers.get("cache-control") != "private, no-store"


def test_ac10_public_mode_disables_docs_import_and_runtime(tmp_path, monkeypatch):
    """AC-10: PUBLIC_MODE=1 导入期与运行时均关闭文档入口返回 404（绝不落入 SPA 返回 200）；PUBLIC_MODE=0 保持开启。"""
    # 1. 子进程以 PUBLIC_MODE=1 导入 app.main，验证导入期属性为 None 且全部文档路径返 404
    db_sub = tmp_path / "ac10_sub.db"
    script = """
import json
from fastapi.testclient import TestClient
from app.main import app

with TestClient(app) as client:
    statuses = {
        path: client.get(path).status_code
        for path in ("/docs", "/docs/", "/docs/oauth2-redirect", "/redoc", "/redoc/", "/openapi.json")
    }
    print(json.dumps({
        "docs_url": app.docs_url,
        "redoc_url": app.redoc_url,
        "openapi_url": app.openapi_url,
        "statuses": statuses,
    }))
"""
    env = os.environ.copy()
    env.update(
        {
            "RADAR_DB_PATH": str(db_sub),
            "ENABLE_SCHEDULER": "0",
            "PUBLIC_MODE": "1",
            "ADMIN_AUTO_BOOTSTRAP": "0",
        }
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(BACKEND_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    sub_data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert sub_data["docs_url"] is None
    assert sub_data["redoc_url"] is None
    assert sub_data["openapi_url"] is None
    for path, code in sub_data["statuses"].items():
        assert code == 404, f"[import PUBLIC_MODE=1] {path} expected 404, got {code}"

    # 2. 运行时动态切换 PUBLIC_MODE=1：全部文档入口（含双斜杠与尾斜杠）返 404，serve_spa 亦不吞 404
    _setup_env(tmp_path, monkeypatch, db_name="ac10_rt.db", public_mode="1", admin_token="")
    with TestClient(app) as client:
        for path in ("/docs", "/docs/", "/docs/oauth2-redirect", "/redoc", "/redoc/", "/openapi.json"):
            resp = client.get(path)
            assert resp.status_code == 404, f"[runtime PUBLIC_MODE=1] {path} expected 404, got {resp.status_code}"

    st_double, _, _ = asyncio.run(_asgi_request(app, method="GET", path="//docs"))
    assert st_double == 404

    with pytest.raises(HTTPException) as exc_spa:
        main_mod.serve_spa("docs")
    assert exc_spa.value.status_code == 404

    # 3. 子进程以 PUBLIC_MODE=0 导入 app.main，彻底隔离宿主机环境变量并验证文档入口保持开启返回 200
    db_local = tmp_path / "ac10_local.db"
    local_env = os.environ.copy()
    local_env.update(
        {
            "RADAR_DB_PATH": str(db_local),
            "ENABLE_SCHEDULER": "0",
            "PUBLIC_MODE": "0",
            "ADMIN_AUTO_BOOTSTRAP": "0",
        }
    )
    local_proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(BACKEND_ROOT),
        env=local_env,
        capture_output=True,
        text=True,
        check=True,
    )
    local_data = json.loads(local_proc.stdout.strip().splitlines()[-1])
    assert local_data["docs_url"] == "/docs"
    assert local_data["redoc_url"] == "/redoc"
    assert local_data["openapi_url"] == "/openapi.json"
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert local_data["statuses"][path] == 200, (
            f"[import PUBLIC_MODE=0] {path} expected 200, got {local_data['statuses'][path]}"
        )


def test_service_access_route_defense_in_depth_without_middleware(tmp_path, monkeypatch):
    """纵深兜底验证：即使脱离外层中间件，ServiceAccessRoute 自身也不再因 protected 或 OPTIONS 跳过管理员鉴权。"""
    _setup_env(tmp_path, monkeypatch, db_name="sar_depth.db", public_mode="1", admin_token="sar-tok-1")

    mini_app = FastAPI()
    mini_app.router.route_class = main_mod.ServiceAccessRoute

    @mini_app.get("/api/admin/auth/_test-sar-protected")
    def _sar_auth():
        return {"ok": "auth"}

    @mini_app.get("/api/admin/settings/services/_test-sar-services")
    def _sar_services():
        return {"ok": "services"}

    @mini_app.options("/api/admin/_test-sar-options")
    def _sar_options():
        return {"ok": "options"}

    @mini_app.get("/api/admin/_test-sar-general")
    def _sar_general():
        return {"ok": "general"}

    targets = [
        ("GET", "/api/admin/auth/_test-sar-protected"),
        ("GET", "/api/admin/settings/services/_test-sar-services"),
        ("OPTIONS", "/api/admin/_test-sar-options"),
        ("GET", "/api/admin/_test-sar-general"),
    ]
    with TestClient(mini_app) as client:
        for method, path in targets:
            assert client.request(method, path).status_code == 401
            assert (
                client.request(
                    method,
                    path,
                    headers={"Authorization": "Bearer sar-tok-1"},
                ).status_code
                == 200
            )


async def _asgi_chunked_request(
    asgi_app: Any,
    *,
    method: str,
    path: str,
    chunks: list[bytes],
    headers: dict[str, str] | None = None,
    on_after_first_chunk: Callable[[], None] | None = None,
    client: tuple[str, int] = ("127.0.0.1", 50000),
) -> tuple[int, dict[str, str], bytes]:
    """分片发送请求体并在首片被应用读取后确定性触发回调（无 sleep），用于并发会话吊销/过期回归。"""
    assert len(chunks) >= 2
    total_len = sum(len(c) for c in chunks)
    raw_headers: list[tuple[bytes, bytes]] = [
        (b"host", b"testserver"),
        (b"content-length", str(total_len).encode("latin-1")),
    ]
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "root_path": "",
        "query_string": b"",
        "headers": raw_headers,
        "client": client,
        "server": ("testserver", 80),
    }

    first_chunk_sent = asyncio.Event()
    release_rest = asyncio.Event()
    idx = 0

    async def receive() -> dict[str, Any]:
        nonlocal idx
        if idx == 0:
            idx = 1
            first_chunk_sent.set()
            return {"type": "http.request", "body": chunks[0], "more_body": True}
        if idx < len(chunks):
            await release_rest.wait()
            chunk = chunks[idx]
            idx += 1
            return {
                "type": "http.request",
                "body": chunk,
                "more_body": idx < len(chunks),
            }
        return {"type": "http.disconnect"}

    status_code = 500
    resp_headers: dict[str, str] = {}
    body_out: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
            for k, v in message.get("headers", ()):
                resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
        elif message["type"] == "http.response.body":
            body_out.append(message.get("body", b""))

    async def driver() -> None:
        await asyncio.wait_for(first_chunk_sent.wait(), timeout=5.0)
        if on_after_first_chunk is not None:
            on_after_first_chunk()
        release_rest.set()

    await asyncio.gather(asgi_app(scope, receive, send), driver())
    assert first_chunk_sent.is_set()
    return status_code, resp_headers, b"".join(body_out)


class _TestWritePayload(BaseModel):
    action: str


def test_p1_mid_body_session_revocation_and_expiry_block_writes(tmp_path, monkeypatch):
    """P1 回归：管理写请求在请求体接收期间会话被吊销或过期，进入业务前必须返回 401 + private, no-store、业务不执行且失败计数至多 1 次。"""
    db_path = _setup_env(
        tmp_path,
        monkeypatch,
        db_name="p1_mid_body.db",
        public_mode="1",
        admin_token="",
        rate_limit_enabled="1",
    )
    create_initial_admin("write_admin", "WritePass#2026!", db_path=db_path)

    fail_calls = 0
    orig_record = main_mod.record_admin_auth_failure

    def _spy_record(request):
        nonlocal fail_calls
        fail_calls += 1
        return orig_record(request)

    monkeypatch.setattr(main_mod, "record_admin_auth_failure", _spy_record)

    executed: list[tuple[str, str]] = []

    def _register(target_app: FastAPI) -> None:
        @target_app.post("/api/admin/_test-unprotected-write")
        def _unprotected_write(body: _TestWritePayload):
            executed.append(("unprotected", body.action))
            return {"ok": "unprotected", "action": body.action}

        plain_router = APIRouter()

        @plain_router.post("/api/admin/_test-router-write")
        def _router_write(body: _TestWritePayload):
            executed.append(("router", body.action))
            return {"ok": "router", "action": body.action}

        target_app.include_router(plain_router)

    def _split_json(obj: dict[str, Any]) -> list[bytes]:
        raw = json.dumps(obj).encode("utf-8")
        mid = len(raw) // 2
        return [raw[:mid], raw[mid:]]

    with _temporary_routes(_register):
        # 1. 正向分片写请求：会话未吊销时完整回放请求体，业务正常执行返回 200
        tok_ok = _create_session_cookie(db_path, "write_admin", "WritePass#2026!")
        for method, path, payload, expected_key in (
            ("POST", "/api/admin/_test-unprotected-write", {"action": "allow-1"}, ("unprotected", "allow-1")),
            ("POST", "/api/admin/_test-router-write", {"action": "allow-2"}, ("router", "allow-2")),
        ):
            st, hdrs, body = asyncio.run(
                _asgi_chunked_request(
                    app,
                    method=method,
                    path=path,
                    chunks=_split_json(payload),
                    headers={
                        "Cookie": f"{ADMIN_SESSION_COOKIE_NAME}={tok_ok}",
                        "X-Requested-With": "XMLHttpRequest",
                        "Content-Type": "application/json",
                    },
                )
            )
            assert st == 200
            assert hdrs.get("cache-control") == "private, no-store"
            assert json.loads(body.decode("utf-8"))["action"] == payload["action"]
            assert expected_key in executed
        assert fail_calls == 0

        # 2. 请求体接收期间吊销会话：覆盖原生 Depends(_require_admin) 写路由 + 无依赖 ServiceAccessRoute + 默认 APIRouter
        executed.clear()
        cases = [
            (
                "PUT",
                "/api/admin/settings/services",
                {"modules": {"traders": False}, "routes": {}},
                "198.51.100.71",
            ),
            (
                "POST",
                "/api/admin/_test-unprotected-write",
                {"action": "must-not-run-unprotected"},
                "198.51.100.72",
            ),
            (
                "POST",
                "/api/admin/_test-router-write",
                {"action": "must-not-run-router"},
                "198.51.100.73",
            ),
        ]

        for method, path, payload, ip in cases:
            reset_rate_limiter()
            fail_calls = 0
            raw_tok = _create_session_cookie(db_path, "write_admin", "WritePass#2026!")

            st, hdrs, _ = asyncio.run(
                _asgi_chunked_request(
                    app,
                    method=method,
                    path=path,
                    chunks=_split_json(payload),
                    headers={
                        "Cookie": f"{ADMIN_SESSION_COOKIE_NAME}={raw_tok}",
                        "X-Requested-With": "XMLHttpRequest",
                        "Content-Type": "application/json",
                    },
                    on_after_first_chunk=lambda tok=raw_tok: revoke_admin_session(tok, db_path=db_path),
                    client=(ip, 52000),
                )
            )
            assert st == 401, f"[mid-body revoke] {method} {path} expected 401, got {st}"
            assert hdrs.get("cache-control") == "private, no-store"
            assert fail_calls == 1, f"[mid-body revoke] {method} {path} fail_calls={fail_calls}"

        assert executed == []
        # 确认原生 PUT /api/admin/settings/services 未实际停用 traders 模块
        with TestClient(app) as client:
            assert client.get("/api/traders").status_code == 200

        # 3. 请求体接收期间会话过期：同样返回 401 + private, no-store、业务未执行且失败计数严格为 1
        reset_rate_limiter()
        fail_calls = 0
        exp_tok = _create_session_cookie(db_path, "write_admin", "WritePass#2026!")

        def _expire_session() -> None:
            with get_conn(db_path) as conn:
                conn.execute(
                    admin_sessions.update()
                    .where(admin_sessions.c.token_hash == hash_session_token(exp_tok))
                    .values(expires_at="2000-01-01T00:00:00.000000+00:00")
                )

        st_exp, hdrs_exp, _ = asyncio.run(
            _asgi_chunked_request(
                app,
                method="POST",
                path="/api/admin/_test-router-write",
                chunks=_split_json({"action": "must-not-run-expired"}),
                headers={
                    "Cookie": f"{ADMIN_SESSION_COOKIE_NAME}={exp_tok}",
                    "X-Requested-With": "XMLHttpRequest",
                    "Content-Type": "application/json",
                },
                on_after_first_chunk=_expire_session,
                client=("198.51.100.74", 52001),
            )
        )
        assert st_exp == 401
        assert hdrs_exp.get("cache-control") == "private, no-store"
        assert fail_calls == 1
        assert executed == []

