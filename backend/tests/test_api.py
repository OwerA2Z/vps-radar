from __future__ import annotations

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.engine import make_url

from app import main as main_mod
from app.cache import api_cache
from app.collector import upsert_posts_and_analyze
from app.config import get_database_display_target, get_database_url, get_database_url_obj
from app.db import alerts, dispose_all_engines, get_conn, init_db, sync_meta, watchlist
from app.main import PUBLIC_SYNC_ERROR_PLACEHOLDER, app


def test_real_demo_isolation_and_core_apis(tmp_path, monkeypatch):
    db_path = tmp_path / "api_test.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", "0")
    monkeypatch.setenv("ADMIN_TOKEN", "")
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "0")
    dispose_all_engines()
    api_cache.clear()
    init_db(db_path)

    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "88001",
                    "creator": "RealPlayer01",
                    "category": "trade",
                    "pub_date": "2026-04-05T12:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 溢价110出 原油",
                    "description": "真实 RSS 帖子测试样例",
                    "link": "https://www.nodeseek.com/post-88001-1",
                }
            ],
            is_demo=0,
            allow_llm=False,
        )

    with TestClient(app) as client:
        r_health = client.get("/api/health")
        assert r_health.status_code == 200
        assert r_health.json()["status"] == "ok"
        assert r_health.json()["db_backend"] == "sqlite"
        assert r_health.json()["counts"]["real_posts"] == 1
        assert r_health.json()["counts"]["demo_posts"] == 0

        r_load = client.post("/api/demo/load")
        assert r_load.status_code == 200
        assert r_load.json()["flip_pairs"] >= 3

        ov_real = client.get("/api/overview?mode=real").json()
        ov_demo = client.get("/api/overview?mode=demo").json()
        ov_all = client.get("/api/overview?mode=all").json()
        assert ov_real["stats"]["total_posts"] == 1
        assert ov_demo["stats"]["total_posts"] > 20
        assert ov_all["stats"]["total_posts"] == ov_real["stats"]["total_posts"] + ov_demo["stats"]["total_posts"]

        skus = client.get("/api/skus?mode=demo").json()["items"]
        sku_keys = {s["sku_key"] for s in skus}
        assert "dmit:lax-eb-wee" in sku_keys
        assert "bwh:biggerbox-pro" in sku_keys
        assert "vmiss:la-9929" in sku_keys

        trend = client.get("/api/skus/dmit:lax-eb-wee/trend?mode=demo&metric=net_premium").json()
        assert len(trend["ask_points"]) >= 4
        assert len(trend["ask_daily_median"]) >= 3

        traders = client.get("/api/traders?mode=demo").json()["items"]
        assert traders[0]["creator"] == "FlipMaster_LA"
        assert traders[0]["score"] >= 65
        assert traders[0]["flip_count"] >= 2

        profile = client.get("/api/users/FlipMaster_LA?mode=demo").json()
        assert len(profile["flip_pairs"]) >= 2
        assert len(profile["timeline"]) >= 5

        r_add = client.post("/api/watchlist", json={"target_type": "user", "target_value": "FlipMaster_LA", "note": "重点盯防"})
        assert r_add.status_code == 200
        watched_only = client.get("/api/traders?mode=demo&only_watched=true").json()["items"]
        assert len(watched_only) == 1
        assert watched_only[0]["creator"] == "FlipMaster_LA"

        r_del = client.delete("/api/watchlist?target_type=user&target_value=FlipMaster_LA")
        assert r_del.status_code == 200
        assert r_del.json()["deleted"] == 1

        alerts = client.get("/api/alerts?mode=demo").json()
        assert len(alerts["items"]) > 0
        first_id = alerts["items"][0]["id"]
        assert client.post(f"/api/alerts/{first_id}/read").status_code == 200
        assert client.post("/api/alerts/read-all?mode=demo").status_code == 200
        alerts_after = client.get("/api/alerts?mode=demo").json()
        assert alerts_after["unread_count"] == 0

        r_clear = client.delete("/api/demo")
        assert r_clear.status_code == 200
        assert r_clear.json()["deleted_posts"] > 20
        ov_real_after = client.get("/api/overview?mode=real").json()
        ov_demo_after = client.get("/api/overview?mode=demo").json()
        assert ov_real_after["stats"]["total_posts"] == 1
        assert ov_demo_after["stats"]["total_posts"] == 0


