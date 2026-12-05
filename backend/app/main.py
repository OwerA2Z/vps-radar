from __future__ import annotations

import asyncio
import inspect
import logging
import secrets
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, delete, desc, func, select, text

from app.admin_store import (
    AdminConflictError,
    AdminNotFoundError,
    AdminValidationError,
    create_admin_vendor,
    delete_admin_vendor,
    finish_op,
    get_effective_ai_config,
    get_ops_status,
    get_public_ai_settings,
    list_admin_vendors,
    renew_op_heartbeat,
    reset_default_vendors,
    reset_ops_state,
    save_ai_settings,
    test_ai_connection,
    try_acquire_op,
    update_admin_vendor,
)
from app.analyzer import (
    compute_trader_scores,
    get_overview,
    get_sku_trend,
    get_user_profile,
    list_skus,
    mark_alert_read,
    mark_all_alerts_read,
    query_alerts,
)
from app.cache import api_cache
from app.collector import reparse_existing_posts, sync_rss_once
from app.config import (
    FRONTEND_DIST_DIR,
    configure_logging,
    get_admin_token,
    get_cors_origins,
    get_database_url,
    get_display_timezone,
    get_display_timezone_name,
    get_sync_interval_seconds,
    is_public_mode,
    is_scheduler_enabled,
)
from app.db import (
    dialect_insert,
    dispose_all_engines,
    get_conn,
    init_db,
    mode_condition,
    raw_posts,
    sync_meta,
    watchlist,
)
from app.parser import close_llm_client, load_vendor_catalog
from app.seed import clear_demo_data, load_demo_data

configure_logging()
logger = logging.getLogger("nodeseek.radar")
PUBLIC_SYNC_ERROR_PLACEHOLDER = "最近一次同步失败，详情请查看服务端日志"
INDEX_CACHE_CONTROL = "no-cache"
ASSETS_CACHE_CONTROL = "public, max-age=31536000, immutable"
_OP_HEARTBEAT_RENEW_INTERVAL_SECONDS = 20.0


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


class AISettingsUpdateBody(BaseModel):
    enabled: bool = True
    base_url: str = ""
    api_key: str | None = None
    clear_api_key: bool = False
    model: str = ""
    timeout_seconds: float = 15.0


class AITestBody(BaseModel):
    base_url: str | None = None
    api_key: str | None = None
    model: str | None = None
    timeout_seconds: float | None = None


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


def _require_admin(
    x_admin_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> None:
    """
    统一管理员鉴权（适用于全部受保护管理与写接口：/api/admin/*、/api/sync、/api/demo*）：
    - 若配置了 ADMIN_TOKEN（无论 PUBLIC_MODE=0 还是 1）：必须校验令牌，缺失或错误返回 401；
    - 若未配置 ADMIN_TOKEN：
      * PUBLIC_MODE=1 → 禁止管理/写入，返回 403；
      * PUBLIC_MODE=0 → 本地免登录直通。
    """
    expected = get_admin_token()
    if expected:
        provided = _extract_admin_token(x_admin_token, authorization)
        if not _tokens_match(provided, expected):
            raise HTTPException(status_code=401, detail="管理员令牌无效或未提供")
        return

    if is_public_mode():
        raise HTTPException(status_code=403, detail="公开模式未配置 ADMIN_TOKEN，管理操作已禁用")


# 统一别名，确保全项目所有受保护写接口与管理接口鉴权口径唯一
require_admin = _require_admin


def require_local_state_write() -> None:
    """公开模式禁止修改服务端全局已读/关注状态，访客状态由浏览器 localStorage 独立保存。"""
    if is_public_mode():
        raise HTTPException(
            status_code=403,
            detail="公开模式不修改服务端全局状态，关注与已读状态仅保存在当前浏览器本地",
        )


def _compute_scheduler_wait(interval: int, consecutive_failures: int) -> int:
    if consecutive_failures <= 0:
        return max(1, int(interval))
    backoff = 10 * (2 ** min(consecutive_failures - 1, 4))
    return max(5, min(int(interval), int(backoff)))


async def _rss_scheduler_loop(stop_event: asyncio.Event) -> None:
    interval = get_sync_interval_seconds()
    logger.info("RSS 后台定时同步已启动，间隔 %s 秒", interval)
    consecutive_failures = 0

    while not stop_event.is_set():
        try:
            result = await run_in_threadpool(sync_rss_once)
            if isinstance(result, dict) and result.get("status") == "ok":
                consecutive_failures = 0
            else:
                consecutive_failures += 1
        except asyncio.CancelledError:
            raise
        except Exception:
            consecutive_failures += 1
            logger.exception("RSS 后台定时同步发生未捕获异常，将退避后继续运行")

        wait_seconds = _compute_scheduler_wait(interval, consecutive_failures)
        if consecutive_failures > 0:
            logger.warning(
                "RSS 后台同步连续失败 %s 次，将在 %s 秒后重试",
                consecutive_failures,
                wait_seconds,
            )
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=wait_seconds)
        except asyncio.TimeoutError:
            continue


