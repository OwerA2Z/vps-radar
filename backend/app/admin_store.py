from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timedelta, timezone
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
from typing import Any, Iterator
from urllib.parse import urlsplit

import httpx
from sqlalchemy import delete, func, literal, select, update
from sqlalchemy.engine import Connection, URL
from sqlalchemy.exc import SQLAlchemyError

from app.cache import api_cache
from app.config import VENDORS_PATH, get_database_url_obj, get_llm_config
from app.db import (
    ADVISORY_LOCK_ADMIN,
    app_settings,
    dialect_insert,
    get_conn,
    get_engine,
    get_write_conn,
    vendor_catalog,
)

logger = logging.getLogger(__name__)

AI_SETTINGS_KEY = "llm_config"
VENDOR_SEEDED_KEY = "vendor_catalog_seeded"
VENDOR_REVISION_KEY = "vendor_catalog_revision"
OPS_STATE_KEY_PREFIX = "ops_state:"
VALID_OP_NAMES = ("sync", "reparse")
DEFAULT_OP_LEASE_SECONDS = 120
OP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
MAX_RECENT_OPS = 20

MAX_AI_TEST_RESPONSE_BYTES = 65536
MAX_AI_REFINE_RESPONSE_BYTES = 131072
MAX_REGEX_BRACE_UPPER = 16
MAX_REGEX_UNCERTAIN_REPEATS = 2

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


class AdminValidationError(ValueError):
    """管理后台输入校验失败（映射为 HTTP 422）。"""


class AdminNotFoundError(ValueError):
    """管理后台目标资源不存在（映射为 HTTP 404）。"""


class AdminConflictError(ValueError):
    """管理后台资源冲突（映射为 HTTP 409）。"""