def test_public_mode_protects_write_endpoints(tmp_path, monkeypatch):
    db_path = tmp_path / "public_test.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", "1")
    monkeypatch.setenv("ADMIN_TOKEN", "secret-admin-token")
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "30")
    dispose_all_engines()
    api_cache.clear()
    init_db(db_path)

    with TestClient(app) as client:
        # 公开只读接口免登录开放查看
        r_ov = client.get("/api/overview")
        assert r_ov.status_code == 200
        assert r_ov.json()["public_mode"] is True

        # 匿名调用管理写接口（已配 ADMIN_TOKEN）统一返回 401；全局状态写接口公开模式固定返回 403
        assert client.post("/api/sync").status_code == 401
        assert client.post("/api/demo/load").status_code == 401
        assert client.delete("/api/demo").status_code == 401
        assert client.post("/api/alerts/read-all").status_code == 403
        assert client.post("/api/watchlist", json={"target_type": "user", "target_value": "u1"}).status_code == 403

        # 管理员携带正确 Token 可执行运维操作
        headers = {"X-Admin-Token": "secret-admin-token"}
        assert client.post("/api/demo/load", headers=headers).status_code == 200
        assert client.delete("/api/demo", headers=headers).status_code == 200


def test_public_mode_sanitizes_sync_error_and_param_whitelist_and_empty_cache(tmp_path, monkeypatch):
    db_path = tmp_path / "security_test.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("POSTGRES_HOST", raising=False)
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", "1")
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "60")
    dispose_all_engines()
    api_cache.clear()
    init_db(db_path)

    raw_error = "psycopg.OperationalError: postgresql://radar:topsecret@10.0.0.5:5432/radar connection refused"
    with get_conn(db_path) as conn:
        conn.execute(
            update(sync_meta)
            .where(sync_meta.c.id == 1)
            .values(status="error", error_message=raw_error)
        )

    with TestClient(app) as client:
        # 公开模式下 /api/health 与 /api/overview 脱敏 error_message
        h = client.get("/api/health").json()
        assert h["sync_meta"]["error_message"] == PUBLIC_SYNC_ERROR_PLACEHOLDER
        assert "topsecret" not in h["sync_meta"]["error_message"]

        ov = client.get("/api/overview").json()
        assert ov["sync_meta"]["error_message"] == PUBLIC_SYNC_ERROR_PLACEHOLDER

        # 枚举参数白名单拦截非法值
        assert client.get("/api/alerts?alert_type=invalid_type").status_code == 422
        assert client.get("/api/alerts?severity=critical").status_code == 422
        assert client.get("/api/alerts?is_read=maybe").status_code == 422

        # 高基数不存在用户 / 不存在 SKU 不写入缓存
        api_cache.clear()
        r_user = client.get("/api/users/nonexistent_user_99999?mode=real")
        assert r_user.status_code == 200
        assert len(api_cache) == 0

        r_trend = client.get("/api/skus/nonexistent:sku/trend?mode=real")
        assert r_trend.status_code == 200
        assert len(api_cache) == 0

        # 切换为本地模式（PUBLIC_MODE=0）时保留原始错误便于排查
        monkeypatch.setenv("PUBLIC_MODE", "0")
        api_cache.clear()
        h_local = client.get("/api/health").json()
        assert h_local["sync_meta"]["error_message"] == raw_error
        ov_local = client.get("/api/overview").json()
        assert ov_local["sync_meta"]["error_message"] == raw_error


def test_serve_spa_blocks_path_traversal_and_sibling_prefix(tmp_path, monkeypatch):
    dist_dir = tmp_path / "dist"
    sibling_dir = tmp_path / "dist_secret"
    dist_dir.mkdir()
    sibling_dir.mkdir()

    (dist_dir / "index.html").write_text("<html><body>SPA_INDEX</body></html>", encoding="utf-8")
    (dist_dir / "robots.txt").write_text("User-agent: *", encoding="utf-8")
    (sibling_dir / "leak.txt").write_text("SECRET_SHOULD_NOT_LEAK", encoding="utf-8")

    monkeypatch.setattr(main_mod, "FRONTEND_DIST_DIR", dist_dir)

    # 正常静态文件允许访问
    resp_ok = main_mod.serve_spa("robots.txt")
    assert getattr(resp_ok, "path", None) == dist_dir / "robots.txt"

    # 同前缀兄弟目录与路径穿越均必须被 is_relative_to 拦截并回退到 index.html
    resp_sibling = main_mod.serve_spa("../dist_secret/leak.txt")
    assert getattr(resp_sibling, "path", None) == dist_dir / "index.html"

    resp_traversal = main_mod.serve_spa("../../etc/passwd")
    assert getattr(resp_traversal, "path", None) == dist_dir / "index.html"


