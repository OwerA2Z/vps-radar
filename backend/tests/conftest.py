from __future__ import annotations

import pytest

from app.admin_store import invalidate_vendor_catalog_cache
from app.cache import api_cache
from app.db import dispose_all_engines
from app.parser import close_llm_client


@pytest.fixture(autouse=True)
def _isolate_test_environment(tmp_path, monkeypatch):
    """
    统一隔离所有测试的数据库环境：
    - 清除 DATABASE_URL 及全部 POSTGRES_* 环境变量，杜绝误连宿主机/容器真实 PostgreSQL；
    - 默认指向当前用例独立的临时 SQLite 文件；
    - 前后清理引擎池、LLM 客户端与进程内缓存，防止用例间串扰。
    """
    for env_key in (
        "DATABASE_URL",
        "POSTGRES_HOST",
        "POSTGRES_PORT",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "POSTGRES_DB",
    ):
        monkeypatch.delenv(env_key, raising=False)

    monkeypatch.setenv("RADAR_DB_PATH", str(tmp_path / "isolated_default.db"))
    invalidate_vendor_catalog_cache()
    dispose_all_engines()
    close_llm_client()
    api_cache.clear()
    try:
        yield
    finally:
        api_cache.clear()
        close_llm_client()
        invalidate_vendor_catalog_cache()
        dispose_all_engines()
