from __future__ import annotations

import asyncio
import inspect
import logging
import math
import os
import re
import secrets
import threading
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Coroutine, Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, field_validator
from sqlalchemy import and_, delete, desc, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import ClientDisconnect

from app.admin_auth import (
    ADMIN_SESSION_COOKIE_NAME,
    AdminAuthConflictError,
    AdminAuthInvalidCredentialsError,
    AdminAuthNotFoundError,
    AdminAuthSessionRevokedError,
    AdminAuthValidationError,
    authenticate_and_create_admin_session,
    bootstrap_admin_from_env,
    change_admin_password,
    create_initial_admin_with_session,
    get_admin_account,
    get_admin_session,
    release_admin_auth_attempt,
    reserve_admin_auth_attempt,
    reset_admin_password,
    revoke_admin_session,
    should_set_secure_cookie,
)
from app.admin_store import (
    AdminConflictError,
    AdminNotFoundError,
    AdminStorageError,
    AdminValidationError,
    RSS_SYNC_MAX_INTERVAL_SECONDS,
    RSS_SYNC_MIN_INTERVAL_SECONDS,
    RUNTIME_MEDIAN_WINDOW_MAX_DAYS,
    RUNTIME_MEDIAN_WINDOW_MIN_DAYS,
    RUNTIME_RSS_URL_MAX_LEN,
    RUNTIME_SESSION_TTL_MAX_HOURS,
    RUNTIME_SESSION_TTL_MIN_HOURS,
    RUNTIME_TIMEZONE_MAX_LEN,
    acquire_or_renew_scheduler_lease_with_generation,
    acquire_or_renew_web_scheduler_lease,
    bump_alerts_read_revision_in_conn,
    bump_watchlist_revision_in_conn,
    create_admin_vendor,
    delete_admin_vendor,
    finish_op,
    get_digest_settings,
    get_effective_ai_config,
    get_effective_runtime_settings,
    get_effective_session_ttl_hours,
    get_fx_settings_detail,
    get_llm_usage_summary,
    get_non_vps_keywords_detail,
    get_ops_status,
    get_persisted_alerts_read_revision,
    get_persisted_catalog_revision,
    get_persisted_digest_revision,
    get_persisted_trade_records_revision,
    get_persisted_watchlist_revision,
    get_public_ai_settings,
    get_public_notify_settings,
    get_effective_fx_rates,
    get_rss_sync_settings,
    get_scheduler_runtime_status,
    is_external_worker_alive,
    list_admin_vendors,
    read_rss_sync_settings_state,
    read_rss_sync_settings_state_detail,
    read_runtime_settings_state,
    read_runtime_settings_state_detail,
    release_web_scheduler_lease,
    renew_op_heartbeat,
    reset_default_vendors,
    reset_fx_settings,
    reset_non_vps_keywords,
    reset_ops_state,
    reset_rss_sync_settings,
    reset_runtime_settings,
    save_ai_settings,
    save_digest_settings,
    save_fx_settings,
    save_non_vps_keywords,
    save_notify_settings,
    save_rss_sync_settings,
    save_runtime_settings,
    set_rss_sync_enabled,
    test_ai_connection,
    try_acquire_op,
    update_admin_vendor,
)
from app.notifier import renewal_channels_ready, list_notify_logs, push_market_digest, test_notify_channel
from app.analyzer import (
    _escape_like,
    compute_trader_scores,
    get_overview,
    get_parser_quality_report,
    get_sku_trend,
    get_skus_compare,
    get_user_profile,
    list_skus,
    market_offers,
    market_calendar,
    list_traders,
    mark_alert_read,
    mark_all_alerts_read,
    query_alerts,
)
from app.cache import api_cache
from app.collector import (
    admin_reset_trade_record,
    admin_update_trade_record,
    list_manual_trade_records,
    reparse_existing_posts,
    sync_rss_once,
)
from app.digest import (
    generate_market_digest,
    get_latest_market_digest,
    get_market_digest_by_id,
    list_market_digests,
)
from app.rate_limit import (
    check_admin_auth_rate_limit,
    extract_client_ip,
    get_effective_request_scheme,
    is_trusted_proxy_request,
    rate_limit_dep,
    record_admin_auth_failure,
)
from app.config import (
    FRONTEND_DIST_DIR,
    configure_logging,
    get_admin_token,
    get_cors_origins,
    get_database_url,
    get_sync_interval_seconds,
    is_public_mode,
    is_scheduler_enabled,
)
from app.db import (
    ADVISORY_LOCK_ADMIN,
    dialect_insert,
    dispose_all_engines,
    get_conn,
    get_write_conn,
    init_db,
    mode_condition,
    owned_assets,
    raw_posts,
    trade_records,
    sync_meta,
    watchlist,
)
from app.parser import close_llm_client, debug_parse_trade_post, load_vendor_catalog
from app.seed import clear_demo_data, load_demo_data
from app.service_access import (
    AccessMode,
    RouteAccessDecision,
    can_read_watchlist_in_conn,
    evaluate_route_access,
    get_admin_services_snapshot,
    get_app_relative_path,
    get_public_services_status,
    get_service_access_snapshot,
    get_watchlist_server_storage_mode,
    is_forced_admin_path,
    is_forced_admin_request,
    is_public_mode_disabled_doc_path,
    is_static_protected_route,
    reset_service_access_policy,
    resolve_alerts_read_view,
    resolve_watchlist_read_view,
    save_service_access_policy,
    sync_discovered_routes,
    update_module_enabled,
    update_route_access,
)

configure_logging()
logger = logging.getLogger("nodeseek.radar")
PUBLIC_SYNC_ERROR_PLACEHOLDER = "最近一次同步失败，详情请查看服务端日志"
INDEX_CACHE_CONTROL = "no-cache"
ASSETS_CACHE_CONTROL = "public, max-age=31536000, immutable"
_OP_HEARTBEAT_RENEW_INTERVAL_SECONDS = 20.0

_RL_PUBLIC_COMPARE = rate_limit_dep("public_compare", max_requests=120, window_seconds=60)
_RL_PUBLIC_USER_SEARCH = rate_limit_dep("public_user_search", max_requests=120, window_seconds=60)
_RL_PUBLIC_TRADERS = rate_limit_dep("public_traders", max_requests=120, window_seconds=60)


def _begin_admin_op(op_name: Literal["sync", "reparse"], op_id: str | None = None) -> str:
    acquired, state = try_acquire_op(op_name, op_id=op_id)
    if not acquired:
        raise HTTPException(
            status_code=409,
            detail="已有同类任务正在后台执行，请稍候刷新状态查看，切勿重复提交",
        )
    return str(state["op_id"])


def _start_op_heartbeat_renewer(
    op_name: Literal["sync", "reparse"],
    op_id: str,
    interval_seconds: float = _OP_HEARTBEAT_RENEW_INTERVAL_SECONDS,
) -> tuple[threading.Event, threading.Thread]:
    stop_event = threading.Event()
    wait_interval = max(0.05, float(interval_seconds))

    def _loop() -> None:
        while not stop_event.wait(wait_interval):
            try:
                still_owner = renew_op_heartbeat(op_name, op_id)
                if not still_owner:
                    logger.warning("运维任务租约已被接管，停止续期: op=%s op_id=%s", op_name, op_id)
                    break
            except Exception:
                logger.warning("续期运维任务心跳失败: op=%s op_id=%s", op_name, op_id, exc_info=True)

    thread = threading.Thread(
        target=_loop,
        name=f"op-heartbeat-{op_name}-{op_id[:8]}",
        daemon=True,
    )
    thread.start()
    return stop_event, thread


def _supports_op_guard(fn: Any) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if "op_guard" in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def _finish_admin_op(
    op_name: Literal["sync", "reparse"],
    op_id: str,
    *,
    status: Literal["ok", "error"],
    message: str,
    result: dict[str, Any] | None = None,
) -> None:
    try:
        finish_op(op_name, op_id, status=status, message=message, result=result)
    except Exception:
        logger.exception("更新运维任务终态失败: op=%s op_id=%s", op_name, op_id)


def _get_admin_ops_status(
    sync_op_id: str | None = None,
    reparse_op_id: str | None = None,
) -> dict[str, dict[str, Any]]:
    return get_ops_status(sync_op_id=sync_op_id, reparse_op_id=reparse_op_id)


def _reset_admin_ops_state() -> None:
    reset_ops_state()


class ReadStatusBody(BaseModel):
    is_read: bool = True


class WatchlistCreateBody(BaseModel):
    target_type: str = Field(..., pattern="^(user|sku)$")
    target_value: str = Field(..., min_length=1, max_length=120)
    note: str = Field(default="", max_length=200)


class WatchlistImportBody(BaseModel):
    mode: Literal["merge", "replace"] = "merge"
    skus: list[str] | None = None
    users: list[str] | None = None


class AISettingsUpdateBody(BaseModel):
    enabled: bool = True
    base_url: str = ""
    api_key: str | None = None
    clear_api_key: bool = False
    model: str = ""
    timeout_seconds: float = 15.0
    json_mode: Literal["auto", "on", "off"] = "auto"
    max_calls_per_round: int = Field(default=20, ge=0, le=500)
    max_calls_per_day: int = Field(default=200, ge=0, le=50000)


class AITestBody(BaseModel):
    base_url: str | None = None
    api_key: str | None = None
    model: str | None = None
    timeout_seconds: float | None = None


class NotifySettingsUpdateBody(BaseModel):
    enabled: bool = False
    channels: dict[str, Any] = Field(default_factory=dict)
    rules: dict[str, Any] = Field(default_factory=dict)


class PriceTargetBody(BaseModel):
    sku_key: str = Field(min_length=1, max_length=100, pattern=r"^[^\s]+$")
    ceiling: float = Field(allow_inf_nan=False)


class NotifyTestBody(BaseModel):
    channel: str
    config: dict[str, Any] | None = None
    override_config: dict[str, Any] | None = None


class AdminSkuBody(BaseModel):
    sku_key: str
    label: str
    region: str = ""
    default_renew_price: float | None = None
    default_renew_currency: str | None = None
    default_billing_cycle: str | None = None
    patterns: list[str] = Field(default_factory=list)
    standalone_patterns: list[str] = Field(default_factory=list)
    negative_patterns: list[str] = Field(default_factory=list)


class AdminVendorCreateBody(BaseModel):
    vendor_id: str
    name: str
    display_name: str = ""
    priority: int = 2
    enabled: bool = True
    aliases: list[str] = Field(default_factory=list)
    skus: list[AdminSkuBody] = Field(default_factory=list)


class AdminVendorUpdateBody(BaseModel):
    name: str
    display_name: str = ""
    priority: int = 2
    enabled: bool = True
    aliases: list[str] = Field(default_factory=list)
    skus: list[AdminSkuBody] = Field(default_factory=list)


class VendorResetDefaultsBody(BaseModel):
    mode: Literal["merge", "replace"] = "merge"


class AdminReparseBody(BaseModel):
    allow_llm: bool = False
    is_demo: int = Field(default=0, ge=0, le=1)
    scope: Literal["all", "unknown", "general", "low_confidence", "missing_price"] = "all"
    days: int = Field(default=0, ge=0, le=3650)
    vendor: str | None = Field(default=None, max_length=64)
    limit: int = Field(default=0, ge=0, le=5000)