@asynccontextmanager
async def lifespan(_app: FastAPI):
    configure_logging()
    init_db(retries=10, retry_delay=1.5)
    stop_event = asyncio.Event()
    scheduler_task: asyncio.Task[None] | None = None
    if is_scheduler_enabled():
        scheduler_task = asyncio.create_task(_rss_scheduler_loop(stop_event))
    try:
        yield
    finally:
        stop_event.set()
        if scheduler_task is not None:
            scheduler_task.cancel()
            try:
                await scheduler_task
            except asyncio.CancelledError:
                pass
        close_llm_client()
        dispose_all_engines()


app = FastAPI(
    title="VPS 行情雷达 API",
    version="0.2.0",
    lifespan=lifespan,
)

cors_origins = get_cors_origins()
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=False if cors_origins == ["*"] else True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)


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
        "sync_interval_seconds": get_sync_interval_seconds(),
        "sync_meta": sync_info,
        "counts": {"real_posts": real_cnt, "demo_posts": demo_cnt},
    }


@app.get("/api/overview")
def api_overview(mode: str = Query("all", pattern="^(all|real|demo)$")) -> dict[str, Any]:
    public = is_public_mode()
    effective_mode = "real" if public and mode == "all" else mode
    cache_key = f"overview:{effective_mode}:{public}"

    def _load() -> dict[str, Any]:
        llm_cfg = get_effective_ai_config()
        with get_conn() as conn:
            data = get_overview(conn, mode=effective_mode, public_mode=public)
        data["sync_meta"] = _sanitize_sync_meta(data.get("sync_meta"))
        data["llm_enabled"] = bool(llm_cfg["enabled"])
        data["llm_model"] = llm_cfg["model"] if llm_cfg["enabled"] else None
        data["public_mode"] = public
        data["db_backend"] = _db_backend_label()
        return data

    return api_cache.get_or_set(cache_key, _load)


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
    x_admin_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """
    登录页所需的公开只读布尔状态探针：
    仅返回 public_mode / admin_token_configured / authenticated 三个布尔标志，
    绝不泄露任何令牌、AI 密钥、数据库或服务端敏感配置值。
    """
    public = is_public_mode()
    expected = get_admin_token()
    configured = bool(expected)
    if configured:
        provided = _extract_admin_token(x_admin_token, authorization)
        authenticated = _tokens_match(provided, expected)
    else:
        authenticated = not public
    return {
        "public_mode": public,
        "admin_token_configured": configured,
        "authenticated": authenticated,
    }


@app.post("/api/admin/auth/verify", dependencies=[Depends(_require_admin)])
def api_admin_auth_verify() -> dict[str, Any]:
    return {"authenticated": True}


@app.get("/api/admin/settings/ai", dependencies=[Depends(_require_admin)])
def api_admin_get_ai_settings() -> dict[str, Any]:
    return get_public_ai_settings()


