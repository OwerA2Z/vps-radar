from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timedelta, timezone, tzinfo
import inspect
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import socket
import threading
import time
from typing import Any, Iterator, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from sqlalchemy import Integer, Text, cast, delete, func, literal, select, update
from sqlalchemy.engine import Connection, URL, make_url
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from app.cache import api_cache
from app.crypto import (
    CryptoDecryptionError,
    ENCRYPTED_PREFIX,
    decrypt_secret,
    encrypt_secret,
    is_forbidden_plaintext_secret,
)
from app.config import (
    DEFAULT_DISPLAY_TIMEZONE,
    DEFAULT_FX_RATES,
    VENDORS_PATH,
    get_database_url_obj,
    get_display_timezone,
    get_display_timezone_name,
    get_fx_rates,
    get_llm_config,
    get_median_window_days,
    get_notify_allow_private_urls,
    get_rss_url,
    get_session_ttl_hours,
    get_sync_interval_seconds,
    is_scheduler_enabled,
)
from app.db import (
    ADVISORY_LOCK_ADMIN,
    ADVISORY_LOCK_LLM_USAGE,
    app_settings,
    dialect_insert,
    get_conn,
    get_engine,
    get_write_conn,
    llm_usage_daily,
    vendor_catalog,
)

logger = logging.getLogger(__name__)

AI_SETTINGS_KEY = "llm_config"
NOTIFY_SETTINGS_KEY = "notify_settings"
FX_SETTINGS_KEY = "fx_rates"
NON_VPS_KEYWORDS_KEY = "non_vps_keywords"
DIGEST_SETTINGS_KEY = "digest_settings"
DIGEST_REVISION_KEY = "digest_revision"
RSS_SYNC_SETTINGS_KEY = "rss_sync_settings"
WORKER_HEARTBEAT_KEY = "worker_heartbeat"
WEB_SCHEDULER_LEASE_KEY = "web_scheduler_lease"
SCHEDULER_LEASE_KEY = WEB_SCHEDULER_LEASE_KEY
SCHEDULER_LEASE_GEN_KEY = "scheduler_lease_generation"
DEFAULT_WORKER_HEARTBEAT_MAX_AGE_SECONDS = 90
DEFAULT_WEB_SCHEDULER_LEASE_TTL_SECONDS = 90
RSS_SYNC_MIN_INTERVAL_SECONDS = 30
RSS_SYNC_MAX_INTERVAL_SECONDS = 86400
RUNTIME_SETTINGS_KEY = "runtime_settings"
RUNTIME_MEDIAN_WINDOW_MIN_DAYS = 7
RUNTIME_MEDIAN_WINDOW_MAX_DAYS = 365
RUNTIME_SESSION_TTL_MIN_HOURS = 1
RUNTIME_SESSION_TTL_MAX_HOURS = 2160
RUNTIME_RSS_URL_MAX_LEN = 2048
RUNTIME_TIMEZONE_MAX_LEN = 64
DEFAULT_RSS_URL = "https://rss.nodeseek.com/"
_NOTIFY_SECRET_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("telegram", "bot_token", "clear_bot_token"),
    ("bark", "device_key", "clear_device_key"),
    ("feishu", "webhook_url", "clear_webhook_url"),
    ("feishu", "secret", "clear_secret"),
    ("webhook", "url", "clear_url"),
    ("webhook", "bearer_token", "clear_bearer_token"),
)
EDITABLE_FX_CURRENCIES = ("USD", "CAD", "EUR", "HKD", "JPY")
MAX_NON_VPS_KEYWORDS = 300
MAX_NON_VPS_KEYWORD_LEN = 64
DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"
DEFAULT_BARK_SERVER_URL = "https://api.day.app"
VALID_NOTIFY_CHANNELS = ("telegram", "bark", "feishu", "webhook")
VALID_NOTIFY_ALERT_TYPES = ("bargain_drop", "price_spike", "flip_loop", "high_freq_trader")
_NOTIFY_ALERT_TYPE_ALIASES: dict[str, str] = {"high_freq": "high_freq_trader"}
VALID_NOTIFY_MIN_SEVERITIES = ("info", "medium", "high")
VALID_SUB_DIRECTIONS = ("sell", "buy", "any")
_QUIET_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_SUB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
VENDOR_SEEDED_KEY = "vendor_catalog_seeded"
VENDOR_REVISION_KEY = "vendor_catalog_revision"
WATCHLIST_REVISION_KEY = "watchlist_revision"
ALERTS_READ_REVISION_KEY = "alerts_read_revision"
TRADE_RECORDS_REVISION_KEY = "trade_records_revision"
OPS_STATE_KEY_PREFIX = "ops_state:"
VALID_OP_NAMES = ("sync", "reparse")
DEFAULT_OP_LEASE_SECONDS = 120
OP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
MAX_RECENT_OPS = 20

MAX_AI_TEST_RESPONSE_BYTES = 65536
MAX_AI_REFINE_RESPONSE_BYTES = 131072
MAX_REGEX_BRACE_UPPER = 16
MAX_REGEX_UNCERTAIN_REPEATS = 2

VALID_LLM_JSON_MODES = ("auto", "on", "off")
DEFAULT_LLM_JSON_MODE = "auto"
DEFAULT_LLM_MAX_CALLS_PER_ROUND = 20
DEFAULT_LLM_MAX_CALLS_PER_DAY = 200
MAX_LLM_CALLS_PER_ROUND = 500
MAX_LLM_CALLS_PER_DAY = 50000

VENDOR_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
SKU_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}:[a-z0-9][a-z0-9._-]{0,63}$")
QUANTIFIER_BRACE_FULL_RE = re.compile(r"^\{(\s*\d*\s*(?:,\s*\d*\s*)?)\}")
_CHAT_COMPLETIONS_SUFFIX_RE = re.compile(r"(?:/chat/completions)+$", re.IGNORECASE)
_OPENAI_O_SERIES_RE = re.compile(
    r"^(?:openai/)?(?:o1|o3|o4)(?:$|[-_.:@])",
    re.IGNORECASE,
)
_OPENAI_NEXTGEN_GPT_RE = re.compile(
    r"^(?:openai/)?gpt-(?:5|6)(?:$|[-_.:@])",
    re.IGNORECASE,
)
_OPENAI_REASONING_NONE_MODEL_RE = re.compile(
    r"^(?:openai/)?gpt-6-luna(?:$|[-_.:@])",
    re.IGNORECASE,
)
_DEEPSEEK_THINKING_TOGGLE_MODEL_RE = re.compile(
    r"^(?:deepseek/)?(?:deepseek-flash|deepseek-v4)(?:$|[-_.:@])",
    re.IGNORECASE,
)
_REASONING_MODEL_RE = re.compile(
    r"(?:^|/)(?:deepseek-reasoner(?:[-:@].*)?|o1(?:[-_.:@].*)?|o3(?:[-_.:@].*)?|o4(?:[-_.:@].*)?|deepseek-r1(?:[-:@].*)?)$",
    re.IGNORECASE,
)

# 历史内置兼容前缀保留为对应内置厂家专属命名空间，禁止其他厂家占用
RESERVED_VENDOR_IDS: dict[str, str] = {
    "bwh": "bandwagonhost",
}

VALID_RENEW_CURRENCIES = {"CNY", "USD", "CAD", "EUR", "HKD", "JPY"}
VALID_BILLING_CYCLES = {"monthly", "quarterly", "semi_annual", "yearly", "biennial", "triennial"}
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_FORBIDDEN_LINK_LOCAL_OR_UNSPECIFIED_V4 = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("100.100.100.200/32"),  # 阿里云 ECS 元数据
    ipaddress.ip_network("192.0.0.192/32"),      # Oracle Cloud 元数据
)
_FORBIDDEN_LINK_LOCAL_OR_UNSPECIFIED_V6 = (
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("fd00:ec2::254/128"),   # AWS EC2 IPv6 元数据
)
_ALLOWED_ENV_RSS_PRIVATE_V4 = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
)
_ALLOWED_ENV_RSS_PRIVATE_V6 = (
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
)
_RSS_PRIVATE_BLOCKED_MSG = (
    "目标地址属于受限私网或本机地址，已拒绝出站"
    "（仅默认允许公网地址或运维环境变量 NODESEEK_RSS_URL 指定的固定地址）"
)
_RSS_METADATA_BLOCKED_MSG = "目标地址属于受限云元数据或链路本地地址，已拒绝出站"


class AdminValidationError(ValueError):
    """管理后台输入校验失败（映射为 HTTP 422）。"""


class AdminNotFoundError(ValueError):
    """管理后台目标资源不存在（映射为 HTTP 404）。"""


class AdminConflictError(ValueError):
    """管理后台资源冲突（映射为 HTTP 409）。"""


class AdminStorageError(RuntimeError):
    """管理后台数据库持久化失败（映射为 HTTP 503，仅携带固定安全文案，绝不暴露 SQL/参数）。"""


class AIOutboundError(RuntimeError):
    """AI 出站请求失败的结构化异常（仅携带本地固定安全错误文案）。"""

    def __init__(self, code: str, message: str, *, status_code: int | None = None, latency_ms: int = 0):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.latency_ms = latency_ms


class NotifyOutboundError(RuntimeError):
    """推送出站请求失败的结构化异常（仅携带本地固定安全错误文案）。"""

    def __init__(self, code: str, message: str, *, status_code: int | None = None, latency_ms: int = 0):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.latency_ms = latency_ms


_DEFAULT_VENDORS_LOCK = threading.Lock()
_DEFAULT_VENDORS_RAW: dict[str, Any] | None = None
_BUILTIN_VENDOR_SKU_KEYS: dict[str, set[str]] = {}
_BUILTIN_DISPLAY_NAMES: dict[str, str] = {}

_CATALOG_CACHE_LOCK = threading.Lock()
# key: (db_cache_key, include_disabled) -> (revision, catalog_dict)
_CATALOG_CACHE: dict[tuple[str, bool], tuple[int, dict[str, Any]]] = {}

_FX_CACHE_LOCK = threading.Lock()
# key: db_cache_key -> (revision, state["db" | "fallback"], rates_or_none)
_FX_CACHE: dict[str, tuple[int, str, dict[str, float] | None]] = {}

_JSON_MODE_FALLBACK_LOCK = threading.Lock()
# key: (normalized_base_url, model_lower) -> 不支持 response_format=json_object
_JSON_MODE_UNSUPPORTED: set[tuple[str, str]] = set()
_JSON_MODE_CACHE_EPOCH = 0

_ACTIVE_DB_PATH: ContextVar[Path | None] = ContextVar("vps_radar_active_db_path", default=None)
_PINNED_CATALOG: ContextVar[dict[str, Any] | None] = ContextVar("vps_radar_pinned_catalog", default=None)


@contextmanager
def active_db_path(db_path: Path | None) -> Iterator[None]:
    """在当前调用上下文透传 db_path，不改变 parse_trade_post 等函数原有调用签名。"""
    if db_path is None:
        yield
        return
    token = _ACTIVE_DB_PATH.set(db_path)
    try:
        yield
    finally:
        _ACTIVE_DB_PATH.reset(token)


@contextmanager
def pinned_vendor_catalog(catalog: dict[str, Any]) -> Iterator[None]:
    """在批量重解析期间固定一份目录快照，确保同批帖子使用一致词典且不反复查库。"""
    token = _PINNED_CATALOG.set(catalog)
    try:
        yield
    finally:
        _PINNED_CATALOG.reset(token)


def resolve_db_path(db_path: Path | None = None) -> Path | None:
    return db_path if db_path is not None else _ACTIVE_DB_PATH.get()


def _load_default_vendors_raw() -> dict[str, Any]:
    global _DEFAULT_VENDORS_RAW
    with _DEFAULT_VENDORS_LOCK:
        if _DEFAULT_VENDORS_RAW is None:
            with VENDORS_PATH.open("r", encoding="utf-8") as f:
                data = json.load(f)
            _DEFAULT_VENDORS_RAW = data
            _BUILTIN_VENDOR_SKU_KEYS.clear()
            _BUILTIN_DISPLAY_NAMES.clear()
            for v in data.get("vendors", []):
                vid = str(v["id"]).strip()
                _BUILTIN_DISPLAY_NAMES[vid] = str(v.get("display_name") or v["name"]).strip()
                _BUILTIN_VENDOR_SKU_KEYS[vid] = {
                    str(s["sku_key"]).strip() for s in v.get("skus", []) if s.get("sku_key")
                }
        return _DEFAULT_VENDORS_RAW


def _db_target_key_and_missing(db_path: Path | None = None) -> tuple[str, bool]:
    """返回数据库目标缓存键，以及若为普通本地 SQLite 文件且尚未创建则返回 missing=True。"""
    target: URL | str = get_database_url_obj(db_path)
    if isinstance(target, URL):
        parsed = target
        cache_key = target.render_as_string(hide_password=False)
    else:
        cache_key = str(target)
        try:
            parsed = make_url(cache_key)
        except Exception:
            # URL 解析失败时绝不误判为 missing=True，交由后续 get_engine 走错误边界处理
            return cache_key, False
    if parsed.drivername.startswith("sqlite"):
        uri_param = parsed.query.get("uri", "")
        if isinstance(uri_param, (list, tuple)):
            uri_param = uri_param[-1] if uri_param else ""
        is_uri = str(uri_param).strip().lower() in {"1", "true", "yes"}
        if is_uri:
            # SQLite URI 模式（uri=true）不做手工路径预判，交由真实连接与查询判定
            return cache_key, False
        db_name = parsed.database or ""
        if db_name and db_name != ":memory:" and not Path(db_name).exists():
            return cache_key, True
    return cache_key, False


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _next_monotonic_iso(prev_max: str | None) -> str:
    now = datetime.now(timezone.utc)
    candidate = now.isoformat()
    if prev_max and candidate <= prev_max:
        try:
            prev_dt = datetime.fromisoformat(prev_max.replace("Z", "+00:00"))
            candidate = (prev_dt + timedelta(microseconds=1)).isoformat()
        except ValueError:
            candidate = (now + timedelta(milliseconds=1)).isoformat()
    return candidate


def _env_flag(name: str) -> bool:
    return os.getenv(name, "0").strip().lower() in {"1", "true", "yes", "on"}


def _contains_illegal_text_chars(val: str, forbid_control: bool = True) -> bool:
    if "\x00" in val:
        return True
    for ch in val:
        code = ord(ch)
        if 0xD800 <= code <= 0xDFFF:
            return True
        if forbid_control and (code < 32 or code == 127):
            return True
    return False


def _validate_text(
    val: Any,
    field_name: str,
    *,
    required: bool = False,
    max_len: int = 200,
    forbid_control: bool = True,
) -> str:
    if not isinstance(val, str):
        raise AdminValidationError(f"{field_name} 必须是字符串")
    if _contains_illegal_text_chars(val, forbid_control=forbid_control):
        raise AdminValidationError(f"{field_name} 包含非法控制字符或 NUL/无效编码字符")
    cleaned = val.strip()
    if required and not cleaned:
        raise AdminValidationError(f"{field_name} 不能为空")
    if len(cleaned) > max_len:
        raise AdminValidationError(f"{field_name} 长度不能超过 {max_len} 个字符")
    return cleaned


