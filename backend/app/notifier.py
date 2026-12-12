from __future__ import annotations

import base64
from contextlib import nullcontext
from statistics import median
import math
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit
import uuid

import httpx
from sqlalchemy import and_, case, desc, func, or_, select, update

from app.admin_store import (
    AdminValidationError,
    NotifyOutboundError,
    VALID_NOTIFY_CHANNELS,
    get_effective_display_timezone,
    get_effective_notify_config,
    merge_notify_channel_config,
    resolve_and_verify_notify_host,
    validate_notify_url,
)
from app.config import get_notify_allow_private_urls
from app.parser import is_open_trade
from app.db import (
    ADVISORY_LOCK_ANALYTICS_REAL,
    ADVISORY_LOCK_NOTIFY,
    alert_deliveries,
    owned_assets,
    alerts,
    dialect_insert,
    get_engine,
    get_write_conn,
    raw_posts,
    trade_records,
    watchlist,
)

# 强制静默 httpx / httpcore 的 INFO 请求日志，杜绝 Telegram Bot Token / Bark Key / Webhook Query Token 写入日志
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

NOTIFY_HTTP_TIMEOUT_SECONDS = 8.0
NOTIFY_TOTAL_TIMEOUT_SECONDS = 15.0
MAX_NOTIFY_RESPONSE_BYTES = 16384
MAX_PINNED_IP_ATTEMPTS = 3
_NOTIFY_IO_SEMAPHORE = threading.BoundedSemaphore(32)
PENDING_STALE_SECONDS = 300
RETRY_BACKOFF_SECONDS: tuple[int, ...] = (120, 600, 1800)  # 2 分钟 / 10 分钟 / 30 分钟，最多重试 3 次
MAX_TOTAL_ATTEMPTS = len(RETRY_BACKOFF_SECONDS) + 1  # 首次投递 1 次 + 最多重试 3 次 = 4 次
EXHAUSTED_PENDING_ERROR_MESSAGE = "投递中断或超时，已达最大重试次数"
CLOSED_POST_CANCEL_ERROR_MESSAGE = "帖子已完结，自动取消补发"
STALE_ALERT_CANCEL_ERROR_MESSAGE = "原预警或交易记录已失效，自动取消补发"

_SEVERITY_RANK: dict[str, int] = {
    "info": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
}

_ALERT_TYPE_ALIASES: dict[str, str] = {
    "high_freq": "high_freq_trader",
}

_ALERT_TYPE_LABELS: dict[str, str] = {
    "bargain_drop": "低价漏油",
    "price_spike": "高溢价偏离",
    "flip_loop": "低收高出闭环",
    "high_freq_trader": "高频出货",
    "custom_subscription": "自定义订阅",
    "summary": "批量汇总",
    "digest": "行情简报",
    "test": "通道测试",
}

_SEVERITY_LABELS: dict[str, str] = {
    "high": "高危",
    "medium": "中危",
    "low": "低优",
    "info": "提示",
}


def _now_utc(now_dt: datetime | None = None) -> datetime:
    ref = now_dt if now_dt is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        return ref.replace(tzinfo=timezone.utc)
    return ref.astimezone(timezone.utc)


def _now_iso(now_dt: datetime | None = None) -> str:
    return _now_utc(now_dt).isoformat()


def _parse_utc_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    cleaned = raw.strip()
    if cleaned.endswith("Z") or cleaned.endswith("z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_feishu_sign(timestamp: str, secret: str) -> str:
    """按飞书自定义机器人签名规范计算 HMAC-SHA256 Base64 签名。"""
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
    return base64.b64encode(hmac_code).decode("utf-8")


def _parse_hhmm_minutes(hhmm: str) -> int | None:
    try:
        h_str, m_str = hhmm.strip().split(":", 1)
        h, m = int(h_str), int(m_str)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h * 60 + m
    except (ValueError, AttributeError):
        pass
    return None


def is_in_quiet_hours(
    rules: dict[str, Any],
    now_dt: datetime | None = None,
    db_path: Path | None = None,
) -> bool:
    if not rules.get("quiet_hours_enabled"):
        return False
    start_min = _parse_hhmm_minutes(str(rules.get("quiet_hours_start") or "23:00"))
    end_min = _parse_hhmm_minutes(str(rules.get("quiet_hours_end") or "08:00"))
    if start_min is None or end_min is None or start_min == end_min:
        return False

    tz = get_effective_display_timezone(db_path=db_path)
    local_dt = _now_utc(now_dt).astimezone(tz)
    cur_min = local_dt.hour * 60 + local_dt.minute

    if start_min < end_min:
        return start_min <= cur_min < end_min
    return cur_min >= start_min or cur_min < end_min


def _severity_passes(alert_severity: str, min_severity: str) -> bool:
    a_rank = _SEVERITY_RANK.get((alert_severity or "info").lower(), 0)
    m_rank = _SEVERITY_RANK.get((min_severity or "info").lower(), 0)
    return a_rank >= m_rank


def _extract_alert_link(alert: dict[str, Any]) -> str:
    detail = alert.get("detail")
    if not isinstance(detail, dict):
        return ""
    for key in ("post_link", "sell_link", "buy_link", "link"):
        val = detail.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _format_plain_text(item: dict[str, Any]) -> str:
    sev = _SEVERITY_LABELS.get(str(item.get("severity") or "info").lower(), "提示")
    atype = _ALERT_TYPE_LABELS.get(str(item.get("alert_type") or ""), str(item.get("alert_type") or "提醒"))
    lines = [
        f"[{sev} · {atype}] {item.get('title') or 'VPS Radar 提醒'}",
    ]
    summary = str(item.get("summary") or "").strip()
    if summary:
        lines.append(summary)
    link = str(item.get("link") or "").strip()
    if link:
        lines.append(f"原帖：{link}")
    return "\n".join(lines)


def _format_host_header(hostname: str, port: int | None) -> str:
    host_fmt = f"[{hostname}]" if ":" in hostname else hostname
    if port is None:
        return host_fmt
    return f"{host_fmt}:{port}"


def _encode_sni_hostname(hostname: str) -> str:
    try:
        return hostname.encode("idna").decode("ascii")
    except UnicodeError:
        return hostname


def _run_with_deadline(
    fn: Callable[[threading.Event], Any],
    *,
    deadline: float,
    t0: float,
    timeout_message: str,
    on_timeout: Callable[[], None] | None = None,
) -> Any:
    """在有界后台守护线程中执行可能阻塞的 DNS/HTTP 步骤，确保调用方按剩余总预算准时返回超时。"""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        raise NotifyOutboundError("timeout", timeout_message, latency_ms=latency_ms)

    if not _NOTIFY_IO_SEMAPHORE.acquire(timeout=remaining):
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        raise NotifyOutboundError("timeout", timeout_message, latency_ms=latency_ms)

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        _NOTIFY_IO_SEMAPHORE.release()
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        raise NotifyOutboundError("timeout", timeout_message, latency_ms=latency_ms)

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
            _NOTIFY_IO_SEMAPHORE.release()

    th = threading.Thread(target=_worker, name="notify-io-guard", daemon=True)
    th.start()

    finished = done.wait(timeout=max(0.0, deadline - time.monotonic()))
    if not finished:
        aborted.set()
        if on_timeout is not None:
            try:
                on_timeout()
            except Exception:
                pass
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        raise NotifyOutboundError("timeout", timeout_message, latency_ms=latency_ms)

    if exc_box:
        raise exc_box[0]
    return result_box[0]


def _post_notify_json(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    allow_private: bool = False,
    allow_query: bool = True,
    timeout_seconds: float = NOTIFY_HTTP_TIMEOUT_SECONDS,
    total_timeout_seconds: float = NOTIFY_TOTAL_TIMEOUT_SECONDS,
) -> tuple[int, bytes, int]:
    """
    受控安全出站推送 HTTP POST（生产分发与草稿测试共用）：
    - 从入口（DNS 解析前）起算 15 秒全链路总预算，覆盖 DNS、建连、响应头与读流，超预算准时返回超时并关闭晚到响应；
    - 校验 URL 合法性与私网策略；
    - 解析并校验目标全部 IP，随后直接向已验 IP 建立连接，同时保留原始 Host 头与 TLS SNI（严格证书主机名校验）；
    - 显式设置 trust_env=False 禁用系统环境代理，follow_redirects=False 禁止重定向，响应体最多读取 16KB；
    - 严禁在异常或日志中暴露完整目标 URL 或凭据。
    """
    t0 = time.monotonic()
    eff_total_timeout = max(0.01, float(total_timeout_seconds))
    deadline = t0 + eff_total_timeout

    validated_url = validate_notify_url(
        url,
        allow_private=allow_private,
        allow_query=allow_query,
        verify_dns=False,
        field_name="notify_url",
    )
    if not validated_url:
        raise AdminValidationError("推送目标 URL 不能为空")

    parsed = urlsplit(validated_url)
    scheme = (parsed.scheme or "").lower()
    original_host = (parsed.hostname or "").strip()
    explicit_port = parsed.port
    effective_port = explicit_port if explicit_port is not None else (443 if scheme == "https" else 80)

    verified_ips = _run_with_deadline(
        lambda _aborted: resolve_and_verify_notify_host(
            original_host,
            effective_port,
            allow_private=allow_private,
        ),
        deadline=deadline,
        t0=t0,
        timeout_message="推送 DNS 解析超过总耗时上限",
    )
    if time.monotonic() > deadline:
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        raise NotifyOutboundError("timeout", "推送请求超过总耗时上限", latency_ms=latency_ms)

    path_part = parsed.path or "/"
    query_part = f"?{parsed.query}" if parsed.query else ""
    port_part = f":{explicit_port}" if explicit_port is not None else ""
    host_header = _format_host_header(original_host, explicit_port)

    req_headers: dict[str, str] = {
        "Host": host_header,
        "Content-Type": "application/json",
    }
    if headers:
        for k, v in headers.items():
            if k.lower() != "host":
                req_headers[k] = v

    extensions: dict[str, Any] = {}
    if scheme == "https":
        extensions["sni_hostname"] = _encode_sni_hostname(original_host)

    last_connect_exc: Exception | None = None
    candidates = verified_ips[:MAX_PINNED_IP_ATTEMPTS]

    try:
        for idx, target_ip in enumerate(candidates):
            remaining_sec = deadline - time.monotonic()
            if remaining_sec <= 0:
                latency_ms = int(round((time.monotonic() - t0) * 1000))
                raise NotifyOutboundError("timeout", "推送请求超过总耗时上限", latency_ms=latency_ms)
            step_timeout = min(float(timeout_seconds), remaining_sec)
            ip_host = f"[{target_ip}]" if ":" in target_ip else target_ip
            pinned_url = f"{scheme}://{ip_host}{port_part}{path_part}{query_part}"

            active_resp: list[httpx.Response] = []
            close_lock = threading.Lock()

            def _cleanup_on_timeout() -> None:
                with close_lock:
                    resp_ref = active_resp[0] if active_resp else None
                if resp_ref is not None:
                    try:
                        resp_ref.close()
                    except Exception:
                        pass

            def _do_ip_request(aborted: threading.Event) -> tuple[int, bytes]:
                with httpx.Client(
                    timeout=httpx.Timeout(
                        step_timeout,
                        connect=step_timeout,
                        read=step_timeout,
                        write=step_timeout,
                        pool=step_timeout,
                    ),
                    follow_redirects=False,
                    trust_env=False,
                    verify=True,
                ) as client:
                    req = client.build_request(
                        "POST",
                        pinned_url,
                        headers=req_headers,
                        json=payload,
                        extensions=extensions,
                    )
                    resp = client.send(req, stream=True)
                    with close_lock:
                        active_resp.append(resp)
                    try:
                        # 收到响应头后立即校验总 deadline / 中止标记（拦截晚到空 204 等无正文响应）
                        if aborted.is_set() or time.monotonic() > deadline:
                            latency_ms = int(round((time.monotonic() - t0) * 1000))
                            raise NotifyOutboundError("timeout", "推送响应超过总耗时上限", latency_ms=latency_ms)
                        status_code_local = int(resp.status_code)
                        chunks_local: list[bytes] = []
                        total = 0
                        for chunk in resp.iter_bytes():
                            if aborted.is_set() or time.monotonic() > deadline:
                                latency_ms = int(round((time.monotonic() - t0) * 1000))
                                raise NotifyOutboundError("timeout", "推送响应读取超过总超时上限", latency_ms=latency_ms)
                            if not chunk:
                                continue
                            remaining = MAX_NOTIFY_RESPONSE_BYTES - total
                            if remaining <= 0:
                                break
                            if len(chunk) > remaining:
                                chunks_local.append(chunk[:remaining])
                                total += remaining
                                break
                            chunks_local.append(chunk)
                            total += len(chunk)
                        if aborted.is_set() or time.monotonic() > deadline:
                            latency_ms = int(round((time.monotonic() - t0) * 1000))
                            raise NotifyOutboundError("timeout", "推送响应读取超过总超时上限", latency_ms=latency_ms)
                        return status_code_local, b"".join(chunks_local)
                    finally:
                        resp.close()

            try:
                status_code, body_bytes = _run_with_deadline(
                    _do_ip_request,
                    deadline=deadline,
                    t0=t0,
                    timeout_message="推送响应超过总耗时上限",
                    on_timeout=_cleanup_on_timeout,
                )
                latency_ms = int(round((time.monotonic() - t0) * 1000))
                if 300 <= status_code < 400:
                    raise NotifyOutboundError(
                        "redirect_blocked",
                        f"目标地址返回重定向 (HTTP {status_code})，已拒绝跟随",
                        status_code=status_code,
                        latency_ms=latency_ms,
                    )
                return status_code, body_bytes, latency_ms
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                last_connect_exc = exc
                if idx + 1 < len(candidates) and time.monotonic() < deadline:
                    continue
                raise
    except (AdminValidationError, NotifyOutboundError):
        raise
    except httpx.TimeoutException as exc:
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        raise NotifyOutboundError("timeout", "推送请求超时", latency_ms=latency_ms) from exc
    except httpx.TransportError as exc:
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        raise NotifyOutboundError("network", "推送网络连接失败", latency_ms=latency_ms) from exc
    except Exception as exc:
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        raise NotifyOutboundError("unknown", "推送请求发生内部异常", latency_ms=latency_ms) from exc

    latency_ms = int(round((time.monotonic() - t0) * 1000))
    raise NotifyOutboundError("network", "推送网络连接失败", latency_ms=latency_ms) from last_connect_exc


def _send_telegram(ch_cfg: dict[str, Any], item: dict[str, Any], *, allow_private: bool) -> int:
    api_base = str(ch_cfg.get("api_base") or "https://api.telegram.org").rstrip("/")
    bot_token = str(ch_cfg.get("bot_token") or "").strip()
    chat_id = str(ch_cfg.get("chat_id") or "").strip()
    if not bot_token or not chat_id:
        raise NotifyOutboundError("config_incomplete", "Telegram 缺少 Bot Token 或 Chat ID")

    url = f"{api_base}/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": _format_plain_text(item)[:4000],
        "disable_web_page_preview": True,
    }
    status_code, body, latency_ms = _post_notify_json(
        url, payload, allow_private=allow_private, allow_query=False
    )
    if status_code != 200:
        raise NotifyOutboundError(
            "http_error", f"Telegram 上游返回 HTTP {status_code}", status_code=status_code, latency_ms=latency_ms
        )
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise NotifyOutboundError("invalid_json", "Telegram 返回非 JSON 响应", latency_ms=latency_ms) from exc
    if not isinstance(data, dict) or not data.get("ok"):
        raise NotifyOutboundError("api_error", "Telegram 接口返回业务错误，请检查 Bot Token 与 Chat ID", latency_ms=latency_ms)
    return latency_ms


