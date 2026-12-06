from __future__ import annotations

from collections import OrderedDict, deque
import ipaddress
import math
import threading
import time
from typing import Callable

from fastapi import HTTPException, Request

from app.config import (
    get_trust_proxy_headers,
    get_trusted_proxy_networks,
    is_rate_limit_enabled,
)

ADMIN_AUTH_FAIL_BUCKET = "admin_auth_fail"
ADMIN_AUTH_FAIL_MAX = 10
ADMIN_AUTH_FAIL_WINDOW_SECONDS = 60


class SlidingWindowRateLimiter:
    """线程安全的内存滑动窗口限流器（带 LRU 上限防内存无限增长）。"""

    def __init__(self, maxsize: int = 10_000) -> None:
        self._maxsize = max(64, int(maxsize))
        self._lock = threading.Lock()
        self._buckets: OrderedDict[str, deque[float]] = OrderedDict()

    def is_blocked(self, key: str, max_requests: int, window_seconds: int) -> tuple[bool, int]:
        """仅检查当前键是否已达限流阈值（不增加计数）。"""
        now = time.monotonic()
        cutoff = now - float(window_seconds)
        with self._lock:
            dq = self._buckets.get(key)
            if dq is None:
                return False, 0
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if not dq:
                self._buckets.pop(key, None)
                return False, 0
            if len(dq) >= max_requests:
                retry_after = max(1, int(math.ceil(dq[0] + float(window_seconds) - now)))
                self._buckets.move_to_end(key)
                return True, retry_after
            return False, 0

    def check(self, key: str, max_requests: int, window_seconds: int) -> tuple[bool, int]:
        """检查并在未超限时记录本次请求。"""
        now = time.monotonic()
        cutoff = now - float(window_seconds)
        with self._lock:
            dq = self._buckets.get(key)
            if dq is not None:
                while dq and dq[0] <= cutoff:
                    dq.popleft()
                if len(dq) >= max_requests:
                    retry_after = max(1, int(math.ceil(dq[0] + float(window_seconds) - now)))
                    self._buckets.move_to_end(key)
                    return False, retry_after
                self._buckets.move_to_end(key)
            else:
                while len(self._buckets) >= self._maxsize:
                    self._buckets.popitem(last=False)
                dq = deque()
                self._buckets[key] = dq

            dq.append(now)
            return True, 0

    def record(self, key: str, max_requests: int, window_seconds: int) -> tuple[bool, int]:
        """记录一次失败事件，并返回当前是否已触及或超过封锁阈值。"""
        now = time.monotonic()
        cutoff = now - float(window_seconds)
        with self._lock:
            dq = self._buckets.get(key)
            if dq is not None:
                while dq and dq[0] <= cutoff:
                    dq.popleft()
                self._buckets.move_to_end(key)
            else:
                while len(self._buckets) >= self._maxsize:
                    self._buckets.popitem(last=False)
                dq = deque()
                self._buckets[key] = dq

            dq.append(now)
            if len(dq) > max_requests:
                retry_after = max(1, int(math.ceil(dq[0] + float(window_seconds) - now)))
                return True, retry_after
            return False, 0

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


_RATE_LIMITER = SlidingWindowRateLimiter(maxsize=10_000)


def reset_rate_limiter() -> None:
    _RATE_LIMITER.reset()


def _parse_ip_obj(raw: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not raw:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    try:
        ip_obj = ipaddress.ip_address(cleaned)
        if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
            return ip_obj.ipv4_mapped
        return ip_obj
    except ValueError:
        return None


def _is_in_networks(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...],
) -> bool:
    return any(ip_obj in net for net in networks)


def is_trusted_proxy_request(request: Request) -> bool:
    """判断直连对端是否启用代理头信任且命中 TRUSTED_PROXY_IPS 白名单。"""
    if not get_trust_proxy_headers():
        return False
    direct_host = (request.client.host if request.client and request.client.host else "") or ""
    direct_ip_obj = _parse_ip_obj(direct_host)
    if direct_ip_obj is None:
        return False
    trusted_nets = get_trusted_proxy_networks()
    return _is_in_networks(direct_ip_obj, trusted_nets)


def get_effective_request_scheme(request: Request) -> str:
    """结合可信反代 X-Forwarded-Proto 解析请求有效协议（http/https）。"""
    scheme = (request.url.scheme or "http").strip().lower()
    if is_trusted_proxy_request(request):
        xfp = request.headers.get("x-forwarded-proto", "")
        if xfp:
            first = xfp.split(",", 1)[0].strip().lower()
            if first in {"http", "https"}:
                return first
    return scheme