class AdminParserTestBody(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    description: str = Field(default="", max_length=10000)
    category: str = Field(default="trade", max_length=64)
    pub_date: str | None = Field(default=None, max_length=64)
    allow_llm: bool = False


class FxSettingsUpdateBody(BaseModel):
    rates: dict[str, Any] = Field(default_factory=dict)


class NonVpsKeywordsUpdateBody(BaseModel):
    keywords: list[Any] = Field(default_factory=list)


class DigestGenerateBody(BaseModel):
    period_type: Literal["daily", "weekly"] = "daily"
    mode: Literal["real", "demo"] | None = None
    is_demo: int | None = Field(default=None, ge=0, le=1)
    use_ai: bool = True
    anchor: Literal["auto", "latest_data"] = "auto"


class DigestSettingsUpdateBody(BaseModel):
    auto_daily_enabled: bool = False
    daily_hour: int = Field(default=21, ge=0, le=23)
    auto_weekly_enabled: bool = False
    weekly_weekday: int = Field(default=6, ge=0, le=6)
    weekly_hour: int = Field(default=21, ge=0, le=23)
    auto_use_ai: bool = True
    auto_push: bool = False


class RssSyncSettingsUpdateBody(BaseModel):
    enabled: StrictBool
    interval_seconds: StrictInt = Field(
        ...,
        ge=RSS_SYNC_MIN_INTERVAL_SECONDS,
        le=RSS_SYNC_MAX_INTERVAL_SECONDS,
    )


class RssSyncToggleBody(BaseModel):
    enabled: StrictBool


class RuntimeSettingsUpdateBody(BaseModel):
    median_window_days: StrictInt = Field(
        ...,
        ge=RUNTIME_MEDIAN_WINDOW_MIN_DAYS,
        le=RUNTIME_MEDIAN_WINDOW_MAX_DAYS,
    )
    rss_url: StrictStr = Field(..., min_length=1, max_length=RUNTIME_RSS_URL_MAX_LEN)
    display_timezone: StrictStr = Field(..., min_length=1, max_length=RUNTIME_TIMEZONE_MAX_LEN)
    session_ttl_hours: StrictInt = Field(
        ...,
        ge=RUNTIME_SESSION_TTL_MIN_HOURS,
        le=RUNTIME_SESSION_TTL_MAX_HOURS,
    )


class AdminLoginBody(BaseModel):
    username: str = Field(..., min_length=1, max_length=128)
    password: str = Field(..., min_length=1, max_length=256)


class AdminSetupBody(BaseModel):
    username: str = Field(..., min_length=1, max_length=128)
    password: str = Field(..., min_length=1, max_length=256)


class AdminChangePasswordBody(BaseModel):
    current_password: str | None = Field(default=None, max_length=256)
    new_password: str = Field(..., min_length=1, max_length=256)
    new_username: str | None = Field(default=None, max_length=128)


class ServiceModuleToggleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool = Field(...)


class ServiceRouteAccessUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    method: StrictStr = Field(..., min_length=1, max_length=16)
    path: StrictStr = Field(..., min_length=1, max_length=256)
    access_mode: Literal["public", "admin_only", "disabled"] | None = Field(...)


class ServiceAccessBulkUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    modules: dict[str, StrictBool] = Field(...)
    routes: dict[str, Literal["public", "admin_only", "disabled"] | None] = Field(...)


class AdminTradeRecordUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    post_id: StrictStr = Field(..., min_length=1, max_length=120)
    association_action: Literal["keep", "rebind", "unlink", "mark_non_vps"] = "keep"
    sku_key: str | None = Field(default=None, max_length=128)
    price_mode: Literal["premium", "residual_plus", "total", "unknown"] | None = None
    net_premium_cny: float | None = None
    ask_price_cny: float | None = None
    residual_value_cny: float | None = None
    direction: Literal["sell", "buy", "unknown"] | None = None
    trade_status: Literal["active", "closed"] | None = None
    manual_note: str | None = Field(default=None, max_length=300)

    @field_validator("post_id")
    @classmethod
    def _validate_post_id_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("post_id 不能为空白字符")
        return v

    @field_validator("net_premium_cny", "ask_price_cny", "residual_value_cny", mode="before")
    @classmethod
    def _reject_bool_or_non_finite(cls, v: Any) -> Any:
        if v is None:
            return None
        if isinstance(v, bool):
            raise ValueError("数值字段不能为布尔值")
        if isinstance(v, str):
            raise ValueError("数值字段必须是数字或 null")
        if isinstance(v, (int, float)):
            try:
                fval = float(v)
            except OverflowError:
                raise ValueError("数值字段超出合法数值范围") from None
            if not math.isfinite(fval):
                raise ValueError("数值字段不能为 NaN 或无穷大")
            if abs(fval) > 1_000_000.0:
                raise ValueError("数值字段超出合理范围")
        return v


class AdminTradeRecordResetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    post_id: StrictStr = Field(..., min_length=1, max_length=120)

    @field_validator("post_id")
    @classmethod
    def _validate_post_id_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("post_id 不能为空白字符")
        return v


_CSRF_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_LOCAL_SETUP_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_MUST_CHANGE_PASSWORD_ALLOWED_PATHS = {
    "/api/admin/auth/change-password",
    "/api/admin/auth/logout",
}


def _normalize_origin(raw: str | None) -> tuple[str, str, int] | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        return None
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return (scheme, hostname, port)


def _get_request_effective_origin(request: Request) -> tuple[str, str, int] | None:
    scheme = get_effective_request_scheme(request)
    host_header = ""
    if is_trusted_proxy_request(request):
        xfh = request.headers.get("x-forwarded-host", "")
        if xfh:
            host_header = xfh.split(",", 1)[0].strip()
    if not host_header:
        host_header = (request.headers.get("host") or request.url.netloc or "").strip()
    if not host_header:
        return None
    return _normalize_origin(f"{scheme}://{host_header}")


def _verify_request_origin(request: Request, *, allow_cors_whitelist: bool = True) -> None:
    """
    校验浏览器请求来源（Origin 优先，回退 Referer）：
    - 无 Origin 且无 Referer（非浏览器/纯客户端调用）放行；
    - 存在 Origin/Referer 时：格式非法（如 Origin: null）直接 403；
    - 合法来源须命中当前请求有效同源，或在 allow_cors_whitelist=True 时命中显式非 '*' 的 CORS 白名单。
    """
    origin_hdr = request.headers.get("origin")
    referer_hdr = request.headers.get("referer")
    candidate: tuple[str, str, int] | None = None

    if origin_hdr is not None and origin_hdr.strip() != "":
        candidate = _normalize_origin(origin_hdr)
        if candidate is None:
            raise HTTPException(status_code=403, detail="非法请求来源（CSRF 校验失败）")
    elif referer_hdr is not None and referer_hdr.strip() != "":
        candidate = _normalize_origin(referer_hdr)
        if candidate is None:
            raise HTTPException(status_code=403, detail="非法 Referer 来源（CSRF 校验失败）")

    if candidate is not None:
        allowed_origins: set[tuple[str, str, int]] = set()
        req_origin = _get_request_effective_origin(request)
        if req_origin is not None:
            allowed_origins.add(req_origin)
        if allow_cors_whitelist:
            for origin_item in get_cors_origins():
                if origin_item == "*":
                    continue
                norm = _normalize_origin(origin_item)
                if norm is not None:
                    allowed_origins.add(norm)
        if candidate not in allowed_origins:
            raise HTTPException(status_code=403, detail="跨源请求被拒绝（CSRF 校验失败）")


def _verify_cookie_csrf(request: Request, *, allow_cors_whitelist: bool = True) -> None:
    """
    对基于 Session Cookie 或本地免登初始化的非安全写请求执行 CSRF 校验：
    1. 强制要求自定义请求头 X-Requested-With: XMLHttpRequest；
    2. 若存在 Origin（或回退检查 Referer），执行同源（或可选显式白名单）校验。
    """
    x_req_with = (request.headers.get("x-requested-with") or "").strip().lower()
    if x_req_with != "xmlhttprequest":
        raise HTTPException(
            status_code=403,
            detail="缺少必要的 CSRF 防护请求头（X-Requested-With）",
        )
    _verify_request_origin(request, allow_cors_whitelist=allow_cors_whitelist)


def _verify_local_setup_host(request: Request) -> None:
    """
    防范本地免登模式下的 DNS 重绑定劫持：
    local_bypass 调用 /api/admin/auth/setup 时，请求目标主机必须为本机回环地址
    （localhost / 127.0.0.1 / ::1），或显式命中非 '*' 的 CORS_ALLOW_ORIGINS 完整源白名单。
    """
    req_origin = _get_request_effective_origin(request)
    if req_origin is None:
        raise HTTPException(
            status_code=403,
            detail="本地匿名初始化仅允许从本机回环地址访问，或请使用 ADMIN_TOKEN / admin_cli 初始化",
        )
    if req_origin[1] in _LOCAL_SETUP_LOOPBACK_HOSTS:
        return
    for origin_item in get_cors_origins():
        if origin_item == "*":
            continue
        norm = _normalize_origin(origin_item)
        if norm is not None and norm == req_origin:
            return
    raise HTTPException(
        status_code=403,
        detail="本地匿名初始化仅允许从本机回环地址访问，或请使用 ADMIN_TOKEN / admin_cli 初始化",
    )


def _set_admin_session_cookie(
    response: Response,
    request: Request,
    raw_token: str,
    *,
    ttl_hours: int | None = None,
) -> None:
    effective_ttl = ttl_hours if ttl_hours is not None else get_effective_session_ttl_hours()
    response.set_cookie(
        key=ADMIN_SESSION_COOKIE_NAME,
        value=raw_token,
        max_age=effective_ttl * 3600,
        path="/api",
        httponly=True,
        samesite="lax",
        secure=should_set_secure_cookie(request),
    )


def _clear_admin_session_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(
        key=ADMIN_SESSION_COOKIE_NAME,
        path="/api",
        httponly=True,
        samesite="lax",
        secure=should_set_secure_cookie(request),
    )


def _build_auth_status_payload(
    *,
    public_mode: bool,
    admin_token_configured: bool,
    admin_account_configured: bool,
    authenticated: bool,
    auth_method: Literal["session", "token", "local_bypass"] | None,
    username: str | None,
    must_change_password: bool = False,
) -> dict[str, Any]:
    can_setup_account = (not admin_account_configured) and (
        auth_method in ("token", "local_bypass")
    )
    return {
        "public_mode": public_mode,
        "admin_token_configured": admin_token_configured,
        "admin_account_configured": admin_account_configured,
        "authenticated": authenticated,
        "auth_method": auth_method,
        "username": username if authenticated else None,
        "can_setup_account": can_setup_account,
        "must_change_password": bool(must_change_password) if authenticated else False,
    }


def _extract_admin_token(
    x_admin_token: str | None = None,
    authorization: str | None = None,
) -> str:
    if authorization and authorization.lower().startswith("bearer "):
        tok = authorization[7:].strip()
        if tok:
            return tok
    return (x_admin_token or "").strip()


def _tokens_match(provided: str, expected: str) -> bool:
    """使用 UTF-8 字节定长比较，彻底避免非 ASCII 令牌在 compare_digest 抛 TypeError 导致 500。"""
    if not provided or not expected:
        return False
    return secrets.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def _safe_get_admin_account() -> dict[str, Any] | None:
    try:
        return get_admin_account()
    except (SQLAlchemyError, AdminStorageError) as exc:
        logger.warning("管理员鉴权查询账号失败（数据库暂不可用）: %s", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="管理服务数据库暂不可用，请稍后重试",
        ) from None


def _safe_get_admin_session(raw_cookie: str) -> dict[str, Any] | None:
    try:
        return get_admin_session(raw_cookie)
    except (SQLAlchemyError, AdminStorageError) as exc:
        logger.warning("管理员鉴权查询会话失败（数据库暂不可用）: %s", type(exc).__name__)
        raise HTTPException(
            status_code=503,
            detail="管理服务数据库暂不可用，请稍后重试",
        ) from None


def _require_admin(
    request: Request = None,  # type: ignore[assignment]
    x_admin_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> None:
    """
    统一管理员鉴权（适用于全部受保护管理与写接口：/api/admin/*、/api/sync、/api/demo*）：
    1. 已建管理员账号（无论 PUBLIC_MODE=0/1、无论是否配置 ADMIN_TOKEN）：必须认证，
       支持 ADMIN_TOKEN（Authorization: Bearer / X-Admin-Token）或有效 HttpOnly Session Cookie；
       - 普通受保护路由携带有效 Session Cookie 时免受同 IP 密码爆破 429 误封，且在残留无效 token 头时回退使用有效 Cookie；
       - POST /api/admin/auth/verify 严格校验 ADMIN_TOKEN，绝不回退到 Cookie；
       - Session Cookie 写请求强制执行 CSRF 校验。
    2. 未建管理员账号 + 配了 ADMIN_TOKEN：保持令牌鉴权（缺失或错误 401）。
    3. 未建管理员账号 + 无 ADMIN_TOKEN + PUBLIC_MODE=1：返回 403 禁用管理操作。
    4. 未建管理员账号 + 无 ADMIN_TOKEN + PUBLIC_MODE=0：本地免登录直通。
    """
    if request is not None and getattr(request.state, "admin_auth", None) is not None:
        return

    expected_token = get_admin_token()
    token_configured = bool(expected_token)
    account = _safe_get_admin_account()
    account_configured = account is not None

    if not account_configured and not token_configured:
        if is_public_mode():
            raise HTTPException(
                status_code=403,
                detail="公开模式未配置管理员账号或 ADMIN_TOKEN，管理操作已禁用",
            )
        if request is not None:
            request.state.admin_auth = {
                "auth_method": "local_bypass",
                "username": None,
            }
        return

    provided_token = _extract_admin_token(x_admin_token, authorization)
    raw_cookie = (
        (request.cookies.get(ADMIN_SESSION_COOKIE_NAME) or "").strip()
        if request is not None
        else ""
    )
    app_path = get_app_relative_path(request.scope) if request is not None else ""
    is_verify_endpoint = request is not None and app_path == "/api/admin/auth/verify"

    # /api/admin/auth/verify 专用于验证 ADMIN_TOKEN：
    # - 未传令牌但携带强制改密 Session Cookie 时，统一返回 403（不计入失败桶）；
    # - 其他情况严格校验令牌与防爆破桶，绝不以 Cookie 替代令牌验证。
    if is_verify_endpoint:
        if not provided_token and account_configured and raw_cookie:
            verify_session = _safe_get_admin_session(raw_cookie)
            if verify_session is not None and verify_session.get("must_change_password"):
                raise HTTPException(status_code=403, detail="首次登录必须先修改初始密码")
        check_admin_auth_rate_limit(request)
        if provided_token and token_configured and _tokens_match(provided_token, expected_token):
            request.state.admin_auth = {
                "auth_method": "token",
                "username": account["username"] if account is not None else None,
            }
            return
        record_admin_auth_failure(request)
        raise HTTPException(status_code=401, detail="管理员令牌无效或未提供")

    valid_session = (
        _safe_get_admin_session(raw_cookie) if (account_configured and raw_cookie) else None
    )

    # 1. 若同时携带了正确 ADMIN_TOKEN（且未因防爆破被封锁），优先按 token 鉴权（豁免 CSRF）
    if provided_token and token_configured and _tokens_match(provided_token, expected_token):
        if valid_session is None and request is not None:
            check_admin_auth_rate_limit(request)
        if request is not None:
            request.state.admin_auth = {
                "auth_method": "token",
                "username": account["username"] if account is not None else None,
            }
        return

    # 2. 若携带了有效 Session Cookie：免受同 IP 密码爆破 429 误封，且回退接管残留无效 token 头
    if valid_session is not None:
        if request is not None and request.method.upper() in _CSRF_UNSAFE_METHODS:
            _verify_cookie_csrf(request)
        if (
            valid_session.get("must_change_password")
            and request is not None
            and app_path not in _MUST_CHANGE_PASSWORD_ALLOWED_PATHS
        ):
            raise HTTPException(status_code=403, detail="首次登录必须先修改初始密码")
        if request is not None:
            request.state.admin_auth = {
                "auth_method": "session",
                "username": valid_session["username"],
            }
        return

    # 3. 未持有有效会话与有效令牌：检查共享防爆破桶并记录无效凭据失败
    if request is not None:
        check_admin_auth_rate_limit(request)
        if provided_token or raw_cookie:
            record_admin_auth_failure(request)

    if provided_token:
        raise HTTPException(status_code=401, detail="管理员令牌无效或未提供")
    if account_configured and raw_cookie:
        raise HTTPException(status_code=401, detail="管理员登录状态已失效，请重新登录")
    if account_configured:
        raise HTTPException(status_code=401, detail="请先在管理后台登录管理员账号")
    raise HTTPException(status_code=401, detail="管理员令牌无效或未提供")


# 统一别名，确保全项目所有受保护写接口与管理接口鉴权口径唯一
require_admin = _require_admin


def _is_request_admin_silent(request: Request) -> bool:
    """
    静默检测当前请求是否具备有效管理员身份：
    - 绝不触发防爆破计数、绝不抛出 401/403/429；
    - 供 GET /api/services/status 与 GET /api/watchlist 联动使用。
    """
    expected_token = get_admin_token()
    token_configured = bool(expected_token)
    try:
        account = get_admin_account()
    except (SQLAlchemyError, AdminStorageError):
        return False
    account_configured = account is not None

    if not account_configured and not token_configured:
        return not is_public_mode()

    provided_token = _extract_admin_token(
        request.headers.get("x-admin-token"),
        request.headers.get("authorization"),
    )
    if provided_token and token_configured and _tokens_match(provided_token, expected_token):
        return True

    raw_cookie = (request.cookies.get(ADMIN_SESSION_COOKIE_NAME) or "").strip()
    if account_configured and raw_cookie:
        try:
            valid_session = get_admin_session(raw_cookie)
        except (SQLAlchemyError, AdminStorageError):
            return False
        if valid_session is not None and not valid_session.get("must_change_password"):
            return True

    return False


def require_local_state_write(request: Request = None) -> None:  # type: ignore[assignment]
    """
    公开模式下本地状态写接口（预警已读 / 关注列表写操作）守卫：
    - PUBLIC_MODE=0：默认放行；
    - PUBLIC_MODE=1 且未在服务访问控制中心覆盖该路由：保持原有 403 行为（仅浏览器本地存储）；
    - PUBLIC_MODE=1 且管理员显式覆盖为 'public'：放行服务端写入；
    - PUBLIC_MODE=1 且管理员显式覆盖为 'admin_only'：ServiceAccessRoute 已完成管理员鉴权与 CSRF 校验，此处放行。
    """
    if not is_public_mode():
        return

    decision: RouteAccessDecision | None = (
        getattr(request.state, "service_access_decision", None) if request is not None else None
    )
    if decision is not None and decision.override_access in ("public", "admin_only"):
        if decision.override_access == "admin_only":
            # 双重兜底：确保一定已通过管理员鉴权
            if getattr(request.state, "admin_auth", None) is None:
                _require_admin(
                    request,
                    request.headers.get("x-admin-token"),
                    request.headers.get("authorization"),
                )
        return

    raise HTTPException(
        status_code=403,
        detail="公开模式不修改服务端全局状态，关注与已读状态仅保存在当前浏览器本地",
    )


_SCHEDULER_SIGNAL_LOCK = threading.Lock()
_scheduler_wakeup_event: asyncio.Event | None = None
_scheduler_event_loop: asyncio.AbstractEventLoop | None = None
_SCHEDULER_CONFIG_POLL_SECONDS = 5.0
_SCHEDULER_STANDBY_POLL_SECONDS = 15.0
_SCHEDULER_LEASE_TTL_SECONDS = 90.0
_SCHEDULER_DIGEST_INTERVAL_SECONDS = 60.0


def _notify_scheduler_config_changed() -> None:
    """线程安全地唤醒 Web 内置 RSS 调度器，使管理后台修改的配置立即热生效。"""
    with _SCHEDULER_SIGNAL_LOCK:
        event = _scheduler_wakeup_event
        loop = _scheduler_event_loop
    if event is None or loop is None or loop.is_closed():
        return
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    if running_loop is loop:
        event.set()
    else:
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:
            pass


def _compute_scheduler_wait(interval: int, consecutive_failures: int) -> int:
    if consecutive_failures <= 0:
        return max(1, int(interval))
    backoff = 10 * (2 ** min(consecutive_failures - 1, 4))
    return max(5, min(int(interval), int(backoff)))


async def _read_scheduler_rss_config(
    prev_cfg: tuple[bool, int] | None = None,
) -> tuple[Literal["ok", "error"], tuple[bool, int] | None]:
    try:
        state, cfg = await run_in_threadpool(read_rss_sync_settings_state)
        if state == "error" or cfg is None:
            return "error", prev_cfg
        enabled = bool(cfg["enabled"])
        interval = int(cfg["interval_seconds"])
        clamped = max(RSS_SYNC_MIN_INTERVAL_SECONDS, min(RSS_SYNC_MAX_INTERVAL_SECONDS, interval))
        return "ok", (enabled, clamped)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("读取 RSS 定时采集配置异常，沿用上次有效配置", exc_info=True)
        return "error", prev_cfg


async def _wait_stop_or_wakeup(
    stop_event: asyncio.Event,
    wakeup_event: asyncio.Event,
    timeout: float,
) -> Literal["stop", "wakeup", "timeout"]:
    if stop_event.is_set():
        return "stop"
    if wakeup_event.is_set():
        return "wakeup"
    if timeout <= 0:
        return "timeout"

    stop_task = asyncio.create_task(stop_event.wait())
    wake_task = asyncio.create_task(wakeup_event.wait())
    try:
        _done, pending = await asyncio.wait(
            {stop_task, wake_task},
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    except BaseException:
        stop_task.cancel()
        wake_task.cancel()
        await asyncio.gather(stop_task, wake_task, return_exceptions=True)
        raise

    if stop_event.is_set():
        return "stop"
    if wakeup_event.is_set():
        return "wakeup"
    return "timeout"


_ORIG_ACQUIRE_WEB_LEASE = acquire_or_renew_web_scheduler_lease


def _supports_kwarg(fn: Any, name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if name in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def _supports_lease_check(fn: Any) -> bool:
    return _supports_kwarg(fn, "lease_check")


def _acquire_web_lease_with_gen(
    owner_id: str,
    ttl_seconds: float,
    *,
    for_active_run: bool = False,
) -> tuple[bool, int | None]:
    if acquire_or_renew_web_scheduler_lease is not _ORIG_ACQUIRE_WEB_LEASE:
        ok = bool(acquire_or_renew_web_scheduler_lease(owner_id, ttl_seconds))
        return ok, (1 if ok else None)
    return acquire_or_renew_scheduler_lease_with_generation(
        owner_id,
        "web_scheduler",
        ttl_seconds=ttl_seconds,
        for_active_run=for_active_run,
    )


def _start_scheduler_lease_renewer(
    owner_id: str,
    *,
    expected_generation: int | None = None,
    ttl_seconds: float,
    renew_interval_seconds: float,
) -> tuple[threading.Event, threading.Event, threading.Thread]:
    """
    在 Web 内置调度器执行长耗时同步或简报期间，后台定期保活续约统一执行租约（for_active_run=True）：
    - 在途任务期间即使独立 Worker 刚上线，仍保活至本轮结束，杜绝与 Worker 重叠；
    - 仅当租约真正失权、过期或代次变更时才置位 lease_lost_event 并退出。
    """
    stop_event = threading.Event()
    lease_lost_event = threading.Event()
    wait_interval = max(0.02, float(renew_interval_seconds))

    def _loop() -> None:
        while not stop_event.wait(wait_interval):
            try:
                still_owner, renewed_gen = _acquire_web_lease_with_gen(
                    owner_id,
                    ttl_seconds,
                    for_active_run=True,
                )
                if not still_owner or (
                    expected_generation is not None and renewed_gen != expected_generation
                ):
                    lease_lost_event.set()
                    logger.info(
                        "Web 内置调度器任务执行期间租约已失权或代次变更，停止续约（%s）",
                        owner_id,
                    )
                    break
            except Exception:
                lease_lost_event.set()
                logger.warning("Web 内置调度器后台续约异常（%s）", owner_id, exc_info=True)
                break

    thread = threading.Thread(
        target=_loop,
        name=f"web-sched-lease-{owner_id[-8:]}",
        daemon=True,
    )
    thread.start()
    return stop_event, lease_lost_event, thread


async def _rss_scheduler_loop(
    stop_event: asyncio.Event,
    wakeup_event: asyncio.Event | None = None,
    *,
    poll_interval: float = _SCHEDULER_CONFIG_POLL_SECONDS,
    standby_interval: float = _SCHEDULER_STANDBY_POLL_SECONDS,
    lease_ttl_seconds: float = _SCHEDULER_LEASE_TTL_SECONDS,
    lease_renew_interval: float | None = None,
    digest_interval: float = _SCHEDULER_DIGEST_INTERVAL_SECONDS,
    owner_id: str | None = None,
    monotonic_fn: Any = time.monotonic,
) -> None:
    wake = wakeup_event if wakeup_event is not None else asyncio.Event()
    effective_owner_id = owner_id or f"web:{os.getpid()}:{secrets.token_hex(4)}"
    effective_poll = max(0.01, float(poll_interval))
    effective_standby = max(0.01, float(standby_interval))
    effective_lease_ttl = max(0.2, float(lease_ttl_seconds))
    effective_digest_interval = max(1.0, float(digest_interval))
    effective_lease_renew = (
        max(0.02, float(lease_renew_interval))
        if lease_renew_interval is not None
        else max(0.05, min(effective_lease_ttl / 3.0, 30.0))
    )

    last_logged_state: tuple[bool, int] | str | None = None
    last_valid_cfg: tuple[bool, int] | None = None
    consecutive_failures = 0
    holds_lease = False
    lease_generation: int | None = None
    last_lease_renew_at = -1e18
    last_digest_check_at: float | None = None

    async def _check_leadership(
        *, force_renew: bool = False
    ) -> Literal["leader", "external_worker", "lease_standby"]:
        nonlocal holds_lease, lease_generation, last_lease_renew_at
        worker_alive, _ = await run_in_threadpool(is_external_worker_alive)
        if worker_alive:
            if holds_lease:
                await run_in_threadpool(release_web_scheduler_lease, effective_owner_id)
                holds_lease = False
                lease_generation = None
            return "external_worker"

        now_real = time.monotonic()
        if (
            holds_lease
            and lease_generation is not None
            and not force_renew
            and (now_real - last_lease_renew_at) < effective_lease_renew
        ):
            return "leader"

        acquired, gen = await run_in_threadpool(
            _acquire_web_lease_with_gen,
            effective_owner_id,
            effective_lease_ttl,
            for_active_run=False,
        )
        holds_lease = bool(acquired and gen is not None)
        lease_generation = gen if holds_lease else None
        if holds_lease:
            last_lease_renew_at = now_real
            return "leader"
        # 锁内原子判定可能因独立 Worker 刚上线而返回 False
        worker_alive_after, _ = await run_in_threadpool(is_external_worker_alive)
        return "external_worker" if worker_alive_after else "lease_standby"

    async def _maybe_run_scheduled_digests() -> bool:
        nonlocal last_digest_check_at, holds_lease, lease_generation, last_lease_renew_at
        if not holds_lease or lease_generation is None:
            return False
        now_real = time.monotonic()
        if last_digest_check_at is not None and (now_real - last_digest_check_at) < effective_digest_interval:
            return True
        # 触发简报前复验统一执行租约，未持租约绝不执行
        digest_role = await _check_leadership(force_renew=True)
        if digest_role != "leader" or lease_generation is None:
            return False
        last_digest_check_at = now_real
        renew_stop, lease_lost, renew_thread = _start_scheduler_lease_renewer(
            effective_owner_id,
            expected_generation=lease_generation,
            ttl_seconds=effective_lease_ttl,
            renew_interval_seconds=effective_lease_renew,
        )
        try:
            from app.digest import maybe_run_scheduled_digests

            from app.notifier import check_asset_renewals
            await run_in_threadpool(check_asset_renewals)
            if not lease_lost.is_set():
                await run_in_threadpool(maybe_run_scheduled_digests)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Web 内置调度器定时简报检查异常（已隔离）", exc_info=True)
        finally:
            renew_stop.set()
            await run_in_threadpool(renew_thread.join, 1.0)
        if lease_lost.is_set():
            holds_lease = False
            lease_generation = None
            return False
        last_lease_renew_at = time.monotonic()
        return True

    try:
        while not stop_event.is_set():
            wake.clear()
            role = await _check_leadership(force_renew=True)
            if stop_event.is_set():
                return

            if role == "external_worker":
                consecutive_failures = 0
                if last_logged_state != "external_worker":
                    logger.info("检测到活跃独立 Worker 进程，Web 内置调度器自动退让并待命")
                    last_logged_state = "external_worker"
                await _wait_stop_or_wakeup(stop_event, wake, effective_standby)
                continue

            if role == "lease_standby":
                consecutive_failures = 0
                if last_logged_state != "lease_standby":
                    logger.info("已有其他 Web 进程持有内置调度器租约，当前进程保持待命（%s）", effective_owner_id)
                    last_logged_state = "lease_standby"
                await _wait_stop_or_wakeup(stop_event, wake, effective_standby)
                continue

            read_status, effective_cfg = await _read_scheduler_rss_config(last_valid_cfg)
            if stop_event.is_set():
                return

            if effective_cfg is None:
                # 首次冷启动即遇配置读取异常：保守暂不启动自动采集，等待下次轮询或唤醒重试
                consecutive_failures = 0
                if last_logged_state != "cold_error":
                    logger.warning("RSS 后台定时同步首次读取配置失败，暂不启动自动采集，等待配置恢复")
                    last_logged_state = "cold_error"
                await _maybe_run_scheduled_digests()
                await _wait_stop_or_wakeup(stop_event, wake, effective_poll)
                continue

            if read_status == "ok":
                last_valid_cfg = effective_cfg
            enabled, interval = effective_cfg

            if last_logged_state != (enabled, interval):
                if enabled:
                    if not isinstance(last_logged_state, tuple):
                        logger.info("RSS 后台定时同步已启动，间隔 %s 秒", interval)
                    elif not last_logged_state[0]:
                        logger.info("RSS 后台定时同步已恢复运行，当前间隔 %s 秒", interval)
                    else:
                        logger.info(
                            "RSS 后台定时同步间隔已热更新：%s 秒 -> %s 秒",
                            last_logged_state[1],
                            interval,
                        )
                else:
                    logger.info("RSS 后台定时同步已暂停（管理后台已关闭自动采集），等待重新启用")
                last_logged_state = (enabled, interval)

            if not enabled:
                consecutive_failures = 0
                await _maybe_run_scheduled_digests()
                await _wait_stop_or_wakeup(stop_event, wake, effective_poll)
                continue

            # 派发前复验：读取配置后、调用 sync_rss_once 前最后一刻再次确认仍持有有效执行租约
            pre_dispatch_role = await _check_leadership(force_renew=True)
            if stop_event.is_set():
                return
            if pre_dispatch_role != "leader" or lease_generation is None:
                consecutive_failures = 0
                continue

            active_gen = lease_generation
            renew_stop, lease_lost, renew_thread = _start_scheduler_lease_renewer(
                effective_owner_id,
                expected_generation=active_gen,
                ttl_seconds=effective_lease_ttl,
                renew_interval_seconds=effective_lease_renew,
            )
            try:
                sync_kwargs: dict[str, Any] = {}
                if _supports_kwarg(sync_rss_once, "lease_check"):
                    sync_kwargs["lease_check"] = lambda: not lease_lost.is_set()
                if _supports_kwarg(sync_rss_once, "scheduler_lease"):
                    sync_kwargs["scheduler_lease"] = (effective_owner_id, active_gen)
                result = await run_in_threadpool(sync_rss_once, **sync_kwargs)
                if isinstance(result, dict) and result.get("lease_lost"):
                    lease_lost.set()
                elif isinstance(result, dict) and result.get("status") == "ok":
                    consecutive_failures = 0
                else:
                    consecutive_failures += 1
            except asyncio.CancelledError:
                raise
            except Exception:
                consecutive_failures += 1
                logger.exception("RSS 后台定时同步发生未捕获异常，将退避后继续运行")
            finally:
                renew_stop.set()
                await run_in_threadpool(renew_thread.join, 1.0)

            if stop_event.is_set():
                return
            if lease_lost.is_set():
                holds_lease = False
                lease_generation = None
                consecutive_failures = 0
                continue

            post_role = await _check_leadership(force_renew=True)
            if post_role != "leader":
                continue
            still_leader = await _maybe_run_scheduled_digests()
            if not still_leader:
                continue

            round_finished_at = float(monotonic_fn())
            wait_seconds = _compute_scheduler_wait(interval, consecutive_failures)
            if consecutive_failures > 0:
                logger.warning(
                    "RSS 后台同步连续失败 %s 次，将在 %s 秒后重试",
                    consecutive_failures,
                    wait_seconds,
                )

            while not stop_event.is_set():
                elapsed = float(monotonic_fn()) - round_finished_at
                remaining = wait_seconds - elapsed
                if remaining <= 0:
                    break

                sleep_slice = min(effective_poll, remaining)
                reason = await _wait_stop_or_wakeup(stop_event, wake, sleep_slice)
                if reason == "stop":
                    return

                wake.clear()
                role = await _check_leadership()
                if stop_event.is_set():
                    return
                if role != "leader":
                    break

                still_leader = await _maybe_run_scheduled_digests()
                if stop_event.is_set():
                    return
                if not still_leader:
                    break

                poll_status, polled_cfg = await _read_scheduler_rss_config(last_valid_cfg)
                if stop_event.is_set():
                    return
                if poll_status != "ok" or polled_cfg is None:
                    continue

                last_valid_cfg = polled_cfg
                new_enabled, new_interval = polled_cfg

                if not new_enabled:
                    if last_logged_state != (new_enabled, new_interval):
                        logger.info("RSS 后台定时同步已暂停（管理后台已关闭自动采集），等待重新启用")
                        last_logged_state = (new_enabled, new_interval)
                    consecutive_failures = 0
                    break

                if new_interval != interval:
                    if last_logged_state != (new_enabled, new_interval):
                        logger.info(
                            "RSS 后台定时同步间隔已热更新：%s 秒 -> %s 秒",
                            interval,
                            new_interval,
                        )
                        last_logged_state = (new_enabled, new_interval)
                    interval = new_interval
                    wait_seconds = _compute_scheduler_wait(interval, consecutive_failures)
    finally:
        if holds_lease:
            try:
                release_web_scheduler_lease(effective_owner_id)
            except Exception:
                pass


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _scheduler_wakeup_event, _scheduler_event_loop
    configure_logging()
    init_db(retries=10, retry_delay=1.5)
    bootstrap_admin_from_env()
    stop_event = asyncio.Event()
    wakeup_event = asyncio.Event()
    running_loop = asyncio.get_running_loop()
    with _SCHEDULER_SIGNAL_LOCK:
        _scheduler_wakeup_event = wakeup_event
        _scheduler_event_loop = running_loop
    scheduler_task: asyncio.Task[None] | None = None
    scheduler_owner_id: str | None = None
    if is_scheduler_enabled():
        scheduler_owner_id = f"web:{os.getpid()}:{secrets.token_hex(4)}"
        # 启动阶段同步预抢占一次租约，确保首个状态请求即可准确反映有效执行权（若有活跃 Worker 则自动退让）
        try:
            await run_in_threadpool(
                acquire_or_renew_web_scheduler_lease,
                scheduler_owner_id,
                _SCHEDULER_LEASE_TTL_SECONDS,
            )
        except Exception:
            pass
        scheduler_task = asyncio.create_task(
            _rss_scheduler_loop(stop_event, wakeup_event, owner_id=scheduler_owner_id)
        )
    try:
        yield
    finally:
        stop_event.set()
        wakeup_event.set()
        with _SCHEDULER_SIGNAL_LOCK:
            if _scheduler_wakeup_event is wakeup_event:
                _scheduler_wakeup_event = None
                _scheduler_event_loop = None
        if scheduler_task is not None:
            scheduler_task.cancel()
            try:
                await scheduler_task
            except asyncio.CancelledError:
                pass
        if scheduler_owner_id is not None:
            try:
                await run_in_threadpool(release_web_scheduler_lease, scheduler_owner_id)
            except Exception:
                pass
        close_llm_client()
        dispose_all_engines()


def _parse_min_revision_query(request: Request) -> int | None:
    raw = request.query_params.get("min_revision")
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned or not cleaned.isdigit():
        return None
    try:
        val = int(cleaned)
    except ValueError:
        return None
    return val if val >= 0 else None


class ServiceAccessRoute(APIRoute):
    """
    基于已匹配 FastAPI 路由模板（self.path）的动态服务访问控制拦截器：
    - 规避路径参数编码/路径穿越绕过；
    - 优先解析合法非负 min_revision 并刷新策略快照挂载到 request.state，确保守卫与业务处理共用同一份快照；
    - 强制执行模块启停、单接口停用与动态 admin_only 鉴权，并作为强管路由的纵深鉴权兜底；
    - protected 语义仅跳过模块/单路由停用策略，绝不跳过管理员鉴权；
    - 依托 request.state.admin_auth 与内层中间件及 Depends(_require_admin) 幂等协同，避免防爆破计数翻倍。
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original_route_handler = super().get_route_handler()
        route_path = self.path

        async def custom_route_handler(request: Request) -> Response:
            method = request.method.upper()
            if not route_path.startswith("/api/"):
                return await original_route_handler(request)

            is_forced_admin = is_forced_admin_request(method, route_path)
            if method == "OPTIONS" and not is_forced_admin:
                return await original_route_handler(request)

            min_rev = _parse_min_revision_query(request)

            if is_static_protected_route(method, route_path):
                if route_path == "/api/services/status" and min_rev is not None:
                    snapshot = await run_in_threadpool(
                        get_service_access_snapshot, min_revision=min_rev
                    )
                    if not snapshot.revision_known or snapshot.revision < min_rev:
                        return JSONResponse(
                            status_code=503,
                            content={
                                "detail": "服务策略版本正在跨进程同步，请稍后重试",
                                "error_code": "service_policy_revision_pending",
                                "current_revision": snapshot.revision if snapshot.revision_known else 0,
                                "required_revision": min_rev,
                            },
                            headers={"Cache-Control": "no-store", "Retry-After": "1"},
                        )
                    request.state.service_access_snapshot = snapshot
                if is_forced_admin and getattr(request.state, "admin_auth", None) is None:
                    await run_in_threadpool(
                        _require_admin,
                        request,
                        request.headers.get("x-admin-token"),
                        request.headers.get("authorization"),
                    )
                return await original_route_handler(request)

            snapshot = await run_in_threadpool(
                get_service_access_snapshot, min_revision=min_rev
            )
            if min_rev is not None and (not snapshot.revision_known or snapshot.revision < min_rev):
                return JSONResponse(
                    status_code=503,
                    content={
                        "detail": "服务策略版本正在跨进程同步，请稍后重试",
                        "error_code": "service_policy_revision_pending",
                        "current_revision": snapshot.revision if snapshot.revision_known else 0,
                        "required_revision": min_rev,
                    },
                    headers={"Cache-Control": "no-store", "Retry-After": "1"},
                )

            request.state.service_access_snapshot = snapshot
            decision = evaluate_route_access(method, route_path, snapshot=snapshot)
            request.state.service_access_decision = decision

            if decision.protected:
                if (
                    decision.effective_access == "admin_only" or is_forced_admin
                ) and getattr(request.state, "admin_auth", None) is None:
                    await run_in_threadpool(
                        _require_admin,
                        request,
                        request.headers.get("x-admin-token"),
                        request.headers.get("authorization"),
                    )
                return await original_route_handler(request)

            if not decision.module_enabled:
                return JSONResponse(
                    status_code=503,
                    content={
                        "detail": f"服务模块「{decision.module_label}」已被管理员临时停用",
                        "error_code": "service_module_disabled",
                        "module_id": decision.module_id,
                    },
                )

            if decision.effective_access == "disabled":
                return JSONResponse(
                    status_code=503,
                    content={
                        "detail": f"接口「{decision.route_label}」已被管理员临时停用",
                        "error_code": "service_route_disabled",
                        "module_id": decision.module_id,
                    },
                )

            if (
                decision.effective_access == "admin_only" or is_forced_admin
            ) and getattr(request.state, "admin_auth", None) is None:
                await run_in_threadpool(
                    _require_admin,
                    request,
                    request.headers.get("x-admin-token"),
                    request.headers.get("authorization"),
                )

            return await original_route_handler(request)

        return custom_route_handler


def _build_fastapi_doc_kwargs(public_mode: bool | None = None) -> dict[str, str | None]:
    effective_public = is_public_mode() if public_mode is None else bool(public_mode)
    if effective_public:
        return {
            "docs_url": None,
            "redoc_url": None,
            "openapi_url": None,
        }
    return {
        "docs_url": "/docs",
        "redoc_url": "/redoc",
        "openapi_url": "/openapi.json",
    }


app = FastAPI(
    title="VPS 行情雷达 API",
    version="0.2.0",
    lifespan=lifespan,
    **_build_fastapi_doc_kwargs(),
)
app.router.route_class = ServiceAccessRoute


# Starlette 中间件按注册顺序 LIFO 包裹请求：
# 注册顺序为：内层守卫 -> 中层 CORSMiddleware -> 外层管理响应头；
# 运行时顺序为：外层管理响应头 -> 中层 CORSMiddleware -> 内层守卫 -> Router。
@app.middleware("http")
async def _admin_fail_closed_guard_middleware(request: Request, call_next):
    app_rel_path = get_app_relative_path(request.scope)

    if is_public_mode() and is_public_mode_disabled_doc_path(app_rel_path):
        return JSONResponse(status_code=404, content={"detail": "Not Found"})

    is_admin_scope = is_forced_admin_path(app_rel_path)

    if is_forced_admin_request(request.method, app_rel_path):
        try:
            await run_in_threadpool(
                _require_admin,
                request,
                request.headers.get("x-admin-token"),
                request.headers.get("authorization"),
            )
            auth_ctx = getattr(request.state, "admin_auth", None)
            if (
                request.method.upper() in _CSRF_UNSAFE_METHODS
                and isinstance(auth_ctx, dict)
                and auth_ctx.get("auth_method") == "session"
            ):
                # 完整接收请求体后在进入路由与业务逻辑前重新核验 Session 有效性，
                # 避免慢请求体接收窗口内会话被吊销或过期后复用旧 Cookie 授权执行写操作。
                await request.body()
                request.state.admin_auth = None
                await run_in_threadpool(
                    _require_admin,
                    request,
                    request.headers.get("x-admin-token"),
                    request.headers.get("authorization"),
                )
        except ClientDisconnect:
            return Response(status_code=499)
        except HTTPException as exc:
            headers = dict(exc.headers) if exc.headers else None
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail},
                headers=headers,
            )
        except Exception:
            logger.exception("管理员统一鉴权守卫发生未捕获异常: %s %s", request.method, app_rel_path)
            return JSONResponse(
                status_code=500,
                content={"detail": "管理服务内部异常，请稍后重试"},
            )

    if not is_admin_scope:
        return await call_next(request)

    try:
        return await call_next(request)
    except Exception:
        logger.exception("管理接口发生未捕获异常: %s %s", request.method, app_rel_path)
        return JSONResponse(
            status_code=500,
            content={"detail": "管理服务内部异常，请稍后重试"},
        )


cors_origins = get_cors_origins()
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=False if cors_origins == ["*"] else True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)


@app.exception_handler(RequestValidationError)
async def _sanitized_validation_exception_handler(
    request: Request,
    exc: RequestValidationError,
):
    """对 /api/admin/auth/* 的 422 校验错误脱敏，并防止 input 含 NaN/Inf 时 Starlette JSONResponse 抛 500。"""
    if get_app_relative_path(request.scope).startswith("/api/admin/auth/"):
        sanitized_errors = [
            {
                "loc": list(err.get("loc", ())),
                "msg": str(err.get("msg", "参数校验失败")),
                "type": str(err.get("type", "value_error")),
            }
            for err in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={"detail": sanitized_errors},
            headers={"Cache-Control": "private, no-store"},
        )
    try:
        return await request_validation_exception_handler(request, exc)
    except ValueError:
        sanitized_errors = [
            {
                "loc": list(err.get("loc", ())),
                "msg": str(err.get("msg", "参数校验失败")),
                "type": str(err.get("type", "value_error")),
            }
            for err in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": sanitized_errors})


@app.middleware("http")
async def _admin_no_store_middleware(request: Request, call_next):
    app_rel_path = get_app_relative_path(request.scope)
    if not is_forced_admin_path(app_rel_path):
        return await call_next(request)
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("管理接口响应管道发生未捕获异常: %s %s", request.method, app_rel_path)
        return JSONResponse(
            status_code=500,
            content={"detail": "管理服务内部异常，请稍后重试"},
            headers={"Cache-Control": "private, no-store"},
        )
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _db_backend_label() -> str:
    url = get_database_url()
    return "postgresql" if url.startswith("postgresql") else "sqlite"


def _sanitize_sync_meta(sync_info: dict[str, Any] | None) -> dict[str, Any] | None:
    if sync_info is None:
        return None
    if is_public_mode() and sync_info.get("error_message"):
        sanitized = dict(sync_info)
        sanitized["error_message"] = PUBLIC_SYNC_ERROR_PLACEHOLDER
        return sanitized
    return sync_info


@app.get("/api/healthz")
def api_healthz():
    try:
        with get_conn() as conn:
            conn.execute(text("SELECT 1")).scalar_one()
    except Exception:
        logger.exception("健康探针 /api/healthz 数据库连通性检测失败")
        return JSONResponse(
            status_code=503,
            content={"status": "error", "detail": "database unavailable"},
        )
    return {"status": "ok"}


@app.get("/api/health")
def api_health():
    try:
        llm_cfg = get_effective_ai_config()
        rss_cfg = get_rss_sync_settings()
        with get_conn() as conn:
            sync_row = conn.execute(select(sync_meta).where(sync_meta.c.id == 1)).mappings().first()
            real_cnt = int(
                conn.execute(select(func.count()).select_from(raw_posts).where(raw_posts.c.is_demo == 0)).scalar_one()
            )
            demo_cnt = int(
                conn.execute(select(func.count()).select_from(raw_posts).where(raw_posts.c.is_demo == 1)).scalar_one()
            )
    except Exception:
        logger.exception("健康检查 /api/health 数据库查询失败")
        return JSONResponse(
            status_code=503,
            content={"status": "error", "detail": "database unavailable"},
        )
    sync_info = _sanitize_sync_meta(dict(sync_row) if sync_row else None)
    return {
        "status": "ok",
        "db_backend": _db_backend_label(),
        "public_mode": is_public_mode(),
        "llm_enabled": bool(llm_cfg["enabled"]),
        "llm_model": llm_cfg["model"] if llm_cfg["enabled"] else None,
        "scheduler_enabled": is_scheduler_enabled(),
        "sync_interval_seconds": int(rss_cfg["interval_seconds"]),
        "rss_sync_enabled": bool(rss_cfg["enabled"]),
        "sync_meta": sync_info,
        "counts": {"real_posts": real_cnt, "demo_posts": demo_cnt},
    }


@app.get("/api/services/status")
def api_services_status(
    request: Request,
    response: Response,
    min_revision: int | None = Query(default=None, ge=0),
) -> dict[str, Any]:
    """
    公开只读服务可用性探针（永久受保护不可停用）：
    静默判定当前请求是否具备管理员身份，绝不在无效凭证时写防爆破计数或抛 401。
    支持 min_revision 参数在跨 Worker 策略写入后强制直读最新数据库修订。
    """
    response.headers["Cache-Control"] = "no-store"
    is_admin = _is_request_admin_silent(request)
    snapshot = getattr(request.state, "service_access_snapshot", None)
    return get_public_services_status(
        is_admin=is_admin,
        min_revision=min_revision,
        snapshot=snapshot,
    )


@app.get("/api/overview")
def api_overview(
    request: Request,
    response: Response,
    mode: str = Query("all", pattern="^(all|real|demo)$"),
) -> dict[str, Any]:
    public = is_public_mode()
    effective_mode = "real" if public and mode == "all" else mode
    is_admin = _is_request_admin_silent(request)
    snapshot = getattr(request.state, "service_access_snapshot", None)
    use_server_alerts, alerts_identity_sensitive = resolve_alerts_read_view(
        is_admin=is_admin,
        snapshot=snapshot,
    )
    if alerts_identity_sensitive:
        response.headers["Cache-Control"] = "no-store"
    cat_rev = get_persisted_catalog_revision()
    tr_rev = get_persisted_trade_records_revision()
    alerts_rev = get_persisted_alerts_read_revision() if use_server_alerts else 0
    rt_cfg = get_effective_runtime_settings()
    mw_days = int(rt_cfg["median_window_days"])
    tz_name = str(rt_cfg["display_timezone"])
    # 跨午夜即使缓存未过期，也应立即切换七日窗口。
    day = datetime.now(rt_cfg["display_tz"]).date().isoformat()
    cache_key = (
        f"overview:{effective_mode}:{public}:{day}:sa={int(use_server_alerts)}:"
        f"ar={alerts_rev}:rev={cat_rev}:tr={tr_rev}:mw={mw_days}:tz={tz_name}"
    )

    def _load() -> dict[str, Any]:
        llm_cfg = get_effective_ai_config()
        with get_conn() as conn:
            data = get_overview(
                conn,
                mode=effective_mode,
                public_mode=not use_server_alerts,
                runtime_settings=rt_cfg,
            )
        data["sync_meta"] = _sanitize_sync_meta(data.get("sync_meta"))
        data["llm_enabled"] = bool(llm_cfg["enabled"])
        data["llm_model"] = llm_cfg["model"] if llm_cfg["enabled"] else None
        data["public_mode"] = public
        data["db_backend"] = _db_backend_label()
        return data

    cached = api_cache.get_or_set(cache_key, _load)
    rss_cfg = get_rss_sync_settings()
    return {
        **cached,
        "sync_interval_seconds": int(rss_cfg["interval_seconds"]),
        "rss_sync_enabled": bool(rss_cfg["enabled"]),
    }


@app.post("/api/sync", dependencies=[Depends(require_admin)])
async def api_sync(x_operation_id: str | None = Header(default=None)) -> dict[str, Any]:
    op_id = await run_in_threadpool(_begin_admin_op, "sync", x_operation_id)
    hb_stop, hb_thread = _start_op_heartbeat_renewer("sync", op_id)
    op_status: Literal["ok", "error"] = "error"
    op_message = "RSS 同步异常"
    op_result: dict[str, Any] | None = None
    try:
        if _supports_op_guard(sync_rss_once):
            result = await run_in_threadpool(sync_rss_once, op_guard=("sync", op_id))
        else:
            result = await run_in_threadpool(sync_rss_once)
        if is_public_mode() and isinstance(result, dict) and result.get("status") == "error" and result.get("error"):
            result = {**result, "error": PUBLIC_SYNC_ERROR_PLACEHOLDER}
        if isinstance(result, dict):
            result = {**result, "op_id": op_id}
        if isinstance(result, dict) and result.get("lease_lost"):
            op_status = "error"
            op_message = "RSS 同步任务租约已失效，已跳过陈旧写回。"
        elif isinstance(result, dict) and result.get("status") == "ok":
            op_status = "ok"
            op_message = (
                f"RSS 同步完成：拉取 {result.get('fetched', 0)} 帖，"
                f"新增 {result.get('added', 0)} 帖，解析交易 {result.get('parsed_trades', 0)} 条。"
            )
        else:
            err_text = (result.get("error") if isinstance(result, dict) else None) or "请检查服务端日志"
            op_status = "error"
            op_message = f"RSS 同步失败：{err_text}"
        op_result = dict(result) if isinstance(result, dict) else None
        return result
    except Exception as exc:
        op_status = "error"
        op_message = PUBLIC_SYNC_ERROR_PLACEHOLDER if is_public_mode() else f"RSS 同步异常：{exc}"
        raise
    finally:
        hb_stop.set()
        await run_in_threadpool(hb_thread.join, 2.0)
        await run_in_threadpool(
            _finish_admin_op,
            "sync",
            op_id,
            status=op_status,
            message=op_message,
            result=op_result,
        )


@app.post("/api/demo/load", dependencies=[Depends(require_admin)])
def api_demo_load() -> dict[str, Any]:
    stats = load_demo_data()
    return {"status": "ok", **stats}


@app.delete("/api/demo", dependencies=[Depends(require_admin)])
def api_demo_clear() -> dict[str, Any]:
    stats = clear_demo_data()
    return {"status": "ok", **stats}


_CALCULATOR_BILLING_CYCLES = [
    {"key": "monthly", "label": "月付", "days": 30},
    {"key": "quarterly", "label": "季付", "days": 90},
    {"key": "semi_annual", "label": "半年付", "days": 180},
    {"key": "yearly", "label": "年付", "days": 365},
    {"key": "biennial", "label": "两年付", "days": 730},
    {"key": "triennial", "label": "三年付", "days": 1095},
]


class AssetBody(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    id: str | None = Field(None, pattern=r"^[a-f0-9]{32}$")
    name: str = Field(min_length=1, max_length=80)
    sku_key: str = Field(min_length=1, max_length=128)
    cost: float = Field(ge=0, le=100000000, allow_inf_nan=False)
    renew_price: float = Field(gt=0, le=100000000, allow_inf_nan=False)
    renew_currency: Literal["CNY", "USD", "CAD", "EUR", "HKD", "JPY"]
    billing_cycle: Literal["monthly", "quarterly", "semi_annual", "yearly", "biennial", "triennial"]
    expire_date: date
    remind: StrictBool = False


@app.get("/api/admin/assets", dependencies=[Depends(_require_admin)])
def api_assets(response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "private, no-store"
    with get_conn() as conn:
        rows = conn.execute(select(owned_assets).order_by(owned_assets.c.expire_date)).mappings()
        items = [{**r, "remind": bool(r["remind"])} for r in rows]
    runner = get_scheduler_runtime_status().get("effective_runner")
    return {"items": items, "channels": renewal_channels_ready(),
            "scheduler": runner in ("external_worker", "web_scheduler")}


@app.put("/api/admin/assets", dependencies=[Depends(_require_admin)])
def api_save_asset(body: AssetBody) -> dict[str, str]:
    fields = body.model_dump(mode="json", exclude={"id"})
    fields["remind"] = int(body.remind)
    asset_id = body.id or secrets.token_hex(16)
    with get_write_conn(lock_id=ADVISORY_LOCK_ADMIN) as conn:
        if body.id:
            result = conn.execute(owned_assets.update().where(owned_assets.c.id == asset_id).values(**fields))
            if not result.rowcount:
                raise HTTPException(404, "资产已不存在，请刷新")
        else:
            conn.execute(owned_assets.insert().values(id=asset_id, **fields))
    return {"id": asset_id}


@app.delete("/api/admin/assets/{asset_id}", dependencies=[Depends(_require_admin)])
def api_remove_asset(asset_id: str) -> dict[str, bool]:
    with get_write_conn(lock_id=ADVISORY_LOCK_ADMIN) as conn:
        conn.execute(delete(owned_assets).where(owned_assets.c.id == asset_id))
    return {"ok": True}


@app.get("/api/calculator/meta")
def api_calculator_meta() -> dict[str, Any]:
    public = is_public_mode()
    cat_rev = get_persisted_catalog_revision()
    cache_key = f"calc_meta:{public}:rev={cat_rev}"

    def _load() -> dict[str, Any]:
        fx_detail = get_fx_settings_detail()
        catalog = load_vendor_catalog(include_disabled=False)
        vendors = sorted(
            catalog.get("vendors", []),
            key=lambda v: (int(v.get("priority", 2)), str(v.get("name") or "")),
        )
        sku_presets: list[dict[str, Any]] = []
        for v in vendors:
            vname = str(v.get("name") or "")
            for s in v.get("skus", []):
                sk = str(s.get("sku_key") or "").strip()
                if not sk or sk == "unknown" or sk.endswith(":general"):
                    continue
                sku_presets.append(
                    {
                        "sku_key": sk,
                        "vendor": vname,
                        "label": str(s.get("label") or sk),
                        "region": str(s.get("region") or ""),
                        "default_renew_price": s.get("default_renew_price"),
                        "default_renew_currency": s.get("default_renew_currency"),
                        "default_billing_cycle": s.get("default_billing_cycle"),
                    }
                )
        return {
            "fx_rates": fx_detail["rates"],
            "fx_source": fx_detail["source"],
            "fx_updated_at": fx_detail["updated_at"],
            "billing_cycles": list(_CALCULATOR_BILLING_CYCLES),
            "sku_presets": sku_presets,
        }

    return api_cache.get_or_set(
        cache_key,
        _load,
        cache_if=lambda d: d.get("fx_source") != "error",
    )


@app.get("/api/vendors")
def api_vendors() -> dict[str, Any]:
    catalog = load_vendor_catalog(include_disabled=False)
    vendors = [
        {
            "id": v["id"],
            "name": v["name"],
            "display_name": v.get("display_name", v["name"]),
            "priority": v.get("priority", 2),
            "sku_count": len(v.get("skus", [])),
        }
        for v in catalog.get("vendors", [])
    ]
    vendors.sort(key=lambda x: (x["priority"], x["name"]))
    return {"vendors": vendors}


# ==================== 管理后台接口 ====================


@app.get("/api/admin/auth/status")
def api_admin_auth_status(
    request: Request,
    x_admin_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """
    登录页所需的公开只读认证状态探针：
    - 未认证时绝不泄露管理员用户名、令牌或服务端敏感配置；
    - 携带有效 Session Cookie 时免受同 IP 密码爆破 429 误封，且可在残留无效 token 头时回退识别有效会话；
    - 携带无效令牌或无效 Session Cookie 且无有效会话时，与 _require_admin 共享同一防爆破失败限流桶。
    """
    public = is_public_mode()
    expected_token = get_admin_token()
    token_configured = bool(expected_token)
    account = _safe_get_admin_account()
    account_configured = account is not None

    authenticated = False
    auth_method: Literal["session", "token", "local_bypass"] | None = None
    username: str | None = None
    must_change = False

    if not account_configured and not token_configured:
        if not public:
            authenticated = True
            auth_method = "local_bypass"
    else:
        provided_token = _extract_admin_token(x_admin_token, authorization)
        raw_cookie = (request.cookies.get(ADMIN_SESSION_COOKIE_NAME) or "").strip()
        valid_session = (
            _safe_get_admin_session(raw_cookie) if (account_configured and raw_cookie) else None
        )

        if provided_token and token_configured and _tokens_match(provided_token, expected_token):
            if valid_session is None:
                check_admin_auth_rate_limit(request)
            authenticated = True
            auth_method = "token"
            username = account["username"] if account is not None else None
            must_change = bool(account["must_change_password"]) if account is not None else False
        elif valid_session is not None:
            authenticated = True
            auth_method = "session"
            username = valid_session["username"]
            must_change = bool(valid_session.get("must_change_password", False))
        elif provided_token or (account_configured and raw_cookie):
            check_admin_auth_rate_limit(request)
            record_admin_auth_failure(request)

    return _build_auth_status_payload(
        public_mode=public,
        admin_token_configured=token_configured,
        admin_account_configured=account_configured,
        authenticated=authenticated,
        auth_method=auth_method,
        username=username if authenticated else None,
        must_change_password=must_change if authenticated else False,
    )


@app.post(
    "/api/admin/auth/verify",
    dependencies=[Depends(_require_admin)],
)
def api_admin_auth_verify() -> dict[str, Any]:
    return {"authenticated": True}


@app.post("/api/admin/auth/login")
def api_admin_auth_login(
    body: AdminLoginBody,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    _verify_request_origin(request, allow_cors_whitelist=True)
    check_admin_auth_rate_limit(request)
    if _safe_get_admin_account() is None:
        raise HTTPException(
            status_code=400,
            detail="服务端尚未初始化管理员账号，请先初始化管理员账号",
        )

    client_ip = extract_client_ip(request)
    allowed, retry_after, attempt_id = reserve_admin_auth_attempt(client_ip)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="管理员认证失败次数过多，请稍后再试",
            headers={"Retry-After": str(retry_after)},
        )

    session_ttl_hours = get_effective_session_ttl_hours()
    try:
        auth_res = authenticate_and_create_admin_session(
            body.username,
            body.password,
            ttl_hours=session_ttl_hours,
        )
    except Exception:
        release_admin_auth_attempt(attempt_id)
        raise

    if auth_res is None:
        record_admin_auth_failure(request)
        raise HTTPException(status_code=401, detail="管理员用户名或密码错误")

    release_admin_auth_attempt(attempt_id)
    account, raw_token, _expires_at = auth_res
    _set_admin_session_cookie(response, request, raw_token, ttl_hours=session_ttl_hours)
    return _build_auth_status_payload(
        public_mode=is_public_mode(),
        admin_token_configured=bool(get_admin_token()),
        admin_account_configured=True,
        authenticated=True,
        auth_method="session",
        username=account["username"],
        must_change_password=bool(account.get("must_change_password", False)),
    )


@app.post("/api/admin/auth/logout")
def api_admin_auth_logout(
    request: Request,
    response: Response,
    x_admin_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    expected_token = get_admin_token()
    provided_token = _extract_admin_token(x_admin_token, authorization)
    token_ok = bool(expected_token) and _tokens_match(provided_token, expected_token)
    raw_cookie = (request.cookies.get(ADMIN_SESSION_COOKIE_NAME) or "").strip()

    if raw_cookie and not token_ok:
        _verify_cookie_csrf(request)

    if raw_cookie:
        revoke_admin_session(raw_cookie)
    _clear_admin_session_cookie(response, request)
    return {"authenticated": False}


@app.post("/api/admin/auth/setup", dependencies=[Depends(_require_admin)])
def api_admin_auth_setup(
    body: AdminSetupBody,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    auth_ctx = getattr(request.state, "admin_auth", {}) or {}
    current_method = auth_ctx.get("auth_method")

    # 本地免登（local_bypass）首次初始化强制校验目标主机（防 DNS 重绑定）+ X-Requested-With + 严格同源
    if current_method == "local_bypass":
        _verify_local_setup_host(request)
        _verify_cookie_csrf(request, allow_cors_whitelist=False)

    session_ttl_hours = get_effective_session_ttl_hours()
    try:
        account, raw_token, _expires_at = create_initial_admin_with_session(
            body.username,
            body.password,
            ttl_hours=session_ttl_hours,
        )
    except AdminAuthValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AdminAuthConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    _set_admin_session_cookie(response, request, raw_token, ttl_hours=session_ttl_hours)
    next_method: Literal["session", "token"] = "token" if current_method == "token" else "session"
    return _build_auth_status_payload(
        public_mode=is_public_mode(),
        admin_token_configured=bool(get_admin_token()),
        admin_account_configured=True,
        authenticated=True,
        auth_method=next_method,
        username=account["username"],
    )


@app.post("/api/admin/auth/change-password", dependencies=[Depends(_require_admin)])
def api_admin_auth_change_password(
    body: AdminChangePasswordBody,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    if _safe_get_admin_account() is None:
        raise HTTPException(
            status_code=400,
            detail="尚未初始化管理员账号，请先创建管理员账号",
        )

    auth_ctx = getattr(request.state, "admin_auth", {}) or {}
    current_method = auth_ctx.get("auth_method")
    verify_old_password = current_method != "token" or (
        body.current_password is not None and body.current_password != ""
    )

    session_ttl_hours = get_effective_session_ttl_hours()
    if verify_old_password:
        if body.current_password is None or body.current_password == "":
            raise HTTPException(status_code=422, detail="修改密码时必须提供当前密码")
        check_admin_auth_rate_limit(request)
        client_ip = extract_client_ip(request)
        allowed, retry_after, attempt_id = reserve_admin_auth_attempt(client_ip)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="管理员认证失败次数过多，请稍后再试",
                headers={"Retry-After": str(retry_after)},
            )
        required_session_tok = (
            (request.cookies.get(ADMIN_SESSION_COOKIE_NAME) or "").strip()
            if current_method == "session"
            else None
        )
        try:
            account, raw_token, _expires_at = change_admin_password(
                body.current_password,
                body.new_password,
                new_username=body.new_username,
                required_session_token=required_session_tok,
                issue_new_session=True,
                ttl_hours=session_ttl_hours,
            )
        except AdminAuthSessionRevokedError as exc:
            release_admin_auth_attempt(attempt_id)
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except AdminAuthInvalidCredentialsError as exc:
            record_admin_auth_failure(request)
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except AdminAuthValidationError as exc:
            release_admin_auth_attempt(attempt_id)
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except AdminAuthNotFoundError as exc:
            release_admin_auth_attempt(attempt_id)
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception:
            release_admin_auth_attempt(attempt_id)
            raise
        release_admin_auth_attempt(attempt_id)
    else:
        try:
            account, raw_token, _expires_at = reset_admin_password(
                body.new_password,
                username=body.new_username,
                must_change_password=False,
                forbid_same_if_must_change=True,
                issue_new_session=True,
                ttl_hours=session_ttl_hours,
            )
        except AdminAuthValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except AdminAuthNotFoundError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if raw_token:
        _set_admin_session_cookie(response, request, raw_token, ttl_hours=session_ttl_hours)

    result_method: Literal["session", "token"] = "token" if current_method == "token" else "session"
    payload = _build_auth_status_payload(
        public_mode=is_public_mode(),
        admin_token_configured=bool(get_admin_token()),
        admin_account_configured=True,
        authenticated=True,
        auth_method=result_method,
        username=account["username"],
        must_change_password=bool(account.get("must_change_password", False)),
    )
    payload["sessions_revoked"] = True
    return payload


@app.get("/api/admin/settings/ai", dependencies=[Depends(_require_admin)])
def api_admin_get_ai_settings() -> dict[str, Any]:
    return get_public_ai_settings()


@app.put("/api/admin/settings/ai", dependencies=[Depends(_require_admin)])
def api_admin_update_ai_settings(body: AISettingsUpdateBody) -> dict[str, Any]:
    try:
        return save_ai_settings(body.model_dump())
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AdminStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/api/admin/settings/ai/test", dependencies=[Depends(_require_admin)])
async def api_admin_test_ai_settings(body: AITestBody | None = None) -> dict[str, Any]:
    try:
        payload = body.model_dump() if body is not None else {}
        return await run_in_threadpool(test_ai_connection, payload)
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/admin/ai/usage", dependencies=[Depends(_require_admin)])
def api_admin_ai_usage(days: int = Query(7, ge=1, le=90)) -> dict[str, Any]:
    return get_llm_usage_summary(days=days)


@app.get("/api/admin/parser/quality", dependencies=[Depends(_require_admin)])
def api_admin_parser_quality(
    days: int = Query(30, ge=0, le=3650),
    is_demo: int = Query(0, ge=0, le=1),
    issue: Literal["all", "unknown", "general", "low_confidence", "missing_price", "duplicate", "price_alert"] = Query("all"),
    offset: int = Query(0, ge=0),
    limit: int = Query(30, ge=1, le=100),
) -> dict[str, Any]:
    with get_conn() as conn:
        return get_parser_quality_report(
            days=days,
            is_demo=is_demo,
            issue=issue,
            offset=offset,
            limit=limit,
            conn=conn,
        )


@app.post("/api/admin/parser/test", dependencies=[Depends(_require_admin)])
async def api_admin_parser_test(body: AdminParserTestBody) -> dict[str, Any]:
    title_clean = body.title.strip()
    if not title_clean:
        raise HTTPException(status_code=422, detail="title 不能为空白字符")
    post_payload = {
        "title": title_clean,
        "description": body.description,
        "category": body.category.strip() or "trade",
        "pub_date": body.pub_date.strip() if body.pub_date else None,
    }
    return await run_in_threadpool(
        debug_parse_trade_post,
        post_payload,
        allow_llm=body.allow_llm,
    )


@app.get("/api/admin/settings/notify", dependencies=[Depends(_require_admin)])
def api_admin_get_notify_settings() -> dict[str, Any]:
    return get_public_notify_settings()


@app.put("/api/admin/settings/notify", dependencies=[Depends(_require_admin)])
def api_admin_update_notify_settings(body: NotifySettingsUpdateBody) -> dict[str, Any]:
    try:
        return save_notify_settings(body.model_dump())
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AdminStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


@app.put("/api/admin/settings/notify/target", dependencies=[Depends(_require_admin)])
def api_admin_price_target(body: PriceTargetBody) -> dict[str, bool]:
    try:
        save_notify_settings({}, price_target=body.model_dump())
        return {"ok": True}
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AdminStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


@app.post("/api/admin/settings/notify/test", dependencies=[Depends(_require_admin)])
async def api_admin_test_notify_channel(body: NotifyTestBody) -> dict[str, Any]:
    try:
        override = body.config if body.config is not None else body.override_config
        return await run_in_threadpool(test_notify_channel, body.channel, override)
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/admin/settings/fx", dependencies=[Depends(_require_admin)])
def api_admin_get_fx_settings() -> dict[str, Any]:
    return get_fx_settings_detail()


@app.put("/api/admin/settings/fx", dependencies=[Depends(_require_admin)])
def api_admin_update_fx_settings(body: FxSettingsUpdateBody) -> dict[str, Any]:
    try:
        return save_fx_settings(body.model_dump())
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AdminStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


@app.post("/api/admin/settings/fx/reset", dependencies=[Depends(_require_admin)])
def api_admin_reset_fx_settings() -> dict[str, Any]:
    try:
        return reset_fx_settings()
    except AdminStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


@app.get("/api/admin/settings/non-vps-keywords", dependencies=[Depends(_require_admin)])
def api_admin_get_non_vps_keywords() -> dict[str, Any]:
    return get_non_vps_keywords_detail()


@app.put("/api/admin/settings/non-vps-keywords", dependencies=[Depends(_require_admin)])
def api_admin_update_non_vps_keywords(body: NonVpsKeywordsUpdateBody) -> dict[str, Any]:
    try:
        return save_non_vps_keywords(body.model_dump())
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AdminStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


@app.post("/api/admin/settings/non-vps-keywords/reset", dependencies=[Depends(_require_admin)])
def api_admin_reset_non_vps_keywords() -> dict[str, Any]:
    try:
        return reset_non_vps_keywords()
    except AdminStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


@app.get("/api/admin/notify/logs", dependencies=[Depends(_require_admin)])
def api_admin_notify_logs(limit: int = Query(50, ge=1, le=200)) -> dict[str, Any]:
    return {"items": list_notify_logs(limit=limit)}


@app.get("/api/admin/settings/digest", dependencies=[Depends(_require_admin)])
def api_admin_get_digest_settings() -> dict[str, Any]:
    return get_digest_settings()


@app.put("/api/admin/settings/digest", dependencies=[Depends(_require_admin)])
def api_admin_update_digest_settings(body: DigestSettingsUpdateBody) -> dict[str, Any]:
    try:
        return save_digest_settings(body.model_dump())
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AdminStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _enrich_rss_sync_response(cfg: dict[str, Any]) -> dict[str, Any]:
    runtime = get_scheduler_runtime_status()
    status_ok = bool(runtime.get("status_ok", False))
    return {
        **cfg,
        "scheduler_enabled": bool(runtime["scheduler_enabled"]),
        "effective_runner": runtime["effective_runner"] if status_ok else "unknown",
        "worker_alive": bool(runtime["worker_alive"]) if status_ok else False,
        "worker_last_heartbeat_at": runtime["worker_last_heartbeat_at"] if status_ok else None,
        "runtime_status_error": not status_ok,
    }


@app.get("/api/admin/settings/rss-sync", dependencies=[Depends(_require_admin)])
def api_admin_get_rss_sync_settings():
    state, cfg, error_code = read_rss_sync_settings_state_detail()
    if state == "error" or cfg is None:
        code = error_code or "storage_unavailable"
        detail = (
            "数据库中 RSS 定时采集配置内容已损坏，请排查或在确认后恢复默认配置"
            if code == "config_corrupted"
            else "读取 RSS 定时采集配置失败（数据库暂不可用），请稍后重试"
        )
        return JSONResponse(status_code=503, content={"detail": detail, "error_code": code})
    return _enrich_rss_sync_response(cfg)


@app.put("/api/admin/settings/rss-sync", dependencies=[Depends(_require_admin)])
def api_admin_update_rss_sync_settings(body: RssSyncSettingsUpdateBody) -> dict[str, Any]:
    try:
        saved = save_rss_sync_settings(body.model_dump())
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AdminStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    api_cache.clear()
    _notify_scheduler_config_changed()
    return _enrich_rss_sync_response(saved)


@app.patch("/api/admin/settings/rss-sync/enabled", dependencies=[Depends(_require_admin)])
def api_admin_toggle_rss_sync_enabled(body: RssSyncToggleBody) -> dict[str, Any]:
    try:
        saved = set_rss_sync_enabled(body.enabled)
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AdminStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    api_cache.clear()
    _notify_scheduler_config_changed()
    return _enrich_rss_sync_response(saved)


@app.delete("/api/admin/settings/rss-sync", dependencies=[Depends(_require_admin)])
def api_admin_reset_rss_sync_settings() -> dict[str, Any]:
    try:
        reset = reset_rss_sync_settings()
    except AdminStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    api_cache.clear()
    _notify_scheduler_config_changed()
    return _enrich_rss_sync_response(reset)


@app.get("/api/admin/settings/runtime", dependencies=[Depends(_require_admin)])
def api_admin_get_runtime_settings():
    state, cfg, error_code = read_runtime_settings_state_detail()
    if state == "error" or cfg is None:
        code = error_code or "storage_unavailable"
        detail = (
            "数据库中系统运行参数内容已损坏，请排查或在确认后恢复默认配置"
            if code == "config_corrupted"
            else "读取系统运行参数失败（数据库暂不可用），请稍后重试"
        )
        return JSONResponse(status_code=503, content={"detail": detail, "error_code": code})
    return cfg


@app.put("/api/admin/settings/runtime", dependencies=[Depends(_require_admin)])
def api_admin_update_runtime_settings(body: RuntimeSettingsUpdateBody) -> dict[str, Any]:
    try:
        saved = save_runtime_settings(body.model_dump())
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AdminStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    api_cache.clear()
    return saved


@app.delete("/api/admin/settings/runtime", dependencies=[Depends(_require_admin)])
def api_admin_reset_runtime_settings() -> dict[str, Any]:
    try:
        reset = reset_runtime_settings()
    except AdminStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    api_cache.clear()
    return reset


@app.get("/api/admin/settings/services", dependencies=[Depends(_require_admin)])
def api_admin_get_service_access() -> dict[str, Any]:
    return get_admin_services_snapshot(force_refresh=True)


@app.put("/api/admin/settings/services", dependencies=[Depends(_require_admin)])
def api_admin_save_service_access(body: ServiceAccessBulkUpdateBody) -> dict[str, Any]:
    try:
        return save_service_access_policy(modules=body.modules, routes=body.routes)
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AdminNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AdminStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


@app.patch(
    "/api/admin/settings/services/modules/{module_id}",
    dependencies=[Depends(_require_admin)],
)
def api_admin_toggle_service_module(
    module_id: str,
    body: ServiceModuleToggleBody,
) -> dict[str, Any]:
    try:
        return update_module_enabled(module_id, body.enabled)
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AdminConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AdminNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AdminStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


@app.patch("/api/admin/settings/services/routes", dependencies=[Depends(_require_admin)])
def api_admin_update_service_route(body: ServiceRouteAccessUpdateBody) -> dict[str, Any]:
    try:
        return update_route_access(body.method, body.path, body.access_mode)
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AdminConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AdminNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AdminStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


@app.post("/api/admin/settings/services/reset", dependencies=[Depends(_require_admin)])
def api_admin_reset_service_access() -> dict[str, Any]:
    try:
        return reset_service_access_policy()
    except AdminStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


@app.post("/api/admin/digests/generate", dependencies=[Depends(_require_admin)])
async def api_admin_generate_digest(body: DigestGenerateBody) -> dict[str, Any]:
    if body.is_demo is not None:
        target_demo = int(body.is_demo)
    elif body.mode is not None:
        target_demo = 1 if body.mode == "demo" else 0
    else:
        target_demo = 0
    item = await run_in_threadpool(
        generate_market_digest,
        body.period_type,
        is_demo=target_demo,
        use_ai=body.use_ai,
        anchor=body.anchor,
    )
    return {"item": item}


@app.post("/api/admin/digests/{digest_id}/push", dependencies=[Depends(_require_admin)])
async def api_admin_push_digest(digest_id: int) -> dict[str, Any]:
    with get_conn() as conn:
        digest = get_market_digest_by_id(conn, digest_id)
    if digest is None:
        raise HTTPException(status_code=404, detail="未找到指定行情简报")
    return await run_in_threadpool(push_market_digest, digest, respect_quiet_hours=False)


@app.get("/api/admin/vendors", dependencies=[Depends(_require_admin)])
def api_admin_list_vendors() -> dict[str, Any]:
    return {"vendors": list_admin_vendors()}


@app.post("/api/admin/vendors", dependencies=[Depends(_require_admin)])
def api_admin_create_vendor(body: AdminVendorCreateBody) -> dict[str, Any]:
    try:
        vendor = create_admin_vendor(body.model_dump())
        return {"status": "ok", "vendor": vendor}
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AdminConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.put("/api/admin/vendors/{vendor_id}", dependencies=[Depends(_require_admin)])
def api_admin_update_vendor(vendor_id: str, body: AdminVendorUpdateBody) -> dict[str, Any]:
    try:
        vendor = update_admin_vendor(vendor_id, body.model_dump())
        return {"status": "ok", "vendor": vendor}
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AdminNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.delete("/api/admin/vendors/{vendor_id}", dependencies=[Depends(_require_admin)])
def api_admin_delete_vendor(vendor_id: str) -> dict[str, Any]:
    try:
        deleted = delete_admin_vendor(vendor_id)
        return {"status": "ok", "deleted": deleted}
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AdminNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/admin/vendors/reset-defaults", dependencies=[Depends(_require_admin)])
def api_admin_reset_vendors(body: VendorResetDefaultsBody | None = None) -> dict[str, Any]:
    mode = body.mode if body is not None else "merge"
    try:
        res = reset_default_vendors(mode=mode)
        return {"status": "ok", **res}
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/admin/ops/status", dependencies=[Depends(_require_admin)])
def api_admin_ops_status(
    sync_op_id: str | None = Query(default=None, max_length=64),
    reparse_op_id: str | None = Query(default=None, max_length=64),
) -> dict[str, Any]:
    return _get_admin_ops_status(sync_op_id=sync_op_id, reparse_op_id=reparse_op_id)


@app.post("/api/admin/reparse", dependencies=[Depends(_require_admin)])
async def api_admin_reparse(
    body: AdminReparseBody | None = None,
    x_operation_id: str | None = Header(default=None),
) -> dict[str, Any]:
    allow_llm = body.allow_llm if body is not None else False
    is_demo = body.is_demo if body is not None else 0
    scope = body.scope if body is not None else "all"
    days = body.days if body is not None else 0
    vendor = (body.vendor.strip() or None) if (body is not None and body.vendor is not None) else None
    limit = body.limit if body is not None else 0

    op_id = await run_in_threadpool(_begin_admin_op, "reparse", x_operation_id)
    hb_stop, hb_thread = _start_op_heartbeat_renewer("reparse", op_id)
    op_status: Literal["ok", "error"] = "error"
    op_message = "历史重解析失败"
    op_result: dict[str, Any] | None = None
    try:
        candidate_kwargs: dict[str, Any] = {
            "is_demo": is_demo,
            "allow_llm": allow_llm,
            "op_guard": ("reparse", op_id),
            "scope": scope,
            "days": days,
            "vendor": vendor,
            "limit": limit,
        }
        try:
            sig = inspect.signature(reparse_existing_posts)
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            call_kwargs = (
                candidate_kwargs
                if has_var_kw
                else {k: v for k, v in candidate_kwargs.items() if k in sig.parameters}
            )
        except (TypeError, ValueError):
            call_kwargs = {"is_demo": is_demo, "allow_llm": allow_llm}

        stats = await run_in_threadpool(reparse_existing_posts, **call_kwargs)
        if not stats.get("lease_lost"):
            api_cache.clear()
        payload = {"status": "ok", "op_id": op_id, **stats}
        if stats.get("lease_lost"):
            op_status = "error"
            op_message = "历史重解析任务租约已失效，已跳过陈旧写回，请重新点击执行重解析。"
        elif stats.get("stale_catalog"):
            op_status = "ok"
            op_message = "重解析期间厂家词典发生变更，已自动跳过陈旧写回，请重新点击执行重解析。"
        else:
            op_status = "ok"
            op_message = (
                f"历史真实帖子重解析完成：处理 {stats.get('applied', 0)}/{stats.get('total', 0)} 帖，"
                f"有效交易 {stats.get('parsed_trades', 0)} 条，闭环 {stats.get('flip_pairs', 0)} 组。"
            )
        op_result = dict(payload)
        return payload
    except AdminValidationError as exc:
        op_status = "error"
        op_message = f"重解析参数校验失败：{exc}"
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        op_status = "error"
        op_message = "历史重解析异常，请查看服务端日志" if is_public_mode() else f"历史重解析异常：{exc}"
        raise
    finally:
        hb_stop.set()
        await run_in_threadpool(hb_thread.join, 2.0)
        await run_in_threadpool(
            _finish_admin_op,
            "reparse",
            op_id,
            status=op_status,
            message=op_message,
            result=op_result,
        )


@app.get(
    "/api/admin/trade-records/manual",
    dependencies=[Depends(_require_admin)],
)
def api_admin_list_manual_trade_records(
    response: Response,
    mode: str = Query("all", pattern="^(all|real|demo)$"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    category: Literal["all", "vps", "unknown", "non_vps"] = Query("all"),
    q: str | None = Query(default=None, max_length=200),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "private, no-store"
    effective_mode = "real" if is_public_mode() and mode == "all" else mode
    try:
        with get_conn() as conn:
            return list_manual_trade_records(
                conn,
                mode=effective_mode,
                limit=limit,
                offset=offset,
                category=category,
                q=q,
            )
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.patch(
    "/api/admin/trade-records/override",
    dependencies=[Depends(_require_admin)],
)
def api_admin_update_trade_record(
    body: AdminTradeRecordUpdateBody,
    request: Request,
) -> dict[str, Any]:
    auth_ctx = getattr(request.state, "admin_auth", {}) or {}
    edited_by = str(auth_ctx.get("username") or auth_ctx.get("auth_method") or "admin")
    try:
        return admin_update_trade_record(
            body.post_id,
            association_action=body.association_action,
            sku_key=body.sku_key,
            fields_set=set(body.model_fields_set),
            price_mode=body.price_mode,
            net_premium_cny=body.net_premium_cny,
            ask_price_cny=body.ask_price_cny,
            residual_value_cny=body.residual_value_cny,
            direction=body.direction,
            trade_status=body.trade_status,
            manual_note=body.manual_note,
            edited_by=edited_by,
        )
    except AdminNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AdminStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


@app.post(
    "/api/admin/trade-records/reset",
    dependencies=[Depends(_require_admin)],
)
def api_admin_reset_trade_record(body: AdminTradeRecordResetBody) -> dict[str, Any]:
    try:
        return admin_reset_trade_record(body.post_id)
    except AdminNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AdminStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


class WatchActivityQuery(BaseModel):
    skus: list[str] = Field(max_length=5000)


@app.post("/api/skus/activity")
def api_watch_activity(body: WatchActivityQuery, response: Response,
                       mode: str = Query("all", pattern="^(all|real|demo)$")) -> dict[str, Any]:
    """只返回指定机型的帖子标识与方向，不存储客户端关注名单。"""
    response.headers["Cache-Control"] = "no-store"
    effective = "real" if is_public_mode() and mode == "all" else mode
    keys = list(dict.fromkeys(body.skus))
    result = {key: [] for key in keys}
    t = trade_records.c
    with get_conn() as conn:
        # 限制单次 IN 参数量，兼容 SQLite。
        for start in range(0, len(keys), 500):
            rows = conn.execute(select(t.sku_key, t.post_id, t.direction)
                .select_from(trade_records.join(raw_posts, t.post_id == raw_posts.c.post_id))
                .where(mode_condition(effective, t.is_demo), t.asset_type == "vps",
                       t.sku_key.in_(keys[start:start + 500])))
            for key, post_id, direction in rows:
                result[key].append((post_id, direction))
    return {"items": result}


@app.get("/api/skus/calendar")
def api_market_calendar(month: str = Query(pattern=r"^20[0-9]{2}-(0[1-9]|1[0-2])$"),
                        mode: str = Query("all", pattern="^(all|real|demo)$")) -> dict[str, Any]:
    cfg = get_effective_runtime_settings()
    effective = "real" if is_public_mode() and mode == "all" else mode
    key = (f"calendar:{effective}:{month}:{cfg['display_timezone']}:{datetime.now(cfg['display_tz']).date()}:"
           f"{get_persisted_catalog_revision()}:{get_persisted_trade_records_revision()}")

    def load():
        with get_conn() as conn:
            return {"days": market_calendar(conn, effective, month, cfg["display_tz"])}
    return api_cache.get_or_set(key, load)


class SavedPostQuery(BaseModel):
    ids: list[str] = Field(max_length=200)


@app.post("/api/skus/saved-posts")
def api_saved_posts(body: SavedPostQuery, response: Response,
                    mode: str = Query("all", pattern="^(all|real|demo)$")) -> dict[str, Any]:
    """只回查浏览器收藏的帖子，完结后仍可查看，不在服务器登记个人收藏。"""
    response.headers["Cache-Control"] = "no-store"
    effective = "real" if is_public_mode() and mode == "all" else mode
    t = trade_records.c
    with get_conn() as conn:
        rows = conn.execute(select(t.post_id, t.sku_key, t.price_mode, t.ask_price_cny,
                                   t.net_premium_cny, t.trade_status, t.expire_date, t.is_demo,
                                   raw_posts.c.title, raw_posts.c.link)
                            .select_from(trade_records.join(raw_posts, t.post_id == raw_posts.c.post_id))
                            .where(mode_condition(effective, t.is_demo), t.post_id.in_(body.ids),
                                   t.asset_type == "vps")).mappings()
        return {"items": [dict(r) for r in rows]}


@app.get("/api/skus/offers")
def api_market_offers(mode: str = Query("all", pattern="^(all|real|demo)$"),
                      sku: str | None = Query(None, min_length=1, max_length=128),
                      exclude: str | None = Query(None, max_length=120)) -> dict[str, Any]:
    effective = "real" if is_public_mode() and mode == "all" else mode
    def load():
        rates = get_effective_fx_rates() if not sku else None
        with get_conn() as conn:
            return market_offers(conn, effective, sku, exclude if sku else None, fx_rates=rates)

    # 带入具体原帖的估价需排除自身，不缓存任意查询组合。
    if sku:
        return load()
    key = (f"offers:{effective}:{datetime.now(timezone.utc).date()}:"
           f"{get_persisted_catalog_revision()}:{get_persisted_trade_records_revision()}")
    return api_cache.get_or_set(key, load)


@app.get("/api/skus")
def api_skus(
    request: Request,
    response: Response,
    mode: str = Query("all", pattern="^(all|real|demo)$"),
    vendor: str | None = Query(None, max_length=64),
) -> dict[str, Any]:
    public = is_public_mode()
    effective_mode = "real" if public and mode == "all" else mode
    is_admin = _is_request_admin_silent(request)
    snapshot = getattr(request.state, "service_access_snapshot", None)
    use_server_wl, wl_identity_sensitive = resolve_watchlist_read_view(
        is_admin=is_admin,
        snapshot=snapshot,
    )
    if wl_identity_sensitive:
        response.headers["Cache-Control"] = "no-store"
    vendor_clean = vendor.strip() if vendor else None
    cat_rev = get_persisted_catalog_revision()
    tr_rev = get_persisted_trade_records_revision()
    wl_rev = get_persisted_watchlist_revision() if use_server_wl else 0
    rt_cfg = get_effective_runtime_settings()
    mw_days = int(rt_cfg["median_window_days"])
    tz_name = str(rt_cfg["display_timezone"])
    cache_key = (
        f"skus:{datetime.now(rt_cfg['display_tz']).date()}:{effective_mode}:{vendor_clean or 'ALL'}:{public}:sw={int(use_server_wl)}:"
        f"cr={cat_rev}:tr={tr_rev}:wr={wl_rev}:mw={mw_days}:tz={tz_name}"
    )

    def _load() -> dict[str, Any]:
        with get_conn() as conn:
            items = list_skus(
                conn,
                mode=effective_mode,
                vendor=vendor_clean,
                public_mode=not use_server_wl,
                runtime_settings=rt_cfg,
            )
        return {"items": items}

    return api_cache.get_or_set(cache_key, _load, cache_if=lambda data: bool(data.get("items")))


_COMPARE_SKU_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
_WATCHLIST_FORBIDDEN_CHARS = set("<>\"'")


def _contains_forbidden_text(val: str, *, forbid_html_quotes: bool = False) -> bool:
    if "\x00" in val:
        return True
    for ch in val:
        code = ord(ch)
        if code < 32 or code == 127 or (0xD800 <= code <= 0xDFFF):
            return True
        if forbid_html_quotes and ch in _WATCHLIST_FORBIDDEN_CHARS:
            return True
    return False


@app.get("/api/skus/compare", dependencies=[Depends(_RL_PUBLIC_COMPARE)])
def api_skus_compare(
    request: Request,
    response: Response,
    skus: str = Query(..., min_length=1, max_length=600),
    mode: str = Query("all", pattern="^(all|real|demo)$"),
    metric: str = Query("net_premium", pattern="^(net_premium|ask_price)$"),
    days: int = Query(90, ge=0, le=3650),
    calendar_week: bool = False,
) -> dict[str, Any]:
    sku_list: list[str] = []
    seen: set[str] = set()
    for part in skus.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        if len(cleaned) > 128 or _contains_forbidden_text(cleaned, forbid_html_quotes=True):
            raise HTTPException(status_code=422, detail="skus 包含非法或超长的 sku_key")
        if cleaned not in seen:
            seen.add(cleaned)
            sku_list.append(cleaned)

    if len(sku_list) < 2 or len(sku_list) > 4:
        raise HTTPException(status_code=422, detail="skus 需包含 2~4 个去重后的有效 SKU")

    public = is_public_mode()
    effective_mode = "real" if public and mode == "all" else mode
    is_admin = _is_request_admin_silent(request)
    snapshot = getattr(request.state, "service_access_snapshot", None)
    use_server_wl, wl_identity_sensitive = resolve_watchlist_read_view(
        is_admin=is_admin,
        snapshot=snapshot,
    )
    if wl_identity_sensitive:
        response.headers["Cache-Control"] = "no-store"
    rt_cfg = get_effective_runtime_settings()
    tz_name = str(rt_cfg["display_timezone"])
    mw_days = int(rt_cfg["median_window_days"])
    skus_sorted = sorted(sku_list)
    wl_rev = get_persisted_watchlist_revision() if use_server_wl else 0
    tr_rev = get_persisted_trade_records_revision()

    def _load() -> dict[str, Any]:
        with get_conn() as conn:
            return get_skus_compare(
                conn,
                sku_keys=skus_sorted,
                calendar_week=calendar_week,
                mode=effective_mode,
                metric=metric,
                days=days,
                public_mode=not use_server_wl,
                runtime_settings=rt_cfg,
            )

    if days in (0, 7, 30, 90):
        cache_key = (
            f"compare:{calendar_week}:{datetime.now(rt_cfg['display_tz']).date()}:{','.join(skus_sorted)}:{effective_mode}:{metric}:{days}:{public}:"
            f"sw={int(use_server_wl)}:{tz_name}:mw={mw_days}:wr={wl_rev}:tr={tr_rev}"
        )
        cached = api_cache.get_or_set(
            cache_key,
            _load,
            cache_if=lambda data: (
                len(data.get("series") or []) >= 2
                and all(int(s.get("total_count", 0)) > 0 for s in (data.get("series") or []))
            ),
        )
    else:
        cached = _load()

    by_key = {str(s["sku_key"]): s for s in cached.get("series", [])}
    ordered_series = [by_key[sk] for sk in sku_list if sk in by_key]
    return {
        "metric": cached["metric"],
        "days": cached["days"],
        "timezone": cached["timezone"],
        "series": ordered_series,
    }


@app.get("/api/skus/{sku_key:path}/trend")
def api_sku_trend(
    request: Request,
    response: Response,
    sku_key: str,
    mode: str = Query("all", pattern="^(all|real|demo)$"),
    metric: str = Query("net_premium", pattern="^(net_premium|ask_price)$"),
    days: int = Query(90, ge=0, le=3650),
    limit: int = Query(500, ge=1, le=2000),
    calendar_week: bool = False,
    record_day: str | None = Query(None, pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"),
) -> dict[str, Any]:
    public = is_public_mode()
    effective_mode = "real" if public and mode == "all" else mode
    is_admin = _is_request_admin_silent(request)
    snapshot = getattr(request.state, "service_access_snapshot", None)
    use_server_wl, wl_identity_sensitive = resolve_watchlist_read_view(
        is_admin=is_admin,
        snapshot=snapshot,
    )
    response.headers["Vary"] = "Authorization, Cookie"
    if wl_identity_sensitive or is_admin:
        response.headers["Cache-Control"] = "no-store"
    rt_cfg = get_effective_runtime_settings()
    tz_name = str(rt_cfg["display_timezone"])
    mw_days = int(rt_cfg["median_window_days"])
    wl_rev = get_persisted_watchlist_revision() if use_server_wl else 0
    tr_rev = get_persisted_trade_records_revision()
    cache_key = (
        f"trend:{record_day}:{calendar_week}:{datetime.now(rt_cfg['display_tz']).date()}:{sku_key}:{effective_mode}:{metric}:{days}:{limit}:{public}:"
        f"sw={int(use_server_wl)}:adm={1 if is_admin else 0}:{tz_name}:mw={mw_days}:wr={wl_rev}:tr={tr_rev}"
    )

    def _load() -> dict[str, Any]:
        with get_conn() as conn:
            return get_sku_trend(
                conn,
                sku_key=sku_key,
                record_day=record_day,
                calendar_week=calendar_week,
                mode=effective_mode,
                metric=metric,
                days=days,
                limit=limit,
                public_mode=not use_server_wl,
                runtime_settings=rt_cfg,
                include_manual_meta=is_admin,
            )

    return api_cache.get_or_set(
        cache_key,
        _load,
        cache_if=lambda data: int(data.get("sku", {}).get("total_count", 0)) > 0,
    )


@app.get("/api/traders", dependencies=[Depends(_RL_PUBLIC_TRADERS)])
def api_traders(
    request: Request,
    response: Response,
    mode: str = Query("all", pattern="^(all|real|demo)$"),
    only_watched: bool = Query(False),
    q: str = Query("", max_length=120),
    risk_level: str = Query("all", pattern="^(all|high|medium|low)$"),
    sort: str = Query("score_desc", pattern="^(score_desc|flip_desc|sells_desc|premium_desc|active_desc)$"),
    creator: list[str] | None = Query(None),
    creators: str | None = Query(None, max_length=4000),
    page: int | None = Query(None, ge=1, le=500),
    page_size: int | None = Query(None, ge=1, le=200),
) -> dict[str, Any]:
    public = is_public_mode()
    effective_mode = "real" if public and mode == "all" else mode
    is_admin = _is_request_admin_silent(request)
    snapshot = getattr(request.state, "service_access_snapshot", None)
    use_server_wl, wl_identity_sensitive = resolve_watchlist_read_view(
        is_admin=is_admin,
        snapshot=snapshot,
    )
    if wl_identity_sensitive:
        response.headers["Cache-Control"] = "no-store"
    server_only_watched = only_watched and use_server_wl

    creator_list: list[str] | None = None
    if creator is not None or creators is not None:
        parsed_creators: list[str] = []
        seen_c: set[str] = set()
        if creator is not None:
            for raw_item in creator:
                cleaned = raw_item.strip()
                if not cleaned:
                    continue
                if len(cleaned) > 128:
                    raise HTTPException(status_code=422, detail="creator 包含超长用户名")
                if cleaned not in seen_c:
                    seen_c.add(cleaned)
                    parsed_creators.append(cleaned)
        if creators is not None:
            for part in creators.split(","):
                cleaned = part.strip()
                if not cleaned:
                    continue
                if len(cleaned) > 128:
                    raise HTTPException(status_code=422, detail="creators 包含超长用户名")
                if cleaned not in seen_c:
                    seen_c.add(cleaned)
                    parsed_creators.append(cleaned)
        if len(parsed_creators) > 200:
            raise HTTPException(status_code=422, detail="creator / creators 最多允许传入 200 个用户名")
        creator_list = parsed_creators

    q_clean = q.strip()
    wl_rev = get_persisted_watchlist_revision() if use_server_wl else 0
    tr_rev = get_persisted_trade_records_revision()

    def _load() -> dict[str, Any]:
        with get_conn() as conn:
            return list_traders(
                conn,
                mode=effective_mode,
                only_watched=server_only_watched,
                public_mode=not use_server_wl,
                q=q_clean,
                risk_level=risk_level,
                sort=sort,
                creators=creator_list,
                page=page,
                page_size=page_size,
            )

    use_cache = (
        creator_list is None
        and q_clean == ""
        and (page is None or page <= 3)
        and (page_size is None or page_size in (20, 30, 50))
    )
    if not use_cache:
        return _load()

    cache_key = (
        f"traders:{effective_mode}:{server_only_watched}:{risk_level}:{sort}:"
        f"p={page}:ps={page_size}:{public}:sw={int(use_server_wl)}:wr={wl_rev}:tr={tr_rev}"
    )
    return api_cache.get_or_set(cache_key, _load)


@app.get("/api/digests/latest")
def api_digests_latest(
    period: str = Query("daily", pattern="^(daily|weekly)$"),
    mode: str = Query("all", pattern="^(all|real|demo)$"),
) -> dict[str, Any]:
    public = is_public_mode()
    effective_mode = "real" if public and mode == "all" else mode
    d_rev = get_persisted_digest_revision()
    cache_key = f"digests:latest:{period}:{effective_mode}:{public}:dr={d_rev}"

    def _load() -> dict[str, Any]:
        with get_conn() as conn:
            item = get_latest_market_digest(conn, period=period, mode=effective_mode)
        return {"item": item}

    return api_cache.get_or_set(cache_key, _load, cache_if=lambda d: d.get("item") is not None)


@app.get("/api/digests")
def api_digests_list(
    period: str = Query("all", pattern="^(all|daily|weekly)$"),
    mode: str = Query("all", pattern="^(all|real|demo)$"),
    limit: int = Query(10, ge=1, le=50),
) -> dict[str, Any]:
    public = is_public_mode()
    effective_mode = "real" if public and mode == "all" else mode
    d_rev = get_persisted_digest_revision()

    def _load() -> dict[str, Any]:
        with get_conn() as conn:
            items = list_market_digests(conn, period=period, mode=effective_mode, limit=limit)
        return {"items": items}

    if limit not in (10, 20):
        return _load()
    cache_key = f"digests:list:{period}:{effective_mode}:{limit}:{public}:dr={d_rev}"
    return api_cache.get_or_set(cache_key, _load, cache_if=lambda d: bool(d.get("items")))


@app.get("/api/users/search", dependencies=[Depends(_RL_PUBLIC_USER_SEARCH)])
def api_users_search(
    mode: str = Query("all", pattern="^(all|real|demo)$"),
    q: str = Query("", max_length=120),
    limit: int = Query(20, ge=1, le=100),
) -> dict[str, Any]:
    effective_mode = "real" if is_public_mode() and mode == "all" else mode
    conditions = [mode_condition(effective_mode, raw_posts.c.is_demo)]
    q_clean = q.strip()
    if q_clean:
        escaped_q = _escape_like(q_clean)
        conditions.append(raw_posts.c.creator.ilike(f"%{escaped_q}%", escape="\\"))

    with get_conn() as conn:
        rows = conn.execute(
            select(
                raw_posts.c.creator,
                func.count().label("post_count"),
                func.max(raw_posts.c.pub_date).label("latest_pub"),
            )
            .where(and_(*conditions))
            .group_by(raw_posts.c.creator)
            .order_by(desc("post_count"), desc("latest_pub"))
            .limit(limit)
        ).mappings().all()

    return {
        "items": [
            {
                "creator": r["creator"],
                "post_count": int(r["post_count"]),
                "latest_pub": r["latest_pub"],
            }
            for r in rows
        ]
    }


@app.get("/api/users/{creator}")
def api_user_profile(
    request: Request,
    response: Response,
    creator: str,
    mode: str = Query("all", pattern="^(all|real|demo)$"),
) -> dict[str, Any]:
    public = is_public_mode()
    effective_mode = "real" if public and mode == "all" else mode
    is_admin = _is_request_admin_silent(request)
    snapshot = getattr(request.state, "service_access_snapshot", None)
    use_server_wl, wl_identity_sensitive = resolve_watchlist_read_view(
        is_admin=is_admin,
        snapshot=snapshot,
    )
    if wl_identity_sensitive:
        response.headers["Cache-Control"] = "no-store"
    wl_rev = get_persisted_watchlist_revision() if use_server_wl else 0
    tr_rev = get_persisted_trade_records_revision()
    cache_key = f"user:{creator}:{effective_mode}:{public}:sw={int(use_server_wl)}:wr={wl_rev}:tr={tr_rev}"

    def _load() -> dict[str, Any]:
        with get_conn() as conn:
            return get_user_profile(
                conn,
                creator=creator,
                mode=effective_mode,
                public_mode=not use_server_wl,
            )

    return api_cache.get_or_set(
        cache_key,
        _load,
        cache_if=lambda data: (
            bool(data.get("timeline"))
            or int(data.get("profile", {}).get("total_posts", 0)) > 0
            or int(data.get("profile", {}).get("vps_trade_posts", 0)) > 0
        ),
    )


class AlertTargets(BaseModel):
    skus: list[str] = Field(max_length=5000)
    users: list[str] = Field(max_length=5000)


@app.post("/api/alerts/matching")
def matching_alerts(request: Request, response: Response, body: AlertTargets,
                    mode: str = Query("all", pattern="^(all|real|demo)$"),
                    offset: int = Query(0, ge=0)) -> dict[str, Any]:
    # 本地关注也可查询，目标不进入 URL、共享缓存或服务端关注表。
    response.headers["Cache-Control"] = "no-store"
    effective = "real" if is_public_mode() and mode == "all" else mode
    server, _ = resolve_alerts_read_view(
        is_admin=_is_request_admin_silent(request),
        snapshot=getattr(request.state, "service_access_snapshot", None),
    )
    with get_conn() as conn:
        return query_alerts(conn, mode=effective, public_mode=not server, offset=offset,
                            limit=10, targets=(body.skus, body.users))


@app.get("/api/alerts")
def api_alerts(
    request: Request,
    response: Response,
    mode: str = Query("all", pattern="^(all|real|demo)$"),
    alert_type: str | None = Query(
        None,
        pattern="^(all|flip_loop|high_freq_trader|price_spike|bargain_drop)$",
    ),
    severity: str | None = Query(None, pattern="^(all|high|medium|low)$"),
    is_read: str | None = Query(None, pattern="^(all|0|1|true|false|read|unread)$"),
    limit: int = Query(100, ge=1, le=300),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    public = is_public_mode()
    effective_mode = "real" if public and mode == "all" else mode
    is_admin = _is_request_admin_silent(request)
    snapshot = getattr(request.state, "service_access_snapshot", None)
    use_server_alerts, alerts_identity_sensitive = resolve_alerts_read_view(
        is_admin=is_admin,
        snapshot=snapshot,
    )
    if alerts_identity_sensitive:
        response.headers["Cache-Control"] = "no-store"
    alerts_rev = get_persisted_alerts_read_revision() if use_server_alerts else 0
    tr_rev = get_persisted_trade_records_revision()
    # 仅当当前调用方启用了服务端已读能力时，才读取与过滤服务端全局 is_read 状态
    server_is_read = is_read if use_server_alerts else None
    cache_key = (
        f"alerts:{effective_mode}:{alert_type or 'all'}:{severity or 'all'}:"
        f"{server_is_read or 'all'}:{limit}:{offset}:{public}:sa={int(use_server_alerts)}:ar={alerts_rev}:tr={tr_rev}"
    )

    def _load() -> dict[str, Any]:
        with get_conn() as conn:
            return query_alerts(
                conn,
                mode=effective_mode,
                alert_type=alert_type,
                severity=severity,
                is_read=server_is_read,
                limit=limit,
                offset=offset,
                public_mode=not use_server_alerts,
            )

    return api_cache.get_or_set(cache_key, _load)


@app.post("/api/alerts/{alert_id}/read", dependencies=[Depends(require_local_state_write)])
def api_alert_mark_read(alert_id: int, body: ReadStatusBody | None = None) -> dict[str, Any]:
    val = True if body is None else body.is_read
    with get_write_conn(lock_id=ADVISORY_LOCK_ADMIN) as conn:
        updated = mark_alert_read(conn, alert_id=alert_id, is_read=val)
        if updated == 0:
            raise HTTPException(status_code=404, detail="预警不存在")
        bump_alerts_read_revision_in_conn(conn)
    api_cache.clear()
    return {"status": "ok", "id": alert_id, "is_read": val}


@app.post("/api/alerts/read-all", dependencies=[Depends(require_local_state_write)])
def api_alerts_read_all(mode: str = Query("all", pattern="^(all|real|demo)$")) -> dict[str, Any]:
    with get_write_conn(lock_id=ADVISORY_LOCK_ADMIN) as conn:
        updated = mark_all_alerts_read(conn, mode=mode)
        bump_alerts_read_revision_in_conn(conn)
    api_cache.clear()
    return {"status": "ok", "updated": updated}


@app.get("/api/watchlist")
def api_watchlist_list(
    request: Request,
    response: Response,
    min_revision: int | None = Query(default=None, ge=0),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    is_admin = _is_request_admin_silent(request)
    snapshot = getattr(request.state, "service_access_snapshot", None)
    storage_mode = get_watchlist_server_storage_mode(
        is_admin=is_admin,
        min_revision=min_revision,
        snapshot=snapshot,
    )
    if storage_mode != "server":
        return {"items": [], "storage": "browser_local"}
    with get_conn() as conn:
        rows = conn.execute(select(watchlist).order_by(desc(watchlist.c.created_at))).mappings().all()
    return {"items": [dict(r) for r in rows], "storage": "server"}


@app.post("/api/watchlist", dependencies=[Depends(require_local_state_write)])
def api_watchlist_add(body: WatchlistCreateBody) -> dict[str, Any]:
    now_iso = datetime.now(timezone.utc).isoformat()
    val = body.target_value.strip()
    with get_write_conn(lock_id=ADVISORY_LOCK_ADMIN) as conn:
        stmt = dialect_insert(conn, watchlist).values(
            target_type=body.target_type,
            target_value=val,
            note=body.note.strip(),
            created_at=now_iso,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["target_type", "target_value"],
            set_={"note": stmt.excluded.note},
        )
        conn.execute(stmt)
        bump_watchlist_revision_in_conn(conn, now_iso)
        row = conn.execute(
            select(watchlist).where(
                and_(watchlist.c.target_type == body.target_type, watchlist.c.target_value == val)
            )
        ).mappings().first()
    api_cache.clear()
    return {"status": "ok", "item": dict(row) if row else None}


@app.post("/api/watchlist/import", dependencies=[Depends(require_local_state_write)])
def api_watchlist_import(
    request: Request,
    response: Response,
    body: WatchlistImportBody,
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    if body.mode == "replace" and (body.skus is None or body.users is None):
        raise HTTPException(
            status_code=422,
            detail="覆盖导入（replace）模式必须显式提供 skus 和 users 字段（如需清空请显式传 []）",
        )

    skus_in = body.skus if body.skus is not None else []
    users_in = body.users if body.users is not None else []

    if len(skus_in) > 200:
        raise HTTPException(status_code=422, detail="skus 最多允许导入 200 项")
    if len(users_in) > 200:
        raise HTTPException(status_code=422, detail="users 最多允许导入 200 项")

    clean_skus: list[str] = []
    seen_skus: set[str] = set()
    for idx, raw in enumerate(skus_in):
        if _contains_forbidden_text(raw, forbid_html_quotes=True):
            raise HTTPException(status_code=422, detail=f"skus[{idx}] 包含非法字符")
        val = raw.strip()
        if not val or len(val) > 120:
            raise HTTPException(status_code=422, detail=f"skus[{idx}] 长度须在 1~120 之间")
        if not _COMPARE_SKU_KEY_RE.fullmatch(val):
            raise HTTPException(status_code=422, detail=f"skus[{idx}] 仅允许字母、数字及 . _ : - 字符")
        if val not in seen_skus:
            seen_skus.add(val)
            clean_skus.append(val)

    clean_users: list[str] = []
    seen_users: set[str] = set()
    for idx, raw in enumerate(users_in):
        if _contains_forbidden_text(raw, forbid_html_quotes=True):
            raise HTTPException(status_code=422, detail=f"users[{idx}] 包含非法字符")
        val = raw.strip()
        if not val or len(val) > 120:
            raise HTTPException(status_code=422, detail=f"users[{idx}] 长度须在 1~120 之间")
        if val not in seen_users:
            seen_users.add(val)
            clean_users.append(val)

    now_iso = datetime.now(timezone.utc).isoformat()
    to_insert = [
        {"target_type": "sku", "target_value": sk, "note": "", "created_at": now_iso}
        for sk in clean_skus
    ] + [
        {"target_type": "user", "target_value": u, "note": "", "created_at": now_iso}
        for u in clean_users
    ]

    is_admin = _is_request_admin_silent(request)

    with get_write_conn(lock_id=ADVISORY_LOCK_ADMIN) as conn:
        if body.mode == "replace":
            conn.execute(delete(watchlist))
        if to_insert:
            for i in range(0, len(to_insert), 100):
                chunk = to_insert[i : i + 100]
                stmt = (
                    dialect_insert(conn, watchlist)
                    .values(chunk)
                    .on_conflict_do_nothing(index_elements=["target_type", "target_value"])
                )
                conn.execute(stmt)
        bump_watchlist_revision_in_conn(conn, now_iso)
        # 在同一 ADVISORY_LOCK_ADMIN 写事务内直读最新策略，不依赖可能过期的进程内缓存
        allow_read_items = can_read_watchlist_in_conn(conn, is_admin=is_admin)
        rows = (
            conn.execute(select(watchlist).order_by(desc(watchlist.c.created_at))).mappings().all()
            if allow_read_items
            else []
        )

    api_cache.clear()
    return {
        "items": [dict(r) for r in rows],
        "items_redacted": not allow_read_items,
        "storage": "server",
        "imported_skus": len(clean_skus),
        "imported_users": len(clean_users),
    }


@app.delete("/api/watchlist", dependencies=[Depends(require_local_state_write)])
def api_watchlist_delete(
    target_type: str | None = Query(None, pattern="^(user|sku)$"),
    target_value: str | None = Query(None),
    item_id: int | None = Query(None, alias="id"),
) -> dict[str, Any]:
    with get_write_conn(lock_id=ADVISORY_LOCK_ADMIN) as conn:
        if item_id is not None:
            res = conn.execute(delete(watchlist).where(watchlist.c.id == item_id))
        elif target_type and target_value:
            res = conn.execute(
                delete(watchlist).where(
                    and_(
                        watchlist.c.target_type == target_type,
                        watchlist.c.target_value == target_value.strip(),
                    )
                )
            )
        else:
            raise HTTPException(status_code=400, detail="请提供 id 或 target_type + target_value")
        bump_watchlist_revision_in_conn(conn)
    api_cache.clear()
    return {"status": "ok", "deleted": int(res.rowcount or 0)}


# ==================== 静态前端托管与 SPA Fallback ====================
def _resolve_within(base: Path, target: Path, *, strict: bool = True) -> tuple[Path | None, bool]:
    """安全解析路径并校验位于 base 目录内；返回 (resolved_path, is_loop_or_os_error)。"""
    try:
        resolved = target.resolve(strict=strict)
    except FileNotFoundError:
        return None, False
    except (OSError, RuntimeError):
        return None, True
    if not resolved.is_relative_to(base):
        return None, False
    return resolved, False


def _resolve_dist_root() -> Path | None:
    try:
        dist_root = FRONTEND_DIST_DIR.resolve(strict=False)
    except (OSError, RuntimeError):
        return None
    if not dist_root.exists() or not dist_root.is_dir():
        return None
    return dist_root


@app.get("/assets/{asset_path:path}")
def serve_asset(asset_path: str):
    if not asset_path:
        raise HTTPException(status_code=404, detail="Asset not found")
    dist_root = _resolve_dist_root()
    if dist_root is None:
        raise HTTPException(status_code=404, detail="Asset not found")

    # assets 根目录本身必须严格落在 dist_root 内部且为严格子目录，阻断指向 dist 外部或 dist 本身的软链
    assets_root, _ = _resolve_within(dist_root, dist_root / "assets", strict=True)
    if assets_root is None or assets_root == dist_root or not assets_root.is_dir():
        raise HTTPException(status_code=404, detail="Asset not found")

    candidate, _ = _resolve_within(dist_root, assets_root / asset_path, strict=True)
    if (
        candidate is not None
        and candidate.is_relative_to(dist_root)
        and candidate.is_relative_to(assets_root)
        and candidate.is_file()
    ):
        return FileResponse(candidate, headers={"Cache-Control": ASSETS_CACHE_CONTROL})
    raise HTTPException(status_code=404, detail="Asset not found")


@app.get("/{full_path:path}")
def serve_spa(full_path: str):
    if full_path.startswith("api/"):
        raise HTTPException(status_code=404, detail="API endpoint not found")
    if is_public_mode() and is_public_mode_disabled_doc_path(f"/{full_path}"):
        raise HTTPException(status_code=404, detail="Not Found")
    dist_root = _resolve_dist_root()
    if dist_root is not None:
        index_html, index_err = _resolve_within(dist_root, dist_root / "index.html", strict=True)
        if full_path:
            if full_path == "assets" or full_path.startswith("assets/"):
                sub = full_path[7:] if full_path.startswith("assets/") else ""
                return serve_asset(sub)

            candidate, os_err = _resolve_within(dist_root, dist_root / full_path, strict=True)
            if os_err:
                raise HTTPException(status_code=404, detail="Resource not found")
            if candidate is not None and candidate.is_file():
                if index_html is not None and candidate == index_html:
                    return FileResponse(candidate, headers={"Cache-Control": INDEX_CACHE_CONTROL})
                assets_root, _ = _resolve_within(dist_root, dist_root / "assets", strict=True)
                if (
                    assets_root is not None
                    and assets_root != dist_root
                    and candidate.is_relative_to(assets_root)
                ):
                    return FileResponse(candidate, headers={"Cache-Control": ASSETS_CACHE_CONTROL})
                return FileResponse(candidate)

        if index_err:
            raise HTTPException(status_code=404, detail="Frontend index unavailable")
        if index_html is not None and index_html.is_file():
            return FileResponse(index_html, headers={"Cache-Control": INDEX_CACHE_CONTROL})
    return {
        "name": "VPS 行情雷达 API",
        "message": "前端尚未构建（frontend/dist 不存在），请运行 npm run build 或 docker compose up --build。",
    }


sync_discovered_routes(app)