def _send_bark(ch_cfg: dict[str, Any], item: dict[str, Any], *, allow_private: bool) -> int:
    server_url = str(ch_cfg.get("server_url") or "https://api.day.app").rstrip("/")
    device_key = str(ch_cfg.get("device_key") or "").strip()
    if not server_url or not device_key:
        raise NotifyOutboundError("config_incomplete", "Bark 缺少 Server URL 或 Device Key")

    url = f"{server_url}/{device_key}"
    payload: dict[str, Any] = {
        "title": str(item.get("title") or "VPS Radar 提醒")[:120],
        "body": str(item.get("summary") or _format_plain_text(item))[:500],
    }
    group = str(ch_cfg.get("group") or "").strip()
    if group:
        payload["group"] = group
    sound = str(ch_cfg.get("sound") or "").strip()
    if sound:
        payload["sound"] = sound
    link = str(item.get("link") or "").strip()
    if link:
        payload["url"] = link

    status_code, body, latency_ms = _post_notify_json(
        url, payload, allow_private=allow_private, allow_query=False
    )
    if status_code < 200 or status_code >= 300:
        raise NotifyOutboundError(
            "http_error", f"Bark 上游返回 HTTP {status_code}", status_code=status_code, latency_ms=latency_ms
        )
    if body:
        try:
            data = json.loads(body.decode("utf-8", errors="replace"))
            if isinstance(data, dict) and "code" in data and int(data["code"]) != 200:
                raise NotifyOutboundError("api_error", "Bark 接口返回业务错误，请检查 Device Key 与服务端配置", latency_ms=latency_ms)
        except (json.JSONDecodeError, ValueError, TypeError):
            pass
    return latency_ms


def _send_feishu(ch_cfg: dict[str, Any], item: dict[str, Any], *, allow_private: bool) -> int:
    webhook_url = str(ch_cfg.get("webhook_url") or "").strip()
    secret = str(ch_cfg.get("secret") or "").strip()
    if not webhook_url:
        raise NotifyOutboundError("config_incomplete", "飞书缺少 Webhook URL")

    sev = str(item.get("severity") or "info").lower()
    template = "red" if sev == "high" else ("orange" if sev == "medium" else "blue")
    content_lines = [str(item.get("summary") or "")]
    link = str(item.get("link") or "").strip()
    if link:
        content_lines.append(f"[查看原帖]({link})")

    payload: dict[str, Any] = {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": str(item.get("title") or "VPS Radar 提醒")[:120],
                },
                "template": template,
            },
            "elements": [
                {
                    "tag": "markdown",
                    "content": ("\n\n".join(line for line in content_lines if line))[:3800],
                }
            ],
        },
    }
    if secret:
        ts = str(int(time.time()))
        payload["timestamp"] = ts
        payload["sign"] = compute_feishu_sign(ts, secret)

    status_code, body, latency_ms = _post_notify_json(
        webhook_url, payload, allow_private=allow_private, allow_query=True
    )
    if status_code < 200 or status_code >= 300:
        raise NotifyOutboundError(
            "http_error", f"飞书上游返回 HTTP {status_code}", status_code=status_code, latency_ms=latency_ms
        )
    if body:
        try:
            data = json.loads(body.decode("utf-8", errors="replace"))
            if isinstance(data, dict):
                code = data.get("code")
                status_c = data.get("StatusCode")
                if (code is not None and int(code) != 0) or (status_c is not None and int(status_c) != 0):
                    raise NotifyOutboundError(
                        "api_error",
                        "飞书机器人接口返回业务错误，请检查 Webhook 与签名密钥",
                        latency_ms=latency_ms,
                    )
        except (json.JSONDecodeError, ValueError, TypeError):
            pass
    return latency_ms


def _send_webhook(ch_cfg: dict[str, Any], item: dict[str, Any], *, allow_private: bool) -> int:
    url = str(ch_cfg.get("url") or "").strip()
    bearer_token = str(ch_cfg.get("bearer_token") or "").strip()
    if not url:
        raise NotifyOutboundError("config_incomplete", "Webhook 缺少目标 URL")

    headers: dict[str, str] = {}
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"

    payload = {
        "event": str(item.get("event") or "alert"),
        "alert_key": item.get("alert_key"),
        "alert_type": item.get("alert_type"),
        "severity": item.get("severity"),
        "title": item.get("title"),
        "summary": item.get("summary"),
        "sku_key": item.get("sku_key"),
        "creator": item.get("creator"),
        "link": item.get("link") or "",
        "detail": item.get("detail") if isinstance(item.get("detail"), dict) else {},
        "timestamp": item.get("created_at") or _now_iso(),
    }

    status_code, _body, latency_ms = _post_notify_json(
        url, payload, headers=headers, allow_private=allow_private, allow_query=True
    )
    if status_code < 200 or status_code >= 300:
        raise NotifyOutboundError(
            "http_error", f"Webhook 上游返回 HTTP {status_code}", status_code=status_code, latency_ms=latency_ms
        )
    return latency_ms


def _send_via_channel(channel: str, ch_cfg: dict[str, Any], item: dict[str, Any], *, allow_private: bool) -> int:
    if channel == "telegram":
        return _send_telegram(ch_cfg, item, allow_private=allow_private)
    if channel == "bark":
        return _send_bark(ch_cfg, item, allow_private=allow_private)
    if channel == "feishu":
        return _send_feishu(ch_cfg, item, allow_private=allow_private)
    if channel == "webhook":
        return _send_webhook(ch_cfg, item, allow_private=allow_private)
    raise AdminValidationError(f"不支持的推送通道: {channel}")


def _is_channel_configured(channel: str, ch_cfg: dict[str, Any]) -> bool:
    if not ch_cfg.get("enabled"):
        return False
    if channel == "telegram":
        return bool(ch_cfg.get("bot_token") and ch_cfg.get("chat_id") and ch_cfg.get("api_base"))
    if channel == "bark":
        return bool(ch_cfg.get("server_url") and ch_cfg.get("device_key"))
    if channel == "feishu":
        return bool(ch_cfg.get("webhook_url"))
    if channel == "webhook":
        return bool(ch_cfg.get("url"))
    return False