def test_static_cache_control_headers_and_asset_traversal_protection(tmp_path, monkeypatch):
    dist_dir = tmp_path / "dist"
    assets_dir = dist_dir / "assets"
    sibling_dir = tmp_path / "dist_secret"
    assets_dir.mkdir(parents=True)
    sibling_dir.mkdir()

    (dist_dir / "index.html").write_text("<html><body>SPA_INDEX</body></html>", encoding="utf-8")
    (assets_dir / "app-abc123.js").write_text("console.log('ok');", encoding="utf-8")
    (sibling_dir / "secret.js").write_text("SECRET", encoding="utf-8")

    monkeypatch.setenv("RADAR_DB_PATH", str(tmp_path / "cache_headers.db"))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setattr(main_mod, "FRONTEND_DIST_DIR", dist_dir)

    with TestClient(app) as client:
        # 根路径、显式 index.html 与 SPA 子路径均应返回 index.html 且带 no-cache
        for path in ("/", "/index.html", "/trends"):
            r_html = client.get(path)
            assert r_html.status_code == 200
            assert "SPA_INDEX" in r_html.text
            assert r_html.headers.get("cache-control") == "no-cache"

        # /assets/* 带内容 hash 的静态资源应带长期 immutable 缓存头
        r_asset = client.get("/assets/app-abc123.js")
        assert r_asset.status_code == 200
        assert "console.log('ok')" in r_asset.text
        assert r_asset.headers.get("cache-control") == "public, max-age=31536000, immutable"

        # 不存在的 /assets/* 与目录穿越请求必须返回 404，绝不越界或回退成 index.html
        assert client.get("/assets/not-found.js").status_code == 404
        assert client.get("/assets/%2e%2e/index.html").status_code == 404

        with pytest.raises(HTTPException) as exc_info:
            main_mod.serve_asset("../index.html")
        assert exc_info.value.status_code == 404

        with pytest.raises(HTTPException) as exc_info2:
            main_mod.serve_asset("../../dist_secret/secret.js")
        assert exc_info2.value.status_code == 404


def test_serve_asset_blocks_symlink_assets_root_outside_dist(tmp_path, monkeypatch):
    monkeypatch.setenv("RADAR_DB_PATH", str(tmp_path / "symlink_root.db"))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")

    outside_dir = tmp_path / "outside_assets"
    outside_dir.mkdir()
    (outside_dir / "leak.js").write_text("console.log('leak');", encoding="utf-8")

    dist_dir = tmp_path / "dist_symlink_root"
    dist_dir.mkdir()
    (dist_dir / "index.html").write_text("<html>SPA</html>", encoding="utf-8")
    (dist_dir / "assets").symlink_to(outside_dir, target_is_directory=True)

    monkeypatch.setattr(main_mod, "FRONTEND_DIST_DIR", dist_dir)
    with TestClient(app) as client:
        r = client.get("/assets/leak.js")
        assert r.status_code == 404
        assert "immutable" not in (r.headers.get("cache-control") or "")


def test_serve_asset_blocks_file_symlink_escaping_dist(tmp_path, monkeypatch):
    monkeypatch.setenv("RADAR_DB_PATH", str(tmp_path / "symlink_file.db"))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")

    outside_dir = tmp_path / "outside_files"
    outside_dir.mkdir()
    (outside_dir / "secret.js").write_text("console.log('secret');", encoding="utf-8")

    dist_dir = tmp_path / "dist_file_escape"
    assets_dir = dist_dir / "assets"
    assets_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html>SPA</html>", encoding="utf-8")
    (assets_dir / "escape.js").symlink_to(outside_dir / "secret.js")

    monkeypatch.setattr(main_mod, "FRONTEND_DIST_DIR", dist_dir)
    with TestClient(app) as client:
        r = client.get("/assets/escape.js")
        assert r.status_code == 404
        assert "immutable" not in (r.headers.get("cache-control") or "")