class AIOutboundError(RuntimeError):
    """AI 出站请求失败的结构化异常（仅携带本地固定安全错误文案）。"""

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
    """返回数据库目标缓存键，以及若为本地 SQLite 文件且尚未创建则返回 missing=True。"""
    target: URL | str = get_database_url_obj(db_path)
    cache_key = target.render_as_string(hide_password=False) if isinstance(target, URL) else str(target)
    is_sqlite = (
        target.drivername.startswith("sqlite")
        if isinstance(target, URL)
        else cache_key.startswith("sqlite:///")
    )
    if is_sqlite and cache_key.startswith("sqlite:///"):
        file_str = cache_key[len("sqlite:///") :]
        if file_str != ":memory:" and not Path(file_str).exists():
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
) -> dict[str, Any]:
    """
    统一构造 OpenAI 兼容 /chat/completions 请求体：
    - OpenAI o 系列使用 max_completion_tokens 且省略 temperature；
    - OpenAI 新代推理兼容模型（gpt-5* / gpt-6* 如 gpt-6-luna）显式设 reasoning_effort='none'、
      使用 max_completion_tokens 且省略 temperature；
    - 其他推理模型省略 temperature；常规非推理模型保留 temperature；
    - DeepSeek 官方域名（api.deepseek.com）调用 deepseek-flash / deepseek-v4-* 时显式关闭 thinking 提速。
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


def _resolve_and_verify_ai_host(hostname: str, port: int, *, allow_private: bool) -> None:
    """发送前对 hostname 执行 DNS 解析，校验全部解析出的 IP 均非受限私网/环回/链路本地/保留/CGNAT 地址。"""
    if _is_private_or_local_host(hostname):
        if not allow_private:
            raise AIOutboundError("private_ip", "目标地址属于受限内网或本机地址，已拒绝出站")
        return

    if allow_private:
        return

    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise AIOutboundError("dns_failed", "目标域名解析失败") from exc

    resolved_ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr and len(sockaddr) >= 1 and isinstance(sockaddr[0], str):
            resolved_ips.append(sockaddr[0])

    if not resolved_ips:
        raise AIOutboundError("dns_failed", "目标域名解析失败")

    for ip_str in resolved_ips:
        if _is_private_or_local_host(ip_str):
            raise AIOutboundError("private_ip", "目标域名解析到受限内网或本机地址，已拒绝出站")


def post_ai_chat_completion(
    *,
    base_url: str,
    api_key: str,
    payload: dict[str, Any],
    timeout_seconds: float,
    max_bytes: int = MAX_AI_REFINE_RESPONSE_BYTES,
) -> tuple[dict[str, Any], int]:
    """
    统一 AI 出站安全发送器（供连通性测试与解析提纯共用）：
    1. 统一执行 validate_ai_base_url 出站策略校验；
    2. 发送前通过 socket.getaddrinfo 解析并校验全部目标 IP（除非 LLM_ALLOW_PRIVATE_URLS=1）；
    3. 使用 client.stream("POST", ...) 流式读取，严格强制端到端总超时与响应体字节上限。
    """
    validated_url = validate_ai_base_url(base_url)
    if not validated_url:
        raise AdminValidationError("base_url 不能为空")

    parsed = urlsplit(validated_url)
    hostname = parsed.hostname or ""
    port = parsed.port if parsed.port is not None else (443 if parsed.scheme.lower() == "https" else 80)
    allow_private = _env_flag("LLM_ALLOW_PRIVATE_URLS")

    t0 = time.monotonic()
    _resolve_and_verify_ai_host(hostname, port, allow_private=allow_private)

    url = f"{validated_url.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        from app.parser import _get_llm_client

        client = _get_llm_client()
        timeout_obj = httpx.Timeout(timeout_seconds)
        with client.stream(
            "POST",
            url,
            headers=headers,
            json=payload,
            timeout=timeout_obj,
        ) as resp:
            status_code = int(resp.status_code)
            elapsed = time.monotonic() - t0
            latency_ms = int(round(elapsed * 1000))
            if elapsed > timeout_seconds:
                raise AIOutboundError("timeout", "请求超时", latency_ms=latency_ms)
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
            "source": "error",
            "updated_at": None,
        }

    db_base_url = str((db_cfg or {}).get("base_url") or "").strip().rstrip("/")
    db_api_key = str((db_cfg or {}).get("api_key") or "").strip()
    db_model = str((db_cfg or {}).get("model") or "").strip()
    db_timeout = (db_cfg or {}).get("timeout_seconds")
    db_enabled = (db_cfg or {}).get("enabled") if db_cfg is not None else None
    db_key_cleared = bool((db_cfg or {}).get("api_key_cleared", False))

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

    raw_api_key = payload.get("api_key")
    new_api_key: str | None = None
    if raw_api_key is not None:
        cleaned_key = _validate_text(raw_api_key, "api_key", required=False, max_len=512)
        if cleaned_key:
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

        existing_db_key = str(existing_db.get("api_key") or "").strip()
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
            "api_key": saved_key,
            "api_key_cleared": saved_key_cleared,
            "model": model,
            "timeout_seconds": timeout_seconds,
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

    # 事务提交后重置 LLM 连接池并清理 API 缓存
    from app.parser import close_llm_client

    close_llm_client()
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


# ==================== VPS 厂家与机型词典读写 ====================


def invalidate_vendor_catalog_cache() -> None:
    with _CATALOG_CACHE_LOCK:
        _CATALOG_CACHE.clear()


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


def _build_single_sql_catalog_stmt(include_disabled: bool):
    """
    构造单条 SQL 语句同时读取 revision、seeded 标记、总行数与 vendor_catalog 数据行：
    - 使用 SELECT 1 单行锚点 LEFT OUTER JOIN vendor_catalog，空目录时也稳定返回 1 行含准确 revision 的哨兵行；
    - 确保在 PostgreSQL 默认 READ COMMITTED 下 revision 与目录数据严格来自同一条语句的单一快照。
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
    total_cnt_subq = select(func.count()).select_from(vendor_catalog).scalar_subquery()
    anchor = select(literal(1).label("_anchor")).subquery()
    join_cond = literal(True) if include_disabled else (vendor_catalog.c.enabled == 1)

    return (
        select(
            rev_subq.label("rev_val"),
            seeded_subq.label("seeded_key"),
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


def _parse_single_sql_catalog_rows(rows: list[Any]) -> tuple[int, dict[str, Any]]:
    if not rows:
        return 0, _fallback_default_catalog()

    first = rows[0]
    rev_raw = first["rev_val"]
    is_seeded = first["seeded_key"] is not None
    total_cnt = int(first["total_cnt"] or 0)
    revision = 0
    if rev_raw is not None:
        try:
            revision = int(json.loads(str(rev_raw)))
        except (ValueError, TypeError, json.JSONDecodeError):
            revision = 0

    vendor_rows = [r for r in rows if r["vendor_id"] is not None]
    if not vendor_rows and not is_seeded and revision == 0 and total_cnt == 0:
        return 0, _fallback_default_catalog()

    raw_default = _load_default_vendors_raw()
    catalog = {
        "vendors": [_row_to_vendor_dict(r) for r in vendor_rows],
        "non_vps_keywords": list(raw_default.get("non_vps_keywords", [])),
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
