from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import feedparser
import httpx
from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.engine import Connection

from app.admin_store import (
    active_db_path,
    get_vendor_catalog_revision_from_conn,
    is_op_owner,
    pinned_vendor_catalog,
    read_vendor_catalog_with_revision_from_conn,
)
from app.analyzer import recompute_analytics
from app.cache import api_cache
from app.config import get_rss_url
from app.db import (
    ADVISORY_LOCK_ADMIN,
    alerts,
    analytics_lock_id,
    db_path_from_conn,
    db_write_lock,
    dialect_insert,
    flip_pairs,
    get_conn,
    get_engine,
    get_write_conn,
    http_fetch_state,
    raw_posts,
    sync_meta,
    trade_records,
)
from app.parser import PARSER_VERSION, parse_trade_post

logger = logging.getLogger(__name__)

POST_ID_RE = re.compile(r"/post-(\d+)(?:-\d+)?")
# 瞬时网络超时或 5xx 响应的重试退避间隔（最多重试 2 次）
_RSS_RETRY_DELAYS: tuple[float, ...] = (0.5, 1.0)
VALID_FEED_VERSION_PREFIXES = ("rss", "atom", "rdf")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _strip_nul(val: Any) -> str:
    return str(val or "").replace("\x00", "")


def _extract_post_id(entry: dict[str, Any]) -> str:
    for candidate in (entry.get("id"), entry.get("guid"), entry.get("link")):
        if not candidate:
            continue
        m = POST_ID_RE.search(str(candidate))
        if m:
            return m.group(1)
    fallback = _strip_nul(entry.get("id") or entry.get("link") or entry.get("title") or "")
    return re.sub(r"[^a-zA-Z0-9_-]", "_", fallback)[:80] or "unknown"


