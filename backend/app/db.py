from __future__ import annotations

from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any, Iterator

from sqlalchemy import (
    Column,
    Float,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    func,
    literal,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import URL, Connection, Engine

from app.config import VENDORS_PATH, get_database_url_obj

logger = logging.getLogger(__name__)

ADVISORY_LOCK_INIT_DB = 742001
ADVISORY_LOCK_AUTH = 742004
ADVISORY_LOCK_ANALYTICS_REAL = 742010
ADVISORY_LOCK_ANALYTICS_DEMO = 742011
ADVISORY_LOCK_ADMIN = 742020
ADVISORY_LOCK_NOTIFY = 742030
ADVISORY_LOCK_LLM_USAGE = 742040
ADVISORY_LOCK_DIGEST = 742050

metadata = MetaData()

raw_posts = Table(
    "raw_posts",
    metadata,
    Column("post_id", String(120), primary_key=True),
    Column("title", Text, nullable=False),
    Column("description", Text, nullable=False, server_default=""),
    Column("category", String(64), nullable=False, server_default=""),
    Column("creator", String(128), nullable=False, server_default="unknown"),
    Column("link", Text, nullable=False, server_default=""),
    Column("pub_date", String(64), nullable=False),
    Column("fetched_at", String(64), nullable=False),
    Column("is_demo", Integer, nullable=False, server_default="0"),
    Index("idx_raw_posts_creator_pub", "creator", "pub_date"),
    Index("idx_raw_posts_category_demo", "category", "is_demo"),
    Index("idx_raw_posts_pub_demo", "is_demo", "pub_date"),
)

trade_records = Table(
    "trade_records",
    metadata,
    Column("post_id", String(120), primary_key=True),
    Column("creator", String(128), nullable=False),
    Column("direction", String(16), nullable=False, server_default="unknown"),
    Column("trade_status", String(16), nullable=False, server_default="active"),
    Column("asset_type", String(16), nullable=False, server_default="unknown"),
    Column("vendor", String(64), nullable=False, server_default="Unknown"),
    Column("sku_key", String(128), nullable=False, server_default="unknown"),
    Column("sku_label", String(160), nullable=False, server_default="未知机型"),
    Column("region", String(32), nullable=False, server_default=""),
    Column("price_mode", String(24), nullable=False, server_default="unknown"),
    Column("quote_history_json", Text, nullable=True),
    Column("previous_quote_cny", Float, nullable=True),
    Column("ask_price_cny", Float, nullable=True),
    Column("renew_price", Float, nullable=True),
    Column("renew_currency", String(16), nullable=True),
    Column("billing_cycle", String(24), nullable=True),
    Column("expire_date", String(32), nullable=True),
    Column("residual_value_cny", Float, nullable=True),
    Column("net_premium_cny", Float, nullable=True),
    Column("transfer_type", String(64), nullable=False, server_default=""),
    Column("parse_source", String(16), nullable=False, server_default="rules"),
    Column("confidence", Float, nullable=False, server_default="0.0"),
    Column("pub_date", String(64), nullable=False),
    Column("is_demo", Integer, nullable=False, server_default="0"),
    Column("manual_override", Integer, nullable=False, server_default="0", default=0),
    Column("manual_fields_json", Text, nullable=False, server_default="'[]'", default="[]"),
    Column("manual_note", Text, nullable=True),
    Column("manual_edited_by", String(120), nullable=True),
    Column("manual_edited_at", String(64), nullable=True),
    Index("idx_trade_sku_demo_pub", "sku_key", "is_demo", "pub_date"),
    Index("idx_trade_creator_demo_pub", "creator", "is_demo", "pub_date"),
    Index("idx_trade_vendor_demo", "vendor", "is_demo"),
    Index("idx_trade_asset_demo", "asset_type", "is_demo"),
)

idx_trade_demo_asset_dir_pub = Index(
    "idx_trade_demo_asset_dir_pub",
    trade_records.c.is_demo,
    trade_records.c.asset_type,
    trade_records.c.direction,
    trade_records.c.pub_date,
)

idx_trade_demo_asset_status_pub = Index(
    "idx_trade_demo_asset_status_pub",
    trade_records.c.is_demo,
    trade_records.c.asset_type,
    trade_records.c.trade_status,
    trade_records.c.pub_date,
)

flip_pairs = Table(
    "flip_pairs",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("creator", String(128), nullable=False),
    Column("sku_key", String(128), nullable=False),
    Column("sku_label", String(160), nullable=False),
    Column("buy_post_id", String(120), nullable=False),
    Column("sell_post_id", String(120), nullable=False),
    Column("buy_price_cny", Float, nullable=True),
    Column("sell_price_cny", Float, nullable=True),
    Column("buy_premium_cny", Float, nullable=True),
    Column("sell_premium_cny", Float, nullable=True),
    Column("profit_cny", Float, nullable=False),
    Column("hold_days", Float, nullable=False),
    Column("buy_date", String(64), nullable=False),
    Column("sell_date", String(64), nullable=False),
    Column("is_demo", Integer, nullable=False, server_default="0"),
    UniqueConstraint("buy_post_id", "sell_post_id", name="uq_flip_buy_sell"),
    Index("idx_flip_creator_demo", "creator", "is_demo"),
    Index("idx_flip_sku_demo", "sku_key", "is_demo"),
)

trader_scores = Table(
    "trader_scores",
    metadata,
    Column("creator", String(128), primary_key=True),
    Column("is_demo", Integer, primary_key=True, server_default="0"),
    Column("score", Integer, nullable=False, server_default="0"),
    Column("risk_level", String(16), nullable=False, server_default="low"),
    Column("flip_score", Float, nullable=False, server_default="0.0"),
    Column("ratio_score", Float, nullable=False, server_default="0.0"),
    Column("freq_score", Float, nullable=False, server_default="0.0"),
    Column("premium_score", Float, nullable=False, server_default="0.0"),
    Column("flip_count", Integer, nullable=False, server_default="0"),
    Column("est_profit_cny", Float, nullable=False, server_default="0.0"),
    Column("total_posts", Integer, nullable=False, server_default="0"),
    Column("vps_trade_posts", Integer, nullable=False, server_default="0"),
    Column("trade_ratio", Float, nullable=False, server_default="0.0"),
    Column("recent_30d_buys", Integer, nullable=False, server_default="0"),
    Column("recent_30d_sells", Integer, nullable=False, server_default="0"),
    Column("avg_premium_deviation", Float, nullable=False, server_default="0.0"),
    Column("tags_json", Text, nullable=False, server_default="[]"),
    Column("top_vendors_json", Text, nullable=False, server_default="[]"),
    Column("latest_pub_date", String(64), nullable=True),
    Column("updated_at", String(64), nullable=False),
    Index("idx_trader_scores_demo_score", "is_demo", "score"),
)

alerts = Table(
    "alerts",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("alert_key", String(255), nullable=False, unique=True),
    Column("alert_type", String(32), nullable=False),
    Column("severity", String(16), nullable=False),
    Column("creator", String(128), nullable=True),
    Column("sku_key", String(128), nullable=True),
    Column("post_id", String(120), nullable=True),
    Column("title", Text, nullable=False),
    Column("summary", Text, nullable=False),
    Column("detail_json", Text, nullable=False, server_default="{}"),
    Column("is_read", Integer, nullable=False, server_default="0"),
    Column("created_at", String(64), nullable=False),
    Column("is_demo", Integer, nullable=False, server_default="0"),
    Index("idx_alerts_demo_read_created", "is_demo", "is_read", "created_at"),
    Index("idx_alerts_type_severity", "alert_type", "severity"),
)

# 实例管理员的资产独立存储，不与公开关注列表或演示数据混用。
owned_assets = Table(
    "owned_assets", metadata,
    Column("id", String(40), primary_key=True),
    Column("name", String(80), nullable=False),
    Column("sku_key", String(128), nullable=False),
    Column("cost", Float, nullable=False),
    Column("renew_price", Float, nullable=False),
    Column("renew_currency", String(8), nullable=False),
    Column("billing_cycle", String(24), nullable=False),
    Column("expire_date", String(10), nullable=False),
    Column("remind", Integer, nullable=False, server_default="0"),
    Index("idx_assets_renewal", "remind", "expire_date"),
)

watchlist = Table(
    "watchlist",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("target_type", String(16), nullable=False),
    Column("target_value", String(160), nullable=False),
    Column("note", Text, nullable=False, server_default=""),
    Column("created_at", String(64), nullable=False),
    UniqueConstraint("target_type", "target_value", name="uq_watchlist_target"),
)

sync_meta = Table(
    "sync_meta",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("last_sync_at", String(64), nullable=True),
    Column("status", String(24), nullable=False, server_default="idle"),
    Column("last_added", Integer, nullable=False, server_default="0"),
    Column("last_total", Integer, nullable=False, server_default="0"),
    Column("error_message", Text, nullable=False, server_default=""),
)

http_fetch_state = Table(
    "http_fetch_state",
    metadata,
    Column("url", String(255), primary_key=True),
    Column("etag", String(255), nullable=True),
    Column("last_modified", String(128), nullable=True),
    Column("updated_at", String(64), nullable=False),
)

app_settings = Table(
    "app_settings",
    metadata,
    Column("key", String(64), primary_key=True),
    Column("value_json", Text, nullable=False),
    Column("updated_at", String(64), nullable=False),
)

def sync_outcomes(conn: Connection) -> list[bool]:
    """仅保留最近 30 次已提交的采集终态，不记录地址、凭据或异常正文。"""
    value = conn.execute(select(app_settings.c.value_json).where(
        app_settings.c.key == "rss_recent_outcomes"
    )).scalar_one_or_none()
    try:
        items = json.loads(value or "[]")
    except ValueError:
        return []
    return [v for v in items if isinstance(v, bool)][-30:] if isinstance(items, list) else []


vendor_catalog = Table(
    "vendor_catalog",
    metadata,
    Column("vendor_id", String(64), primary_key=True),
    Column("name", String(64), nullable=False),
    Column("display_name", String(128), nullable=False, server_default="", default=""),
    Column("priority", Integer, nullable=False, server_default="2", default=2),
    Column("enabled", Integer, nullable=False, server_default="1", default=1),
    Column("aliases_json", Text, nullable=False),
    Column("skus_json", Text, nullable=False),
    Column("updated_at", String(64), nullable=False),
)

alert_deliveries = Table(
    "alert_deliveries",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("alert_key", String(255), nullable=False),
    Column("channel_id", String(64), nullable=False),
    Column("channel_type", String(32), nullable=False),
    Column("status", String(16), nullable=False),
    Column("error_message", Text, nullable=True),
    Column("attempt_count", Integer, nullable=False, server_default="0", default=0),
    Column("next_retry_at", String(64), nullable=True),
    Column("payload_json", Text, nullable=True),
    Column("created_at", String(64), nullable=False),
    Column("updated_at", String(64), nullable=True),
    UniqueConstraint("alert_key", "channel_id", name="uq_alert_deliveries_key_channel"),
    Index("ix_alert_deliveries_created_at", "created_at"),
)

llm_usage_daily = Table(
    "llm_usage_daily",
    metadata,
    Column("day", String(10), primary_key=True),
    Column("calls", Integer, nullable=False, server_default="0", default=0),
    Column("success_calls", Integer, nullable=False, server_default="0", default=0),
    Column("failed_calls", Integer, nullable=False, server_default="0", default=0),
    Column("json_fallback_calls", Integer, nullable=False, server_default="0", default=0),
    Column("quota_skipped", Integer, nullable=False, server_default="0", default=0),
    Column("prompt_tokens", Integer, nullable=False, server_default="0", default=0),
    Column("completion_tokens", Integer, nullable=False, server_default="0", default=0),
    Column("total_tokens", Integer, nullable=False, server_default="0", default=0),
    Column("total_latency_ms", Integer, nullable=False, server_default="0", default=0),
    Column("updated_at", String(64), nullable=False),
)

market_digests = Table(
    "market_digests",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("digest_key", String(120), nullable=False, unique=True),
    Column("period_type", String(16), nullable=False),
    Column("is_demo", Integer, nullable=False, server_default="0", default=0),
    Column("period_start", String(64), nullable=False),
    Column("period_end", String(64), nullable=False),
    Column("title", Text, nullable=False),
    Column("summary_md", Text, nullable=False),
    Column("stats_json", Text, nullable=False, server_default="{}", default="{}"),
    Column("source", String(16), nullable=False, server_default="rules", default="rules"),
    Column("ai_model", String(128), nullable=True),
    Column("status", String(16), nullable=False, server_default="ready", default="ready"),
    Column("push_status", String(16), nullable=False, server_default="idle", default="idle"),
    Column("content_version", Integer, nullable=False, server_default="1", default=1),
    Column("push_attempt_count", Integer, nullable=False, server_default="0", default=0),
    Column("push_generation", Integer, nullable=False, server_default="0", default=0),
    Column("next_push_retry_at", String(64), nullable=True),
    Column("pushed_at", String(64), nullable=True),
    Column("created_at", String(64), nullable=False),
    Column("updated_at", String(64), nullable=True),
    Index("idx_digests_period_demo_created", "period_type", "is_demo", "created_at"),
)

admin_accounts = Table(
    "admin_accounts",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("username", String(64), nullable=False, unique=True),
    Column("password_hash", Text, nullable=False),
    Column("must_change_password", Integer, nullable=False, server_default="0", default=0),
    Column("created_at", String(64), nullable=False),
    Column("updated_at", String(64), nullable=False),
)

admin_sessions = Table(
    "admin_sessions",
    metadata,
    Column("token_hash", String(64), primary_key=True),
    Column("username", String(64), nullable=False),
    Column("created_at", String(64), nullable=False),
    Column("expires_at", String(64), nullable=False),
    Column("last_seen_at", String(64), nullable=False),
    Index("idx_admin_sessions_expires_at", "expires_at"),
)

admin_auth_attempts = Table(
    "admin_auth_attempts",
    metadata,
    Column("attempt_id", String(64), primary_key=True),
    Column("bucket_key", String(128), nullable=False),
    Column("created_at", String(64), nullable=False),
    Index("idx_admin_auth_attempts_bucket_created", "bucket_key", "created_at"),
    Index("idx_admin_auth_attempts_created_at", "created_at"),
)

_ENGINES_LOCK = threading.Lock()
_ENGINES: dict[str, Engine] = {}
_SQLITE_LOCKS_GUARD = threading.Lock()
_SQLITE_WRITE_LOCKS: dict[tuple[str, int], threading.RLock] = {}


def _engine_cache_key(target: URL | str) -> str:
    if isinstance(target, URL):
        return target.render_as_string(hide_password=False)
    return target


def _get_sqlite_lock(engine_key: str, lock_id: int) -> threading.RLock:
    key = (engine_key, lock_id)
    with _SQLITE_LOCKS_GUARD:
        lock = _SQLITE_WRITE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _SQLITE_WRITE_LOCKS[key] = lock
        return lock


@contextmanager
def db_write_lock(conn: Connection, lock_id: int) -> Iterator[None]:
    """
    跨进程/跨线程数据库写互斥锁：
    - PostgreSQL：使用事务级 pg_advisory_xact_lock（同事务可重入，提交/回滚自动释放）。
    - SQLite：使用进程内可重入 RLock 串行化重算与建表。
    """
    if conn.dialect.name == "postgresql":
        conn.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})
        yield
        return

    engine_key = conn.engine.url.render_as_string(hide_password=False)
    lock = _get_sqlite_lock(engine_key, lock_id)
    with lock:
        yield