def test_notify_channel(
    channel: str,
    override_config: dict[str, Any] | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """
    发送通道测试消息（支持前端未保存草稿直接测试）：
    - 与生产分发共用同一套 IP 固定 + trust_env=False 安全出站边界；
    - 合并已保存密钥时严格遵守「修改目标 URL 必须提供新密钥」安全规则；
    - 仅返回本地固定安全文案，绝不透出上游原始响应或凭据。
    """
    ch_name = str(channel or "").strip().lower()
    if ch_name not in VALID_NOTIFY_CHANNELS:
        raise AdminValidationError(f"不支持的推送通道: {channel}")

    allow_private = get_notify_allow_private_urls()
    eff = get_effective_notify_config(db_path=db_path)
    merged = merge_notify_channel_config(
        ch_name,
        override_config,
        eff["channels"][ch_name],
        allow_private=allow_private,
    )

    test_item = {
        "event": "test",
        "alert_key": f"test:{ch_name}:{int(time.time())}",
        "alert_type": "test",
        "severity": "info",
        "title": "VPS 行情雷达 · 通道测试通知",
        "summary": f"这是一条来自 VPS 行情雷达的 {ch_name} 通道连通性测试消息，收到即表示配置正常。",
        "sku_key": None,
        "creator": None,
        "link": "",
        "detail": {"channel": ch_name, "test": True},
        "created_at": _now_iso(),
    }

    try:
        latency_ms = _send_via_channel(ch_name, merged, test_item, allow_private=allow_private)
        logger.info("推送通道测试成功: channel=%s latency_ms=%s", ch_name, latency_ms)
        return {
            "ok": True,
            "channel": ch_name,
            "latency_ms": latency_ms,
            "message": "测试消息发送成功",
        }
    except AdminValidationError:
        raise
    except NotifyOutboundError as exc:
        logger.warning(
            "推送通道测试失败: channel=%s code=%s status=%s latency_ms=%s",
            ch_name,
            exc.code,
            exc.status_code,
            exc.latency_ms,
        )
        return {
            "ok": False,
            "channel": ch_name,
            "latency_ms": exc.latency_ms,
            "message": exc.message,
        }


# 避免 pytest 将导入此函数的测试模块误收集为测试用例
test_notify_channel.__test__ = False  # type: ignore[attr-defined]


def _load_watched_skus(db_path: Path | None = None) -> set[str]:
    try:
        engine = get_engine(db_path=db_path)
        with engine.connect() as conn:
            rows = conn.execute(
                select(watchlist.c.target_value).where(watchlist.c.target_type == "sku")
            ).all()
        return {str(r[0]) for r in rows if r[0]}
    except Exception:
        logger.debug("读取 watchlist 关注机型失败")
        return set()


def _load_real_sku_medians(db_path: Path | None = None) -> dict[str, tuple[float, int]]:
    try:
        from app.analyzer import _compute_sku_sell_medians

        engine = get_engine(db_path=db_path)
        with engine.connect() as conn:
            return _compute_sku_sell_medians(conn, trade_records.c.is_demo == 0)
    except Exception:
        logger.debug("读取 SKU 基准中位数失败")
        return {}


def _valid_history(prices: list[float]) -> list[float]:
    """至少五条才做稳健离群过滤；保留合理负溢价，避免单个误解析值长期压低基准。"""
    valid = [p for p in prices if math.isfinite(p)]
    if len(valid) < 5:
        return valid
    mid = median(valid)
    limit = max(30, abs(mid) * 0.8, 6 * median(abs(p - mid) for p in valid))
    return [p for p in valid if abs(p - mid) <= limit]


def _historical_lows(trades: list[dict[str, Any]], db_path: Path | None, conn=None) -> dict[str, float]:
    """仅在启用历史低价时查询本批机型。历史含完结卖单，不混入演示或同帖改价。"""
    keys = {t["sku_key"] for t in trades if t.get("sku_key") and t.get("direction") == "sell"
            and not t["sku_key"].endswith(":general") and t.get("net_premium_cny") is not None}
    if not keys:
        return {}
    c = trade_records.c
    history = {}
    with (nullcontext(conn) if conn is not None else get_engine(db_path=db_path).connect()) as conn:
        for key, pid, published, price, seller in conn.execute(
            select(c.sku_key, c.post_id, c.pub_date, c.net_premium_cny, c.creator).where(
                c.is_demo == 0, c.asset_type == "vps", c.direction == "sell",
                c.sku_key.in_(keys), c.net_premium_cny.is_not(None))
        ):
            dt = _parse_utc_iso(published)
            if dt:
                history.setdefault(key, []).append((pid, dt, price, seller.casefold()))
    lows = {}
    for tr in trades:
        published = _parse_utc_iso(tr.get("pub_date"))
        if not published or not tr.get("post_id"):
            continue
        # 每位其他卖家仅保留此前最低价，避免重复发帖凑够三个参考样本。
        sellers = {}
        owner = str(tr.get("creator") or "").casefold()
        for pid, dt, price, seller in history.get(tr.get("sku_key"), []):
            if dt < published and pid != tr["post_id"] and seller != owner and seller not in ("", "unknown"):
                sellers[seller] = min(price, sellers.get(seller, price))
        prices = _valid_history(list(sellers.values()))
        if len(prices) >= 3:
            lows[tr["post_id"]] = min(prices)
    return lows


def _match_custom_subscriptions(
    new_trades: list[dict[str, Any]],
    subscriptions: list[dict[str, Any]],
    *,
    conn=None,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    active_subs = [s for s in subscriptions if s.get("enabled")]
    if not active_subs or not new_trades:
        return []

    lows = _historical_lows(new_trades, db_path, conn) if any(s.get("historical_low") for s in active_subs) else {}
    need_watched = any(s.get("sku_key") == "watched" for s in active_subs)
    need_medians = any(s.get("min_discount_below_median_cny") is not None for s in active_subs)
    if conn is None:
        watched_skus = _load_watched_skus(db_path=db_path) if need_watched else set()
        sku_medians = _load_real_sku_medians(db_path=db_path) if need_medians else {}
    else:
        # 重试使用认领事务的同一快照，避免在持有写锁时再次建立连接。
        from app.analyzer import _compute_sku_sell_medians
        watched_skus = set(conn.scalars(select(watchlist.c.target_value).where(
            watchlist.c.target_type == "sku"))) if need_watched else set()
        sku_medians = _compute_sku_sell_medians(conn, trade_records.c.is_demo == 0) if need_medians else {}

    matched: list[dict[str, Any]] = []
    for sub in active_subs:
        sub_id = str(sub["id"])
        sub_name = str(sub["name"])
        target_sku = str(sub["sku_key"])
        target_dir = str(sub.get("direction") or "sell")
        max_prem = sub.get("max_net_premium_cny")
        min_disc = sub.get("min_discount_below_median_cny")

        for tr in new_trades:
            if not is_open_trade(tr):
                continue
            sku_key = str(tr.get("sku_key") or "")
            if not sku_key or sku_key == "unknown":
                continue

            if target_sku == "watched":
                if sku_key not in watched_skus:
                    continue
            elif target_sku != "*" and sku_key != target_sku:
                continue

            tr_dir = str(tr.get("direction") or "")
            if target_dir != "any" and tr_dir != target_dir:
                continue

            prem_raw = tr.get("net_premium_cny")
            prem = float(prem_raw) if prem_raw is not None else None

            if prem is not None and not math.isfinite(prem):
                continue
            # 订阅按帖子记录的残值和净溢价匹配；缺少必要字段时不把未知金额当作零。
            region = str(sub.get("region") or "").strip()
            if region and region.casefold() != str(tr.get("region") or "").strip().casefold():
                continue
            minimum = sub.get("min_net_premium_cny")
            if minimum is not None and (prem is None or prem < minimum):
                continue
            residual = tr.get("residual_value_cny")
            threshold = sub.get("min_residual_cny")
            if threshold is not None and (residual is None or not math.isfinite(residual) or residual < threshold):
                continue
            floor = lows.get(tr.get("post_id")) if sub.get("historical_low") else None
            if sub.get("historical_low") and (tr_dir != "sell" or floor is None or prem is None or prem > floor):
                continue
            if max_prem is not None:
                if prem is None or prem > float(max_prem):
                    continue

            discount_val: float | None = None
            median_val: float | None = None
            if min_disc is not None:
                if prem is None:
                    continue
                med_info = sku_medians.get(sku_key)
                if not med_info or med_info[1] < 2:
                    continue
                median_val = med_info[0]
                discount_val = round(median_val - prem, 2)
                if discount_val < float(min_disc):
                    continue

            post_id = str(tr.get("post_id") or "")
            if not post_id:
                continue
            sku_label = str(tr.get("sku_label") or sku_key)
            creator = str(tr.get("creator") or "unknown")
            dir_label = "卖单 Ask" if tr_dir == "sell" else ("求购 Bid" if tr_dir == "buy" else tr_dir)
            price_parts: list[str] = []
            if region:
                price_parts.append(region)
            if threshold is not None:
                price_parts.append(f"发帖残值 ¥{residual:g}")
            if floor is not None:
                price_parts.append(f"触及历史低价（此前最低 ¥{floor:g}）")
            if prem is not None:
                price_parts.append(f"净溢价 ¥{prem:g}")
            if tr.get("ask_price_cny") is not None:
                price_parts.append(f"一口价 ¥{float(tr['ask_price_cny']):.0f}")
            if discount_val is not None and median_val is not None:
                price_parts.append(f"低于中位数(¥{median_val:.0f}) ¥{discount_val:.0f}")
            price_text = " · ".join(price_parts) if price_parts else "已匹配新帖"

            matched.append(
                {
                    "event": "subscription",
                    "alert_key": f"sub:{sub_id}:post:{post_id}",
                    "alert_type": "custom_subscription",
                    "severity": "medium",
                    "post_id": post_id,
                    "sku_key": sku_key,
                    "creator": creator,
                    "title": f"订阅命中 [{sub_name}]：{sku_label}",
                    "summary": f"{creator} 发布 {dir_label}（{price_text}）· {str(tr.get('title') or '')[:80]}",
                    "link": str(tr.get("link") or ""),
                    "detail": {
                        "subscription_id": sub_id,
                        "subscription_name": sub_name,
                        "post_id": post_id,
                        "sku_key": sku_key,
                        "sku_label": sku_label,
                        "direction": tr_dir,
                        "net_premium_cny": prem,
                        "ask_price_cny": tr.get("ask_price_cny"),
                        "median_premium_cny": median_val,
                        "discount_cny": discount_val,
                        "post_link": str(tr.get("link") or ""),
                    },
                    "created_at": str(tr.get("pub_date") or _now_iso()),
                }
            )
    return matched


def _serialize_item_payload(item: dict[str, Any]) -> str:
    detail = item.get("detail") if isinstance(item.get("detail"), dict) else {}
    post_id = item.get("post_id")
    if not post_id and isinstance(detail, dict):
        post_id = detail.get("post_id")
    compact = {
        "event": str(item.get("event") or "alert"),
        "alert_key": str(item.get("alert_key") or ""),
        "alert_type": str(item.get("alert_type") or ""),
        "severity": str(item.get("severity") or "info"),
        "post_id": str(post_id) if post_id else None,
        "sku_key": item.get("sku_key"),
        "creator": item.get("creator"),
        "title": str(item.get("title") or "")[:200],
        "summary": str(item.get("summary") or "")[:600],
        "link": str(item.get("link") or "")[:500],
        "detail": detail,
        "created_at": str(item.get("created_at") or _now_iso()),
    }
    return json.dumps(compact, ensure_ascii=False)


def _extract_retry_post_id(item: dict[str, Any]) -> tuple[str | None, bool]:
    """
    提取带生命周期时效性的通知条目（价格类活跃预警 bargain_drop/price_spike 或自定义订阅）关联的 post_id，
    返回 (post_id, is_price_alert)。非时效性告警（flip_loop / high_freq_trader）返回 (None, False)。
    """
    akey = str(item.get("alert_key") or "").strip()
    atype = _ALERT_TYPE_ALIASES.get(str(item.get("alert_type") or ""), str(item.get("alert_type") or ""))
    event_type = str(item.get("event") or "")
    is_price_alert = atype in {"bargain_drop", "price_spike"} or akey.startswith(("bargain_drop:", "price_spike:"))
    is_sub = atype == "custom_subscription" or event_type == "subscription" or akey.startswith("sub:")
    if not is_price_alert and not is_sub:
        return None, False

    raw_pid = item.get("post_id")
    if not raw_pid and isinstance(item.get("detail"), dict):
        raw_pid = item["detail"].get("post_id")
    if raw_pid:
        return str(raw_pid).strip(), is_price_alert

    # 兼容历史 payload_json：从标准 alert_key 结构兜底提取 post_id
    if is_sub and ":post:" in akey:
        pid = akey.rsplit(":post:", 1)[1].strip()
        if pid:
            return pid, False
    if is_price_alert:
        parts = akey.split(":", 2)
        if len(parts) == 3 and parts[2].strip():
            return parts[2].strip(), True
    return None, is_price_alert


def _refresh_subscription(conn, item: dict[str, Any], rules: dict[str, Any]) -> bool:
    """用当前真实卖单或求购重新匹配原规则，并刷新出站正文，不重发失效报价。"""
    key = item["alert_key"]
    sub = [s for s in rules.get("custom_subscriptions", []) if key.startswith(f"sub:{s['id']}:post:")]
    pid, _ = _extract_retry_post_id(item)
    row = conn.execute(select(trade_records, raw_posts.c.title, raw_posts.c.link)
                       .select_from(trade_records.join(raw_posts, raw_posts.c.post_id == trade_records.c.post_id))
                       .where(trade_records.c.post_id == pid, trade_records.c.is_demo == 0,
                              trade_records.c.asset_type == "vps")).mappings().first()
    if not row or not sub:
        return False
    matches = _match_custom_subscriptions([dict(row)], sub, conn=conn)
    if not matches or matches[0]["alert_key"] != key:
        return False
    item.update(matches[0])
    return True


def _check_retry_item_cancellation_reason(
    rconn: Any,
    item: dict[str, Any],
) -> str | None:
    """
    重试发包前复核关联帖子是否已完结或原活跃预警已失效：
    - 若 trade_records 中该 post_id 已标记为 closed -> 返回取消原因；
    - 若原帖仍在 raw_posts 但已不再是交易帖（trade_records 已删除）-> 返回取消原因；
    - 若为价格类预警且 trade_records 存在该帖但 alerts 表中该 alert_key 已被清理 -> 返回取消原因；
    - 返回 None 表示仍然有效，允许继续重试。
    """
    post_id, is_price_alert = _extract_retry_post_id(item)
    if not post_id:
        return None

    tr_row = rconn.execute(
        select(trade_records.c.trade_status, trade_records.c.expire_date).where(trade_records.c.post_id == post_id)
    ).mappings().first()
    if tr_row is not None:
        if not is_open_trade(tr_row):
            return CLOSED_POST_CANCEL_ERROR_MESSAGE
        if is_price_alert:
            akey = str(item.get("alert_key") or "").strip()
            if akey:
                exists_alert = rconn.execute(
                    select(alerts.c.id).where(alerts.c.alert_key == akey)
                ).first()
                if exists_alert is None:
                    return STALE_ALERT_CANCEL_ERROR_MESSAGE
        return None

    raw_exists = rconn.execute(
        select(raw_posts.c.post_id).where(raw_posts.c.post_id == post_id)
    ).first()
    if raw_exists is not None:
        return STALE_ALERT_CANCEL_ERROR_MESSAGE
    return None


def _cancel_retry_row(
    channel_id: str,
    row_id: int,
    expected_status: str,
    expected_attempts: int,
    reason: str,
    *,
    expected_next_retry_at: str | None = None,
    now_dt: datetime,
    db_path: Path | None = None,
) -> bool:
    """在短写锁事务内 CAS 将已完结/失效帖子的待重试投递收敛为不可再认领的终态，绝不发包也不消耗通道预算。"""
    now_iso = now_dt.isoformat()
    conds = [
        alert_deliveries.c.id == row_id,
        alert_deliveries.c.channel_id == channel_id,
        alert_deliveries.c.status == expected_status,
        alert_deliveries.c.attempt_count == expected_attempts,
        alert_deliveries.c.attempt_count < MAX_TOTAL_ATTEMPTS,
    ]
    if expected_status == "failed":
        if expected_next_retry_at is not None:
            conds.append(alert_deliveries.c.next_retry_at == expected_next_retry_at)
        else:
            conds.append(alert_deliveries.c.next_retry_at.is_not(None))
    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_NOTIFY) as conn:
        res = conn.execute(
            update(alert_deliveries)
            .where(and_(*conds))
            .values(
                status="failed",
                attempt_count=MAX_TOTAL_ATTEMPTS,
                next_retry_at=None,
                error_message=str(reason)[:300],
                updated_at=now_iso,
            )
        )
        return int(res.rowcount or 0) > 0


def _recheck_and_claim_or_cancel_retry_row(
    channel_id: str,
    row_id: int,
    expected_status: str,
    expected_attempts: int,
    expected_next_retry_at: str | None,
    item: dict[str, Any],
    *,
    rules: dict[str, Any] | None = None,
    now_dt: datetime,
    db_path: Path | None = None,
) -> tuple[str, int | None]:
    """
    在同一个短写锁事务内按全局升序同时持有真实域分析锁（ADVISORY_LOCK_ANALYTICS_REAL）与通知锁（ADVISORY_LOCK_NOTIFY），
    原子完成以下三步（既消除同通道并发重试竞态，也消除 PostgreSQL 跨锁域采集完结与重试认领的并发间隙；
    HTTP 发送严格在事务提交释放锁之后执行）：
    1. 复核该 alert_deliveries 行当前仍处于预期的可重试状态（status / attempt_count / next_retry_at / 过期窗口）；
    2. 复核关联帖子的 trade_status 与活跃价格预警状态：
       - 若帖子已完结或预警已失效：CAS 将其收敛为终态（status='failed', attempt_count=MAX_TOTAL_ATTEMPTS,
         next_retry_at=None），彻底杜绝任何并发旧候选再次认领或发包，返回 ("cancelled", None)；
       - 若仍有效：CAS 认领为 status='pending', attempt_count=expected_attempts+1，返回 ("claimed", next_attempts)；
    3. 若已被并发线程取消/认领/发送，返回 ("skipped", None)。
    """
    if expected_attempts >= MAX_TOTAL_ATTEMPTS:
        return "skipped", None

    now_iso = now_dt.isoformat()
    with get_write_conn(
        db_path=db_path,
        lock_id=ADVISORY_LOCK_ANALYTICS_REAL,
        extra_lock_ids=(ADVISORY_LOCK_NOTIFY,),
    ) as conn:
        current = conn.execute(
            select(
                alert_deliveries.c.status,
                alert_deliveries.c.attempt_count,
                alert_deliveries.c.next_retry_at,
                alert_deliveries.c.updated_at,
                alert_deliveries.c.created_at,
            ).where(
                and_(
                    alert_deliveries.c.id == row_id,
                    alert_deliveries.c.channel_id == channel_id,
                )
            )
        ).mappings().first()
        if current is None:
            return "skipped", None

        cur_status = str(current.get("status") or "")
        cur_attempts = int(current.get("attempt_count") or 0)
        cur_next_retry = current.get("next_retry_at")
        if cur_status != expected_status or cur_attempts != expected_attempts or cur_attempts >= MAX_TOTAL_ATTEMPTS:
            return "skipped", None

        cas_conds = [
            alert_deliveries.c.id == row_id,
            alert_deliveries.c.channel_id == channel_id,
            alert_deliveries.c.status == expected_status,
            alert_deliveries.c.attempt_count == expected_attempts,
            alert_deliveries.c.attempt_count < MAX_TOTAL_ATTEMPTS,
        ]
        if expected_status == "failed":
            if cur_next_retry is None or cur_next_retry != expected_next_retry_at:
                return "skipped", None
            retry_dt = _parse_utc_iso(cur_next_retry)
            if retry_dt is None or retry_dt > now_dt:
                return "skipped", None
            cas_conds.append(alert_deliveries.c.next_retry_at == cur_next_retry)
        elif expected_status == "pending":
            prev_dt = _parse_utc_iso(current.get("updated_at")) or _parse_utc_iso(current.get("created_at"))
            if prev_dt is not None and (now_dt - prev_dt).total_seconds() < PENDING_STALE_SECONDS:
                return "skipped", None
        else:
            return "skipped", None

        # 与认领/取消处于同一写事务内复核帖子生命周期，彻底消除 TOCTOU 竞态
        cancel_reason = _check_retry_item_cancellation_reason(conn, item)
        if item["alert_key"].startswith("renew:"):
            asset = conn.execute(select(owned_assets).where(
                owned_assets.c.id == item["alert_key"].split(":")[1])).mappings().first()
            current_notice = _renewal_item(asset, now_dt) if asset else None
            if not current_notice or current_notice["alert_key"] != item["alert_key"]:
                cancel_reason = "资产已移除、已续费、已关闭提醒或提醒日期已过"
            else:
                item.update(current_notice)
        if not cancel_reason and item["alert_key"].startswith("sub:") and rules is not None:
            if not _refresh_subscription(conn, item, rules):
                cancel_reason = "订阅已停用或当前报价不再符合条件"
        if cancel_reason is not None:
            res = conn.execute(
                update(alert_deliveries)
                .where(and_(*cas_conds))
                .values(
                    status="failed",
                    attempt_count=MAX_TOTAL_ATTEMPTS,
                    next_retry_at=None,
                    error_message=str(cancel_reason)[:300],
                    updated_at=now_iso,
                )
            )
            return ("cancelled", None) if int(res.rowcount or 0) > 0 else ("skipped", None)

        next_attempts = expected_attempts + 1
        res = conn.execute(
            update(alert_deliveries)
            .where(and_(*cas_conds))
            .values(
                status="pending",
                attempt_count=next_attempts,
                payload_json=_serialize_item_payload(item),
                next_retry_at=None,
                updated_at=now_iso,
            )
        )
        if int(res.rowcount or 0) > 0:
            return "claimed", next_attempts
    return "skipped", None


def _compute_next_retry_at(attempt_count: int, ref_dt: datetime) -> str | None:
    if attempt_count <= 0:
        attempt_count = 1
    if attempt_count <= len(RETRY_BACKOFF_SECONDS):
        delay = RETRY_BACKOFF_SECONDS[attempt_count - 1]
        return (ref_dt + timedelta(seconds=delay)).isoformat()
    return None


def _prefilter_candidates_for_channel(
    channel_id: str,
    candidates: list[dict[str, Any]],
    *,
    now_dt: datetime,
    db_path: Path | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """
    发包前只读预过滤已去重/未到重试时间/活跃 pending 的候选项，不提前写入 pending 状态。
    """
    if not candidates:
        return [], 0

    candidate_keys = [it["alert_key"] for it in candidates]
    existing_by_key: dict[str, dict[str, Any]] = {}
    engine = get_engine(db_path=db_path)
    with engine.connect() as rconn:
        for i in range(0, len(candidate_keys), 500):
            chunk = candidate_keys[i : i + 500]
            rows = rconn.execute(
                select(
                    alert_deliveries.c.alert_key,
                    alert_deliveries.c.status,
                    alert_deliveries.c.attempt_count,
                    alert_deliveries.c.next_retry_at,
                    alert_deliveries.c.updated_at,
                    alert_deliveries.c.created_at,
                ).where(
                    and_(
                        alert_deliveries.c.channel_id == channel_id,
                        alert_deliveries.c.alert_key.in_(chunk),
                    )
                )
            ).mappings().all()
            for r in rows:
                existing_by_key[str(r["alert_key"])] = dict(r)

    eligible: list[dict[str, Any]] = []
    deduped = 0
    for item in candidates:
        existing = existing_by_key.get(item["alert_key"])
        if existing is None:
            eligible.append(item)
            continue

        cur_status = str(existing.get("status") or "")
        if cur_status == "sent":
            deduped += 1
            continue

        cur_attempts = int(existing.get("attempt_count") or 0)
        if cur_attempts >= MAX_TOTAL_ATTEMPTS:
            deduped += 1
            continue

        if cur_status == "pending":
            prev_dt = _parse_utc_iso(existing.get("updated_at")) or _parse_utc_iso(existing.get("created_at"))
            if prev_dt is not None and (now_dt - prev_dt).total_seconds() < PENDING_STALE_SECONDS:
                deduped += 1
                continue
            eligible.append(item)
            continue

        if cur_status == "failed":
            retry_at_dt = _parse_utc_iso(existing.get("next_retry_at"))
            if retry_at_dt is None or retry_at_dt > now_dt:
                deduped += 1
                continue
            eligible.append(item)
            continue

        deduped += 1

    return eligible, deduped


def _claim_deliveries_for_channel(
    channel_id: str,
    candidates: list[dict[str, Any]],
    *,
    now_dt: datetime,
    db_path: Path | None = None,
) -> tuple[list[tuple[dict[str, Any], int]], int]:
    """
    在短写锁事务内按需原子认领即将发送的待推送记录（status='pending'）：
    - 未存在：插入 pending (attempt_count=1)；
    - 已 sent：永不认领；
    - 已 pending：仅当未耗尽尝试次数且超时（>= PENDING_STALE_SECONDS）时允许接管重发；
    - 已 failed：仅当到达 next_retry_at 且未超过最大重试次数时认领并递增 attempt_count。
    """
    if not candidates:
        return [], 0

    now_iso = now_dt.isoformat()
    candidate_keys = [it["alert_key"] for it in candidates]
    claimed: list[tuple[dict[str, Any], int]] = []
    deduped = 0

    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_NOTIFY) as conn:
        existing_by_key: dict[str, dict[str, Any]] = {}
        for i in range(0, len(candidate_keys), 500):
            chunk = candidate_keys[i : i + 500]
            rows = conn.execute(
                select(alert_deliveries).where(
                    and_(
                        alert_deliveries.c.channel_id == channel_id,
                        alert_deliveries.c.alert_key.in_(chunk),
                    )
                )
            ).mappings().all()
            for r in rows:
                existing_by_key[str(r["alert_key"])] = dict(r)

        for item in candidates:
            akey = item["alert_key"]
            payload_str = _serialize_item_payload(item)
            existing = existing_by_key.get(akey)

            if existing is None:
                conn.execute(
                    alert_deliveries.insert().values(
                        alert_key=akey,
                        channel_id=channel_id,
                        channel_type=channel_id,
                        status="pending",
                        error_message=None,
                        attempt_count=1,
                        next_retry_at=None,
                        payload_json=payload_str,
                        created_at=now_iso,
                        updated_at=now_iso,
                    )
                )
                claimed.append((item, 1))
                continue

            cur_status = str(existing.get("status") or "")
            if cur_status == "sent":
                deduped += 1
                continue

            cur_attempts = int(existing.get("attempt_count") or 0)
            if cur_status == "pending":
                if cur_attempts >= MAX_TOTAL_ATTEMPTS:
                    deduped += 1
                    continue
                prev_dt = _parse_utc_iso(existing.get("updated_at")) or _parse_utc_iso(existing.get("created_at"))
                if prev_dt is not None and (now_dt - prev_dt).total_seconds() < PENDING_STALE_SECONDS:
                    deduped += 1
                    continue
                next_attempts = cur_attempts + 1
                res = conn.execute(
                    update(alert_deliveries)
                    .where(
                        and_(
                            alert_deliveries.c.id == existing["id"],
                            alert_deliveries.c.status == "pending",
                            alert_deliveries.c.attempt_count == cur_attempts,
                        )
                    )
                    .values(
                        status="pending",
                        attempt_count=next_attempts,
                        next_retry_at=None,
                        payload_json=payload_str,
                        updated_at=now_iso,
                    )
                )
                if int(res.rowcount or 0) > 0:
                    claimed.append((item, next_attempts))
                else:
                    deduped += 1
                continue

            if cur_status == "failed":
                if cur_attempts >= MAX_TOTAL_ATTEMPTS:
                    deduped += 1
                    continue
                cur_next_retry = existing.get("next_retry_at")
                retry_at_dt = _parse_utc_iso(cur_next_retry)
                if retry_at_dt is None or retry_at_dt > now_dt:
                    deduped += 1
                    continue
                next_attempts = cur_attempts + 1
                res = conn.execute(
                    update(alert_deliveries)
                    .where(
                        and_(
                            alert_deliveries.c.id == existing["id"],
                            alert_deliveries.c.status == "failed",
                            alert_deliveries.c.attempt_count == cur_attempts,
                            alert_deliveries.c.next_retry_at == cur_next_retry,
                        )
                    )
                    .values(
                        status="pending",
                        attempt_count=next_attempts,
                        next_retry_at=None,
                        payload_json=payload_str,
                        updated_at=now_iso,
                    )
                )
                if int(res.rowcount or 0) > 0:
                    claimed.append((item, next_attempts))
                else:
                    deduped += 1
                continue

            deduped += 1

    return claimed, deduped


def _claim_single_retry_row(
    channel_id: str,
    row_id: int,
    expected_status: str,
    expected_attempts: int,
    *,
    now_dt: datetime,
    db_path: Path | None = None,
) -> int | None:
    """
    在短写锁事务内临近发包前 CAS 认领单条待重试记录，返回认领后的 attempt_count；
    若已被并发接管或已耗尽尝试次数则返回 None。
    """
    if expected_attempts >= MAX_TOTAL_ATTEMPTS:
        return None
    next_attempts = expected_attempts + 1
    now_iso = now_dt.isoformat()
    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_NOTIFY) as conn:
        res = conn.execute(
            update(alert_deliveries)
            .where(
                and_(
                    alert_deliveries.c.id == row_id,
                    alert_deliveries.c.channel_id == channel_id,
                    alert_deliveries.c.status == expected_status,
                    alert_deliveries.c.attempt_count == expected_attempts,
                    alert_deliveries.c.attempt_count < MAX_TOTAL_ATTEMPTS,
                )
            )
            .values(
                status="pending",
                attempt_count=next_attempts,
                next_retry_at=None,
                updated_at=now_iso,
            )
        )
        if int(res.rowcount or 0) > 0:
            return next_attempts
    return None


