from __future__ import annotations

from datetime import timedelta, timezone, tzinfo
import ipaddress
import logging
import math
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from dotenv import load_dotenv
from sqlalchemy.engine import URL, make_url

logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parent
BACKEND_DIR = APP_DIR.parent
PROJECT_ROOT = BACKEND_DIR.parent
FRONTEND_DIST_DIR = PROJECT_ROOT / "frontend" / "dist"
VENDORS_PATH = APP_DIR / "vendors.json"

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
DEFAULT_DISPLAY_TIMEZONE = "Asia/Shanghai"
_FALLBACK_SHANGHAI_TZ = timezone(timedelta(hours=8), name=DEFAULT_DISPLAY_TIMEZONE)
DEFAULT_WORKER_HEARTBEAT_FILE = "/tmp/vps-radar-worker.heartbeat"
_VALID_LOG_LEVELS = {
    "CRITICAL": "CRITICAL",
    "ERROR": "ERROR",
    "WARNING": "WARNING",
    "WARN": "WARNING",
    "INFO": "INFO",
    "DEBUG": "DEBUG",
}

# 加载根目录 .env（不覆盖已存在的系统环境变量）
load_dotenv(PROJECT_ROOT / ".env", override=False)

DEFAULT_FX_RATES: dict[str, float] = {
    "CNY": 1.0,
    "USD": 7.25,
    "CAD": 5.25,
    "EUR": 7.85,
    "HKD": 0.93,
    "JPY": 0.048,
}


def get_db_path() -> Path:
    custom = os.getenv("RADAR_DB_PATH")
    if custom:
        return Path(custom).expanduser().resolve()
    return BACKEND_DIR / "data" / "radar.db"


def get_database_url_obj(db_path: Path | None = None) -> URL | str:
    """
    解析数据库连接目标：
    1. 若显式传入 db_path（通常用于测试），使用该 SQLite 文件。
    2. 否则优先读取 DATABASE_URL（支持 PostgreSQL / SQLite）。
    3. 其次若配置了 POSTGRES_HOST，使用 sqlalchemy.engine.URL.create 安全构造连接对象
       （自动处理密码中含 @:/#%? 等特殊字符）。
    4. 最后兼容 RADAR_DB_PATH，回退到默认本地 SQLite。
    """
    if db_path is not None:
        return f"sqlite:///{db_path.expanduser().resolve()}"

    env_url = os.getenv("DATABASE_URL", "").strip()
    if env_url:
        if env_url.startswith("postgres://"):
            return "postgresql+psycopg://" + env_url[len("postgres://") :]
        if env_url.startswith("postgresql://"):
            return "postgresql+psycopg://" + env_url[len("postgresql://") :]
        return env_url

    pg_host = os.getenv("POSTGRES_HOST", "").strip()
    if pg_host:
        pg_user = os.getenv("POSTGRES_USER", "radar").strip() or "radar"
        pg_password = os.getenv("POSTGRES_PASSWORD")
        pg_db = os.getenv("POSTGRES_DB", "radar").strip() or "radar"
        pg_port_raw = os.getenv("POSTGRES_PORT", "5432").strip()
        try:
            pg_port = int(pg_port_raw) if pg_port_raw else 5432
        except ValueError:
            pg_port = 5432
        return URL.create(
            drivername="postgresql+psycopg",
            username=pg_user,
            password=pg_password if pg_password else None,
            host=pg_host,
            port=pg_port,
            database=pg_db,
        )

    return f"sqlite:///{get_db_path()}"


def get_database_url(db_path: Path | None = None) -> str:
    """返回字符串形式的数据库连接串（特殊字符已安全编码）。"""
    target = get_database_url_obj(db_path)
    if isinstance(target, URL):
        return target.render_as_string(hide_password=False)
    return target