def is_request_https(request: Request) -> bool:
    """判断请求是否为 HTTPS（直连 HTTPS 或来自可信代理且 X-Forwarded-Proto 首段为 https）。"""
    if (request.url.scheme or "").strip().lower() == "https":
        return True
    if is_trusted_proxy_request(request):
        xfp = request.headers.get("x-forwarded-proto", "")
        if xfp and xfp.split(",", 1)[0].strip().lower() == "https":
            return True
    return False


def extract_client_ip(request: Request) -> str:
    """
    安全提取客户端 IP：
    - TRUST_PROXY_HEADERS=False（默认）：严格仅用直连 request.client.host，免疫伪造代理头；
    - TRUST_PROXY_HEADERS=True：先校验直连对端 request.client.host 是否属于 TRUSTED_PROXY_IPS；
      * 若直连对端非可信代理：一律忽略代理头，返回 request.client.host；
      * 若直连对端属于可信代理：优先解析 X-Forwarded-For，从右侧剥离已知可信代理网段，
        取最右侧首个非可信代理合法 IP（彻底防客户端伪造 XFF 首段）；
        无有效 XFF 时回退合法 X-Real-IP，最后回退 request.client.host。
    """
    direct_host = (request.client.host if request.client and request.client.host else "") or "unknown"
    if not get_trust_proxy_headers():
        return direct_host

    trusted_nets = get_trusted_proxy_networks()
    direct_ip_obj = _parse_ip_obj(direct_host)
    if direct_ip_obj is None or not _is_in_networks(direct_ip_obj, trusted_nets):
        return direct_host

    xff = request.headers.get("x-forwarded-for")
    if xff:
        hops = [part.strip() for part in xff.split(",") if part.strip()]
        valid_from_right: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
        for hop in reversed(hops):
            ip_obj = _parse_ip_obj(hop)
            if ip_obj is None:
                # 遇到非法段立即停止继续向左信任
                break
            if not _is_in_networks(ip_obj, trusted_nets):
                return str(ip_obj)
            valid_from_right.append(ip_obj)
        if valid_from_right:
            return str(valid_from_right[-1])

    real_ip_obj = _parse_ip_obj(request.headers.get("x-real-ip"))
    if real_ip_obj is not None:
        return str(real_ip_obj)

    return str(direct_ip_obj)


def check_admin_auth_rate_limit(request: Request) -> None:
    """在执行管理员令牌校验前检查该客户端是否已因连续认证失败触发防爆破封锁。"""
    if not is_rate_limit_enabled():
        return
    client_ip = extract_client_ip(request)
    blocked, retry_after = _RATE_LIMITER.is_blocked(
        f"{ADMIN_AUTH_FAIL_BUCKET}:{client_ip}",
        max_requests=ADMIN_AUTH_FAIL_MAX,
        window_seconds=ADMIN_AUTH_FAIL_WINDOW_SECONDS,
    )
    if blocked:
        raise HTTPException(
            status_code=429,
            detail="管理员认证失败次数过多，请稍后再试",
            headers={"Retry-After": str(retry_after)},
        )


def record_admin_auth_failure(request: Request) -> None:
    """记录一次管理员认证失败；所有管理员受保护接口、/verify 与带令牌的 /status 共享同一防爆破桶。"""
    if not is_rate_limit_enabled():
        return
    client_ip = extract_client_ip(request)
    exceeded, retry_after = _RATE_LIMITER.record(
        f"{ADMIN_AUTH_FAIL_BUCKET}:{client_ip}",
        max_requests=ADMIN_AUTH_FAIL_MAX,
        window_seconds=ADMIN_AUTH_FAIL_WINDOW_SECONDS,
    )
    if exceeded:
        raise HTTPException(
            status_code=429,
            detail="管理员认证失败次数过多，请稍后再试",
            headers={"Retry-After": str(retry_after)},
        )


def rate_limit_dep(bucket: str, max_requests: int, window_seconds: int) -> Callable[[Request], None]:
    """生成 FastAPI 路由级滑动窗口限流依赖。"""

    def _dependency(request: Request) -> None:
        if not is_rate_limit_enabled():
            return
        client_ip = extract_client_ip(request)
        allowed, retry_after = _RATE_LIMITER.check(
            f"{bucket}:{client_ip}",
            max_requests=max_requests,
            window_seconds=window_seconds,
        )
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="请求过于频繁，请稍后再试",
                headers={"Retry-After": str(retry_after)},
            )

    return _dependency