def _sweep_exhausted_stale_pending(
    channel_id: str,
    *,
    now_dt: datetime,
    db_path: Path | None = None,
) -> int:
    """
    将已耗尽最大尝试次数且超过租约时长的卡死 pending 记录收敛为明确终态 failed，避免永久滞留 pending。
    """
    stale_cutoff_iso = (now_dt - timedelta(seconds=PENDING_STALE_SECONDS)).isoformat()
    now_iso = now_dt.isoformat()
    ts_col = func.coalesce(func.nullif(alert_deliveries.c.updated_at, ""), alert_deliveries.c.created_at)
    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_NOTIFY) as conn:
        res = conn.execute(
            update(alert_deliveries)
            .where(
                and_(
                    alert_deliveries.c.channel_id == channel_id,
                    alert_deliveries.c.status == "pending",
                    alert_deliveries.c.attempt_count >= MAX_TOTAL_ATTEMPTS,
                    ts_col <= stale_cutoff_iso,
                )
            )
            .values(
                status="failed",
                next_retry_at=None,
                error_message=EXHAUSTED_PENDING_ERROR_MESSAGE,
                updated_at=now_iso,
            )
        )
        swept = int(res.rowcount or 0)
    if swept > 0:
        logger.warning("推送通道 %s 已将 %s 条耗尽重试次数的过期 pending 记录收敛为 failed 终态", channel_id, swept)
    return swept