@app.put("/api/admin/settings/ai", dependencies=[Depends(_require_admin)])
def api_admin_update_ai_settings(body: AISettingsUpdateBody) -> dict[str, Any]:
    try:
        return save_ai_settings(body.model_dump())
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/admin/settings/ai/test", dependencies=[Depends(_require_admin)])
async def api_admin_test_ai_settings(body: AITestBody | None = None) -> dict[str, Any]:
    try:
        payload = body.model_dump() if body is not None else {}
        return await run_in_threadpool(test_ai_connection, payload)
    except AdminValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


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
    op_id = await run_in_threadpool(_begin_admin_op, "reparse", x_operation_id)
    hb_stop, hb_thread = _start_op_heartbeat_renewer("reparse", op_id)
    op_status: Literal["ok", "error"] = "error"
    op_message = "历史重解析失败"
    op_result: dict[str, Any] | None = None
    try:
        if _supports_op_guard(reparse_existing_posts):
            stats = await run_in_threadpool(
                reparse_existing_posts,
                is_demo=is_demo,
                allow_llm=allow_llm,
                op_guard=("reparse", op_id),
            )
        else:
            stats = await run_in_threadpool(reparse_existing_posts, is_demo=is_demo, allow_llm=allow_llm)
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


@app.get("/api/skus")
def api_skus(
    mode: str = Query("all", pattern="^(all|real|demo)$"),
    vendor: str | None = Query(None, max_length=64),
) -> dict[str, Any]:
    public = is_public_mode()
    effective_mode = "real" if public and mode == "all" else mode
    vendor_clean = vendor.strip() if vendor else None
    cache_key = f"skus:{effective_mode}:{vendor_clean or 'ALL'}:{public}"

    def _load() -> dict[str, Any]:
        with get_conn() as conn:
            items = list_skus(conn, mode=effective_mode, vendor=vendor_clean, public_mode=public)
        return {"items": items}

    return api_cache.get_or_set(cache_key, _load, cache_if=lambda data: bool(data.get("items")))


@app.get("/api/skus/{sku_key:path}/trend")
def api_sku_trend(
    sku_key: str,
    mode: str = Query("all", pattern="^(all|real|demo)$"),
    metric: str = Query("net_premium", pattern="^(net_premium|ask_price)$"),
    days: int = Query(90, ge=0, le=3650),
    limit: int = Query(500, ge=1, le=2000),
) -> dict[str, Any]:
    public = is_public_mode()
    effective_mode = "real" if public and mode == "all" else mode
    tz_name = get_display_timezone_name(get_display_timezone())
    cache_key = f"trend:{sku_key}:{effective_mode}:{metric}:{days}:{limit}:{public}:{tz_name}"

    def _load() -> dict[str, Any]:
        with get_conn() as conn:
            return get_sku_trend(
                conn,
                sku_key=sku_key,
                mode=effective_mode,
                metric=metric,
                days=days,
                limit=limit,
                public_mode=public,
            )

    return api_cache.get_or_set(
        cache_key,
        _load,
        cache_if=lambda data: int(data.get("sku", {}).get("total_count", 0)) > 0,
    )


@app.get("/api/traders")
def api_traders(
    mode: str = Query("all", pattern="^(all|real|demo)$"),
    only_watched: bool = Query(False),
    q: str = Query("", max_length=120),
) -> dict[str, Any]:
    public = is_public_mode()
    effective_mode = "real" if public and mode == "all" else mode
    # 公开模式不在服务端按全局 watchlist 过滤，由前端 localStorage 过滤
    server_only_watched = only_watched and not public
    cache_key = f"traders:{effective_mode}:{server_only_watched}:{public}"

    def _load() -> list[dict[str, Any]]:
        with get_conn() as conn:
            return compute_trader_scores(
                conn,
                mode=effective_mode,
                only_watched=server_only_watched,
                public_mode=public,
            )

    items = api_cache.get_or_set(cache_key, _load)
    q_clean = q.strip().lower()
    if q_clean:
        items = [it for it in items if q_clean in it["creator"].lower()]
    return {"items": items}