def analytics_lock_id(is_demo: int) -> int:
    return ADVISORY_LOCK_ANALYTICS_DEMO if int(is_demo) == 1 else ADVISORY_LOCK_ANALYTICS_REAL


def get_engine(db_path: Path | None = None, database_url: str | URL | None = None) -> Engine:
    target: URL | str = database_url if database_url is not None else get_database_url_obj(db_path)
    cache_key = _engine_cache_key(target)

    with _ENGINES_LOCK:
        existing = _ENGINES.get(cache_key)
        if existing is not None:
            return existing

        is_sqlite = (
            target.drivername.startswith("sqlite")
            if isinstance(target, URL)
            else str(target).startswith("sqlite:///")
        )
        if is_sqlite:
            url_str = cache_key
            if url_str.startswith("sqlite:///"):
                file_path = Path(url_str[len("sqlite:///") :])
                if str(file_path) != ":memory:":
                    file_path.parent.mkdir(parents=True, exist_ok=True)
            engine = create_engine(
                target,
                future=True,
                hide_parameters=True,
                connect_args={"check_same_thread": False, "timeout": 30.0},
            )

            @event.listens_for(engine, "connect")
            def _set_sqlite_pragma(dbapi_conn: Any, _record: Any) -> None:
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL;")
                cur.execute("PRAGMA synchronous=NORMAL;")
                cur.execute("PRAGMA foreign_keys=ON;")
                cur.execute("PRAGMA busy_timeout=15000;")
                cur.close()
        else:
            engine = create_engine(
                target,
                future=True,
                hide_parameters=True,
                pool_size=10,
                max_overflow=20,
                pool_pre_ping=True,
                pool_recycle=1800,
            )

        _ENGINES[cache_key] = engine
        return engine


