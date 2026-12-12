from __future__ import annotations

import inspect
import io
import json
import logging
import math
import re
import threading
import time
import zlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

import feedparser
import httpx
from sqlalchemy import and_, case, delete, desc, func, or_, select, update
from sqlalchemy.engine import Connection

from app.admin_store import (
    AdminNotFoundError,
    AdminValidationError,
    DEFAULT_RSS_URL,
    RUNTIME_RSS_URL_MAX_LEN,
    active_db_path,
    bump_trade_records_revision_in_conn,
    get_catalog_from_conn,
    get_effective_ai_config,
    get_effective_rss_url,
    get_vendor_catalog_revision_from_conn,
    is_env_configured_rss_url,
    is_op_owner,
    is_scheduler_lease_held,
    is_scheduler_lease_held_on_conn,
    normalize_rss_url_for_match,
    pinned_vendor_catalog,
    read_vendor_catalog_with_revision_from_conn,
    resolve_and_verify_rss_host,
    validate_rss_url,
)
from app.analyzer import _escape_like, _is_within_window, classify_trade_sku, recompute_analytics
from app.cache import api_cache
from app.config import get_notify_allow_private_urls, get_rss_use_system_proxy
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
    mode_condition,
    raw_posts,
    sync_meta,
    app_settings,
    sync_outcomes,
    trade_records,
)
from app.parser import (
    PARSER_VERSION,
    _detect_trade_status,
    _try_parse_iso_datetime,
    llm_round_budget,
    parse_trade_post,
    strip_html,
)

VALID_REPARSE_SCOPES = ("all", "unknown", "general", "low_confidence", "missing_price")
VALID_MANUAL_ASSOCIATION_ACTIONS = ("keep", "rebind", "unlink", "mark_non_vps")
VALID_MANUAL_PRICE_MODES = ("premium", "residual_plus", "total", "unknown")
VALID_MANUAL_DIRECTIONS = ("sell", "buy", "unknown")
VALID_MANUAL_TRADE_STATUSES = ("active", "closed")
MAX_MANUAL_NOTE_LEN = 300
MAX_MANUAL_PRICE_ABS = 1_000_000.0

logger = logging.getLogger(__name__)

POST_ID_RE = re.compile(r"/post-(\d+)(?:-\d+)?")
# 瞬时网络超时或 5xx 响应的重试退避间隔（最多重试 2 次）
_RSS_RETRY_DELAYS: tuple[float, ...] = (0.5, 1.0)
_RSS_MAX_REDIRECTS = 3
_RSS_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
RSS_FETCH_TOTAL_TIMEOUT_SECONDS = 30.0
RSS_FETCH_STEP_TIMEOUT_SECONDS = 20.0
RSS_MAX_RESPONSE_BYTES = 5 * 1024 * 1024
RSS_MAX_PINNED_IP_ATTEMPTS = 2
_RSS_IO_SEMAPHORE = threading.BoundedSemaphore(8)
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


