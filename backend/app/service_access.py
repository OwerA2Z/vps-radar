from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import posixpath
import threading
import time
from typing import Any, Literal

from fastapi import FastAPI
from fastapi.routing import APIRoute
from sqlalchemy import select
from sqlalchemy.engine import Connection, URL
from sqlalchemy.exc import SQLAlchemyError
from starlette._utils import get_route_path as _starlette_get_route_path

from app.admin_store import (
    AdminConflictError,
    AdminNotFoundError,
    AdminStorageError,
    AdminValidationError,
    resolve_db_path,
)
from app.cache import api_cache
from app.config import get_database_url_obj, is_public_mode
from app.db import ADVISORY_LOCK_ADMIN, app_settings, dialect_insert, get_conn, get_write_conn

logger = logging.getLogger(__name__)

AccessMode = Literal["public", "admin_only", "disabled"]
MinAccessMode = Literal["public", "admin_only"]

SERVICE_ACCESS_POLICY_KEY = "service_access_policy"
SERVICE_ACCESS_REVISION_KEY = "service_access_revision"
VALID_ACCESS_MODES: tuple[AccessMode, ...] = ("public", "admin_only", "disabled")
CACHE_TTL_SECONDS = 2.0

LOCAL_STATE_WRITE_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/alerts/{alert_id}/read"),
        ("POST", "/api/alerts/read-all"),
        ("POST", "/api/watchlist"),
        ("POST", "/api/watchlist/import"),
        ("DELETE", "/api/watchlist"),
    }
)

WATCHLIST_WRITE_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/watchlist"),
        ("POST", "/api/watchlist/import"),
        ("DELETE", "/api/watchlist"),
    }
)

ALERTS_READ_WRITE_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/alerts/{alert_id}/read"),
        ("POST", "/api/alerts/read-all"),
    }
)

_FORCE_ADMIN_PREFIXES: tuple[str, ...] = (
    "/api/admin",
    "/api/sync",
    "/api/demo",
)

_FORCE_ADMIN_NON_ADMIN_PREFIX_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/sync"),
        ("POST", "/api/demo/load"),
        ("DELETE", "/api/demo"),
    }
)

_PROTECTED_PREFIXES = (
    "/api/admin/auth/",
    "/api/admin/settings/services",
)

_PROTECTED_EXACT_PATHS = frozenset(
    {
        "/api/healthz",
        "/api/health",
        "/api/services/status",
    }
)

_PUBLIC_AUTH_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/admin/auth/status"),
        ("POST", "/api/admin/auth/login"),
        ("POST", "/api/admin/auth/logout"),
    }
)

PUBLIC_MODE_DISABLED_DOC_PATHS: frozenset[str] = frozenset(
    {
        "/docs",
        "/docs/oauth2-redirect",
        "/redoc",
        "/openapi.json",
    }
)


def get_app_relative_path(scope: Mapping[str, Any]) -> str:
    """
    提取与 FastAPI/Starlette 路由器逐字节一致的应用相对路径。
    直接复用 Starlette 内部 get_route_path(scope)，保留 ASGI root_path 原值语义（不裁剪尾斜杠）。
    """
    return _starlette_get_route_path(scope)  # type: ignore[arg-type]


def normalize_security_path(raw_path: str) -> str:
    """规范化用于安全范围判定的路径：先折叠前导多斜杠，再执行 posixpath.normpath。"""
    collapsed = "/" + raw_path.lstrip("/")
    return posixpath.normpath(collapsed)