def test_serve_static_handles_symlink_loop_with_404_not_500(tmp_path, monkeypatch):
    monkeypatch.setenv("RADAR_DB_PATH", str(tmp_path / "symlink_loop.db"))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")

    dist_dir = tmp_path / "dist_loop"
    assets_dir = dist_dir / "assets"
    assets_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<html>SPA</html>", encoding="utf-8")

    loop_a = assets_dir / "loop_a.js"
    loop_b = assets_dir / "loop_b.js"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)

    spa_loop_a = dist_dir / "spa_loop_a"
    spa_loop_b = dist_dir / "spa_loop_b"
    spa_loop_a.symlink_to(spa_loop_b)
    spa_loop_b.symlink_to(spa_loop_a)

    monkeypatch.setattr(main_mod, "FRONTEND_DIST_DIR", dist_dir)
    with TestClient(app) as client:
        r_asset_loop = client.get("/assets/loop_a.js")
        assert r_asset_loop.status_code == 404

        r_spa_loop = client.get("/spa_loop_a")
        assert r_spa_loop.status_code == 404


def test_serve_asset_blocks_symlink_to_dist_root_and_index_symlink_loop(tmp_path, monkeypatch):
    monkeypatch.setenv("RADAR_DB_PATH", str(tmp_path / "symlink_dist_self.db"))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")

    # 场景 1：assets 软链指向 dist 本身 → /assets/index.html 必须返回 404 且不带 immutable
    dist_self = tmp_path / "dist_self"
    dist_self.mkdir()
    (dist_self / "index.html").write_text("<html>SPA_INDEX</html>", encoding="utf-8")
    (dist_self / "assets").symlink_to(dist_self, target_is_directory=True)

    monkeypatch.setattr(main_mod, "FRONTEND_DIST_DIR", dist_self)
    with TestClient(app) as client:
        r_asset_index = client.get("/assets/index.html")
        assert r_asset_index.status_code == 404
        assert "immutable" not in (r_asset_index.headers.get("cache-control") or "")

    # 场景 2：index.html 本身为循环软链 → 访问 / 与 SPA 路由返回 404，绝不伪装成 200 JSON「前端尚未构建」
    dist_bad_index = tmp_path / "dist_bad_index"
    dist_bad_index.mkdir()
    idx_a = dist_bad_index / "index.html"
    idx_b = dist_bad_index / "index_loop.html"
    idx_a.symlink_to(idx_b)
    idx_b.symlink_to(idx_a)

    monkeypatch.setattr(main_mod, "FRONTEND_DIST_DIR", dist_bad_index)
    with TestClient(app) as client:
        assert client.get("/").status_code == 404
        assert client.get("/trends").status_code == 404


def test_overview_returns_full_alert_keys_beyond_alerts_page_limit(tmp_path, monkeypatch):
    db_path = tmp_path / "alert_keys_test.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", "1")
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "0")
    dispose_all_engines()
    api_cache.clear()
    init_db(db_path)

    # 写入 105 条真实预警，超过 /api/alerts 默认 limit=100
    rows = [
        {
            "alert_key": f"price_spike:0:p{i:03d}",
            "alert_type": "price_spike" if i % 2 == 0 else "bargain_drop",
            "severity": "high" if i < 20 else "medium",
            "creator": f"u{i}",
            "sku_key": "dmit:lax-eb-wee",
            "post_id": f"p{i:03d}",
            "title": f"Alert {i}",
            "summary": "summary",
            "detail_json": "{}",
            "is_read": 0,
            "created_at": f"2026-04-{(i % 28) + 1:02d}T12:00:{i % 60:02d}+00:00",
            "is_demo": 0,
        }
        for i in range(105)
    ]
    with get_conn(db_path) as conn:
        conn.execute(alerts.insert(), rows)

    with TestClient(app) as client:
        ov = client.get("/api/overview?mode=real").json()
        assert ov["stats"]["unread_alerts"] == 105
        assert len(ov["alert_keys"]) == 105
        assert set(ov["alert_keys"]) == {f"price_spike:0:p{i:03d}" for i in range(105)}

        # /api/alerts 默认分页仅返回 100 条，但 overview.alert_keys 保持完整 105 条
        paged = client.get("/api/alerts?mode=real").json()
        assert len(paged["items"]) == 100
        assert paged["unread_count"] == 105