def dispose_all_engines() -> None:
    with _ENGINES_LOCK:
        engines = list(_ENGINES.values())
        _ENGINES.clear()
    for eng in engines:
        eng.dispose()


def dialect_insert(conn: Connection, table: Table):
    """返回支持 on_conflict_do_update / on_conflict_do_nothing 的方言 insert。"""
    if conn.dialect.name == "postgresql":
        return pg_insert(table)
    return sqlite_insert(table)


@contextmanager
def get_conn(db_path: Path | None = None, database_url: str | URL | None = None) -> Iterator[Connection]:
    engine = get_engine(db_path=db_path, database_url=database_url)
    with engine.begin() as conn:
        yield conn


@contextmanager
def get_write_conn(
    db_path: Path | None = None,
    database_url: str | URL | None = None,
    lock_id: int = ADVISORY_LOCK_ANALYTICS_REAL,
    extra_lock_ids: tuple[int, ...] = (),
) -> Iterator[Connection]:
    """
    带写域互斥锁的事务上下文（支持多锁按升序获取，杜绝锁序环路死锁）：
    - SQLite：先按升序获取所有按 (engine_key, lock_id) 隔离的可重入 RLock，再显式开启 BEGIN IMMEDIATE 写事务，
      直到 COMMIT / ROLLBACK 完成后才释放锁，确保读/写一致性边界完整且绝不与 BEGIN IMMEDIATE 形成 AB-BA 死锁。
    - PostgreSQL：开启事务后按升序依次执行 SELECT pg_advisory_xact_lock(:lock_id)，持锁至事务提交或回滚。
    """
    ordered_locks = sorted({int(lock_id), *(int(lid) for lid in extra_lock_ids)})
    engine = get_engine(db_path=db_path, database_url=database_url)
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            for lid in ordered_locks:
                conn.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lid})
            yield conn
        return

    engine_key = engine.url.render_as_string(hide_password=False)
    with ExitStack() as stack:
        for lid in ordered_locks:
            stack.enter_context(_get_sqlite_lock(engine_key, lid))
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.exec_driver_sql("COMMIT")
            except BaseException:
                try:
                    conn.exec_driver_sql("ROLLBACK")
                except Exception:
                    pass
                raise


