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
        sample = trend["records"][0]
        ids = {"ids": [sample["post_id"]]}
        assert not client.post("/api/skus/saved-posts?mode=real", json=ids).json()["items"]
        assert client.post("/api/skus/saved-posts?mode=demo", json=ids).json()["items"][0]["title"] == sample["title"]
        day = sample["local_day"]
        calendar = client.get("/api/skus/calendar", params={"month":day[:7],"mode":"demo"}).json()["days"]
        assert calendar[day]["count"] >= 1
        assert client.get("/api/skus/calendar?month=2026-13").status_code == 422
        assert len(trend["ask_daily_median"]) >= 3
        # 仅返回最后一条明细时，统计仍覆盖整个区间。
        short = client.get("/api/skus/dmit:lax-eb-wee/trend?mode=demo&limit=1").json()
        assert len(short["records"]) == 1
        values = [point["value"] for point in trend["ask_points"]]
        assert short["sku"]["ask_low"] == min(values)
        assert short["sku"]["ask_high"] == max(values)
        assert short["sku"]["latest_bid"] == trend["bid_points"][-1]["value"]

        traders = client.get("/api/traders?mode=demo").json()["items"]
        assert traders[0]["creator"] == "FlipMaster_LA"
        assert traders[0]["score"] >= 65
        assert traders[0]["flip_count"] >= 2
        watched = client.get("/api/traders?mode=demo&creator=FlipMaster_LA").json()["items"][0]
        assert watched["latest_trade"]["pub_date"] == watched["latest_pub_date"]
        assert watched["latest_trade"]["sku_label"]
        assert len(ov_all["pulse"]["days"]) == 7
        assert len(ov_demo["pulse"]["hot"]) <= 5
        assert next(s for s in skus if s["sku_key"] == "dmit:lax-eb-wee")["ask_change_cny"] is not None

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
        page = client.get("/api/alerts?mode=demo&offset=2&limit=2").json()
        assert page["items"] == alerts["items"][2:4]
        assert page["total"] == len(alerts["items"])
        assert client.get("/api/alerts?offset=-1").status_code == 422
        first_id = alerts["items"][0]["id"]
        assert client.post(f"/api/alerts/{first_id}/read").status_code == 200
        remaining = client.get("/api/alerts?mode=demo&is_read=unread&limit=1").json()
        assert remaining["total"] == alerts["total"] - 1
        assert remaining["items"][0]["id"] != first_id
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
        # 先按目标过滤再分页，验证不在首屏的用户和双重命中去重。
        url = "/api/alerts/matching?mode=real"
        targets = {"users": ["u0"], "skus": []}
        matched = client.post(url, json=targets).json()
        assert matched["total"] == 1 and matched["items"][0]["creator"] == "u0"
        targets["skus"] = ["dmit:lax-eb-wee"]
        last = client.post(url + "&offset=100", json=targets).json()
        assert last["total"] == 105 and len(last["items"]) == 5
        assert client.post(url, json={"users": [], "skus": []}).json()["total"] == 0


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

    # 切到公开模式且未设置 ADMIN_TOKEN（关闭自动初始化以验证无认证彻底关闭后台 403 路径）
    monkeypatch.setenv("PUBLIC_MODE", "1")
    monkeypatch.setenv("ADMIN_TOKEN", "")
    monkeypatch.setenv("ADMIN_AUTO_BOOTSTRAP", "0")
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


def test_skus_and_trend_api_expose_baseline_metadata_with_days_param(tmp_path, monkeypatch):
    db_path = tmp_path / "trend_baseline_api.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", "0")
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "0")
    dispose_all_engines()
    api_cache.clear()
    init_db(db_path)

    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "b1",
                    "creator": "s1",
                    "category": "trade",
                    "pub_date": "2026-05-01T10:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 溢价100出",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-b1-1",
                },
                {
                    "post_id": "b2",
                    "creator": "s2",
                    "category": "trade",
                    "pub_date": "2026-05-10T10:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 溢价110出",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-b2-1",
                },
                {
                    "post_id": "b3",
                    "creator": "s3",
                    "category": "trade",
                    "pub_date": "2026-05-15T10:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 溢价120出",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-b3-1",
                },
            ],
            is_demo=0,
            allow_llm=False,
        )

    with TestClient(app) as client:
        skus = client.get("/api/skus?mode=real").json()["items"]
        dmit = next(s for s in skus if s["sku_key"] == "dmit:lax-eb-wee")
        assert dmit["baseline_window_days"] == 30
        assert dmit["baseline_sample_count"] == 3
        assert dmit["outliers_removed"] == 0

        # 即使图表选择 days=7，baseline_median_cny 仍反映完整 30D 基准
        t7 = client.get("/api/skus/dmit:lax-eb-wee/trend?mode=real&metric=net_premium&days=7").json()
        assert len(t7["ask_points"]) == 2
        assert t7["sku"]["baseline_median_cny"] == 110.0
        assert t7["sku"]["baseline_window_days"] == 30
        assert t7["sku"]["baseline_sample_count"] == 3