_VALID_HOSTNAME_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
_VALID_DB_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _is_valid_db_host(host: str | None) -> bool:
    if not host:
        return False
    if any(ch in host for ch in ("@", " ", "\t", "\r", "\n", "/", "\\", "?", "#")):
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in host):
        return False
    candidate = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        pass
    return bool(_VALID_HOSTNAME_RE.fullmatch(host))


def _is_valid_db_name(db_name: str | None) -> bool:
    if not db_name:
        return True
    return bool(_VALID_DB_NAME_RE.fullmatch(db_name))


def get_database_display_target(db_path: Path | None = None) -> str:
    """返回适合日志输出的脱敏数据库目标描述（不包含明文密码与查询参数；歧义或非法串返回安全占位符）。"""
    target = get_database_url_obj(db_path)
    try:
        if isinstance(target, str):
            if target.startswith("sqlite"):
                parsed = make_url(target)
                return f"{parsed.drivername}:///{parsed.database or ''}"

            if "://" not in target:
                return "<invalid-database-url>"
            after_scheme = target.split("://", 1)[1]
            before_qf = re.split(r"[?#]", after_scheme, maxsplit=1)[0]
            # 若 scheme 后至 ?/# 之前存在多个 '@'，或在首个 '/' 之后路径段出现 '@'，均判定为歧义/未编码密码 DSN
            if before_qf.count("@") > 1:
                return "<invalid-database-url>"
            if "/" in before_qf:
                _auth_part, path_part = before_qf.split("/", 1)
                if "@" in path_part:
                    return "<invalid-database-url>"

            parsed = make_url(target)
            split_res = urlsplit(target)
            split_host = split_res.hostname
            split_port = split_res.port
            split_db = split_res.path.lstrip("/")

            parsed_host = (
                parsed.host[1:-1]
                if parsed.host and parsed.host.startswith("[") and parsed.host.endswith("]")
                else parsed.host
            )
            if (split_host or "").lower() != (parsed_host or "").lower():
                return "<invalid-database-url>"
            if split_port != parsed.port:
                return "<invalid-database-url>"
            if split_db != (parsed.database or ""):
                return "<invalid-database-url>"
        else:
            parsed = target
            if parsed.drivername.startswith("sqlite"):
                return f"{parsed.drivername}:///{parsed.database or ''}"

        if not _is_valid_db_host(parsed.host):
            return "<invalid-database-url>"
        if not _is_valid_db_name(parsed.database):
            return "<invalid-database-url>"

        host = parsed.host
        port_part = f":{parsed.port}" if parsed.port else ""
        db_part = f"/{parsed.database}" if parsed.database else ""
        return f"{parsed.drivername}://{host}{port_part}{db_part}"
    except Exception:
        return "<invalid-database-url>"


def get_rss_url() -> str:
    return os.getenv("NODESEEK_RSS_URL", "").strip() or "https://rss.nodeseek.com/"


RSS_SYNC_DEFAULT_INTERVAL_SECONDS = 120
RSS_SYNC_MIN_INTERVAL_SECONDS = 30
RSS_SYNC_MAX_INTERVAL_SECONDS = 86400


def get_sync_interval_seconds() -> int:
    raw = os.getenv("SYNC_INTERVAL_SECONDS", str(RSS_SYNC_DEFAULT_INTERVAL_SECONDS)).strip()
    try:
        val = int(raw)
    except ValueError:
        return RSS_SYNC_DEFAULT_INTERVAL_SECONDS
    return max(RSS_SYNC_MIN_INTERVAL_SECONDS, min(RSS_SYNC_MAX_INTERVAL_SECONDS, val))


def is_scheduler_enabled() -> bool:
    return os.getenv("ENABLE_SCHEDULER", "1").strip().lower() not in {"0", "false", "no", "off"}


def is_public_mode() -> bool:
    return os.getenv("PUBLIC_MODE", "0").strip().lower() in {"1", "true", "yes", "on"}


def get_admin_token() -> str:
    return os.getenv("ADMIN_TOKEN", "").strip()