def _finalize_deliveries(
    channel_id: str,
    outcomes: list[dict[str, Any]],
    *,
    now_dt: datetime,
    db_path: Path | None = None,
) -> None:
    """
    在短写锁事务内按认领代次（attempt_count CAS）回写投递结果：
    - sent：仅当 status != 'sent' 且 attempt_count == claimed_attempt 时置为 sent；
    - failed：严格带 WHERE status != 'sent' AND attempt_count == claimed_attempt 保护，
      既防止晚到失败覆盖已 sent 记录，也防止超时旧代次覆盖已接管的新代次 pending。
    """
    if not outcomes:
        return

    now_iso = now_dt.isoformat()
    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_NOTIFY) as conn:
        for out in outcomes:
            akey = str(out["alert_key"])
            status = str(out["status"])
            claimed_attempt = int(out.get("attempt_count") or 1)
            if status == "sent":
                conn.execute(
                    update(alert_deliveries)
                    .where(
                        and_(
                            alert_deliveries.c.alert_key == akey,
                            alert_deliveries.c.channel_id == channel_id,
                            alert_deliveries.c.status != "sent",
                            alert_deliveries.c.attempt_count == claimed_attempt,
                        )
                    )
                    .values(
                        status="sent",
                        error_message=None,
                        next_retry_at=None,
                        updated_at=now_iso,
                    )
                )
            else:
                next_retry = _compute_next_retry_at(claimed_attempt, now_dt)
                conn.execute(
                    update(alert_deliveries)
                    .where(
                        and_(
                            alert_deliveries.c.alert_key == akey,
                            alert_deliveries.c.channel_id == channel_id,
                            alert_deliveries.c.status != "sent",
                            alert_deliveries.c.attempt_count == claimed_attempt,
                        )
                    )
                    .values(
                        status="failed",
                        error_message=str(out.get("error_message") or "推送发送失败")[:300],
                        next_retry_at=next_retry,
                        updated_at=now_iso,
                    )
                )