def test_skus_compare_route_validation_cache_and_alignment(tmp_path, monkeypatch):
    db_path = tmp_path / "compare_test.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", "0")
    monkeypatch.setenv("ADMIN_TOKEN", "")
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "60")
    dispose_all_engines()
    api_cache.clear()
    init_db(db_path)

    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "c1",
                    "creator": "u1",
                    "category": "trade",
                    "pub_date": "2026-06-01T10:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 2核 4GB内存 溢价100出",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-c1-1",
                },
                {
                    "post_id": "c2",
                    "creator": "u2",
                    "category": "trade",
                    "pub_date": "2026-06-05T10:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 溢价140出",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-c2-1",
                },
                {
                    "post_id": "c3",
                    "creator": "u3",
                    "category": "trade",
                    "pub_date": "2026-06-05T12:00:00+00:00",
                    "title": "【出】搬瓦工 BiggerBox Pro 溢价90出",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-c3-1",
                },
                {
                    "post_id": "c4",
                    "creator": "u4",
                    "category": "trade",
                    "pub_date": "2026-06-06T12:00:00+00:00",
                    "title": "【收】搬瓦工 BiggerBox Pro 溢价70收",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-c4-1",
                },
            ],
            is_demo=0,
            allow_llm=False,
        )

    with TestClient(app) as client:
        # 1. 路由冲突验证：/api/skus/compare 与 /api/skus/{sku_key:path}/trend 均正常命中各自路由
        r_single = client.get("/api/skus/dmit:lax-eb-wee/trend", params={"mode": "real"})
        assert r_single.status_code == 200
        assert r_single.json()["sku"]["sku_key"] == "dmit:lax-eb-wee"

        # 2. 数量边界校验（1 个、重复去重剩 1 个、5 个均返回 422）
        assert client.get("/api/skus/compare", params={"skus": "dmit:lax-eb-wee"}).status_code == 422
        assert client.get("/api/skus/compare", params={"skus": "dmit:lax-eb-wee,dmit:lax-eb-wee"}).status_code == 422
        assert (
            client.get(
                "/api/skus/compare",
                params={"skus": "a:1,a:2,a:3,a:4,a:5"},
            ).status_code
            == 422
        )

        activity = client.post("/api/skus/activity?mode=real", json={"skus": ["dmit:lax-eb-wee", "empty"]})
        assert activity.status_code == 200
        rows = activity.json()["items"]
        assert ["c1", "sell"] in rows["dmit:lax-eb-wee"] and rows["empty"] == []
        assert client.post("/api/skus/activity?mode=demo", json={"skus": ["dmit:lax-eb-wee"]}).json()["items"]["dmit:lax-eb-wee"] == []

        # 3. 排序去重缓存复用且保持请求返回顺序
        api_cache.clear()
        r_cmp1 = client.get(
            "/api/skus/compare",
            params={"skus": "dmit:lax-eb-wee,bwh:biggerbox-pro", "mode": "real", "days": 30},
        )
        assert r_cmp1.status_code == 200
        d1 = r_cmp1.json()
        assert [s["sku_key"] for s in d1["series"]] == ["dmit:lax-eb-wee", "bwh:biggerbox-pro"]
        assert d1["series"][0]["spec"]["text"] == "2核 · 4GB内存"
        assert d1["series"][1]["spec"] is None
        assert d1["series"][0]["ask_median"] == 120.0
        assert d1["series"][0]["delta_cny"] == 40.0
        assert d1["series"][1]["ask_median"] == 90.0
        assert d1["series"][1]["bid_median"] == 70.0
        assert len(api_cache) == 1

        # 调换顺序命中同一缓存键，且返回顺序按请求顺序重排
        r_cmp2 = client.get(
            "/api/skus/compare",
            params={"skus": "bwh:biggerbox-pro,dmit:lax-eb-wee", "mode": "real", "days": 30},
        )
        assert r_cmp2.status_code == 200
        assert [s["sku_key"] for s in r_cmp2.json()["series"]] == ["bwh:biggerbox-pro", "dmit:lax-eb-wee"]
        assert len(api_cache) == 1

        # 4. 含不存在 SKU 的混合组合 & 非常规 days=17 均不污染缓存（P1-2）
        r_partial = client.get(
            "/api/skus/compare",
            params={"skus": "dmit:lax-eb-wee,fake:missing-one", "mode": "real", "days": 30},
        )
        assert r_partial.status_code == 200
        assert len(api_cache) == 1

        r_odd_days = client.get(
            "/api/skus/compare",
            params={"skus": "dmit:lax-eb-wee,bwh:biggerbox-pro", "mode": "real", "days": 17},
        )
        assert r_odd_days.status_code == 200
        assert len(api_cache) == 1

        r_empty = client.get(
            "/api/skus/compare",
            params={"skus": "fake:one,fake:two", "mode": "real"},
        )
        assert r_empty.status_code == 200
        assert len(api_cache) == 1