def _is_private_or_local_host(hostname: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return True
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        return True
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        return True
    return False


def _strip_chat_completions_path(path: str) -> str:
    """剥离路径末尾误粘贴的 /chat/completions（忽略大小写与尾部多余斜杠）。"""
    cleaned = (path or "").rstrip("/")
    cleaned = _CHAT_COMPLETIONS_SUFFIX_RE.sub("", cleaned)
    return cleaned.rstrip("/")


def is_openai_o_series_model(model_name: str | None) -> bool:
    """识别 OpenAI o 系列模型（o1/o3/o4 及其变体，必须使用 max_completion_tokens 且省略 temperature）。"""
    cleaned = (model_name or "").strip().lower()
    if not cleaned:
        return False
    return bool(_OPENAI_O_SERIES_RE.match(cleaned))


def is_openai_nextgen_gpt_model(model_name: str | None) -> bool:
    """识别 OpenAI 新代推理兼容模型（gpt-5* / gpt-6*），使用 max_completion_tokens 且省略 temperature。"""
    cleaned = (model_name or "").strip().lower()
    if not cleaned:
        return False
    return bool(_OPENAI_NEXTGEN_GPT_RE.match(cleaned))


def supports_reasoning_effort_none(model_name: str | None) -> bool:
    """仅对明确支持 reasoning_effort='none' 的模型（如 gpt-6-luna）返回 True。"""
    cleaned = (model_name or "").strip().lower()
    if not cleaned:
        return False
    return bool(_OPENAI_REASONING_NONE_MODEL_RE.match(cleaned))


def is_reasoning_model(model_name: str | None) -> bool:
    """识别常见不支持 temperature 参数的推理类模型（OpenAI o 系列 / deepseek-reasoner / r1 等）。"""
    cleaned = (model_name or "").strip().lower()
    if not cleaned:
        return False
    if is_openai_o_series_model(cleaned) or _REASONING_MODEL_RE.search(cleaned):
        return True
    leaf = cleaned.rsplit("/", 1)[-1]
    return leaf.endswith("-reasoner") or leaf == "r1" or leaf.endswith("-r1")


def _is_deepseek_official_host(base_url: str | None) -> bool:
    cleaned = (base_url or "").strip()
    if not cleaned:
        return False
    try:
        host = (urlsplit(cleaned).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return host == "api.deepseek.com"


def build_ai_chat_payload(
    *,
    base_url: str,
    model: str,
    messages: list[dict[str, Any]],
    temperature: float | int | None = 0.1,
    max_tokens: int | None = None,
    response_format: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    统一构造 OpenAI 兼容 /chat/completions 请求体：
    - OpenAI o 系列使用 max_completion_tokens 且省略 temperature；
    - OpenAI 新代推理兼容模型（gpt-5* / gpt-6* 如 gpt-6-luna）显式设 reasoning_effort='none'、
      使用 max_completion_tokens 且省略 temperature；
    - 其他推理模型省略 temperature；常规非推理模型保留 temperature；
    - DeepSeek 官方域名（api.deepseek.com）调用 deepseek-flash / deepseek-v4-* 时显式关闭 thinking 提速；
    - 可选注入 response_format（默认 None，保持连通性测试最小载荷兼容）。
    """
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
    }
    o_series = is_openai_o_series_model(model)
    nextgen_gpt = is_openai_nextgen_gpt_model(model)
    reasoning = is_reasoning_model(model)

    if max_tokens is not None:
        if o_series or nextgen_gpt:
            payload["max_completion_tokens"] = int(max_tokens)
        else:
            payload["max_tokens"] = int(max_tokens)

    if supports_reasoning_effort_none(model):
        payload["reasoning_effort"] = "none"

    if temperature is not None and not reasoning and not nextgen_gpt:
        payload["temperature"] = temperature

    if _is_deepseek_official_host(base_url) and _DEEPSEEK_THINKING_TOGGLE_MODEL_RE.match((model or "").strip()):
        payload["thinking"] = {"type": "disabled"}

    if response_format is not None:
        payload["response_format"] = response_format

    return payload


def _extract_valid_completion_content(data: dict[str, Any]) -> str:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        return ""
    msg = first.get("message")
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    return ""


def validate_ai_base_url(raw: Any) -> str:
    """
    统一出站 AI Base URL 安全校验（保存、连通性测试与实际 LLM 调用共用）：
    - 禁止用户信息（username/password）、query string（?）、fragment（#）、NUL 与控制字符；
    - 所有 URL 解析异常统一转为 AdminValidationError（映射为 422）；
    - 默认禁止私有/环回/链路本地/保留 IP 与 localhost（需 LLM_ALLOW_PRIVATE_URLS=1 放行）；
    - 公网目标要求 https://（除非 LLM_ALLOW_INSECURE_HTTP=1 显式放行）；
    - 自动剥离误粘在末尾的 /chat/completions（忽略大小写与多余尾斜杠）。
    """
    cleaned = _validate_text(raw if raw is not None else "", "base_url", required=False, max_len=500)
    if not cleaned:
        return ""
    if any(ch.isspace() for ch in cleaned):
        raise AdminValidationError("base_url 不能包含空白字符")
    if "?" in cleaned or "#" in cleaned:
        raise AdminValidationError("base_url 不能包含查询参数（?）或片段（#）")

    try:
        parsed = urlsplit(cleaned)
        _ = parsed.port
    except ValueError as exc:
        raise AdminValidationError("base_url 格式无效") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise AdminValidationError("base_url 仅支持 http:// 或 https:// 协议")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise AdminValidationError("base_url 不允许包含用户信息或凭据（@）")
    if parsed.query or parsed.fragment:
        raise AdminValidationError("base_url 不能包含查询参数或片段")
    if not parsed.netloc or not parsed.hostname:
        raise AdminValidationError("base_url 缺少有效主机名")

    is_private = _is_private_or_local_host(parsed.hostname)
    allow_private = _env_flag("LLM_ALLOW_PRIVATE_URLS")
    allow_insecure_http = _env_flag("LLM_ALLOW_INSECURE_HTTP")

    if is_private and not allow_private:
        raise AdminValidationError(
            "默认禁止连接本机或内网地址，如需连接自建 Ollama/One-API 请设置环境变量 LLM_ALLOW_PRIVATE_URLS=1"
        )
    if not is_private and scheme != "https" and not allow_insecure_http:
        raise AdminValidationError(
            "公网 AI 接口必须使用 https:// 协议（如需放行明文 HTTP 请设置 LLM_ALLOW_INSECURE_HTTP=1）"
        )

    clean_path = _strip_chat_completions_path(parsed.path or "")
    return f"{scheme}://{parsed.netloc}{clean_path}"


# 保持向后兼容别名
validate_base_url = validate_ai_base_url


def _normalize_url_origin_path(url: str) -> tuple[str, str, int, str] | None:
    cleaned = (url or "").strip().rstrip("/")
    if not cleaned:
        return None
    try:
        parsed = urlsplit(cleaned)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
        path = _strip_chat_completions_path(parsed.path or "")
        if not scheme or not host:
            return None
        return (scheme, host, port, path)
    except ValueError:
        return None


# 保持一致语义的内部别名
_normalize_target_url = _normalize_url_origin_path


def validate_timeout_seconds(raw: Any) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise AdminValidationError("timeout_seconds 必须是数字")
    val = float(raw)
    if not math.isfinite(val) or val < 3.0 or val > 60.0:
        raise AdminValidationError("timeout_seconds 必须在 3~60 秒之间")
    return round(val, 2)


def validate_llm_json_mode(raw: Any, *, default: str = DEFAULT_LLM_JSON_MODE) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    if not isinstance(raw, str):
        raise AdminValidationError("json_mode 必须是 auto / on / off")
    norm = raw.strip().lower()
    if norm not in VALID_LLM_JSON_MODES:
        raise AdminValidationError("json_mode 必须是 auto / on / off")
    return norm


def validate_llm_quota(raw: Any, field_name: str, *, default: int, max_val: int) -> int:
    if raw is None or raw == "":
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise AdminValidationError(f"{field_name} 必须是整数")
    if raw < 0 or raw > max_val:
        raise AdminValidationError(f"{field_name} 必须在 0~{max_val} 之间（0 表示不限）")
    return int(raw)


def _json_mode_cache_key(base_url: str, model: str) -> tuple[str, str]:
    norm = _normalize_url_origin_path(base_url)
    url_key = f"{norm[0]}://{norm[1]}:{norm[2]}{norm[3]}" if norm is not None else (base_url or "").strip().lower().rstrip("/")
    return (url_key, (model or "").strip().lower())


def get_llm_json_mode_cache_epoch() -> int:
    with _JSON_MODE_FALLBACK_LOCK:
        return _JSON_MODE_CACHE_EPOCH


def is_llm_json_mode_unsupported(base_url: str, model: str) -> bool:
    key = _json_mode_cache_key(base_url, model)
    with _JSON_MODE_FALLBACK_LOCK:
        return key in _JSON_MODE_UNSUPPORTED


def mark_llm_json_mode_unsupported(
    base_url: str,
    model: str,
    *,
    expected_epoch: int | None = None,
) -> bool:
    key = _json_mode_cache_key(base_url, model)
    with _JSON_MODE_FALLBACK_LOCK:
        if expected_epoch is not None and _JSON_MODE_CACHE_EPOCH != expected_epoch:
            return False
        _JSON_MODE_UNSUPPORTED.add(key)
        return True


def clear_llm_json_mode_fallback_cache() -> None:
    global _JSON_MODE_CACHE_EPOCH
    with _JSON_MODE_FALLBACK_LOCK:
        _JSON_MODE_CACHE_EPOCH += 1
        _JSON_MODE_UNSUPPORTED.clear()


def mask_api_key(api_key: str | None) -> str:
    key = (api_key or "").strip()
    if not key:
        return ""
    if len(key) <= 8:
        return "****"
    if key.startswith("sk-") and len(key) >= 10:
        return f"sk-****{key[-4:]}"
    return f"{key[:3]}****{key[-4:]}"


def _sanitize_public_base_url(raw: str) -> str:
    """对外展示 base_url 前剥离凭据/查询串/片段，畸形或含歧义 '@' 的 URL 一律置空。"""
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    if _contains_illegal_text_chars(cleaned, forbid_control=True) or any(ch.isspace() for ch in cleaned):
        return ""
    try:
        if "://" not in cleaned:
            return ""
        after_scheme = cleaned.split("://", 1)[1]
        before_qf = re.split(r"[?#]", after_scheme, maxsplit=1)[0]
        if before_qf.count("@") > 1:
            return ""
        parsed = urlsplit(cleaned)
        scheme = (parsed.scheme or "").lower()
        if scheme not in {"http", "https"}:
            return ""
        host = parsed.hostname
        if not host:
            return ""
        port = parsed.port
        host_fmt = f"[{host}]" if ":" in host else host
        port_part = f":{port}" if port is not None else ""
        path = _strip_chat_completions_path(parsed.path or "")
        return f"{scheme}://{host_fmt}{port_part}{path}"
    except ValueError:
        return ""


def _format_ai_host_header(hostname: str, explicit_port: int | None) -> str:
    host_fmt = f"[{hostname}]" if ":" in hostname else hostname
    if explicit_port is None:
        return host_fmt
    return f"{host_fmt}:{explicit_port}"


def _encode_ai_sni_hostname(hostname: str) -> str:
    try:
        return hostname.encode("idna").decode("ascii")
    except UnicodeError:
        return hostname


def _resolve_and_verify_ai_host(hostname: str, port: int, *, allow_private: bool) -> list[str]:
    """
    发送前对 hostname 执行 DNS 解析并返回经安全校验的目标 IP 列表（供调用方直接绑定 IP 建连，
    彻底消除 DNS 重绑定 TOCTOU）；未允许私网时拒绝任何私网/环回/链路本地/保留/CGNAT 地址。
    """
    cleaned = hostname.strip()
    if not cleaned:
        raise AIOutboundError("dns_failed", "目标主机名不能为空")

    try:
        ip_obj = ipaddress.ip_address(cleaned)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if not allow_private and _is_private_or_local_host(str(ip_obj)):
            raise AIOutboundError("private_ip", "目标地址属于受限内网或本机地址，已拒绝出站")
        return [str(ip_obj)]

    if not allow_private and _is_private_or_local_host(cleaned):
        raise AIOutboundError("private_ip", "目标地址属于受限内网或本机地址，已拒绝出站")

    try:
        infos = socket.getaddrinfo(cleaned, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise AIOutboundError("dns_failed", "目标域名解析失败") from exc

    resolved_ips: list[str] = []
    seen_ips: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if sockaddr and len(sockaddr) >= 1 and isinstance(sockaddr[0], str):
            ip_str = sockaddr[0]
            if ip_str not in seen_ips:
                seen_ips.add(ip_str)
                resolved_ips.append(ip_str)

    if not resolved_ips:
        raise AIOutboundError("dns_failed", "目标域名解析失败")

    if not allow_private:
        for ip_str in resolved_ips:
            if _is_private_or_local_host(ip_str):
                raise AIOutboundError("private_ip", "目标域名解析到受限内网或本机地址，已拒绝出站")
    return resolved_ips


def _read_ai_stream_response(
    resp: Any,
    *,
    t0: float,
    timeout_seconds: float,
    max_bytes: int,
) -> tuple[dict[str, Any], int]:
    status_code = int(resp.status_code)
    elapsed = time.monotonic() - t0
    latency_ms = int(round(elapsed * 1000))
    if elapsed > timeout_seconds:
        raise AIOutboundError("timeout", "请求超时", latency_ms=latency_ms)
    if 300 <= status_code < 400:
        raise AIOutboundError(
            "redirect_blocked",
            f"目标地址返回重定向 (HTTP {status_code})，已拒绝跟随",
            status_code=status_code,
            latency_ms=latency_ms,
        )
    if status_code >= 400:
        raise AIOutboundError(
            "http_error",
            _fixed_http_error_message(status_code),
            status_code=status_code,
            latency_ms=latency_ms,
        )

    chunks: list[bytes] = []
    total_len = 0
    for chunk in resp.iter_bytes():
        elapsed = time.monotonic() - t0
        if elapsed > timeout_seconds:
            raise AIOutboundError("timeout", "请求超时", latency_ms=int(round(elapsed * 1000)))
        if not chunk:
            continue
        total_len += len(chunk)
        if total_len > max_bytes:
            raise AIOutboundError(
                "oversized",
                "上游响应体超过大小限制",
                latency_ms=int(round(elapsed * 1000)),
            )
        chunks.append(chunk)

    elapsed = time.monotonic() - t0
    latency_ms = int(round(elapsed * 1000))
    if elapsed > timeout_seconds:
        raise AIOutboundError("timeout", "请求超时", latency_ms=latency_ms)

    raw_bytes = b"".join(chunks)
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise AIOutboundError("invalid_json", "上游响应格式无效", latency_ms=latency_ms) from exc
    if not isinstance(data, dict):
        raise AIOutboundError("invalid_json", "上游响应格式无效", latency_ms=latency_ms)
    return data, latency_ms


def post_ai_chat_completion(
    *,
    base_url: str,
    api_key: str,
    payload: dict[str, Any],
    timeout_seconds: float,
    max_bytes: int = MAX_AI_REFINE_RESPONSE_BYTES,
) -> tuple[dict[str, Any], int]:
    """
    统一 AI 出站安全发送器（供连通性测试、解析提纯与简报润色共用）：
    1. 统一执行 validate_ai_base_url 出站策略校验；
    2. 解析并校验全部目标 IP，向已验 IP 建连并保留原始 Host 头与 TLS sni_hostname（严格证书主机名校验）；
    3. 共享 httpx.Client 显式设置 trust_env=False、follow_redirects=False、verify=True；
    4. 流式读取并强制端到端总超时与响应体字节上限，始终关闭响应句柄。
    """
    validated_url = validate_ai_base_url(base_url)
    if not validated_url:
        raise AdminValidationError("base_url 不能为空")

    parsed = urlsplit(validated_url)
    scheme = (parsed.scheme or "").lower()
    hostname = (parsed.hostname or "").strip()
    explicit_port = parsed.port
    effective_port = explicit_port if explicit_port is not None else (443 if scheme == "https" else 80)
    allow_private = _env_flag("LLM_ALLOW_PRIVATE_URLS")

    t0 = time.monotonic()
    verified_ips = _resolve_and_verify_ai_host(hostname, effective_port, allow_private=allow_private)

    original_url = f"{validated_url.rstrip('/')}/chat/completions"
    path_part = f"{(parsed.path or '').rstrip('/')}/chat/completions"
    port_part = f":{explicit_port}" if explicit_port is not None else ""
    host_header = _format_ai_host_header(hostname, explicit_port)

    headers = {
        "Host": host_header,
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    extensions: dict[str, Any] = {}
    if scheme == "https":
        extensions["sni_hostname"] = _encode_ai_sni_hostname(hostname)

    origin_key = (scheme, hostname.lower(), effective_port)
    try:
        from app.parser import _get_llm_client

        origin_isolated = False
        try:
            sig = inspect.signature(_get_llm_client)
            accepts_origin = "origin" in sig.parameters
        except (TypeError, ValueError):
            accepts_origin = False

        if accepts_origin:
            client = _get_llm_client(origin=origin_key)
            origin_isolated = True
        else:
            client = _get_llm_client()

        timeout_obj = httpx.Timeout(timeout_seconds)

        if isinstance(client, httpx.Client):
            req_headers = headers if origin_isolated else {**headers, "Connection": "close"}
            candidates = verified_ips[:3]
            last_connect_exc: Exception | None = None
            for idx, target_ip in enumerate(candidates):
                ip_host = f"[{target_ip}]" if ":" in target_ip else target_ip
                pinned_url = f"{scheme}://{ip_host}{port_part}{path_part}"
                req = client.build_request(
                    "POST",
                    pinned_url,
                    headers=req_headers,
                    json=payload,
                    timeout=timeout_obj,
                    extensions=extensions,
                )
                try:
                    resp = client.send(req, stream=True)
                    try:
                        return _read_ai_stream_response(
                            resp,
                            t0=t0,
                            timeout_seconds=timeout_seconds,
                            max_bytes=max_bytes,
                        )
                    finally:
                        resp.close()
                except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                    last_connect_exc = exc
                    if idx + 1 < len(candidates):
                        continue
                    raise
            latency_ms = int(round((time.monotonic() - t0) * 1000))
            raise AIOutboundError("network", "网络连接失败", latency_ms=latency_ms) from last_connect_exc

        # 兼容仅实现 .stream(...) 的自定义单测桩客户端
        with client.stream(
            "POST",
            original_url,
            headers=headers,
            json=payload,
            timeout=timeout_obj,
        ) as resp:
            return _read_ai_stream_response(
                resp,
                t0=t0,
                timeout_seconds=timeout_seconds,
                max_bytes=max_bytes,
            )
    except (AIOutboundError, AdminValidationError):
        raise
    except httpx.TimeoutException as exc:
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        raise AIOutboundError("timeout", "请求超时", latency_ms=latency_ms) from exc
    except httpx.TransportError as exc:
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        raise AIOutboundError("network", "网络连接失败", latency_ms=latency_ms) from exc
    except Exception as exc:
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        raise AIOutboundError("unknown", "连接测试异常", latency_ms=latency_ms) from exc


def _check_unsafe_regex(pattern: str) -> str | None:
    """
    严格收紧自定义正则线性安全子集（防指数/多项式 ReDoS）：
    - 禁止反向引用（\\1~\\9、(?P=...)）；
    - 禁止环视断言（(?=...) / (?!...) / (?<=...) / (?<!...)）；
    - 禁止任何带重复量词的括号分组（(...)+ / (...)* / (...){m,n}）；
    - 禁止相邻叠加量词；
    - 禁止省略下界量词 {,n}、禁止开放上界花括号量词 {m,}、花括号上界严格 <= 16；
    - 单个正则中不确定重复量词（* / + / {m,n} 且 n > m）总出现次数 <= 2。
    """
    n = len(pattern)
    i = 0
    in_char_class = False
    just_closed_group = False
    prev_was_quantifier = False
    uncertain_repeat_count = 0

    while i < n:
        ch = pattern[i]
        if ch == "\\":
            if not in_char_class and i + 1 < n and pattern[i + 1] in "123456789":
                return "禁止使用反向引用（\\1~\\9）"
            just_closed_group = False
            prev_was_quantifier = False
            i += 2
            continue

        if in_char_class:
            if ch == "]":
                in_char_class = False
            i += 1
            continue

        if ch == "[":
            in_char_class = True
            just_closed_group = False
            prev_was_quantifier = False
            i += 1
            if i < n and pattern[i] == "^":
                i += 1
            if i < n and pattern[i] == "]":
                i += 1
            continue

        if ch == "(":
            if i + 1 < n and pattern[i + 1] == "?":
                rest = pattern[i + 2 :]
                if rest.startswith(("=", "!", "<=", "<!")):
                    return "禁止使用环视断言（(?= / (?! / (?<= / (?<!）"
                if rest.startswith("P="):
                    return "禁止使用命名反向引用（(?P=...)）"
            just_closed_group = False
            prev_was_quantifier = False
            i += 1
            continue

        if ch == ")":
            just_closed_group = True
            prev_was_quantifier = False
            i += 1
            continue

        is_quantifier = False
        is_repeat = False
        is_uncertain_repeat = False
        advance = 0

        if ch in {"+", "*"}:
            is_quantifier = True
            is_repeat = True
            is_uncertain_repeat = True
            advance = 1
        elif ch == "?":
            is_quantifier = True
            is_repeat = False
            advance = 1
        elif ch == "{":
            m = QUANTIFIER_BRACE_FULL_RE.match(pattern[i:])
            if m:
                inner = m.group(1).strip()
                if "," in inner:
                    low_s, high_s = [p.strip() for p in inner.split(",", 1)]
                    if not low_s:
                        return "禁止使用省略下界的花括号量词（{,n}）"
                    if not high_s:
                        return "禁止使用无上界的花括号量词（{m,}）"
                    try:
                        low_v = int(low_s)
                        high_v = int(high_s)
                    except ValueError:
                        return "花括号量词格式无效"
                    if low_v > high_v:
                        return "花括号量词下界不能大于上界"
                    if high_v > MAX_REGEX_BRACE_UPPER:
                        return f"花括号量词上界不能超过 {MAX_REGEX_BRACE_UPPER}"
                    is_quantifier = True
                    is_repeat = high_v > 1
                    is_uncertain_repeat = high_v > low_v
                    advance = len(m.group(0))
                elif inner:
                    try:
                        exact_v = int(inner)
                    except ValueError:
                        return "花括号量词格式无效"
                    if exact_v > MAX_REGEX_BRACE_UPPER:
                        return f"花括号量词次数不能超过 {MAX_REGEX_BRACE_UPPER}"
                    is_quantifier = True
                    is_repeat = exact_v > 1
                    advance = len(m.group(0))

        if is_quantifier:
            if prev_was_quantifier:
                return "禁止使用相邻叠加量词"
            if is_repeat and just_closed_group:
                return "禁止对括号分组使用重复量词（如 (...)+ / (...)* / (...){m,n}）"
            if is_uncertain_repeat:
                uncertain_repeat_count += 1
                if uncertain_repeat_count > MAX_REGEX_UNCERTAIN_REPEATS:
                    return f"单条正则最多允许 {MAX_REGEX_UNCERTAIN_REPEATS} 个不确定重复量词（* / + / {{m,n}}）"
            i += advance
            if i < n and pattern[i] == "?" and ch != "?":
                i += 1
            just_closed_group = False
            prev_was_quantifier = True
            continue

        just_closed_group = False
        prev_was_quantifier = False
        i += 1

    return None


def validate_regex_list(raw: Any, field_name: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise AdminValidationError(f"{field_name} 必须是字符串数组")
    if len(raw) > 30:
        raise AdminValidationError(f"{field_name} 最多允许 30 条正则规则")

    cleaned_list: list[str] = []
    for idx, item in enumerate(raw):
        pat = _validate_text(item, f"{field_name}[{idx}]", required=True, max_len=120)
        reason = _check_unsafe_regex(pat)
        if reason:
            raise AdminValidationError(f"{field_name}[{idx}] {reason}: {pat}")
        try:
            re.compile(pat, re.IGNORECASE)
        except (re.error, OverflowError) as exc:
            raise AdminValidationError(f"{field_name}[{idx}] 正则表达式语法无效或量词越界: {exc}") from exc
        cleaned_list.append(pat)
    return cleaned_list


def validate_vendor_id(raw: Any, *, check_reserved: bool = False) -> str:
    vid = _validate_text(raw, "vendor_id", required=True, max_len=32)
    if not VENDOR_ID_RE.fullmatch(vid):
        raise AdminValidationError("vendor_id 仅允许小写字母、数字、-、_，且必须以字母或数字开头（1~32位）")
    if check_reserved and vid in RESERVED_VENDOR_IDS:
        owner = RESERVED_VENDOR_IDS[vid]
        raise AdminValidationError(f"vendor_id '{vid}' 为内置厂家 {owner} 保留前缀，禁止新建")
    return vid


def validate_vendor_payload(
    vendor_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    _load_default_vendors_raw()
    vid = validate_vendor_id(vendor_id, check_reserved=True)
    name = _validate_text(payload.get("name"), "name", required=True, max_len=64)
    display_raw = payload.get("display_name")
    display_name = (
        _validate_text(display_raw, "display_name", required=False, max_len=128)
        if display_raw is not None
        else ""
    ) or name

    priority_raw = payload.get("priority", 2)
    if isinstance(priority_raw, bool) or not isinstance(priority_raw, int) or not (1 <= priority_raw <= 99):
        raise AdminValidationError("priority 必须是 1~99 之间的整数")

    enabled_raw = payload.get("enabled", True)
    if not isinstance(enabled_raw, bool):
        raise AdminValidationError("enabled 必须是布尔值")

    aliases_raw = payload.get("aliases", [])
    if not isinstance(aliases_raw, list):
        raise AdminValidationError("aliases 必须是字符串数组")
    if len(aliases_raw) > 50:
        raise AdminValidationError("aliases 最多允许 50 个别名")
    aliases: list[str] = []
    seen_aliases: set[str] = set()
    for idx, a in enumerate(aliases_raw):
        cleaned = _validate_text(a, f"aliases[{idx}]", required=True, max_len=64)
        key_l = cleaned.lower()
        if key_l not in seen_aliases:
            seen_aliases.add(key_l)
            aliases.append(cleaned)

    skus_raw = payload.get("skus", [])
    if not isinstance(skus_raw, list):
        raise AdminValidationError("skus 必须是数组")
    if len(skus_raw) > 100:
        raise AdminValidationError("单个厂家最多允许配置 100 个 SKU")

    # 兼容 bandwagonhost 内置历史前缀 bwh:*（即使删除后重建 bandwagonhost 同样兼容）
    builtin_keys = _BUILTIN_VENDOR_SKU_KEYS.get(vid, set())
    validated_skus: list[dict[str, Any]] = []
    seen_sku_keys: set[str] = set()

    for idx, s in enumerate(skus_raw):
        if not isinstance(s, dict):
            raise AdminValidationError(f"skus[{idx}] 必须是对象")
        sku_key = _validate_text(s.get("sku_key"), f"skus[{idx}].sku_key", required=True, max_len=100)
        if sku_key == "unknown" or sku_key.endswith(":general"):
            raise AdminValidationError(f"skus[{idx}].sku_key 不允许为 unknown 或 *:general")
        if not SKU_KEY_RE.fullmatch(sku_key):
            raise AdminValidationError(
                f"skus[{idx}].sku_key 格式非法，应为 '<vendor_id>:<model>'（仅小写字母/数字/._-）"
            )
        prefix = sku_key.split(":", 1)[0]
        if prefix != vid and sku_key not in builtin_keys:
            raise AdminValidationError(
                f"skus[{idx}].sku_key 前缀 '{prefix}' 必须与 vendor_id '{vid}' 一致"
            )
        if sku_key in seen_sku_keys:
            raise AdminValidationError(f"同一厂家下存在重复的 sku_key: {sku_key}")
        seen_sku_keys.add(sku_key)

        label = _validate_text(s.get("label"), f"skus[{idx}].label", required=True, max_len=160)
        region_raw = s.get("region", "")
        region = _validate_text(
            region_raw if region_raw is not None else "", f"skus[{idx}].region", required=False, max_len=32
        )

        renew_price_raw = s.get("default_renew_price")
        default_renew_price: float | None = None
        if renew_price_raw is not None and renew_price_raw != "":
            if isinstance(renew_price_raw, bool) or not isinstance(renew_price_raw, (int, float)):
                raise AdminValidationError(f"skus[{idx}].default_renew_price 必须是数字")
            rp = float(renew_price_raw)
            if not math.isfinite(rp) or rp <= 0 or rp > 50000:
                raise AdminValidationError(f"skus[{idx}].default_renew_price 必须在 (0, 50000] 范围内")
            default_renew_price = round(rp, 2)

        renew_cur_raw = s.get("default_renew_currency")
        default_renew_currency: str | None = None
        if renew_cur_raw is not None and str(renew_cur_raw).strip() != "":
            cur = _validate_text(
                renew_cur_raw, f"skus[{idx}].default_renew_currency", required=False, max_len=16
            ).upper()
            if cur not in VALID_RENEW_CURRENCIES:
                raise AdminValidationError(f"skus[{idx}].default_renew_currency 不支持: {cur}")
            default_renew_currency = cur

        cycle_raw = s.get("default_billing_cycle")
        default_billing_cycle: str | None = None
        if cycle_raw is not None and str(cycle_raw).strip() != "":
            cyc = _validate_text(
                cycle_raw, f"skus[{idx}].default_billing_cycle", required=False, max_len=24
            ).lower()
            if cyc not in VALID_BILLING_CYCLES:
                raise AdminValidationError(f"skus[{idx}].default_billing_cycle 不支持: {cyc}")
            default_billing_cycle = cyc

        patterns = validate_regex_list(s.get("patterns", []), f"skus[{idx}].patterns")
        standalone_patterns = validate_regex_list(
            s.get("standalone_patterns", []), f"skus[{idx}].standalone_patterns"
        )
        negative_patterns = validate_regex_list(
            s.get("negative_patterns", []), f"skus[{idx}].negative_patterns"
        )

        validated_skus.append(
            {
                "sku_key": sku_key,
                "label": label,
                "region": region,
                "default_renew_price": default_renew_price,
                "default_renew_currency": default_renew_currency,
                "default_billing_cycle": default_billing_cycle,
                "patterns": patterns,
                "standalone_patterns": standalone_patterns,
                "negative_patterns": negative_patterns,
            }
        )

    return {
        "vendor_id": vid,
        "name": name,
        "display_name": display_name,
        "priority": priority_raw,
        "enabled": enabled_raw,
        "aliases": aliases,
        "skus": validated_skus,
    }


def _assert_global_sku_uniqueness(
    conn: Connection,
    target_vendor_id: str,
    skus: list[dict[str, Any]],
) -> None:
    """在写锁事务内校验全目录 sku_key 唯一，防止跨厂家重复。"""
    if not skus:
        return
    new_keys = {str(s["sku_key"]) for s in skus}
    other_rows = conn.execute(
        select(vendor_catalog.c.vendor_id, vendor_catalog.c.skus_json).where(
            vendor_catalog.c.vendor_id != target_vendor_id
        )
    ).mappings().all()
    for row in other_rows:
        try:
            other_skus = json.loads(row["skus_json"] or "[]")
        except json.JSONDecodeError:
            continue
        if not isinstance(other_skus, list):
            continue
        for item in other_skus:
            if isinstance(item, dict):
                existing_key = str(item.get("sku_key") or "").strip()
                if existing_key in new_keys:
                    raise AdminValidationError(
                        f"sku_key '{existing_key}' 已被厂家 '{row['vendor_id']}' 占用，全目录不可重复"
                    )


# ==================== AI 配置读写与测试 ====================


def _is_missing_table_error(exc: Exception) -> bool:
    err_str = str(exc).lower()
    if "no such table" in err_str:
        return True
    if "undefinedtable" in err_str:
        return True
    if "relation" in err_str and "does not exist" in err_str:
        return True
    return False


def _read_db_ai_setting(
    db_path: Path | None = None,
) -> tuple[str, dict[str, Any] | None, str | None]:
    """
    区分三种读取状态：
    - ("ok", dict, updated_at)：成功读到 DB 配置行；
    - ("not_found", None, None)：DB 文件/表未初始化或尚无 llm_config 记录（可回退环境变量）；
    - ("error", None, None)：数据库读取异常或配置 JSON 损坏（安全降级禁用 LLM，绝不回退开启环境变量）。
    """
    db_path = resolve_db_path(db_path)
    _, missing = _db_target_key_and_missing(db_path)
    if missing:
        return "not_found", None, None
    try:
        engine = get_engine(db_path=db_path)
        with engine.connect() as conn:
            row = conn.execute(
                select(app_settings.c.value_json, app_settings.c.updated_at).where(
                    app_settings.c.key == AI_SETTINGS_KEY
                )
            ).mappings().first()
        if not row:
            return "not_found", None, None
        parsed = json.loads(row["value_json"] or "{}")
        if not isinstance(parsed, dict):
            logger.warning("app_settings[%s] 内容非 JSON 对象，安全降级禁用 LLM", AI_SETTINGS_KEY)
            return "error", None, None
        raw_stored_key = parsed.get("api_key")
        if isinstance(raw_stored_key, str) and raw_stored_key.strip():
            try:
                parsed["api_key"] = decrypt_secret(raw_stored_key.strip())
            except CryptoDecryptionError:
                logger.warning("app_settings[%s] 静态凭据解密失败，安全降级禁用 LLM", AI_SETTINGS_KEY)
                return "error", None, None
        return "ok", parsed, str(row["updated_at"])
    except SQLAlchemyError as exc:
        if _is_missing_table_error(exc):
            return "not_found", None, None
        logger.warning("读取 app_settings[%s] 发生数据库异常，安全降级禁用 LLM: %s", AI_SETTINGS_KEY, exc)
        return "error", None, None
    except json.JSONDecodeError as exc:
        logger.warning("解析 app_settings[%s] JSON 失败，安全降级禁用 LLM: %s", AI_SETTINGS_KEY, exc)
        return "error", None, None


def get_effective_ai_config(db_path: Path | None = None) -> dict[str, Any]:
    """
    获取当前生效 AI 配置：
    - 优先读取 DB app_settings["llm_config"]；
    - 仅在记录不存在/表未初始化时回退环境变量 LLM_*；
    - 数据库读取异常时安全降级为 enabled=False 纯规则模式（绝不回退开启环境变量 LLM）；
    - 若 DB 显式保存了 enabled=False，则强制禁用 LLM；
    - 若 DB 清空密钥或更换了不同于环境变量的 base_url 且未设新密钥，绝不复用环境变量密钥。
    """
    env_cfg = get_llm_config()
    status, db_cfg, updated_at = _read_db_ai_setting(db_path=db_path)

    if status == "error":
        return {
            "enabled": False,
            "base_url": "",
            "api_key": "",
            "model": "",
            "timeout": float(env_cfg["timeout"]),
            "timeout_seconds": float(env_cfg["timeout"]),
            "json_mode": DEFAULT_LLM_JSON_MODE,
            "max_calls_per_round": DEFAULT_LLM_MAX_CALLS_PER_ROUND,
            "max_calls_per_day": DEFAULT_LLM_MAX_CALLS_PER_DAY,
            "source": "error",
            "updated_at": None,
        }

    db_base_url = str((db_cfg or {}).get("base_url") or "").strip().rstrip("/")
    db_api_key = str((db_cfg or {}).get("api_key") or "").strip()
    db_model = str((db_cfg or {}).get("model") or "").strip()
    db_timeout = (db_cfg or {}).get("timeout_seconds")
    db_enabled = (db_cfg or {}).get("enabled") if db_cfg is not None else None
    db_key_cleared = bool((db_cfg or {}).get("api_key_cleared", False))

    raw_json_mode = (db_cfg or {}).get("json_mode")
    json_mode = (
        str(raw_json_mode).strip().lower()
        if isinstance(raw_json_mode, str) and str(raw_json_mode).strip().lower() in VALID_LLM_JSON_MODES
        else DEFAULT_LLM_JSON_MODE
    )
    raw_max_round = (db_cfg or {}).get("max_calls_per_round")
    if isinstance(raw_max_round, int) and not isinstance(raw_max_round, bool) and 0 <= raw_max_round <= MAX_LLM_CALLS_PER_ROUND:
        max_calls_per_round = int(raw_max_round)
    else:
        max_calls_per_round = DEFAULT_LLM_MAX_CALLS_PER_ROUND

    raw_max_day = (db_cfg or {}).get("max_calls_per_day")
    if isinstance(raw_max_day, int) and not isinstance(raw_max_day, bool) and 0 <= raw_max_day <= MAX_LLM_CALLS_PER_DAY:
        max_calls_per_day = int(raw_max_day)
    else:
        max_calls_per_day = DEFAULT_LLM_MAX_CALLS_PER_DAY

    env_base_url = str(env_cfg["base_url"]).strip().rstrip("/")
    env_api_key = str(env_cfg["api_key"]).strip()
    env_model = str(env_cfg["model"]).strip()

    base_url = db_base_url or env_base_url
    model = db_model or env_model

    if db_api_key:
        api_key = db_api_key
    elif db_key_cleared:
        api_key = ""
    elif db_base_url and _normalize_url_origin_path(db_base_url) != _normalize_url_origin_path(env_base_url):
        # 严禁将环境变量密钥发送到与环境变量不同的 DB base_url
        api_key = ""
    else:
        api_key = env_api_key

    try:
        timeout_seconds = float(db_timeout) if db_timeout is not None else float(env_cfg["timeout"])
    except (TypeError, ValueError):
        timeout_seconds = float(env_cfg["timeout"])

    has_db_values = bool(db_base_url or db_api_key or db_model)
    has_env_values = bool(env_base_url or env_api_key or env_model)
    if db_cfg is not None and (has_db_values or db_enabled is False or db_key_cleared):
        source = "db"
    elif has_env_values:
        source = "env"
    else:
        source = "none"

    configured = bool(base_url and api_key and model)
    if db_enabled is False:
        enabled = False
    else:
        enabled = configured

    return {
        "enabled": enabled,
        "base_url": base_url,
        "api_key": api_key,
        "model": model,
        "timeout": timeout_seconds,
        "timeout_seconds": timeout_seconds,
        "json_mode": json_mode,
        "max_calls_per_round": max_calls_per_round,
        "max_calls_per_day": max_calls_per_day,
        "source": source,
        "updated_at": updated_at,
    }


def get_public_ai_settings(db_path: Path | None = None) -> dict[str, Any]:
    """返回脱敏后的 AI 配置（严禁包含明文 api_key 或含凭据的 base_url）。"""
    eff = get_effective_ai_config(db_path=db_path)
    return {
        "enabled": bool(eff["enabled"]),
        "base_url": _sanitize_public_base_url(str(eff["base_url"])),
        "model": str(eff["model"]),
        "timeout_seconds": float(eff["timeout_seconds"]),
        "json_mode": str(eff["json_mode"]),
        "max_calls_per_round": int(eff["max_calls_per_round"]),
        "max_calls_per_day": int(eff["max_calls_per_day"]),
        "has_api_key": bool(eff["api_key"]),
        "api_key_masked": mask_api_key(str(eff["api_key"])),
        "source": str(eff["source"]),
        "updated_at": eff["updated_at"],
    }


def save_ai_settings(payload: dict[str, Any], db_path: Path | None = None) -> dict[str, Any]:
    enabled = payload.get("enabled", True)
    if not isinstance(enabled, bool):
        raise AdminValidationError("enabled 必须是布尔值")

    base_url = validate_ai_base_url(payload.get("base_url", ""))
    model = _validate_text(payload.get("model") or "", "model", required=False, max_len=128)
    timeout_seconds = validate_timeout_seconds(payload.get("timeout_seconds", 15.0))
    clear_api_key = bool(payload.get("clear_api_key", False))
    json_mode = validate_llm_json_mode(payload.get("json_mode"), default=DEFAULT_LLM_JSON_MODE)
    max_calls_per_round = validate_llm_quota(
        payload.get("max_calls_per_round"),
        "max_calls_per_round",
        default=DEFAULT_LLM_MAX_CALLS_PER_ROUND,
        max_val=MAX_LLM_CALLS_PER_ROUND,
    )
    max_calls_per_day = validate_llm_quota(
        payload.get("max_calls_per_day"),
        "max_calls_per_day",
        default=DEFAULT_LLM_MAX_CALLS_PER_DAY,
        max_val=MAX_LLM_CALLS_PER_DAY,
    )

    raw_api_key = payload.get("api_key")
    new_api_key: str | None = None
    if raw_api_key is not None:
        cleaned_key = _validate_text(raw_api_key, "api_key", required=False, max_len=512)
        if cleaned_key:
            if is_forbidden_plaintext_secret(cleaned_key):
                raise AdminValidationError(
                    f"未启用静态加密时，凭据不能以系统保留前缀 {ENCRYPTED_PREFIX} 开头"
                )
            new_api_key = cleaned_key

    env_cfg = get_llm_config()
    env_base_url = str(env_cfg["base_url"]).strip().rstrip("/")
    env_api_key = str(env_cfg["api_key"]).strip()

    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_ADMIN) as conn:
        row = conn.execute(
            select(app_settings.c.value_json, app_settings.c.updated_at).where(
                app_settings.c.key == AI_SETTINGS_KEY
            )
        ).mappings().first()
        existing_db: dict[str, Any] = {}
        prev_updated_at: str | None = None
        if row:
            prev_updated_at = str(row["updated_at"])
            try:
                loaded = json.loads(row["value_json"] or "{}")
                if isinstance(loaded, dict):
                    existing_db = loaded
            except json.JSONDecodeError:
                existing_db = {}

        raw_existing_db_key = str(existing_db.get("api_key") or "").strip()
        existing_db_key = ""
        if raw_existing_db_key:
            try:
                existing_db_key = decrypt_secret(raw_existing_db_key)
            except CryptoDecryptionError:
                if clear_api_key or new_api_key is not None:
                    existing_db_key = ""
                else:
                    raise AdminStorageError(
                        "现有加密 AI API Key 无法解密，请检查 APP_SECRET_KEY 或重新填写/清空密钥"
                    ) from None
        existing_db_url = str(existing_db.get("base_url") or "").strip().rstrip("/")
        existing_key_cleared = bool(existing_db.get("api_key_cleared", False))

        prev_effective_url = existing_db_url or env_base_url
        prev_effective_key = existing_db_key or ("" if existing_key_cleared else env_api_key)
        # 计算本次保存后的最终生效目标 URL（含传入空 base_url 回退环境变量场景）
        next_effective_url = base_url or env_base_url

        # 只要最终生效目标变化且未同时提供新 api_key（也未勾选 clear_api_key），一律拒绝复用旧密钥
        if next_effective_url and new_api_key is None and not clear_api_key and prev_effective_key:
            new_norm = _normalize_url_origin_path(next_effective_url)
            prev_norm = _normalize_url_origin_path(prev_effective_url)
            if new_norm != prev_norm:
                raise AdminValidationError("修改或回退 Base URL 导致目标变更，请重新提供 API Key 或先清空密钥")

        if clear_api_key:
            saved_key = ""
            saved_key_cleared = True
        elif new_api_key is not None:
            saved_key = new_api_key
            saved_key_cleared = False
        else:
            saved_key = existing_db_key
            saved_key_cleared = existing_key_cleared

        to_store = {
            "enabled": enabled,
            "base_url": base_url,
            "api_key": encrypt_secret(saved_key) if saved_key else "",
            "api_key_cleared": saved_key_cleared,
            "model": model,
            "timeout_seconds": timeout_seconds,
            "json_mode": json_mode,
            "max_calls_per_round": max_calls_per_round,
            "max_calls_per_day": max_calls_per_day,
        }
        now_iso = _next_monotonic_iso(prev_updated_at)
        stmt = dialect_insert(conn, app_settings).values(
            key=AI_SETTINGS_KEY,
            value_json=json.dumps(to_store, ensure_ascii=False),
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

    # 事务提交后重置 LLM 连接池、清除 JSON Mode 降级缓存并清理 API 缓存
    from app.parser import close_llm_client

    close_llm_client()
    clear_llm_json_mode_fallback_cache()
    api_cache.clear()
    return get_public_ai_settings(db_path=db_path)


def _fixed_http_error_message(status_code: int) -> str:
    if status_code == 401:
        return "鉴权失败 (HTTP 401)"
    if status_code == 403:
        return "访问被拒绝 (HTTP 403)"
    if status_code == 404:
        return "接口路径不存在 (HTTP 404)"
    if status_code == 429:
        return "请求频率受限 (HTTP 429)"
    if 400 <= status_code < 500:
        return f"请求参数或配置无效 (HTTP {status_code})"
    return f"上游服务异常 (HTTP {status_code})"


def test_ai_connection(payload: dict[str, Any] | None = None, db_path: Path | None = None) -> dict[str, Any]:
    """
    向 {base_url}/chat/completions 发起最小连通性探测（max_tokens=32，推理类模型省略 temperature）：
    - 共用 post_ai_chat_completion 统一出站安全发送器（URL 校验 + DNS 解析 IP 校验 + 流式总超时与 64KB 大小上限）；
    - 按最终生效规范化目标 URL 核对密钥绑定，目标变化且未传新 api_key 时返回 422 拒绝复用旧密钥；
    - 仅返回本地固定文案与请求目标 model，绝不回传上游响应 body/model。
    """
    body = payload or {}
    eff = get_effective_ai_config(db_path=db_path)

    raw_base_url = body.get("base_url")
    provided_base_url = raw_base_url is not None and str(raw_base_url).strip() != ""
    if provided_base_url:
        base_url = validate_ai_base_url(raw_base_url)
    else:
        base_url = validate_ai_base_url(str(eff["base_url"])) if eff["base_url"] else ""

    if body.get("model") is not None and str(body.get("model")).strip() != "":
        model = _validate_text(body.get("model"), "model", required=False, max_len=128)
    else:
        model = str(eff["model"])

    if body.get("timeout_seconds") is not None:
        timeout_seconds = validate_timeout_seconds(body.get("timeout_seconds"))
    else:
        timeout_seconds = float(eff["timeout_seconds"])

    raw_key = body.get("api_key")
    provided_key = raw_key is not None and str(raw_key).strip() != ""
    if provided_key:
        api_key = _validate_text(raw_key, "api_key", required=False, max_len=512)
    else:
        if base_url and eff["api_key"]:
            if _normalize_url_origin_path(base_url) != _normalize_url_origin_path(str(eff["base_url"])):
                raise AdminValidationError("修改 Base URL 时请重新提供 API Key 后再测试连通性")
        api_key = str(eff["api_key"])

    if not base_url or not api_key or not model:
        return {
            "ok": False,
            "latency_ms": 0,
            "model": model,
            "message": "请先完整填写 Base URL、API Key 与 Model",
        }

    req_payload = build_ai_chat_payload(
        base_url=base_url,
        model=model,
        messages=[{"role": "user", "content": "ping"}],
        temperature=0,
        max_tokens=32,
    )

    try:
        data, latency_ms = post_ai_chat_completion(
            base_url=base_url,
            api_key=api_key,
            payload=req_payload,
            timeout_seconds=timeout_seconds,
            max_bytes=MAX_AI_TEST_RESPONSE_BYTES,
        )
        if not _extract_valid_completion_content(data):
            return {
                "ok": False,
                "latency_ms": latency_ms,
                "model": model,
                "message": "接口已连通但模型未返回有效正文（可能输出预算不足或模型参数不兼容）",
            }
        return {
            "ok": True,
            "latency_ms": latency_ms,
            "model": model,
            "message": "连接成功，模型已返回有效响应",
        }
    except AIOutboundError as exc:
        if exc.code == "private_ip":
            raise AdminValidationError(exc.message) from exc
        return {
            "ok": False,
            "latency_ms": exc.latency_ms,
            "model": model,
            "message": exc.message,
        }


# ==================== LLM 每日配额与调用统计 ====================


def _current_usage_day(now_dt: datetime | None = None, db_path: Path | None = None) -> str:
    ref = now_dt if now_dt is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    return ref.astimezone(get_effective_display_timezone(db_path=db_path)).strftime("%Y-%m-%d")


def _safe_nonneg_int(val: Any) -> int:
    if isinstance(val, bool):
        return 0
    try:
        iv = int(val)
        return iv if iv > 0 else 0
    except (TypeError, ValueError):
        return 0


def try_reserve_llm_daily_quota(
    max_calls_per_day: int,
    db_path: Path | None = None,
) -> tuple[bool, str, str]:
    """
    发起外网 LLM 请求前原子检查并预占每日调用配额，返回 (allowed, day, status)：
    - status="reserved": 成功在 llm_usage_daily 原子递增 calls += 1，调用方应在结束后结算 record_llm_usage_result；
    - status="quota_exceeded": 今日 calls >= max_calls_per_day，累加 quota_skipped += 1 并拒绝放行；
    - status="storage_error": 当 max_calls_per_day > 0 且数据库文件缺失或读写异常时严格 fail-closed 熔断拒绝出站；
    - status="unlimited_storage_error": 当 max_calls_per_day <= 0（不限）且写库异常时允许放行，但不结算结果（防 success_calls > calls）；
    - status="no_db": 仅当 max_calls_per_day <= 0（不限）且本地 SQLite 文件尚未创建时放行且不结算结果。
    """
    resolved = resolve_db_path(db_path)
    day = _current_usage_day(db_path=resolved)
    limit = max(0, int(max_calls_per_day))
    _, missing = _db_target_key_and_missing(resolved)
    if missing:
        if limit > 0:
            logger.warning("预占 LLM 每日配额时数据库文件不存在（已 fail-closed 熔断回退规则模式）")
            return False, day, "storage_error"
        return True, day, "no_db"

    now_iso = _now_iso()
    try:
        with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_LLM_USAGE) as conn:
            row = conn.execute(
                select(llm_usage_daily.c.calls).where(llm_usage_daily.c.day == day)
            ).mappings().first()
            cur_calls = int(row["calls"]) if row else 0
            if limit > 0 and cur_calls >= limit:
                stmt = dialect_insert(conn, llm_usage_daily).values(
                    day=day,
                    calls=0,
                    success_calls=0,
                    failed_calls=0,
                    json_fallback_calls=0,
                    quota_skipped=1,
                    prompt_tokens=0,
                    completion_tokens=0,
                    total_tokens=0,
                    total_latency_ms=0,
                    updated_at=now_iso,
                )
                stmt = stmt.on_conflict_do_update(
                    index_elements=["day"],
                    set_={
                        "quota_skipped": llm_usage_daily.c.quota_skipped + 1,
                        "updated_at": now_iso,
                    },
                )
                conn.execute(stmt)
                return False, day, "quota_exceeded"

            stmt = dialect_insert(conn, llm_usage_daily).values(
                day=day,
                calls=1,
                success_calls=0,
                failed_calls=0,
                json_fallback_calls=0,
                quota_skipped=0,
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=0,
                total_latency_ms=0,
                updated_at=now_iso,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["day"],
                set_={
                    "calls": llm_usage_daily.c.calls + 1,
                    "updated_at": now_iso,
                },
            )
            conn.execute(stmt)
        return True, day, "reserved"
    except SQLAlchemyError as exc:
        if limit > 0:
            logger.warning(
                "预占 LLM 每日配额发生数据库异常（已 fail-closed 熔断回退规则模式）: %s",
                exc.__class__.__name__,
            )
            return False, day, "storage_error"
        logger.warning(
            "记录无限配额 LLM 调用次数发生数据库异常（跳过统计结算）: %s",
            exc.__class__.__name__,
        )
        return True, day, "unlimited_storage_error"


def record_llm_usage_result(
    day: str,
    *,
    success: bool,
    json_fallback: bool = False,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    latency_ms: int = 0,
    db_path: Path | None = None,
) -> None:
    """记录单次 LLM 调用的结果（成功/失败、JSON 降级、Token 与耗时）。"""
    resolved = resolve_db_path(db_path)
    _, missing = _db_target_key_and_missing(resolved)
    if missing:
        return

    day_clean = (day or _current_usage_day(db_path=resolved))[:10]
    ok_inc = 1 if success else 0
    fail_inc = 0 if success else 1
    fb_inc = 1 if json_fallback else 0
    p_tok = _safe_nonneg_int(prompt_tokens)
    c_tok = _safe_nonneg_int(completion_tokens)
    t_tok = _safe_nonneg_int(total_tokens) or (p_tok + c_tok)
    lat = _safe_nonneg_int(latency_ms)
    now_iso = _now_iso()

    try:
        with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_LLM_USAGE) as conn:
            stmt = dialect_insert(conn, llm_usage_daily).values(
                day=day_clean,
                calls=0,
                success_calls=ok_inc,
                failed_calls=fail_inc,
                json_fallback_calls=fb_inc,
                quota_skipped=0,
                prompt_tokens=p_tok,
                completion_tokens=c_tok,
                total_tokens=t_tok,
                total_latency_ms=lat,
                updated_at=now_iso,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["day"],
                set_={
                    "success_calls": llm_usage_daily.c.success_calls + ok_inc,
                    "failed_calls": llm_usage_daily.c.failed_calls + fail_inc,
                    "json_fallback_calls": llm_usage_daily.c.json_fallback_calls + fb_inc,
                    "prompt_tokens": llm_usage_daily.c.prompt_tokens + p_tok,
                    "completion_tokens": llm_usage_daily.c.completion_tokens + c_tok,
                    "total_tokens": llm_usage_daily.c.total_tokens + t_tok,
                    "total_latency_ms": llm_usage_daily.c.total_latency_ms + lat,
                    "updated_at": now_iso,
                },
            )
            conn.execute(stmt)
    except SQLAlchemyError as exc:
        if _is_missing_table_error(exc):
            return
        logger.warning("写入 LLM 调用统计发生数据库异常（已忽略）: %s", exc.__class__.__name__)


def record_llm_quota_skipped(db_path: Path | None = None, day: str | None = None) -> None:
    """记录因单轮配额超限导致的 LLM 跳过次数。"""
    resolved = resolve_db_path(db_path)
    _, missing = _db_target_key_and_missing(resolved)
    if missing:
        return

    day_clean = (day or _current_usage_day(db_path=resolved))[:10]
    now_iso = _now_iso()
    try:
        with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_LLM_USAGE) as conn:
            stmt = dialect_insert(conn, llm_usage_daily).values(
                day=day_clean,
                calls=0,
                success_calls=0,
                failed_calls=0,
                json_fallback_calls=0,
                quota_skipped=1,
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=0,
                total_latency_ms=0,
                updated_at=now_iso,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["day"],
                set_={
                    "quota_skipped": llm_usage_daily.c.quota_skipped + 1,
                    "updated_at": now_iso,
                },
            )
            conn.execute(stmt)
    except SQLAlchemyError as exc:
        if _is_missing_table_error(exc):
            return
        logger.warning("写入 LLM 配额跳过统计发生数据库异常（已忽略）: %s", exc.__class__.__name__)


def _format_usage_metrics(row: dict[str, Any]) -> dict[str, Any]:
    calls = int(row.get("calls") or 0)
    success_calls = int(row.get("success_calls") or 0)
    failed_calls = int(row.get("failed_calls") or 0)
    finished = success_calls + failed_calls
    denom = finished if finished > 0 else calls
    success_rate = round(success_calls / denom, 4) if denom > 0 else 0.0
    total_latency_ms = int(row.get("total_latency_ms") or 0)
    avg_latency_ms = int(round(total_latency_ms / denom)) if denom > 0 else 0
    return {
        "calls": calls,
        "success_calls": success_calls,
        "failed_calls": failed_calls,
        "json_fallback_calls": int(row.get("json_fallback_calls") or 0),
        "quota_skipped": int(row.get("quota_skipped") or 0),
        "prompt_tokens": int(row.get("prompt_tokens") or 0),
        "completion_tokens": int(row.get("completion_tokens") or 0),
        "total_tokens": int(row.get("total_tokens") or 0),
        "total_latency_ms": total_latency_ms,
        "success_rate": success_rate,
        "avg_latency_ms": avg_latency_ms,
    }


def get_llm_usage_summary(days: int = 7, db_path: Path | None = None) -> dict[str, Any]:
    """返回今日与近 N 日的 LLM 调用统计明细及汇总（含成功率、平均耗时与当日剩余配额）。"""
    eff_days = max(1, min(int(days), 90))
    display_tz = get_effective_display_timezone(db_path=db_path)
    tz_name = get_effective_display_timezone_name(display_tz, db_path=db_path)
    now_local = datetime.now(timezone.utc).astimezone(display_tz)
    today_str = now_local.strftime("%Y-%m-%d")
    start_str = (now_local - timedelta(days=eff_days - 1)).strftime("%Y-%m-%d")

    eff_cfg = get_effective_ai_config(db_path=db_path)
    max_day = int(eff_cfg["max_calls_per_day"])
    max_round = int(eff_cfg["max_calls_per_round"])

    rows_by_day: dict[str, dict[str, Any]] = {}
    resolved = resolve_db_path(db_path)
    _, missing = _db_target_key_and_missing(resolved)
    if not missing:
        try:
            engine = get_engine(db_path=resolved)
            with engine.connect() as conn:
                db_rows = conn.execute(
                    select(llm_usage_daily)
                    .where(llm_usage_daily.c.day >= start_str)
                    .order_by(llm_usage_daily.c.day.desc())
                ).mappings().all()
            for r in db_rows:
                rows_by_day[str(r["day"])] = dict(r)
        except SQLAlchemyError as exc:
            if not _is_missing_table_error(exc):
                logger.warning("读取 llm_usage_daily 发生数据库异常: %s", exc.__class__.__name__)

    daily_list: list[dict[str, Any]] = []
    totals: dict[str, int] = {
        "calls": 0,
        "success_calls": 0,
        "failed_calls": 0,
        "json_fallback_calls": 0,
        "quota_skipped": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "total_latency_ms": 0,
    }
    for offset in range(eff_days):
        day_str = (now_local - timedelta(days=offset)).strftime("%Y-%m-%d")
        raw_row = rows_by_day.get(day_str) or {}
        metrics = _format_usage_metrics(raw_row)
        daily_list.append({"day": day_str, **metrics})
        for k in totals:
            totals[k] += int(metrics[k])

    today_metrics = _format_usage_metrics(rows_by_day.get(today_str) or {})
    remaining_today = None if max_day <= 0 else max(0, max_day - today_metrics["calls"])

    return {
        "timezone": tz_name,
        "days": eff_days,
        "limits": {
            "json_mode": str(eff_cfg["json_mode"]),
            "max_calls_per_round": max_round,
            "max_calls_per_day": max_day,
        },
        "today": {
            "day": today_str,
            **today_metrics,
            "remaining_calls_today": remaining_today,
        },
        "summary": _format_usage_metrics(totals),
        "daily": daily_list,
    }


# ==================== VPS 厂家与机型词典读写 ====================


def invalidate_vendor_catalog_cache() -> None:
    with _CATALOG_CACHE_LOCK:
        _CATALOG_CACHE.clear()


def invalidate_fx_rates_cache() -> None:
    with _FX_CACHE_LOCK:
        _FX_CACHE.clear()


def _fallback_default_catalog() -> dict[str, Any]:
    raw = _load_default_vendors_raw()
    vendors: list[dict[str, Any]] = []
    for v in raw.get("vendors", []):
        vid = str(v["id"]).strip()
        name = str(v["name"]).strip()
        vendors.append(
            {
                "id": vid,
                "vendor_id": vid,
                "name": name,
                "display_name": str(v.get("display_name") or name).strip(),
                "priority": int(v.get("priority", 2)),
                "enabled": True,
                "aliases": list(v.get("aliases", [])),
                "skus": deepcopy(v.get("skus", [])),
                "updated_at": None,
            }
        )
    vendors.sort(key=lambda x: (x["priority"], x["vendor_id"]))
    return {
        "vendors": vendors,
        "non_vps_keywords": list(raw.get("non_vps_keywords", [])),
    }


def _row_to_vendor_dict(row: Any) -> dict[str, Any]:
    _load_default_vendors_raw()
    vid = str(row["vendor_id"])
    name = str(row["name"])
    display_name = str(row.get("display_name") or "").strip() or _BUILTIN_DISPLAY_NAMES.get(vid) or name
    try:
        aliases = json.loads(row["aliases_json"] or "[]")
        if not isinstance(aliases, list):
            aliases = []
    except json.JSONDecodeError:
        aliases = []
    try:
        skus = json.loads(row["skus_json"] or "[]")
        if not isinstance(skus, list):
            skus = []
    except json.JSONDecodeError:
        skus = []
    return {
        "id": vid,
        "vendor_id": vid,
        "name": name,
        "display_name": display_name,
        "priority": int(row["priority"]),
        "enabled": bool(row["enabled"]),
        "aliases": aliases,
        "skus": skus,
        "updated_at": str(row["updated_at"]),
    }


def _bump_catalog_revision(conn: Connection, now_iso: str) -> int:
    """在当前写锁事务内原子递增 vendor_catalog_revision 并确保已初始化标记存在。"""
    row = conn.execute(
        select(app_settings.c.value_json).where(app_settings.c.key == VENDOR_REVISION_KEY)
    ).first()
    current = 0
    if row and row[0] is not None:
        try:
            current = int(json.loads(str(row[0])))
        except (ValueError, TypeError, json.JSONDecodeError):
            current = 0
    next_rev = current + 1

    rev_stmt = dialect_insert(conn, app_settings).values(
        key=VENDOR_REVISION_KEY,
        value_json=str(next_rev),
        updated_at=now_iso,
    )
    rev_stmt = rev_stmt.on_conflict_do_update(
        index_elements=["key"],
        set_={
            "value_json": rev_stmt.excluded.value_json,
            "updated_at": rev_stmt.excluded.updated_at,
        },
    )
    conn.execute(rev_stmt)

    seed_stmt = (
        dialect_insert(conn, app_settings)
        .values(key=VENDOR_SEEDED_KEY, value_json="true", updated_at=now_iso)
        .on_conflict_do_nothing(index_elements=["key"])
    )
    conn.execute(seed_stmt)
    return next_rev


def _read_catalog_meta_from_conn(conn: Connection) -> tuple[int, bool]:
    """在同一连接内读取 (vendor_catalog_revision, is_seeded)。"""
    rows = conn.execute(
        select(app_settings.c.key, app_settings.c.value_json).where(
            app_settings.c.key.in_([VENDOR_REVISION_KEY, VENDOR_SEEDED_KEY])
        )
    ).mappings().all()
    meta = {str(r["key"]): str(r["value_json"]) for r in rows}
    is_seeded = VENDOR_SEEDED_KEY in meta
    revision = 0
    if VENDOR_REVISION_KEY in meta:
        try:
            revision = int(json.loads(meta[VENDOR_REVISION_KEY]))
        except (ValueError, TypeError, json.JSONDecodeError):
            revision = 0
    return revision, is_seeded


def get_vendor_catalog_revision_from_conn(conn: Connection) -> int:
    """在同一连接内读取当前持久单调目录版本号。"""
    try:
        revision, _ = _read_catalog_meta_from_conn(conn)
        return revision
    except SQLAlchemyError:
        return 0


def _read_persisted_revision(setting_key: str, db_path: Path | None = None) -> int:
    resolved = resolve_db_path(db_path)
    _, missing = _db_target_key_and_missing(resolved)
    if missing:
        return 0
    try:
        engine = get_engine(db_path=resolved)
        with engine.connect() as conn:
            row = conn.execute(
                select(app_settings.c.value_json).where(app_settings.c.key == setting_key)
            ).first()
        if not row or row[0] is None:
            return 0
        return int(json.loads(str(row[0])))
    except (SQLAlchemyError, ValueError, TypeError, json.JSONDecodeError):
        return 0


def get_persisted_catalog_revision(db_path: Path | None = None) -> int:
    """轻量单值读取当前持久化的目录/规则版本号（用于多进程 API 缓存键）。"""
    return _read_persisted_revision(VENDOR_REVISION_KEY, db_path=db_path)


def get_persisted_watchlist_revision(db_path: Path | None = None) -> int:
    """轻量单值读取当前持久化的关注列表版本号（用于多进程 API 缓存键）。"""
    return _read_persisted_revision(WATCHLIST_REVISION_KEY, db_path=db_path)


def get_persisted_alerts_read_revision(db_path: Path | None = None) -> int:
    """轻量单值读取当前持久化的预警已读状态版本号（用于多进程 API 缓存键）。"""
    return _read_persisted_revision(ALERTS_READ_REVISION_KEY, db_path=db_path)


def get_persisted_digest_revision(db_path: Path | None = None) -> int:
    """轻量单值读取当前持久化的行情简报版本号（用于多进程 API 缓存键）。"""
    return _read_persisted_revision(DIGEST_REVISION_KEY, db_path=db_path)


def get_persisted_trade_records_revision(db_path: Path | None = None) -> int:
    """轻量单值读取当前持久化的交易记录版本号（用于多进程 API 缓存键）。"""
    return _read_persisted_revision(TRADE_RECORDS_REVISION_KEY, db_path=db_path)


def bump_trade_records_revision_in_conn(conn: Connection, now_iso: str | None = None) -> int:
    """在当前写事务内通过单条原子 UPSERT 递增 app_settings['trade_records_revision']（SQLite / PostgreSQL 通用）。"""
    ts = now_iso or _now_iso()
    stmt = dialect_insert(conn, app_settings).values(
        key=TRADE_RECORDS_REVISION_KEY,
        value_json="1",
        updated_at=ts,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["key"],
        set_={
            "value_json": cast(cast(app_settings.c.value_json, Integer) + 1, Text),
            "updated_at": stmt.excluded.updated_at,
        },
    )
    conn.execute(stmt)
    row = conn.execute(
        select(app_settings.c.value_json).where(app_settings.c.key == TRADE_RECORDS_REVISION_KEY)
    ).first()
    if row and row[0] is not None:
        try:
            return int(str(row[0]))
        except (ValueError, TypeError):
            return 1
    return 1


def bump_digest_revision_in_conn(conn: Connection, now_iso: str | None = None) -> int:
    """在当前写事务内原子递增 app_settings['digest_revision']。"""
    ts = now_iso or _now_iso()
    row = conn.execute(
        select(app_settings.c.value_json).where(app_settings.c.key == DIGEST_REVISION_KEY)
    ).first()
    current = 0
    if row and row[0] is not None:
        try:
            current = int(json.loads(str(row[0])))
        except (ValueError, TypeError, json.JSONDecodeError):
            current = 0
    next_rev = current + 1
    stmt = dialect_insert(conn, app_settings).values(
        key=DIGEST_REVISION_KEY,
        value_json=str(next_rev),
        updated_at=ts,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["key"],
        set_={
            "value_json": stmt.excluded.value_json,
            "updated_at": stmt.excluded.updated_at,
        },
    )
    conn.execute(stmt)
    return next_rev


def bump_watchlist_revision_in_conn(conn: Connection, now_iso: str | None = None) -> int:
    """在当前写事务内原子递增 app_settings['watchlist_revision']。"""
    ts = now_iso or _now_iso()
    row = conn.execute(
        select(app_settings.c.value_json).where(app_settings.c.key == WATCHLIST_REVISION_KEY)
    ).first()
    current = 0
    if row and row[0] is not None:
        try:
            current = int(json.loads(str(row[0])))
        except (ValueError, TypeError, json.JSONDecodeError):
            current = 0
    next_rev = current + 1
    stmt = dialect_insert(conn, app_settings).values(
        key=WATCHLIST_REVISION_KEY,
        value_json=str(next_rev),
        updated_at=ts,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["key"],
        set_={
            "value_json": stmt.excluded.value_json,
            "updated_at": stmt.excluded.updated_at,
        },
    )
    conn.execute(stmt)
    return next_rev


def bump_alerts_read_revision_in_conn(conn: Connection, now_iso: str | None = None) -> int:
    """在当前写事务内原子递增 app_settings['alerts_read_revision']。"""
    ts = now_iso or _now_iso()
    row = conn.execute(
        select(app_settings.c.value_json).where(app_settings.c.key == ALERTS_READ_REVISION_KEY)
    ).first()
    current = 0
    if row and row[0] is not None:
        try:
            current = int(json.loads(str(row[0])))
        except (ValueError, TypeError, json.JSONDecodeError):
            current = 0
    next_rev = current + 1
    stmt = dialect_insert(conn, app_settings).values(
        key=ALERTS_READ_REVISION_KEY,
        value_json=str(next_rev),
        updated_at=ts,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["key"],
        set_={
            "value_json": stmt.excluded.value_json,
            "updated_at": stmt.excluded.updated_at,
        },
    )
    conn.execute(stmt)
    return next_rev


def _build_single_sql_catalog_stmt(include_disabled: bool):
    """
    构造单条 SQL 语句同时读取 revision、seeded 标记、non_vps_keywords、总行数与 vendor_catalog 数据行：
    - 使用 SELECT 1 单行锚点 LEFT OUTER JOIN vendor_catalog，空目录时也稳定返回 1 行含准确 revision 的哨兵行；
    - 确保在 PostgreSQL 默认 READ COMMITTED 下 revision、非 VPS 过滤词与目录数据严格来自同一条语句的单一快照。
    """
    rev_subq = (
        select(app_settings.c.value_json)
        .where(app_settings.c.key == VENDOR_REVISION_KEY)
        .scalar_subquery()
    )
    seeded_subq = (
        select(app_settings.c.key)
        .where(app_settings.c.key == VENDOR_SEEDED_KEY)
        .scalar_subquery()
    )
    non_vps_subq = (
        select(app_settings.c.value_json)
        .where(app_settings.c.key == NON_VPS_KEYWORDS_KEY)
        .scalar_subquery()
    )
    total_cnt_subq = select(func.count()).select_from(vendor_catalog).scalar_subquery()
    anchor = select(literal(1).label("_anchor")).subquery()
    join_cond = literal(True) if include_disabled else (vendor_catalog.c.enabled == 1)

    return (
        select(
            rev_subq.label("rev_val"),
            seeded_subq.label("seeded_key"),
            non_vps_subq.label("non_vps_val"),
            total_cnt_subq.label("total_cnt"),
            vendor_catalog.c.vendor_id,
            vendor_catalog.c.name,
            vendor_catalog.c.display_name,
            vendor_catalog.c.priority,
            vendor_catalog.c.enabled,
            vendor_catalog.c.aliases_json,
            vendor_catalog.c.skus_json,
            vendor_catalog.c.updated_at,
        )
        .select_from(anchor.outerjoin(vendor_catalog, join_cond))
        .order_by(vendor_catalog.c.priority.asc(), vendor_catalog.c.vendor_id.asc())
    )


def _parse_non_vps_keywords_json(raw_json: str | None) -> tuple[str, list[str] | None]:
    """解析 app_settings['non_vps_keywords'] JSON，返回 ('ok'|'not_found'|'error', list|None)。"""
    if raw_json is None:
        return "not_found", None
    try:
        parsed = json.loads(str(raw_json))
    except (ValueError, TypeError, json.JSONDecodeError):
        logger.warning("解析 app_settings[%s] JSON 失败，回退默认非 VPS 过滤词", NON_VPS_KEYWORDS_KEY)
        return "error", None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("keywords"), list):
        logger.warning("app_settings[%s] 结构无效，回退默认非 VPS 过滤词", NON_VPS_KEYWORDS_KEY)
        return "error", None

    cleaned: list[str] = []
    seen: set[str] = set()
    for item in parsed["keywords"]:
        if not isinstance(item, str) or _contains_illegal_text_chars(item, forbid_control=True):
            logger.warning("app_settings[%s] 包含非法词条，回退默认非 VPS 过滤词", NON_VPS_KEYWORDS_KEY)
            return "error", None
        norm = item.strip().lower()
        if not norm or len(norm) > MAX_NON_VPS_KEYWORD_LEN:
            logger.warning("app_settings[%s] 包含空或超长词条，回退默认非 VPS 过滤词", NON_VPS_KEYWORDS_KEY)
            return "error", None
        if norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
    if len(cleaned) > MAX_NON_VPS_KEYWORDS:
        logger.warning("app_settings[%s] 数量超限，回退默认非 VPS 过滤词", NON_VPS_KEYWORDS_KEY)
        return "error", None
    return "ok", cleaned


def _parse_single_sql_catalog_rows(rows: list[Any]) -> tuple[int, dict[str, Any]]:
    if not rows:
        return 0, _fallback_default_catalog()

    first = rows[0]
    rev_raw = first["rev_val"]
    is_seeded = first["seeded_key"] is not None
    non_vps_raw = first["non_vps_val"] if "non_vps_val" in first else None
    total_cnt = int(first["total_cnt"] or 0)
    revision = 0
    if rev_raw is not None:
        try:
            revision = int(json.loads(str(rev_raw)))
        except (ValueError, TypeError, json.JSONDecodeError):
            revision = 0

    vendor_rows = [r for r in rows if r["vendor_id"] is not None]
    if not vendor_rows and not is_seeded and revision == 0 and total_cnt == 0 and non_vps_raw is None:
        return 0, _fallback_default_catalog()

    raw_default = _load_default_vendors_raw()
    default_non_vps = list(raw_default.get("non_vps_keywords", []))
    nvk_status, nvk_list = _parse_non_vps_keywords_json(non_vps_raw)
    effective_non_vps = nvk_list if (nvk_status == "ok" and nvk_list is not None) else default_non_vps

    catalog = {
        "vendors": [_row_to_vendor_dict(r) for r in vendor_rows],
        "non_vps_keywords": effective_non_vps,
    }
    return revision, catalog


def read_vendor_catalog_with_revision_from_conn(
    conn: Connection,
    include_disabled: bool = False,
) -> tuple[int, dict[str, Any]]:
    """通过单条 SQL 原子快照一次性读取 (revision, catalog)，严禁另开新连接。"""
    try:
        rows = conn.execute(_build_single_sql_catalog_stmt(include_disabled=include_disabled)).mappings().all()
        return _parse_single_sql_catalog_rows(rows)
    except SQLAlchemyError:
        return 0, _fallback_default_catalog()


def get_catalog_from_conn(conn: Connection, include_disabled: bool = False) -> dict[str, Any]:
    """复用已有 DB 连接读取生效词典，不另开新连接。"""
    return read_vendor_catalog_with_revision_from_conn(conn, include_disabled=include_disabled)[1]


def build_sku_catalog_map(catalog: dict[str, Any]) -> dict[str, dict[str, str]]:
    """从目录字典构建具体 SKU 映射：sku_key -> {vendor, vendor_id, label, region}。"""
    mapping: dict[str, dict[str, str]] = {}
    for vendor in catalog.get("vendors", []):
        vid = str(vendor["id"])
        vname = str(vendor["name"])
        for sku in vendor.get("skus", []):
            sk = str(sku["sku_key"])
            if sk and sk != "unknown" and not sk.endswith(":general"):
                mapping[sk] = {
                    "vendor": vname,
                    "vendor_id": vid,
                    "label": str(sku.get("label") or sk),
                    "region": str(sku.get("region") or ""),
                }
    return mapping


def get_sku_catalog_from_conn(conn: Connection) -> dict[str, dict[str, str]]:
    """复用已有 DB 连接一次性加载已启用厂家的具体 SKU 映射表供内存 O(1) 查找。"""
    catalog = get_catalog_from_conn(conn, include_disabled=False)
    return build_sku_catalog_map(catalog)


def get_effective_vendor_catalog_with_revision(
    db_path: Path | None = None,
    include_disabled: bool = False,
) -> tuple[int, dict[str, Any]]:
    """
    获取当前生效厂家与机型词典及持久单调版本号：
    - 缓存命中时仅查 1 行 revision 快速确认；
    - 缓存未命中或 revision 变化时，通过单条 SQL 原子快照同时读取 revision 与全部目录行并原子写入缓存；
    - 未初始化 DB（纯单测直调）时安全回退到 vendors.json。
    """
    if not include_disabled:
        pinned = _PINNED_CATALOG.get()
        if pinned is not None:
            return 0, pinned

    db_path = resolve_db_path(db_path)
    db_key, missing = _db_target_key_and_missing(db_path)
    if missing:
        return 0, _fallback_default_catalog()

    cache_key = (db_key, bool(include_disabled))
    with _CATALOG_CACHE_LOCK:
        cached_entry = _CATALOG_CACHE.get(cache_key)

    try:
        engine = get_engine(db_path=db_path)
        with engine.connect() as conn:
            if cached_entry is not None and cached_entry[0] > 0:
                cur_rev = get_vendor_catalog_revision_from_conn(conn)
                if cur_rev == cached_entry[0]:
                    return cached_entry[0], cached_entry[1]

            # 缓存未命中或版本已更新：用单条 SQL 原子快照同时读取 revision + 目录行
            rows = conn.execute(_build_single_sql_catalog_stmt(include_disabled=include_disabled)).mappings().all()

        revision, catalog = _parse_single_sql_catalog_rows(rows)
        if revision > 0:
            with _CATALOG_CACHE_LOCK:
                _CATALOG_CACHE[cache_key] = (revision, catalog)
        return revision, catalog
    except SQLAlchemyError:
        return 0, _fallback_default_catalog()


def get_effective_vendor_catalog(
    db_path: Path | None = None,
    include_disabled: bool = False,
) -> dict[str, Any]:
    return get_effective_vendor_catalog_with_revision(
        db_path=db_path,
        include_disabled=include_disabled,
    )[1]


def list_admin_vendors(db_path: Path | None = None) -> list[dict[str, Any]]:
    catalog = get_effective_vendor_catalog(db_path=db_path, include_disabled=True)
    return deepcopy(catalog["vendors"])


def create_admin_vendor(payload: dict[str, Any], db_path: Path | None = None) -> dict[str, Any]:
    validated = validate_vendor_payload(payload.get("vendor_id", ""), payload)
    vid = validated["vendor_id"]

    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_ADMIN) as conn:
        exists = conn.execute(
            select(vendor_catalog.c.vendor_id).where(vendor_catalog.c.vendor_id == vid)
        ).first()
        if exists is not None:
            raise AdminConflictError(f"厂家 ID '{vid}' 已存在")

        _assert_global_sku_uniqueness(conn, vid, validated["skus"])

        prev_max = conn.execute(select(func.max(vendor_catalog.c.updated_at))).scalar_one_or_none()
        now_iso = _next_monotonic_iso(str(prev_max) if prev_max else None)
        conn.execute(
            vendor_catalog.insert().values(
                vendor_id=vid,
                name=validated["name"],
                display_name=validated["display_name"],
                priority=validated["priority"],
                enabled=1 if validated["enabled"] else 0,
                aliases_json=json.dumps(validated["aliases"], ensure_ascii=False),
                skus_json=json.dumps(validated["skus"], ensure_ascii=False),
                updated_at=now_iso,
            )
        )
        _bump_catalog_revision(conn, now_iso)
        row = conn.execute(
            select(vendor_catalog).where(vendor_catalog.c.vendor_id == vid)
        ).mappings().first()

    invalidate_vendor_catalog_cache()
    api_cache.clear()
    return _row_to_vendor_dict(row)


def update_admin_vendor(
    vendor_id: str,
    payload: dict[str, Any],
    db_path: Path | None = None,
) -> dict[str, Any]:
    validated = validate_vendor_payload(vendor_id, payload)
    vid = validated["vendor_id"]

    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_ADMIN) as conn:
        existing = conn.execute(
            select(vendor_catalog.c.vendor_id).where(vendor_catalog.c.vendor_id == vid)
        ).first()
        if existing is None:
            raise AdminNotFoundError(f"厂家 '{vid}' 不存在")

        _assert_global_sku_uniqueness(conn, vid, validated["skus"])

        prev_max = conn.execute(select(func.max(vendor_catalog.c.updated_at))).scalar_one_or_none()
        now_iso = _next_monotonic_iso(str(prev_max) if prev_max else None)
        conn.execute(
            update(vendor_catalog)
            .where(vendor_catalog.c.vendor_id == vid)
            .values(
                name=validated["name"],
                display_name=validated["display_name"],
                priority=validated["priority"],
                enabled=1 if validated["enabled"] else 0,
                aliases_json=json.dumps(validated["aliases"], ensure_ascii=False),
                skus_json=json.dumps(validated["skus"], ensure_ascii=False),
                updated_at=now_iso,
            )
        )
        _bump_catalog_revision(conn, now_iso)
        row = conn.execute(
            select(vendor_catalog).where(vendor_catalog.c.vendor_id == vid)
        ).mappings().first()

    invalidate_vendor_catalog_cache()
    api_cache.clear()
    return _row_to_vendor_dict(row)


def delete_admin_vendor(vendor_id: str, db_path: Path | None = None) -> str:
    vid = validate_vendor_id(vendor_id)
    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_ADMIN) as conn:
        res = conn.execute(delete(vendor_catalog).where(vendor_catalog.c.vendor_id == vid))
        if int(res.rowcount or 0) == 0:
            raise AdminNotFoundError(f"厂家 '{vid}' 不存在")
        now_iso = _now_iso()
        _bump_catalog_revision(conn, now_iso)

    invalidate_vendor_catalog_cache()
    api_cache.clear()
    return vid


def reset_default_vendors(mode: str = "merge", db_path: Path | None = None) -> dict[str, Any]:
    if mode not in {"merge", "replace"}:
        raise AdminValidationError("mode 仅支持 'merge' 或 'replace'")

    raw = _load_default_vendors_raw()
    default_list = raw.get("vendors", [])

    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_ADMIN) as conn:
        prev_max = conn.execute(select(func.max(vendor_catalog.c.updated_at))).scalar_one_or_none()
        now_iso = _next_monotonic_iso(str(prev_max) if prev_max else None)

        if mode == "replace":
            conn.execute(delete(vendor_catalog))
            existing_ids: set[str] = set()
            existing_sku_owners: dict[str, str] = {}
        else:
            existing_rows = conn.execute(
                select(vendor_catalog.c.vendor_id, vendor_catalog.c.skus_json)
            ).mappings().all()
            existing_ids = {str(r["vendor_id"]) for r in existing_rows}
            existing_sku_owners = {}
            for r in existing_rows:
                try:
                    loaded_skus = json.loads(r["skus_json"] or "[]")
                except json.JSONDecodeError:
                    continue
                if isinstance(loaded_skus, list):
                    for sk_obj in loaded_skus:
                        if isinstance(sk_obj, dict) and sk_obj.get("sku_key"):
                            existing_sku_owners[str(sk_obj["sku_key"]).strip()] = str(r["vendor_id"])

        to_insert = []
        for v in default_list:
            vid = str(v["id"]).strip()
            if mode == "merge" and vid in existing_ids:
                continue
            skus = v.get("skus", [])
            if mode == "merge":
                for sk_obj in skus:
                    sk = str(sk_obj.get("sku_key") or "").strip()
                    if sk and sk in existing_sku_owners:
                        raise AdminValidationError(
                            f"默认厂家 '{vid}' 的 sku_key '{sk}' 与现有厂家 '{existing_sku_owners[sk]}' 冲突"
                        )
                    if sk:
                        existing_sku_owners[sk] = vid
            name = str(v["name"]).strip()
            display_name = str(v.get("display_name") or name).strip()
            to_insert.append(
                {
                    "vendor_id": vid,
                    "name": name,
                    "display_name": display_name,
                    "priority": int(v.get("priority", 2)),
                    "enabled": 1,
                    "aliases_json": json.dumps(
                        [str(a).strip() for a in v.get("aliases", []) if str(a).strip()],
                        ensure_ascii=False,
                    ),
                    "skus_json": json.dumps(skus, ensure_ascii=False),
                    "updated_at": now_iso,
                }
            )

        if to_insert:
            stmt = (
                dialect_insert(conn, vendor_catalog)
                .values(to_insert)
                .on_conflict_do_nothing(index_elements=["vendor_id"])
            )
            conn.execute(stmt)

        _bump_catalog_revision(conn, now_iso)

    invalidate_vendor_catalog_cache()
    api_cache.clear()
    vendors = list_admin_vendors(db_path=db_path)
    return {"mode": mode, "affected": len(to_insert), "vendors": vendors}


# ==================== 跨进程运维任务防重、租约续期与状态追踪 ====================


def _default_op_state() -> dict[str, Any]:
    return {
        "running": False,
        "op_id": None,
        "started_at": None,
        "heartbeat_at": None,
        "finished_at": None,
        "status": "idle",
        "message": "",
        "result": None,
        "recent_ops": [],
    }


def _op_setting_key(op_name: str) -> str:
    if op_name not in VALID_OP_NAMES:
        raise AdminValidationError(f"不支持的运维任务类型: {op_name}")
    return f"{OPS_STATE_KEY_PREFIX}{op_name}"


def _resolve_op_id(client_op_id: str | None) -> str:
    if isinstance(client_op_id, str):
        cleaned = client_op_id.strip()
        if OP_ID_RE.fullmatch(cleaned):
            return cleaned
    return secrets.token_hex(8)


def _parse_utc_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_op_lease_expired(state: dict[str, Any], lease_seconds: int, now_dt: datetime) -> bool:
    if not state.get("running"):
        return False
    hb_dt = _parse_utc_iso(state.get("heartbeat_at")) or _parse_utc_iso(state.get("started_at"))
    if hb_dt is None:
        return True
    return (now_dt - hb_dt).total_seconds() >= max(1, int(lease_seconds))


def _normalize_recent_ops(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    cleaned: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        oid = item.get("op_id")
        if not isinstance(oid, str) or not oid.strip() or oid in seen:
            continue
        seen.add(oid)
        cleaned.append(
            {
                "op_id": oid,
                "status": str(item.get("status") or "error"),
                "message": str(item.get("message") or ""),
                "result": item.get("result") if isinstance(item.get("result"), dict) else None,
                "started_at": item.get("started_at"),
                "finished_at": item.get("finished_at"),
            }
        )
        if len(cleaned) >= MAX_RECENT_OPS:
            break
    return cleaned


def _append_recent_op(
    existing: list[dict[str, Any]],
    *,
    op_id: str,
    status: str,
    message: str,
    result: dict[str, Any] | None,
    started_at: str | None,
    finished_at: str | None,
) -> list[dict[str, Any]]:
    entry = {
        "op_id": op_id,
        "status": status,
        "message": message,
        "result": result if isinstance(result, dict) else None,
        "started_at": started_at,
        "finished_at": finished_at,
    }
    filtered = [item for item in existing if item.get("op_id") != op_id]
    return [entry, *filtered][:MAX_RECENT_OPS]


def _normalize_op_state(raw_json: str | None) -> dict[str, Any]:
    base = _default_op_state()
    if not raw_json:
        return base
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError:
        return base
    if not isinstance(parsed, dict):
        return base
    started_at = parsed.get("started_at")
    heartbeat_at = parsed.get("heartbeat_at") or started_at
    return {
        "running": bool(parsed.get("running", False)),
        "op_id": parsed.get("op_id"),
        "started_at": started_at,
        "heartbeat_at": heartbeat_at,
        "finished_at": parsed.get("finished_at"),
        "status": str(parsed.get("status") or "idle"),
        "message": str(parsed.get("message") or ""),
        "result": parsed.get("result") if isinstance(parsed.get("result"), dict) else None,
        "recent_ops": _normalize_recent_ops(parsed.get("recent_ops")),
    }


def _public_op_view(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "running": bool(state.get("running", False)),
        "op_id": state.get("op_id"),
        "started_at": state.get("started_at"),
        "heartbeat_at": state.get("heartbeat_at"),
        "finished_at": state.get("finished_at"),
        "status": str(state.get("status") or "idle"),
        "message": str(state.get("message") or ""),
        "result": state.get("result") if isinstance(state.get("result"), dict) else None,
    }


def _read_op_state_from_conn(conn: Connection, op_name: str) -> dict[str, Any]:
    key = _op_setting_key(op_name)
    row = conn.execute(select(app_settings.c.value_json).where(app_settings.c.key == key)).first()
    return _normalize_op_state(str(row[0]) if row and row[0] is not None else None)


def _write_op_state_to_conn(
    conn: Connection,
    op_name: str,
    state: dict[str, Any],
    now_iso: str,
) -> None:
    key = _op_setting_key(op_name)
    payload = json.dumps(state, ensure_ascii=False)
    stmt = dialect_insert(conn, app_settings).values(
        key=key,
        value_json=payload,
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


def is_op_owner(conn: Connection, op_name: str, op_id: str) -> bool:
    """在当前数据库连接内校验 op_id 是否仍持有该运维任务的活跃运行租约。"""
    if not op_id:
        return False
    cur = _read_op_state_from_conn(conn, op_name)
    return bool(cur.get("running")) and cur.get("op_id") == op_id


def renew_op_heartbeat(
    op_name: str,
    op_id: str,
    db_path: Path | None = None,
) -> bool:
    """续期正在运行任务的活跃心跳；仅当仍由当前 op_id 持有租约时更新并返回 True。"""
    _op_setting_key(op_name)
    if not op_id:
        return False
    resolved = resolve_db_path(db_path)
    with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
        cur = _read_op_state_from_conn(conn, op_name)
        if not cur.get("running") or cur.get("op_id") != op_id:
            return False
        now_iso = _now_iso()
        updated = {**cur, "heartbeat_at": now_iso}
        _write_op_state_to_conn(conn, op_name, updated, now_iso)
        return True


def try_acquire_op(
    op_name: str,
    db_path: Path | None = None,
    lease_seconds: int = DEFAULT_OP_LEASE_SECONDS,
    op_id: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    """
    在共享数据库写锁事务内原子占用运维任务（跨 Uvicorn worker 生效）：
    - 基于 heartbeat_at 判断执行者是否活跃：未超过 lease_seconds 拒绝占位返回 (False, current_view)；
    - 否则支持使用客户端传入的合法 op_id（或自动生成），写入 running=True 与初始 heartbeat_at。
    """
    _op_setting_key(op_name)
    resolved = resolve_db_path(db_path)
    with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
        cur = _read_op_state_from_conn(conn, op_name)
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        if cur.get("running") and not _is_op_lease_expired(cur, lease_seconds, now_dt):
            return False, _public_op_view(cur)

        recent_ops = list(cur.get("recent_ops") or [])
        if cur.get("running") and isinstance(cur.get("op_id"), str) and cur["op_id"]:
            recent_ops = _append_recent_op(
                recent_ops,
                op_id=cur["op_id"],
                status="error",
                message="上次任务租约失联，已被新任务接管",
                result=None,
                started_at=cur.get("started_at"),
                finished_at=now_iso,
            )

        resolved_op_id = _resolve_op_id(op_id)
        next_state = {
            "running": True,
            "op_id": resolved_op_id,
            "started_at": now_iso,
            "heartbeat_at": now_iso,
            "finished_at": None,
            "status": "running",
            "message": "任务正在后台执行中...",
            "result": None,
            "recent_ops": recent_ops,
        }
        _write_op_state_to_conn(conn, op_name, next_state, now_iso)
        return True, _public_op_view(next_state)


def finish_op(
    op_name: str,
    op_id: str,
    status: str,
    message: str,
    result: dict[str, Any] | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """在共享数据库写锁事务内校验 op_id 一致后写入终态（running=False）并归档至 recent_ops。"""
    _op_setting_key(op_name)
    resolved = resolve_db_path(db_path)
    with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
        cur = _read_op_state_from_conn(conn, op_name)
        if cur.get("op_id") != op_id:
            return _public_op_view(cur)
        now_iso = _now_iso()
        recent_ops = _append_recent_op(
            list(cur.get("recent_ops") or []),
            op_id=op_id,
            status=status,
            message=message,
            result=result,
            started_at=cur.get("started_at"),
            finished_at=now_iso,
        )
        final_state = {
            "running": False,
            "op_id": op_id,
            "started_at": cur.get("started_at"),
            "heartbeat_at": now_iso,
            "finished_at": now_iso,
            "status": status,
            "message": message,
            "result": result,
            "recent_ops": recent_ops,
        }
        _write_op_state_to_conn(conn, op_name, final_state, now_iso)
        return _public_op_view(final_state)


def _build_tracked_op_info(
    raw_state: dict[str, Any],
    view_state: dict[str, Any],
    target_op_id: str,
) -> dict[str, Any]:
    if view_state.get("op_id") == target_op_id:
        return {
            "op_id": target_op_id,
            "found": True,
            "running": bool(view_state.get("running", False)),
            "status": view_state.get("status", "idle"),
            "message": view_state.get("message", ""),
            "result": view_state.get("result"),
            "started_at": view_state.get("started_at"),
            "finished_at": view_state.get("finished_at"),
        }

    for item in raw_state.get("recent_ops") or []:
        if item.get("op_id") == target_op_id:
            return {
                "op_id": target_op_id,
                "found": True,
                "running": False,
                "status": item.get("status", "error"),
                "message": item.get("message", ""),
                "result": item.get("result"),
                "started_at": item.get("started_at"),
                "finished_at": item.get("finished_at"),
            }

    return {
        "op_id": target_op_id,
        "found": False,
        "running": False,
        "status": "not_found",
        "message": "未查到该次提交的终态记录",
        "result": None,
        "started_at": None,
        "finished_at": None,
    }


def get_ops_status(
    db_path: Path | None = None,
    lease_seconds: int = DEFAULT_OP_LEASE_SECONDS,
    sync_op_id: str | None = None,
    reparse_op_id: str | None = None,
) -> dict[str, dict[str, Any]]:
    """
    从共享 app_settings 读取 sync / reparse 最新运行状态：
    - 基于 heartbeat_at 判断租约是否失联；
    - 传入 sync_op_id / reparse_op_id 时附带 tracked 字段精确返回该次提交的运行态或终态。
    """
    resolved = resolve_db_path(db_path)
    now_dt = datetime.now(timezone.utc)
    result: dict[str, dict[str, Any]] = {}
    keys = [_op_setting_key(name) for name in VALID_OP_NAMES]
    tracked_targets: dict[str, str | None] = {
        "sync": sync_op_id.strip() if isinstance(sync_op_id, str) and sync_op_id.strip() else None,
        "reparse": reparse_op_id.strip() if isinstance(reparse_op_id, str) and reparse_op_id.strip() else None,
    }

    with get_conn(db_path=resolved) as conn:
        rows = conn.execute(
            select(app_settings.c.key, app_settings.c.value_json).where(app_settings.c.key.in_(keys))
        ).mappings().all()

    by_key = {str(r["key"]): r["value_json"] for r in rows}
    for name in VALID_OP_NAMES:
        raw_state = _normalize_op_state(by_key.get(_op_setting_key(name)))
        view = _public_op_view(raw_state)
        if raw_state.get("running") and _is_op_lease_expired(raw_state, lease_seconds, now_dt):
            view = {
                **view,
                "running": False,
                "status": "error",
                "message": "上次任务租约失联或异常中断，可重新触发",
            }
        target_id = tracked_targets.get(name)
        if target_id:
            view["tracked"] = _build_tracked_op_info(raw_state, view, target_id)
        result[name] = view
    return result


def reset_ops_state(db_path: Path | None = None) -> None:
    """清理持久化运维任务状态（供测试重置使用）。"""
    resolved = resolve_db_path(db_path)
    keys = [_op_setting_key(name) for name in VALID_OP_NAMES]
    with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
        conn.execute(delete(app_settings).where(app_settings.c.key.in_(keys)))


# ==================== 实时推送通道配置读写与 URL 安全校验 ====================


def _normalize_notify_target_url(url: str) -> tuple[str, str, int, str, str] | None:
    cleaned = (url or "").strip()
    if not cleaned:
        return None
    try:
        parsed = urlsplit(cleaned)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
        path = (parsed.path or "").rstrip("/")
        query = parsed.query or ""
        if not scheme or not host:
            return None
        return (scheme, host, port, path, query)
    except ValueError:
        return None


def resolve_and_verify_notify_host(hostname: str, port: int, *, allow_private: bool = False) -> list[str]:
    """
    推送发包前解析目标主机并返回经校验的可连接 IP 列表（供发包层直接连接已验 IP，消除 DNS 重绑定 TOCTOU）：
    - 若本身为 IP 字面量：校验私网策略后直接返回 `[ip]`；
    - 若为域名：通过 socket.getaddrinfo 解析全部 IP；未放行私网时任一解析结果落入私网/环回/CGNAT 即整体拒绝。
    """
    host = hostname.strip().rstrip(".")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host:
        raise AdminValidationError("推送目标缺少有效主机名")

    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if _is_private_or_local_host(str(ip_obj)) and not allow_private:
            raise AdminValidationError(
                "默认禁止推送到本机或内网地址，如需推送至内网服务请设置环境变量 NOTIFY_ALLOW_PRIVATE_URLS=1"
            )
        return [str(ip_obj)]

    if _is_private_or_local_host(host) and not allow_private:
        raise AdminValidationError(
            "默认禁止推送到本机或内网地址，如需推送至内网服务请设置环境变量 NOTIFY_ALLOW_PRIVATE_URLS=1"
        )

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise NotifyOutboundError("dns_failed", "目标域名解析失败") from exc

    resolved_ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if sockaddr and len(sockaddr) >= 1 and isinstance(sockaddr[0], str):
            ip_str = sockaddr[0].strip()
            if ip_str and ip_str not in seen:
                seen.add(ip_str)
                resolved_ips.append(ip_str)

    if not resolved_ips:
        raise NotifyOutboundError("dns_failed", "目标域名解析失败")

    if not allow_private:
        for ip_str in resolved_ips:
            if _is_private_or_local_host(ip_str):
                raise AdminValidationError("目标域名解析到受限内网或本机地址，已拒绝出站")

    return resolved_ips


def validate_notify_url(
    raw: Any,
    *,
    allow_private: bool = False,
    allow_query: bool = True,
    verify_dns: bool = False,
    field_name: str = "url",
    max_len: int = 1000,
) -> str:
    """
    独立推送目标 URL 安全校验：
    - 仅允许 http:// 或 https://；
    - 拒绝凭据内嵌（user:pass@host）、片段（#）、控制字符与空白字符；
    - 按需允许合法 query 参数；
    - 复用 _is_private_or_local_host 与可选 DNS 解析复验拦截私网/环回/链路本地/CGNAT/DNS 重绑定，
      allow_private=True 时放行内网自建服务。
    """
    cleaned = _validate_text(raw if raw is not None else "", field_name, required=False, max_len=max_len)
    if not cleaned:
        return ""
    if any(ch.isspace() for ch in cleaned):
        raise AdminValidationError(f"{field_name} 不能包含空白字符")
    if "#" in cleaned:
        raise AdminValidationError(f"{field_name} 不能包含片段（#）")
    if not allow_query and "?" in cleaned:
        raise AdminValidationError(f"{field_name} 不能包含查询参数（?）")

    try:
        parsed = urlsplit(cleaned)
        port = parsed.port
    except ValueError as exc:
        raise AdminValidationError(f"{field_name} 格式无效") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise AdminValidationError(f"{field_name} 仅支持 http:// 或 https:// 协议")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise AdminValidationError(f"{field_name} 不允许包含用户信息或凭据（@）")
    if parsed.fragment:
        raise AdminValidationError(f"{field_name} 不能包含片段（#）")
    if not allow_query and parsed.query:
        raise AdminValidationError(f"{field_name} 不能包含查询参数（?）")
    if not parsed.netloc or not parsed.hostname:
        raise AdminValidationError(f"{field_name} 缺少有效主机名")

    is_private = _is_private_or_local_host(parsed.hostname)
    if is_private and not allow_private:
        raise AdminValidationError(
            "默认禁止推送到本机或内网地址，如需推送至内网服务请设置环境变量 NOTIFY_ALLOW_PRIVATE_URLS=1"
        )

    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    if verify_dns:
        resolve_and_verify_notify_host(parsed.hostname, effective_port, allow_private=allow_private)

    clean_path = (parsed.path or "").rstrip("/")
    query_part = f"?{parsed.query}" if parsed.query else ""
    return f"{scheme}://{parsed.netloc}{clean_path}{query_part}"


def normalize_rss_url_for_match(raw: str | None) -> tuple[str, str, int, str, str] | None:
    """
    规范化 RSS URL 用于与环境变量 NODESEEK_RSS_URL 执行精确等值比对：
    - 去除首尾空白；
    - 拒绝包含控制字符、内部空白、凭据（user:pass@）、片段（#）或非 http/https 协议的地址；
    - scheme 与 host 统一小写（IP 字面量规范化、去尾点），默认端口 :80/:443 归一；
    - 路径空等价 '/'，精确保留非根路径与 query。
    """
    if not isinstance(raw, str):
        return None
    if _contains_illegal_text_chars(raw, forbid_control=True):
        return None
    cleaned = raw.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned) or "#" in cleaned:
        return None
    try:
        parsed = urlsplit(cleaned)
        port = parsed.port
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        return None
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return None
    if parsed.fragment:
        return None
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        return None
    try:
        hostname = str(ipaddress.ip_address(hostname))
    except ValueError:
        pass
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    path = parsed.path if parsed.path else "/"
    query = parsed.query or ""
    return (scheme, hostname, effective_port, path, query)


def is_env_configured_rss_url(url: str) -> bool:
    """
    仅当环境变量 NODESEEK_RSS_URL 显式设置且非空，且经规范化后与目标 url 精确相等时返回 True。
    用于对运维固定内网 RSS 反代做精准单源放行，不影响任何其他私网地址或推送出站规则。
    """
    env_raw = os.getenv("NODESEEK_RSS_URL", "").strip()
    if not env_raw:
        return False
    env_norm = normalize_rss_url_for_match(env_raw)
    target_norm = normalize_rss_url_for_match(url)
    if env_norm is None or target_norm is None:
        return False
    return env_norm == target_norm


def _parse_unwrapped_ip(
    host_or_ip: str | ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if isinstance(host_or_ip, ipaddress.IPv4Address):
        return host_or_ip
    if isinstance(host_or_ip, ipaddress.IPv6Address):
        return host_or_ip.ipv4_mapped or host_or_ip
    cleaned = host_or_ip.strip().rstrip(".")
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if not cleaned:
        return None
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def is_forbidden_metadata_or_link_local_ip(
    host_or_ip: str | ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    """
    判断是否为云元数据 / 链路本地 / 未指定地址（先解包 IPv4-mapped IPv6）：
    - 169.254.0.0/16、fe80::/10、0.0.0.0/8、::/128；
    - 100.100.100.200/32（阿里云 ECS 元数据）、fd00:ec2::254/128（AWS EC2 IPv6 元数据）、192.0.0.192/32（Oracle 元数据）。
    """
    ip = _parse_unwrapped_ip(host_or_ip)
    if ip is None:
        return False
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in net for net in _FORBIDDEN_LINK_LOCAL_OR_UNSPECIFIED_V4)
    return any(ip in net for net in _FORBIDDEN_LINK_LOCAL_OR_UNSPECIFIED_V6)


def is_allowed_env_rss_ip(host_or_ip: str) -> bool:
    """
    校验固定环境变量 NODESEEK_RSS_URL 目标 IP 是否安全允许：
    - 严禁云元数据、链路本地与未指定地址（含 169.254/16、100.100.100.200/32、192.0.0.192/32、fd00:ec2::254/128、fe80::/10、0/8、::/128）；
    - 允许合法公网 IP 及内网/环回/CGNAT 反代段（10/8、172.16/12、192.168/16、127/8、100.64/10、::1/128、fc00::/7）；
    - 拒绝组播与其他保留段。
    """
    ip = _parse_unwrapped_ip(host_or_ip)
    if ip is None:
        return False
    if is_forbidden_metadata_or_link_local_ip(ip):
        return False
    if isinstance(ip, ipaddress.IPv4Address):
        if any(ip in net for net in _ALLOWED_ENV_RSS_PRIVATE_V4):
            return True
    else:
        if any(ip in net for net in _ALLOWED_ENV_RSS_PRIVATE_V6):
            return True
    return not _is_private_or_local_host(str(ip))


def resolve_and_verify_rss_host(
    hostname: str,
    port: int,
    *,
    allow_private: bool = False,
    allow_env_fixed_private: bool = False,
) -> list[str]:
    """
    RSS 抓取前解析目标主机并返回经 SSRF 校验的可连接 IP 列表（消除 DNS 重绑定 TOCTOU）：
    - 无论是否命中固定 NODESEEK_RSS_URL、无论是否开启 NOTIFY_ALLOW_PRIVATE_URLS，
      一律优先硬拒绝云元数据、链路本地与未指定地址（含 IPv4-mapped IPv6）；
    - 默认仅允许公网 IP；
    - 当 allow_env_fixed_private=True（首跳精确命中环境变量 NODESEEK_RSS_URL）时，
      仅额外放行私网/内网/环回/CGNAT 反代段。
    """
    host = hostname.strip().rstrip(".")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host:
        raise AdminValidationError("rss_url 缺少有效主机名")

    ip_obj = _parse_unwrapped_ip(host)
    if ip_obj is not None:
        if is_forbidden_metadata_or_link_local_ip(ip_obj):
            raise AdminValidationError(_RSS_METADATA_BLOCKED_MSG)
        ip_literal = str(ip_obj)
        if not allow_private:
            if allow_env_fixed_private:
                if not is_allowed_env_rss_ip(ip_literal):
                    raise AdminValidationError(_RSS_PRIVATE_BLOCKED_MSG)
            elif _is_private_or_local_host(ip_literal):
                raise AdminValidationError(_RSS_PRIVATE_BLOCKED_MSG)
        return [str(ipaddress.ip_address(host))]

    if not allow_private and not allow_env_fixed_private and _is_private_or_local_host(host):
        raise AdminValidationError(_RSS_PRIVATE_BLOCKED_MSG)

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise NotifyOutboundError("dns_failed", "目标域名解析失败") from exc

    resolved_ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if sockaddr and len(sockaddr) >= 1 and isinstance(sockaddr[0], str):
            ip_str = sockaddr[0].strip()
            if ip_str and ip_str not in seen:
                seen.add(ip_str)
                resolved_ips.append(ip_str)

    if not resolved_ips:
        raise NotifyOutboundError("dns_failed", "目标域名解析失败")

    # 第一优先级：任何放行分支之前，对每个解析 IP 硬拒绝云元数据 / 链路本地 / 未指定段
    for ip_str in resolved_ips:
        if is_forbidden_metadata_or_link_local_ip(ip_str):
            raise AdminValidationError(_RSS_METADATA_BLOCKED_MSG)

    if not allow_private:
        for ip_str in resolved_ips:
            if allow_env_fixed_private:
                if not is_allowed_env_rss_ip(ip_str):
                    raise AdminValidationError(_RSS_PRIVATE_BLOCKED_MSG)
            elif _is_private_or_local_host(ip_str):
                raise AdminValidationError(_RSS_PRIVATE_BLOCKED_MSG)

    return resolved_ips


def validate_rss_url(
    raw: Any,
    *,
    allow_private: bool | None = None,
    allow_env_fixed_private: bool = True,
    field_name: str = "rss_url",
    max_len: int = RUNTIME_RSS_URL_MAX_LEN,
) -> str:
    """
    RSS 采集目标 URL 统一安全校验（供管理后台保存与抓取器首跳/重定向共用）：
    - 仅允许 http:// 或 https://，拒绝凭据（user:pass@）、片段（#）、空白与控制字符；
    - 无论是否命中固定 NODESEEK_RSS_URL、无论 NOTIFY_ALLOW_PRIVATE_URLS 是否开启，
      一律先硬拒绝云元数据、链路本地与未指定地址（含 IPv4-mapped IPv6）；
    - 默认仅允许公网地址；若 allow_env_fixed_private=True 且精确命中环境变量 NODESEEK_RSS_URL，
      仅放行私网/内网/环回/CGNAT 反代段。
    """
    cleaned = _validate_text(raw if raw is not None else "", field_name, required=True, max_len=max_len)
    if any(ch.isspace() for ch in cleaned):
        raise AdminValidationError(f"{field_name} 不能包含空白字符")
    if "#" in cleaned:
        raise AdminValidationError(f"{field_name} 不能包含片段（#）")

    try:
        parsed = urlsplit(cleaned)
        _ = parsed.port
    except ValueError as exc:
        raise AdminValidationError(f"{field_name} 格式无效") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise AdminValidationError(f"{field_name} 仅支持 http:// 或 https:// 协议")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise AdminValidationError(f"{field_name} 不允许包含用户信息或凭据（@）")
    if parsed.fragment:
        raise AdminValidationError(f"{field_name} 不能包含片段（#）")
    if not parsed.netloc or not parsed.hostname:
        raise AdminValidationError(f"{field_name} 缺少有效主机名")

    host = parsed.hostname.strip()
    # 第一优先级：任何放行分支之前，先对字面 IP 执行云元数据 / 链路本地 / 未指定段硬拒绝
    if is_forbidden_metadata_or_link_local_ip(host):
        raise AdminValidationError(_RSS_METADATA_BLOCKED_MSG)

    eff_allow_private = get_notify_allow_private_urls() if allow_private is None else bool(allow_private)
    env_fixed_matched = bool(allow_env_fixed_private) and is_env_configured_rss_url(cleaned)

    if not eff_allow_private:
        if env_fixed_matched:
            if _parse_unwrapped_ip(host) is not None and not is_allowed_env_rss_ip(host):
                raise AdminValidationError(_RSS_PRIVATE_BLOCKED_MSG)
        elif _is_private_or_local_host(host):
            raise AdminValidationError(_RSS_PRIVATE_BLOCKED_MSG)

    query_part = f"?{parsed.query}" if parsed.query else ""
    return f"{scheme}://{parsed.netloc}{parsed.path}{query_part}"


def _mask_webhook_url(raw: str | None) -> str:
    """对可能包含路径 Token 或查询参数凭据的目标 URL 仅回显协议+主机+掩码摘要，绝不透出路径令牌与任何 query 参数。"""
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    try:
        parsed = urlsplit(cleaned)
        scheme = (parsed.scheme or "").lower()
        host = parsed.hostname or ""
        if scheme not in {"http", "https"} or not host:
            return "****"
        host_fmt = f"[{host}]" if ":" in host else host
        port_part = f":{parsed.port}" if parsed.port is not None else ""
        has_path_or_query = bool((parsed.path or "").strip("/") or parsed.query)
        suffix = "/****" if has_path_or_query else ""
        return f"{scheme}://{host_fmt}{port_part}{suffix}"
    except ValueError:
        return "****"


def _default_notify_settings() -> dict[str, Any]:
    return {
        "enabled": False,
        "channels": {
            "telegram": {
                "enabled": False,
                "bot_token": "",
                "chat_id": "",
                "api_base": DEFAULT_TELEGRAM_API_BASE,
            },
            "bark": {
                "enabled": False,
                "server_url": DEFAULT_BARK_SERVER_URL,
                "device_key": "",
                "group": "VPS Radar",
                "sound": "",
            },
            "feishu": {
                "enabled": False,
                "webhook_url": "",
                "secret": "",
            },
            "webhook": {
                "enabled": False,
                "url": "",
                "bearer_token": "",
            },
        },
        "rules": {
            "alert_types": list(VALID_NOTIFY_ALERT_TYPES),
            "min_severity": "info",
            "max_per_round": 10,
            "quiet_hours_enabled": False,
            "quiet_hours_start": "23:00",
            "quiet_hours_end": "08:00",
            "custom_subscriptions": [],
        },
    }


def _decrypt_notify_raw_dict(
    raw: dict[str, Any],
    *,
    channels_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    透明解密推送配置中所有敏感通道字段：
    - 读取路径（channels_override=None）：任何字段解密失败直接抛 CryptoDecryptionError；
    - 保存路径（传入 channels_override）：若某字段解密失败且管理员本次显式传入新值或 clear_*，
      允许按空原值覆盖恢复；否则抛 CryptoDecryptionError 阻止静默清空或误保留密文。
    """
    cloned = deepcopy(raw)
    channels = cloned.get("channels")
    if not isinstance(channels, dict):
        return cloned

    for ch_name, field_name, clear_flag in _NOTIFY_SECRET_FIELDS:
        ch_obj = channels.get(ch_name)
        if not isinstance(ch_obj, dict):
            continue
        raw_val = ch_obj.get(field_name)
        if not isinstance(raw_val, str) or not raw_val.strip():
            continue
        try:
            ch_obj[field_name] = decrypt_secret(raw_val.strip())
        except CryptoDecryptionError:
            if channels_override is not None:
                ch_in = channels_override.get(ch_name)
                if isinstance(ch_in, dict):
                    has_replacement = ch_in.get(field_name) is not None and str(ch_in.get(field_name)).strip() != ""
                    has_clear = bool(ch_in.get(clear_flag, False))
                    if has_replacement or has_clear:
                        ch_obj[field_name] = ""
                        continue
            raise
    return cloned


def _encrypt_notify_store_dict(data: dict[str, Any]) -> dict[str, Any]:
    """写库前对推送配置中所有敏感通道字段按需静态加密（无 APP_SECRET_KEY 时透明保持原值）。"""
    cloned = deepcopy(data)
    channels = cloned.get("channels")
    if not isinstance(channels, dict):
        return cloned
    for ch_name, field_name, _clear_flag in _NOTIFY_SECRET_FIELDS:
        ch_obj = channels.get(ch_name)
        if not isinstance(ch_obj, dict):
            continue
        val = str(ch_obj.get(field_name) or "").strip()
        ch_obj[field_name] = encrypt_secret(val) if val else ""
    return cloned


def _read_db_notify_setting(
    db_path: Path | None = None,
) -> tuple[str, dict[str, Any] | None, str | None]:
    """
    三态读取 app_settings["notify_settings"]：
    - ("ok", dict, updated_at)
    - ("not_found", None, None)
    - ("error", None, None)：数据库异常、JSON 损坏或静态加密凭据无法解密，安全降级关闭推送。
    """
    db_path = resolve_db_path(db_path)
    _, missing = _db_target_key_and_missing(db_path)
    if missing:
        return "not_found", None, None
    try:
        engine = get_engine(db_path=db_path)
        with engine.connect() as conn:
            row = conn.execute(
                select(app_settings.c.value_json, app_settings.c.updated_at).where(
                    app_settings.c.key == NOTIFY_SETTINGS_KEY
                )
            ).mappings().first()
        if not row:
            return "not_found", None, None
        parsed = json.loads(row["value_json"] or "{}")
        if not isinstance(parsed, dict):
            logger.warning("app_settings[%s] 内容非 JSON 对象，安全降级关闭推送", NOTIFY_SETTINGS_KEY)
            return "error", None, None
        try:
            decrypted = _decrypt_notify_raw_dict(parsed)
        except CryptoDecryptionError:
            logger.warning("app_settings[%s] 静态凭据解密失败，安全降级关闭推送", NOTIFY_SETTINGS_KEY)
            return "error", None, None
        return "ok", decrypted, str(row["updated_at"])
    except SQLAlchemyError as exc:
        if _is_missing_table_error(exc):
            return "not_found", None, None
        logger.warning("读取 app_settings[%s] 发生数据库异常，安全降级关闭推送: %s", NOTIFY_SETTINGS_KEY, exc)
        return "error", None, None
    except json.JSONDecodeError as exc:
        logger.warning("解析 app_settings[%s] JSON 失败，安全降级关闭推送: %s", NOTIFY_SETTINGS_KEY, exc)
        return "error", None, None


def _normalize_loaded_notify_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    cfg = _default_notify_settings()
    if not isinstance(raw, dict):
        return cfg

    cfg["enabled"] = bool(raw.get("enabled", False))
    raw_channels = raw.get("channels") if isinstance(raw.get("channels"), dict) else {}

    tg = raw_channels.get("telegram") if isinstance(raw_channels.get("telegram"), dict) else {}
    cfg["channels"]["telegram"] = {
        "enabled": bool(tg.get("enabled", False)),
        "bot_token": str(tg.get("bot_token") or "").strip(),
        "chat_id": str(tg.get("chat_id") or "").strip(),
        "api_base": str(tg.get("api_base") or DEFAULT_TELEGRAM_API_BASE).strip().rstrip("/") or DEFAULT_TELEGRAM_API_BASE,
    }

    bark = raw_channels.get("bark") if isinstance(raw_channels.get("bark"), dict) else {}
    cfg["channels"]["bark"] = {
        "enabled": bool(bark.get("enabled", False)),
        "server_url": str(bark.get("server_url") or DEFAULT_BARK_SERVER_URL).strip().rstrip("/") or DEFAULT_BARK_SERVER_URL,
        "device_key": str(bark.get("device_key") or "").strip(),
        "group": str(bark.get("group") or "").strip(),
        "sound": str(bark.get("sound") or "").strip(),
    }

    fs = raw_channels.get("feishu") if isinstance(raw_channels.get("feishu"), dict) else {}
    cfg["channels"]["feishu"] = {
        "enabled": bool(fs.get("enabled", False)),
        "webhook_url": str(fs.get("webhook_url") or "").strip(),
        "secret": str(fs.get("secret") or "").strip(),
    }

    wh = raw_channels.get("webhook") if isinstance(raw_channels.get("webhook"), dict) else {}
    cfg["channels"]["webhook"] = {
        "enabled": bool(wh.get("enabled", False)),
        "url": str(wh.get("url") or "").strip(),
        "bearer_token": str(wh.get("bearer_token") or "").strip(),
    }

    raw_rules = raw.get("rules") if isinstance(raw.get("rules"), dict) else {}
    raw_types = raw_rules.get("alert_types")
    if isinstance(raw_types, list):
        cleaned_types: list[str] = []
        for item in raw_types:
            t = _NOTIFY_ALERT_TYPE_ALIASES.get(str(item).strip(), str(item).strip())
            if t in VALID_NOTIFY_ALERT_TYPES and t not in cleaned_types:
                cleaned_types.append(t)
        cfg["rules"]["alert_types"] = cleaned_types

    sev = str(raw_rules.get("min_severity") or "info").strip().lower()
    if sev == "low":
        sev = "info"
    cfg["rules"]["min_severity"] = sev if sev in VALID_NOTIFY_MIN_SEVERITIES else "info"

    try:
        mpr = int(raw_rules.get("max_per_round", 10))
        cfg["rules"]["max_per_round"] = max(1, min(50, mpr))
    except (TypeError, ValueError):
        cfg["rules"]["max_per_round"] = 10

    cfg["rules"]["quiet_hours_enabled"] = bool(raw_rules.get("quiet_hours_enabled", False))
    qs = str(raw_rules.get("quiet_hours_start") or "23:00").strip()
    qe = str(raw_rules.get("quiet_hours_end") or "08:00").strip()
    cfg["rules"]["quiet_hours_start"] = qs if _QUIET_TIME_RE.fullmatch(qs) else "23:00"
    cfg["rules"]["quiet_hours_end"] = qe if _QUIET_TIME_RE.fullmatch(qe) else "08:00"

    subs_raw = raw_rules.get("custom_subscriptions")
    subs: list[dict[str, Any]] = []
    if isinstance(subs_raw, list):
        for s in subs_raw:
            if not isinstance(s, dict):
                continue
            sid = str(s.get("id") or "").strip()
            sname = str(s.get("name") or "").strip()
            sku_key = str(s.get("sku_key") or "").strip()
            direction = str(s.get("direction") or "sell").strip().lower()
            if not sid or not sname or not sku_key or direction not in VALID_SUB_DIRECTIONS:
                continue
            max_prem = s.get("max_net_premium_cny")
            min_disc = s.get("min_discount_below_median_cny")
            subs.append(
                {
                    "id": sid,
                    "name": sname,
                    "enabled": bool(s.get("enabled", True)),
                    "historical_low": s.get("historical_low") is True,
                    "region": str(s.get("region") or "").strip(),
                    "min_net_premium_cny": s.get("min_net_premium_cny"),
                    "min_residual_cny": s.get("min_residual_cny"),
                    "sku_key": sku_key,
                    "direction": direction,
                    "max_net_premium_cny": float(max_prem) if isinstance(max_prem, (int, float)) and not isinstance(max_prem, bool) else None,
                    "min_discount_below_median_cny": float(min_disc) if isinstance(min_disc, (int, float)) and not isinstance(min_disc, bool) else None,
                }
            )
    cfg["rules"]["custom_subscriptions"] = subs
    return cfg


def get_effective_notify_config(db_path: Path | None = None) -> dict[str, Any]:
    status, db_cfg, updated_at = _read_db_notify_setting(db_path=db_path)
    if status == "error":
        fallback = _default_notify_settings()
        fallback["source"] = "error"
        fallback["updated_at"] = None
        return fallback
    cfg = _normalize_loaded_notify_config(db_cfg)
    cfg["source"] = "db" if status == "ok" else "default"
    cfg["updated_at"] = updated_at
    return cfg


def get_public_notify_settings(db_path: Path | None = None) -> dict[str, Any]:
    """返回脱敏后的推送配置（绝不泄露明文密钥、bot_token、device_key、webhook_url token 或 bearer_token）。"""
    eff = get_effective_notify_config(db_path=db_path)
    tg = eff["channels"]["telegram"]
    bark = eff["channels"]["bark"]
    fs = eff["channels"]["feishu"]
    wh = eff["channels"]["webhook"]

    return {
        "enabled": bool(eff["enabled"]),
        "source": str(eff["source"]),
        "updated_at": eff["updated_at"],
        "notify_allow_private_urls": get_notify_allow_private_urls(),
        "channels": {
            "telegram": {
                "enabled": bool(tg["enabled"]),
                "api_base": _sanitize_public_base_url(tg["api_base"]) or DEFAULT_TELEGRAM_API_BASE,
                "chat_id": str(tg["chat_id"]),
                "has_bot_token": bool(tg["bot_token"]),
                "bot_token_masked": mask_api_key(tg["bot_token"]),
            },
            "bark": {
                "enabled": bool(bark["enabled"]),
                "server_url": _sanitize_public_base_url(bark["server_url"]) or DEFAULT_BARK_SERVER_URL,
                "group": str(bark["group"]),
                "sound": str(bark["sound"]),
                "has_device_key": bool(bark["device_key"]),
                "device_key_masked": mask_api_key(bark["device_key"]),
            },
            "feishu": {
                "enabled": bool(fs["enabled"]),
                "has_webhook_url": bool(fs["webhook_url"]),
                "webhook_url_masked": _mask_webhook_url(fs["webhook_url"]),
                "has_secret": bool(fs["secret"]),
                "secret_masked": mask_api_key(fs["secret"]),
            },
            "webhook": {
                "enabled": bool(wh["enabled"]),
                "has_url": bool(wh["url"]),
                "url_masked": _mask_webhook_url(wh["url"]),
                "has_bearer_token": bool(wh["bearer_token"]),
                "bearer_token_masked": mask_api_key(wh["bearer_token"]),
            },
        },
        "rules": deepcopy(eff["rules"]),
    }


def _resolve_secret_with_url_guard(
    *,
    raw_secret: Any,
    clear_secret: bool,
    existing_secret: str,
    next_url: str,
    prev_url: str,
    secret_field: str,
    url_changed_error: str,
) -> str:
    new_secret: str | None = None
    if raw_secret is not None:
        cleaned = _validate_text(raw_secret, secret_field, required=False, max_len=512)
        if cleaned:
            new_secret = cleaned

    if next_url and new_secret is None and not clear_secret and existing_secret:
        if _normalize_notify_target_url(next_url) != _normalize_notify_target_url(prev_url):
            raise AdminValidationError(url_changed_error)

    if clear_secret:
        return ""
    if new_secret is not None:
        return new_secret
    return existing_secret


def merge_notify_channel_config(
    channel: str,
    override: dict[str, Any] | None,
    existing: dict[str, Any],
    *,
    allow_private: bool,
) -> dict[str, Any]:
    """
    合并并校验单个推送通道配置（供保存配置与未保存草稿测试共用）：
    - 严格执行 URL 安全校验；
    - 遵循留空保留原值、显式 clear_* 清空；
    - 目标 URL 变更且未提供新密钥时拒绝沿用旧密钥（422 防凭据外泄）。
    """
    if channel not in VALID_NOTIFY_CHANNELS:
        raise AdminValidationError(f"不支持的推送通道: {channel}")
    body = override if isinstance(override, dict) else {}

    if channel == "telegram":
        enabled_raw = body.get("enabled", existing.get("enabled", False))
        if not isinstance(enabled_raw, bool):
            raise AdminValidationError("channels.telegram.enabled 必须是布尔值")
        raw_api_base = body.get("api_base")
        if raw_api_base is None or str(raw_api_base).strip() == "":
            api_base = str(existing.get("api_base") or DEFAULT_TELEGRAM_API_BASE).strip() or DEFAULT_TELEGRAM_API_BASE
        else:
            api_base = str(raw_api_base)
        api_base = validate_notify_url(
            api_base,
            allow_private=allow_private,
            allow_query=False,
            field_name="channels.telegram.api_base",
        ) or DEFAULT_TELEGRAM_API_BASE
        chat_id_raw = body.get("chat_id", existing.get("chat_id", ""))
        chat_id = _validate_text(chat_id_raw if chat_id_raw is not None else "", "channels.telegram.chat_id", required=False, max_len=128)
        clear_tok = bool(body.get("clear_bot_token", False))
        bot_token = _resolve_secret_with_url_guard(
            raw_secret=body.get("bot_token"),
            clear_secret=clear_tok,
            existing_secret=str(existing.get("bot_token") or ""),
            next_url=api_base,
            prev_url=str(existing.get("api_base") or DEFAULT_TELEGRAM_API_BASE),
            secret_field="channels.telegram.bot_token",
            url_changed_error="修改 Telegram API Base 地址时请重新提供 Bot Token 或先清空旧密钥",
        )
        return {
            "enabled": enabled_raw,
            "api_base": api_base,
            "chat_id": chat_id,
            "bot_token": bot_token,
        }

    if channel == "bark":
        enabled_raw = body.get("enabled", existing.get("enabled", False))
        if not isinstance(enabled_raw, bool):
            raise AdminValidationError("channels.bark.enabled 必须是布尔值")
        raw_server = body.get("server_url")
        if raw_server is None or str(raw_server).strip() == "":
            server_url = str(existing.get("server_url") or DEFAULT_BARK_SERVER_URL).strip() or DEFAULT_BARK_SERVER_URL
        else:
            server_url = str(raw_server)
        server_url = validate_notify_url(
            server_url,
            allow_private=allow_private,
            allow_query=False,
            field_name="channels.bark.server_url",
        ) or DEFAULT_BARK_SERVER_URL
        group_raw = body.get("group", existing.get("group", "VPS Radar"))
        group = _validate_text(group_raw if group_raw is not None else "", "channels.bark.group", required=False, max_len=64)
        sound_raw = body.get("sound", existing.get("sound", ""))
        sound = _validate_text(sound_raw if sound_raw is not None else "", "channels.bark.sound", required=False, max_len=64)
        clear_key = bool(body.get("clear_device_key", False))
        device_key = _resolve_secret_with_url_guard(
            raw_secret=body.get("device_key"),
            clear_secret=clear_key,
            existing_secret=str(existing.get("device_key") or ""),
            next_url=server_url,
            prev_url=str(existing.get("server_url") or DEFAULT_BARK_SERVER_URL),
            secret_field="channels.bark.device_key",
            url_changed_error="修改 Bark Server URL 时请重新提供 Device Key 或先清空旧密钥",
        )
        return {
            "enabled": enabled_raw,
            "server_url": server_url,
            "device_key": device_key,
            "group": group,
            "sound": sound,
        }

    if channel == "feishu":
        enabled_raw = body.get("enabled", existing.get("enabled", False))
        if not isinstance(enabled_raw, bool):
            raise AdminValidationError("channels.feishu.enabled 必须是布尔值")
        clear_url = bool(body.get("clear_webhook_url", False))
        raw_url = body.get("webhook_url")
        if clear_url:
            webhook_url = ""
        elif raw_url is not None and str(raw_url).strip() != "":
            webhook_url = validate_notify_url(
                raw_url,
                allow_private=allow_private,
                allow_query=True,
                field_name="channels.feishu.webhook_url",
            )
        else:
            existing_url = str(existing.get("webhook_url") or "").strip()
            webhook_url = (
                validate_notify_url(
                    existing_url,
                    allow_private=allow_private,
                    allow_query=True,
                    field_name="channels.feishu.webhook_url",
                )
                if existing_url
                else ""
            )

        clear_sec = bool(body.get("clear_secret", False))
        secret = _resolve_secret_with_url_guard(
            raw_secret=body.get("secret"),
            clear_secret=clear_sec,
            existing_secret=str(existing.get("secret") or ""),
            next_url=webhook_url,
            prev_url=str(existing.get("webhook_url") or ""),
            secret_field="channels.feishu.secret",
            url_changed_error="修改飞书 Webhook URL 时请重新提供签名密钥或先清空旧密钥",
        )
        return {
            "enabled": enabled_raw,
            "webhook_url": webhook_url,
            "secret": secret,
        }

    # webhook
    enabled_raw = body.get("enabled", existing.get("enabled", False))
    if not isinstance(enabled_raw, bool):
        raise AdminValidationError("channels.webhook.enabled 必须是布尔值")
    clear_url = bool(body.get("clear_url", False))
    raw_wh_url = body.get("url")
    if clear_url:
        url = ""
    elif raw_wh_url is not None and str(raw_wh_url).strip() != "":
        url = validate_notify_url(
            raw_wh_url,
            allow_private=allow_private,
            allow_query=True,
            field_name="channels.webhook.url",
        )
    else:
        existing_url = str(existing.get("url") or "").strip()
        url = (
            validate_notify_url(
                existing_url,
                allow_private=allow_private,
                allow_query=True,
                field_name="channels.webhook.url",
            )
            if existing_url
            else ""
        )
    clear_tok = bool(body.get("clear_bearer_token", False))
    bearer_token = _resolve_secret_with_url_guard(
        raw_secret=body.get("bearer_token"),
        clear_secret=clear_tok,
        existing_secret=str(existing.get("bearer_token") or ""),
        next_url=url,
        prev_url=str(existing.get("url") or ""),
        secret_field="channels.webhook.bearer_token",
        url_changed_error="修改 Webhook URL 时请重新提供 Bearer Token 或先清空旧密钥",
    )
    return {
        "enabled": enabled_raw,
        "url": url,
        "bearer_token": bearer_token,
    }


def _validate_notify_rules(raw: Any, existing: dict[str, Any]) -> dict[str, Any]:
    if raw is None:
        return deepcopy(existing)
    if not isinstance(raw, dict):
        raise AdminValidationError("rules 必须是对象")

    alert_types_raw = raw.get("alert_types", existing.get("alert_types", list(VALID_NOTIFY_ALERT_TYPES)))
    if not isinstance(alert_types_raw, list):
        raise AdminValidationError("rules.alert_types 必须是字符串数组")
    alert_types: list[str] = []
    for idx, item in enumerate(alert_types_raw):
        t = _validate_text(item, f"rules.alert_types[{idx}]", required=True, max_len=32)
        t = _NOTIFY_ALERT_TYPE_ALIASES.get(t, t)
        if t not in VALID_NOTIFY_ALERT_TYPES:
            raise AdminValidationError(f"rules.alert_types[{idx}] 不支持的预警类型: {t}")
        if t not in alert_types:
            alert_types.append(t)

    min_sev_raw = raw.get("min_severity", existing.get("min_severity", "info"))
    min_sev = _validate_text(min_sev_raw, "rules.min_severity", required=True, max_len=16).lower()
    if min_sev == "low":
        min_sev = "info"
    if min_sev not in VALID_NOTIFY_MIN_SEVERITIES:
        raise AdminValidationError("rules.min_severity 仅支持 info / medium / high")

    mpr_raw = raw.get("max_per_round", existing.get("max_per_round", 10))
    if isinstance(mpr_raw, bool) or not isinstance(mpr_raw, int) or not (1 <= mpr_raw <= 50):
        raise AdminValidationError("rules.max_per_round 必须是 1~50 之间的整数")

    qh_enabled = raw.get("quiet_hours_enabled", existing.get("quiet_hours_enabled", False))
    if not isinstance(qh_enabled, bool):
        raise AdminValidationError("rules.quiet_hours_enabled 必须是布尔值")

    qh_start = _validate_text(
        raw.get("quiet_hours_start", existing.get("quiet_hours_start", "23:00")),
        "rules.quiet_hours_start",
        required=True,
        max_len=5,
    )
    qh_end = _validate_text(
        raw.get("quiet_hours_end", existing.get("quiet_hours_end", "08:00")),
        "rules.quiet_hours_end",
        required=True,
        max_len=5,
    )
    if not _QUIET_TIME_RE.fullmatch(qh_start) or not _QUIET_TIME_RE.fullmatch(qh_end):
        raise AdminValidationError("静默时段起止时间必须为 HH:MM 格式（00:00~23:59）")

    subs_raw = raw.get("custom_subscriptions", existing.get("custom_subscriptions", []))
    if not isinstance(subs_raw, list):
        raise AdminValidationError("rules.custom_subscriptions 必须是数组")
    if len(subs_raw) > 50:
        raise AdminValidationError("rules.custom_subscriptions 最多允许 50 条规则")

    validated_subs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, s in enumerate(subs_raw):
        if not isinstance(s, dict):
            raise AdminValidationError(f"rules.custom_subscriptions[{idx}] 必须是对象")
        raw_id = s.get("id")
        if raw_id is None or str(raw_id).strip() == "":
            sid = f"sub_{secrets.token_hex(4)}"
        else:
            sid = _validate_text(raw_id, f"rules.custom_subscriptions[{idx}].id", required=True, max_len=64)
            if not _SUB_ID_RE.fullmatch(sid):
                raise AdminValidationError(f"rules.custom_subscriptions[{idx}].id 仅允许字母、数字、-、_")
        if sid in seen_ids:
            raise AdminValidationError(f"自定义订阅规则存在重复 id: {sid}")
        seen_ids.add(sid)

        name = _validate_text(s.get("name"), f"rules.custom_subscriptions[{idx}].name", required=True, max_len=80)
        sub_enabled = s.get("enabled", True)
        if not isinstance(sub_enabled, bool):
            raise AdminValidationError(f"rules.custom_subscriptions[{idx}].enabled 必须是布尔值")

        sku_key = _validate_text(s.get("sku_key"), f"rules.custom_subscriptions[{idx}].sku_key", required=True, max_len=100)
        if sku_key not in {"*", "watched"} and not SKU_KEY_RE.fullmatch(sku_key):
            raise AdminValidationError(
                f"rules.custom_subscriptions[{idx}].sku_key 仅支持 '*', 'watched' 或合法 '<vendor>:<model>'"
            )

        direction = _validate_text(
            s.get("direction", "sell"),
            f"rules.custom_subscriptions[{idx}].direction",
            required=True,
            max_len=16,
        ).lower()
        if direction not in VALID_SUB_DIRECTIONS:
            raise AdminValidationError(f"rules.custom_subscriptions[{idx}].direction 仅支持 sell / buy / any")

        max_prem_raw = s.get("max_net_premium_cny")
        max_prem: float | None = None
        if max_prem_raw is not None and max_prem_raw != "":
            if isinstance(max_prem_raw, bool) or not isinstance(max_prem_raw, (int, float)):
                raise AdminValidationError(f"rules.custom_subscriptions[{idx}].max_net_premium_cny 必须是数字")
            v = float(max_prem_raw)
            if not math.isfinite(v) or v < -100000 or v > 100000:
                raise AdminValidationError(f"rules.custom_subscriptions[{idx}].max_net_premium_cny 超出合法范围")
            max_prem = round(v, 2)

        min_disc_raw = s.get("min_discount_below_median_cny")
        min_disc: float | None = None
        if min_disc_raw is not None and min_disc_raw != "":
            if isinstance(min_disc_raw, bool) or not isinstance(min_disc_raw, (int, float)):
                raise AdminValidationError(
                    f"rules.custom_subscriptions[{idx}].min_discount_below_median_cny 必须是数字"
                )
            v = float(min_disc_raw)
            if not math.isfinite(v) or v < 0 or v > 100000:
                raise AdminValidationError(
                    f"rules.custom_subscriptions[{idx}].min_discount_below_median_cny 必须在 [0, 100000] 范围内"
                )
            min_disc = round(v, 2)

        # 旧规则没有这些字段时仍然不限；金额区间包含两个端点。
        extra = {}
        for field, lower in (("min_net_premium_cny", -100000), ("min_residual_cny", 0)):
            value = s.get(field)
            if value is not None and (type(value) not in (int, float) or not lower <= value <= 100000):
                raise AdminValidationError(f"订阅条件 {field} 必须为 {lower} 至 100000 的金额")
            extra[field] = round(value, 2) if value is not None else None
        if max_prem is not None and extra["min_net_premium_cny"] is not None and extra["min_net_premium_cny"] > max_prem:
            raise AdminValidationError("净溢价下限不能高于上限")
        region = s.get("region", "")
        if not isinstance(region, str) or len(region.strip()) > 32:
            raise AdminValidationError("地区应为不超过 32 字的文本")
        historical_low = s.get("historical_low", False)
        if not isinstance(historical_low, bool) or (historical_low and direction != "sell"):
            raise AdminValidationError("历史低价仅支持卖单，开关必须为布尔值")
        validated_subs.append(
            {
                "id": sid,
                "name": name,
                "enabled": sub_enabled,
                "historical_low": historical_low,
                **extra, "region": region.strip(),
                "sku_key": sku_key,
                "direction": direction,
                "max_net_premium_cny": max_prem,
                "min_discount_below_median_cny": min_disc,
            }
        )

    return {
        "alert_types": alert_types,
        "min_severity": min_sev,
        "max_per_round": mpr_raw,
        "quiet_hours_enabled": qh_enabled,
        "quiet_hours_start": qh_start,
        "quiet_hours_end": qh_end,
        "custom_subscriptions": validated_subs,
    }


def save_notify_settings(payload: dict[str, Any], db_path: Path | None = None, *, price_target: dict | None = None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise AdminValidationError("推送配置请求体必须是 JSON 对象")

    enabled = payload.get("enabled", False)
    if not isinstance(enabled, bool):
        raise AdminValidationError("enabled 必须是布尔值")

    channels_raw = payload.get("channels")
    if channels_raw is not None and not isinstance(channels_raw, dict):
        raise AdminValidationError("channels 必须是对象")
    channels_in = channels_raw if isinstance(channels_raw, dict) else {}

    allow_private = get_notify_allow_private_urls()

    try:
        with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_ADMIN) as conn:
            row = conn.execute(
                select(app_settings.c.value_json, app_settings.c.updated_at).where(
                    app_settings.c.key == NOTIFY_SETTINGS_KEY
                )
            ).mappings().first()
            existing_raw: dict[str, Any] | None = None
            prev_updated_at: str | None = None
            if row:
                prev_updated_at = str(row["updated_at"])
                try:
                    loaded = json.loads(row["value_json"] or "{}")
                    if isinstance(loaded, dict):
                        existing_raw = loaded
                except json.JSONDecodeError:
                    existing_raw = None

            if existing_raw is not None:
                try:
                    existing_raw = _decrypt_notify_raw_dict(existing_raw, channels_override=channels_in)
                except CryptoDecryptionError:
                    raise AdminStorageError(
                        "现有加密推送凭据无法解密，请检查 APP_SECRET_KEY 或重新填写/清空该凭据"
                    ) from None

            existing_cfg = _normalize_loaded_notify_config(existing_raw)

            merged_channels: dict[str, dict[str, Any]] = {}
            for ch_name in VALID_NOTIFY_CHANNELS:
                ch_override = channels_in.get(ch_name)
                if ch_override is not None and not isinstance(ch_override, dict):
                    raise AdminValidationError(f"channels.{ch_name} 必须是对象")
                merged_channels[ch_name] = merge_notify_channel_config(
                    ch_name,
                    ch_override,
                    existing_cfg["channels"][ch_name],
                    allow_private=allow_private,
                )

            for ch_name, field_name, _clear_flag in _NOTIFY_SECRET_FIELDS:
                sec_val = str(merged_channels[ch_name].get(field_name) or "").strip()
                if is_forbidden_plaintext_secret(sec_val):
                    raise AdminValidationError(
                        f"未启用静态加密时，凭据不能以系统保留前缀 {ENCRYPTED_PREFIX} 开头"
                    )

            raw_rules = payload.get("rules")
            if price_target is not None:
                # 快捷订阅在锁内只更新本机型的专属规则，保留其他管理员规则、渠道与开关。
                enabled = existing_cfg["enabled"]
                if not enabled or not any(ch.get("enabled") for ch in merged_channels.values()):
                    raise AdminValidationError("请先在管理后台启用推送和至少一个通知渠道")
                key = price_target["sku_key"]
                if key in ("*", "watched", "unknown") or key.endswith(":general"):
                    raise AdminValidationError("请选择具体机型")
                import hashlib
                sid = "target_" + hashlib.blake2s(key.encode(), digest_size=12).hexdigest()
                subs = [s for s in existing_cfg["rules"]["custom_subscriptions"] if s["id"] != sid]
                subs.append({"id": sid, "name": ("到价 · " + key)[:80], "enabled": True, "sku_key": key,
                             "direction": "sell", "max_net_premium_cny": price_target["ceiling"]})
                raw_rules = {"custom_subscriptions": subs}
            merged_rules = _validate_notify_rules(raw_rules, existing_cfg["rules"])

            to_store = _encrypt_notify_store_dict(
                {
                    "enabled": enabled,
                    "channels": merged_channels,
                    "rules": merged_rules,
                }
            )
            now_iso = _next_monotonic_iso(prev_updated_at)
            stmt = dialect_insert(conn, app_settings).values(
                key=NOTIFY_SETTINGS_KEY,
                value_json=json.dumps(to_store, ensure_ascii=False),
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
    except (AdminValidationError, AdminStorageError):
        raise
    except SQLAlchemyError as exc:
        logger.warning("保存推送配置写入数据库失败: %s", type(exc).__name__)
        raise AdminStorageError("保存推送配置失败，请检查数据库连接后重试") from None
    except Exception as exc:
        logger.warning("保存推送配置发生存储异常: %s", type(exc).__name__)
        raise AdminStorageError("保存推送配置失败，请检查数据库连接后重试") from None

    public_cfg = get_public_notify_settings(db_path=db_path)
    if public_cfg.get("source") == "error":
        raise AdminStorageError("推送配置已写入但读取校验失败，请检查数据库连接后重试")
    return public_cfg


# ==================== C-2：动态汇率与非 VPS 过滤词热维护 ====================


def _has_env_fx_override() -> bool:
    for currency in EDITABLE_FX_CURRENCIES:
        raw = os.getenv(f"FX_{currency}_CNY")
        if raw:
            try:
                parsed = float(raw)
            except (ValueError, OverflowError):
                continue
            if math.isfinite(parsed) and 0.001 <= parsed <= 100.0:
                return True
    return False


def _parse_fx_rates_json(raw_json: str | None) -> tuple[str, dict[str, float] | None]:
    """解析 app_settings['fx_rates'] JSON，返回 ('ok'|'not_found'|'error', rates|None)。"""
    if raw_json is None:
        return "not_found", None
    try:
        parsed = json.loads(str(raw_json))
    except (ValueError, TypeError, json.JSONDecodeError):
        logger.warning("解析 app_settings[%s] JSON 失败，安全回退默认汇率", FX_SETTINGS_KEY)
        return "error", None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("rates"), dict):
        logger.warning("app_settings[%s] 结构无效，安全回退默认汇率", FX_SETTINGS_KEY)
        return "error", None

    raw_rates = parsed["rates"]
    result: dict[str, float] = {"CNY": 1.0}
    for cur in EDITABLE_FX_CURRENCIES:
        val = raw_rates.get(cur)
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            logger.warning("app_settings[%s] 币种 %s 数值非法，安全回退默认汇率", FX_SETTINGS_KEY, cur)
            return "error", None
        try:
            fval = float(val)
        except (TypeError, ValueError, OverflowError):
            logger.warning("app_settings[%s] 币种 %s 数值溢出，安全回退默认汇率", FX_SETTINGS_KEY, cur)
            return "error", None
        if not math.isfinite(fval) or fval < 0.001 or fval > 100.0:
            logger.warning("app_settings[%s] 币种 %s 超出合法范围，安全回退默认汇率", FX_SETTINGS_KEY, cur)
            return "error", None
        result[cur] = round(fval, 4)
    return "ok", result


def validate_fx_rates_payload(payload: Any) -> dict[str, float]:
    """校验管理员提交的汇率配置：仅允许 USD/CAD/EUR/HKD/JPY，数值须在 [0.001, 100.0] 且非 bool/NaN/Inf/溢出整数。"""
    if not isinstance(payload, dict):
        raise AdminValidationError("汇率配置请求体必须是对象")
    rates_raw = payload.get("rates") if "rates" in payload else payload
    if not isinstance(rates_raw, dict):
        raise AdminValidationError("rates 必须是币种汇率对象")

    allowed_keys = set(EDITABLE_FX_CURRENCIES) | {"CNY"}
    normalized_in: dict[str, Any] = {}
    for k, v in rates_raw.items():
        if not isinstance(k, str):
            raise AdminValidationError("汇率币种键必须是字符串")
        cur = k.strip().upper()
        if cur not in allowed_keys:
            raise AdminValidationError(f"不支持的币种: {cur}（仅允许 USD / CAD / EUR / HKD / JPY）")
        normalized_in[cur] = v

    if "CNY" in normalized_in:
        cny_val = normalized_in["CNY"]
        if isinstance(cny_val, bool) or not isinstance(cny_val, (int, float)):
            raise AdminValidationError("CNY 基准汇率固定为 1.0，不可修改")
        try:
            cny_f = float(cny_val)
        except (TypeError, ValueError, OverflowError) as exc:
            raise AdminValidationError("CNY 基准汇率固定为 1.0，不可修改") from exc
        if not math.isfinite(cny_f) or abs(cny_f - 1.0) > 1e-6:
            raise AdminValidationError("CNY 基准汇率固定为 1.0，不可修改")

    validated: dict[str, float] = {}
    for cur in EDITABLE_FX_CURRENCIES:
        if cur not in normalized_in:
            raise AdminValidationError(f"缺少必填币种汇率: {cur}")
        raw_v = normalized_in[cur]
        if isinstance(raw_v, bool) or not isinstance(raw_v, (int, float)):
            raise AdminValidationError(f"{cur} 汇率必须是有限实数")
        try:
            fval = float(raw_v)
        except (TypeError, ValueError, OverflowError) as exc:
            raise AdminValidationError(f"{cur} 汇率超出可表示实数范围") from exc
        if not math.isfinite(fval):
            raise AdminValidationError(f"{cur} 汇率必须是有限实数")
        if fval < 0.001 or fval > 100.0:
            raise AdminValidationError(f"{cur} 汇率必须在 0.001 ~ 100.0 之间")
        validated[cur] = round(fval, 4)

    return validated


def _read_db_fx_setting(
    db_path: Path | None = None,
) -> tuple[str, dict[str, float] | None, str | None]:
    resolved = resolve_db_path(db_path)
    _, missing = _db_target_key_and_missing(resolved)
    if missing:
        return "not_found", None, None
    try:
        engine = get_engine(db_path=resolved)
        with engine.connect() as conn:
            row = conn.execute(
                select(app_settings.c.value_json, app_settings.c.updated_at).where(
                    app_settings.c.key == FX_SETTINGS_KEY
                )
            ).mappings().first()
        if not row:
            return "not_found", None, None
        status, parsed = _parse_fx_rates_json(row["value_json"])
        if status != "ok" or parsed is None:
            return "error", None, None
        return "ok", parsed, str(row["updated_at"])
    except SQLAlchemyError as exc:
        if _is_missing_table_error(exc):
            return "not_found", None, None
        logger.warning("读取 app_settings[%s] 发生数据库异常，安全回退默认汇率: %s", FX_SETTINGS_KEY, type(exc).__name__)
        return "error", None, None


def get_fx_settings_detail(db_path: Path | None = None) -> dict[str, Any]:
    """返回完整汇率配置、默认值与生效来源（'db' | 'env' | 'default' | 'error'）。"""
    status, db_rates, updated_at = _read_db_fx_setting(db_path=db_path)
    fallback_rates = get_fx_rates()
    defaults = dict(DEFAULT_FX_RATES)

    if status == "ok" and db_rates is not None:
        return {
            "rates": dict(db_rates),
            "defaults": defaults,
            "source": "db",
            "updated_at": updated_at,
        }
    if status == "error":
        return {
            "rates": fallback_rates,
            "defaults": defaults,
            "source": "error",
            "updated_at": None,
        }
    return {
        "rates": fallback_rates,
        "defaults": defaults,
        "source": "env" if _has_env_fx_override() else "default",
        "updated_at": None,
    }


def get_effective_fx_rates(db_path: Path | None = None) -> dict[str, float]:
    """
    高频读取当前生效汇率（受 vendor_catalog_revision 保护的进程内缓存）：
    - 未创建本地 SQLite 文件时零 IO，直接返回 config.get_fx_rates()；
    - DB 保存/重置动态汇率会递增 vendor_catalog_revision，API 与独立 Worker 自动热刷新。
    """
    resolved = resolve_db_path(db_path)
    db_key, missing = _db_target_key_and_missing(resolved)
    if missing:
        return get_fx_rates()

    with _FX_CACHE_LOCK:
        cached = _FX_CACHE.get(db_key)

    try:
        engine = get_engine(db_path=resolved)
        with engine.connect() as conn:
            if cached is not None and cached[0] > 0:
                cur_rev = get_vendor_catalog_revision_from_conn(conn)
                if cur_rev == cached[0]:
                    if cached[1] == "db" and cached[2] is not None:
                        return dict(cached[2])
                    return get_fx_rates()

            rows = conn.execute(
                select(app_settings.c.key, app_settings.c.value_json).where(
                    app_settings.c.key.in_([VENDOR_REVISION_KEY, FX_SETTINGS_KEY])
                )
            ).mappings().all()

        kv = {str(r["key"]): r["value_json"] for r in rows}
        revision = 0
        if VENDOR_REVISION_KEY in kv and kv[VENDOR_REVISION_KEY] is not None:
            try:
                revision = int(json.loads(str(kv[VENDOR_REVISION_KEY])))
            except (ValueError, TypeError, json.JSONDecodeError):
                revision = 0

        if FX_SETTINGS_KEY not in kv or kv[FX_SETTINGS_KEY] is None:
            if revision > 0:
                with _FX_CACHE_LOCK:
                    _FX_CACHE[db_key] = (revision, "fallback", None)
            return get_fx_rates()

        status, parsed = _parse_fx_rates_json(kv[FX_SETTINGS_KEY])
        if status == "ok" and parsed is not None:
            if revision > 0:
                with _FX_CACHE_LOCK:
                    _FX_CACHE[db_key] = (revision, "db", dict(parsed))
            return dict(parsed)
        return get_fx_rates()
    except SQLAlchemyError as exc:
        if not _is_missing_table_error(exc):
            logger.warning("读取生效汇率发生数据库异常，安全回退默认汇率: %s", type(exc).__name__)
        return get_fx_rates()


def save_fx_settings(payload: dict[str, Any], db_path: Path | None = None) -> dict[str, Any]:
    validated_rates = validate_fx_rates_payload(payload)
    resolved = resolve_db_path(db_path)

    try:
        with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
            row = conn.execute(
                select(app_settings.c.updated_at).where(app_settings.c.key == FX_SETTINGS_KEY)
            ).first()
            prev_updated_at = str(row[0]) if row and row[0] is not None else None
            now_iso = _next_monotonic_iso(prev_updated_at)

            to_store = {"rates": validated_rates}
            stmt = dialect_insert(conn, app_settings).values(
                key=FX_SETTINGS_KEY,
                value_json=json.dumps(to_store, ensure_ascii=False),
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
            _bump_catalog_revision(conn, now_iso)
    except AdminValidationError:
        raise
    except SQLAlchemyError as exc:
        logger.warning("保存动态汇率写入数据库失败: %s", type(exc).__name__)
        raise AdminStorageError("保存汇率配置失败，请检查数据库连接后重试") from None
    except Exception as exc:
        logger.warning("保存动态汇率发生存储异常: %s", type(exc).__name__)
        raise AdminStorageError("保存汇率配置失败，请检查数据库连接后重试") from None

    invalidate_fx_rates_cache()
    invalidate_vendor_catalog_cache()
    api_cache.clear()
    try:
        detail = get_fx_settings_detail(db_path=resolved)
    except Exception as exc:
        logger.warning("保存动态汇率后读回校验异常: %s", type(exc).__name__)
        return {
            "rates": get_fx_rates(),
            "defaults": dict(DEFAULT_FX_RATES),
            "source": "error",
            "updated_at": None,
            "write_committed": True,
        }
    if detail.get("source") == "error":
        return {**detail, "write_committed": True}
    return {**detail, "write_committed": True}



def reset_fx_settings(db_path: Path | None = None) -> dict[str, Any]:
    resolved = resolve_db_path(db_path)
    try:
        with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
            conn.execute(delete(app_settings).where(app_settings.c.key == FX_SETTINGS_KEY))
            _bump_catalog_revision(conn, _now_iso())
    except SQLAlchemyError as exc:
        logger.warning("重置动态汇率写入数据库失败: %s", type(exc).__name__)
        raise AdminStorageError("重置汇率配置失败，请检查数据库连接后重试") from None
    except Exception as exc:
        logger.warning("重置动态汇率发生存储异常: %s", type(exc).__name__)
        raise AdminStorageError("重置汇率配置失败，请检查数据库连接后重试") from None

    invalidate_fx_rates_cache()
    invalidate_vendor_catalog_cache()
    api_cache.clear()
    try:
        detail = get_fx_settings_detail(db_path=resolved)
    except Exception as exc:
        logger.warning("重置动态汇率后读回校验异常: %s", type(exc).__name__)
        return {
            "rates": get_fx_rates(),
            "defaults": dict(DEFAULT_FX_RATES),
            "source": "error",
            "updated_at": None,
            "write_committed": True,
        }
    if detail.get("source") == "error":
        return {**detail, "write_committed": True}
    return {**detail, "write_committed": True}



def _default_non_vps_keywords() -> list[str]:
    raw = _load_default_vendors_raw()
    seen: set[str] = set()
    res: list[str] = []
    for item in raw.get("non_vps_keywords", []):
        if not isinstance(item, str):
            continue
        norm = item.strip().lower()
        if norm and norm not in seen:
            seen.add(norm)
            res.append(norm)
    return res


def validate_non_vps_keywords(payload: Any) -> list[str]:
    """校验非 VPS 过滤词数组：上限 300 条、去空白后长度 1..64、禁控制字符/NUL、统一小写去重保序（允许 []）。"""
    raw_list = payload.get("keywords") if isinstance(payload, dict) else payload
    if not isinstance(raw_list, list):
        raise AdminValidationError("keywords 必须是字符串数组")
    if len(raw_list) > MAX_NON_VPS_KEYWORDS:
        raise AdminValidationError(f"keywords 最多允许配置 {MAX_NON_VPS_KEYWORDS} 条过滤词")

    cleaned: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw_list):
        text_val = _validate_text(
            item,
            f"keywords[{idx}]",
            required=True,
            max_len=MAX_NON_VPS_KEYWORD_LEN,
            forbid_control=True,
        )
        norm = text_val.lower()
        if norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
    return cleaned


def _read_db_non_vps_keywords(
    db_path: Path | None = None,
) -> tuple[str, list[str] | None, str | None]:
    resolved = resolve_db_path(db_path)
    _, missing = _db_target_key_and_missing(resolved)
    if missing:
        return "not_found", None, None
    try:
        engine = get_engine(db_path=resolved)
        with engine.connect() as conn:
            row = conn.execute(
                select(app_settings.c.value_json, app_settings.c.updated_at).where(
                    app_settings.c.key == NON_VPS_KEYWORDS_KEY
                )
            ).mappings().first()
        if not row:
            return "not_found", None, None
        status, parsed = _parse_non_vps_keywords_json(row["value_json"])
        if status != "ok" or parsed is None:
            return "error", None, None
        return "ok", parsed, str(row["updated_at"])
    except SQLAlchemyError as exc:
        if _is_missing_table_error(exc):
            return "not_found", None, None
        logger.warning(
            "读取 app_settings[%s] 发生数据库异常，安全回退默认过滤词: %s",
            NON_VPS_KEYWORDS_KEY,
            type(exc).__name__,
        )
        return "error", None, None


def get_non_vps_keywords_detail(db_path: Path | None = None) -> dict[str, Any]:
    """返回完整非 VPS 过滤词列表、默认值与来源（'db' | 'default' | 'error'）。"""
    status, db_keywords, updated_at = _read_db_non_vps_keywords(db_path=db_path)
    defaults = _default_non_vps_keywords()

    if status == "ok" and db_keywords is not None:
        return {
            "keywords": list(db_keywords),
            "defaults": defaults,
            "source": "db",
            "updated_at": updated_at,
        }
    if status == "error":
        return {
            "keywords": defaults,
            "defaults": defaults,
            "source": "error",
            "updated_at": None,
        }
    return {
        "keywords": defaults,
        "defaults": defaults,
        "source": "default",
        "updated_at": None,
    }


def save_non_vps_keywords(payload: Any, db_path: Path | None = None) -> dict[str, Any]:
    validated = validate_non_vps_keywords(payload)
    resolved = resolve_db_path(db_path)

    try:
        with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
            row = conn.execute(
                select(app_settings.c.updated_at).where(app_settings.c.key == NON_VPS_KEYWORDS_KEY)
            ).first()
            prev_updated_at = str(row[0]) if row and row[0] is not None else None
            now_iso = _next_monotonic_iso(prev_updated_at)

            to_store = {"keywords": validated}
            stmt = dialect_insert(conn, app_settings).values(
                key=NON_VPS_KEYWORDS_KEY,
                value_json=json.dumps(to_store, ensure_ascii=False),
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
            _bump_catalog_revision(conn, now_iso)
    except AdminValidationError:
        raise
    except SQLAlchemyError as exc:
        logger.warning("保存非 VPS 过滤词写入数据库失败: %s", type(exc).__name__)
        raise AdminStorageError("保存非 VPS 过滤词失败，请检查数据库连接后重试") from None
    except Exception as exc:
        logger.warning("保存非 VPS 过滤词发生存储异常: %s", type(exc).__name__)
        raise AdminStorageError("保存非 VPS 过滤词失败，请检查数据库连接后重试") from None

    invalidate_vendor_catalog_cache()
    api_cache.clear()
    try:
        detail = get_non_vps_keywords_detail(db_path=resolved)
    except Exception as exc:
        logger.warning("保存非 VPS 过滤词后读回校验异常: %s", type(exc).__name__)
        defaults = _default_non_vps_keywords()
        return {
            "keywords": defaults,
            "defaults": defaults,
            "source": "error",
            "updated_at": None,
            "write_committed": True,
        }
    if detail.get("source") == "error":
        return {**detail, "write_committed": True}
    return {**detail, "write_committed": True}



def reset_non_vps_keywords(db_path: Path | None = None) -> dict[str, Any]:
    resolved = resolve_db_path(db_path)
    try:
        with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
            conn.execute(delete(app_settings).where(app_settings.c.key == NON_VPS_KEYWORDS_KEY))
            _bump_catalog_revision(conn, _now_iso())
    except SQLAlchemyError as exc:
        logger.warning("重置非 VPS 过滤词写入数据库失败: %s", type(exc).__name__)
        raise AdminStorageError("重置非 VPS 过滤词失败，请检查数据库连接后重试") from None
    except Exception as exc:
        logger.warning("重置非 VPS 过滤词发生存储异常: %s", type(exc).__name__)
        raise AdminStorageError("重置非 VPS 过滤词失败，请检查数据库连接后重试") from None

    invalidate_vendor_catalog_cache()
    api_cache.clear()
    try:
        detail = get_non_vps_keywords_detail(db_path=resolved)
    except Exception as exc:
        logger.warning("重置非 VPS 过滤词后读回校验异常: %s", type(exc).__name__)
        defaults = _default_non_vps_keywords()
        return {
            "keywords": defaults,
            "defaults": defaults,
            "source": "error",
            "updated_at": None,
            "write_committed": True,
        }
    if detail.get("source") == "error":
        return {**detail, "write_committed": True}
    return {**detail, "write_committed": True}


# ==================== D-2：行情简报定时配置（三态降级） ====================


def _default_digest_settings() -> dict[str, Any]:
    return {
        "auto_daily_enabled": False,
        "daily_hour": 21,
        "auto_weekly_enabled": False,
        "weekly_weekday": 6,  # 0=周一 .. 6=周日
        "weekly_hour": 21,
        "auto_use_ai": True,
        "auto_push": False,
    }


def _normalize_digest_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    cfg = _default_digest_settings()
    if not isinstance(raw, dict):
        return cfg

    cfg["auto_daily_enabled"] = bool(raw.get("auto_daily_enabled", False))
    cfg["auto_weekly_enabled"] = bool(raw.get("auto_weekly_enabled", False))
    cfg["auto_use_ai"] = bool(raw.get("auto_use_ai", True))
    cfg["auto_push"] = bool(raw.get("auto_push", False))

    dh = raw.get("daily_hour", 21)
    if isinstance(dh, int) and not isinstance(dh, bool) and 0 <= dh <= 23:
        cfg["daily_hour"] = dh
    ww = raw.get("weekly_weekday", 6)
    if isinstance(ww, int) and not isinstance(ww, bool) and 0 <= ww <= 6:
        cfg["weekly_weekday"] = ww
    wh = raw.get("weekly_hour", 21)
    if isinstance(wh, int) and not isinstance(wh, bool) and 0 <= wh <= 23:
        cfg["weekly_hour"] = wh
    return cfg


def _read_db_digest_setting(
    db_path: Path | None = None,
) -> tuple[str, dict[str, Any] | None, str | None]:
    resolved = resolve_db_path(db_path)
    _, missing = _db_target_key_and_missing(resolved)
    if missing:
        return "not_found", None, None
    try:
        engine = get_engine(db_path=resolved)
        with engine.connect() as conn:
            row = conn.execute(
                select(app_settings.c.value_json, app_settings.c.updated_at).where(
                    app_settings.c.key == DIGEST_SETTINGS_KEY
                )
            ).mappings().first()
        if not row:
            return "not_found", None, None
        parsed = json.loads(row["value_json"] or "{}")
        if not isinstance(parsed, dict):
            logger.warning("app_settings[%s] 内容非 JSON 对象，安全降级关闭定时简报", DIGEST_SETTINGS_KEY)
            return "error", None, None
        return "ok", parsed, str(row["updated_at"])
    except SQLAlchemyError as exc:
        if _is_missing_table_error(exc):
            return "not_found", None, None
        logger.warning("读取 app_settings[%s] 发生数据库异常，安全降级关闭定时简报: %s", DIGEST_SETTINGS_KEY, type(exc).__name__)
        return "error", None, None
    except json.JSONDecodeError:
        logger.warning("解析 app_settings[%s] JSON 失败，安全降级关闭定时简报", DIGEST_SETTINGS_KEY)
        return "error", None, None


def get_digest_settings(db_path: Path | None = None) -> dict[str, Any]:
    """三态读取行情简报定时配置：source 为 'db' | 'default' | 'error'，异常时自动关闭所有定时开关。"""
    status, db_cfg, updated_at = _read_db_digest_setting(db_path=db_path)
    if status == "error":
        fallback = _default_digest_settings()
        return {
            **fallback,
            "source": "error",
            "updated_at": None,
        }
    cfg = _normalize_digest_settings(db_cfg)
    return {
        **cfg,
        "source": "db" if status == "ok" else "default",
        "updated_at": updated_at,
    }


def validate_digest_settings_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise AdminValidationError("简报配置请求体必须是 JSON 对象")

    defaults = _default_digest_settings()
    result: dict[str, Any] = {}
    for bfield in ("auto_daily_enabled", "auto_weekly_enabled", "auto_use_ai", "auto_push"):
        val = payload.get(bfield, defaults[bfield])
        if not isinstance(val, bool):
            raise AdminValidationError(f"{bfield} 必须是布尔值")
        result[bfield] = val

    for hfield in ("daily_hour", "weekly_hour"):
        val = payload.get(hfield, defaults[hfield])
        if isinstance(val, bool) or not isinstance(val, int) or not (0 <= val <= 23):
            raise AdminValidationError(f"{hfield} 必须是 0~23 之间的整数")
        result[hfield] = val

    ww = payload.get("weekly_weekday", defaults["weekly_weekday"])
    if isinstance(ww, bool) or not isinstance(ww, int) or not (0 <= ww <= 6):
        raise AdminValidationError("weekly_weekday 必须是 0~6 之间的整数（0=周一，6=周日）")
    result["weekly_weekday"] = ww
    return result


def save_digest_settings(payload: dict[str, Any], db_path: Path | None = None) -> dict[str, Any]:
    validated = validate_digest_settings_payload(payload)
    resolved = resolve_db_path(db_path)

    try:
        with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
            row = conn.execute(
                select(app_settings.c.updated_at).where(app_settings.c.key == DIGEST_SETTINGS_KEY)
            ).first()
            prev_updated_at = str(row[0]) if row and row[0] is not None else None
            now_iso = _next_monotonic_iso(prev_updated_at)

            stmt = dialect_insert(conn, app_settings).values(
                key=DIGEST_SETTINGS_KEY,
                value_json=json.dumps(validated, ensure_ascii=False),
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
    except AdminValidationError:
        raise
    except SQLAlchemyError as exc:
        logger.warning("保存简报配置写入数据库失败: %s", type(exc).__name__)
        raise AdminStorageError("保存简报配置失败，请检查数据库连接后重试") from None
    except Exception as exc:
        logger.warning("保存简报配置发生存储异常: %s", type(exc).__name__)
        raise AdminStorageError("保存简报配置失败，请检查数据库连接后重试") from None

    try:
        detail = get_digest_settings(db_path=resolved)
    except Exception as exc:
        logger.warning("保存简报配置后读回校验异常: %s", type(exc).__name__)
        return {
            **_default_digest_settings(),
            "source": "error",
            "updated_at": None,
            "write_committed": True,
        }
    return {**detail, "write_committed": True}


# ==================== RSS 定时采集频次与启停配置 ====================


def _has_env_rss_sync_override() -> bool:
    return bool(os.getenv("SYNC_INTERVAL_SECONDS", "").strip())


def _parse_rss_sync_settings_json(raw_json: str | None) -> tuple[str, dict[str, Any] | None]:
    """三态解析 app_settings['rss_sync_settings']，返回 ('ok'|'not_found'|'error', cfg|None)。"""
    if raw_json is None:
        return "not_found", None
    try:
        parsed = json.loads(str(raw_json))
    except (ValueError, TypeError, json.JSONDecodeError):
        logger.warning("解析 app_settings[%s] JSON 失败，安全回退默认采集配置", RSS_SYNC_SETTINGS_KEY)
        return "error", None
    if not isinstance(parsed, dict):
        logger.warning("app_settings[%s] 内容非 JSON 对象，安全回退默认采集配置", RSS_SYNC_SETTINGS_KEY)
        return "error", None

    enabled = parsed.get("enabled")
    if not isinstance(enabled, bool):
        logger.warning("app_settings[%s] enabled 非严格布尔值，安全回退默认采集配置", RSS_SYNC_SETTINGS_KEY)
        return "error", None

    interval_seconds = parsed.get("interval_seconds")
    if (
        isinstance(interval_seconds, bool)
        or not isinstance(interval_seconds, int)
        or interval_seconds < RSS_SYNC_MIN_INTERVAL_SECONDS
        or interval_seconds > RSS_SYNC_MAX_INTERVAL_SECONDS
    ):
        logger.warning(
            "app_settings[%s] interval_seconds 非法或超出范围 [%d, %d]，安全回退默认采集配置",
            RSS_SYNC_SETTINGS_KEY,
            RSS_SYNC_MIN_INTERVAL_SECONDS,
            RSS_SYNC_MAX_INTERVAL_SECONDS,
        )
        return "error", None

    return "ok", {"enabled": enabled, "interval_seconds": interval_seconds}


def _read_db_rss_sync_setting_with_reason(
    db_path: Path | None = None,
) -> tuple[
    Literal["ok", "not_found", "error"],
    dict[str, Any] | None,
    str | None,
    Literal["config_corrupted", "storage_unavailable"] | None,
]:
    resolved = resolve_db_path(db_path)
    try:
        _, missing = _db_target_key_and_missing(resolved)
        if missing:
            logger.warning(
                "读取 app_settings[%s] 目标 SQLite 文件不可达，返回 error 状态以保护已生效配置",
                RSS_SYNC_SETTINGS_KEY,
            )
            return "error", None, None, "storage_unavailable"
        engine = get_engine(db_path=resolved)
        with engine.connect() as conn:
            row = conn.execute(
                select(app_settings.c.value_json, app_settings.c.updated_at).where(
                    app_settings.c.key == RSS_SYNC_SETTINGS_KEY
                )
            ).mappings().first()
        if not row:
            return "not_found", None, None, None
        status, parsed = _parse_rss_sync_settings_json(row["value_json"])
        if status != "ok" or parsed is None:
            return "error", None, None, "config_corrupted"
        updated_at = str(row["updated_at"]) if row["updated_at"] is not None else None
        return "ok", parsed, updated_at, None
    except SQLAlchemyError as exc:
        logger.warning(
            "读取 app_settings[%s] 发生数据库异常（含缺表/连接失败）: %s",
            RSS_SYNC_SETTINGS_KEY,
            type(exc).__name__,
        )
        return "error", None, None, "storage_unavailable"
    except Exception as exc:
        logger.warning(
            "读取 app_settings[%s] 发生未知异常: %s",
            RSS_SYNC_SETTINGS_KEY,
            type(exc).__name__,
        )
        return "error", None, None, "storage_unavailable"


def _read_db_rss_sync_setting(
    db_path: Path | None = None,
) -> tuple[Literal["ok", "not_found", "error"], dict[str, Any] | None, str | None]:
    status, parsed, updated_at, _reason = _read_db_rss_sync_setting_with_reason(db_path=db_path)
    return status, parsed, updated_at


def validate_rss_sync_settings_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise AdminValidationError("RSS 采集配置请求体必须是 JSON 对象")

    enabled = payload.get("enabled")
    if not isinstance(enabled, bool):
        raise AdminValidationError("enabled 必须是布尔值")

    interval_seconds = payload.get("interval_seconds")
    if isinstance(interval_seconds, bool) or not isinstance(interval_seconds, int):
        raise AdminValidationError("interval_seconds 必须是整数")
    if (
        interval_seconds < RSS_SYNC_MIN_INTERVAL_SECONDS
        or interval_seconds > RSS_SYNC_MAX_INTERVAL_SECONDS
    ):
        raise AdminValidationError(
            f"interval_seconds 必须在 {RSS_SYNC_MIN_INTERVAL_SECONDS}~{RSS_SYNC_MAX_INTERVAL_SECONDS} 秒之间"
        )

    return {
        "enabled": enabled,
        "interval_seconds": interval_seconds,
    }


def _build_default_rss_sync_settings() -> dict[str, Any]:
    env_default = get_sync_interval_seconds()
    return {
        "enabled": True,
        "interval_seconds": env_default,
        "source": "env" if _has_env_rss_sync_override() else "default",
        "env_default_interval_seconds": env_default,
        "scheduler_enabled": is_scheduler_enabled(),
        "updated_at": None,
    }


def read_rss_sync_settings_state_detail(
    db_path: Path | None = None,
) -> tuple[
    Literal["ok", "not_found", "error"],
    dict[str, Any] | None,
    Literal["config_corrupted", "storage_unavailable"] | None,
]:
    """
    三态读取 RSS 定时采集配置并附带精准错误原因：
    - ('ok', cfg, None): DB 中存在合法配置（source='db'）；
    - ('not_found', cfg, None): DB 中无覆盖记录，返回环境变量/默认兜底配置；
    - ('error', None, 'config_corrupted'): DB 查到记录但 JSON/字段损坏；
    - ('error', None, 'storage_unavailable'): DB 连接不可达/缺表/SQL 异常。
    """
    status, db_cfg, updated_at, reason = _read_db_rss_sync_setting_with_reason(db_path=db_path)
    if status == "error":
        return "error", None, reason or "storage_unavailable"
    if status == "ok" and db_cfg is not None:
        return (
            "ok",
            {
                "enabled": bool(db_cfg["enabled"]),
                "interval_seconds": int(db_cfg["interval_seconds"]),
                "source": "db",
                "env_default_interval_seconds": get_sync_interval_seconds(),
                "scheduler_enabled": is_scheduler_enabled(),
                "updated_at": updated_at,
            },
            None,
        )
    return "not_found", _build_default_rss_sync_settings(), None


def read_rss_sync_settings_state(
    db_path: Path | None = None,
) -> tuple[Literal["ok", "not_found", "error"], dict[str, Any] | None]:
    """
    三态读取 RSS 定时采集配置：
    - ('ok', cfg): DB 中存在合法配置（source='db'）；
    - ('not_found', cfg): DB 中无覆盖记录，返回环境变量/默认兜底配置（source='env'|'default'）；
    - ('error', None): DB 读取失败、连接目标异常或 JSON/字段损坏（调用方不得覆盖已生效的暂停态）。
    """
    status, cfg, _reason = read_rss_sync_settings_state_detail(db_path=db_path)
    return status, cfg


def get_rss_sync_settings(db_path: Path | None = None) -> dict[str, Any]:
    """安全降级读取 RSS 定时采集配置（供只读展示/探针使用，异常时回退环境变量/默认配置）。"""
    _state, cfg = read_rss_sync_settings_state(db_path=db_path)
    if cfg is not None:
        return cfg
    return _build_default_rss_sync_settings()


def save_rss_sync_settings(payload: dict[str, Any], db_path: Path | None = None) -> dict[str, Any]:
    validated = validate_rss_sync_settings_payload(payload)
    resolved = resolve_db_path(db_path)

    try:
        with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
            row = conn.execute(
                select(app_settings.c.updated_at).where(app_settings.c.key == RSS_SYNC_SETTINGS_KEY)
            ).first()
            prev_updated_at = str(row[0]) if row and row[0] is not None else None
            now_iso = _next_monotonic_iso(prev_updated_at)

            stmt = dialect_insert(conn, app_settings).values(
                key=RSS_SYNC_SETTINGS_KEY,
                value_json=json.dumps(validated, ensure_ascii=False),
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
    except AdminValidationError:
        raise
    except SQLAlchemyError as exc:
        logger.warning("保存 RSS 采集配置写入数据库失败: %s", type(exc).__name__)
        raise AdminStorageError("保存 RSS 采集配置失败，请检查数据库连接后重试") from None
    except Exception as exc:
        logger.warning("保存 RSS 采集配置发生存储异常: %s", type(exc).__name__)
        raise AdminStorageError("保存 RSS 采集配置失败，请检查数据库连接后重试") from None

    api_cache.clear()
    return {
        "enabled": bool(validated["enabled"]),
        "interval_seconds": int(validated["interval_seconds"]),
        "source": "db",
        "env_default_interval_seconds": get_sync_interval_seconds(),
        "scheduler_enabled": is_scheduler_enabled(),
        "updated_at": now_iso,
    }


def set_rss_sync_enabled(enabled: Any, db_path: Path | None = None) -> dict[str, Any]:
    """
    原子切换 RSS 定时采集启停开关（绝不覆盖并发修改后的 interval_seconds）：
    - 在 ADVISORY_LOCK_ADMIN 写锁事务内读取当前 app_settings['rss_sync_settings']：
      - 若存在合法记录：保留其最新 interval_seconds，仅更新 enabled；
      - 若无记录：沿用环境变量默认 interval_seconds，写入新 enabled；
      - 若记录损坏（非法 JSON 或字段非法）：抛出 AdminStorageError（映射 503），绝不静默覆盖。
    """
    if not isinstance(enabled, bool):
        raise AdminValidationError("enabled 必须是布尔值")

    resolved = resolve_db_path(db_path)
    try:
        with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
            row = conn.execute(
                select(app_settings.c.value_json, app_settings.c.updated_at).where(
                    app_settings.c.key == RSS_SYNC_SETTINGS_KEY
                )
            ).mappings().first()

            prev_updated_at: str | None = None
            if row is not None:
                status, parsed = _parse_rss_sync_settings_json(row["value_json"])
                if status != "ok" or parsed is None:
                    raise AdminStorageError("数据库中现有 RSS 采集配置已损坏，拒绝覆盖，请先排查或恢复默认配置")
                target_interval = int(parsed["interval_seconds"])
                prev_updated_at = str(row["updated_at"]) if row["updated_at"] is not None else None
            else:
                target_interval = get_sync_interval_seconds()

            now_iso = _next_monotonic_iso(prev_updated_at)
            new_payload = {
                "enabled": enabled,
                "interval_seconds": target_interval,
            }
            stmt = dialect_insert(conn, app_settings).values(
                key=RSS_SYNC_SETTINGS_KEY,
                value_json=json.dumps(new_payload, ensure_ascii=False),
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
    except (AdminValidationError, AdminStorageError):
        raise
    except SQLAlchemyError as exc:
        logger.warning("切换 RSS 采集开关写入数据库失败: %s", type(exc).__name__)
        raise AdminStorageError("切换 RSS 采集开关失败，请检查数据库连接后重试") from None
    except Exception as exc:
        logger.warning("切换 RSS 采集开关发生存储异常: %s", type(exc).__name__)
        raise AdminStorageError("切换 RSS 采集开关失败，请检查数据库连接后重试") from None

    api_cache.clear()
    return {
        "enabled": bool(enabled),
        "interval_seconds": int(target_interval),
        "source": "db",
        "env_default_interval_seconds": get_sync_interval_seconds(),
        "scheduler_enabled": is_scheduler_enabled(),
        "updated_at": now_iso,
    }


def reset_rss_sync_settings(db_path: Path | None = None) -> dict[str, Any]:
    resolved = resolve_db_path(db_path)
    try:
        with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
            conn.execute(delete(app_settings).where(app_settings.c.key == RSS_SYNC_SETTINGS_KEY))
    except SQLAlchemyError as exc:
        logger.warning("重置 RSS 采集配置写入数据库失败: %s", type(exc).__name__)
        raise AdminStorageError("重置 RSS 采集配置失败，请检查数据库连接后重试") from None
    except Exception as exc:
        logger.warning("重置 RSS 采集配置发生存储异常: %s", type(exc).__name__)
        raise AdminStorageError("重置 RSS 采集配置失败，请检查数据库连接后重试") from None

    api_cache.clear()
    return _build_default_rss_sync_settings()


# ==================== 独立 Worker 共享 DB 心跳 & Web 单实例调度租约 ====================


def _parse_epoch_float(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _extract_worker_heartbeat_instances(value_json: str | None) -> dict[str, dict[str, Any]]:
    """解析 app_settings['worker_heartbeat'] 中的多实例心跳映射（兼容旧单实例平铺结构）。"""
    if not value_json:
        return {}
    try:
        data = json.loads(str(value_json))
    except (ValueError, TypeError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    raw_instances = data.get("instances")
    if isinstance(raw_instances, dict):
        parsed: dict[str, dict[str, Any]] = {}
        for inst_id, entry in raw_instances.items():
            if not isinstance(inst_id, str) or not inst_id.strip() or not isinstance(entry, dict):
                continue
            ts = _parse_epoch_float(entry.get("ts"))
            if ts is None:
                continue
            item: dict[str, Any] = {"ts": ts}
            pid_val = entry.get("pid")
            if isinstance(pid_val, int) and not isinstance(pid_val, bool):
                item["pid"] = pid_val
            upd = entry.get("updated_at")
            if isinstance(upd, str) and upd.strip():
                item["updated_at"] = upd.strip()
            parsed[inst_id.strip()] = item
        return parsed
    # 兼容旧单实例平铺格式 {"ts": ..., "pid": ..., "updated_at": ...}
    ts = _parse_epoch_float(data.get("ts"))
    if ts is not None:
        item = {"ts": ts}
        pid_val = data.get("pid")
        if isinstance(pid_val, int) and not isinstance(pid_val, bool):
            item["pid"] = pid_val
        upd = data.get("updated_at")
        if isinstance(upd, str) and upd.strip():
            item["updated_at"] = upd.strip()
        return {"legacy": item}
    return {}


def write_worker_heartbeat_db(
    *,
    instance_id: str | None = None,
    pid: int | None = None,
    now: float | None = None,
    max_age_seconds: float = DEFAULT_WORKER_HEARTBEAT_MAX_AGE_SECONDS,
    db_path: Path | None = None,
) -> bool:
    """
    独立 Worker 按唯一实例 ID 合并写入共享 app_settings['worker_heartbeat']：
    - 在 ADVISORY_LOCK_ADMIN 写锁内取当前时间、合并自身实例心跳并剔除过期陈旧实例；
    - 异常吞掉绝不拖垮 Worker。
    """
    resolved = resolve_db_path(db_path)
    proc_pid = os.getpid() if pid is None else int(pid)
    clean_inst = (instance_id or "").strip() or f"worker:{proc_pid}"
    try:
        _, missing = _db_target_key_and_missing(resolved)
        if missing:
            return False
        with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
            current = time.time() if now is None else float(now)
            now_iso = datetime.fromtimestamp(current, tz=timezone.utc).isoformat()
            row = conn.execute(
                select(app_settings.c.value_json).where(app_settings.c.key == WORKER_HEARTBEAT_KEY)
            ).mappings().first()
            existing = _extract_worker_heartbeat_instances(row["value_json"] if row else None)
            fresh_instances = {
                k: v
                for k, v in existing.items()
                if k != clean_inst and (current - float(v["ts"])) <= float(max_age_seconds)
            }
            fresh_instances[clean_inst] = {
                "ts": round(current, 3),
                "pid": proc_pid,
                "updated_at": now_iso,
            }
            stmt = dialect_insert(conn, app_settings).values(
                key=WORKER_HEARTBEAT_KEY,
                value_json=json.dumps({"instances": fresh_instances}, ensure_ascii=False),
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
        return True
    except Exception as exc:
        logger.warning("写入独立 Worker 数据库心跳失败（已忽略）: %s", type(exc).__name__)
        return False


def clear_worker_heartbeat_db(
    instance_id: str | None = None,
    db_path: Path | None = None,
) -> None:
    """
    独立 Worker 正常退出时清理共享 app_settings['worker_heartbeat']：
    - 指定 instance_id 时仅删除归属自己的实例条目，绝不影响其他存活 Worker 实例；
    - 未指定 instance_id 时清空整条记录（供运维或单测清理使用）。
    """
    resolved = resolve_db_path(db_path)
    clean_inst = (instance_id or "").strip() if instance_id is not None else ""
    try:
        _, missing = _db_target_key_and_missing(resolved)
        if missing:
            return
        with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
            if not clean_inst:
                conn.execute(delete(app_settings).where(app_settings.c.key == WORKER_HEARTBEAT_KEY))
                return
            row = conn.execute(
                select(app_settings.c.value_json).where(app_settings.c.key == WORKER_HEARTBEAT_KEY)
            ).mappings().first()
            if row is None:
                return
            existing = _extract_worker_heartbeat_instances(row["value_json"])
            if clean_inst not in existing:
                return
            existing.pop(clean_inst, None)
            if not existing:
                conn.execute(delete(app_settings).where(app_settings.c.key == WORKER_HEARTBEAT_KEY))
                return
            now_iso = _now_iso()
            stmt = dialect_insert(conn, app_settings).values(
                key=WORKER_HEARTBEAT_KEY,
                value_json=json.dumps({"instances": existing}, ensure_ascii=False),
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
    except Exception as exc:
        logger.warning("清理独立 Worker 数据库心跳失败（已忽略）: %s", type(exc).__name__)


def _parse_worker_heartbeat_row(
    value_json: str | None,
    row_updated_at: str | None,
    *,
    now: float,
    max_age_seconds: float,
) -> tuple[bool, str | None]:
    instances = _extract_worker_heartbeat_instances(value_json)
    if not instances:
        return False, None
    best_alive_ts: float | None = None
    best_alive_iso: str | None = None
    best_any_ts: float | None = None
    best_any_iso: str | None = None
    for entry in instances.values():
        ts = float(entry["ts"])
        iso = entry.get("updated_at") or (str(row_updated_at).strip() if row_updated_at else None)
        if best_any_ts is None or ts > best_any_ts:
            best_any_ts = ts
            best_any_iso = iso
        if (now - ts) <= float(max_age_seconds):
            if best_alive_ts is None or ts > best_alive_ts:
                best_alive_ts = ts
                best_alive_iso = iso
    if best_alive_ts is not None:
        return True, best_alive_iso
    return False, best_any_iso


def _parse_scheduler_lease_row(
    value_json: str | None,
    *,
    now: float,
) -> tuple[bool, str | None, Literal["external_worker", "web_scheduler"] | None, int]:
    if not value_json:
        return False, None, None, 0
    try:
        data = json.loads(str(value_json))
    except (ValueError, TypeError, json.JSONDecodeError):
        return False, None, None, 0
    if not isinstance(data, dict):
        return False, None, None, 0
    owner = data.get("owner")
    expires_at = _parse_epoch_float(data.get("expires_at"))
    if not isinstance(owner, str) or not owner.strip() or expires_at is None:
        return False, None, None, 0
    clean_owner = owner.strip()
    raw_runner = str(data.get("runner_type") or "").strip()
    if raw_runner in {"external_worker", "web_scheduler"}:
        runner_type: Literal["external_worker", "web_scheduler"] = raw_runner  # type: ignore[assignment]
    elif clean_owner.startswith("worker:"):
        runner_type = "external_worker"
    else:
        runner_type = "web_scheduler"
    raw_gen = data.get("generation")
    if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) and raw_gen >= 1:
        generation = raw_gen
    else:
        generation = 1
    return expires_at > now, clean_owner, runner_type, generation


def _parse_lease_gen_counter(value_json: str | None) -> int:
    if not value_json:
        return 0
    try:
        data = json.loads(str(value_json))
    except (ValueError, TypeError, json.JSONDecodeError):
        return 0
    if isinstance(data, int) and not isinstance(data, bool) and data >= 0:
        return data
    if isinstance(data, dict):
        g = data.get("generation")
        if isinstance(g, int) and not isinstance(g, bool) and g >= 0:
            return g
    return 0


def _parse_web_scheduler_lease_row(value_json: str | None, *, now: float) -> tuple[bool, str | None]:
    alive, owner, _runner_type, _gen = _parse_scheduler_lease_row(value_json, now=now)
    return alive, owner


def is_external_worker_alive(
    db_path: Path | None = None,
    max_age_seconds: float = DEFAULT_WORKER_HEARTBEAT_MAX_AGE_SECONDS,
    *,
    now: float | None = None,
) -> tuple[bool, str | None]:
    """查询共享数据库中的独立 Worker 心跳是否仍活跃（任一实例未过期即活跃），返回 (alive, last_heartbeat_iso)。"""
    resolved = resolve_db_path(db_path)
    current = time.time() if now is None else float(now)
    try:
        _, missing = _db_target_key_and_missing(resolved)
        if missing:
            return False, None
        engine = get_engine(db_path=resolved)
        with engine.connect() as conn:
            row = conn.execute(
                select(app_settings.c.value_json, app_settings.c.updated_at).where(
                    app_settings.c.key == WORKER_HEARTBEAT_KEY
                )
            ).mappings().first()
        if not row:
            return False, None
        return _parse_worker_heartbeat_row(
            row["value_json"],
            row["updated_at"],
            now=current,
            max_age_seconds=max_age_seconds,
        )
    except Exception:
        return False, None


def is_scheduler_lease_held_on_conn(
    conn: Connection,
    owner_id: str,
    expected_generation: int,
    *,
    now: float | None = None,
) -> bool:
    """
    在已有数据库连接/写事务内直查统一执行租约并执行代次（fencing）复核：
    - 仅当租约未过期且 owner == owner_id 且 generation == expected_generation 时返回 True；
    - 零额外连接、与写事务提交原子化；异常时 fail-closed 返回 False。
    """
    clean_owner = (owner_id or "").strip()
    if not clean_owner or isinstance(expected_generation, bool) or int(expected_generation) < 1:
        return False
    current = time.time() if now is None else float(now)
    try:
        row = conn.execute(
            select(app_settings.c.value_json).where(app_settings.c.key == SCHEDULER_LEASE_KEY)
        ).mappings().first()
        if not row:
            return False
        alive, owner, _runner_type, gen = _parse_scheduler_lease_row(row["value_json"], now=current)
        return bool(alive and owner == clean_owner and gen == int(expected_generation))
    except Exception:
        return False


def is_scheduler_lease_held(
    owner_id: str,
    expected_generation: int,
    *,
    db_path: Path | None = None,
    now: float | None = None,
) -> bool:
    """短只读查询校验当前是否仍持有指定 (owner_id, generation) 的有效执行租约。"""
    resolved = resolve_db_path(db_path)
    try:
        _, missing = _db_target_key_and_missing(resolved)
        if missing:
            return False
        engine = get_engine(db_path=resolved)
        with engine.connect() as conn:
            return is_scheduler_lease_held_on_conn(conn, owner_id, expected_generation, now=now)
    except Exception:
        return False


def acquire_or_renew_scheduler_lease_with_generation(
    owner_id: str,
    runner_type: Literal["external_worker", "web_scheduler"],
    ttl_seconds: float = DEFAULT_WEB_SCHEDULER_LEASE_TTL_SECONDS,
    db_path: Path | None = None,
    *,
    for_active_run: bool = False,
    max_worker_age_seconds: float = DEFAULT_WORKER_HEARTBEAT_MAX_AGE_SECONDS,
    now: float | None = None,
) -> tuple[bool, int | None]:
    """
    Web 与独立 Worker 共用的统一单实例执行租约（含单调递增 generation 代次 fencing）：
    - 在 ADVISORY_LOCK_ADMIN 写锁事务内取实时当前时间；遇缺库/缺表/存储异常严格返回 (False, None)；
    - 同 owner 续约保持 generation 不变；新 owner 抢占或释放/过期后重新获取则单调递增 generation；
    - 平稳交接语义：
      - for_active_run=True（在途采集/简报后台续约）：仅当当前仍由自己持有有效租约时继续保活续约
        （即使此时独立 Worker 刚上线，也绝不中途删除自身租约让 Worker 重叠进来，待本轮结束后由外层平滑释放）；
      - for_active_run=False & runner_type=='web_scheduler'：检测到活跃独立 Worker 心跳立即删除自身租约并退让；
      - runner_type=='external_worker'：绝不强抢仍在运行中的其他有效租约，待对方释放或过期后平滑接管。
    """
    clean_owner = (owner_id or "").strip()
    if not clean_owner or runner_type not in {"external_worker", "web_scheduler"}:
        return False, None
    resolved = resolve_db_path(db_path)
    ttl = max(0.2, float(ttl_seconds))
    try:
        _, missing = _db_target_key_and_missing(resolved)
        if missing:
            logger.warning("抢占/续约调度执行租约失败：目标数据库尚未初始化")
            return False, None
        with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
            current = time.time() if now is None else float(now)
            now_iso = datetime.fromtimestamp(current, tz=timezone.utc).isoformat()
            rows = conn.execute(
                select(
                    app_settings.c.key,
                    app_settings.c.value_json,
                    app_settings.c.updated_at,
                ).where(
                    app_settings.c.key.in_(
                        [WORKER_HEARTBEAT_KEY, SCHEDULER_LEASE_KEY, SCHEDULER_LEASE_GEN_KEY]
                    )
                )
            ).mappings().all()
            row_map = {str(r["key"]): r for r in rows}

            lease_row = row_map.get(SCHEDULER_LEASE_KEY)
            existing_alive = False
            existing_owner: str | None = None
            existing_gen = 0
            if lease_row is not None:
                existing_alive, existing_owner, _existing_runner, existing_gen = _parse_scheduler_lease_row(
                    lease_row["value_json"], now=current
                )
            gen_row = row_map.get(SCHEDULER_LEASE_GEN_KEY)
            persisted_gen = _parse_lease_gen_counter(gen_row["value_json"] if gen_row else None)

            same_owner_active = bool(existing_alive and existing_owner == clean_owner)

            if for_active_run:
                # 在途任务的后台续约：仅当当前有效租约仍归属自己时续约保活，失权或过期绝不重新抢占
                if not same_owner_active:
                    return False, None
                next_gen = existing_gen
            else:
                if runner_type == "web_scheduler":
                    worker_row = row_map.get(WORKER_HEARTBEAT_KEY)
                    if worker_row is not None:
                        worker_alive, _ = _parse_worker_heartbeat_row(
                            worker_row["value_json"],
                            worker_row["updated_at"],
                            now=current,
                            max_age_seconds=max_worker_age_seconds,
                        )
                        if worker_alive:
                            if existing_owner == clean_owner:
                                conn.execute(
                                    delete(app_settings).where(app_settings.c.key == SCHEDULER_LEASE_KEY)
                                )
                            return False, None

                if existing_alive and existing_owner and existing_owner != clean_owner:
                    return False, None

                if same_owner_active:
                    next_gen = existing_gen
                else:
                    next_gen = max(persisted_gen, existing_gen) + 1
                    gen_stmt = dialect_insert(conn, app_settings).values(
                        key=SCHEDULER_LEASE_GEN_KEY,
                        value_json=json.dumps({"generation": next_gen}, ensure_ascii=False),
                        updated_at=now_iso,
                    )
                    gen_stmt = gen_stmt.on_conflict_do_update(
                        index_elements=["key"],
                        set_={
                            "value_json": gen_stmt.excluded.value_json,
                            "updated_at": gen_stmt.excluded.updated_at,
                        },
                    )
                    conn.execute(gen_stmt)

            lease_payload = {
                "owner": clean_owner,
                "runner_type": runner_type,
                "generation": next_gen,
                "ts": round(current, 3),
                "expires_at": round(current + ttl, 3),
                "updated_at": now_iso,
            }
            stmt = dialect_insert(conn, app_settings).values(
                key=SCHEDULER_LEASE_KEY,
                value_json=json.dumps(lease_payload, ensure_ascii=False),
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
        return True, next_gen
    except SQLAlchemyError as exc:
        logger.warning("抢占/续约调度执行租约失败: %s", type(exc).__name__)
        return False, None
    except Exception as exc:
        logger.warning("抢占/续约调度执行租约异常: %s", type(exc).__name__)
        return False, None


def acquire_or_renew_scheduler_lease(
    owner_id: str,
    runner_type: Literal["external_worker", "web_scheduler"],
    ttl_seconds: float = DEFAULT_WEB_SCHEDULER_LEASE_TTL_SECONDS,
    db_path: Path | None = None,
    *,
    for_active_run: bool = False,
    max_worker_age_seconds: float = DEFAULT_WORKER_HEARTBEAT_MAX_AGE_SECONDS,
    now: float | None = None,
) -> bool:
    """兼容 bool 返回封装：抢占或续约 Web/Worker 统一调度执行租约。"""
    acquired, _gen = acquire_or_renew_scheduler_lease_with_generation(
        owner_id,
        runner_type,
        ttl_seconds=ttl_seconds,
        db_path=db_path,
        for_active_run=for_active_run,
        max_worker_age_seconds=max_worker_age_seconds,
        now=now,
    )
    return acquired


def release_scheduler_lease(owner_id: str, db_path: Path | None = None) -> None:
    """优雅退出或退让时，仅删除归属自己的统一调度执行租约。"""
    clean_owner = (owner_id or "").strip()
    if not clean_owner:
        return
    resolved = resolve_db_path(db_path)
    try:
        _, missing = _db_target_key_and_missing(resolved)
        if missing:
            return
        with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
            row = conn.execute(
                select(app_settings.c.value_json).where(app_settings.c.key == SCHEDULER_LEASE_KEY)
            ).mappings().first()
            if row is None:
                return
            try:
                data = json.loads(str(row["value_json"] or ""))
            except (ValueError, TypeError, json.JSONDecodeError):
                return
            if isinstance(data, dict) and str(data.get("owner") or "").strip() == clean_owner:
                conn.execute(delete(app_settings).where(app_settings.c.key == SCHEDULER_LEASE_KEY))
    except Exception as exc:
        logger.warning("释放调度执行租约失败（已忽略）: %s", type(exc).__name__)


def acquire_or_renew_web_scheduler_lease(
    owner_id: str,
    ttl_seconds: float = DEFAULT_WEB_SCHEDULER_LEASE_TTL_SECONDS,
    db_path: Path | None = None,
    *,
    max_worker_age_seconds: float = DEFAULT_WORKER_HEARTBEAT_MAX_AGE_SECONDS,
    now: float | None = None,
) -> bool:
    """兼容封装：Web 内置调度器抢占/续约统一调度执行租约。"""
    return acquire_or_renew_scheduler_lease(
        owner_id,
        "web_scheduler",
        ttl_seconds=ttl_seconds,
        db_path=db_path,
        max_worker_age_seconds=max_worker_age_seconds,
        now=now,
    )


def release_web_scheduler_lease(owner_id: str, db_path: Path | None = None) -> None:
    """兼容封装：Web 内置调度器释放统一调度执行租约。"""
    release_scheduler_lease(owner_id, db_path=db_path)


def get_scheduler_runtime_status(
    db_path: Path | None = None,
    *,
    max_age_seconds: float = DEFAULT_WORKER_HEARTBEAT_MAX_AGE_SECONDS,
    now: float | None = None,
) -> dict[str, Any]:
    """
    一次性汇总当前生效的定时调度器真实运行状态（严格以当前未过期的统一执行租约 runner_type 判定）：
    - status_ok: 数据库运行态查询是否成功；异常时返回 status_ok=False 与 effective_runner='unknown'；
    - scheduler_enabled: 当前 Web 进程是否开启内置调度配置；
    - worker_alive / worker_last_heartbeat_at: 独立 Worker 共享 DB 心跳是否活跃；
    - web_scheduler_lease_alive: 当前有效执行租约是否由 Web 内置调度器持有；
    - effective_runner: 'external_worker' | 'web_scheduler' | 'none' | 'unknown'。
    """
    scheduler_enabled = is_scheduler_enabled()
    worker_alive = False
    worker_last_heartbeat_at: str | None = None
    lease_alive = False
    lease_runner_type: Literal["external_worker", "web_scheduler"] | None = None

    resolved = resolve_db_path(db_path)
    current = time.time() if now is None else float(now)
    try:
        _, missing = _db_target_key_and_missing(resolved)
        if missing:
            return {
                "status_ok": False,
                "scheduler_enabled": scheduler_enabled,
                "worker_alive": False,
                "worker_last_heartbeat_at": None,
                "web_scheduler_lease_alive": False,
                "effective_runner": "unknown",
            }
        engine = get_engine(db_path=resolved)
        with engine.connect() as conn:
            rows = conn.execute(
                select(
                    app_settings.c.key,
                    app_settings.c.value_json,
                    app_settings.c.updated_at,
                ).where(app_settings.c.key.in_([WORKER_HEARTBEAT_KEY, SCHEDULER_LEASE_KEY]))
            ).mappings().all()
        for r in rows:
            k = str(r["key"])
            if k == WORKER_HEARTBEAT_KEY:
                worker_alive, worker_last_heartbeat_at = _parse_worker_heartbeat_row(
                    r["value_json"],
                    r["updated_at"],
                    now=current,
                    max_age_seconds=max_age_seconds,
                )
            elif k == SCHEDULER_LEASE_KEY:
                lease_alive, _lease_owner, lease_runner_type, _lease_gen = _parse_scheduler_lease_row(
                    r["value_json"],
                    now=current,
                )
    except Exception as exc:
        logger.warning("读取调度器运行态失败: %s", type(exc).__name__)
        return {
            "status_ok": False,
            "scheduler_enabled": scheduler_enabled,
            "worker_alive": False,
            "worker_last_heartbeat_at": None,
            "web_scheduler_lease_alive": False,
            "effective_runner": "unknown",
        }

    if lease_alive and lease_runner_type in {"external_worker", "web_scheduler"}:
        effective_runner: Literal["external_worker", "web_scheduler", "none", "unknown"] = lease_runner_type
    else:
        effective_runner = "none"

    return {
        "status_ok": True,
        "scheduler_enabled": scheduler_enabled,
        "worker_alive": worker_alive,
        "worker_last_heartbeat_at": worker_last_heartbeat_at,
        "web_scheduler_lease_alive": bool(lease_alive and lease_runner_type == "web_scheduler"),
        "effective_runner": effective_runner,
    }


# ==================== 系统运行参数热配置 ====================


def _has_env_runtime_override() -> bool:
    return any(
        bool(os.getenv(k, "").strip())
        for k in ("MEDIAN_WINDOW_DAYS", "NODESEEK_RSS_URL", "DISPLAY_TIMEZONE", "SESSION_TTL_HOURS")
    )


def _get_env_runtime_defaults() -> dict[str, Any]:
    return {
        "median_window_days": get_median_window_days(),
        "rss_url": get_rss_url() or DEFAULT_RSS_URL,
        "display_timezone": get_display_timezone_name(get_display_timezone()),
        "session_ttl_hours": get_session_ttl_hours(),
    }


def _build_default_runtime_settings() -> dict[str, Any]:
    env_defaults = _get_env_runtime_defaults()
    return {
        "median_window_days": int(env_defaults["median_window_days"]),
        "rss_url": str(env_defaults["rss_url"]),
        "display_timezone": str(env_defaults["display_timezone"]),
        "session_ttl_hours": int(env_defaults["session_ttl_hours"]),
        "source": "env" if _has_env_runtime_override() else "default",
        "env_defaults": env_defaults,
        "updated_at": None,
    }


def _validate_runtime_rss_url(raw: Any) -> str:
    return validate_rss_url(
        raw,
        allow_private=get_notify_allow_private_urls(),
        allow_env_fixed_private=True,
        field_name="rss_url",
        max_len=RUNTIME_RSS_URL_MAX_LEN,
    )


def _validate_runtime_timezone(raw: Any) -> str:
    cleaned = _validate_text(raw, "display_timezone", required=True, max_len=RUNTIME_TIMEZONE_MAX_LEN)
    if (
        any(ch.isspace() for ch in cleaned)
        or ".." in cleaned
        or "\\" in cleaned
        or cleaned.startswith("/")
    ):
        raise AdminValidationError("display_timezone 包含非法字符或路径片段")
    try:
        tz_obj = ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, ValueError, KeyError, OSError) as exc:
        raise AdminValidationError(f"display_timezone 无效或不受支持: {cleaned}") from exc
    return tz_obj.key or cleaned


def validate_runtime_settings_payload(payload: Any) -> dict[str, Any]:
    """严格校验系统运行参数（4 字段全部必填）。"""
    if not isinstance(payload, dict):
        raise AdminValidationError("系统运行参数请求体必须是 JSON 对象")

    required_fields = ("median_window_days", "rss_url", "display_timezone", "session_ttl_hours")
    for field in required_fields:
        if field not in payload or payload.get(field) is None:
            raise AdminValidationError(f"{field} 为必填字段")

    median_window_days = payload.get("median_window_days")
    if isinstance(median_window_days, bool) or not isinstance(median_window_days, int):
        raise AdminValidationError("median_window_days 必须是整数")
    if (
        median_window_days < RUNTIME_MEDIAN_WINDOW_MIN_DAYS
        or median_window_days > RUNTIME_MEDIAN_WINDOW_MAX_DAYS
    ):
        raise AdminValidationError(
            f"median_window_days 必须在 {RUNTIME_MEDIAN_WINDOW_MIN_DAYS}~{RUNTIME_MEDIAN_WINDOW_MAX_DAYS} 天之间"
        )

    rss_url = _validate_runtime_rss_url(payload.get("rss_url"))
    display_timezone = _validate_runtime_timezone(payload.get("display_timezone"))

    session_ttl_hours = payload.get("session_ttl_hours")
    if isinstance(session_ttl_hours, bool) or not isinstance(session_ttl_hours, int):
        raise AdminValidationError("session_ttl_hours 必须是整数")
    if (
        session_ttl_hours < RUNTIME_SESSION_TTL_MIN_HOURS
        or session_ttl_hours > RUNTIME_SESSION_TTL_MAX_HOURS
    ):
        raise AdminValidationError(
            f"session_ttl_hours 必须在 {RUNTIME_SESSION_TTL_MIN_HOURS}~{RUNTIME_SESSION_TTL_MAX_HOURS} 小时之间"
        )

    return {
        "median_window_days": int(median_window_days),
        "rss_url": rss_url,
        "display_timezone": display_timezone,
        "session_ttl_hours": int(session_ttl_hours),
    }


def _parse_runtime_settings_json(raw_json: str | None) -> tuple[str, dict[str, Any] | None]:
    """三态解析 app_settings['runtime_settings']，返回 ('ok'|'not_found'|'error', cfg|None)。"""
    if raw_json is None:
        return "not_found", None
    try:
        parsed = json.loads(str(raw_json))
    except (ValueError, TypeError, json.JSONDecodeError):
        logger.warning("解析 app_settings[%s] JSON 失败，安全回退默认运行参数", RUNTIME_SETTINGS_KEY)
        return "error", None
    if not isinstance(parsed, dict):
        logger.warning("app_settings[%s] 内容非 JSON 对象，安全回退默认运行参数", RUNTIME_SETTINGS_KEY)
        return "error", None
    try:
        validated = validate_runtime_settings_payload(parsed)
    except AdminValidationError as exc:
        logger.warning("app_settings[%s] 字段校验失败（%s），安全回退默认运行参数", RUNTIME_SETTINGS_KEY, exc)
        return "error", None
    return "ok", validated


def _read_db_runtime_setting_with_reason(
    db_path: Path | None = None,
) -> tuple[
    Literal["ok", "not_found", "error"],
    dict[str, Any] | None,
    str | None,
    Literal["config_corrupted", "storage_unavailable"] | None,
]:
    resolved = resolve_db_path(db_path)
    try:
        _, missing = _db_target_key_and_missing(resolved)
        if missing:
            logger.warning(
                "读取 app_settings[%s] 目标 SQLite 文件不可达，返回 error 状态",
                RUNTIME_SETTINGS_KEY,
            )
            return "error", None, None, "storage_unavailable"
        engine = get_engine(db_path=resolved)
        with engine.connect() as conn:
            row = conn.execute(
                select(app_settings.c.value_json, app_settings.c.updated_at).where(
                    app_settings.c.key == RUNTIME_SETTINGS_KEY
                )
            ).mappings().first()
        if not row:
            return "not_found", None, None, None
        status, parsed = _parse_runtime_settings_json(row["value_json"])
        if status != "ok" or parsed is None:
            return "error", None, None, "config_corrupted"
        updated_at = str(row["updated_at"]) if row["updated_at"] is not None else None
        return "ok", parsed, updated_at, None
    except SQLAlchemyError as exc:
        logger.warning(
            "读取 app_settings[%s] 发生数据库异常（含缺表/连接失败）: %s",
            RUNTIME_SETTINGS_KEY,
            type(exc).__name__,
        )
        return "error", None, None, "storage_unavailable"
    except Exception as exc:
        logger.warning(
            "读取 app_settings[%s] 发生未知异常: %s",
            RUNTIME_SETTINGS_KEY,
            type(exc).__name__,
        )
        return "error", None, None, "storage_unavailable"


def _read_db_runtime_setting(
    db_path: Path | None = None,
) -> tuple[Literal["ok", "not_found", "error"], dict[str, Any] | None, str | None]:
    status, parsed, updated_at, _reason = _read_db_runtime_setting_with_reason(db_path=db_path)
    return status, parsed, updated_at


def read_runtime_settings_state_detail(
    db_path: Path | None = None,
) -> tuple[
    Literal["ok", "not_found", "error"],
    dict[str, Any] | None,
    Literal["config_corrupted", "storage_unavailable"] | None,
]:
    """
    三态读取系统运行参数并附带精准错误原因：
    - ('ok', cfg, None): DB 中存在合法配置（source='db'）；
    - ('not_found', cfg, None): DB 中无覆盖记录，返回环境变量/默认兜底配置；
    - ('error', None, 'config_corrupted'): DB 查到记录但 JSON/字段损坏；
    - ('error', None, 'storage_unavailable'): DB 不可达、缺表或连接异常。
    """
    status, db_cfg, updated_at, reason = _read_db_runtime_setting_with_reason(db_path=db_path)
    if status == "error":
        return "error", None, reason or "storage_unavailable"
    if status == "ok" and db_cfg is not None:
        return (
            "ok",
            {
                "median_window_days": int(db_cfg["median_window_days"]),
                "rss_url": str(db_cfg["rss_url"]),
                "display_timezone": str(db_cfg["display_timezone"]),
                "session_ttl_hours": int(db_cfg["session_ttl_hours"]),
                "source": "db",
                "env_defaults": _get_env_runtime_defaults(),
                "updated_at": updated_at,
            },
            None,
        )
    return "not_found", _build_default_runtime_settings(), None


def read_runtime_settings_state(
    db_path: Path | None = None,
) -> tuple[Literal["ok", "not_found", "error"], dict[str, Any] | None]:
    """
    三态读取系统运行参数：
    - ('ok', cfg): DB 中存在合法配置（source='db'）；
    - ('not_found', cfg): DB 中无覆盖记录，返回环境变量/默认兜底配置（source='env'|'default'）；
    - ('error', None): DB 不可达、缺表、连接异常或 JSON/字段损坏。
    """
    status, cfg, _reason = read_runtime_settings_state_detail(db_path=db_path)
    return status, cfg


def save_runtime_settings(payload: dict[str, Any], db_path: Path | None = None) -> dict[str, Any]:
    validated = validate_runtime_settings_payload(payload)
    resolved = resolve_db_path(db_path)

    try:
        with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
            row = conn.execute(
                select(app_settings.c.updated_at).where(app_settings.c.key == RUNTIME_SETTINGS_KEY)
            ).first()
            prev_updated_at = str(row[0]) if row and row[0] is not None else None
            now_iso = _next_monotonic_iso(prev_updated_at)

            stmt = dialect_insert(conn, app_settings).values(
                key=RUNTIME_SETTINGS_KEY,
                value_json=json.dumps(validated, ensure_ascii=False),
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
    except AdminValidationError:
        raise
    except SQLAlchemyError as exc:
        logger.warning("保存系统运行参数写入数据库失败: %s", type(exc).__name__)
        raise AdminStorageError("保存系统运行参数失败，请检查数据库连接后重试") from None
    except Exception as exc:
        logger.warning("保存系统运行参数发生存储异常: %s", type(exc).__name__)
        raise AdminStorageError("保存系统运行参数失败，请检查数据库连接后重试") from None

    api_cache.clear()
    return {
        "median_window_days": int(validated["median_window_days"]),
        "rss_url": str(validated["rss_url"]),
        "display_timezone": str(validated["display_timezone"]),
        "session_ttl_hours": int(validated["session_ttl_hours"]),
        "source": "db",
        "env_defaults": _get_env_runtime_defaults(),
        "updated_at": now_iso,
    }


def reset_runtime_settings(db_path: Path | None = None) -> dict[str, Any]:
    resolved = resolve_db_path(db_path)
    try:
        with get_write_conn(db_path=resolved, lock_id=ADVISORY_LOCK_ADMIN) as conn:
            conn.execute(delete(app_settings).where(app_settings.c.key == RUNTIME_SETTINGS_KEY))
    except SQLAlchemyError as exc:
        logger.warning("重置系统运行参数写入数据库失败: %s", type(exc).__name__)
        raise AdminStorageError("重置系统运行参数失败，请检查数据库连接后重试") from None
    except Exception as exc:
        logger.warning("重置系统运行参数发生存储异常: %s", type(exc).__name__)
        raise AdminStorageError("重置系统运行参数失败，请检查数据库连接后重试") from None

    api_cache.clear()
    return _build_default_runtime_settings()


def _resolve_tz_from_name(tz_name: str | None) -> tzinfo:
    if tz_name:
        try:
            return ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, ValueError, KeyError, OSError):
            logger.warning("热配置时区 %r 不可用，回退默认展示时区", tz_name)
    return get_display_timezone()


def _build_effective_runtime_bundle(db_cfg: dict[str, Any] | None) -> dict[str, Any]:
    if db_cfg is not None:
        tz_obj = _resolve_tz_from_name(str(db_cfg["display_timezone"]))
        return {
            "median_window_days": int(db_cfg["median_window_days"]),
            "rss_url": str(db_cfg["rss_url"]),
            "display_timezone": get_display_timezone_name(tz_obj),
            "display_tz": tz_obj,
            "session_ttl_hours": int(db_cfg["session_ttl_hours"]),
            "source": "db",
        }
    tz_obj = get_display_timezone()
    return {
        "median_window_days": get_median_window_days(),
        "rss_url": get_rss_url() or DEFAULT_RSS_URL,
        "display_timezone": get_display_timezone_name(tz_obj),
        "display_tz": tz_obj,
        "session_ttl_hours": get_session_ttl_hours(),
        "source": "env" if _has_env_runtime_override() else "default",
    }


def get_effective_runtime_settings(db_path: Path | None = None) -> dict[str, Any]:
    """一次查库读取生效的 4 项运行参数及已构造的 display_tz 对象（异常/无记录安全回退 config.py）。"""
    state, cfg = read_runtime_settings_state(db_path=db_path)
    if state == "ok" and cfg is not None:
        return _build_effective_runtime_bundle(cfg)
    return _build_effective_runtime_bundle(None)


def get_effective_runtime_settings_from_conn(conn: Connection) -> dict[str, Any]:
    """
    在已有数据库连接上直接读取生效的 4 项运行参数（免新建连接且精准命中独立测试库）：
    - 若 conn 已失效则直接抛出 OperationalError，不吞断连异常；
    - 若当前处于事务中（conn.in_transaction()），通过 begin_nested() Savepoint 隔离查询，
      避免 PostgreSQL 在 app_settings 缺表等 SQL 错误时把整个外层事务标记为 aborted。
    """
    if getattr(conn, "invalidated", False):
        raise OperationalError("SELECT app_settings", {}, RuntimeError("database connection invalidated"))
    try:
        stmt = select(app_settings.c.value_json).where(app_settings.c.key == RUNTIME_SETTINGS_KEY)
        if conn.in_transaction():
            with conn.begin_nested():
                row = conn.execute(stmt).mappings().first()
        else:
            row = conn.execute(stmt).mappings().first()
        if row:
            status, parsed = _parse_runtime_settings_json(row["value_json"])
            if status == "ok" and parsed is not None:
                return _build_effective_runtime_bundle(parsed)
    except SQLAlchemyError as exc:
        if getattr(conn, "invalidated", False) or getattr(exc, "connection_invalidated", False):
            raise
        if _is_missing_table_error(exc):
            logger.warning("从连接读取 app_settings[%s] 缺表，已回滚 Savepoint 并回退默认配置", RUNTIME_SETTINGS_KEY)
        else:
            logger.warning(
                "从连接读取 app_settings[%s] 异常，回退默认配置: %s",
                RUNTIME_SETTINGS_KEY,
                type(exc).__name__,
            )
    except Exception as exc:
        if getattr(conn, "invalidated", False):
            raise
        logger.warning(
            "从连接读取 app_settings[%s] 未知异常，回退默认配置: %s",
            RUNTIME_SETTINGS_KEY,
            type(exc).__name__,
        )
    return _build_effective_runtime_bundle(None)


def get_effective_median_window_days(db_path: Path | None = None) -> int:
    return int(get_effective_runtime_settings(db_path=db_path)["median_window_days"])


def get_effective_rss_url(db_path: Path | None = None) -> str:
    return str(get_effective_runtime_settings(db_path=db_path)["rss_url"])


def get_effective_display_timezone(db_path: Path | None = None) -> tzinfo:
    return get_effective_runtime_settings(db_path=db_path)["display_tz"]


def get_effective_display_timezone_name(tz: tzinfo | None = None, db_path: Path | None = None) -> str:
    if tz is not None:
        return get_display_timezone_name(tz)
    return str(get_effective_runtime_settings(db_path=db_path)["display_timezone"])


def get_effective_session_ttl_hours(db_path: Path | None = None) -> int:
    return int(get_effective_runtime_settings(db_path=db_path)["session_ttl_hours"])