def _safe_error_from_exc(exc: Exception) -> tuple[str, str]:
    if isinstance(exc, NotifyOutboundError):
        return exc.code, exc.message
    if isinstance(exc, AdminValidationError):
        return "validation_blocked", "推送目标地址未通过安全校验"
    return "internal_error", "推送执行发生内部异常"


def _build_summary_item(overflow_items: list[dict[str, Any]]) -> dict[str, Any]:
    preview_lines = [f"- {it.get('title') or it.get('alert_key')}" for it in overflow_items[:5]]
    if len(overflow_items) > 5:
        preview_lines.append(f"... 共 {len(overflow_items)} 条提醒已合并")
    return {
        "event": "summary",
        "alert_key": f"summary:{overflow_items[0]['alert_key']}:{len(overflow_items)}",
        "alert_type": "summary",
        "severity": "medium",
        "sku_key": None,
        "creator": None,
        "title": f"VPS 行情雷达 · 其余 {len(overflow_items)} 条提醒汇总",
        "summary": "\n".join(preview_lines),
        "link": "",
        "detail": {
            "merged_count": len(overflow_items),
            "alert_keys": [it["alert_key"] for it in overflow_items],
        },
        "created_at": _now_iso(),
    }


def _safe_finalize_deliveries(
    channel_id: str,
    outcomes: list[dict[str, Any]],
    *,
    now_dt: datetime,
    db_path: Path | None = None,
) -> bool:
    """
    安全回写投递终态：清晰区分「发送失败」与「终态写库失败」，
    写库异常仅记录脱敏告警日志而不向外抛出，确保已消耗的出站共享预算绝不被回滚返还。
    """
    if not outcomes:
        return True
    try:
        _finalize_deliveries(channel_id, outcomes, now_dt=now_dt, db_path=db_path)
        return True
    except Exception:
        keys_preview = [str(o.get("alert_key") or "") for o in outcomes[:5]]
        target_status = str(outcomes[0].get("status") or "")
        logger.warning(
            "推送结果落库失败（发送已执行且预算已扣减）: channel=%s target_status=%s count=%s keys=%s",
            channel_id,
            target_status,
            len(outcomes),
            keys_preview,
        )
        return False


def _send_and_finalize_single(
    ch_id: str,
    ch_cfg: dict[str, Any],
    item: dict[str, Any],
    attempts: int,
    *,
    allow_private: bool,
    now_dt: datetime,
    db_path: Path | None = None,
) -> tuple[int, int]:
    """
    对单条已认领记录执行出站发送并立即回写终态（调用前已扣减共享预算）。
    返回 (sent_delta, failed_delta)。
    """
    try:
        latency_ms = _send_via_channel(ch_id, ch_cfg, item, allow_private=allow_private)
        logger.info("推送发送成功: channel=%s alert_key=%s latency_ms=%s", ch_id, item["alert_key"], latency_ms)
        _safe_finalize_deliveries(
            ch_id,
            [{"alert_key": item["alert_key"], "status": "sent", "attempt_count": attempts}],
            now_dt=now_dt,
            db_path=db_path,
        )
        return 1, 0
    except Exception as exc:
        err_code, safe_msg = _safe_error_from_exc(exc)
        logger.warning(
            "推送发送失败: channel=%s alert_key=%s code=%s msg=%s",
            ch_id,
            item["alert_key"],
            err_code,
            safe_msg,
        )
        _safe_finalize_deliveries(
            ch_id,
            [
                {
                    "alert_key": item["alert_key"],
                    "status": "failed",
                    "error_message": safe_msg,
                    "attempt_count": attempts,
                }
            ],
            now_dt=now_dt,
            db_path=db_path,
        )
        return 0, 1


def _send_and_finalize_summary(
    ch_id: str,
    ch_cfg: dict[str, Any],
    overflow_entries: list[tuple[dict[str, Any], int]],
    *,
    allow_private: bool,
    now_dt: datetime,
    db_path: Path | None = None,
) -> tuple[int, int]:
    """
    对已认领的超额溢出条目发送单条汇总推送并立即回写终态（调用前已扣减共享预算）。
    返回 (sent_delta, failed_delta)。
    """
    overflow_items = [it for it, _ in overflow_entries]
    summary_item = _build_summary_item(overflow_items)
    overflow_outcomes: list[dict[str, Any]] = []
    sent_delta = 0
    failed_delta = 0
    try:
        latency_ms = _send_via_channel(ch_id, ch_cfg, summary_item, allow_private=allow_private)
        sent_delta = 1
        logger.info(
            "推送汇总发送成功: channel=%s merged=%s latency_ms=%s",
            ch_id,
            len(overflow_entries),
            latency_ms,
        )
        for item, attempts in overflow_entries:
            overflow_outcomes.append({"alert_key": item["alert_key"], "status": "sent", "attempt_count": attempts})
    except Exception as exc:
        failed_delta = 1
        err_code, safe_msg = _safe_error_from_exc(exc)
        logger.warning(
            "推送汇总发送失败: channel=%s merged=%s code=%s msg=%s",
            ch_id,
            len(overflow_entries),
            err_code,
            safe_msg,
        )
        for item, attempts in overflow_entries:
            overflow_outcomes.append(
                {
                    "alert_key": item["alert_key"],
                    "status": "failed",
                    "error_message": safe_msg,
                    "attempt_count": attempts,
                }
            )
    _safe_finalize_deliveries(ch_id, overflow_outcomes, now_dt=now_dt, db_path=db_path)
    return sent_delta, failed_delta


def renewal_channels_ready() -> bool:
    """只向资产页返回通道是否可用，不回传凭据或地址。"""
    cfg = get_effective_notify_config()
    return bool(cfg.get("enabled") and any(
        _is_channel_configured(key, cfg["channels"].get(key, {})) for key in VALID_NOTIFY_CHANNELS
    ))


def _renewal_item(asset, now: datetime) -> dict[str, Any] | None:
    # 与残值计算的 UTC 到期日一致。改期后使用新键，不会与上一次续费互相去重。
    expiry = asset["expire_date"]
    days = (datetime.fromisoformat(expiry).date() - now.date()).days
    if not asset["remind"] or days not in (30, 7, 3, 1):
        return None
    return {"event": "renewal", "alert_type": "renewal", "severity": "medium",
            "alert_key": f"renew:{asset['id']}:{expiry}:{days}",
            "title": f"续费提醒 · {asset['name']} 还有 {days} 天到期",
            "summary": f"{expiry} 到期 · 续费 {asset['renew_price']:g} {asset['renew_currency']}",
            "detail": {"asset_id": asset["id"]}, "created_at": now.isoformat()}


def check_asset_renewals(*, db_path: Path | None = None, now_dt: datetime | None = None):
    """复用调度租约、静默时间和投递去重；没有到期资产时不读取通知配置。"""
    now = _now_utc(now_dt)
    dates = [(now.date() + timedelta(days=n)).isoformat() for n in (1, 3, 7, 30)]
    try:
        with get_engine(db_path=db_path).connect() as conn:
            rows = conn.execute(select(owned_assets).where(
                owned_assets.c.remind == 1, owned_assets.c.expire_date.in_(dates)
            ).order_by(owned_assets.c.expire_date)).mappings()
            items = [item for row in rows if (item := _renewal_item(row, now))]
        if items:
            return dispatch_notifications([], db_path=db_path, now_dt=now, renewals=items)
    except Exception:
        logger.exception("续费提醒检查失败，本轮其他任务继续执行")