def _parse_entry_pub_date(entry: dict[str, Any]) -> str:
    raw = entry.get("published") or entry.get("updated") or ""
    if raw:
        try:
            dt = parsedate_to_datetime(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat()
        except Exception:
            pass
    parsed_tuple = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed_tuple:
        try:
            dt = datetime(*parsed_tuple[:6], tzinfo=timezone.utc)
            return dt.isoformat()
        except Exception:
            pass
    return datetime.now(timezone.utc).isoformat()


def _extract_category(entry: dict[str, Any]) -> str:
    tags = entry.get("tags") or []
    if tags and isinstance(tags, list):
        term = tags[0].get("term") if isinstance(tags[0], dict) else None
        if term:
            return _strip_nul(term).strip().lower()
    cat = entry.get("category")
    if cat:
        return _strip_nul(cat).strip().lower()
    return ""


def _extract_creator(entry: dict[str, Any]) -> str:
    for key in ("author", "dc_creator", "creator"):
        val = entry.get(key)
        if val and _strip_nul(val).strip():
            return _strip_nul(val).strip()
    return "unknown"


def _normalize_post_fields(item: dict[str, Any], default_now_iso: str) -> dict[str, str]:
    return {
        "post_id": _strip_nul(item["post_id"])[:120],
        "title": _strip_nul(item.get("title", "")),
        "description": _strip_nul(item.get("description", "")),
        "category": _strip_nul(item.get("category", ""))[:64],
        "creator": (_strip_nul(item.get("creator", "unknown")) or "unknown")[:128],
        "link": _strip_nul(item.get("link", "")),
        "pub_date": _strip_nul(item.get("pub_date") or default_now_iso)[:64],
        "fetched_at": _strip_nul(item.get("fetched_at") or default_now_iso)[:64],
    }


def _parse_sig(row: dict[str, str]) -> tuple[str, str, str, str]:
    """影响解析结果的字段签名（任一变化需要重新执行 parse_trade_post）。"""
    return (row["title"], row["description"], row["category"], row["pub_date"])


def _full_sig(row: dict[str, str]) -> tuple[str, str, str, str, str, str]:
    """完整规范化字段签名（含元数据 creator / link）。"""
    return (
        row["title"],
        row["description"],
        row["creator"],
        row["category"],
        row["link"],
        row["pub_date"],
    )


def _fetch_existing_post_rows(conn: Connection, post_ids: list[str]) -> dict[str, dict[str, str]]:
    """批量查询已存在帖子的完整规范化字段，用于精确区分未变更、仅元数据更正与需重解析。"""
    unique_ids = list(dict.fromkeys(post_ids))
    if not unique_ids:
        return {}
    existing: dict[str, dict[str, str]] = {}
    for i in range(0, len(unique_ids), 500):
        chunk = unique_ids[i : i + 500]
        rows = conn.execute(
            select(
                raw_posts.c.post_id,
                raw_posts.c.title,
                raw_posts.c.description,
                raw_posts.c.category,
                raw_posts.c.creator,
                raw_posts.c.link,
                raw_posts.c.pub_date,
                raw_posts.c.fetched_at,
            ).where(raw_posts.c.post_id.in_(chunk))
        ).mappings().all()
        for r in rows:
            pid = str(r["post_id"])
            existing[pid] = {
                "post_id": pid,
                "title": str(r["title"] or ""),
                "description": str(r["description"] or ""),
                "category": str(r["category"] or ""),
                "creator": str(r["creator"] or "unknown"),
                "link": str(r["link"] or ""),
                "pub_date": str(r["pub_date"] or ""),
                "fetched_at": str(r["fetched_at"] or ""),
            }
    return existing


def _dedupe_posts_by_id(posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: dict[str, dict[str, Any]] = {}
    for item in posts:
        pid = _strip_nul(item["post_id"])[:120]
        deduped[pid] = item
    return list(deduped.values())


def _is_valid_rss_feed(feed: Any) -> bool:
    """严格校验 feedparser 解析结果的版本字段，拦截带 <title> 的普通 200 HTML 页面或错误页。"""
    version = str(feed.get("version") or "").strip().lower()
    if not version or not version.startswith(VALID_FEED_VERSION_PREFIXES):
        return False
    if feed.get("bozo") and not (feed.get("entries") or []):
        return False
    return True


def _get_fetch_state_tuple(conn: Connection, url: str) -> tuple[str | None, str | None, str | None]:
    """读取该 URL 当前的 (etag, last_modified, updated_at) 基线。"""
    row = conn.execute(
        select(
            http_fetch_state.c.etag,
            http_fetch_state.c.last_modified,
            http_fetch_state.c.updated_at,
        ).where(http_fetch_state.c.url == url[:255])
    ).mappings().first()
    if not row:
        return None, None, None
    return (
        str(row["etag"]) if row["etag"] is not None else None,
        str(row["last_modified"]) if row["last_modified"] is not None else None,
        str(row["updated_at"]) if row["updated_at"] is not None else None,
    )


def _get_fetch_watermark(conn: Connection, url: str) -> str | None:
    """读取该 URL 的单调成功同步水位（http_fetch_state.updated_at）。"""
    return _get_fetch_state_tuple(conn, url)[2]


def _get_sync_meta_last_at(conn: Connection) -> str | None:
    row = conn.execute(select(sync_meta.c.last_sync_at).where(sync_meta.c.id == 1)).mappings().first()
    if row and row["last_sync_at"]:
        return str(row["last_sync_at"])
    return None


def _is_stale_against_watermarks(
    conn: Connection,
    url: str,
    fetch_started_at: str,
    include_sync_meta: bool = True,
) -> bool:
    """判断本次抓取是否严格早于数据库中已提交的较新水位。"""
    state_wm = _get_fetch_watermark(conn, url)
    if state_wm and fetch_started_at < state_wm:
        return True
    if include_sync_meta:
        meta_wm = _get_sync_meta_last_at(conn)
        if meta_wm and fetch_started_at < meta_wm:
            return True
    return False


def _update_http_fetch_state(
    conn: Connection,
    url: str,
    etag: str | None,
    last_modified: str | None,
    updated_at: str,
) -> bool:
    """
    更新 http_fetch_state 并始终保留该 URL 的记录行作为单调成功水位线：
    - 若数据库中已有更新的 updated_at > 本次时间戳，跳过覆盖并返回 False；
    - 收到 200 但未携带 ETag/Last-Modified 时，写入 etag=None, last_modified=None, updated_at=updated_at，
      不删除该行，避免丢失水位线导致较旧抓取晚到时覆写数据或恢复旧验证头。
    """
    url_key = url[:255]
    existing_wm = _get_fetch_watermark(conn, url_key)
    if existing_wm and updated_at < existing_wm:
        return False

    stmt = dialect_insert(conn, http_fetch_state).values(
        url=url_key,
        etag=etag[:255] if etag else None,
        last_modified=last_modified[:128] if last_modified else None,
        updated_at=updated_at,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["url"],
        set_={
            "etag": stmt.excluded.etag,
            "last_modified": stmt.excluded.last_modified,
            "updated_at": stmt.excluded.updated_at,
        },
    )
    conn.execute(stmt)
    return True


def _update_sync_meta_if_newer(
    conn: Connection,
    url: str,
    fetch_started_at: str,
    values: dict[str, Any],
) -> bool:
    """仅当本次抓取不早于当前最新水位时才更新 sync_meta，防止晚到请求或异常倒退同步状态。"""
    if _is_stale_against_watermarks(conn, url, fetch_started_at, include_sync_meta=True):
        return False
    conn.execute(update(sync_meta).where(sync_meta.c.id == 1).values(**values))
    return True


def _upsert_trade_record(conn: Connection, record: dict[str, Any]) -> None:
    # 兼容 trade_records.region NOT NULL 列约束：解析层降级置 None 时安全落库为空串
    db_record = {**record, "region": record.get("region") or ""}
    tr_stmt = dialect_insert(conn, trade_records).values(**db_record)
    tr_stmt = tr_stmt.on_conflict_do_update(
        index_elements=["post_id"],
        set_={
            "creator": tr_stmt.excluded.creator,
            "direction": tr_stmt.excluded.direction,
            "asset_type": tr_stmt.excluded.asset_type,
            "vendor": tr_stmt.excluded.vendor,
            "sku_key": tr_stmt.excluded.sku_key,
            "sku_label": tr_stmt.excluded.sku_label,
            "region": tr_stmt.excluded.region,
            "price_mode": tr_stmt.excluded.price_mode,
            "ask_price_cny": tr_stmt.excluded.ask_price_cny,
            "renew_price": tr_stmt.excluded.renew_price,
            "renew_currency": tr_stmt.excluded.renew_currency,
            "billing_cycle": tr_stmt.excluded.billing_cycle,
            "expire_date": tr_stmt.excluded.expire_date,
            "residual_value_cny": tr_stmt.excluded.residual_value_cny,
            "net_premium_cny": tr_stmt.excluded.net_premium_cny,
            "transfer_type": tr_stmt.excluded.transfer_type,
            "parse_source": tr_stmt.excluded.parse_source,
            "confidence": tr_stmt.excluded.confidence,
            "pub_date": tr_stmt.excluded.pub_date,
        },
    )
    conn.execute(tr_stmt)


def _fetch_rss_response(
    target_url: str,
    headers: dict[str, str],
) -> httpx.Response:
    """发起 RSS HTTP 请求，对瞬时网络错误或 5xx 增加最多 2 次短退避重试。"""
    max_attempts = 1 + len(_RSS_RETRY_DELAYS)
    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        for attempt in range(max_attempts):
            try:
                resp = client.get(target_url, headers=headers)
                if resp.status_code >= 500 and attempt < len(_RSS_RETRY_DELAYS):
                    delay = _RSS_RETRY_DELAYS[attempt]
                    logger.warning(
                        "RSS 响应 %s，将在 %.1fs 后重试 (%s/%s)",
                        resp.status_code,
                        delay,
                        attempt + 1,
                        len(_RSS_RETRY_DELAYS),
                    )
                    if delay > 0:
                        time.sleep(delay)
                    continue
                return resp
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt >= len(_RSS_RETRY_DELAYS):
                    raise
                delay = _RSS_RETRY_DELAYS[attempt]
                logger.warning(
                    "RSS 请求网络异常 (%s)，将在 %.1fs 后重试 (%s/%s)",
                    exc,
                    delay,
                    attempt + 1,
                    len(_RSS_RETRY_DELAYS),
                )
                if delay > 0:
                    time.sleep(delay)
    raise RuntimeError("RSS 请求重试耗尽")


def upsert_posts_and_analyze(
    conn: Connection,
    posts: list[dict[str, Any]],
    is_demo: int = 0,
    allow_llm: bool = True,
    force_recompute: bool = False,
    preparsed_records: dict[str, dict[str, Any] | None] | None = None,
    existing_rows: dict[str, dict[str, str]] | None = None,
    allow_in_tx_llm: bool = True,
    clear_cache: bool = True,
    fetch_started_at: str | None = None,
) -> dict[str, int]:
    """
    将标准化帖子列表按 post_id 幂等入库（兼容 PostgreSQL / SQLite）：
    - 完整比对 (title, description, creator, category, link, pub_date)；
    - 区分「需重解析」与「仅元数据更正（creator/link 变更，跳过解析与 LLM）」；
    - 写事务内通过 allow_in_tx_llm=False 严禁回退调用外部 LLM；
    - 支持 clear_cache=False 由外层在写事务提交完成后清理缓存。
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    effective_db_path = db_path_from_conn(conn)
    normalized_posts = _dedupe_posts_by_id(posts)
    post_ids = [_strip_nul(item["post_id"])[:120] for item in normalized_posts]

    with db_write_lock(conn, analytics_lock_id(is_demo)):
        known = (
            dict(existing_rows)
            if existing_rows is not None
            else _fetch_existing_post_rows(conn, post_ids)
        )

        added = 0
        updated = 0
        metadata_updated = 0
        skipped_unchanged = 0
        parsed_trades = 0

        for item in normalized_posts:
            norm = _normalize_post_fields(item, now_iso)
            post_id = norm["post_id"]
            prev = known.get(post_id)

            if prev is not None:
                # 防止较旧抓取晚提交覆盖较新同步写入的帖子
                if fetch_started_at and prev["fetched_at"] and prev["fetched_at"] > fetch_started_at:
                    skipped_unchanged += 1
                    continue
                if _full_sig(prev) == _full_sig(norm):
                    skipped_unchanged += 1
                    continue

            needs_reparse = prev is None or _parse_sig(prev) != _parse_sig(norm)
            if prev is None:
                added += 1
            else:
                updated += 1
                if not needs_reparse:
                    metadata_updated += 1

            raw_stmt = dialect_insert(conn, raw_posts).values(
                post_id=post_id,
                title=norm["title"],
                description=norm["description"],
                category=norm["category"],
                creator=norm["creator"],
                link=norm["link"],
                pub_date=norm["pub_date"],
                fetched_at=norm["fetched_at"],
                is_demo=is_demo,
            )
            raw_stmt = raw_stmt.on_conflict_do_update(
                index_elements=["post_id"],
                set_={
                    "title": raw_stmt.excluded.title,
                    "description": raw_stmt.excluded.description,
                    "category": raw_stmt.excluded.category,
                    "creator": raw_stmt.excluded.creator,
                    "link": raw_stmt.excluded.link,
                    "pub_date": raw_stmt.excluded.pub_date,
                    "fetched_at": raw_stmt.excluded.fetched_at,
                },
            )
            conn.execute(raw_stmt)

            if needs_reparse:
                if preparsed_records is not None and post_id in preparsed_records:
                    record = preparsed_records[post_id]
                else:
                    # 当来自 sync_rss_once（allow_in_tx_llm=False）时，写事务内严禁回退发起 LLM 请求
                    effective_llm = allow_llm and allow_in_tx_llm
                    with active_db_path(effective_db_path):
                        record = parse_trade_post({**norm, "is_demo": is_demo}, allow_llm=effective_llm)

                if record is not None:
                    parsed_trades += 1
                    _upsert_trade_record(conn, record)
                elif prev is not None:
                    conn.execute(delete(trade_records).where(trade_records.c.post_id == post_id))
            else:
                # 仅元数据（creator / link）变化：无需重解析，若 creator 变化同步更新 trade_records.creator
                if prev is not None and prev["creator"] != norm["creator"]:
                    conn.execute(
                        update(trade_records)
                        .where(trade_records.c.post_id == post_id)
                        .values(creator=norm["creator"])
                    )

            known[post_id] = norm

        if added > 0 or updated > 0 or force_recompute:
            analytics = recompute_analytics(conn, is_demo=is_demo)
            if clear_cache:
                api_cache.clear()
            recomputed = 1
        else:
            flip_cnt = int(
                conn.execute(
                    select(func.count()).select_from(flip_pairs).where(flip_pairs.c.is_demo == is_demo)
                ).scalar_one()
            )
            alert_cnt = int(
                conn.execute(
                    select(func.count()).select_from(alerts).where(alerts.c.is_demo == is_demo)
                ).scalar_one()
            )
            analytics = {"flip_pairs": flip_cnt, "alerts": alert_cnt}
            recomputed = 0

    return {
        "fetched": len(posts),
        "added": added,
        "updated": updated,
        "metadata_updated": metadata_updated,
        "skipped_unchanged": skipped_unchanged,
        "parsed_trades": parsed_trades,
        "flip_pairs": analytics["flip_pairs"],
        "alerts": analytics["alerts"],
        "recomputed": recomputed,
    }


def reparse_existing_posts(
    db_path: Path | None = None,
    is_demo: int = 0,
    allow_llm: bool = False,
    post_ids: list[str] | None = None,
    op_guard: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """
    规则/词典升级后对历史 raw_posts 执行事务外全量或定向重解析，再在写锁事务内复核原帖仍存在、
    is_demo 一致且解析字段未变化（以及可选 op_guard 租约仍归属当前执行者）后再写回 trade_records 与分析物化表。
    """
    engine = get_engine(db_path=db_path)
    conds = [raw_posts.c.is_demo == is_demo]
    if post_ids:
        conds.append(raw_posts.c.post_id.in_([str(pid) for pid in post_ids]))

    with engine.connect() as rconn:
        catalog_revision, catalog_snapshot = read_vendor_catalog_with_revision_from_conn(
            rconn, include_disabled=False
        )
        rows = rconn.execute(
            select(
                raw_posts.c.post_id,
                raw_posts.c.title,
                raw_posts.c.description,
                raw_posts.c.category,
                raw_posts.c.creator,
                raw_posts.c.link,
                raw_posts.c.pub_date,
                raw_posts.c.is_demo,
            ).where(and_(*conds))
        ).mappings().all()

    # 完全在 DB 事务外解析，固定同一份词典快照并记录每条原帖的快照签名供写锁内一致性复核
    now_iso = _now_iso()
    snapshots: dict[str, tuple[tuple[str, str, str, str], dict[str, Any] | None]] = {}
    with active_db_path(db_path), pinned_vendor_catalog(catalog_snapshot):
        for r in rows:
            item = dict(r)
            norm = _normalize_post_fields(item, now_iso)
            pid = norm["post_id"]
            snapshots[pid] = (_parse_sig(norm), parse_trade_post(item, allow_llm=allow_llm))

    parsed_trades = 0
    removed_trades = 0
    skipped_stale = 0
    applied = 0
    stale_catalog = False
    lease_lost = False

    with get_write_conn(
        db_path=db_path,
        lock_id=ADVISORY_LOCK_ADMIN,
        extra_lock_ids=(analytics_lock_id(is_demo),),
    ) as conn:
        if op_guard is not None and not is_op_owner(conn, op_guard[0], op_guard[1]):
            lease_lost = True
            skipped_stale = len(snapshots)
            flip_cnt = int(
                conn.execute(
                    select(func.count()).select_from(flip_pairs).where(flip_pairs.c.is_demo == is_demo)
                ).scalar_one()
            )
            alert_cnt = int(
                conn.execute(
                    select(func.count()).select_from(alerts).where(alerts.c.is_demo == is_demo)
                ).scalar_one()
            )
            analytics = {"flip_pairs": flip_cnt, "alerts": alert_cnt, "traders": 0}
        else:
            current_revision = get_vendor_catalog_revision_from_conn(conn)
            if current_revision != catalog_revision:
                # 锁外解析期间厂家词典已变更，放弃本次陈旧快照写回
                stale_catalog = True
                skipped_stale = len(snapshots)
                flip_cnt = int(
                    conn.execute(
                        select(func.count()).select_from(flip_pairs).where(flip_pairs.c.is_demo == is_demo)
                    ).scalar_one()
                )
                alert_cnt = int(
                    conn.execute(
                        select(func.count()).select_from(alerts).where(alerts.c.is_demo == is_demo)
                    ).scalar_one()
                )
                analytics = {"flip_pairs": flip_cnt, "alerts": alert_cnt, "traders": 0}
            else:
                target_ids = list(snapshots.keys())
                current_rows: dict[str, dict[str, Any]] = {}
                for i in range(0, len(target_ids), 500):
                    chunk = target_ids[i : i + 500]
                    cur = conn.execute(
                        select(
                            raw_posts.c.post_id,
                            raw_posts.c.title,
                            raw_posts.c.description,
                            raw_posts.c.category,
                            raw_posts.c.creator,
                            raw_posts.c.link,
                            raw_posts.c.pub_date,
                            raw_posts.c.is_demo,
                        ).where(and_(raw_posts.c.post_id.in_(chunk), raw_posts.c.is_demo == is_demo))
                    ).mappings().all()
                    for cr in cur:
                        current_rows[str(cr["post_id"])] = dict(cr)

                for pid, (snap_sig, rec) in snapshots.items():
                    cur_row = current_rows.get(pid)
                    if cur_row is None:
                        # 锁外解析期间原帖已被删除（如并发 clear_demo_data），严禁写回过期快照
                        skipped_stale += 1
                        continue
                    cur_norm = _normalize_post_fields(cur_row, now_iso)
                    if _parse_sig(cur_norm) != snap_sig:
                        # 锁外解析期间原帖内容已变更，跳过过期快照
                        skipped_stale += 1
                        continue

                    applied += 1
                    if rec is not None:
                        parsed_trades += 1
                        # 若仅 creator 在锁外期间被同步更新，保留最新 creator
                        rec_to_write = {**rec, "creator": cur_norm["creator"]}
                        _upsert_trade_record(conn, rec_to_write)
                    else:
                        res = conn.execute(delete(trade_records).where(trade_records.c.post_id == pid))
                        removed_trades += int(res.rowcount or 0)

                if applied > 0:
                    analytics = recompute_analytics(conn, is_demo=is_demo)
                else:
                    flip_cnt = int(
                        conn.execute(
                            select(func.count()).select_from(flip_pairs).where(flip_pairs.c.is_demo == is_demo)
                        ).scalar_one()
                    )
                    alert_cnt = int(
                        conn.execute(
                            select(func.count()).select_from(alerts).where(alerts.c.is_demo == is_demo)
                        ).scalar_one()
                    )
                    analytics = {"flip_pairs": flip_cnt, "alerts": alert_cnt, "traders": 0}

    # 在写事务提交完成后清理缓存
    if applied > 0 and not stale_catalog and not lease_lost:
        api_cache.clear()
    return {
        "parser_version": PARSER_VERSION,
        "total": len(rows),
        "applied": applied,
        "updated_trades": parsed_trades,
        "skipped_stale": skipped_stale,
        "stale_catalog": stale_catalog,
        "lease_lost": lease_lost,
        "catalog_revision": catalog_revision,
        "parsed_trades": parsed_trades,
        "removed_trades": removed_trades,
        **analytics,
    }


def sync_rss_once(
    db_path: Path | None = None,
    rss_url: str | None = None,
    force_recompute: bool = False,
    op_guard: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """
    通过 NodeSeek 官方公开 RSS 抓取全站最新帖子并幂等入库：
    - 携带 ETag / If-Modified-Since 条件请求头，304 跳过解析（若 force_recompute=True 仍执行重算）；
    - 先只读查询已存在帖子完整字段，完全在 DB 写事务外执行增量解析（含 LLM HTTP 请求）；
    - 写库使用带写域锁的事务上下文（SQLite RLock+BEGIN IMMEDIATE 持锁至 commit 后 / PG advisory lock）；
    - 支持可选 op_guard=(op_name, op_id)，在写事务提交前校验租约归属，失联被接管后直接放弃写回；
    - 通过 http_fetch_state.updated_at 维持单调成功水位线，晚到的旧抓取绝不覆写数据/ETag 或倒退 sync_meta；
    - 仅在写事务提交完成后清理 api_cache；
    - 异常分支写 sync_meta 时独立兜底且遵循水位保护，绝不二次抛异常杀死调度器。
    """
    target_url = rss_url or get_rss_url()
    fetch_started_at = _now_iso()
    headers = {
        "User-Agent": "NodeSeek-Radar-MVP/0.2 (+https://rss.nodeseek.com/)",
        "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    }

    def _open_sync_write_conn():
        if op_guard is not None:
            return get_write_conn(
                db_path=db_path,
                lock_id=ADVISORY_LOCK_ADMIN,
                extra_lock_ids=(analytics_lock_id(0),),
            )
        return get_write_conn(db_path=db_path, lock_id=analytics_lock_id(0))

    try:
        # 1. 短只读查询条件请求基线（etag, last_modified, updated_at）
        engine = get_engine(db_path=db_path)
        prev_etag: str | None = None
        prev_last_modified: str | None = None
        prev_updated_at: str | None = None
        try:
            with engine.connect() as rconn:
                prev_etag, prev_last_modified, prev_updated_at = _get_fetch_state_tuple(rconn, target_url)
        except Exception:
            logger.debug("读取 http_fetch_state 失败，回退无条件拉取", exc_info=True)

        prev_baseline = (prev_etag, prev_last_modified, prev_updated_at)
        if prev_etag:
            headers["If-None-Match"] = prev_etag
        if prev_last_modified:
            headers["If-Modified-Since"] = prev_last_modified

        # 2. HTTP 拉取 RSS（带瞬时错误/5xx 轻重试）
        resp = _fetch_rss_response(target_url, headers)

        if resp.status_code == 304:
            etag_304 = resp.headers.get("ETag") or prev_etag
            lm_304 = resp.headers.get("Last-Modified") or prev_last_modified
            stale_skipped = False
            lease_lost = False
            with _open_sync_write_conn() as conn:
                if op_guard is not None and not is_op_owner(conn, op_guard[0], op_guard[1]):
                    lease_lost = True
                    stale_skipped = True
                    flip_cnt = int(
                        conn.execute(
                            select(func.count()).select_from(flip_pairs).where(flip_pairs.c.is_demo == 0)
                        ).scalar_one()
                    )
                    alert_cnt = int(
                        conn.execute(
                            select(func.count()).select_from(alerts).where(alerts.c.is_demo == 0)
                        ).scalar_one()
                    )
                    recomputed = 0
                else:
                    current_baseline = _get_fetch_state_tuple(conn, target_url)
                    if (
                        current_baseline != prev_baseline
                        or _is_stale_against_watermarks(conn, target_url, fetch_started_at, include_sync_meta=False)
                    ):
                        stale_skipped = True
                        flip_cnt = int(
                            conn.execute(
                                select(func.count()).select_from(flip_pairs).where(flip_pairs.c.is_demo == 0)
                            ).scalar_one()
                        )
                        alert_cnt = int(
                            conn.execute(
                                select(func.count()).select_from(alerts).where(alerts.c.is_demo == 0)
                            ).scalar_one()
                        )
                        recomputed = 0
                    else:
                        _update_http_fetch_state(conn, target_url, etag_304, lm_304, fetch_started_at)
                        if force_recompute:
                            analytics = recompute_analytics(conn, is_demo=0)
                            flip_cnt = analytics["flip_pairs"]
                            alert_cnt = analytics["alerts"]
                            recomputed = 1
                        else:
                            flip_cnt = int(
                                conn.execute(
                                    select(func.count()).select_from(flip_pairs).where(flip_pairs.c.is_demo == 0)
                                ).scalar_one()
                            )
                            alert_cnt = int(
                                conn.execute(
                                    select(func.count()).select_from(alerts).where(alerts.c.is_demo == 0)
                                ).scalar_one()
                            )
                            recomputed = 0

                        _update_sync_meta_if_newer(
                            conn,
                            target_url,
                            fetch_started_at,
                            {
                                "last_sync_at": fetch_started_at,
                                "status": "ok",
                                "last_added": 0,
                                "error_message": "",
                            },
                        )

            if recomputed and not lease_lost:
                api_cache.clear()
            return {
                "status": "ok",
                "not_modified": True,
                "stale_skipped": stale_skipped,
                "lease_lost": lease_lost,
                "last_sync_at": fetch_started_at,
                "fetched": 0,
                "added": 0,
                "updated": 0,
                "metadata_updated": 0,
                "skipped_unchanged": 0,
                "parsed_trades": 0,
                "flip_pairs": flip_cnt,
                "alerts": alert_cnt,
                "recomputed": recomputed,
            }

        resp.raise_for_status()
        feed = feedparser.parse(resp.text)
        if not _is_valid_rss_feed(feed):
            raise ValueError("RSS 响应内容无效或解析失败（非有效 RSS/Atom/RDF 格式）")

        entries = feed.get("entries", [])
        posts: list[dict[str, Any]] = []
        for entry in entries:
            post_id = _extract_post_id(entry)
            posts.append(
                {
                    "post_id": post_id,
                    "title": _strip_nul(entry.get("title") or "").strip(),
                    "description": _strip_nul(entry.get("summary") or entry.get("description") or "").strip(),
                    "category": _extract_category(entry),
                    "creator": _extract_creator(entry),
                    "link": _strip_nul(entry.get("link") or f"https://www.nodeseek.com/post-{post_id}-1"),
                    "pub_date": _parse_entry_pub_date(entry),
                    "fetched_at": fetch_started_at,
                }
            )

        # 3. 事务外只读查询已存在帖子，仅对新增或解析相关字段变更的帖子在事务外执行解析（含 LLM）
        deduped_posts = _dedupe_posts_by_id(posts)
        post_ids = [str(item["post_id"]) for item in deduped_posts]
        with engine.connect() as rconn:
            existing_rows = _fetch_existing_post_rows(rconn, post_ids)

        preparsed_records: dict[str, dict[str, Any] | None] = {}
        with active_db_path(db_path):
            for item in deduped_posts:
                norm = _normalize_post_fields(item, fetch_started_at)
                pid = norm["post_id"]
                prev = existing_rows.get(pid)
                if prev is not None and _parse_sig(prev) == _parse_sig(norm):
                    continue
                preparsed_records[pid] = parse_trade_post({**norm, "is_demo": 0}, allow_llm=True)

        # 200 响应仅信任本次响应头（无 ETag/Last-Modified 时置 None 但保留水位记录行）
        etag_200 = resp.headers.get("ETag")
        lm_200 = resp.headers.get("Last-Modified")

        # 4. 带写域锁短写事务入库 + 租约校验 + 单调水位校验 + 条件重算 + 保存 ETag/sync_meta
        stale_skipped = False
        lease_lost = False
        with _open_sync_write_conn() as conn:
            if op_guard is not None and not is_op_owner(conn, op_guard[0], op_guard[1]):
                lease_lost = True
                stale_skipped = True
                flip_cnt = int(
                    conn.execute(
                        select(func.count()).select_from(flip_pairs).where(flip_pairs.c.is_demo == 0)
                    ).scalar_one()
                )
                alert_cnt = int(
                    conn.execute(
                        select(func.count()).select_from(alerts).where(alerts.c.is_demo == 0)
                    ).scalar_one()
                )
                stats = {
                    "fetched": len(posts),
                    "added": 0,
                    "updated": 0,
                    "metadata_updated": 0,
                    "skipped_unchanged": len(posts),
                    "parsed_trades": 0,
                    "flip_pairs": flip_cnt,
                    "alerts": alert_cnt,
                    "recomputed": 0,
                }
            elif _is_stale_against_watermarks(conn, target_url, fetch_started_at, include_sync_meta=False):
                stale_skipped = True
                flip_cnt = int(
                    conn.execute(
                        select(func.count()).select_from(flip_pairs).where(flip_pairs.c.is_demo == 0)
                    ).scalar_one()
                )
                alert_cnt = int(
                    conn.execute(
                        select(func.count()).select_from(alerts).where(alerts.c.is_demo == 0)
                    ).scalar_one()
                )
                stats = {
                    "fetched": len(posts),
                    "added": 0,
                    "updated": 0,
                    "metadata_updated": 0,
                    "skipped_unchanged": len(posts),
                    "parsed_trades": 0,
                    "flip_pairs": flip_cnt,
                    "alerts": alert_cnt,
                    "recomputed": 0,
                }
            else:
                stats = upsert_posts_and_analyze(
                    conn,
                    posts,
                    is_demo=0,
                    allow_llm=True,
                    force_recompute=force_recompute,
                    preparsed_records=preparsed_records,
                    existing_rows=None,
                    allow_in_tx_llm=False,
                    clear_cache=False,
                    fetch_started_at=fetch_started_at,
                )
                _update_http_fetch_state(
                    conn,
                    target_url,
                    etag_200,
                    lm_200,
                    fetch_started_at,
                )
                _update_sync_meta_if_newer(
                    conn,
                    target_url,
                    fetch_started_at,
                    {
                        "last_sync_at": fetch_started_at,
                        "status": "ok",
                        "last_added": stats["added"],
                        "last_total": stats["fetched"],
                        "error_message": "",
                    },
                )

        # 在写事务提交完成后清理缓存，防止并发读写入旧快照
        if stats.get("recomputed") and not lease_lost:
            api_cache.clear()

        return {
            "status": "ok",
            "not_modified": False,
            "stale_skipped": stale_skipped,
            "lease_lost": lease_lost,
            "last_sync_at": fetch_started_at,
            **stats,
        }
    except Exception as exc:
        logger.warning("RSS 同步失败: %s", exc)
        try:
            with _open_sync_write_conn() as conn:
                if op_guard is None or is_op_owner(conn, op_guard[0], op_guard[1]):
                    _update_sync_meta_if_newer(
                        conn,
                        target_url,
                        fetch_started_at,
                        {
                            "last_sync_at": fetch_started_at,
                            "status": "error",
                            "error_message": str(exc)[:300],
                        },
                    )
        except Exception:
            logger.exception("写入 sync_meta 同步失败状态时发生二次异常")
        return {
            "status": "error",
            "last_sync_at": fetch_started_at,
            "fetched": 0,
            "added": 0,
            "updated": 0,
            "metadata_updated": 0,
            "parsed_trades": 0,
            "error": str(exc),
        }