def test_overview_dynamic_featured_vendors_priority_and_empty_catalog(tmp_path, monkeypatch):
    from sqlalchemy import delete as sa_delete
    from app.db import vendor_catalog
    from app.admin_store import invalidate_vendor_catalog_cache

    db_path = tmp_path / "featured_vendors.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", "0")
    monkeypatch.setenv("ADMIN_TOKEN", "")
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "0")
    dispose_all_engines()
    api_cache.clear()
    init_db(db_path)

    with TestClient(app) as client:
        # 默认 priority=1 商家包含 DMIT / BandwagonHost / VMISS
        ov0 = client.get("/api/overview?mode=real").json()
        names0 = [v["vendor"] for v in ov0["featured_vendors"]]
        assert {"DMIT", "BandwagonHost", "VMISS"}.issubset(set(names0))
        assert len(names0) <= 6

        # 停用 DMIT 并将一个新自定义厂家设为 priority=1
        vendors = client.get("/api/admin/vendors").json()["vendors"]
        dmit_cfg = next(v for v in vendors if v["vendor_id"] == "dmit")
        r_dis = client.put(
            "/api/admin/vendors/dmit",
            json={
                "name": dmit_cfg["name"],
                "display_name": dmit_cfg["display_name"],
                "priority": 1,
                "enabled": False,
                "aliases": dmit_cfg["aliases"],
                "skus": dmit_cfg["skus"],
            },
        )
        assert r_dis.status_code == 200

        r_new = client.post(
            "/api/admin/vendors",
            json={
                "vendor_id": "customstar",
                "name": "CustomStar",
                "display_name": "CustomStar 重点云",
                "priority": 1,
                "enabled": True,
                "aliases": ["customstar"],
                "skus": [],
            },
        )
        assert r_new.status_code == 200

        ov1 = client.get("/api/overview?mode=real").json()
        names1 = [v["vendor"] for v in ov1["featured_vendors"]]
        assert "DMIT" not in names1
        assert "CustomStar" in names1

        # 清空全部商家时不得报错，且返回空 featured_vendors
        with get_conn(db_path) as conn:
            conn.execute(sa_delete(vendor_catalog))
        invalidate_vendor_catalog_cache()
        api_cache.clear()
        ov_empty = client.get("/api/overview?mode=real").json()
        assert ov_empty["featured_vendors"] == []