def get_admin_bootstrap_username() -> str:
    return os.getenv("ADMIN_USERNAME", "").strip()


def get_admin_bootstrap_password() -> str:
    return os.getenv("ADMIN_PASSWORD", "")


def is_admin_auto_bootstrap_enabled() -> bool:
    return os.getenv("ADMIN_AUTO_BOOTSTRAP", "1").strip().lower() not in {"0", "false", "no", "off"}


def get_session_ttl_hours() -> int:
    raw = os.getenv("SESSION_TTL_HOURS", "168").strip()
    try:
        val = int(raw)
    except ValueError:
        return 168
    return max(1, min(24 * 90, val))


def get_session_cookie_secure_mode() -> str:
    raw = os.getenv("SESSION_COOKIE_SECURE", "auto").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return "true"
    if raw in {"0", "false", "no", "off"}:
        return "false"
    return "auto"


def get_cors_origins() -> list[str]:
    raw = os.getenv("CORS_ALLOW_ORIGINS", "*").strip()
    if not raw or raw == "*":
        return ["*"]
    return [o.strip() for o in raw.split(",") if o.strip()]


def get_cache_ttl_seconds() -> int:
    raw = os.getenv("API_CACHE_TTL_SECONDS", "30").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 30


def get_llm_config() -> dict[str, str | float | bool]:
    base_url = os.getenv("LLM_BASE_URL", "").strip().rstrip("/")
    api_key = os.getenv("LLM_API_KEY", "").strip()
    model = os.getenv("LLM_MODEL", "").strip()
    timeout_raw = os.getenv("LLM_TIMEOUT_SECONDS", "15").strip()
    try:
        timeout = float(timeout_raw)
    except ValueError:
        timeout = 15.0
    enabled = bool(base_url and api_key and model)
    return {
        "enabled": enabled,
        "base_url": base_url,
        "api_key": api_key,
        "model": model,
        "timeout": timeout,
    }


def get_fx_rates() -> dict[str, float]:
    rates = dict(DEFAULT_FX_RATES)
    for currency in list(rates.keys()):
        if currency == "CNY":
            continue
        env_key = f"FX_{currency}_CNY"
        val = os.getenv(env_key)
        if val:
            try:
                parsed = float(val)
            except (ValueError, OverflowError):
                logger.warning("环境变量 %s=%r 无法解析为汇率数字，回退默认值", env_key, val)
                continue
            if not math.isfinite(parsed) or parsed < 0.001 or parsed > 100.0:
                logger.warning("环境变量 %s=%r 超出合法汇率范围 [0.001, 100.0]，回退默认值", env_key, val)
                continue
            rates[currency] = round(parsed, 4)
    return rates


def get_log_level() -> str:
    raw = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    return _VALID_LOG_LEVELS.get(raw, "INFO")


def configure_logging() -> int:
    """
    统一初始化服务端与 Worker 日志格式与级别。
    Uvicorn 默认仅配置 uvicorn.* logger 而未为 root 挂载 handler，
    此处确保 nodeseek.* 与 app.* 模块的 INFO 及以上日志能够稳定输出。
    """
    level_name = get_log_level()
    level = getattr(logging, level_name, logging.INFO)
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(level=level, format=LOG_FORMAT)
    else:
        root.setLevel(level)

    for namespace in ("nodeseek", "app"):
        logging.getLogger(namespace).setLevel(level)
    # 屏蔽 httpx / httpcore 的 INFO 请求日志，防止 Telegram Bot Token / Bark Key / Webhook Query Token 写入日志
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    return level