def test_postgres_url_create_handles_special_chars_in_password(monkeypatch):
    special_pwd = "p@ss:w/o#r%d?1&2+3"
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("POSTGRES_HOST", "postgres")
    monkeypatch.setenv("POSTGRES_PORT", "5433")
    monkeypatch.setenv("POSTGRES_USER", "radar_u@1")
    monkeypatch.setenv("POSTGRES_PASSWORD", special_pwd)
    monkeypatch.setenv("POSTGRES_DB", "radar_db")

    url_obj = get_database_url_obj()
    assert url_obj.drivername == "postgresql+psycopg"
    assert url_obj.host == "postgres"
    assert url_obj.port == 5433
    assert url_obj.username == "radar_u@1"
    assert url_obj.password == special_pwd
    assert url_obj.database == "radar_db"

    rendered = get_database_url()
    reparsed = make_url(rendered)
    assert reparsed.password == special_pwd
    assert reparsed.username == "radar_u@1"
    assert reparsed.host == "postgres"
    assert reparsed.port == 5433

    # 脱敏展示目标绝不包含密码与查询参数
    display_pg = get_database_display_target()
    assert special_pwd not in display_pg
    assert display_pg == "postgresql+psycopg://postgres:5433/radar_db"

    monkeypatch.setenv("DATABASE_URL", "postgresql://u:secret@db.internal:5432/radar?sslmode=require&password=leak")
    display_env = get_database_display_target()
    assert "secret" not in display_env
    assert "leak" not in display_env
    assert "?" not in display_env
    assert display_env == "postgresql+psycopg://db.internal:5432/radar"

    # 合法百分号编码密码 + 查询参数仍正常脱敏展示
    monkeypatch.setenv("DATABASE_URL", "postgresql://radar:p%40ss%2Fsecret@db.internal:5432/radar?sslmode=require")
    display_encoded = get_database_display_target()
    assert display_encoded == "postgresql+psycopg://db.internal:5432/radar"
    assert "secret" not in display_encoded

    # 无法解析的异常 DATABASE_URL 以及含未编码 '@' / '/' 密码的歧义 DSN 均返回固定安全占位符，绝不泄露密码片段
    for bad_dsn in (
        "not-a-valid-url://user:topsecret@[::1:bad",
        "postgresql://radar:pa@ssword_secret@db.internal:5432/radar",
        "postgresql+psycopg://u:p@ss@127.0.0.1:5432/radar",
        "postgresql://radar:p@ss/secret@db.internal:5432/radar",
        "postgresql://radar:pass/secret@db.internal:5432/radar",
        "postgresql://radar:pass@db.internal:5432/radar/extra@leak",
    ):
        monkeypatch.setenv("DATABASE_URL", bad_dsn)
        display_bad = get_database_display_target()
        assert display_bad == "<invalid-database-url>"
        assert "topsecret" not in display_bad
        assert "ssword_secret" not in display_bad
        assert "secret" not in display_bad