def dispatch_notifications(
    new_alerts: list[dict[str, Any]],
    new_trades: list[dict[str, Any]] | None = None,
    *,
    renewals: list[dict[str, Any]] | None = None,
    is_demo: bool = False,
    db_path: Path | None = None,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """
    在采集写事务提交之后执行实时通知分发：
    - 演示模式、全局关闭、无已启用通道或静默时段直接跳过；
    - 临近发包前按需短事务原子认领（单条逐条认领、溢出汇总仅在发汇总前认领），使单次租约仅覆盖单次 HTTP 超时；
    - 每次真实发包前即刻扣减通道共享预算，即使后续终态写库失败也绝不返还额度；
    - 发包后短事务回写终态，failed 回写严格带 status != 'sent' AND attempt_count CAS 保护并记录退避重试时间；
    - 单通道失败隔离，整体异常兜底绝不抛给采集层。
    """
    attempted_by_channel: dict[str, int] = {}
    remaining_budget_by_channel: dict[str, int] = {}
    try:
        if is_demo:
            return {"skipped": True, "reason": "demo", "sent": 0, "failed": 0, "deduped": 0}

        cfg = get_effective_notify_config(db_path=db_path)
        if not cfg.get("enabled"):
            return {"skipped": True, "reason": "disabled", "sent": 0, "failed": 0, "deduped": 0}

        channels_cfg = cfg.get("channels") or {}
        active_channels = [
            ch for ch in VALID_NOTIFY_CHANNELS if _is_channel_configured(ch, channels_cfg.get(ch) or {})
        ]
        if not active_channels:
            return {"skipped": True, "reason": "no_channels", "sent": 0, "failed": 0, "deduped": 0}

        ref_dt = _now_utc(now_dt)
        rules = cfg.get("rules") or {}
        if is_in_quiet_hours(rules, now_dt=ref_dt, db_path=db_path):
            return {"skipped": True, "reason": "quiet_hours", "sent": 0, "failed": 0, "deduped": 0}

        allowed_types = {
            _ALERT_TYPE_ALIASES.get(str(t), str(t)) for t in (rules.get("alert_types") or [])
        }
        min_severity = str(rules.get("min_severity") or "info")
        max_per_round = max(1, min(50, int(rules.get("max_per_round", 10))))

        attempted_by_channel = {ch: 0 for ch in active_channels}
        remaining_budget_by_channel = {ch: max_per_round for ch in active_channels}

        candidates: list[dict[str, Any]] = list(renewals or [])
        seen_keys: set[str] = {item["alert_key"] for item in candidates}

        for alert in new_alerts or []:
            akey = str(alert.get("alert_key") or "").strip()
            atype = _ALERT_TYPE_ALIASES.get(str(alert.get("alert_type") or ""), str(alert.get("alert_type") or ""))
            sev = str(alert.get("severity") or "info")
            if not akey or akey in seen_keys:
                continue
            if atype not in allowed_types:
                continue
            if not _severity_passes(sev, min_severity):
                continue
            seen_keys.add(akey)
            candidates.append(
                {
                    "event": "alert",
                    "alert_key": akey,
                    "alert_type": atype,
                    "severity": sev,
                    "post_id": alert.get("post_id"),
                    "sku_key": alert.get("sku_key"),
                    "creator": alert.get("creator"),
                    "title": str(alert.get("title") or ""),
                    "summary": str(alert.get("summary") or ""),
                    "link": _extract_alert_link(alert),
                    "detail": alert.get("detail") if isinstance(alert.get("detail"), dict) else {},
                    "created_at": str(alert.get("created_at") or ref_dt.isoformat()),
                }
            )

        sub_items = _match_custom_subscriptions(
            new_trades or [],
            rules.get("custom_subscriptions") or [],
            db_path=db_path,
        )
        for item in sub_items:
            akey = item["alert_key"]
            if akey in seen_keys:
                continue
            seen_keys.add(akey)
            candidates.append(item)

        if not candidates:
            return {
                "skipped": False,
                "sent": 0,
                "failed": 0,
                "deduped": 0,
                "sent_by_channel": attempted_by_channel,
                "remaining_budget_by_channel": remaining_budget_by_channel,
            }

        allow_private = get_notify_allow_private_urls()
        total_sent = 0
        total_failed = 0
        total_deduped = 0

        for ch_id in active_channels:
            ch_cfg = channels_cfg[ch_id]
            try:
                # 先只读预过滤已发送/未到期/活跃 pending 条目，避免提前认领整批造成租约超时
                eligible, pre_deduped = _prefilter_candidates_for_channel(
                    ch_id,
                    candidates,
                    now_dt=_now_utc(now_dt),
                    db_path=db_path,
                )
                total_deduped += pre_deduped
                if not eligible:
                    continue

                idx = 0
                while idx < len(eligible) and attempted_by_channel[ch_id] < max_per_round:
                    remaining_slots = max_per_round - attempted_by_channel[ch_id]
                    remaining_items = len(eligible) - idx
                    step_dt = _now_utc(now_dt)

                    # 续费提醒逐项发送，预算不足的留给同日下轮，避免被摘要截断。
                    if not renewals and remaining_slots == 1 and remaining_items > 1:
                        # 仅剩 1 个发送额度且仍有超过 1 条待发：在发汇总请求前一次性原子认领本批溢出条目
                        claimed_overflow, ov_deduped = _claim_deliveries_for_channel(
                            ch_id,
                            eligible[idx:],
                            now_dt=step_dt,
                            db_path=db_path,
                        )
                        total_deduped += ov_deduped
                        if not claimed_overflow:
                            break

                        # 真实出站请求前即刻扣减通道共享预算（即使后续写库失败也绝不返还）
                        attempted_by_channel[ch_id] += 1
                        remaining_budget_by_channel[ch_id] = max(0, max_per_round - attempted_by_channel[ch_id])

                        if len(claimed_overflow) == 1:
                            ov_item, ov_attempts = claimed_overflow[0]
                            s_delta, f_delta = _send_and_finalize_single(
                                ch_id,
                                ch_cfg,
                                ov_item,
                                ov_attempts,
                                allow_private=allow_private,
                                now_dt=_now_utc(now_dt),
                                db_path=db_path,
                            )
                        else:
                            s_delta, f_delta = _send_and_finalize_summary(
                                ch_id,
                                ch_cfg,
                                claimed_overflow,
                                allow_private=allow_private,
                                now_dt=_now_utc(now_dt),
                                db_path=db_path,
                            )
                        total_sent += s_delta
                        total_failed += f_delta
                        break

                    # 普通单条投递：临近发包前单独短事务认领这一条
                    item = eligible[idx]
                    idx += 1
                    claimed_one, one_deduped = _claim_deliveries_for_channel(
                        ch_id,
                        [item],
                        now_dt=step_dt,
                        db_path=db_path,
                    )
                    total_deduped += one_deduped
                    if not claimed_one:
                        continue

                    claimed_item, claimed_attempts = claimed_one[0]
                    # 真实出站请求前即刻扣减通道共享预算（即使后续写库失败也绝不返还）
                    attempted_by_channel[ch_id] += 1
                    remaining_budget_by_channel[ch_id] = max(0, max_per_round - attempted_by_channel[ch_id])

                    s_delta, f_delta = _send_and_finalize_single(
                        ch_id,
                        ch_cfg,
                        claimed_item,
                        claimed_attempts,
                        allow_private=allow_private,
                        now_dt=_now_utc(now_dt),
                        db_path=db_path,
                    )
                    total_sent += s_delta
                    total_failed += f_delta
            except Exception:
                total_failed += 1
                logger.warning("推送通道 %s 分发阶段出现未预期异常（已隔离）", ch_id)

        return {
            "skipped": False,
            "sent": total_sent,
            "failed": total_failed,
            "deduped": total_deduped,
            "sent_by_channel": attempted_by_channel,
            "remaining_budget_by_channel": remaining_budget_by_channel,
        }
    except Exception:
        logger.warning("dispatch_notifications 发生内部异常（已兜底忽略）")
        out: dict[str, Any] = {"skipped": False, "sent": 0, "failed": 0, "deduped": 0, "error": True}
        if remaining_budget_by_channel:
            out["sent_by_channel"] = attempted_by_channel
            out["remaining_budget_by_channel"] = remaining_budget_by_channel
        return out


def retry_due_notifications(
    *,
    db_path: Path | None = None,
    now_dt: datetime | None = None,
    remaining_budget_by_channel: dict[str, int] | None = None,
) -> dict[str, Any]:
    """
    独立扫描并重试已到退避时间的 failed 记录以及超时卡死的 pending 记录（不依赖帖子再次更新）：
    - 开头短事务自动将已耗尽最大尝试次数的过期 pending 收敛为明确终态 failed；
    - 将到期/超时时间过滤条件下推至 SQL WHERE 子句并按到期时间升序排序，避免未到期旧记录占满 LIMIT；
    - 支持传入 remaining_budget_by_channel，与同轮新增分发共享每通道 max_per_round 限流预算；
    - 逐条临近发包前按 (status, attempt_count) CAS 原子认领、发包前扣减预算、发完立即落终态。
    """
    try:
        cfg = get_effective_notify_config(db_path=db_path)
        if not cfg.get("enabled"):
            return {"skipped": True, "reason": "disabled", "retried": 0, "sent": 0, "failed": 0}

        channels_cfg = cfg.get("channels") or {}
        active_channels = [
            ch for ch in VALID_NOTIFY_CHANNELS if _is_channel_configured(ch, channels_cfg.get(ch) or {})
        ]
        if not active_channels:
            return {"skipped": True, "reason": "no_channels", "retried": 0, "sent": 0, "failed": 0}

        ref_dt = _now_utc(now_dt)
        rules = cfg.get("rules") or {}
        if is_in_quiet_hours(rules, now_dt=ref_dt, db_path=db_path):
            return {"skipped": True, "reason": "quiet_hours", "retried": 0, "sent": 0, "failed": 0}

        max_per_round = max(1, min(50, int(rules.get("max_per_round", 10))))
        allow_private = get_notify_allow_private_urls()
        now_iso = ref_dt.isoformat()
        stale_cutoff_iso = (ref_dt - timedelta(seconds=PENDING_STALE_SECONDS)).isoformat()
        total_retried = 0
        total_sent = 0
        total_failed = 0
        total_swept = 0
        total_cancelled = 0

        engine = get_engine(db_path=db_path)
        ts_col = func.coalesce(func.nullif(alert_deliveries.c.updated_at, ""), alert_deliveries.c.created_at)
        due_time_col = case(
            (alert_deliveries.c.status == "failed", alert_deliveries.c.next_retry_at),
            else_=ts_col,
        )

        for ch_id in active_channels:
            ch_cfg = channels_cfg[ch_id]
            try:
                # 先清理已达最大尝试次数的过期 pending（不消耗出站 HTTP 预算）
                total_swept += _sweep_exhausted_stale_pending(ch_id, now_dt=ref_dt, db_path=db_path)
            except Exception:
                logger.warning("推送通道 %s 清理耗尽重试次数的过期 pending 失败（已隔离）", ch_id)

            if remaining_budget_by_channel is not None and ch_id in remaining_budget_by_channel:
                channel_budget = max(0, min(max_per_round, int(remaining_budget_by_channel[ch_id])))
            else:
                channel_budget = max_per_round
            if channel_budget <= 0:
                continue

            try:
                # 将到期/超时条件下推到 SQL WHERE，按 next_retry_at / updated_at 升序取候选项
                with engine.connect() as rconn:
                    candidate_rows = rconn.execute(
                        select(alert_deliveries)
                        .where(
                            and_(
                                alert_deliveries.c.channel_id == ch_id,
                                alert_deliveries.c.attempt_count < MAX_TOTAL_ATTEMPTS,
                                alert_deliveries.c.payload_json.is_not(None),
                                or_(
                                    and_(
                                        alert_deliveries.c.status == "failed",
                                        alert_deliveries.c.next_retry_at.is_not(None),
                                        alert_deliveries.c.next_retry_at <= now_iso,
                                    ),
                                    and_(
                                        alert_deliveries.c.status == "pending",
                                        ts_col <= stale_cutoff_iso,
                                    ),
                                ),
                            )
                        )
                        .order_by(due_time_col.asc(), alert_deliveries.c.id.asc())
                        .limit(max(channel_budget * 2, 20))
                    ).mappings().all()

                used_budget = 0
                for row in candidate_rows:
                    if used_budget >= channel_budget:
                        break
                    cur_status = str(row.get("status") or "")
                    cur_attempts = int(row.get("attempt_count") or 0)
                    step_dt = _now_utc(now_dt)

                    if cur_status == "failed":
                        retry_dt = _parse_utc_iso(row.get("next_retry_at"))
                        if retry_dt is None or retry_dt > step_dt:
                            continue
                    elif cur_status == "pending":
                        prev_dt = _parse_utc_iso(row.get("updated_at")) or _parse_utc_iso(row.get("created_at"))
                        if prev_dt is not None and (step_dt - prev_dt).total_seconds() < PENDING_STALE_SECONDS:
                            continue
                    else:
                        continue

                    try:
                        item = json.loads(str(row["payload_json"]))
                        if not isinstance(item, dict) or not item.get("alert_key"):
                            continue
                    except json.JSONDecodeError:
                        continue

                    # 同短写事务内原子复核帖子生命周期并决定取消或 CAS 认领（杜绝并发取消/重认领 TOCTOU）
                    action, claimed_attempt = _recheck_and_claim_or_cancel_retry_row(
                        ch_id,
                        int(row["id"]),
                        cur_status,
                        cur_attempts,
                        row.get("next_retry_at"),
                        item,
                        rules=rules,
                        now_dt=step_dt,
                        db_path=db_path,
                    )
                    if action == "cancelled":
                        total_cancelled += 1
                        continue
                    if action != "claimed" or claimed_attempt is None:
                        continue

                    # 真实出站请求前即刻扣减共享预算（即使后续写库失败也绝不返还）
                    used_budget += 1
                    total_retried += 1

                    s_delta, f_delta = _send_and_finalize_single(
                        ch_id,
                        ch_cfg,
                        item,
                        claimed_attempt,
                        allow_private=allow_private,
                        now_dt=_now_utc(now_dt),
                        db_path=db_path,
                    )
                    total_sent += s_delta
                    total_failed += f_delta
            except Exception:
                total_failed += 1
                logger.warning("推送通道 %s 失败/过期重试阶段发生异常（已隔离）", ch_id)

        return {
            "skipped": False,
            "retried": total_retried,
            "sent": total_sent,
            "failed": total_failed,
            "swept_expired_pending": total_swept,
            "cancelled": total_cancelled,
        }
    except Exception:
        logger.warning("retry_due_notifications 发生内部异常（已兜底忽略）")
        return {"skipped": False, "retried": 0, "sent": 0, "failed": 0, "error": True}


def _record_digest_delivery(
    channel_id: str,
    alert_key: str,
    *,
    status: str,
    error_message: str | None,
    payload_str: str,
    now_iso: str,
    db_path: Path | None = None,
) -> None:
    try:
        with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_NOTIFY) as conn:
            stmt = dialect_insert(conn, alert_deliveries).values(
                alert_key=alert_key,
                channel_id=channel_id,
                channel_type=channel_id,
                status=status,
                error_message=error_message[:300] if error_message else None,
                attempt_count=1,
                next_retry_at=None,
                payload_json=payload_str,
                created_at=now_iso,
                updated_at=now_iso,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["alert_key", "channel_id"],
                set_={
                    "status": stmt.excluded.status,
                    "error_message": stmt.excluded.error_message,
                    "attempt_count": alert_deliveries.c.attempt_count + 1,
                    "next_retry_at": None,
                    "payload_json": stmt.excluded.payload_json,
                    "updated_at": stmt.excluded.updated_at,
                },
            )
            conn.execute(stmt)
    except Exception:
        logger.warning("记录行情简报投递日志失败: channel=%s alert_key=%s", channel_id, alert_key)