def db_path_from_conn(conn: Connection) -> Path | None:
    """若当前连接为本地文件 SQLite，返回其文件路径以便跨模块精确透传 db_path。"""
    url = conn.engine.url
    if url.drivername.startswith("sqlite") and url.database and url.database != ":memory:":
        return Path(url.database)
    return None


def _seed_default_vendors_if_empty(conn: Connection) -> None:
    """
    仅当尚未标记初始化（vendor_catalog_seeded 不存在）且 vendor_catalog 为空时，
    从 vendors.json 导入全部默认厂家与 SKU；用户删空全部厂家后重启绝不重新灌入默认值。
    同时初始化持久单调版本号 vendor_catalog_revision = 1。
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    seeded_row = conn.execute(
        select(app_settings.c.key).where(app_settings.c.key == "vendor_catalog_seeded")
    ).first()

    if seeded_row is None:
        existing_cnt = int(conn.execute(select(func.count()).select_from(vendor_catalog)).scalar_one())
        if existing_cnt == 0 and VENDORS_PATH.exists():
            with VENDORS_PATH.open("r", encoding="utf-8") as f:
                raw = json.load(f)
            rows = []
            for v in raw.get("vendors", []):
                vid = str(v["id"]).strip()
                name = str(v["name"]).strip()
                display_name = str(v.get("display_name") or name).strip()
                priority = int(v.get("priority", 2))
                aliases = [str(a).strip() for a in v.get("aliases", []) if str(a).strip()]
                skus = v.get("skus", [])
                rows.append(
                    {
                        "vendor_id": vid,
                        "name": name,
                        "display_name": display_name,
                        "priority": priority,
                        "enabled": 1,
                        "aliases_json": json.dumps(aliases, ensure_ascii=False),
                        "skus_json": json.dumps(skus, ensure_ascii=False),
                        "updated_at": now_iso,
                    }
                )
            if rows:
                stmt = (
                    dialect_insert(conn, vendor_catalog)
                    .values(rows)
                    .on_conflict_do_nothing(index_elements=["vendor_id"])
                )
                conn.execute(stmt)
        seed_marker = (
            dialect_insert(conn, app_settings)
            .values(key="vendor_catalog_seeded", value_json="true", updated_at=now_iso)
            .on_conflict_do_nothing(index_elements=["key"])
        )
        conn.execute(seed_marker)

    rev_init = (
        dialect_insert(conn, app_settings)
        .values(key="vendor_catalog_revision", value_json="1", updated_at=now_iso)
        .on_conflict_do_nothing(index_elements=["key"])
    )
    conn.execute(rev_init)


MIGRATION_TRADE_STATUS_BACKFILLED_KEY = "migration_trade_status_backfilled"


def _ensure_trade_records_columns(conn: Connection) -> bool:
    """兼容已有旧表结构，幂等补齐 trade_records 增量列（SQLite / PostgreSQL 通用）；返回本次是否新增了 trade_status 列。"""
    from sqlalchemy import inspect as sa_inspect

    existing_cols = {c["name"] for c in sa_inspect(conn).get_columns("trade_records")}
    added_trade_status = False
    migrations = [
        ("trade_status", "VARCHAR(16) NOT NULL DEFAULT 'active'"),
        ("quote_history_json", "TEXT"),
        ("previous_quote_cny", "FLOAT"),
        ("manual_override", "INTEGER NOT NULL DEFAULT 0"),
        ("manual_fields_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("manual_note", "TEXT"),
        ("manual_edited_by", "VARCHAR(120)"),
        ("manual_edited_at", "VARCHAR(64)"),
    ]
    for col_name, col_ddl in migrations:
        if col_name not in existing_cols:
            conn.execute(text(f"ALTER TABLE trade_records ADD COLUMN {col_name} {col_ddl}"))
            if col_name == "trade_status":
                added_trade_status = True
    return added_trade_status


def _backfill_legacy_trade_status(
    *,
    db_path: Path | None = None,
    database_url: str | URL | None = None,
) -> None:
    """
    旧库升级补齐 trade_status 列后，一次性纯规则、无 LLM、无推送回填存量完结帖状态：
    - 使用独立 ANALYTICS 写域锁（避免与 ADVISORY_LOCK_INIT_DB 产生锁序冲突）；
    - 若有存量记录由 active 回填为 closed，自动按域重算分析表（collect_new_alerts=None，绝不触发推送）清理残留活跃价格预警；
    - 完成后写入幂等标记 app_settings['migration_trade_status_backfilled']。
    """
    from app.analyzer import recompute_analytics
    from app.parser import _detect_trade_status, strip_html

    now_iso = datetime.now(timezone.utc).isoformat()
    with get_write_conn(
        db_path=db_path,
        database_url=database_url,
        lock_id=ADVISORY_LOCK_ANALYTICS_REAL,
        extra_lock_ids=(ADVISORY_LOCK_ANALYTICS_DEMO,),
    ) as conn:
        already = conn.execute(
            select(app_settings.c.key).where(app_settings.c.key == MIGRATION_TRADE_STATUS_BACKFILLED_KEY)
        ).first()
        if already is not None:
            return

        rows = conn.execute(
            select(
                trade_records.c.post_id,
                trade_records.c.is_demo,
                raw_posts.c.title,
                raw_posts.c.description,
            )
            .select_from(trade_records.join(raw_posts, raw_posts.c.post_id == trade_records.c.post_id))
            .where(trade_records.c.trade_status == "active")
        ).mappings().all()

        closed_ids: list[str] = []
        affected_domains: set[int] = set()
        for r in rows:
            title_str = str(r["title"] or "")
            desc_str = strip_html(str(r["description"] or ""))
            status, _reason = _detect_trade_status(title_str, desc_str)
            if status == "closed":
                closed_ids.append(str(r["post_id"]))
                affected_domains.add(int(r["is_demo"]))

        for i in range(0, len(closed_ids), 500):
            chunk = closed_ids[i : i + 500]
            conn.execute(
                update(trade_records)
                .where(trade_records.c.post_id.in_(chunk))
                .values(trade_status="closed")
            )

        for domain in sorted(affected_domains):
            recompute_analytics(conn, is_demo=domain, collect_new_alerts=None)

        marker_stmt = (
            dialect_insert(conn, app_settings)
            .values(
                key=MIGRATION_TRADE_STATUS_BACKFILLED_KEY,
                value_json="true",
                updated_at=now_iso,
            )
            .on_conflict_do_nothing(index_elements=["key"])
        )
        conn.execute(marker_stmt)
        if closed_ids:
            logger.info(
                "旧库升级已完成 trade_status 存量回填：标记 %s 条完结帖并清理域 %s 残留活跃预警",
                len(closed_ids),
                sorted(affected_domains),
            )


def _ensure_alert_deliveries_columns(conn: Connection) -> None:
    """兼容已有旧表结构，幂等补齐 alert_deliveries 增量列（SQLite / PostgreSQL 通用）。"""
    from sqlalchemy import inspect as sa_inspect

    existing_cols = {c["name"] for c in sa_inspect(conn).get_columns("alert_deliveries")}
    migrations = [
        ("attempt_count", "INTEGER NOT NULL DEFAULT 0"),
        ("next_retry_at", "VARCHAR(64)"),
        ("payload_json", "TEXT"),
        ("updated_at", "VARCHAR(64)"),
    ]
    for col_name, col_ddl in migrations:
        if col_name not in existing_cols:
            conn.execute(text(f"ALTER TABLE alert_deliveries ADD COLUMN {col_name} {col_ddl}"))


def _ensure_market_digests_columns(conn: Connection) -> None:
    """兼容已有旧表结构，幂等补齐 market_digests 增量列（SQLite / PostgreSQL 通用）。"""
    from sqlalchemy import inspect as sa_inspect

    existing_cols = {c["name"] for c in sa_inspect(conn).get_columns("market_digests")}
    migrations = [
        ("status", "VARCHAR(16) NOT NULL DEFAULT 'ready'"),
        ("push_status", "VARCHAR(16) NOT NULL DEFAULT 'idle'"),
        ("updated_at", "VARCHAR(64)"),
        ("content_version", "INTEGER NOT NULL DEFAULT 1"),
        ("push_attempt_count", "INTEGER NOT NULL DEFAULT 0"),
        ("push_generation", "INTEGER NOT NULL DEFAULT 0"),
        ("next_push_retry_at", "VARCHAR(64)"),
    ]
    for col_name, col_ddl in migrations:
        if col_name not in existing_cols:
            conn.execute(text(f"ALTER TABLE market_digests ADD COLUMN {col_name} {col_ddl}"))


def _ensure_admin_auth_attempts_schema(conn: Connection) -> None:
    """兼容旧结构 admin_auth_attempts（无 attempt_id 主键列时安全重建，该表仅存 60s 临时计数）。"""
    from sqlalchemy import inspect as sa_inspect

    inspector = sa_inspect(conn)
    if not inspector.has_table("admin_auth_attempts"):
        return
    existing_cols = {c["name"] for c in inspector.get_columns("admin_auth_attempts")}
    if "attempt_id" not in existing_cols:
        conn.execute(text("DROP TABLE admin_auth_attempts"))


def _ensure_admin_accounts_columns(conn: Connection) -> None:
    """兼容已有旧表结构，幂等补齐 admin_accounts.must_change_password 列（SQLite / PostgreSQL 通用）。"""
    from sqlalchemy import inspect as sa_inspect

    existing_cols = {c["name"] for c in sa_inspect(conn).get_columns("admin_accounts")}
    if "must_change_password" not in existing_cols:
        conn.execute(
            text("ALTER TABLE admin_accounts ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")
        )


def init_db(
    db_path: Path | None = None,
    database_url: str | URL | None = None,
    retries: int = 5,
    retry_delay: float = 1.0,
) -> None:
    max_attempts = max(1, int(retries))
    last_exc: Exception | None = None

    for attempt in range(1, max_attempts + 1):
        try:
            needs_trade_status_backfill = False
            with get_write_conn(
                db_path=db_path,
                database_url=database_url,
                lock_id=ADVISORY_LOCK_INIT_DB,
            ) as conn:
                _ensure_admin_auth_attempts_schema(conn)
                metadata.create_all(bind=conn)
                added_trade_status = _ensure_trade_records_columns(conn)
                _ensure_alert_deliveries_columns(conn)
                _ensure_market_digests_columns(conn)
                _ensure_admin_accounts_columns(conn)
                idx_trade_demo_asset_dir_pub.create(bind=conn, checkfirst=True)
                idx_trade_demo_asset_status_pub.create(bind=conn, checkfirst=True)
                stmt = (
                    dialect_insert(conn, sync_meta)
                    .values(
                        id=1,
                        last_sync_at=None,
                        status="idle",
                        last_added=0,
                        last_total=0,
                        error_message="",
                    )
                    .on_conflict_do_nothing(index_elements=["id"])
                )
                conn.execute(stmt)
                _seed_default_vendors_if_empty(conn)

                has_marker = (
                    conn.execute(
                        select(app_settings.c.key).where(
                            app_settings.c.key == MIGRATION_TRADE_STATUS_BACKFILLED_KEY
                        )
                    ).first()
                    is not None
                )
                if not has_marker:
                    existing_trades = int(
                        conn.execute(select(func.count()).select_from(trade_records)).scalar_one()
                    )
                    if added_trade_status or existing_trades > 0:
                        needs_trade_status_backfill = True
                    else:
                        conn.execute(
                            dialect_insert(conn, app_settings)
                            .values(
                                key=MIGRATION_TRADE_STATUS_BACKFILLED_KEY,
                                value_json="true",
                                updated_at=datetime.now(timezone.utc).isoformat(),
                            )
                            .on_conflict_do_nothing(index_elements=["key"])
                        )
            if needs_trade_status_backfill:
                _backfill_legacy_trade_status(db_path=db_path, database_url=database_url)
            return
        except Exception as exc:
            last_exc = exc
            if attempt >= max_attempts:
                raise
            logger.warning("init_db 第 %s/%s 次失败，%.1fs 后重试: %s", attempt, max_attempts, retry_delay, exc)
            if retry_delay > 0:
                time.sleep(retry_delay)

    if last_exc is not None:
        raise last_exc


def mode_condition(mode: str, col: Any):
    normalized = (mode or "all").strip().lower()
    if normalized == "real":
        return col == 0
    if normalized == "demo":
        return col == 1
    return literal(True)