def _matches_path_prefix(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(f"{prefix}/")


def is_forced_admin_path(app_rel_path: str, method: str | None = None) -> bool:
    """
    判断应用相对路径是否属于统一强制管理员受管范围（/api/admin*、/api/sync*、/api/demo* 等）。
    同时检查原始路径与规范化路径的段边界匹配，防范双斜杠、路径穿越及兄弟前缀误伤。
    """
    normalized = normalize_security_path(app_rel_path)
    for prefix in _FORCE_ADMIN_PREFIXES:
        if _matches_path_prefix(app_rel_path, prefix) or _matches_path_prefix(normalized, prefix):
            return True
    if method is not None:
        m = method.strip().upper()
        if (m, app_rel_path) in _FORCE_ADMIN_NON_ADMIN_PREFIX_ROUTES or (
            m,
            normalized,
        ) in _FORCE_ADMIN_NON_ADMIN_PREFIX_ROUTES:
            return True
    else:
        if any(
            route_path in (app_rel_path, normalized)
            for _, route_path in _FORCE_ADMIN_NON_ADMIN_PREFIX_ROUTES
        ):
            return True
    return False


def is_public_admin_auth_route(method: str, app_rel_path: str) -> bool:
    """严格原始精确匹配允许匿名访问的 3 条管理认证接口（不做 normpath、不剥尾斜杠、不做 HEAD->GET 映射）。"""
    return (method.upper(), app_rel_path) in _PUBLIC_AUTH_ROUTES


def is_forced_admin_request(method: str, app_rel_path: str) -> bool:
    """判断请求是否必须执行统一管理员鉴权（不豁免 OPTIONS，仅排除精确 3 条匿名认证白名单）。"""
    if is_public_admin_auth_route(method, app_rel_path):
        return False
    return is_forced_admin_path(app_rel_path, method=method)


def is_public_mode_disabled_doc_path(app_rel_path: str) -> bool:
    """判断路径是否属于 PUBLIC_MODE=1 时默认禁用的 API 文档入口（兼容尾斜杠与多斜杠变体）。"""
    return normalize_security_path(app_rel_path) in PUBLIC_MODE_DISABLED_DOC_PATHS


@dataclass(frozen=True)
class ModuleDef:
    module_id: str
    label: str
    description: str
    category: Literal["frontend", "ops", "core"]
    frontend_tab: str | None = None
    protected: bool = False
    primary_routes: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class RouteDef:
    method: str
    path: str
    module_id: str
    label: str
    description: str
    default_access: MinAccessMode
    min_access: MinAccessMode
    protected: bool = False
    local_state_write: bool = False

    @property
    def key(self) -> str:
        return format_route_key(self.method, self.path)


@dataclass(frozen=True)
class RouteAccessDecision:
    method: str
    path: str
    module_id: str
    module_label: str
    route_label: str
    module_enabled: bool
    default_access: MinAccessMode
    override_access: AccessMode | None
    effective_access: AccessMode
    min_access: MinAccessMode
    protected: bool
    local_state_write: bool


def format_route_key(method: str, path: str) -> str:
    return f"{method.strip().upper()} {path.strip()}"


def parse_route_key(raw: str) -> tuple[str, str]:
    if not isinstance(raw, str):
        raise AdminValidationError("路由标识必须是字符串，格式如 'GET /api/overview'")
    cleaned = raw.strip()
    parts = cleaned.split(None, 1)
    if len(parts) != 2:
        raise AdminValidationError(f"路由标识格式无效：{raw}")
    method = parts[0].strip().upper()
    path = parts[1].strip()
    if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"} or not path.startswith("/api/"):
        raise AdminValidationError(f"路由标识格式无效：{raw}")
    return method, path


BUILTIN_MODULES: tuple[ModuleDef, ...] = (
    ModuleDef(
        module_id="overview",
        label="总览与预警",
        description="总览核心指标、重点厂家卡片及交易预警列表与已读操作",
        category="frontend",
        frontend_tab="overview",
        primary_routes=(("GET", "/api/overview"),),
    ),
    ModuleDef(
        module_id="trends",
        label="行情与价格趋势",
        description="机型目录、厂家列表、单 SKU 价格走势与多 SKU 走势对比",
        category="frontend",
        frontend_tab="trends",
        primary_routes=(("GET", "/api/skus"),),
    ),
    ModuleDef(
        module_id="traders",
        label="倒手雷达榜",
        description="高频交易特征评分榜、风险筛选与倒手记录统计",
        category="frontend",
        frontend_tab="traders",
        primary_routes=(("GET", "/api/traders"),),
    ),
    ModuleDef(
        module_id="timeline",
        label="查人时间线",
        description="用户模糊搜索、个人交易画像与历史发帖时间线",
        category="frontend",
        frontend_tab="timeline",
        primary_routes=(("GET", "/api/users/search"), ("GET", "/api/users/{creator}")),
    ),
    ModuleDef(
        module_id="watchlist",
        label="关注列表",
        description="关注用户/机型列表查询、增删及批量导入（支持公网模式按需开放给管理员）",
        category="frontend",
        frontend_tab="watchlist",
        primary_routes=(("GET", "/api/watchlist"),),
    ),
    ModuleDef(
        module_id="calculator",
        label="残值计算器",
        description="残值与溢价计算器所需的实时汇率、计费周期与 SKU 预设",
        category="frontend",
        frontend_tab="calculator",
        primary_routes=(("GET", "/api/calculator/meta"),),
    ),
    ModuleDef(
        module_id="digests",
        label="行情简报",
        description="行情日报/周报浏览，以及后台简报策略配置、手动生成与推送",
        category="frontend",
        frontend_tab=None,
        primary_routes=(("GET", "/api/digests/latest"), ("GET", "/api/digests")),
    ),
    ModuleDef(
        module_id="sync_ops",
        label="采集同步与运维",
        description="手动 RSS 同步、历史重解析、运维状态、定时采集与系统运行参数管理",
        category="ops",
        frontend_tab=None,
    ),
    ModuleDef(
        module_id="demo",
        label="演示数据",
        description="一键导入与清空演示数据集",
        category="ops",
        frontend_tab=None,
    ),
    ModuleDef(
        module_id="ai_parser",
        label="AI 解析与规则调试",
        description="LLM 接入与用量、解析质量报告、单帖调试、动态汇率与非 VPS 过滤词",
        category="ops",
        frontend_tab=None,
    ),
    ModuleDef(
        module_id="notify",
        label="推送通知",
        description="多渠道推送通知配置、测试发送与历史投递日志",
        category="ops",
        frontend_tab=None,
    ),
    ModuleDef(
        module_id="vendor_catalog",
        label="厂家与机型词典",
        description="厂家别名与 SKU 匹配规则词典的增删改查与恢复内置默认",
        category="ops",
        frontend_tab=None,
    ),
    ModuleDef(
        module_id="core_system",
        label="核心系统与认证",
        description="健康探针、管理员认证会话与本服务访问控制中心（受防锁死保护）",
        category="core",
        frontend_tab=None,
        protected=True,
    ),
)

UNCLASSIFIED_MODULE = ModuleDef(
    module_id="unclassified",
    label="未分类接口",
    description="自动发现的未显式分组 /api/* 路由，按安全默认策略纳管",
    category="ops",
    frontend_tab=None,
    protected=False,
)

BUILTIN_ROUTES: tuple[RouteDef, ...] = (
    # --- overview ---
    RouteDef("GET", "/api/overview", "overview", "获取总览统计", "拉取雷达总览指标、重点厂家卡片与同步状态", "public", "public"),
    RouteDef("POST", "/api/alerts/matching", "overview", "查询关注预警", "按机型与用户匹配预警", "public", "public"),
    RouteDef("GET", "/api/alerts", "overview", "查询交易预警", "按类型、严重度与已读状态查询预警列表", "public", "public"),
    RouteDef("POST", "/api/alerts/{alert_id}/read", "overview", "标记单条预警已读", "更新单条预警的服务端已读状态", "public", "public", local_state_write=True),
    RouteDef("POST", "/api/alerts/read-all", "overview", "全部预警标为已读", "批量更新服务端预警已读状态", "public", "public", local_state_write=True),
    # --- trends ---
    RouteDef("POST", "/api/skus/activity", "trends", "关注机型动态", "按机型查询帖子标识及买卖方向", "public", "public"),
    RouteDef("POST", "/api/skus/saved-posts", "trends", "回查收藏原帖", "查询指定帖子的报价和完结状态", "public", "public"),
    RouteDef("GET", "/api/skus/calendar", "trends", "行情日历", "按月回看每日报价和低价机会", "public", "public"),
    RouteDef("GET", "/api/skus/offers", "trends", "捡漏与估价", "同款挂单参考及低于中位数的在售帖", "public", "public"),
    RouteDef("GET", "/api/skus", "trends", "获取机型列表", "获取全部 SKU 统计与溢价中位数摘要", "public", "public"),
    RouteDef("GET", "/api/skus/compare", "trends", "多机型走势对比", "同时对比 2~4 个 SKU 的历史走势曲线", "public", "public"),
    RouteDef("GET", "/api/skus/{sku_key:path}/trend", "trends", "获取单机型走势", "获取指定 SKU 的历史交易点与日级中位数走势", "public", "public"),
    RouteDef("GET", "/api/vendors", "trends", "获取启用厂家列表", "获取前台可见的厂家元信息列表", "public", "public"),
    RouteDef("GET", "/api/admin/trade-records/manual", "trends", "查询已人工校准交易记录", "获取所有已人工校准的交易记录清单（含已解除关联与标记非 VPS 记录）", "admin_only", "admin_only"),
    RouteDef("PATCH", "/api/admin/trade-records/override", "trends", "人工修正交易记录", "管理员主动修正单条交易记录的归属机型、价格与状态并防自动覆盖", "admin_only", "admin_only"),
    RouteDef("POST", "/api/admin/trade-records/reset", "trends", "恢复交易记录自动解析", "撤销单条交易记录的人工校准并按当前规则重新解析", "admin_only", "admin_only"),
    # --- traders ---
    RouteDef("GET", "/api/traders", "traders", "查询倒手雷达榜", "分页查询与筛选高频交易特征评分榜", "public", "public"),
    # --- timeline ---
    RouteDef("GET", "/api/users/search", "timeline", "搜索交易用户", "按关键词搜索发帖用户列表", "public", "public"),
    RouteDef("GET", "/api/users/{creator}", "timeline", "获取用户时间线", "查看指定用户的交易画像、闭环倒手与历史帖子", "public", "public"),
    # --- watchlist ---
    RouteDef("GET", "/api/watchlist", "watchlist", "获取关注列表", "拉取关注用户与关注 SKU 列表", "public", "public"),
    RouteDef("POST", "/api/watchlist", "watchlist", "添加关注项", "向服务端关注列表添加或更新用户/SKU", "public", "public", local_state_write=True),
    RouteDef("POST", "/api/watchlist/import", "watchlist", "批量导入关注列表", "合并或覆盖导入服务端关注列表", "public", "public", local_state_write=True),
    RouteDef("DELETE", "/api/watchlist", "watchlist", "移除关注项", "从服务端关注列表删除指定用户/SKU", "public", "public", local_state_write=True),
    RouteDef("GET", "/api/admin/assets", "calculator", "我的资产", "查看管理员资产列表", "admin_only", "admin_only"),
    RouteDef("PUT", "/api/admin/assets", "calculator", "保存资产", "记录续费日期、成本与提醒", "admin_only", "admin_only"),
    RouteDef("DELETE", "/api/admin/assets/{asset_id}", "calculator", "移除资产", "停止提醒并移除资产", "admin_only", "admin_only"),
    # --- calculator ---
    RouteDef("GET", "/api/calculator/meta", "calculator", "获取残值计算器元数据", "拉取动态汇率、计费周期与 SKU 续费预设", "public", "public"),
    # --- digests ---
    RouteDef("GET", "/api/digests/latest", "digests", "获取最新行情简报", "获取最新一期日报或周报简报", "public", "public"),
    RouteDef("GET", "/api/digests", "digests", "获取历史行情简报", "分页拉取历史行情简报列表", "public", "public"),
    RouteDef("GET", "/api/admin/settings/digest", "digests", "读取简报定时配置", "查看自动日报/周报及推送开关配置", "admin_only", "admin_only"),
    RouteDef("PUT", "/api/admin/settings/digest", "digests", "保存简报定时配置", "更新自动日报/周报及推送策略", "admin_only", "admin_only"),
    RouteDef("POST", "/api/admin/digests/generate", "digests", "手动生成行情简报", "立即触发生成指定周期行情简报", "admin_only", "admin_only"),
    RouteDef("POST", "/api/admin/digests/{digest_id}/push", "digests", "手动推送行情简报", "将指定行情简报推送至已启用的通知渠道", "admin_only", "admin_only"),
    # --- sync_ops ---
    RouteDef("POST", "/api/sync", "sync_ops", "手动触发 RSS 同步", "立即拉取官方 RSS 并执行解析与重算", "admin_only", "admin_only"),
    RouteDef("POST", "/api/admin/reparse", "sync_ops", "执行历史帖子重解析", "按范围重新解析历史帖子并刷新分析指标", "admin_only", "admin_only"),
    RouteDef("GET", "/api/admin/ops/status", "sync_ops", "查询后台运维任务状态", "查询同步与重解析任务进度及租约状态", "admin_only", "admin_only"),
    RouteDef("GET", "/api/admin/settings/rss-sync", "sync_ops", "读取 RSS 定时采集配置", "查看定时采集启停状态、间隔与活跃调度器", "admin_only", "admin_only"),
    RouteDef("PUT", "/api/admin/settings/rss-sync", "sync_ops", "保存 RSS 定时采集配置", "热更新定时采集启停与采集间隔", "admin_only", "admin_only"),
    RouteDef("PATCH", "/api/admin/settings/rss-sync/enabled", "sync_ops", "一键切换 RSS 定时采集", "快速暂停或恢复后台定时采集", "admin_only", "admin_only"),
    RouteDef("DELETE", "/api/admin/settings/rss-sync", "sync_ops", "重置 RSS 定时采集配置", "恢复定时采集配置为环境变量/系统默认", "admin_only", "admin_only"),
    RouteDef("GET", "/api/admin/settings/runtime", "sync_ops", "读取系统运行参数", "查看行情中位数窗口、RSS 地址、时区与会话时长", "admin_only", "admin_only"),
    RouteDef("PUT", "/api/admin/settings/runtime", "sync_ops", "保存系统运行参数", "热更新行情窗口、RSS 地址、时区与会话有效期", "admin_only", "admin_only"),
    RouteDef("DELETE", "/api/admin/settings/runtime", "sync_ops", "重置系统运行参数", "恢复系统运行参数为默认配置", "admin_only", "admin_only"),
    # --- demo ---
    RouteDef("POST", "/api/demo/load", "demo", "导入演示数据", "写入内置演示交易帖并计算演示统计结果", "admin_only", "admin_only"),
    RouteDef("DELETE", "/api/demo", "demo", "清空演示数据", "清除演示数据集，不影响真实 RSS 数据", "admin_only", "admin_only"),
    # --- ai_parser ---
    RouteDef("GET", "/api/admin/settings/ai", "ai_parser", "读取 AI 解析配置", "查看 LLM 开关、模型、限额与脱敏密钥状态", "admin_only", "admin_only"),
    RouteDef("PUT", "/api/admin/settings/ai", "ai_parser", "保存 AI 解析配置", "更新 LLM 接入参数、JSON 模式与调用限额", "admin_only", "admin_only"),
    RouteDef("POST", "/api/admin/settings/ai/test", "ai_parser", "测试 AI 连通性", "测试当前或待保存的 LLM 接口连通性", "admin_only", "admin_only"),
    RouteDef("GET", "/api/admin/ai/usage", "ai_parser", "查看 AI 调用用量", "按天统计 LLM 调用次数、成功率与 Token 消耗", "admin_only", "admin_only"),
    RouteDef("GET", "/api/admin/parser/quality", "ai_parser", "查看解析质量报告", "查看漏斗转化率、低置信度样本与高频未匹配词", "admin_only", "admin_only"),
    RouteDef("POST", "/api/admin/parser/test", "ai_parser", "单帖规则解析调试", "对输入标题正文执行解析并返回完整命中轨迹", "admin_only", "admin_only"),
    RouteDef("GET", "/api/admin/settings/fx", "ai_parser", "读取动态汇率配置", "查看当前生效的外币对人民币换算汇率", "admin_only", "admin_only"),
    RouteDef("PUT", "/api/admin/settings/fx", "ai_parser", "保存动态汇率配置", "热更新解析与残值计算使用的汇率表", "admin_only", "admin_only"),
    RouteDef("POST", "/api/admin/settings/fx/reset", "ai_parser", "重置动态汇率配置", "恢复默认汇率配置", "admin_only", "admin_only"),
    RouteDef("GET", "/api/admin/settings/non-vps-keywords", "ai_parser", "读取非 VPS 过滤词", "查看当前生效的非 VPS 资产排除关键词", "admin_only", "admin_only"),
    RouteDef("PUT", "/api/admin/settings/non-vps-keywords", "ai_parser", "保存非 VPS 过滤词", "热更新非 VPS 资产排除关键词列表", "admin_only", "admin_only"),
    RouteDef("POST", "/api/admin/settings/non-vps-keywords/reset", "ai_parser", "重置非 VPS 过滤词", "恢复内置默认非 VPS 过滤词", "admin_only", "admin_only"),
    # --- notify ---
    RouteDef("GET", "/api/admin/settings/notify", "notify", "读取推送通知配置", "查看 Telegram/Bark/飞书/Webhook 渠道与规则配置", "admin_only", "admin_only"),
    RouteDef("PUT", "/api/admin/settings/notify", "notify", "保存推送通知配置", "热更新推送渠道凭据与告警订阅规则", "admin_only", "admin_only"),
    RouteDef("PUT", "/api/admin/settings/notify/target", "notify", "设置到价推送", "更新指定机型的卖单净溢价上限", "admin_only", "admin_only"),
    RouteDef("POST", "/api/admin/settings/notify/test", "notify", "测试推送通知渠道", "向指定渠道发送测试消息验证连通性", "admin_only", "admin_only"),
    RouteDef("GET", "/api/admin/notify/logs", "notify", "查询推送投递日志", "查看近期告警推送结果与重试记录", "admin_only", "admin_only"),
    # --- vendor_catalog ---
    RouteDef("GET", "/api/admin/vendors", "vendor_catalog", "查询管理厂家词典", "获取全部（含停用）厂家与 SKU 规则词典", "admin_only", "admin_only"),
    RouteDef("POST", "/api/admin/vendors", "vendor_catalog", "新增厂家词典", "创建自定义厂家及其别名与 SKU 规则", "admin_only", "admin_only"),
    RouteDef("PUT", "/api/admin/vendors/{vendor_id}", "vendor_catalog", "更新厂家词典", "编辑指定厂家的别名、优先级、启停与 SKU 规则", "admin_only", "admin_only"),
    RouteDef("DELETE", "/api/admin/vendors/{vendor_id}", "vendor_catalog", "删除厂家词典", "删除指定厂家词典配置", "admin_only", "admin_only"),
    RouteDef("POST", "/api/admin/vendors/reset-defaults", "vendor_catalog", "恢复内置厂家词典", "合并或覆盖恢复内置默认厂家词典", "admin_only", "admin_only"),
    # --- core_system (protected=True) ---
    RouteDef("GET", "/api/healthz", "core_system", "轻量存活探针", "容器与负载均衡健康存活探针（永久受保护）", "public", "public", protected=True),
    RouteDef("GET", "/api/health", "core_system", "系统健康检查", "返回数据库状态与系统运行摘要（永久受保护）", "public", "public", protected=True),
    RouteDef("GET", "/api/services/status", "core_system", "前台服务状态探针", "返回前台各模块可用状态与当前管理员态（永久受保护）", "public", "public", protected=True),
    RouteDef("GET", "/api/admin/auth/status", "core_system", "查询管理认证状态", "前端管理页认证状态只读探针（永久受保护）", "public", "public", protected=True),
    RouteDef("POST", "/api/admin/auth/login", "core_system", "管理员账号登录", "校验账号密码并签发 HttpOnly 会话（永久受保护）", "public", "public", protected=True),
    RouteDef("POST", "/api/admin/auth/logout", "core_system", "管理员退出登录", "吊销当前会话并清理登录 Cookie（永久受保护）", "public", "public", protected=True),
    RouteDef("POST", "/api/admin/auth/verify", "core_system", "验证管理员令牌", "校验 ADMIN_TOKEN 有效性（永久受保护）", "admin_only", "admin_only", protected=True),
    RouteDef("POST", "/api/admin/auth/setup", "core_system", "初始化管理员账号", "首次初始化单管理员账号密码（永久受保护）", "admin_only", "admin_only", protected=True),
    RouteDef("POST", "/api/admin/auth/change-password", "core_system", "修改管理员密码", "修改管理员密码或用户名并吊销存量会话（永久受保护）", "admin_only", "admin_only", protected=True),
    RouteDef("GET", "/api/admin/settings/services", "core_system", "查询服务访问策略", "获取全站服务模块开关与接口访问策略清单（永久受保护）", "admin_only", "admin_only", protected=True),
    RouteDef("PUT", "/api/admin/settings/services", "core_system", "批量保存服务访问策略", "批量更新模块启停与接口访问控制策略（永久受保护）", "admin_only", "admin_only", protected=True),
    RouteDef("PATCH", "/api/admin/settings/services/modules/{module_id}", "core_system", "切换服务模块开关", "一键开启或停用指定服务模块（永久受保护）", "admin_only", "admin_only", protected=True),
    RouteDef("PATCH", "/api/admin/settings/services/routes", "core_system", "更新单接口访问策略", "切换单个 API 接口的公开/仅管理员/停用策略（永久受保护）", "admin_only", "admin_only", protected=True),
    RouteDef("POST", "/api/admin/settings/services/reset", "core_system", "重置全部服务访问策略", "一键恢复所有模块与接口为系统默认策略（永久受保护）", "admin_only", "admin_only", protected=True),
)

_BUILTIN_MODULES_BY_ID: dict[str, ModuleDef] = {m.module_id: m for m in BUILTIN_MODULES}
_BUILTIN_ROUTES_BY_KEY: dict[tuple[str, str], RouteDef] = {
    (r.method, r.path): r for r in BUILTIN_ROUTES
}

_REGISTRY_LOCK = threading.Lock()
_DISCOVERED_ROUTES: dict[tuple[str, str], RouteDef] = {}
_DISCOVERED_ORDER: list[tuple[str, str]] = []
_APP_SYNCED = False


def _is_protected_path(path: str) -> bool:
    if path in _PROTECTED_EXACT_PATHS:
        return True
    return any(path.startswith(prefix) for prefix in _PROTECTED_PREFIXES)


def is_static_protected_route(method: str, path: str) -> bool:
    """
    快速判断路由是否属于静态受保护核心接口。
    仅用于服务访问控制防误停用锁死保护（跳过模块启停与单路由停用检查），绝不用于跳过管理员鉴权。
    """
    m = method.strip().upper()
    if m == "HEAD":
        m = "GET"
    p = path.strip()
    rdef = _BUILTIN_ROUTES_BY_KEY.get((m, p))
    if rdef is not None:
        return rdef.protected
    return _is_protected_path(p)


def _infer_route_def(method: str, path: str) -> RouteDef:
    m = method.strip().upper()
    if m == "HEAD":
        m = "GET"
    p = path.strip()
    existing = _BUILTIN_ROUTES_BY_KEY.get((m, p))
    if existing is not None:
        return existing

    if _is_protected_path(p):
        is_pub_auth = is_public_admin_auth_route(m, p) or p in _PROTECTED_EXACT_PATHS
        min_acc: MinAccessMode = "public" if is_pub_auth else "admin_only"
        return RouteDef(
            method=m,
            path=p,
            module_id="core_system",
            label=f"核心接口 {m} {p}",
            description="自动发现的核心受保护接口",
            default_access=min_acc,
            min_access=min_acc,
            protected=True,
        )

    requires_admin = is_forced_admin_path(p, method=m) and not is_public_admin_auth_route(m, p)
    min_acc = "admin_only" if requires_admin else "public"
    return RouteDef(
        method=m,
        path=p,
        module_id="unclassified",
        label=f"{m} {p}",
        description="自动发现的未分组 API 接口",
        default_access=min_acc,
        min_access=min_acc,
        protected=False,
        local_state_write=(m, p) in LOCAL_STATE_WRITE_ROUTES,
    )


def sync_discovered_routes(app: FastAPI) -> None:
    """将 FastAPI 实际注册的全部 /api/* 路由与静态注册表对齐，自动纳管未显式声明的接口。"""
    global _APP_SYNCED
    discovered: dict[tuple[str, str], RouteDef] = {}
    order: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    live_pairs: list[tuple[str, str]] = []
    live_set: set[tuple[str, str]] = set()
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        path = route.path
        if not path.startswith("/api/"):
            continue
        for raw_method in sorted(route.methods or ()):
            method = str(raw_method).upper()
            if method in {"HEAD", "OPTIONS"}:
                continue
            pair = (method, path)
            if pair not in live_set:
                live_set.add(pair)
                live_pairs.append(pair)

    for rdef in BUILTIN_ROUTES:
        pair = (rdef.method, rdef.path)
        if pair in live_set and pair not in seen:
            discovered[pair] = rdef
            order.append(pair)
            seen.add(pair)

    for pair in live_pairs:
        if pair not in seen:
            discovered[pair] = _infer_route_def(pair[0], pair[1])
            order.append(pair)
            seen.add(pair)

    with _REGISTRY_LOCK:
        _DISCOVERED_ROUTES.clear()
        _DISCOVERED_ROUTES.update(discovered)
        _DISCOVERED_ORDER.clear()
        _DISCOVERED_ORDER.extend(order)
        _APP_SYNCED = True


def _get_active_registry() -> tuple[list[ModuleDef], list[RouteDef], dict[tuple[str, str], RouteDef]]:
    with _REGISTRY_LOCK:
        if _APP_SYNCED and _DISCOVERED_ORDER:
            routes_map = dict(_DISCOVERED_ROUTES)
            routes_list = [_DISCOVERED_ROUTES[k] for k in _DISCOVERED_ORDER]
        else:
            routes_map = dict(_BUILTIN_ROUTES_BY_KEY)
            routes_list = list(BUILTIN_ROUTES)

    modules_list = list(BUILTIN_MODULES)
    if any(r.module_id == UNCLASSIFIED_MODULE.module_id for r in routes_list):
        modules_list.append(UNCLASSIFIED_MODULE)
    return modules_list, routes_list, routes_map


def _get_module_def(module_id: str) -> ModuleDef | None:
    if module_id in _BUILTIN_MODULES_BY_ID:
        return _BUILTIN_MODULES_BY_ID[module_id]
    if module_id == UNCLASSIFIED_MODULE.module_id:
        modules_list, _, _ = _get_active_registry()
        for m in modules_list:
            if m.module_id == module_id:
                return m
    return None


def _get_route_def(method: str, path: str) -> RouteDef | None:
    m = method.strip().upper()
    if m == "HEAD":
        m = "GET"
    p = path.strip()
    _, _, routes_map = _get_active_registry()
    return routes_map.get((m, p))


# ==================== 持久化与单飞单调缓存 ====================


@dataclass
class _PolicyCacheEntry:
    checked_at: float
    revision: int
    modules: dict[str, bool]
    routes: dict[str, AccessMode]
    updated_at: str | None
    source: Literal["default", "db", "error"]
    corrupted: bool = False
    revision_known: bool = True


_POLICY_CACHE_LOCK = threading.Lock()
_POLICY_REFRESH_LOCK = threading.Lock()
_POLICY_CACHE: dict[str, _PolicyCacheEntry] = {}


def invalidate_service_access_cache() -> None:
    with _POLICY_CACHE_LOCK:
        _POLICY_CACHE.clear()


def _db_cache_key(db_path: Path | None = None) -> str:
    resolved = resolve_db_path(db_path)
    target: URL | str = get_database_url_obj(resolved)
    if isinstance(target, URL):
        return target.render_as_string(hide_password=False)
    return str(target)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_revision_value(raw: str | None) -> int:
    if raw is None:
        return 0
    try:
        parsed = json.loads(raw)
    except Exception:
        try:
            return int(str(raw).strip())
        except Exception:
            return 0
    if isinstance(parsed, int) and not isinstance(parsed, bool):
        return max(0, parsed)
    if isinstance(parsed, str):
        try:
            return max(0, int(parsed.strip()))
        except Exception:
            return 0
    if isinstance(parsed, dict) and isinstance(parsed.get("revision"), int):
        return max(0, int(parsed["revision"]))
    return 0


def _read_revision_in_conn(conn: Connection) -> int:
    row = conn.execute(
        select(app_settings.c.value_json).where(app_settings.c.key == SERVICE_ACCESS_REVISION_KEY)
    ).first()
    if row is None:
        return 0
    return _parse_revision_value(row[0])


def _upsert_setting_in_conn(conn: Connection, key: str, value_json: str, now_iso: str) -> None:
    stmt = dialect_insert(conn, app_settings).values(
        key=key,
        value_json=value_json,
        updated_at=now_iso,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["key"],
        set_={
            "value_json": stmt.excluded.value_json,
            "updated_at": stmt.excluded.updated_at,
        },
    )
    conn.execute(stmt)


def _sanitize_stored_policy(
    raw_obj: Any,
    row_updated_at: str | None,
) -> tuple[dict[str, bool], dict[str, AccessMode], str | None, bool]:
    """
    校验并清洗数据库中的策略 JSON。
    返回 (modules_overrides, routes_overrides, updated_at, is_valid)。
    若结构损坏则返回 is_valid=False，调用方回退默认策略且绝不覆写数据库。
    """
    if not isinstance(raw_obj, dict):
        return {}, {}, None, False

    raw_modules = raw_obj.get("modules", {})
    raw_routes = raw_obj.get("routes", {})
    if not isinstance(raw_modules, dict) or not isinstance(raw_routes, dict):
        return {}, {}, None, False

    modules_out: dict[str, bool] = {}
    for mod_id, val in raw_modules.items():
        if not isinstance(mod_id, str) or not isinstance(val, bool):
            return {}, {}, None, False
        mdef = _get_module_def(mod_id)
        if mdef is None or mdef.protected:
            continue
        if val is False:
            modules_out[mod_id] = False

    routes_out: dict[str, AccessMode] = {}
    for raw_key, mode in raw_routes.items():
        if not isinstance(raw_key, str) or not isinstance(mode, str):
            return {}, {}, None, False
        if mode not in VALID_ACCESS_MODES:
            return {}, {}, None, False
        try:
            method, path = parse_route_key(raw_key)
        except AdminValidationError:
            return {}, {}, None, False
        rdef = _get_route_def(method, path) or _infer_route_def(method, path)
        if rdef.protected:
            continue
        effective_mode: AccessMode = mode  # type: ignore[assignment]
        if effective_mode == "public" and rdef.min_access == "admin_only":
            logger.warning(
                "检测到数据库中受限接口被设置为 public，已强制钳制回 admin_only: %s",
                rdef.key,
            )
            effective_mode = "admin_only"
        if rdef.local_state_write or effective_mode != rdef.default_access:
            routes_out[rdef.key] = effective_mode

    updated_at = raw_obj.get("updated_at")
    if not isinstance(updated_at, str) or not updated_at.strip():
        updated_at = row_updated_at
    return modules_out, routes_out, updated_at, True


def _read_policy_entry_in_conn(conn: Connection) -> _PolicyCacheEntry:
    """在既有事务/连接内读取并解析策略与 revision，绝不修改数据库。"""
    now_mono = time.monotonic()
    rows = conn.execute(
        select(
            app_settings.c.key,
            app_settings.c.value_json,
            app_settings.c.updated_at,
        ).where(
            app_settings.c.key.in_(
                [SERVICE_ACCESS_POLICY_KEY, SERVICE_ACCESS_REVISION_KEY]
            )
        )
    ).mappings().all()

    by_key = {str(r["key"]): r for r in rows}
    rev_row = by_key.get(SERVICE_ACCESS_REVISION_KEY)
    revision = _parse_revision_value(rev_row["value_json"] if rev_row else None)

    policy_row = by_key.get(SERVICE_ACCESS_POLICY_KEY)
    if policy_row is None:
        return _PolicyCacheEntry(
            checked_at=now_mono,
            revision=revision,
            modules={},
            routes={},
            updated_at=None,
            source="default",
            corrupted=False,
        )

    try:
        parsed = json.loads(policy_row["value_json"])
    except Exception:
        logger.warning(
            "数据库中 service_access_policy JSON 已损坏，已安全回退默认策略（未覆写数据库）"
        )
        return _PolicyCacheEntry(
            checked_at=now_mono,
            revision=revision,
            modules={},
            routes={},
            updated_at=policy_row["updated_at"],
            source="error",
            corrupted=True,
        )

    modules_out, routes_out, updated_at, valid = _sanitize_stored_policy(
        parsed, policy_row["updated_at"]
    )
    if not valid:
        logger.warning(
            "数据库中 service_access_policy 结构无效，已安全回退默认策略（未覆写数据库）"
        )
        return _PolicyCacheEntry(
            checked_at=now_mono,
            revision=revision,
            modules={},
            routes={},
            updated_at=policy_row["updated_at"],
            source="error",
            corrupted=True,
        )

    source: Literal["default", "db"] = "db" if (modules_out or routes_out) else "default"
    return _PolicyCacheEntry(
        checked_at=now_mono,
        revision=revision,
        modules=modules_out,
        routes=routes_out,
        updated_at=updated_at,
        source=source,
        corrupted=False,
    )


def _load_policy_from_db(db_path: Path | None = None) -> _PolicyCacheEntry:
    now_mono = time.monotonic()
    resolved = resolve_db_path(db_path)
    try:
        with get_conn(resolved) as conn:
            return _read_policy_entry_in_conn(conn)
    except (SQLAlchemyError, OSError) as exc:
        logger.warning("读取服务访问控制策略失败，安全回退默认策略: %s", type(exc).__name__)
        return _PolicyCacheEntry(
            checked_at=now_mono,
            revision=0,
            modules={},
            routes={},
            updated_at=None,
            source="error",
            corrupted=False,
            revision_known=False,
        )


def _publish_cached_snapshot(
    cache_key: str,
    candidate: _PolicyCacheEntry,
) -> _PolicyCacheEntry:
    """
    进程内策略缓存唯一发布入口（严格单调防回退）：
    - 任何携带已知整数 revision 的快照（读刷新、写提交、重置、损坏快照）均比较 candidate.revision < existing.revision；
      低于当前缓存 revision 时无条件拒绝覆写，避免迟到旧提交或旧损坏快照将新策略回退。
    - 无法确定 DB revision 的纯连接异常快照（revision_known=False）绝不覆写已缓存的已知版本基准。
    """
    with _POLICY_CACHE_LOCK:
        existing = _POLICY_CACHE.get(cache_key)
        if not candidate.revision_known:
            if existing is not None and existing.revision_known:
                if existing.source != "error":
                    return existing
                return candidate
            return candidate

        if (
            existing is not None
            and existing.revision_known
            and candidate.revision < existing.revision
        ):
            return existing

        _POLICY_CACHE[cache_key] = candidate
        return candidate


def _get_cached_policy(
    *,
    db_path: Path | None = None,
    force_refresh: bool = False,
    min_revision: int | None = None,
) -> _PolicyCacheEntry:
    cache_key = _db_cache_key(db_path)
    now_mono = time.monotonic()
    with _POLICY_CACHE_LOCK:
        cached = _POLICY_CACHE.get(cache_key)
        meets_min_rev = (
            min_revision is None
            or (cached is not None and cached.revision_known and cached.revision >= min_revision)
        )
        if (
            not force_refresh
            and cached is not None
            and meets_min_rev
            and (now_mono - cached.checked_at) < CACHE_TTL_SECONDS
        ):
            return cached

    # 单飞刷新锁：避免并发重复查库，min_revision 不满足时最多强制直读 DB 一次
    with _POLICY_REFRESH_LOCK:
        now_mono = time.monotonic()
        with _POLICY_CACHE_LOCK:
            cached = _POLICY_CACHE.get(cache_key)
            meets_min_rev = (
                min_revision is None
                or (
                    cached is not None
                    and cached.revision_known
                    and cached.revision >= min_revision
                )
            )
            if (
                not force_refresh
                and cached is not None
                and meets_min_rev
                and (now_mono - cached.checked_at) < CACHE_TTL_SECONDS
            ):
                return cached

        need_forced_db_reload = force_refresh or not meets_min_rev
        if not need_forced_db_reload and cached is not None and cached.source != "error":
            try:
                with get_conn(resolve_db_path(db_path)) as conn:
                    db_rev = _read_revision_in_conn(conn)
                if db_rev == cached.revision:
                    refreshed = _PolicyCacheEntry(
                        checked_at=time.monotonic(),
                        revision=cached.revision,
                        modules=dict(cached.modules),
                        routes=dict(cached.routes),
                        updated_at=cached.updated_at,
                        source=cached.source,
                        corrupted=cached.corrupted,
                        revision_known=True,
                    )
                    return _publish_cached_snapshot(cache_key, refreshed)
            except (SQLAlchemyError, OSError) as exc:
                logger.warning("检查服务访问策略 revision 失败，继续读取/回退: %s", type(exc).__name__)

        loaded = _load_policy_from_db(db_path)
        return _publish_cached_snapshot(cache_key, loaded)


def _update_cache_after_write(
    *,
    db_path: Path | None,
    revision: int,
    modules: dict[str, bool],
    routes: dict[str, AccessMode],
    updated_at: str | None,
) -> None:
    cache_key = _db_cache_key(db_path)
    source: Literal["default", "db"] = "db" if (modules or routes) else "default"
    entry = _PolicyCacheEntry(
        checked_at=time.monotonic(),
        revision=revision,
        modules=dict(modules),
        routes=dict(routes),
        updated_at=updated_at,
        source=source,
        corrupted=False,
        revision_known=True,
    )
    _publish_cached_snapshot(cache_key, entry)


# ==================== 策略评估与能力计算 ====================


def _evaluate_route_with_entry(
    rdef: RouteDef,
    entry: _PolicyCacheEntry,
) -> RouteAccessDecision:
    if rdef.protected:
        return RouteAccessDecision(
            method=rdef.method,
            path=rdef.path,
            module_id=rdef.module_id,
            module_label=(_get_module_def(rdef.module_id) or UNCLASSIFIED_MODULE).label,
            route_label=rdef.label,
            module_enabled=True,
            default_access=rdef.default_access,
            override_access=None,
            effective_access=rdef.default_access,
            min_access=rdef.min_access,
            protected=True,
            local_state_write=rdef.local_state_write,
        )

    mod_def = _get_module_def(rdef.module_id) or UNCLASSIFIED_MODULE
    module_enabled = True if mod_def.protected else entry.modules.get(rdef.module_id, True)
    override = entry.routes.get(rdef.key)

    if override == "public" and rdef.min_access == "admin_only":
        override = "admin_only"

    if not module_enabled:
        effective: AccessMode = "disabled"
    elif override is not None:
        effective = override
    else:
        effective = rdef.default_access

    if effective == "public" and rdef.min_access == "admin_only":
        effective = "admin_only"

    return RouteAccessDecision(
        method=rdef.method,
        path=rdef.path,
        module_id=rdef.module_id,
        module_label=mod_def.label,
        route_label=rdef.label,
        module_enabled=module_enabled,
        default_access=rdef.default_access,
        override_access=override,
        effective_access=effective,
        min_access=rdef.min_access,
        protected=False,
        local_state_write=rdef.local_state_write,
    )


def get_service_access_snapshot(
    *,
    db_path: Path | None = None,
    force_refresh: bool = False,
    min_revision: int | None = None,
) -> _PolicyCacheEntry:
    """获取当前进程内一致的策略快照（支持 min_revision 强制单飞直读一次 DB）。"""
    return _get_cached_policy(
        db_path=db_path,
        force_refresh=force_refresh,
        min_revision=min_revision,
    )


def evaluate_route_access(
    method: str,
    path: str,
    *,
    db_path: Path | None = None,
    min_revision: int | None = None,
    snapshot: _PolicyCacheEntry | None = None,
) -> RouteAccessDecision:
    m = method.strip().upper()
    if m == "HEAD":
        m = "GET"
    p = path.strip()
    rdef = _get_route_def(m, p) or _infer_route_def(m, p)
    entry = (
        snapshot
        if snapshot is not None
        else _get_cached_policy(db_path=db_path, min_revision=min_revision)
    )
    return _evaluate_route_with_entry(rdef, entry)


def _can_caller_invoke(
    method: str,
    path: str,
    *,
    entry: _PolicyCacheEntry,
    is_admin: bool,
    public_mode: bool,
) -> bool:
    rdef = _get_route_def(method, path) or _infer_route_def(method, path)
    decision = _evaluate_route_with_entry(rdef, entry)
    if not decision.module_enabled or decision.effective_access == "disabled":
        return False
    if decision.effective_access == "admin_only":
        return bool(is_admin)
    if decision.local_state_write and public_mode and decision.override_access is None:
        return False
    return True


def _use_server_storage_for_routes(
    routes: frozenset[tuple[str, str]],
    *,
    entry: _PolicyCacheEntry,
    is_admin: bool,
    public_mode: bool,
) -> bool:
    """
    判断指定本地状态写接口组是否应使用服务端存储：
    - PUBLIC_MODE=0：始终使用服务端存储（即便个别写接口被管理员停用，读侧仍展示服务端状态）。
    - PUBLIC_MODE=1：当且仅当组内至少一个接口被显式覆盖为 'public'，
      或被显式覆盖为 'admin_only' 且当前调用方为已认证管理员时，使用服务端存储；
      默认未覆盖或匿名访问 admin_only 时使用浏览器本地存储。
    """
    if not public_mode:
        return True
    overrides = [entry.routes.get(format_route_key(m, p)) for (m, p) in routes]
    if "public" in overrides:
        return True
    if "admin_only" in overrides and is_admin:
        return True
    return False


def can_read_watchlist(
    *,
    is_admin: bool,
    db_path: Path | None = None,
    min_revision: int | None = None,
    snapshot: _PolicyCacheEntry | None = None,
) -> bool:
    entry = (
        snapshot
        if snapshot is not None
        else _get_cached_policy(db_path=db_path, min_revision=min_revision)
    )
    public = is_public_mode()
    return _can_caller_invoke(
        "GET", "/api/watchlist", entry=entry, is_admin=is_admin, public_mode=public
    )


def can_read_watchlist_in_conn(
    conn: Connection,
    *,
    is_admin: bool,
) -> bool:
    """在已持有写锁的事务连接内直读最新策略，判定当前调用方是否具备服务端关注列表读权限。"""
    entry = _read_policy_entry_in_conn(conn)
    public = is_public_mode()
    return _can_caller_invoke(
        "GET", "/api/watchlist", entry=entry, is_admin=is_admin, public_mode=public
    ) and _use_server_storage_for_routes(
        WATCHLIST_WRITE_ROUTES, entry=entry, is_admin=is_admin, public_mode=public
    )


def resolve_watchlist_read_view(
    *,
    is_admin: bool,
    snapshot: _PolicyCacheEntry | None = None,
    db_path: Path | None = None,
    min_revision: int | None = None,
) -> tuple[bool, bool]:
    """基于同一份策略快照同时计算 (use_server_watchlist, identity_sensitive)，消除双读窗口。"""
    entry = (
        snapshot
        if snapshot is not None
        else _get_cached_policy(db_path=db_path, min_revision=min_revision)
    )
    public = is_public_mode()
    anon_view = _can_caller_invoke(
        "GET", "/api/watchlist", entry=entry, is_admin=False, public_mode=public
    ) and _use_server_storage_for_routes(
        WATCHLIST_WRITE_ROUTES, entry=entry, is_admin=False, public_mode=public
    )
    admin_view = _can_caller_invoke(
        "GET", "/api/watchlist", entry=entry, is_admin=True, public_mode=public
    ) and _use_server_storage_for_routes(
        WATCHLIST_WRITE_ROUTES, entry=entry, is_admin=True, public_mode=public
    )
    use_server = admin_view if is_admin else anon_view
    return use_server, (anon_view != admin_view)


def resolve_alerts_read_view(
    *,
    is_admin: bool,
    snapshot: _PolicyCacheEntry | None = None,
    db_path: Path | None = None,
    min_revision: int | None = None,
) -> tuple[bool, bool]:
    """基于同一份策略快照同时计算 (use_server_alerts_read, identity_sensitive)，消除双读窗口。"""
    entry = (
        snapshot
        if snapshot is not None
        else _get_cached_policy(db_path=db_path, min_revision=min_revision)
    )
    public = is_public_mode()
    anon_view = _use_server_storage_for_routes(
        ALERTS_READ_WRITE_ROUTES, entry=entry, is_admin=False, public_mode=public
    )
    admin_view = _use_server_storage_for_routes(
        ALERTS_READ_WRITE_ROUTES, entry=entry, is_admin=True, public_mode=public
    )
    use_server = admin_view if is_admin else anon_view
    return use_server, (anon_view != admin_view)


def should_use_server_watchlist(
    *,
    is_admin: bool,
    db_path: Path | None = None,
    min_revision: int | None = None,
    snapshot: _PolicyCacheEntry | None = None,
) -> bool:
    use_server, _ = resolve_watchlist_read_view(
        is_admin=is_admin,
        snapshot=snapshot,
        db_path=db_path,
        min_revision=min_revision,
    )
    return use_server


def is_watchlist_view_identity_sensitive(
    *,
    db_path: Path | None = None,
    min_revision: int | None = None,
    snapshot: _PolicyCacheEntry | None = None,
) -> bool:
    _, sensitive = resolve_watchlist_read_view(
        is_admin=False,
        snapshot=snapshot,
        db_path=db_path,
        min_revision=min_revision,
    )
    return sensitive


def should_use_server_alerts_read(
    *,
    is_admin: bool,
    db_path: Path | None = None,
    min_revision: int | None = None,
    snapshot: _PolicyCacheEntry | None = None,
) -> bool:
    use_server, _ = resolve_alerts_read_view(
        is_admin=is_admin,
        snapshot=snapshot,
        db_path=db_path,
        min_revision=min_revision,
    )
    return use_server


def is_alerts_read_view_identity_sensitive(
    *,
    db_path: Path | None = None,
    min_revision: int | None = None,
    snapshot: _PolicyCacheEntry | None = None,
) -> bool:
    _, sensitive = resolve_alerts_read_view(
        is_admin=False,
        snapshot=snapshot,
        db_path=db_path,
        min_revision=min_revision,
    )
    return sensitive


def get_watchlist_server_storage_mode(
    *,
    is_admin: bool,
    db_path: Path | None = None,
    min_revision: int | None = None,
    snapshot: _PolicyCacheEntry | None = None,
) -> Literal["server", "browser_local"]:
    return (
        "server"
        if should_use_server_watchlist(
            is_admin=is_admin,
            db_path=db_path,
            min_revision=min_revision,
            snapshot=snapshot,
        )
        else "browser_local"
    )


def compute_service_capabilities(
    *,
    is_admin: bool,
    entry: _PolicyCacheEntry | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    active_entry = entry if entry is not None else _get_cached_policy(db_path=db_path)
    public = is_public_mode()

    wl_readable = _can_caller_invoke(
        "GET", "/api/watchlist", entry=active_entry, is_admin=is_admin, public_mode=public
    )
    wl_can_create = _can_caller_invoke(
        "POST", "/api/watchlist", entry=active_entry, is_admin=is_admin, public_mode=public
    )
    wl_can_import = _can_caller_invoke(
        "POST", "/api/watchlist/import", entry=active_entry, is_admin=is_admin, public_mode=public
    )
    wl_can_delete = _can_caller_invoke(
        "DELETE", "/api/watchlist", entry=active_entry, is_admin=is_admin, public_mode=public
    )
    wl_use_server = wl_readable and _use_server_storage_for_routes(
        WATCHLIST_WRITE_ROUTES, entry=active_entry, is_admin=is_admin, public_mode=public
    )

    alerts_can_mark_read = _can_caller_invoke(
        "POST",
        "/api/alerts/{alert_id}/read",
        entry=active_entry,
        is_admin=is_admin,
        public_mode=public,
    )
    alerts_can_mark_all = _can_caller_invoke(
        "POST",
        "/api/alerts/read-all",
        entry=active_entry,
        is_admin=is_admin,
        public_mode=public,
    )
    alerts_use_server = _use_server_storage_for_routes(
        ALERTS_READ_WRITE_ROUTES, entry=active_entry, is_admin=is_admin, public_mode=public
    )

    digest_card_visible = _can_caller_invoke(
        "GET", "/api/digests", entry=active_entry, is_admin=is_admin, public_mode=public
    )

    return {
        "watchlist": {
            "readable": wl_readable,
            "can_create": wl_can_create,
            "can_import": wl_can_import,
            "can_delete": wl_can_delete,
            "use_server_storage": wl_use_server,
        },
        "alerts_read": {
            "use_server_storage": alerts_use_server,
            "can_mark_read": alerts_can_mark_read,
            "can_mark_all_read": alerts_can_mark_all,
        },
        "digest_card_visible": digest_card_visible,
    }


def get_public_services_status(
    *,
    is_admin: bool,
    db_path: Path | None = None,
    min_revision: int | None = None,
    snapshot: _PolicyCacheEntry | None = None,
) -> dict[str, Any]:
    """
    仅向前台返回前台业务模块状态（不暴露后台运维模块开关与策略详情）与当前调用方结构化能力。
    支持 min_revision 参数或外部已取好的 snapshot，在跨 Worker 写入后按需强制直读一次 DB。
    """
    modules_list, routes_list, routes_map = _get_active_registry()
    entry = (
        snapshot
        if snapshot is not None
        else _get_cached_policy(db_path=db_path, min_revision=min_revision)
    )

    routes_by_module: dict[str, list[RouteDef]] = {m.module_id: [] for m in modules_list}
    for rdef in routes_list:
        routes_by_module.setdefault(rdef.module_id, []).append(rdef)

    modules_payload: dict[str, dict[str, Any]] = {}
    for mod in modules_list:
        if mod.category != "frontend":
            continue
        enabled = True if mod.protected else entry.modules.get(mod.module_id, True)
        if not enabled:
            effective_access: AccessMode = "disabled"
            accessible = False
        else:
            primary_decisions: list[RouteAccessDecision] = []
            if mod.primary_routes:
                for pair in mod.primary_routes:
                    rdef = routes_map.get(pair) or _BUILTIN_ROUTES_BY_KEY.get(pair)
                    if rdef is not None:
                        primary_decisions.append(_evaluate_route_with_entry(rdef, entry))
            if not primary_decisions:
                primary_decisions = [
                    _evaluate_route_with_entry(rdef, entry)
                    for rdef in routes_by_module.get(mod.module_id, [])
                ]

            access_set = {d.effective_access for d in primary_decisions}
            if not access_set or access_set == {"disabled"}:
                effective_access = "disabled"
                accessible = False
            elif "public" in access_set and not (
                mod.primary_routes and "admin_only" in access_set
            ):
                effective_access = "public"
                accessible = True
            elif "admin_only" in access_set:
                effective_access = "admin_only"
                accessible = bool(is_admin)
            else:
                effective_access = "public"
                accessible = True

        modules_payload[mod.module_id] = {
            "enabled": enabled,
            "frontend_tab": mod.frontend_tab,
            "label": mod.label,
            "accessible": accessible,
            "effective_access": effective_access,
        }

    return {
        "is_admin": bool(is_admin),
        "public_mode": is_public_mode(),
        "revision": entry.revision,
        "modules": modules_payload,
        "capabilities": compute_service_capabilities(is_admin=is_admin, entry=entry),
    }


def get_admin_services_snapshot(
    *,
    db_path: Path | None = None,
    force_refresh: bool = True,
) -> dict[str, Any]:
    modules_list, routes_list, _ = _get_active_registry()
    entry = _get_cached_policy(db_path=db_path, force_refresh=force_refresh)

    routes_payload: list[dict[str, Any]] = []
    module_route_counts: dict[str, int] = {m.module_id: 0 for m in modules_list}
    module_customized_counts: dict[str, int] = {m.module_id: 0 for m in modules_list}

    disabled_routes = 0
    admin_only_routes = 0
    public_routes = 0
    customized_routes = 0

    for rdef in routes_list:
        decision = _evaluate_route_with_entry(rdef, entry)
        customized = decision.override_access is not None
        module_route_counts[rdef.module_id] = module_route_counts.get(rdef.module_id, 0) + 1
        if customized:
            customized_routes += 1
            module_customized_counts[rdef.module_id] = (
                module_customized_counts.get(rdef.module_id, 0) + 1
            )

        if decision.effective_access == "disabled":
            disabled_routes += 1
        elif decision.effective_access == "admin_only":
            admin_only_routes += 1
        else:
            public_routes += 1

        routes_payload.append(
            {
                "key": rdef.key,
                "method": rdef.method,
                "path": rdef.path,
                "module_id": rdef.module_id,
                "module_label": decision.module_label,
                "module_enabled": decision.module_enabled,
                "label": rdef.label,
                "description": rdef.description,
                "default_access": rdef.default_access,
                "override_access": decision.override_access,
                "effective_access": decision.effective_access,
                "min_access": rdef.min_access,
                "protected": rdef.protected,
                "customized": customized,
                "local_state_write": rdef.local_state_write,
            }
        )

    modules_payload: list[dict[str, Any]] = []
    disabled_modules = 0
    customized_modules = 0
    for mod in modules_list:
        enabled = True if mod.protected else entry.modules.get(mod.module_id, True)
        if not enabled:
            disabled_modules += 1
        mod_customized = (not mod.protected) and (not enabled)
        if mod_customized:
            customized_modules += 1
        modules_payload.append(
            {
                "module_id": mod.module_id,
                "label": mod.label,
                "description": mod.description,
                "category": mod.category,
                "frontend_tab": mod.frontend_tab,
                "enabled": enabled,
                "default_enabled": True,
                "protected": mod.protected,
                "customized": mod_customized,
                "route_count": module_route_counts.get(mod.module_id, 0),
                "customized_route_count": module_customized_counts.get(mod.module_id, 0),
            }
        )

    return {
        "revision": entry.revision,
        "updated_at": entry.updated_at,
        "source": entry.source,
        "corrupted": entry.corrupted,
        "public_mode": is_public_mode(),
        "summary": {
            "total_modules": len(modules_payload),
            "disabled_modules": disabled_modules,
            "total_routes": len(routes_payload),
            "customized_modules": customized_modules,
            "customized_routes": customized_routes,
            "customized_total": customized_modules + customized_routes,
            "disabled_routes": disabled_routes,
            "admin_only_routes": admin_only_routes,
            "public_routes": public_routes,
        },
        "modules": modules_payload,
        "routes": routes_payload,
    }


# ==================== 策略校验与事务内原子写入 ====================


def _validate_module_toggle(module_id: str, enabled: bool) -> ModuleDef:
    mod = _get_module_def(module_id)
    if mod is None:
        raise AdminNotFoundError(f"未找到指定服务模块：{module_id}")
    if not isinstance(enabled, bool):
        raise AdminValidationError("enabled 必须是布尔值")
    if mod.protected and not enabled:
        raise AdminValidationError(f"核心模块「{mod.label}」受防锁死保护，不允许关闭")
    return mod


def _validate_route_override(
    method: str,
    path: str,
    access_mode: AccessMode | None,
) -> tuple[RouteDef, AccessMode | None]:
    m = method.strip().upper()
    p = path.strip()
    rdef = _get_route_def(m, p)
    if rdef is None:
        raise AdminNotFoundError(f"未找到指定 API 路由：{m} {p}")
    if rdef.protected:
        raise AdminValidationError(f"核心受保护接口「{rdef.key}」不允许修改访问策略或停用")
    if access_mode is None:
        return rdef, None
    if access_mode not in VALID_ACCESS_MODES:
        raise AdminValidationError(f"不支持的访问控制模式：{access_mode}")
    if access_mode == "public" and rdef.min_access == "admin_only":
        raise AdminValidationError(
            f"接口「{rdef.key}」受最小权限护栏保护，禁止降级为公开访问（public）"
        )
    if (not rdef.local_state_write) and access_mode == rdef.default_access:
        return rdef, None
    return rdef, access_mode


def _write_policy_in_conn(
    conn: Connection,
    modules_overrides: dict[str, bool],
    routes_overrides: dict[str, AccessMode],
) -> tuple[int, str]:
    now_iso = _now_iso()
    payload = {
        "modules": dict(sorted(modules_overrides.items())),
        "routes": dict(sorted(routes_overrides.items())),
        "updated_at": now_iso,
    }
    payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    current_rev = _read_revision_in_conn(conn)
    next_rev = current_rev + 1
    _upsert_setting_in_conn(conn, SERVICE_ACCESS_POLICY_KEY, payload_json, now_iso)
    _upsert_setting_in_conn(conn, SERVICE_ACCESS_REVISION_KEY, json.dumps(next_rev), now_iso)
    return next_rev, now_iso


def _persist_policy_changes(
    modules_overrides: dict[str, bool],
    routes_overrides: dict[str, AccessMode],
    *,
    db_path: Path | None = None,
) -> tuple[int, str]:
    resolved = resolve_db_path(db_path)
    try:
        with get_write_conn(resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
            next_rev, now_iso = _write_policy_in_conn(conn, modules_overrides, routes_overrides)
    except SQLAlchemyError as exc:
        logger.warning("保存服务访问控制策略失败: %s", type(exc).__name__)
        raise AdminStorageError("保存服务访问控制策略失败（数据库暂不可用），请稍后重试") from None

    _update_cache_after_write(
        db_path=resolved,
        revision=next_rev,
        modules=modules_overrides,
        routes=routes_overrides,
        updated_at=now_iso,
    )
    api_cache.clear()
    return next_rev, now_iso


def update_module_enabled(
    module_id: str,
    enabled: bool,
    *,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """在写锁事务内原子 Read-Modify-Write 切换模块启停；若原记录损坏则拒绝增量覆盖（409）。"""
    mod = _validate_module_toggle(module_id, enabled)
    resolved = resolve_db_path(db_path)
    try:
        with get_write_conn(resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
            current = _read_policy_entry_in_conn(conn)
            if current.corrupted:
                raise AdminConflictError(
                    "数据库中服务访问策略 JSON 已损坏，为防止覆写原记录已拒绝增量修改；"
                    "请先排查或通过「恢复默认策略」、全量保存（PUT）或 CLI reset-service-policy 恢复"
                )
            modules_next = dict(current.modules)
            routes_next = dict(current.routes)
            if enabled:
                modules_next.pop(mod.module_id, None)
            else:
                modules_next[mod.module_id] = False
            next_rev, now_iso = _write_policy_in_conn(conn, modules_next, routes_next)
    except (AdminConflictError, AdminValidationError, AdminNotFoundError):
        raise
    except SQLAlchemyError as exc:
        logger.warning("切换服务模块开关失败: %s", type(exc).__name__)
        raise AdminStorageError("保存服务访问控制策略失败（数据库暂不可用），请稍后重试") from None

    _update_cache_after_write(
        db_path=resolved,
        revision=next_rev,
        modules=modules_next,
        routes=routes_next,
        updated_at=now_iso,
    )
    api_cache.clear()
    return get_admin_services_snapshot(db_path=resolved, force_refresh=False)


def update_route_access(
    method: str,
    path: str,
    access_mode: AccessMode | None,
    *,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """在写锁事务内原子 Read-Modify-Write 更新单接口策略；若原记录损坏则拒绝增量覆盖（409）。"""
    rdef, normalized_override = _validate_route_override(method, path, access_mode)
    resolved = resolve_db_path(db_path)
    try:
        with get_write_conn(resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
            current = _read_policy_entry_in_conn(conn)
            if current.corrupted:
                raise AdminConflictError(
                    "数据库中服务访问策略 JSON 已损坏，为防止覆写原记录已拒绝增量修改；"
                    "请先排查或通过「恢复默认策略」、全量保存（PUT）或 CLI reset-service-policy 恢复"
                )
            modules_next = dict(current.modules)
            routes_next = dict(current.routes)
            if normalized_override is None:
                routes_next.pop(rdef.key, None)
            else:
                routes_next[rdef.key] = normalized_override
            next_rev, now_iso = _write_policy_in_conn(conn, modules_next, routes_next)
    except (AdminConflictError, AdminValidationError, AdminNotFoundError):
        raise
    except SQLAlchemyError as exc:
        logger.warning("更新单接口访问策略失败: %s", type(exc).__name__)
        raise AdminStorageError("保存服务访问控制策略失败（数据库暂不可用），请稍后重试") from None

    _update_cache_after_write(
        db_path=resolved,
        revision=next_rev,
        modules=modules_next,
        routes=routes_next,
        updated_at=now_iso,
    )
    api_cache.clear()
    return get_admin_services_snapshot(db_path=resolved, force_refresh=False)


def save_service_access_policy(
    *,
    modules: dict[str, bool],
    routes: dict[str, AccessMode | None],
    db_path: Path | None = None,
) -> dict[str, Any]:
    if not isinstance(modules, dict) or not isinstance(routes, dict):
        raise AdminValidationError("modules 与 routes 必须是对象")

    modules_next: dict[str, bool] = {}
    for mod_id, enabled in modules.items():
        if not isinstance(mod_id, str):
            raise AdminValidationError("模块 ID 必须是字符串")
        try:
            mod = _validate_module_toggle(mod_id, enabled)
        except AdminNotFoundError as exc:
            raise AdminValidationError(str(exc)) from exc
        if not enabled:
            modules_next[mod.module_id] = False

    routes_next: dict[str, AccessMode] = {}
    for raw_key, mode in routes.items():
        method, path = parse_route_key(raw_key)
        try:
            rdef = _get_route_def(method, path)
            if rdef is None:
                raise AdminValidationError(f"未找到指定 API 路由：{method} {path}")
            if rdef.protected:
                if mode is not None:
                    raise AdminValidationError(
                        f"核心受保护接口「{rdef.key}」不允许修改访问策略或停用"
                    )
                continue
            _, normalized_override = _validate_route_override(method, path, mode)
        except AdminNotFoundError as exc:
            raise AdminValidationError(str(exc)) from exc
        if normalized_override is not None:
            routes_next[rdef.key] = normalized_override

    _persist_policy_changes(modules_next, routes_next, db_path=db_path)
    return get_admin_services_snapshot(db_path=db_path, force_refresh=False)


def reset_service_access_policy(*, db_path: Path | None = None) -> dict[str, Any]:
    _persist_policy_changes({}, {}, db_path=db_path)
    return get_admin_services_snapshot(db_path=db_path, force_refresh=False)
