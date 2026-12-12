from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from app import notifier
from app.admin_store import invalidate_fx_rates_cache, invalidate_vendor_catalog_cache
from app.cache import api_cache
from app.db import dispose_all_engines
from app.parser import close_llm_client
from app.rate_limit import reset_rate_limiter
from app.service_access import invalidate_service_access_cache


@pytest.fixture(autouse=True)
def _isolate_test_environment(tmp_path, monkeypatch):
    """
    统一隔离所有测试的数据库环境：
    - 清除 DATABASE_URL 及全部 POSTGRES_* 环境变量，杜绝误连宿主机/容器真实 PostgreSQL；
    - 清除加密密钥与限流反代开关环境变量，防止宿主机 .env 干扰单测；
    - 默认指向当前用例独立的临时 SQLite 文件；
    - 前后清理引擎池、LLM 客户端、限流桶与进程内缓存，防止用例间串扰。
    """
    for env_key in (
        "DATABASE_URL",
        "POSTGRES_HOST",
        "POSTGRES_PORT",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "POSTGRES_DB",
        "APP_SECRET_KEY",
        "APP_SECRET_KEY_PREVIOUS",
        "TRUST_PROXY_HEADERS",
        "TRUSTED_PROXY_IPS",
        "RATE_LIMIT_ENABLED",
        "PUBLIC_MODE",
        "ADMIN_TOKEN",
        "ADMIN_USERNAME",
        "ADMIN_PASSWORD",
        "ADMIN_AUTO_BOOTSTRAP",
        "SESSION_TTL_HOURS",
        "SESSION_COOKIE_SECURE",
        "RSS_USE_SYSTEM_PROXY",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.delenv(env_key, raising=False)

    monkeypatch.setenv("RADAR_DB_PATH", str(tmp_path / "isolated_default.db"))
    # 普通 TestClient 不启动后台采集，调度器测试自行显式开启。
    monkeypatch.setenv("ENABLE_SCHEDULER", "0")
    # 通知测试替换 Client 时只修改本模块的命名空间，避免 RSS 重试被计为推送。
    monkeypatch.setattr(notifier, "httpx", SimpleNamespace(**vars(httpx)))
    invalidate_vendor_catalog_cache()
    invalidate_fx_rates_cache()
    invalidate_service_access_cache()
    dispose_all_engines()
    close_llm_client()
    api_cache.clear()
    reset_rate_limiter()
    try:
        yield
    finally:
        reset_rate_limiter()
        api_cache.clear()
        close_llm_client()
        invalidate_vendor_catalog_cache()
        invalidate_fx_rates_cache()
        dispose_all_engines()