def push_market_digest(
    digest: dict[str, Any],
    *,
    db_path: Path | None = None,
    respect_quiet_hours: bool = False,
    now_dt: datetime | None = None,
    expected_push_status: str | None = None,
    expected_push_attempt: int | None = None,
    expected_push_generation: int | None = None,
) -> dict[str, Any]:
    """
    将行情日报/周报推送至当前全部已启用通知通道：
    - 复用受控 IP 绑定 + trust_env=False 安全出站；
    - 按各通道长度上限裁剪内容（Bark 500 字 / Telegram 4000 字 / 飞书卡片 / Webhook event='digest'）；
    - 写入 alert_deliveries 投递审计并在至少 1 通道成功时回填 market_digests.pushed_at。
    """
    cfg = get_effective_notify_config(db_path=db_path)
    if cfg.get("source") == "error":
        return {
            "ok": False,
            "skipped": True,
            "reason": "config_error",
            "message": "推送配置读取异常，已安全禁用推送",
            "sent": 0,
            "failed": 0,
            "results": [],
        }
    if not cfg.get("enabled"):
        return {
            "ok": False,
            "skipped": True,
            "reason": "disabled",
            "message": "全局推送总开关未启用",
            "sent": 0,
            "failed": 0,
            "results": [],
        }

    channels_cfg = cfg.get("channels") or {}
    active_channels = [
        ch for ch in VALID_NOTIFY_CHANNELS if _is_channel_configured(ch, channels_cfg.get(ch) or {})
    ]
    if not active_channels:
        return {
            "ok": False,
            "skipped": True,
            "reason": "no_channels",
            "message": "暂无已配置并启用的推送通道",
            "sent": 0,
            "failed": 0,
            "results": [],
        }

    ref_dt = _now_utc(now_dt)
    rules = cfg.get("rules") or {}
    if respect_quiet_hours and is_in_quiet_hours(rules, now_dt=ref_dt, db_path=db_path):
        return {
            "ok": False,
            "skipped": True,
            "reason": "quiet_hours",
            "message": "当前处于静默时段，跳过自动推送",
            "sent": 0,
            "failed": 0,
            "results": [],
        }

    digest_key = str(digest.get("digest_key") or f"digest:{digest.get('id') or int(time.time())}")
    digest_ident = str(digest.get("id")) if digest.get("id") is not None else digest_key
    push_run_id = uuid.uuid4().hex[:12]
    # 每次推送使用独立唯一 alert_key，确保多次手动/重推独立留痕，失败绝不覆盖历史 sent 记录
    alert_key = f"digest:{digest_ident}:{push_run_id}"
    now_iso = ref_dt.isoformat()
    allow_private = get_notify_allow_private_urls()

    raw_cv = digest.get("content_version")
    expected_cv = int(raw_cv) if raw_cv is not None else None
    effective_push_generation = expected_push_generation
    if effective_push_generation is None and expected_push_attempt is None and digest.get("id") is not None:
        from app.digest import reserve_manual_digest_push_attempt

        reserved_gen, reject_reason = reserve_manual_digest_push_attempt(
            int(digest["id"]),
            expected_content_version=expected_cv,
            now_dt=ref_dt,
            db_path=db_path,
        )
        if reserved_gen is None:
            if reject_reason == "push_in_progress":
                return {
                    "ok": False,
                    "skipped": True,
                    "reason": "push_in_progress",
                    "message": "该简报正在自动推送中，请稍后再试",
                    "sent": 0,
                    "failed": 0,
                    "pushed_at": None,
                    "results": [],
                }
            # 简报版本已更新（被重生成）或不存在，严禁继续发包旧正文
            return {
                "ok": False,
                "skipped": True,
                "reason": "stale_digest_version",
                "message": "简报版本已更新或不存在，已取消发送过期内容",
                "sent": 0,
                "failed": 0,
                "pushed_at": None,
                "results": [],
            }
        effective_push_generation = reserved_gen

    base_summary = str(digest.get("summary_md") or "").strip()
    base_item = {
        "event": "digest",
        "alert_key": alert_key,
        "alert_type": "digest",
        "severity": "info",
        "sku_key": None,
        "creator": None,
        "title": str(digest.get("title") or "VPS 行情简报")[:120],
        "summary": base_summary,
        "link": "",
        "detail": {
            "digest_id": digest.get("id"),
            "digest_key": digest_key,
            "period_type": digest.get("period_type"),
            "period_start": digest.get("period_start"),
            "period_end": digest.get("period_end"),
            "source": digest.get("source"),
            "ai_model": digest.get("ai_model"),
            "stats": digest.get("stats") if isinstance(digest.get("stats"), dict) else {},
        },
        "created_at": str(digest.get("created_at") or now_iso),
    }

    payload_str = _serialize_item_payload(base_item)
    sent = 0
    failed = 0
    results: list[dict[str, Any]] = []

    for ch_id in active_channels:
        ch_cfg = channels_cfg[ch_id]
        ch_item = dict(base_item)
        if ch_id == "bark":
            ch_item["summary"] = base_summary[:500]
        elif ch_id == "telegram":
            ch_item["summary"] = base_summary[:3850]
        elif ch_id == "feishu":
            ch_item["summary"] = base_summary[:3800]

        try:
            latency_ms = _send_via_channel(ch_id, ch_cfg, ch_item, allow_private=allow_private)
            sent += 1
            logger.info("行情简报推送成功: channel=%s digest_key=%s latency_ms=%s", ch_id, digest_key, latency_ms)
            _record_digest_delivery(
                ch_id,
                alert_key,
                status="sent",
                error_message=None,
                payload_str=payload_str,
                now_iso=now_iso,
                db_path=db_path,
            )
            results.append({"channel": ch_id, "ok": True, "latency_ms": latency_ms, "message": "发送成功"})
        except Exception as exc:
            failed += 1
            err_code, safe_msg = _safe_error_from_exc(exc)
            logger.warning(
                "行情简报推送失败: channel=%s digest_key=%s code=%s msg=%s",
                ch_id,
                digest_key,
                err_code,
                safe_msg,
            )
            _record_digest_delivery(
                ch_id,
                alert_key,
                status="failed",
                error_message=safe_msg,
                payload_str=payload_str,
                now_iso=now_iso,
                db_path=db_path,
            )
            results.append({"channel": ch_id, "ok": False, "latency_ms": 0, "message": safe_msg})

    pushed_at: str | None = None
    if sent > 0 and digest.get("id") is not None:
        from app.digest import mark_digest_pushed

        try:
            marked = mark_digest_pushed(
                int(digest["id"]),
                now_iso,
                expected_content_version=expected_cv,
                expected_push_status=expected_push_status,
                expected_push_attempt=expected_push_attempt,
                expected_push_generation=effective_push_generation,
                db_path=db_path,
            )
            if marked:
                pushed_at = now_iso
        except Exception:
            logger.warning("回填 market_digests.pushed_at 失败: digest_id=%s", digest.get("id"))

    return {
        "ok": sent > 0,
        "skipped": False,
        "sent": sent,
        "failed": failed,
        "pushed_at": pushed_at,
        "results": results,
    }


def list_notify_logs(limit: int = 50, db_path: Path | None = None) -> list[dict[str, Any]]:
    effective_limit = max(1, min(int(limit), 200))
    engine = get_engine(db_path=db_path)
    with engine.connect() as conn:
        rows = conn.execute(
            select(alert_deliveries)
            .order_by(desc(alert_deliveries.c.created_at), desc(alert_deliveries.c.id))
            .limit(effective_limit)
        ).mappings().all()
    return [
        {
            "id": int(r["id"]),
            "alert_key": str(r["alert_key"]),
            "channel_id": str(r["channel_id"]),
            "channel_type": str(r["channel_type"]),
            "status": str(r["status"]),
            "error_message": r["error_message"],
            "attempt_count": int(r.get("attempt_count") or 0),
            "next_retry_at": r.get("next_retry_at"),
            "created_at": str(r["created_at"]),
        }
        for r in rows
    ]