def test_calculator_meta_and_watchlist_import(tmp_path, monkeypatch):
    db_path = tmp_path / "calc_watch.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", "0")
    monkeypatch.setenv("ADMIN_TOKEN", "")
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "0")
    dispose_all_engines()
    api_cache.clear()
    init_db(db_path)

    with TestClient(app) as client:
        # 1. GET /api/calculator/meta 公开免鉴权返回汇率、6 档周期与启用目录 sku_presets
        r_meta = client.get("/api/calculator/meta")
        assert r_meta.status_code == 200
        meta = r_meta.json()
        assert meta["fx_rates"]["CNY"] == 1.0
        assert meta["fx_rates"]["USD"] > 0
        assert len(meta["billing_cycles"]) == 6
        assert any(p["sku_key"] == "dmit:lax-eb-wee" for p in meta["sku_presets"])

        # 2. POST /api/watchlist/import 本地模式 merge（幂等去重）
        r_imp1 = client.post(
            "/api/watchlist/import",
            json={
                "mode": "merge",
                "skus": ["dmit:lax-eb-wee", "dmit:lax-eb-wee", "bwh:biggerbox-pro"],
                "users": ["alice", "alice", "bob"],
            },
        )
        assert r_imp1.status_code == 200
        d_imp1 = r_imp1.json()
        assert d_imp1["storage"] == "server"
        assert d_imp1["imported_skus"] == 2
        assert d_imp1["imported_users"] == 2
        assert len(d_imp1["items"]) == 4

        # 3. replace 模式覆盖替换旧列表
        r_imp2 = client.post(
            "/api/watchlist/import",
            json={
                "mode": "replace",
                "skus": ["vmiss:la-9929"],
                "users": ["charlie"],
            },
        )
        assert r_imp2.status_code == 200
        items2 = r_imp2.json()["items"]
        assert {(i["target_type"], i["target_value"]) for i in items2} == {
            ("sku", "vmiss:la-9929"),
            ("user", "charlie"),
        }

        # 4. 非法参数返回 422（含 HTML 尖括号、非法 sku 格式、超限）
        assert (
            client.post(
                "/api/watchlist/import",
                json={"mode": "merge", "skus": ["bad<script>"], "users": []},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/watchlist/import",
                json={"mode": "merge", "skus": [f"v:sku{i}" for i in range(201)], "users": []},
            ).status_code
            == 422
        )

        # 5. replace 模式缺少 skus 或 users 必须返回 422 且绝不清空原库（P1-7）
        assert (
            client.post("/api/watchlist/import", json={"mode": "replace", "skus": ["dmit:lax-eb-wee"]}).status_code
            == 422
        )
        assert (
            client.post("/api/watchlist/import", json={"mode": "replace", "users": ["alice"]}).status_code
            == 422
        )
        wl_intact = client.get("/api/watchlist").json()["items"]
        assert {(i["target_type"], i["target_value"]) for i in wl_intact} == {
            ("sku", "vmiss:la-9929"),
            ("user", "charlie"),
        }

        # merge 模式省略 users 仅合并 skus，保留原 users
        r_merge_partial = client.post(
            "/api/watchlist/import",
            json={"mode": "merge", "skus": ["dmit:lax-eb-wee"]},
        )
        assert r_merge_partial.status_code == 200
        assert {(i["target_type"], i["target_value"]) for i in r_merge_partial.json()["items"]} == {
            ("sku", "vmiss:la-9929"),
            ("sku", "dmit:lax-eb-wee"),
            ("user", "charlie"),
        }

        # replace 模式显式传空数组 [] 正常清空
        r_clear = client.post(
            "/api/watchlist/import",
            json={"mode": "replace", "skus": [], "users": []},
        )
        assert r_clear.status_code == 200
        assert r_clear.json()["items"] == []

        # 6. PUBLIC_MODE=1 必须返回 403
        monkeypatch.setenv("PUBLIC_MODE", "1")
        r_pub = client.post(
            "/api/watchlist/import",
            json={"mode": "merge", "skus": ["dmit:lax-eb-wee"], "users": []},
        )
        assert r_pub.status_code == 403