@app.get("/api/users/search")
def api_users_search(
    mode: str = Query("all", pattern="^(all|real|demo)$"),
    q: str = Query("", max_length=120),
    limit: int = Query(20, ge=1, le=100),
) -> dict[str, Any]:
    effective_mode = "real" if is_public_mode() and mode == "all" else mode
    conditions = [mode_condition(effective_mode, raw_posts.c.is_demo)]
    q_clean = q.strip()
    if q_clean:
        conditions.append(raw_posts.c.creator.ilike(f"%{q_clean}%"))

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
    creator: str,
    mode: str = Query("all", pattern="^(all|real|demo)$"),
) -> dict[str, Any]:
    public = is_public_mode()
    effective_mode = "real" if public and mode == "all" else mode
    cache_key = f"user:{creator}:{effective_mode}:{public}"

    def _load() -> dict[str, Any]:
        with get_conn() as conn:
            return get_user_profile(conn, creator=creator, mode=effective_mode, public_mode=public)

    return api_cache.get_or_set(
        cache_key,
        _load,
        cache_if=lambda data: (
            bool(data.get("timeline"))
            or int(data.get("profile", {}).get("total_posts", 0)) > 0
            or int(data.get("profile", {}).get("vps_trade_posts", 0)) > 0
        ),
    )


@app.get("/api/alerts")
def api_alerts(
    mode: str = Query("all", pattern="^(all|real|demo)$"),
    alert_type: str | None = Query(
        None,
        pattern="^(all|flip_loop|high_freq_trader|price_spike|bargain_drop)$",
    ),
    severity: str | None = Query(None, pattern="^(all|high|medium|low)$"),
    is_read: str | None = Query(None, pattern="^(all|0|1|true|false|read|unread)$"),
    limit: int = Query(100, ge=1, le=300),
) -> dict[str, Any]:
    public = is_public_mode()
    effective_mode = "real" if public and mode == "all" else mode
    # 公开模式下由前端 localStorage 管理个人已读过滤，服务端不读取也不透出全局已读状态
    server_is_read = None if public else is_read
    cache_key = f"alerts:{effective_mode}:{alert_type or 'all'}:{severity or 'all'}:{server_is_read or 'all'}:{limit}:{public}"

    def _load() -> dict[str, Any]:
        with get_conn() as conn:
            return query_alerts(
                conn,
                mode=effective_mode,
                alert_type=alert_type,
                severity=severity,
                is_read=server_is_read,
                limit=limit,
                public_mode=public,
            )

    return api_cache.get_or_set(cache_key, _load)


@app.post("/api/alerts/{alert_id}/read", dependencies=[Depends(require_local_state_write)])
def api_alert_mark_read(alert_id: int, body: ReadStatusBody | None = None) -> dict[str, Any]:
    val = True if body is None else body.is_read
    with get_conn() as conn:
        updated = mark_alert_read(conn, alert_id=alert_id, is_read=val)
        if updated == 0:
            raise HTTPException(status_code=404, detail="预警不存在")
    api_cache.clear()
    return {"status": "ok", "id": alert_id, "is_read": val}


@app.post("/api/alerts/read-all", dependencies=[Depends(require_local_state_write)])
def api_alerts_read_all(mode: str = Query("all", pattern="^(all|real|demo)$")) -> dict[str, Any]:
    with get_conn() as conn:
        updated = mark_all_alerts_read(conn, mode=mode)
    api_cache.clear()
    return {"status": "ok", "updated": updated}


@app.get("/api/watchlist")
def api_watchlist_list() -> dict[str, Any]:
    if is_public_mode():
        return {"items": [], "storage": "browser_local"}
    with get_conn() as conn:
        rows = conn.execute(select(watchlist).order_by(desc(watchlist.c.created_at))).mappings().all()
    return {"items": [dict(r) for r in rows], "storage": "server"}


@app.post("/api/watchlist", dependencies=[Depends(require_local_state_write)])
def api_watchlist_add(body: WatchlistCreateBody) -> dict[str, Any]:
    now_iso = datetime.now(timezone.utc).isoformat()
    val = body.target_value.strip()
    with get_conn() as conn:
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
        row = conn.execute(
            select(watchlist).where(
                and_(watchlist.c.target_type == body.target_type, watchlist.c.target_value == val)
            )
        ).mappings().first()
    api_cache.clear()
    return {"status": "ok", "item": dict(row) if row else None}


@app.delete("/api/watchlist", dependencies=[Depends(require_local_state_write)])
def api_watchlist_delete(
    target_type: str | None = Query(None, pattern="^(user|sku)$"),
    target_value: str | None = Query(None),
    item_id: int | None = Query(None, alias="id"),
) -> dict[str, Any]:
    with get_conn() as conn:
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