def _parse_strict_date_text(raw: str) -> str:
    """严格解析 RFC 2822 或 ISO-8601 日期字符串（校验合法年月日），失败返回空串。"""
    cleaned = raw.strip()
    if not cleaned:
        return ""
    try:
        dt = parsedate_to_datetime(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        pass
    try:
        iso_str = cleaned[:-1] + "+00:00" if cleaned.endswith(("Z", "z")) else cleaned
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        return ""


def _parse_entry_pub_date(entry: dict[str, Any]) -> str:
    """
    解析 RSS 条目发布时间并规范化为 UTC ISO 字符串：
    - 若 RSS 原始日期文本字段（published / updated / pubDate）存在非空值，则只对其执行严格
      RFC 2822 / ISO-8601 解析；一旦严格解析失败直接返回 ""，严禁回退使用 feedparser 宽松
      进位生成的 published_parsed / updated_parsed（例如 2026-02-30 -> 2026-03-02）；
    - 仅当所有文本字段均缺失为空时，才检查 *_parsed 元组并做严格 datetime(...) 校验；
    - 缺失或格式非法时一律返回空串 ""（绝不伪造当前采集时间污染行情滑动基准锚点）。
    """
    raw_text = ""
    for key in ("published", "updated", "pubDate"):
        val = entry.get(key)
        if val is not None and str(val).strip():
            raw_text = str(val).strip()
            break
    if raw_text:
        return _parse_strict_date_text(raw_text)

    parsed_tuple = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed_tuple:
        try:
            dt = datetime(*parsed_tuple[:6], tzinfo=timezone.utc)
            return dt.isoformat()
        except Exception:
            pass
    return ""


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
        "pub_date": _strip_nul(item.get("pub_date") or "")[:64],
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
    # 与水位更新同事务，过期轮次和回滚轮次不计入成功率，304 视为成功。
    if values.get("status") in {"ok", "error"}:
        history = sync_outcomes(conn)[-29:] + [values["status"] == "ok"]
        payload = {"value_json": json.dumps(history), "updated_at": fetch_started_at}
        stmt = dialect_insert(conn, app_settings).values(key="rss_recent_outcomes", **payload)
        conn.execute(stmt.on_conflict_do_update(index_elements=["key"], set_=payload))
    return True


def _quote_changes(conn: Connection, record: dict[str, Any], observed_at: str) -> dict[str, Any]:
    """仅采集到的同款同口径卖家改价写入时间线，避免剩余价值自然衰减造成误报。"""
    old = conn.execute(select(trade_records).where(
        trade_records.c.post_id == record["post_id"], trade_records.c.is_demo == record.get("is_demo", 0),
    )).mappings().first()
    mode = record.get("price_mode")
    if not old or any(old[k] != record.get(k) for k in ("sku_key", "creator", "direction", "price_mode", "asset_type")):
        return {"quote_history_json": None}
    if (mode not in ("total", "premium", "residual_plus") or record.get("direction") != "sell"
            or old["trade_status"] != "active" or record.get("trade_status", "active") != "active"):
        return {}
    field = "ask_price_cny" if mode == "total" else "net_premium_cny"
    before, after = old[field], record.get(field)
    if before is None or after is None:
        return {}
    if before == after:
        return {"previous_quote_cny": old["previous_quote_cny"]}
    history = json.loads(old["quote_history_json"] or "[]")
    history.append({"at": observed_at, "before": before, "after": after})
    return {"previous_quote_cny": before if before > after else None,
            "quote_history_json": json.dumps(history, separators=(",", ":"))}


def _upsert_trade_record(conn: Connection, record: dict[str, Any]) -> None:
    # 兼容 trade_records.region NOT NULL 列约束与 trade_status 合法枚举规范化
    raw_status = str(record.get("trade_status") or "active").strip().lower()
    norm_status = raw_status if raw_status in {"active", "closed"} else "active"
    db_record = {**record, "region": record.get("region") or "", "trade_status": norm_status}
    tr_stmt = dialect_insert(conn, trade_records).values(**db_record)
    # 重解析没有卖家改价事件。同款且实际报价未变时，保留最近一次降价标记。
    current, incoming = trade_records.c, tr_stmt.excluded
    same_offer = and_(current.sku_key == incoming.sku_key, current.creator == incoming.creator,
                      current.price_mode == incoming.price_mode, current.direction == incoming.direction,
                      current.asset_type == incoming.asset_type)
    unchanged = case((incoming.price_mode == "total", current.ask_price_cny == incoming.ask_price_cny),
                     else_=current.net_premium_cny == incoming.net_premium_cny)
    tr_stmt = tr_stmt.on_conflict_do_update(
        index_elements=["post_id"],
        set_={
            "creator": tr_stmt.excluded.creator,
            "direction": tr_stmt.excluded.direction,
            "trade_status": tr_stmt.excluded.trade_status,
            "asset_type": tr_stmt.excluded.asset_type,
            "vendor": tr_stmt.excluded.vendor,
            "sku_key": tr_stmt.excluded.sku_key,
            "sku_label": tr_stmt.excluded.sku_label,
            "region": tr_stmt.excluded.region,
            "price_mode": tr_stmt.excluded.price_mode,
            "quote_history_json": incoming.quote_history_json if "quote_history_json" in record
            else case((same_offer, current.quote_history_json)),
            "previous_quote_cny": incoming.previous_quote_cny if "previous_quote_cny" in record
            else case((and_(same_offer, unchanged), current.previous_quote_cny)),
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


@dataclass
class _BoundedRssResponse:
    """流式有界读取后的轻量 RSS 响应对象（兼容 status_code / headers / content / text / raise_for_status）。"""

    status_code: int
    headers: httpx.Headers
    content: bytes
    request: httpx.Request | None = None

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            req = self.request or httpx.Request("GET", "https://rss.invalid/")
            resp = httpx.Response(self.status_code, headers=self.headers, content=self.content, request=req)
            resp.raise_for_status()


def _format_rss_host_header(hostname: str, explicit_port: int | None) -> str:
    host_fmt = f"[{hostname}]" if ":" in hostname else hostname
    if explicit_port is None:
        return host_fmt
    return f"{host_fmt}:{explicit_port}"


def _encode_rss_sni_hostname(hostname: str) -> str:
    try:
        return hostname.encode("idna").decode("ascii")
    except UnicodeError:
        return hostname


def _run_rss_with_deadline(
    fn: Callable[[threading.Event], Any],
    *,
    deadline: float,
    timeout_message: str,
    on_timeout: Callable[[], None] | None = None,
) -> Any:
    """
    在有界守护线程中执行可能阻塞的 RSS DNS 解析或 HTTP 流读步骤：
    - 受共享硬 deadline 约束；
    - 一旦总截止到达，立即设置 aborted、执行 on_timeout 强制关闭底层响应/客户端连接，
      并准时抛出 httpx.ReadTimeout，绝不无限阻塞等待。
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise httpx.ReadTimeout(timeout_message)

    if not _RSS_IO_SEMAPHORE.acquire(timeout=remaining):
        raise httpx.ReadTimeout(timeout_message)

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        _RSS_IO_SEMAPHORE.release()
        raise httpx.ReadTimeout(timeout_message)

    done = threading.Event()
    aborted = threading.Event()
    result_box: list[Any] = []
    exc_box: list[BaseException] = []

    def _worker() -> None:
        try:
            result_box.append(fn(aborted))
        except BaseException as exc:  # noqa: BLE001
            exc_box.append(exc)
        finally:
            done.set()
            _RSS_IO_SEMAPHORE.release()

    th = threading.Thread(target=_worker, name="rss-io-guard", daemon=True)
    th.start()

    finished = done.wait(timeout=max(0.0, deadline - time.monotonic()))
    if not finished:
        aborted.set()
        if on_timeout is not None:
            try:
                on_timeout()
            except Exception:
                pass
        raise httpx.ReadTimeout(timeout_message)

    if exc_box:
        raise exc_box[0]
    return result_box[0] if result_box else None


def _validate_and_verify_rss_target(
    raw_url: str,
    *,
    deadline: float | None = None,
    resolve_dns: bool = True,
    allow_env_fixed_private: bool = True,
    allow_private: bool | None = None,
) -> tuple[str, str, str, int | None, str, str, list[str]]:
    """
    对 RSS 出站目标执行 SSRF 校验与可选 DNS 解析复验，返回：
    (normalized_url, scheme, hostname, explicit_port, path_part, query_part, verified_ips)
    - 始终执行 validate_rss_url（先硬拒绝云元数据/链路本地/未指定段，再拦截非法 scheme、嵌入凭据与受限私网）；
    - 当 allow_env_fixed_private=True 且精确命中环境变量 NODESEEK_RSS_URL（仅首跳 hop==0）时，
      仅对该固定地址放行私网反代段；
    - 当 resolve_dns=True（严格直连模式）时，执行受硬总截止约束的 DNS 解析校验并返回 verified_ips；
    - 当 resolve_dns=False（仅非固定私网首跳的本地系统代理转发模式）时，跳过本地 DNS 校验。
    """
    cleaned = (raw_url or "").strip()
    if not cleaned:
        raise AdminValidationError("rss_url 不能为空")
    eff_allow_private = get_notify_allow_private_urls() if allow_private is None else bool(allow_private)
    env_fixed_matched = bool(allow_env_fixed_private) and is_env_configured_rss_url(cleaned)
    normalized_url = validate_rss_url(
        cleaned,
        allow_private=eff_allow_private,
        allow_env_fixed_private=env_fixed_matched,
        field_name="rss_url",
        max_len=RUNTIME_RSS_URL_MAX_LEN,
    )
    parsed = urlsplit(normalized_url)
    scheme = (parsed.scheme or "").lower()
    hostname = (parsed.hostname or "").strip()
    explicit_port = parsed.port
    effective_port = explicit_port if explicit_port is not None else (443 if scheme == "https" else 80)
    if not resolve_dns:
        verified_ips: list[str] = []
    elif deadline is not None:
        verified_ips = _run_rss_with_deadline(
            lambda _aborted: resolve_and_verify_rss_host(
                hostname,
                effective_port,
                allow_private=eff_allow_private,
                allow_env_fixed_private=env_fixed_matched,
            ),
            deadline=deadline,
            timeout_message="RSS DNS 解析超过总耗时上限",
        )
    else:
        verified_ips = resolve_and_verify_rss_host(
            hostname,
            effective_port,
            allow_private=eff_allow_private,
            allow_env_fixed_private=env_fixed_matched,
        )
    path_part = parsed.path or "/"
    query_part = f"?{parsed.query}" if parsed.query else ""
    return (
        normalized_url,
        scheme,
        hostname,
        explicit_port,
        path_part,
        query_part,
        verified_ips,
    )


def _url_origin_tuple(url: str) -> tuple[str, str, int]:
    parsed = urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    return (scheme, host, port)


def _iter_raw_chunks(resp: httpx.Response):
    """兼容真实流式响应（resp.iter_raw）与 MockTransport 预载内存响应（_content）。"""
    if resp.is_stream_consumed and hasattr(resp, "_content"):
        raw = getattr(resp, "_content", b"")
        if raw:
            yield raw
        return
    yield from resp.iter_raw()


def _parse_content_encodings(raw_header: str | None) -> list[str]:
    return [tok.strip().lower() for tok in (raw_header or "").split(",") if tok.strip()]


def _read_bounded_rss_body(
    resp: httpx.Response,
    *,
    max_bytes: int,
    deadline: float,
    aborted: threading.Event | None = None,
) -> bytes:
    """
    流式读取最终 RSS 响应体，严格执行：
    - 编码白名单：仅允许无编码 / identity / 单一 gzip / x-gzip / deflate，
      拒绝多重组合编码（如 gzip, gzip）与未知编码（如 br / zstd），绝不回退调用 resp.iter_bytes()；
    - 全链路剩余总耗时预算（deadline）与外部 aborted 信号；
    - 原始传输字节数 <= max_bytes（含 Content-Length 预检与分块累计）；
    - 解压后字节数 <= max_bytes（对单一 gzip/deflate 执行有界单步解压，免疫压缩炸弹）。
    """
    if (aborted is not None and aborted.is_set()) or time.monotonic() > deadline:
        raise httpx.ReadTimeout("RSS 请求超过总耗时上限", request=resp.request)

    raw_encoding_header = (resp.headers.get("content-encoding") or "").strip()
    encodings = _parse_content_encodings(raw_encoding_header)
    if encodings and encodings not in (["identity"], ["gzip"], ["x-gzip"], ["deflate"]):
        raise ValueError(f"不支持的 RSS 响应编码: {raw_encoding_header}")

    cl_raw = (resp.headers.get("content-length") or "").strip()
    if cl_raw:
        try:
            if int(cl_raw) > max_bytes:
                raise ValueError(f"RSS 响应体超过大小限制 ({max_bytes} 字节)")
        except ValueError as exc:
            if "超过大小限制" in str(exc):
                raise

    if not encodings or encodings == ["identity"]:
        raw_chunks: list[bytes] = []
        raw_total = 0
        for chunk in _iter_raw_chunks(resp):
            if (aborted is not None and aborted.is_set()) or time.monotonic() > deadline:
                raise httpx.ReadTimeout("RSS 响应读取超过总耗时上限", request=resp.request)
            if not chunk:
                continue
            raw_total += len(chunk)
            if raw_total > max_bytes:
                raise ValueError(f"RSS 响应体超过大小限制 ({max_bytes} 字节)")
            raw_chunks.append(chunk)
        return b"".join(raw_chunks)

    encoding = encodings[0]
    wbits = 16 + zlib.MAX_WBITS if encoding in {"gzip", "x-gzip"} else zlib.MAX_WBITS
    decompressor = zlib.decompressobj(wbits)
    raw_total = 0
    decoded_total = 0
    out_chunks: list[bytes] = []
    raw_deflate_fallback = encoding == "deflate"

    for chunk in _iter_raw_chunks(resp):
        if (aborted is not None and aborted.is_set()) or time.monotonic() > deadline:
            raise httpx.ReadTimeout("RSS 响应读取超过总耗时上限", request=resp.request)
        if not chunk:
            continue
        raw_total += len(chunk)
        if raw_total > max_bytes:
            raise ValueError(f"RSS 响应体原始大小超过限制 ({max_bytes} 字节)")
        remaining = max_bytes - decoded_total
        try:
            piece = decompressor.decompress(chunk, remaining + 1)
        except zlib.error:
            if raw_deflate_fallback and decoded_total == 0:
                # 兼容部分服务器返回裸 deflate 流（无 zlib 头）
                decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
                raw_deflate_fallback = False
                piece = decompressor.decompress(chunk, remaining + 1)
            else:
                raise
        raw_deflate_fallback = False
        decoded_total += len(piece)
        if decoded_total > max_bytes or decompressor.unconsumed_tail:
            raise ValueError(f"RSS 响应体解压后超过大小限制 ({max_bytes} 字节)")
        if piece:
            out_chunks.append(piece)

    if (aborted is not None and aborted.is_set()) or time.monotonic() > deadline:
        raise httpx.ReadTimeout("RSS 响应读取超过总耗时上限", request=resp.request)
    remaining = max_bytes - decoded_total
    tail = decompressor.flush(remaining + 1)
    decoded_total += len(tail)
    if decoded_total > max_bytes:
        raise ValueError(f"RSS 响应体解压后超过大小限制 ({max_bytes} 字节)")
    if tail:
        out_chunks.append(tail)
    return b"".join(out_chunks)


def _fetch_rss_response(
    target_url: str,
    headers: dict[str, str],
) -> _BoundedRssResponse:
    """
    发起受控安全 RSS HTTP GET：
    - 每跳（含初始请求与最多 3 跳重定向）均执行 URL + 受硬总截止约束的 DNS SSRF 校验，
      直接向已验 IP 拨号，保留原始 Host 头与 HTTPS TLS sni_hostname（彻底消除 DNS 重绑定 TOCTOU）；
    - 显式设置 trust_env=False、follow_redirects=False、verify=True、Accept-Encoding: gzip, deflate，
      不跨请求复用 Cookie；
    - 全链路受硬总截止 RSS_FETCH_TOTAL_TIMEOUT_SECONDS 约束（覆盖 DNS、建连、读头、读流与重试退避），
      超时即刻中断并关闭底层响应/客户端连接；
    - 流式读取严格遵循编码白名单（绝不回退 iter_bytes），重定向、无 Location 的 3xx 与待重试 5xx 仅读响应头立即关闭流；
    - 对瞬时网络错误或 5xx 保留最多 2 次短退避重试。
    """
    max_attempts = 1 + len(_RSS_RETRY_DELAYS)
    deadline = time.monotonic() + float(RSS_FETCH_TOTAL_TIMEOUT_SECONDS)
    use_system_proxy = get_rss_use_system_proxy()
    default_rss_norm = normalize_rss_url_for_match(DEFAULT_RSS_URL)

    for attempt in range(max_attempts):
        if time.monotonic() > deadline:
            raise httpx.ReadTimeout("RSS 请求超过总耗时上限")
        try:
            current_url = target_url
            current_headers = dict(headers)
            if not any(k.lower() == "accept-encoding" for k in current_headers):
                current_headers["Accept-Encoding"] = "gzip, deflate"

            final_resp: _BoundedRssResponse | None = None
            should_retry_5xx = False
            retry_status_code = 0

            for hop in range(_RSS_MAX_REDIRECTS + 1):
                if time.monotonic() > deadline:
                    raise httpx.ReadTimeout("RSS 请求超过总耗时上限")

                is_initial_hop = hop == 0
                # 严格限定仅首跳（hop == 0）命中运维自定义固定 NODESEEK_RSS_URL 时允许单源私网例外；
                # 任何重定向跳（hop > 0）一律禁用固定私网例外与 NOTIFY_ALLOW_PRIVATE_URLS，强制走严格公网校验。
                hop_allow_env_fixed_private = (
                    is_initial_hop
                    and is_env_configured_rss_url(current_url)
                    and normalize_rss_url_for_match(current_url) != default_rss_norm
                )
                hop_allow_private = get_notify_allow_private_urls() if is_initial_hop else False
                # 首跳命中固定内网反代例外或处于重定向跳（hop > 0）时，强制禁用系统代理，走直连已验 IP + trust_env=False
                hop_use_proxy = bool(use_system_proxy and is_initial_hop and not hop_allow_env_fixed_private)

                (
                    normalized_url,
                    scheme,
                    hostname,
                    explicit_port,
                    path_part,
                    query_part,
                    verified_ips,
                ) = _validate_and_verify_rss_target(
                    current_url,
                    deadline=deadline,
                    resolve_dns=not hop_use_proxy,
                    allow_env_fixed_private=hop_allow_env_fixed_private,
                    allow_private=hop_allow_private,
                )
                current_url = normalized_url

                if hop_use_proxy:
                    proxy_headers = {k: v for k, v in current_headers.items() if k.lower() != "host"}
                    dial_targets: list[tuple[str, dict[str, str], dict[str, Any]]] = [
                        (current_url, proxy_headers, {})
                    ]
                    client_trust_env = True
                else:
                    port_part = f":{explicit_port}" if explicit_port is not None else ""
                    host_header = _format_rss_host_header(hostname, explicit_port)
                    req_headers: dict[str, str] = {"Host": host_header}
                    for k, v in current_headers.items():
                        if k.lower() != "host":
                            req_headers[k] = v

                    extensions: dict[str, Any] = {}
                    if scheme == "https":
                        extensions["sni_hostname"] = _encode_rss_sni_hostname(hostname)

                    dial_targets = []
                    for target_ip in verified_ips[:RSS_MAX_PINNED_IP_ATTEMPTS]:
                        ip_host = f"[{target_ip}]" if ":" in target_ip else target_ip
                        pinned_url = f"{scheme}://{ip_host}{port_part}{path_part}{query_part}"
                        dial_targets.append((pinned_url, req_headers, extensions))
                    client_trust_env = False

                hop_redirect_next: str | None = None
                last_connect_exc: Exception | None = None

                for idx, (dial_url, dial_headers, dial_extensions) in enumerate(dial_targets):
                    remaining_sec = deadline - time.monotonic()
                    if remaining_sec <= 0:
                        raise httpx.ReadTimeout("RSS 请求超过总耗时上限")
                    step_timeout = min(float(RSS_FETCH_STEP_TIMEOUT_SECONDS), remaining_sec)

                    active_client: list[httpx.Client] = []
                    active_resp: list[httpx.Response] = []
                    close_lock = threading.Lock()

                    def _cleanup_on_timeout() -> None:
                        with close_lock:
                            resp_ref = active_resp[0] if active_resp else None
                            client_ref = active_client[0] if active_client else None
                        if resp_ref is not None:
                            try:
                                resp_ref.close()
                            except Exception:
                                pass
                        if client_ref is not None:
                            try:
                                client_ref.close()
                            except Exception:
                                pass

                    def _do_ip_hop(
                        aborted: threading.Event,
                    ) -> tuple[str, Any]:
                        client = httpx.Client(
                            timeout=httpx.Timeout(
                                step_timeout,
                                connect=step_timeout,
                                read=step_timeout,
                                write=step_timeout,
                                pool=step_timeout,
                            ),
                            follow_redirects=False,
                            trust_env=client_trust_env,
                            verify=True,
                        )
                        with close_lock:
                            active_client.append(client)
                        try:
                            with client.stream(
                                "GET",
                                dial_url,
                                headers=dial_headers,
                                extensions=dial_extensions,
                            ) as resp:
                                with close_lock:
                                    active_resp.append(resp)
                                if aborted.is_set() or time.monotonic() > deadline:
                                    raise httpx.ReadTimeout(
                                        "RSS 响应超过总耗时上限", request=resp.request
                                    )

                                status_code = int(resp.status_code)
                                resp_headers = httpx.Headers(resp.headers)

                                # 1. 重定向：仅读响应头立即退出并关闭流，绝不消费响应体
                                if status_code in _RSS_REDIRECT_STATUSES:
                                    location = (resp_headers.get("location") or "").strip()
                                    if location:
                                        if hop >= _RSS_MAX_REDIRECTS:
                                            raise RuntimeError(
                                                f"RSS 重定向次数超过上限 ({_RSS_MAX_REDIRECTS})"
                                            )
                                        return ("redirect", urljoin(current_url, location))
                                    # 无 Location 的 3xx：拒绝进入解析，仅读头立即关闭流
                                    return (
                                        "final",
                                        _BoundedRssResponse(
                                            status_code=status_code,
                                            headers=resp_headers,
                                            content=b"",
                                            request=resp.request,
                                        ),
                                    )

                                # 2. 待重试 5xx：仅读响应头立即退出并关闭流，绝不消费响应体
                                if status_code >= 500 and attempt < len(_RSS_RETRY_DELAYS):
                                    return ("retry_5xx", status_code)

                                # 3. 304 Not Modified 或非 2xx 响应：不读取正文直接关闭流
                                if status_code == 304 or not (200 <= status_code < 300):
                                    return (
                                        "final",
                                        _BoundedRssResponse(
                                            status_code=status_code,
                                            headers=resp_headers,
                                            content=b"",
                                            request=resp.request,
                                        ),
                                    )

                                # 4. 最终 2xx 响应：严格编码白名单 + 流式有界读取
                                body_bytes = _read_bounded_rss_body(
                                    resp,
                                    max_bytes=int(RSS_MAX_RESPONSE_BYTES),
                                    deadline=deadline,
                                    aborted=aborted,
                                )
                                return (
                                    "final",
                                    _BoundedRssResponse(
                                        status_code=status_code,
                                        headers=resp_headers,
                                        content=body_bytes,
                                        request=resp.request,
                                    ),
                                )
                        finally:
                            try:
                                client.close()
                            except Exception:
                                pass

                    try:
                        outcome_kind, outcome_val = _run_rss_with_deadline(
                            _do_ip_hop,
                            deadline=deadline,
                            timeout_message="RSS 请求超过总耗时上限",
                            on_timeout=_cleanup_on_timeout,
                        )
                        if outcome_kind == "redirect":
                            hop_redirect_next = str(outcome_val)
                        elif outcome_kind == "retry_5xx":
                            should_retry_5xx = True
                            retry_status_code = int(outcome_val)
                        else:
                            final_resp = outcome_val
                        break
                    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                        last_connect_exc = exc
                        if idx + 1 < len(dial_targets) and time.monotonic() < deadline:
                            continue
                        raise
                else:
                    if last_connect_exc is not None:
                        raise last_connect_exc

                if should_retry_5xx or final_resp is not None:
                    break

                if hop_redirect_next is not None:
                    if _url_origin_tuple(hop_redirect_next) != _url_origin_tuple(current_url):
                        current_headers = {
                            k: v
                            for k, v in current_headers.items()
                            if k.lower() not in {"if-none-match", "if-modified-since", "authorization", "cookie"}
                        }
                    current_url = hop_redirect_next
                    continue

                break

            if should_retry_5xx:
                delay = _RSS_RETRY_DELAYS[attempt]
                logger.warning(
                    "RSS 响应 %s，将在 %.1fs 后重试 (%s/%s)",
                    retry_status_code,
                    delay,
                    attempt + 1,
                    len(_RSS_RETRY_DELAYS),
                )
                if delay > 0:
                    remaining_sec = deadline - time.monotonic()
                    if remaining_sec <= 0:
                        raise httpx.ReadTimeout("RSS 请求超过总耗时上限")
                    time.sleep(min(delay, remaining_sec))
                continue

            if final_resp is not None:
                return final_resp
            raise RuntimeError("RSS 请求未返回有效响应")
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            if attempt >= len(_RSS_RETRY_DELAYS) or time.monotonic() >= deadline:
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
                remaining_sec = deadline - time.monotonic()
                if remaining_sec <= 0:
                    raise
                time.sleep(min(delay, remaining_sec))
    raise RuntimeError("RSS 请求重试耗尽")


def _call_parse_trade_post(
    post: dict[str, Any],
    *,
    allow_llm: bool,
    fetched_at: str | None = None,
) -> dict[str, Any] | None:
    """兼容仅接收 (post, allow_llm=...) 的测试桩函数，同时向真实 parse_trade_post 显式传入 fetched_at。"""
    if fetched_at is not None:
        try:
            sig = inspect.signature(parse_trade_post)
            if "fetched_at" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                return parse_trade_post(post, allow_llm=allow_llm, fetched_at=fetched_at)
        except (TypeError, ValueError):
            pass
    return parse_trade_post(post, allow_llm=allow_llm)


def _call_recompute_analytics(
    conn: Connection,
    is_demo: int,
    collect_new_alerts: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    """兼容仅接收 (conn, is_demo) 的测试桩函数，同时向真实 recompute_analytics 透传 collect_new_alerts。"""
    if collect_new_alerts is not None:
        try:
            sig = inspect.signature(recompute_analytics)
            if "collect_new_alerts" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                return recompute_analytics(conn, is_demo=is_demo, collect_new_alerts=collect_new_alerts)
        except (TypeError, ValueError):
            pass
    return recompute_analytics(conn, is_demo=is_demo)


def _parse_manual_fields(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        items = raw
    else:
        try:
            items = json.loads(str(raw))
        except (ValueError, TypeError, json.JSONDecodeError):
            return []
    if not isinstance(items, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, str):
            cleaned = item.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                out.append(cleaned)
    return out


def _fetch_manual_trade_records(conn: Connection, post_ids: list[str]) -> dict[str, dict[str, Any]]:
    """批量查询处于人工校准保护（manual_override = 1）的 trade_records 记录。"""
    unique_ids = list(dict.fromkeys(post_ids))
    if not unique_ids:
        return {}
    manual_rows: dict[str, dict[str, Any]] = {}
    for i in range(0, len(unique_ids), 500):
        chunk = unique_ids[i : i + 500]
        rows = conn.execute(
            select(
                trade_records.c.post_id,
                trade_records.c.creator,
                trade_records.c.pub_date,
                trade_records.c.trade_status,
                trade_records.c.manual_override,
                trade_records.c.manual_fields_json,
            ).where(
                and_(
                    trade_records.c.post_id.in_(chunk),
                    trade_records.c.manual_override == 1,
                )
            )
        ).mappings().all()
        for r in rows:
            manual_rows[str(r["post_id"])] = dict(r)
    return manual_rows


def _serialize_admin_trade_record(row: Any, raw_row: Any | None = None) -> dict[str, Any]:
    title_val = ""
    link_val = ""
    if raw_row is not None:
        title_val = str(raw_row["title"] or "") if "title" in raw_row else str(raw_row.get("raw_title") or "")
        link_val = str(raw_row["link"] or "") if "link" in raw_row else str(raw_row.get("raw_link") or "")
    return {
        "post_id": str(row["post_id"]),
        "title": title_val,
        "link": link_val,
        "creator": str(row["creator"]),
        "direction": str(row["direction"]),
        "trade_status": str(row.get("trade_status") or "active"),
        "asset_type": str(row["asset_type"]),
        "vendor": str(row["vendor"]),
        "sku_key": str(row["sku_key"]),
        "sku_label": str(row["sku_label"]),
        "region": str(row["region"] or ""),
        "price_mode": str(row["price_mode"]),
        "ask_price_cny": row["ask_price_cny"],
        "net_premium_cny": row["net_premium_cny"],
        "residual_value_cny": row["residual_value_cny"],
        "renew_price": row["renew_price"],
        "renew_currency": row["renew_currency"],
        "billing_cycle": row["billing_cycle"],
        "expire_date": row["expire_date"],
        "transfer_type": str(row["transfer_type"] or ""),
        "parse_source": str(row["parse_source"]),
        "confidence": float(row["confidence"]),
        "pub_date": str(row["pub_date"]),
        "is_demo": bool(row["is_demo"]),
        "manual_override": bool(row.get("manual_override")),
        "manual_fields": _parse_manual_fields(row.get("manual_fields_json")),
        "manual_note": row.get("manual_note"),
        "manual_edited_by": row.get("manual_edited_by"),
        "manual_edited_at": row.get("manual_edited_at"),
    }


VALID_MANUAL_CATEGORIES = ("all", "vps", "unknown", "non_vps")


def list_manual_trade_records(
    conn: Connection,
    *,
    mode: str = "all",
    limit: int = 50,
    offset: int = 0,
    category: str = "all",
    q: str | None = None,
) -> dict[str, Any]:
    """分页与条件筛选查询已人工校准（manual_override = 1）的交易记录，按修改时间倒序。"""
    eff_limit = max(1, min(int(limit), 200))
    eff_offset = max(0, int(offset))
    norm_category = (category or "all").strip().lower()
    if norm_category not in VALID_MANUAL_CATEGORIES:
        raise AdminValidationError(f"不支持的分类筛选：{category}")

    conds: list[Any] = [
        mode_condition(mode, trade_records.c.is_demo),
        trade_records.c.manual_override == 1,
    ]
    if norm_category == "non_vps":
        conds.append(
            or_(
                trade_records.c.asset_type == "non_vps",
                trade_records.c.sku_key == "non_vps",
            )
        )
    elif norm_category == "unknown":
        conds.append(
            and_(
                trade_records.c.asset_type != "non_vps",
                trade_records.c.sku_key == "unknown",
            )
        )
    elif norm_category == "vps":
        conds.append(
            and_(
                trade_records.c.asset_type != "non_vps",
                trade_records.c.sku_key != "non_vps",
                trade_records.c.sku_key != "unknown",
            )
        )

    q_clean = (q or "").strip()
    if q_clean:
        escaped_q = _escape_like(q_clean)
        pattern = f"%{escaped_q}%"
        conds.append(
            or_(
                trade_records.c.post_id.ilike(pattern, escape="\\"),
                raw_posts.c.title.ilike(pattern, escape="\\"),
                trade_records.c.creator.ilike(pattern, escape="\\"),
                raw_posts.c.creator.ilike(pattern, escape="\\"),
                trade_records.c.vendor.ilike(pattern, escape="\\"),
                trade_records.c.sku_key.ilike(pattern, escape="\\"),
                trade_records.c.sku_label.ilike(pattern, escape="\\"),
                trade_records.c.manual_note.ilike(pattern, escape="\\"),
            )
        )

    join_from = trade_records.outerjoin(raw_posts, raw_posts.c.post_id == trade_records.c.post_id)
    where_cond = and_(*conds)

    total = int(
        conn.execute(select(func.count()).select_from(join_from).where(where_cond)).scalar_one()
    )
    rows = conn.execute(
        select(
            trade_records,
            raw_posts.c.title.label("raw_title"),
            raw_posts.c.link.label("raw_link"),
        )
        .select_from(join_from)
        .where(where_cond)
        .order_by(
            desc(trade_records.c.manual_edited_at),
            desc(trade_records.c.pub_date),
            desc(trade_records.c.post_id),
        )
        .offset(eff_offset)
        .limit(eff_limit)
    ).mappings().all()
    items = [_serialize_admin_trade_record(r, r) for r in rows]
    return {
        "total": total,
        "limit": eff_limit,
        "offset": eff_offset,
        "has_more": (eff_offset + len(items)) < total,
        "items": items,
    }


def _validate_manual_price_value(val: Any, field_name: str, *, allow_negative: bool) -> float | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise AdminValidationError(f"{field_name} 必须是有效数字或 null")
    try:
        fval = float(val)
    except OverflowError:
        raise AdminValidationError(f"{field_name} 超出合理数值范围") from None
    if not math.isfinite(fval):
        raise AdminValidationError(f"{field_name} 不能为 NaN 或无穷大")
    if not allow_negative and fval < 0:
        raise AdminValidationError(f"{field_name} 不能小于 0")
    if abs(fval) > MAX_MANUAL_PRICE_ABS:
        raise AdminValidationError(f"{field_name} 超出合理数值范围")
    return round(fval, 2)


def _float_values_equal(a: Any, b: Any) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    try:
        return abs(float(a) - float(b)) < 1e-9
    except (TypeError, ValueError):
        return False


def _resolve_manual_sku_target(
    conn: Connection,
    *,
    association_action: str,
    sku_key: str | None,
) -> dict[str, str] | None:
    if association_action == "keep":
        return None
    if association_action == "unlink":
        return {
            "asset_type": "vps",
            "vendor": "Unknown",
            "sku_key": "unknown",
            "sku_label": "未知机型",
            "region": "",
        }
    if association_action == "mark_non_vps":
        return {
            "asset_type": "non_vps",
            "vendor": "NonVPS",
            "sku_key": "non_vps",
            "sku_label": "非 VPS 交易",
            "region": "",
        }
    if association_action != "rebind":
        raise AdminValidationError(f"不支持的关联操作类型：{association_action}")

    cleaned_sku = (sku_key or "").strip()
    if not cleaned_sku:
        raise AdminValidationError("改绑机型时必须提供有效的 sku_key")

    catalog = get_catalog_from_conn(conn, include_disabled=False)
    for vendor_item in catalog.get("vendors", []):
        vid = str(vendor_item.get("id") or "").strip()
        vname = str(vendor_item.get("name") or "").strip()
        if not vid or not vname:
            continue
        if cleaned_sku == f"{vid}:general":
            return {
                "asset_type": "vps",
                "vendor": vname,
                "sku_key": f"{vid}:general",
                "sku_label": f"{vname} 通用机型",
                "region": "",
            }
        for sku_item in vendor_item.get("skus", []):
            sk = str(sku_item.get("sku_key") or "").strip()
            if sk == cleaned_sku:
                return {
                    "asset_type": "vps",
                    "vendor": vname,
                    "sku_key": sk,
                    "sku_label": str(sku_item.get("label") or sk).strip(),
                    "region": str(sku_item.get("region") or "").strip(),
                }

    raise AdminValidationError(f"目标机型不存在或所属厂家未启用：{cleaned_sku}")


def admin_update_trade_record(
    post_id: str,
    *,
    association_action: str = "keep",
    sku_key: str | None = None,
    fields_set: set[str] | None = None,
    price_mode: str | None = None,
    net_premium_cny: float | None = None,
    ask_price_cny: float | None = None,
    residual_value_cny: float | None = None,
    direction: str | None = None,
    trade_status: str | None = None,
    manual_note: str | None = None,
    edited_by: str = "admin",
    db_path: Path | None = None,
) -> dict[str, Any]:
    """
    管理员主动修正单条交易记录（关联机型、价格口径与交易属性），写入 manual_override 防自动覆盖标记，
    并在写锁事务内同步重算分析表与递增 trade_records_revision。
    """
    pid = str(post_id or "")
    if not pid.strip():
        raise AdminValidationError("post_id 不能为空")

    if association_action not in VALID_MANUAL_ASSOCIATION_ACTIONS:
        raise AdminValidationError(f"不支持的 association_action：{association_action}")

    provided_fields = set(fields_set or ())

    if "price_mode" in provided_fields:
        if price_mode not in VALID_MANUAL_PRICE_MODES:
            raise AdminValidationError("price_mode 必须为 premium / residual_plus / total / unknown")
    if "direction" in provided_fields:
        if direction not in VALID_MANUAL_DIRECTIONS:
            raise AdminValidationError("direction 必须为 sell / buy / unknown")
    if "trade_status" in provided_fields:
        if trade_status not in VALID_MANUAL_TRADE_STATUSES:
            raise AdminValidationError("trade_status 必须为 active / closed")

    val_net_premium = (
        _validate_manual_price_value(net_premium_cny, "net_premium_cny", allow_negative=True)
        if "net_premium_cny" in provided_fields
        else None
    )
    val_ask_price = (
        _validate_manual_price_value(ask_price_cny, "ask_price_cny", allow_negative=False)
        if "ask_price_cny" in provided_fields
        else None
    )
    val_residual_value = (
        _validate_manual_price_value(residual_value_cny, "residual_value_cny", allow_negative=False)
        if "residual_value_cny" in provided_fields
        else None
    )

    cleaned_note: str | None = None
    if "manual_note" in provided_fields:
        if manual_note is not None:
            if not isinstance(manual_note, str):
                raise AdminValidationError("manual_note 必须是字符串或 null")
            if "\x00" in manual_note or any(
                (ord(ch) < 32 and ch not in ("\n", "\t")) or ord(ch) == 127 or (0xD800 <= ord(ch) <= 0xDFFF)
                for ch in manual_note
            ):
                raise AdminValidationError("manual_note 包含非法控制字符")
            trimmed_note = manual_note.strip()
            if len(trimmed_note) > MAX_MANUAL_NOTE_LEN:
                raise AdminValidationError(f"manual_note 长度不能超过 {MAX_MANUAL_NOTE_LEN} 个字符")
            cleaned_note = trimmed_note or None
        else:
            cleaned_note = None

    engine = get_engine(db_path=db_path)
    with engine.connect() as rconn:
        preview = rconn.execute(
            select(trade_records.c.post_id, trade_records.c.is_demo).where(trade_records.c.post_id == pid)
        ).mappings().first()
    if preview is None:
        raise AdminNotFoundError("未找到指定交易记录")
    target_demo = int(preview["is_demo"])

    now_iso = _now_iso()
    editor = (edited_by or "admin").strip()[:120] or "admin"

    with get_write_conn(
        db_path=db_path,
        lock_id=ADVISORY_LOCK_ADMIN,
        extra_lock_ids=(analytics_lock_id(target_demo),),
    ) as conn:
        current = conn.execute(
            select(trade_records).where(trade_records.c.post_id == pid)
        ).mappings().first()
        if current is None:
            raise AdminNotFoundError("未找到指定交易记录")

        current_demo = int(current["is_demo"])
        updates: dict[str, Any] = {}
        changed_lock_fields: list[str] = []
        has_any_change = False

        assoc_target = _resolve_manual_sku_target(
            conn,
            association_action=association_action,
            sku_key=sku_key,
        )
        if assoc_target is not None:
            assoc_changed = any(
                str(current[k] or "") != str(assoc_target[k] or "")
                for k in ("asset_type", "vendor", "sku_key", "sku_label", "region")
            )
            if assoc_changed:
                updates.update(assoc_target)
                changed_lock_fields.append("sku")
                has_any_change = True

        if "price_mode" in provided_fields and price_mode is not None:
            if str(current["price_mode"]) != price_mode:
                updates["price_mode"] = price_mode
                changed_lock_fields.append("price_mode")
                has_any_change = True

        if "net_premium_cny" in provided_fields:
            if not _float_values_equal(current["net_premium_cny"], val_net_premium):
                updates["net_premium_cny"] = val_net_premium
                changed_lock_fields.append("net_premium_cny")
                has_any_change = True

        if "ask_price_cny" in provided_fields:
            if not _float_values_equal(current["ask_price_cny"], val_ask_price):
                updates["ask_price_cny"] = val_ask_price
                changed_lock_fields.append("ask_price_cny")
                has_any_change = True

        if "residual_value_cny" in provided_fields:
            if not _float_values_equal(current["residual_value_cny"], val_residual_value):
                updates["residual_value_cny"] = val_residual_value
                changed_lock_fields.append("residual_value_cny")
                has_any_change = True

        if "direction" in provided_fields and direction is not None:
            if str(current["direction"]) != direction:
                updates["direction"] = direction
                changed_lock_fields.append("direction")
                has_any_change = True

        if "trade_status" in provided_fields and trade_status is not None:
            if str(current.get("trade_status") or "active") != trade_status:
                updates["trade_status"] = trade_status
                changed_lock_fields.append("trade_status")
                has_any_change = True

        if "manual_note" in provided_fields:
            existing_note = current.get("manual_note")
            if (existing_note or None) != cleaned_note:
                updates["manual_note"] = cleaned_note
                has_any_change = True

        if not has_any_change:
            raise AdminValidationError("未检测到任何需要修改的字段")

        merged_fields = _parse_manual_fields(current.get("manual_fields_json"))
        for fname in changed_lock_fields:
            if fname not in merged_fields:
                merged_fields.append(fname)

        updates["previous_quote_cny"] = None
        updates["manual_override"] = 1
        updates["manual_fields_json"] = json.dumps(merged_fields, ensure_ascii=False)
        updates["manual_edited_by"] = editor
        updates["manual_edited_at"] = now_iso

        conn.execute(
            update(trade_records)
            .where(trade_records.c.post_id == pid)
            .values(**updates)
        )

        recompute_analytics(conn, is_demo=current_demo, collect_new_alerts=None)
        bump_trade_records_revision_in_conn(conn, now_iso)

        updated_row = conn.execute(
            select(trade_records).where(trade_records.c.post_id == pid)
        ).mappings().first()
        raw_row = conn.execute(
            select(raw_posts.c.title, raw_posts.c.link).where(raw_posts.c.post_id == pid)
        ).mappings().first()

    api_cache.clear()
    return {
        "status": "ok",
        "record": _serialize_admin_trade_record(updated_row, raw_row),
    }


def admin_reset_trade_record(
    post_id: str,
    *,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """
    撤销单条交易记录的人工校准，按当前启用厂家词典与规则重新解析（不触发阻塞性外部 LLM），
    并在写锁事务内覆盖恢复或删除非交易帖、重算分析表并递增 trade_records_revision。
    """
    pid = str(post_id or "")
    if not pid.strip():
        raise AdminValidationError("post_id 不能为空")

    engine = get_engine(db_path=db_path)
    with engine.connect() as rconn:
        tr_preview = rconn.execute(
            select(trade_records.c.post_id, trade_records.c.is_demo).where(trade_records.c.post_id == pid)
        ).mappings().first()
        if tr_preview is None:
            raise AdminNotFoundError("未找到指定交易记录")
        raw_preview = rconn.execute(
            select(
                raw_posts.c.post_id,
                raw_posts.c.title,
                raw_posts.c.description,
                raw_posts.c.category,
                raw_posts.c.creator,
                raw_posts.c.link,
                raw_posts.c.pub_date,
                raw_posts.c.fetched_at,
                raw_posts.c.is_demo,
            ).where(raw_posts.c.post_id == pid)
        ).mappings().first()
        if raw_preview is None:
            raise AdminNotFoundError("原帖记录缺失，无法恢复自动解析")
        catalog_revision, catalog_snapshot = read_vendor_catalog_with_revision_from_conn(
            rconn, include_disabled=False
        )

    target_demo = int(tr_preview["is_demo"])
    now_iso = _now_iso()
    raw_item = dict(raw_preview)
    snap_sig = _parse_sig(_normalize_post_fields(raw_item, now_iso))

    with active_db_path(db_path), pinned_vendor_catalog(catalog_snapshot):
        reparsed = _call_parse_trade_post(
            raw_item,
            allow_llm=False,
            fetched_at=str(raw_item.get("fetched_at") or ""),
        )

    deleted = False
    result_record: dict[str, Any] | None = None

    with get_write_conn(
        db_path=db_path,
        lock_id=ADVISORY_LOCK_ADMIN,
        extra_lock_ids=(analytics_lock_id(target_demo),),
    ) as conn:
        current_tr = conn.execute(
            select(trade_records.c.post_id, trade_records.c.is_demo).where(trade_records.c.post_id == pid)
        ).mappings().first()
        if current_tr is None:
            raise AdminNotFoundError("未找到指定交易记录")
        current_raw = conn.execute(
            select(
                raw_posts.c.post_id,
                raw_posts.c.title,
                raw_posts.c.description,
                raw_posts.c.category,
                raw_posts.c.creator,
                raw_posts.c.link,
                raw_posts.c.pub_date,
                raw_posts.c.fetched_at,
                raw_posts.c.is_demo,
            ).where(raw_posts.c.post_id == pid)
        ).mappings().first()
        if current_raw is None:
            raise AdminNotFoundError("原帖记录缺失，无法恢复自动解析")

        current_demo = int(current_tr["is_demo"])
        cur_raw_dict = dict(current_raw)
        cur_norm = _normalize_post_fields(cur_raw_dict, now_iso)
        cur_rev = get_vendor_catalog_revision_from_conn(conn)
        if cur_rev != catalog_revision or _parse_sig(cur_norm) != snap_sig:
            fresh_catalog = get_catalog_from_conn(conn, include_disabled=False)
            with active_db_path(db_path), pinned_vendor_catalog(fresh_catalog):
                reparsed = _call_parse_trade_post(
                    cur_raw_dict,
                    allow_llm=False,
                    fetched_at=str(cur_raw_dict.get("fetched_at") or ""),
                )

        if reparsed is not None:
            rec_to_write = {**reparsed, "creator": cur_norm["creator"]}
            _upsert_trade_record(conn, rec_to_write)
            conn.execute(
                update(trade_records)
                .where(trade_records.c.post_id == pid)
                .values(
                    manual_override=0,
                    manual_fields_json="[]",
                    manual_note=None,
                    manual_edited_by=None,
                    manual_edited_at=None,
                )
            )
            updated_row = conn.execute(
                select(trade_records).where(trade_records.c.post_id == pid)
            ).mappings().first()
            result_record = _serialize_admin_trade_record(updated_row, cur_raw_dict)
        else:
            conn.execute(delete(trade_records).where(trade_records.c.post_id == pid))
            deleted = True

        recompute_analytics(conn, is_demo=current_demo, collect_new_alerts=None)
        bump_trade_records_revision_in_conn(conn, now_iso)

    api_cache.clear()
    return {
        "status": "ok",
        "post_id": pid,
        "deleted": deleted,
        "record": result_record,
    }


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
    collect_new_alerts: list[dict[str, Any]] | None = None,
    collect_new_trades: list[dict[str, Any]] | None = None,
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
        manual_overrides = _fetch_manual_trade_records(conn, post_ids)

        added = 0
        updated = 0
        metadata_updated = 0
        skipped_unchanged = 0
        parsed_trades = 0
        skipped_manual = 0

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
                    # 缺日期帖在仅元数据（link / creator）变更时保留首次 fetched_at，避免重解析相对到期日漂移
                    if norm["pub_date"] == "" and prev.get("fetched_at"):
                        norm = {**norm, "fetched_at": prev["fetched_at"]}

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
                manual_row = manual_overrides.get(post_id)
                if manual_row is not None:
                    skipped_manual += 1
                    manual_fields = set(_parse_manual_fields(manual_row.get("manual_fields_json")))
                    safe_updates: dict[str, Any] = {}
                    if norm["creator"] != str(manual_row.get("creator") or ""):
                        safe_updates["creator"] = norm["creator"]
                    if norm["pub_date"] and norm["pub_date"] != str(manual_row.get("pub_date") or ""):
                        safe_updates["pub_date"] = norm["pub_date"]
                    if (
                        "trade_status" not in manual_fields
                        and str(manual_row.get("trade_status") or "active") != "closed"
                    ):
                        detected_closed = False
                        if preparsed_records is not None and post_id in preparsed_records:
                            pre_rec = preparsed_records[post_id]
                            if (
                                pre_rec is not None
                                and str(pre_rec.get("trade_status") or "").strip().lower() == "closed"
                            ):
                                detected_closed = True
                        if not detected_closed:
                            det_status, _det_reason = _detect_trade_status(
                                norm["title"], strip_html(norm["description"])
                            )
                            detected_closed = det_status == "closed"
                        if detected_closed:
                            safe_updates["trade_status"] = "closed"
                    if safe_updates:
                        conn.execute(
                            update(trade_records)
                            .where(trade_records.c.post_id == post_id)
                            .values(**safe_updates)
                        )
                else:
                    if preparsed_records is not None and post_id in preparsed_records:
                        record = preparsed_records[post_id]
                    else:
                        # 当来自 sync_rss_once（allow_in_tx_llm=False）时，写事务内严禁回退发起 LLM 请求
                        effective_llm = allow_llm and allow_in_tx_llm
                        with active_db_path(effective_db_path):
                            record = parse_trade_post({**norm, "is_demo": is_demo}, allow_llm=effective_llm)

                    if record is not None:
                        parsed_trades += 1
                        # 只有采集到正文或标题变更才追踪报价，不把后台批量重解析当作改价。
                        if prev and (prev["title"], prev["description"]) != (norm["title"], norm["description"]):
                            record = {**record, **_quote_changes(conn, record, now_iso)}
                        _upsert_trade_record(conn, record)
                        rec_status = str(record.get("trade_status") or "active").strip().lower()
                        if (
                            collect_new_trades is not None
                            and record.get("asset_type") == "vps"
                            and rec_status != "closed"
                        ):
                            collect_new_trades.append(
                                {
                                    "post_id": post_id,
                                    "sku_key": record.get("sku_key"),
                                    "vendor": record.get("vendor"),
                                    "sku_label": record.get("sku_label"),
                                    "direction": record.get("direction"),
                                    "trade_status": rec_status,
                                    "expire_date": record.get("expire_date"),
                                    "region": record.get("region"),
                                    "residual_value_cny": record.get("residual_value_cny"),
                                    "net_premium_cny": record.get("net_premium_cny"),
                                    "ask_price_cny": record.get("ask_price_cny"),
                                    "title": norm["title"],
                                    "creator": norm["creator"],
                                    "link": norm["link"],
                                    "pub_date": norm["pub_date"],
                                }
                            )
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
            analytics = _call_recompute_analytics(
                conn,
                is_demo=is_demo,
                collect_new_alerts=collect_new_alerts if not force_recompute else None,
            )
            bump_trade_records_revision_in_conn(conn, now_iso)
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
        "skipped_manual": skipped_manual,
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
    scope: str = "all",
    days: int = 0,
    vendor: str | None = None,
    limit: int = 0,
) -> dict[str, Any]:
    """
    规则/词典升级后对历史 raw_posts 执行事务外全量或定向重解析，再在写锁事务内复核原帖仍存在、
    is_demo 一致且解析字段未变化（以及可选 op_guard 租约仍归属当前执行者）后再写回 trade_records 与分析物化表。
    - 当 scope == "all" 且 vendor 为空且 days <= 0 且 limit <= 0 时，严格保持原仅扫描 raw_posts 的全量语义；
    - 定向筛选支持 scope（unknown / general / low_confidence / missing_price）、days、vendor、limit，
      且严禁触发实时推送。
    """
    norm_scope = (scope or "all").strip().lower()
    if norm_scope not in VALID_REPARSE_SCOPES:
        raise AdminValidationError(f"不支持的重解析范围: {scope}")
    eff_days = max(0, int(days or 0))
    eff_limit = max(0, int(limit or 0))
    vendor_clean = (vendor or "").strip() or None

    engine = get_engine(db_path=db_path)
    is_targeted = (
        norm_scope != "all"
        or vendor_clean is not None
        or eff_days > 0
        or eff_limit > 0
    )

    skipped_manual = 0
    with engine.connect() as rconn:
        catalog_revision, catalog_snapshot = read_vendor_catalog_with_revision_from_conn(
            rconn, include_disabled=False
        )
        if not is_targeted:
            conds = [raw_posts.c.is_demo == is_demo]
            if post_ids:
                conds.append(raw_posts.c.post_id.in_([str(pid) for pid in post_ids]))
            raw_all_rows = rconn.execute(
                select(
                    raw_posts.c.post_id,
                    raw_posts.c.title,
                    raw_posts.c.description,
                    raw_posts.c.category,
                    raw_posts.c.creator,
                    raw_posts.c.link,
                    raw_posts.c.pub_date,
                    raw_posts.c.fetched_at,
                    raw_posts.c.is_demo,
                    trade_records.c.manual_override.label("tr_manual_override"),
                )
                .select_from(raw_posts.outerjoin(trade_records, trade_records.c.post_id == raw_posts.c.post_id))
                .where(and_(*conds))
            ).mappings().all()
            rows = []
            for rr in raw_all_rows:
                if bool(rr["tr_manual_override"]):
                    skipped_manual += 1
                    continue
                rows.append(rr)
        else:
            conds = [raw_posts.c.is_demo == is_demo]
            if post_ids:
                conds.append(raw_posts.c.post_id.in_([str(pid) for pid in post_ids]))

            active_sku_catalog: dict[str, dict[str, str]] = {}
            for v_item in catalog_snapshot.get("vendors", []):
                vname = str(v_item["name"])
                vid = str(v_item["id"])
                for s_item in v_item.get("skus", []):
                    sk = str(s_item["sku_key"])
                    if sk and sk != "unknown" and not sk.endswith(":general"):
                        active_sku_catalog[sk] = {
                            "vendor": vname,
                            "vendor_id": vid,
                            "label": str(s_item.get("label") or sk),
                            "region": str(s_item.get("region") or ""),
                        }

            if norm_scope == "unknown":
                # 与解析质量看板 issue="unknown" 严格统一口径：
                # 不在 SQL 层使用大小写行为依赖方言的 NOT LIKE '%:general' 预筛（防止遗漏 dmit:GENERAL 等大写遗留记录），
                # 统一拉取未解析 trade 帖与 vps/unknown 交易记录，由共享 classify_trade_sku 精准裁决。
                conds.append(
                    or_(
                        and_(
                            trade_records.c.post_id.is_(None),
                            raw_posts.c.category == "trade",
                        ),
                        and_(
                            trade_records.c.post_id.is_not(None),
                            trade_records.c.asset_type.in_(["vps", "unknown"]),
                        ),
                    )
                )
            elif norm_scope == "general":
                conds.extend(
                    [
                        trade_records.c.post_id.is_not(None),
                        trade_records.c.asset_type.in_(["vps", "unknown"]),
                        trade_records.c.sku_key.like("%:general"),
                    ]
                )
            elif norm_scope == "low_confidence":
                conds.extend(
                    [
                        trade_records.c.post_id.is_not(None),
                        trade_records.c.asset_type.in_(["vps", "unknown"]),
                        trade_records.c.confidence < 0.78,
                    ]
                )
            elif norm_scope == "missing_price":
                conds.extend(
                    [
                        trade_records.c.post_id.is_not(None),
                        trade_records.c.asset_type.in_(["vps", "unknown"]),
                        trade_records.c.net_premium_cny.is_(None),
                        trade_records.c.ask_price_cny.is_(None),
                    ]
                )

            resolved_vendor: str | None = None
            if vendor_clean is not None:
                v_low = vendor_clean.lower()
                resolved_vendor = vendor_clean
                for v_item in catalog_snapshot.get("vendors", []):
                    if (
                        str(v_item.get("id") or "").lower() == v_low
                        or str(v_item.get("name") or "").lower() == v_low
                    ):
                        resolved_vendor = str(v_item["name"])
                        break
                conds.extend(
                    [
                        trade_records.c.post_id.is_not(None),
                        trade_records.c.vendor == resolved_vendor,
                    ]
                )

            ref_dt: datetime | None = None
            if eff_days > 0:
                pub_rows = rconn.execute(
                    select(raw_posts.c.pub_date).where(raw_posts.c.is_demo == is_demo)
                ).all()
                valid_dts = [
                    dt for (p_raw,) in pub_rows if (dt := _try_parse_iso_datetime(str(p_raw or ""))) is not None
                ]
                ref_dt = max(valid_dts) if valid_dts else None

            if eff_days > 0 and ref_dt is None:
                # 有限时间窗下域内无任何有效 UTC 日期锚点，严格返回空集（与质量看板口径一致）
                rows = []
            else:
                raw_candidates = rconn.execute(
                    select(
                        raw_posts.c.post_id,
                        raw_posts.c.title,
                        raw_posts.c.description,
                        raw_posts.c.category,
                        raw_posts.c.creator,
                        raw_posts.c.link,
                        raw_posts.c.pub_date,
                        raw_posts.c.fetched_at,
                        raw_posts.c.is_demo,
                        trade_records.c.post_id.label("tr_post_id"),
                        trade_records.c.sku_key.label("tr_sku_key"),
                        trade_records.c.vendor.label("tr_vendor"),
                        trade_records.c.manual_override.label("tr_manual_override"),
                    )
                    .select_from(raw_posts.outerjoin(trade_records, trade_records.c.post_id == raw_posts.c.post_id))
                    .where(and_(*conds))
                ).mappings().all()

                epoch_min = datetime.min.replace(tzinfo=timezone.utc)
                paired: list[tuple[datetime | None, Any]] = []
                for cand in raw_candidates:
                    if bool(cand["tr_manual_override"]):
                        skipped_manual += 1
                        continue
                    if norm_scope == "unknown" and cand["tr_post_id"] is not None:
                        if (
                            classify_trade_sku(
                                cand["tr_sku_key"],
                                cand["tr_vendor"],
                                sku_catalog=active_sku_catalog,
                            )
                            != "unknown"
                        ):
                            continue
                    dt = _try_parse_iso_datetime(str(cand["pub_date"] or ""))
                    if eff_days > 0 and not _is_within_window(dt, ref_dt, eff_days):
                        continue
                    paired.append((dt, cand))

                def _pid_key(pid_raw: Any) -> tuple[int, int, str]:
                    s = str(pid_raw or "")
                    return (1, int(s), s) if s.isdigit() else (0, 0, s)

                paired.sort(key=lambda pair: (pair[0] or epoch_min, _pid_key(pair[1]["post_id"])), reverse=True)
                if eff_limit > 0:
                    paired = paired[:eff_limit]
                rows = [pair[1] for pair in paired]

    # 完全在 DB 事务外解析，固定同一份词典快照并注入本轮 LLM 配额上下文
    now_iso = _now_iso()
    max_calls_per_round = int(get_effective_ai_config(db_path=db_path).get("max_calls_per_round", 20))
    snapshots: dict[str, tuple[tuple[str, str, str, str], dict[str, Any] | None]] = {}
    with (
        active_db_path(db_path),
        pinned_vendor_catalog(catalog_snapshot),
        llm_round_budget(max_calls_per_round),
    ):
        for r in rows:
            item = dict(r)
            norm = _normalize_post_fields(item, now_iso)
            pid = norm["post_id"]
            snapshots[pid] = (
                _parse_sig(norm),
                _call_parse_trade_post(
                    item,
                    allow_llm=allow_llm,
                    fetched_at=str(item.get("fetched_at") or ""),
                ),
            )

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
                            raw_posts.c.fetched_at,
                            raw_posts.c.is_demo,
                        ).where(and_(raw_posts.c.post_id.in_(chunk), raw_posts.c.is_demo == is_demo))
                    ).mappings().all()
                    for cr in cur:
                        current_rows[str(cr["post_id"])] = dict(cr)

                manual_locked_ids = set(_fetch_manual_trade_records(conn, target_ids).keys())

                for pid, (snap_sig, rec) in snapshots.items():
                    if pid in manual_locked_ids:
                        # 锁外解析期间该记录被管理员设为人工校准，严禁覆盖或删除
                        skipped_manual += 1
                        continue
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
                    bump_trade_records_revision_in_conn(conn, now_iso)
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
        "scope": norm_scope,
        "days": eff_days,
        "vendor": vendor_clean,
        "limit": eff_limit,
        "total": len(rows),
        "applied": applied,
        "updated_trades": parsed_trades,
        "skipped_stale": skipped_stale,
        "skipped_manual": skipped_manual,
        "stale_catalog": stale_catalog,
        "lease_lost": lease_lost,
        "catalog_revision": catalog_revision,
        "parsed_trades": parsed_trades,
        "removed_trades": removed_trades,
        **analytics,
    }


class _LeaseLostRollback(Exception):
    """写事务提交前复核执行租约/代次失权时抛出，触发数据库事务自动回滚。"""


def sync_rss_once(
    db_path: Path | None = None,
    rss_url: str | None = None,
    force_recompute: bool = False,
    op_guard: tuple[str, str] | None = None,
    lease_check: Callable[[], bool] | None = None,
    scheduler_lease: tuple[str, int] | None = None,
) -> dict[str, Any]:
    """
    通过 NodeSeek 官方公开 RSS 抓取全站最新帖子并幂等入库：
    - 携带 ETag / If-Modified-Since 条件请求头，304 跳过解析（若 force_recompute=True 仍执行重算）；
    - 先只读查询已存在帖子完整字段，完全在 DB 写事务外执行增量解析（含 LLM HTTP 请求）；
    - 写库使用带写域锁的事务上下文（SQLite RLock+BEGIN IMMEDIATE 持锁至 commit 后 / PG advisory lock）；
    - 支持可选 op_guard=(op_name, op_id)、lease_check 与 scheduler_lease=(owner_id, generation)，
      在写库提交前最后一步与触发告警推送前执行数据库级代次（fencing）核验，失权则主动回滚事务并跳过投递；
    - 通过 http_fetch_state.updated_at 维持单调成功水位线，晚到的旧抓取绝不覆写数据/ETag 或倒退 sync_meta；
    - 仅在写事务提交完成后清理 api_cache；
    - 异常分支写 sync_meta 时独立兜底且遵循水位保护，绝不二次抛异常杀死调度器。
    """
    target_url = rss_url or get_effective_rss_url(db_path=db_path)
    fetch_started_at = _now_iso()
    headers = {
        "User-Agent": "NodeSeek-Radar-MVP/0.2 (+https://rss.nodeseek.com/)",
        "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    }

    def _is_lease_alive(conn: Connection | None = None) -> bool:
        if op_guard is not None and conn is not None and not is_op_owner(conn, op_guard[0], op_guard[1]):
            return False
        if lease_check is not None:
            try:
                if not bool(lease_check()):
                    return False
            except Exception:
                return False
        if scheduler_lease is not None:
            owner_id, expected_gen = scheduler_lease
            if conn is not None:
                if not is_scheduler_lease_held_on_conn(conn, owner_id, expected_gen):
                    return False
            else:
                if not is_scheduler_lease_held(owner_id, expected_gen, db_path=db_path):
                    return False
        return True

    def _open_sync_write_conn():
        if op_guard is not None or scheduler_lease is not None:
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
            flip_cnt = 0
            alert_cnt = 0
            recomputed = 0
            try:
                with _open_sync_write_conn() as conn:
                    if not _is_lease_alive(conn):
                        raise _LeaseLostRollback()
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
                    # 提交前最后一步 fencing 复核：失权则主动回滚整笔事务
                    if not _is_lease_alive(conn):
                        raise _LeaseLostRollback()
            except _LeaseLostRollback:
                lease_lost = True
                stale_skipped = True
                recomputed = 0
                with engine.connect() as rconn:
                    flip_cnt = int(
                        rconn.execute(
                            select(func.count()).select_from(flip_pairs).where(flip_pairs.c.is_demo == 0)
                        ).scalar_one()
                    )
                    alert_cnt = int(
                        rconn.execute(
                            select(func.count()).select_from(alerts).where(alerts.c.is_demo == 0)
                        ).scalar_one()
                    )

            if recomputed and not lease_lost:
                api_cache.clear()

            if not stale_skipped and not lease_lost and not force_recompute:
                if not _is_lease_alive():
                    lease_lost = True
                else:
                    try:
                        from app.notifier import retry_due_notifications

                        retry_due_notifications(db_path=db_path)
                    except Exception:
                        logger.warning("到期失败推送重试异常（已忽略，不影响采集结果）", exc_info=True)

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
        if not (200 <= int(resp.status_code) < 300):
            raise ValueError(f"RSS 返回非预期 HTTP 状态码: {resp.status_code}")
        raw_content = resp.content if isinstance(resp.content, (bytes, bytearray)) else b""
        feed = feedparser.parse(io.BytesIO(bytes(raw_content)))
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
            manual_override_ids = set(_fetch_manual_trade_records(rconn, post_ids).keys())

        preparsed_records: dict[str, dict[str, Any] | None] = {}
        max_calls_per_round = int(get_effective_ai_config(db_path=db_path).get("max_calls_per_round", 20))
        with active_db_path(db_path), llm_round_budget(max_calls_per_round):
            for item in deduped_posts:
                norm = _normalize_post_fields(item, fetch_started_at)
                pid = norm["post_id"]
                prev = existing_rows.get(pid)
                if prev is not None and _parse_sig(prev) == _parse_sig(norm):
                    continue
                if pid in manual_override_ids:
                    # 人工校准记录在事务内受防覆盖保护，仅做纯规则轻量检测（省去 LLM 消耗）
                    continue
                preparsed_records[pid] = parse_trade_post({**norm, "is_demo": 0}, allow_llm=True)

        # 200 响应仅信任本次响应头（无 ETag/Last-Modified 时置 None 但保留水位记录行）
        etag_200 = resp.headers.get("ETag")
        lm_200 = resp.headers.get("Last-Modified")

        # 4. 带写域锁短写事务入库 + 租约校验 + 单调水位校验 + 条件重算 + 保存 ETag/sync_meta
        stale_skipped = False
        lease_lost = False
        cold_start = False
        new_alerts_collected: list[dict[str, Any]] = []
        new_trades_collected: list[dict[str, Any]] = []
        try:
            with _open_sync_write_conn() as conn:
                if not _is_lease_alive(conn):
                    raise _LeaseLostRollback()
                if _is_stale_against_watermarks(conn, target_url, fetch_started_at, include_sync_meta=False):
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
                    meta_last_at = _get_sync_meta_last_at(conn)
                    existing_real_cnt = int(
                        conn.execute(
                            select(func.count()).select_from(raw_posts).where(raw_posts.c.is_demo == 0)
                        ).scalar_one()
                    )
                    cold_start = (meta_last_at is None) or (existing_real_cnt == 0)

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
                        collect_new_alerts=new_alerts_collected,
                        collect_new_trades=new_trades_collected,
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
                # 提交前最后一步 fencing 复核：若写事务期间租约失权或代次变化，立即抛异常回滚整笔事务
                if not _is_lease_alive(conn):
                    raise _LeaseLostRollback()
        except _LeaseLostRollback:
            lease_lost = True
            stale_skipped = True
            new_alerts_collected.clear()
            new_trades_collected.clear()
            with engine.connect() as rconn:
                flip_cnt = int(
                    rconn.execute(
                        select(func.count()).select_from(flip_pairs).where(flip_pairs.c.is_demo == 0)
                    ).scalar_one()
                )
                alert_cnt = int(
                    rconn.execute(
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

        # 在写事务提交完成后清理缓存，防止并发读写入旧快照
        if stats.get("recomputed") and not lease_lost:
            api_cache.clear()

        # 严格在写事务提交后、非冷启动且非重算模式下执行实时推送与到期/过期重试（共享每通道单轮限流预算）
        if not cold_start and not force_recompute and not stale_skipped and not lease_lost:
            if not _is_lease_alive():
                lease_lost = True
            else:
                remaining_budget: dict[str, int] | None = None
                skip_retry_unknown_budget = False
                if (stats.get("added", 0) > 0 or stats.get("updated", 0) > 0) and (
                    new_alerts_collected or new_trades_collected
                ):
                    try:
                        from app.notifier import dispatch_notifications

                        dispatch_res = dispatch_notifications(
                            new_alerts_collected,
                            new_trades_collected,
                            is_demo=False,
                            db_path=db_path,
                        )
                        if isinstance(dispatch_res, dict) and isinstance(
                            dispatch_res.get("remaining_budget_by_channel"), dict
                        ):
                            remaining_budget = dispatch_res["remaining_budget_by_channel"]
                        elif isinstance(dispatch_res, dict) and dispatch_res.get("error"):
                            skip_retry_unknown_budget = True
                    except Exception:
                        skip_retry_unknown_budget = True
                        logger.warning("实时通知分发异常（已忽略，不影响采集结果）", exc_info=True)
                if not skip_retry_unknown_budget and _is_lease_alive():
                    try:
                        from app.notifier import retry_due_notifications

                        if remaining_budget is not None:
                            retry_due_notifications(
                                db_path=db_path,
                                remaining_budget_by_channel=remaining_budget,
                            )
                        else:
                            retry_due_notifications(db_path=db_path)
                    except Exception:
                        logger.warning("到期失败推送重试异常（已忽略，不影响采集结果）", exc_info=True)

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
                if _is_lease_alive(conn):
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