def test_cross_process_revision_cache_invalidation_without_clearing_api_cache(tmp_path, monkeypatch):
    """P1-5：模拟多 Web Worker，不清空进程 B 内存 api_cache，直接经 DB 更新汇率/重点商家/关注后进程 B 立即读到最新值。"""
    import json as _json
    from app.admin_store import (
        FX_SETTINGS_KEY,
        _bump_catalog_revision,
        bump_watchlist_revision_in_conn,
        invalidate_fx_rates_cache,
        invalidate_vendor_catalog_cache,
    )
    from app.db import app_settings, dialect_insert, vendor_catalog

    db_path = tmp_path / "cross_proc_rev.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db_path))
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    monkeypatch.setenv("PUBLIC_MODE", "0")
    monkeypatch.setenv("ADMIN_TOKEN", "")
    monkeypatch.setenv("API_CACHE_TTL_SECONDS", "300")
    dispose_all_engines()
    api_cache.clear()
    init_db(db_path)

    with get_conn(db_path) as conn:
        upsert_posts_and_analyze(
            conn,
            [
                {
                    "post_id": "cp1",
                    "creator": "cp_user",
                    "category": "trade",
                    "pub_date": "2026-06-10T10:00:00+00:00",
                    "title": "【出】DMIT LAX.EB.WEE 溢价100出",
                    "description": "",
                    "link": "https://www.nodeseek.com/post-cp1-1",
                }
            ],
            is_demo=0,
            allow_llm=False,
        )

    with TestClient(app) as client:
        # 进程 B 预热缓存
        meta0 = client.get("/api/calculator/meta").json()
        ov0 = client.get("/api/overview?mode=real").json()
        skus0 = client.get("/api/skus?mode=real").json()["items"]
        assert meta0["fx_rates"]["USD"] == 7.25
        assert any(v["vendor"] == "DMIT" for v in ov0["featured_vendors"])
        assert next(s for s in skus0 if s["sku_key"] == "dmit:lax-eb-wee")["is_watched"] is False

        # 模拟进程 A 直接写库：改汇率 + 停用 DMIT + 写入关注 + 递增持久化 revision（严禁清进程 B 的 api_cache！）
        with get_conn(db_path) as conn:
            stmt_fx = dialect_insert(conn, app_settings).values(
                key=FX_SETTINGS_KEY,
                value_json=_json.dumps({"rates": {"USD": 7.88, "CAD": 5.25, "EUR": 7.85, "HKD": 0.93, "JPY": 0.048}}),
                updated_at="2026-06-10T12:00:00+00:00",
            )
            stmt_fx = stmt_fx.on_conflict_do_update(
                index_elements=["key"],
                set_={"value_json": stmt_fx.excluded.value_json, "updated_at": stmt_fx.excluded.updated_at},
            )
            conn.execute(stmt_fx)
            conn.execute(update(vendor_catalog).where(vendor_catalog.c.vendor_id == "dmit").values(enabled=0))
            _bump_catalog_revision(conn, "2026-06-10T12:00:00+00:00")

            conn.execute(
                dialect_insert(conn, watchlist)
                .values(
                    target_type="sku",
                    target_value="dmit:lax-eb-wee",
                    note="",
                    created_at="2026-06-10T12:00:00+00:00",
                )
                .on_conflict_do_nothing(index_elements=["target_type", "target_value"])
            )
            bump_watchlist_revision_in_conn(conn, "2026-06-10T12:00:00+00:00")

        # 注意：未调用 api_cache.clear()，进程 B 应凭持久化 revision 立即绕过旧缓存返回新值
        meta1 = client.get("/api/calculator/meta").json()
        ov1 = client.get("/api/overview?mode=real").json()
        skus1 = client.get("/api/skus?mode=real").json()["items"]
        assert meta1["fx_rates"]["USD"] == 7.88
        assert not any(v["vendor"] == "DMIT" for v in ov1["featured_vendors"])
        assert next(s for s in skus1 if s["sku_key"] == "dmit:lax-eb-wee")["is_watched"] is True
        # 清理避免影响其它测试
        invalidate_fx_rates_cache()
        invalidate_vendor_catalog_cache()







def test_asset_admin_lifecycle_and_public_boundary(tmp_path, monkeypatch):
    monkeypatch.setenv("RADAR_DB_PATH", str(tmp_path / "assets.db"))
    for key in ("ENABLE_SCHEDULER", "PUBLIC_MODE"):
        monkeypatch.setenv(key, "0")
    monkeypatch.setenv("ADMIN_TOKEN", "")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    data = dict(name="主机", sku_key="dmit:wee", cost=300, renew_price=39, renew_currency="USD",
                billing_cycle="yearly", expire_date="2027-01-01", remind=True)
    url = "/api/admin/assets"
    with TestClient(app) as client:
        assert client.put(url, json={**data, "expire_date":"2027-02-30"}).status_code == 422
        pid = client.put(url, json=data).json()["id"]
        updated = {**data, "id":pid, "expire_date":"2028-01-01"}
        assert client.put(url, json=updated).status_code == 200
        assert client.get(url).json()["items"] == [updated]
        monkeypatch.setenv("PUBLIC_MODE","1")
        assert client.get(url).status_code in (401,403)
        assert client.delete(f"{url}/{pid}").status_code in (401,403)
        monkeypatch.setenv("PUBLIC_MODE","0")
        assert client.delete(f"{url}/{pid}").status_code == 200
        assert client.get(url).json()["items"] == []