def get_display_timezone() -> tzinfo:
    """
    解析展示与日聚合所使用的时区（默认 Asia/Shanghai）。
    若配置非法或系统缺少 tzdata，记录警告并安全回退至 Asia/Shanghai / 固定 UTC+8，绝不抛异常。
    """
    raw = os.getenv("DISPLAY_TIMEZONE", DEFAULT_DISPLAY_TIMEZONE).strip() or DEFAULT_DISPLAY_TIMEZONE
    try:
        return ZoneInfo(raw)
    except (ZoneInfoNotFoundError, ValueError, KeyError, OSError):
        logger.warning(
            "DISPLAY_TIMEZONE=%r 无效或不可用，将回退至 %s (UTC+8)",
            raw,
            DEFAULT_DISPLAY_TIMEZONE,
        )

    if raw != DEFAULT_DISPLAY_TIMEZONE:
        try:
            return ZoneInfo(DEFAULT_DISPLAY_TIMEZONE)
        except (ZoneInfoNotFoundError, ValueError, KeyError, OSError):
            logger.warning(
                "默认时区 %s 不可用（可能缺少 tzdata），将使用固定 UTC+8 兜底",
                DEFAULT_DISPLAY_TIMEZONE,
            )
    return _FALLBACK_SHANGHAI_TZ


def get_display_timezone_name(tz: tzinfo | None = None) -> str:
    target = tz if tz is not None else get_display_timezone()
    if isinstance(target, ZoneInfo):
        return target.key
    return target.tzname(None) or DEFAULT_DISPLAY_TIMEZONE


def get_worker_heartbeat_file() -> Path:
    raw = os.getenv("WORKER_HEARTBEAT_FILE", DEFAULT_WORKER_HEARTBEAT_FILE).strip()
    return Path(raw or DEFAULT_WORKER_HEARTBEAT_FILE).expanduser()


def get_notify_allow_private_urls() -> bool:
    return os.getenv("NOTIFY_ALLOW_PRIVATE_URLS", "0").strip().lower() in {"1", "true", "yes", "on"}


_SYSTEM_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


def get_rss_use_system_proxy() -> bool:
    """
    判定 RSS 抓取是否允许使用系统代理环境变量（HTTP_PROXY / HTTPS_PROXY / ALL_PROXY）：
    - PUBLIC_MODE=1（公网模式）：始终返回 False，强制走严格 DNS 校验 + 云元数据硬拒绝 + 直连已验 IP；
    - PUBLIC_MODE=0（本地模式）：
      - 显式设为 1/true/yes/on -> True；
      - 显式设为 0/false/no/off -> False；
      - 默认 auto（未设置或空）仅当系统环境中存在非空代理变量时返回 True，否则 False。
    """
    if is_public_mode():
        return False
    raw = os.getenv("RSS_USE_SYSTEM_PROXY", "auto").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return any(bool(os.getenv(k, "").strip()) for k in _SYSTEM_PROXY_ENV_KEYS)


def get_median_window_days() -> int:
    raw = os.getenv("MEDIAN_WINDOW_DAYS", "30").strip()
    try:
        val = int(raw)
    except ValueError:
        return 30
    return max(7, min(365, val))


DEFAULT_TRUSTED_PROXY_IPS = "127.0.0.0/8,::1/128"


def get_trust_proxy_headers() -> bool:
    return os.getenv("TRUST_PROXY_HEADERS", "0").strip().lower() in {"1", "true", "yes", "on"}


def get_trusted_proxy_networks() -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """解析受信任反向代理网段列表（仅当直连对端落入该列表时才解析 X-Forwarded-For / X-Real-IP）。"""
    raw = os.getenv("TRUSTED_PROXY_IPS", DEFAULT_TRUSTED_PROXY_IPS).strip()
    if not raw:
        return ()
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        try:
            nets.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            logger.warning("TRUSTED_PROXY_IPS 包含非法网段 %r，已忽略", token)
    return tuple(nets)


def is_rate_limit_enabled() -> bool:
    return os.getenv("RATE_LIMIT_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}


def get_app_secret_key() -> str:
    return os.getenv("APP_SECRET_KEY", "").strip()


def get_app_secret_key_previous() -> str:
    return os.getenv("APP_SECRET_KEY_PREVIOUS", "").strip()