def test_public_mode_without_admin_token_blocks_writes_and_hides_global_watch_and_read_state(tmp_path, monkeypatch):
    db_path = tmp_path / "public_privacy.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", "0")
    monkeypatch.setenv("ADMIN_TOKEN", "")
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "0")
    init_db(db_path)

    # 先以本地模式写入真实交易、关注记录与已读预警状态
    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "pub-1",
                    "creator": "FlipPublic",
                    "category": "trade",
                    "pub_date": "2026-04-01T10:00:00+00:00",
                    "title": "【收】DMIT LAX.EB.WEE 溢价50收",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-pub-1-1",
                },
                {
                    "post_id": "pub-2",
                    "creator": "FlipPublic",
                    "category": "trade",
                    "pub_date": "2026-04-03T10:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 溢价200出",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-pub-2-1",
                },
                {
                    "post_id": "pub-3",
                    "creator": "OtherSeller",
                    "category": "trade",
                    "pub_date": "2026-04-04T10:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 溢价80出",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-pub-3-1",
                },
            ],
            is_demo=0,
            allow_llm=False,
        )
        conn.execute(
            watchlist.insert(),
            [
                {"target_type": "user", "target_value": "FlipPublic", "note": "secret note", "created_at": "2026-04-04T12:00:00+00:00"},
                {"target_type": "sku", "target_value": "dmit:lax-eb-wee", "note": "secret sku", "created_at": "2026-04-04T12:00:00+00:00"},
            ],
        )
        # 将最新预警标为服务端已读，模拟本地历史已读状态
        conn.execute(update(alerts).values(is_read=1))

    # 切到公开模式且未设置 ADMIN_TOKEN
    monkeypatch.setenv("PUBLIC_MODE", "1")
    monkeypatch.setenv("ADMIN_TOKEN", "")
    api_cache.clear()

    with TestClient(app) as client:
        # 1. 未设 ADMIN_TOKEN 时所有管理写接口均返回 403
        assert client.post("/api/sync").status_code == 403
        assert client.post("/api/demo/load").status_code == 403
        assert client.delete("/api/demo").status_code == 403
        assert client.post("/api/alerts/read-all").status_code == 403
        assert client.post("/api/watchlist", json={"target_type": "user", "target_value": "FlipPublic"}).status_code == 403

        # 2. 不泄露服务端全局 watchlist
        skus = client.get("/api/skus?mode=real").json()["items"]
        assert skus and all(s["is_watched"] is False for s in skus)

        trend = client.get("/api/skus/dmit:lax-eb-wee/trend?mode=real").json()
        assert trend["sku"]["is_watched"] is False

        traders = client.get("/api/traders?mode=real").json()["items"]
        assert traders and all(t["is_watched"] is False for t in traders)

        profile = client.get("/api/users/FlipPublic?mode=real").json()
        assert profile["profile"]["is_watched"] is False

        # 3. 不泄露服务端全局已读状态：所有预警 is_read=False，按 created_at DESC 排序，unread_count 等于总数
        alerts_res = client.get("/api/alerts?mode=real&is_read=unread").json()
        assert len(alerts_res["items"]) > 0
        assert all(a["is_read"] is False for a in alerts_res["items"])
        assert alerts_res["unread_count"] == len(alerts_res["items"])
        created_times = [a["created_at"] for a in alerts_res["items"]]
        assert created_times == sorted(created_times, reverse=True)

        ov = client.get("/api/overview?mode=real").json()
        assert ov["stats"]["unread_alerts"] == len(alerts_res["items"])

        # 4. 公开模式下管理员调用 /api/sync 失败时同样对 error 脱敏
        monkeypatch.setenv("ADMIN_TOKEN", "adm-tok")
        monkeypatch.setattr(
            main_mod,
            "sync_rss_once",
            lambda: {"status": "error", "error": "psycopg://internal:secret@db/radar failed"},
        )
        r_sync = client.post("/api/sync", headers={"X-Admin-Token": "adm-tok"})
        assert r_sync.status_code == 200
        assert r_sync.json()["error"] == PUBLIC_SYNC_ERROR_PLACEHOLDER


def test_healthz_and_health_db_failure_returns_structured_503(tmp_path, monkeypatch):
    db_path = tmp_path / "healthz_api.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    api_cache.clear()
    init_db(db_path)

    with TestClient(app) as client:
        # 正常情况下 /api/healthz 与 /api/health 返回 200
        r_hz = client.get("/api/healthz")
        assert r_hz.status_code == 200
        assert r_hz.json() == {"status": "ok"}

        r_h = client.get("/api/health")
        assert r_h.status_code == 200
        assert r_h.json()["status"] == "ok"

        # 模拟数据库不可用：两者均返回结构化 503，绝不抛未捕获 500 或泄露内部连接串
        def boom_conn(*_args, **_kwargs):
            raise RuntimeError("psycopg://radar:supersecret@db:5432/radar connection refused")

        monkeypatch.setattr(main_mod, "get_conn", boom_conn)

        r_hz_err = client.get("/api/healthz")
        assert r_hz_err.status_code == 503
        assert r_hz_err.json() == {"status": "error", "detail": "database unavailable"}
        assert "supersecret" not in r_hz_err.text

        r_h_err = client.get("/api/health")
        assert r_h_err.status_code == 503
        assert r_h_err.json() == {"status": "error", "detail": "database unavailable"}
        assert "supersecret" not in r_h_err.text


