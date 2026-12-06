from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import math
from pathlib import Path
import re
import secrets
import sys
from typing import Any

from fastapi import Request
from sqlalchemy import and_, delete, select, update

from app.admin_store import get_effective_session_ttl_hours
from app.config import (
    get_admin_bootstrap_password,
    get_admin_bootstrap_username,
    get_admin_token,
    get_session_cookie_secure_mode,
    is_admin_auto_bootstrap_enabled,
    is_public_mode,
    is_rate_limit_enabled,
)
from app.db import (
    ADVISORY_LOCK_AUTH,
    admin_accounts,
    admin_auth_attempts,
    admin_sessions,
    dialect_insert,
    get_conn,
    get_write_conn,
)
from app.rate_limit import (
    ADMIN_AUTH_FAIL_BUCKET,
    ADMIN_AUTH_FAIL_MAX,
    ADMIN_AUTH_FAIL_WINDOW_SECONDS,
    is_request_https,
)

logger = logging.getLogger(__name__)

ADMIN_ACCOUNT_ID = 1
ADMIN_SESSION_COOKIE_NAME = "vps_radar_admin_session"

SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_SALT_LEN = 16
SCRYPT_DKLEN = 32
SCRYPT_MAX_N = 65536
SCRYPT_MAX_R = 16
SCRYPT_MAX_P = 4
SCRYPT_MAXMEM = 128 * 1024 * 1024

SESSION_LAST_SEEN_REFRESH_SECONDS = 300

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.@-]{3,64}$")
# 固定格式合法 scrypt 占位串，用于用户名不存在时的恒定时间伪校验（绝不用于真实认证通过）
_DUMMY_SCRYPT_HASH = (
    f"scrypt:{SCRYPT_N}:{SCRYPT_R}:{SCRYPT_P}"
    "$AAAAAAAAAAAAAAAAAAAAAA=="
    "$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
)


class AdminAuthError(Exception):
    """管理员账号与会话认证基类异常。"""


class AdminAuthValidationError(AdminAuthError, ValueError):
    """用户名或密码格式校验失败。"""


class AdminAuthConflictError(AdminAuthError):
    """管理员账号已存在冲突（409）。"""


class AdminAuthNotFoundError(AdminAuthError):
    """管理员账号尚未初始化（400/404）。"""


class AdminAuthInvalidCredentialsError(AdminAuthError):
    """管理员账号或密码错误（401）。"""


class AdminAuthSessionRevokedError(AdminAuthError):
    """发起请求的管理员会话已被吊销或过期（401）。"""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _parse_utc_iso(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def validate_username(username: Any) -> str:
    if not isinstance(username, str):
        raise AdminAuthValidationError("用户名必须为字符串")
    cleaned = username.strip()
    if len(cleaned) < 3 or len(cleaned) > 64:
        raise AdminAuthValidationError("用户名长度须为 3~64 个字符")
    if not _USERNAME_RE.fullmatch(cleaned):
        raise AdminAuthValidationError("用户名仅允许字母、数字、下划线(_)、连字符(-)、点(.)和 @")
    return cleaned


def validate_password(password: Any) -> str:
    if not isinstance(password, str):
        raise AdminAuthValidationError("密码必须为字符串")
    if len(password) < 8 or len(password) > 128:
        raise AdminAuthValidationError("密码长度须为 8~128 个字符")
    if not password.strip():
        raise AdminAuthValidationError("密码不能仅包含空白字符")
    return password


def hash_password(password: str) -> str:
    """使用标准库 hashlib.scrypt + 16 字节随机盐计算密码哈希（零额外依赖、不依赖 APP_SECRET_KEY）。"""
    salt = secrets.token_bytes(SCRYPT_SALT_LEN)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        maxmem=SCRYPT_MAXMEM,
        dklen=SCRYPT_DKLEN,
    )
    salt_b64 = base64.b64encode(salt).decode("ascii")
    dk_b64 = base64.b64encode(dk).decode("ascii")
    return f"scrypt:{SCRYPT_N}:{SCRYPT_R}:{SCRYPT_P}${salt_b64}${dk_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    """定长比对验证 scrypt 密码哈希（严格校验参数上限及固定盐/密钥长度）。"""
    if not isinstance(password, str) or not isinstance(stored_hash, str):
        return False
    parts = stored_hash.split("$")
    if len(parts) != 3:
        return False
    header, salt_b64, dk_b64 = parts
    header_parts = header.split(":")
    if len(header_parts) != 4 or header_parts[0] != "scrypt":
        return False
    try:
        n = int(header_parts[1])
        r = int(header_parts[2])
        p = int(header_parts[3])
        if n <= 1 or (n & (n - 1)) != 0 or n > SCRYPT_MAX_N:
            return False
        if r <= 0 or r > SCRYPT_MAX_R or p <= 0 or p > SCRYPT_MAX_P:
            return False
        salt = base64.b64decode(salt_b64.encode("ascii"), validate=True)
        expected_dk = base64.b64decode(dk_b64.encode("ascii"), validate=True)
        if len(salt) != SCRYPT_SALT_LEN or len(expected_dk) != SCRYPT_DKLEN:
            return False
        needed_mem = max(SCRYPT_MAXMEM, 128 * r * n * 2)
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            maxmem=needed_mem,
            dklen=SCRYPT_DKLEN,
        )
    except (ValueError, TypeError, OverflowError):
        return False
    return secrets.compare_digest(derived, expected_dk)


def hash_session_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def should_set_secure_cookie(request: Request) -> bool:
    """
    判定 Session Cookie 的 Secure 标志：
    - SESSION_COOKIE_SECURE=true/1 → True
    - SESSION_COOKIE_SECURE=false/0 → False
    - SESSION_COOKIE_SECURE=auto → 直连 https 或（TRUST_PROXY_HEADERS=1 且命中 TRUSTED_PROXY_IPS 且 X-Forwarded-Proto 首段为 https）
    """
    mode = get_session_cookie_secure_mode()
    if mode == "true":
        return True
    if mode == "false":
        return False
    return is_request_https(request)


def _public_account_row(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "username": str(row["username"]),
        "must_change_password": bool(row["must_change_password"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _insert_session_in_conn(conn: Any, username: str, ttl_hours: int, now: datetime) -> tuple[str, str]:
    now_iso = _format_utc_iso(now)
    expires_iso = _format_utc_iso(now + timedelta(hours=max(1, int(ttl_hours))))
    raw_token = secrets.token_urlsafe(32)
    token_hash = hash_session_token(raw_token)
    conn.execute(delete(admin_sessions).where(admin_sessions.c.expires_at <= now_iso))
    conn.execute(
        admin_sessions.insert().values(
            token_hash=token_hash,
            username=username,
            created_at=now_iso,
            expires_at=expires_iso,
            last_seen_at=now_iso,
        )
    )
    return raw_token, expires_iso


def get_admin_account(*, db_path: Path | None = None) -> dict[str, Any] | None:
    """读取单管理员公开信息（绝不返回 password_hash）。"""
    with get_conn(db_path=db_path) as conn:
        row = conn.execute(
            select(
                admin_accounts.c.id,
                admin_accounts.c.username,
                admin_accounts.c.must_change_password,
                admin_accounts.c.created_at,
                admin_accounts.c.updated_at,
            ).where(admin_accounts.c.id == ADMIN_ACCOUNT_ID)
        ).mappings().first()
    if row is None:
        return None
    return _public_account_row(row)


def count_active_admin_sessions(*, db_path: Path | None = None) -> int:
    now = _utc_now()
    with get_conn(db_path=db_path) as conn:
        rows = conn.execute(select(admin_sessions.c.expires_at)).all()
    active = 0
    for (expires_raw,) in rows:
        exp_dt = _parse_utc_iso(expires_raw)
        if exp_dt is not None and exp_dt > now:
            active += 1
    return active


def bootstrap_admin_from_env(*, db_path: Path | None = None) -> dict[str, Any]:
    """
    服务启动 init_db() 后调用：
    1. 若同时配置 ADMIN_USERNAME 与 ADMIN_PASSWORD 且库中尚无管理员，创建该账号（must_change_password=False）；
       库中已有管理员时绝不覆盖已有密码；仅配置其中一个变量时记录 WARNING 跳过。
    2. 否则，若 PUBLIC_MODE=1、ADMIN_AUTO_BOOTSTRAP=1、未配置 ADMIN_TOKEN 且库中尚无管理员：
       在 ADVISORY_LOCK_AUTH 写锁内仅由首个抢占成功的 Worker 创建 admin + 随机初始密码（must_change_password=True），
       并仅输出一次醒目初始化日志。
    3. 本地模式（PUBLIC_MODE=0）未配置认证时绝不自动建号，保持免登录直通。
    """
    raw_user = get_admin_bootstrap_username()
    raw_pass = get_admin_bootstrap_password()
    has_user = bool(raw_user)
    has_pass = bool(raw_pass)

    if not has_user and not has_pass:
        if not (is_public_mode() and is_admin_auto_bootstrap_enabled() and not get_admin_token()):
            return {"status": "not_configured"}

        existing = get_admin_account(db_path=db_path)
        if existing is not None:
            return {"status": "skipped_existing", "username": existing["username"]}

        auto_username = "admin"
        auto_password = secrets.token_urlsafe(15)
        pwd_hash = hash_password(auto_password)
        now_iso = _format_utc_iso(_utc_now())

        with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_AUTH) as conn:
            current = conn.execute(
                select(admin_accounts.c.username).where(admin_accounts.c.id == ADMIN_ACCOUNT_ID)
            ).mappings().first()
            if current is not None:
                return {"status": "skipped_existing", "username": str(current["username"])}

            stmt = (
                dialect_insert(conn, admin_accounts)
                .values(
                    id=ADMIN_ACCOUNT_ID,
                    username=auto_username,
                    password_hash=pwd_hash,
                    must_change_password=1,
                    created_at=now_iso,
                    updated_at=now_iso,
                )
                .on_conflict_do_nothing(index_elements=["id"])
            )
            res = conn.execute(stmt)
            if int(res.rowcount or 0) == 0:
                return {"status": "skipped_existing"}

        banner = (
            "\n"
            "============================================================\n"
            "[VPS Radar] 公网模式首次启动已自动初始化管理员账号\n"
            f"  初始用户名: {auto_username}\n"
            f"  一次性随机初始密码: {auto_password}\n"
            "  说明: 首次登录后必须修改密码（支持同时修改用户名），\n"
            "        本密码仅在首次初始化时输出一次，请妥善保存！\n"
            "============================================================"
        )
        logger.warning("%s", banner)
        if not logger.isEnabledFor(logging.WARNING):
            print(banner, file=sys.stderr, flush=True)
        return {
            "status": "auto_created",
            "username": auto_username,
            "must_change_password": True,
        }

    if has_user != has_pass:
        logger.warning(
            "检测到环境变量仅配置了 ADMIN_USERNAME 或 ADMIN_PASSWORD 其中之一，已跳过管理员账号自动初始化"
        )
        return {"status": "incomplete"}

    existing = get_admin_account(db_path=db_path)
    if existing is not None:
        logger.info(
            "数据库中已存在管理员账号 (%s)，跳过环境变量 ADMIN_USERNAME/ADMIN_PASSWORD 自动初始化（不覆盖已有密码）",
            existing["username"],
        )
        return {"status": "skipped_existing", "username": existing["username"]}

    try:
        clean_user = validate_username(raw_user)
        clean_pass = validate_password(raw_pass)
    except AdminAuthValidationError as exc:
        logger.warning("环境变量 ADMIN_USERNAME / ADMIN_PASSWORD 校验未通过，已跳过自动初始化: %s", exc)
        return {"status": "invalid_config", "detail": str(exc)}

    pwd_hash = hash_password(clean_pass)
    now_iso = _format_utc_iso(_utc_now())

    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_AUTH) as conn:
        current = conn.execute(
            select(admin_accounts.c.username).where(admin_accounts.c.id == ADMIN_ACCOUNT_ID)
        ).mappings().first()
        if current is not None:
            logger.info(
                "数据库中已存在管理员账号 (%s)，跳过环境变量自动初始化（不覆盖已有密码）",
                current["username"],
            )
            return {"status": "skipped_existing", "username": str(current["username"])}

        stmt = (
            dialect_insert(conn, admin_accounts)
            .values(
                id=ADMIN_ACCOUNT_ID,
                username=clean_user,
                password_hash=pwd_hash,
                must_change_password=0,
                created_at=now_iso,
                updated_at=now_iso,
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
        res = conn.execute(stmt)
        if int(res.rowcount or 0) == 0:
            logger.info("其他 Worker 已抢先完成管理员账号初始化，当前进程跳过")
            return {"status": "skipped_existing"}

    logger.info("已根据环境变量自动初始化单管理员账号: %s", clean_user)
    return {"status": "created", "username": clean_user, "must_change_password": False}


def create_initial_admin(
    username: str,
    password: str,
    *,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """仅在库中无管理员时创建 id=1 管理员；若已存在抛出 AdminAuthConflictError (409)。"""
    clean_user = validate_username(username)
    clean_pass = validate_password(password)
    pwd_hash = hash_password(clean_pass)
    now_iso = _format_utc_iso(_utc_now())

    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_AUTH) as conn:
        existing = conn.execute(
            select(admin_accounts.c.id).where(admin_accounts.c.id == ADMIN_ACCOUNT_ID)
        ).first()
        if existing is not None:
            raise AdminAuthConflictError("管理员账号已存在，如需修改请使用修改密码或 CLI 重置密码")

        stmt = (
            dialect_insert(conn, admin_accounts)
            .values(
                id=ADMIN_ACCOUNT_ID,
                username=clean_user,
                password_hash=pwd_hash,
                must_change_password=0,
                created_at=now_iso,
                updated_at=now_iso,
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
        res = conn.execute(stmt)
        if int(res.rowcount or 0) == 0:
            raise AdminAuthConflictError("管理员账号已存在，如需修改请使用修改密码或 CLI 重置密码")

    return {
        "id": ADMIN_ACCOUNT_ID,
        "username": clean_user,
        "must_change_password": False,
        "created_at": now_iso,
        "updated_at": now_iso,
    }


def create_initial_admin_with_session(
    username: str,
    password: str,
    *,
    ttl_hours: int | None = None,
    db_path: Path | None = None,
) -> tuple[dict[str, Any], str, str]:
    """在同一事务内创建初始管理员并签发首个会话令牌。"""
    clean_user = validate_username(username)
    clean_pass = validate_password(password)
    pwd_hash = hash_password(clean_pass)
    now = _utc_now()
    now_iso = _format_utc_iso(now)
    effective_ttl = ttl_hours if ttl_hours is not None else get_effective_session_ttl_hours(db_path=db_path)

    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_AUTH) as conn:
        existing = conn.execute(
            select(admin_accounts.c.id).where(admin_accounts.c.id == ADMIN_ACCOUNT_ID)
        ).first()
        if existing is not None:
            raise AdminAuthConflictError("管理员账号已存在，如需修改请使用修改密码或 CLI 重置密码")

        stmt = (
            dialect_insert(conn, admin_accounts)
            .values(
                id=ADMIN_ACCOUNT_ID,
                username=clean_user,
                password_hash=pwd_hash,
                must_change_password=0,
                created_at=now_iso,
                updated_at=now_iso,
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
        res = conn.execute(stmt)
        if int(res.rowcount or 0) == 0:
            raise AdminAuthConflictError("管理员账号已存在，如需修改请使用修改密码或 CLI 重置密码")

        raw_token, expires_iso = _insert_session_in_conn(conn, clean_user, effective_ttl, now)

    account = {
        "id": ADMIN_ACCOUNT_ID,
        "username": clean_user,
        "must_change_password": False,
        "created_at": now_iso,
        "updated_at": now_iso,
    }
    return account, raw_token, expires_iso


def reserve_admin_auth_attempt(
    client_ip: str,
    *,
    db_path: Path | None = None,
) -> tuple[bool, int, str | None]:
    """
    跨 Worker 共享的数据库原子防爆破预占（在执行 scrypt 前调用）：
    - 清理超过滑动窗口的历史记录；
    - 若当前窗口内记录数已达上限，返回 (False, retry_after, None)；
    - 否则原子插入一条不可复用随机 attempt_id 的占位记录并返回 (True, 0, attempt_id)；
    - 验密成功后应调用 release_admin_auth_attempt(attempt_id) 释放，失败则保留计数。
    """
    if not is_rate_limit_enabled():
        return True, 0, None

    bucket_key = f"{ADMIN_AUTH_FAIL_BUCKET}:{client_ip or 'unknown'}"
    now = _utc_now()
    now_iso = _format_utc_iso(now)
    cutoff_iso = _format_utc_iso(now - timedelta(seconds=ADMIN_AUTH_FAIL_WINDOW_SECONDS))
    attempt_id = secrets.token_hex(16)

    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_AUTH) as conn:
        conn.execute(
            delete(admin_auth_attempts).where(admin_auth_attempts.c.created_at <= cutoff_iso)
        )
        rows = conn.execute(
            select(admin_auth_attempts.c.created_at)
            .where(admin_auth_attempts.c.bucket_key == bucket_key)
            .order_by(admin_auth_attempts.c.created_at.asc())
        ).all()

        if len(rows) >= ADMIN_AUTH_FAIL_MAX:
            oldest_dt = _parse_utc_iso(str(rows[0][0]))
            if oldest_dt is not None:
                rem = (
                    oldest_dt + timedelta(seconds=ADMIN_AUTH_FAIL_WINDOW_SECONDS) - now
                ).total_seconds()
                retry_after = max(1, int(math.ceil(rem)))
            else:
                retry_after = ADMIN_AUTH_FAIL_WINDOW_SECONDS
            return False, retry_after, None

        conn.execute(
            admin_auth_attempts.insert().values(
                attempt_id=attempt_id,
                bucket_key=bucket_key,
                created_at=now_iso,
            )
        )
    return True, 0, attempt_id


def release_admin_auth_attempt(
    attempt_id: str | None,
    *,
    db_path: Path | None = None,
) -> None:
    """按不可复用的随机 attempt_id 释放单次防爆破占位记录，杜绝迟到释放误删新占位。"""
    if not attempt_id or not isinstance(attempt_id, str):
        return
    try:
        with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_AUTH) as conn:
            conn.execute(
                delete(admin_auth_attempts).where(
                    admin_auth_attempts.c.attempt_id == attempt_id
                )
            )
    except Exception:
        logger.warning("释放管理员防爆破占位记录失败: attempt_id=%s", attempt_id, exc_info=True)


def authenticate_and_create_admin_session(
    username: str,
    password: str,
    *,
    ttl_hours: int | None = None,
    db_path: Path | None = None,
) -> tuple[dict[str, Any], str, str] | None:
    """
    原子化登录验密与会话签发（彻底消除改密/重置与并发登录的竞态窗口）：
    1. 锁外读取当前 (username, password_hash) 快照并完成 scrypt 验密；
    2. 验密通过后在 ADVISORY_LOCK_AUTH 写事务内复核当前记录与快照完全一致，
       若期间已改密/重置则拒绝签发返回 None，未变化则同事务清理过期会话并签发新会话。
    """
    clean_user = username.strip() if isinstance(username, str) else ""
    pwd_str = password if isinstance(password, str) else ""

    with get_conn(db_path=db_path) as conn:
        row = conn.execute(
            select(admin_accounts).where(admin_accounts.c.id == ADMIN_ACCOUNT_ID)
        ).mappings().first()

    if row is None:
        verify_password(pwd_str, _DUMMY_SCRYPT_HASH)
        return None

    snap_user = str(row["username"])
    snap_hash = str(row["password_hash"])
    user_ok = bool(clean_user) and secrets.compare_digest(
        clean_user.encode("utf-8"),
        snap_user.encode("utf-8"),
    )
    pwd_ok = verify_password(pwd_str, snap_hash)
    if not (user_ok and pwd_ok):
        return None

    effective_ttl = ttl_hours if ttl_hours is not None else get_effective_session_ttl_hours(db_path=db_path)
    now = _utc_now()

    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_AUTH) as conn:
        current = conn.execute(
            select(admin_accounts).where(admin_accounts.c.id == ADMIN_ACCOUNT_ID)
        ).mappings().first()
        if current is None:
            return None
        cur_user = str(current["username"])
        cur_hash = str(current["password_hash"])
        if not (
            secrets.compare_digest(cur_user.encode("utf-8"), snap_user.encode("utf-8"))
            and secrets.compare_digest(cur_hash.encode("utf-8"), snap_hash.encode("utf-8"))
        ):
            return None

        raw_token, expires_iso = _insert_session_in_conn(conn, cur_user, effective_ttl, now)
        account = _public_account_row(current)

    return account, raw_token, expires_iso


def verify_admin_credentials(
    username: str,
    password: str,
    *,
    db_path: Path | None = None,
) -> dict[str, Any] | None:
    """校验管理员用户名与密码（用户名不存在或错误时仍执行等量 scrypt 校验防时序侧信道）。"""
    clean_user = username.strip() if isinstance(username, str) else ""
    pwd_str = password if isinstance(password, str) else ""

    with get_conn(db_path=db_path) as conn:
        row = conn.execute(
            select(admin_accounts).where(admin_accounts.c.id == ADMIN_ACCOUNT_ID)
        ).mappings().first()

    if row is None:
        verify_password(pwd_str, _DUMMY_SCRYPT_HASH)
        return None

    stored_user = str(row["username"])
    stored_hash = str(row["password_hash"])
    user_ok = bool(clean_user) and secrets.compare_digest(
        clean_user.encode("utf-8"),
        stored_user.encode("utf-8"),
    )
    pwd_ok = verify_password(pwd_str, stored_hash)
    if user_ok and pwd_ok:
        return _public_account_row(row)
    return None


def create_admin_session(
    username: str,
    ttl_hours: int | None = None,
    *,
    db_path: Path | None = None,
) -> tuple[str, str]:
    """生成随机 session token，仅存 SHA-256 摘要，惰性清理过期会话，返回 (raw_token, expires_at)。"""
    effective_ttl = ttl_hours if ttl_hours is not None else get_effective_session_ttl_hours(db_path=db_path)
    now = _utc_now()
    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_AUTH) as conn:
        return _insert_session_in_conn(conn, username, effective_ttl, now)


def get_admin_session(
    raw_token: str | None,
    *,
    db_path: Path | None = None,
) -> dict[str, Any] | None:
    """按 SHA-256 查找有效且未过期会话；低频节流刷新 last_seen_at（默认间隔 >= 5 分钟）。"""
    if not raw_token or not isinstance(raw_token, str):
        return None
    cleaned = raw_token.strip()
    if not cleaned:
        return None

    token_hash = hash_session_token(cleaned)
    now = _utc_now()
    now_iso = _format_utc_iso(now)

    with get_conn(db_path=db_path) as conn:
        row = conn.execute(
            select(
                admin_sessions.c.token_hash,
                admin_sessions.c.username,
                admin_sessions.c.created_at,
                admin_sessions.c.expires_at,
                admin_sessions.c.last_seen_at,
                admin_accounts.c.username.label("account_username"),
                admin_accounts.c.must_change_password.label("must_change_password"),
            )
            .select_from(
                admin_sessions.join(
                    admin_accounts,
                    admin_accounts.c.id == ADMIN_ACCOUNT_ID,
                )
            )
            .where(admin_sessions.c.token_hash == token_hash)
        ).mappings().first()

    if row is None:
        return None

    expires_dt = _parse_utc_iso(str(row["expires_at"]))
    if expires_dt is None or expires_dt <= now:
        return None

    last_seen_str = str(row["last_seen_at"])
    last_seen_dt = _parse_utc_iso(last_seen_str)
    should_refresh = (
        last_seen_dt is None
        or (now - last_seen_dt).total_seconds() >= SESSION_LAST_SEEN_REFRESH_SECONDS
    )
    if should_refresh:
        try:
            with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_AUTH) as wconn:
                wconn.execute(
                    update(admin_sessions)
                    .where(
                        and_(
                            admin_sessions.c.token_hash == token_hash,
                            admin_sessions.c.last_seen_at == last_seen_str,
                        )
                    )
                    .values(last_seen_at=now_iso)
                )
            last_seen_str = now_iso
        except Exception:
            logger.warning("刷新管理员会话 last_seen_at 失败（已忽略，不影响当前请求）", exc_info=True)

    return {
        "username": str(row["account_username"] or row["username"]),
        "must_change_password": bool(row["must_change_password"]),
        "created_at": str(row["created_at"]),
        "expires_at": str(row["expires_at"]),
        "last_seen_at": last_seen_str,
    }


def revoke_admin_session(raw_token: str | None, *, db_path: Path | None = None) -> bool:
    if not raw_token or not isinstance(raw_token, str):
        return False
    cleaned = raw_token.strip()
    if not cleaned:
        return False
    token_hash = hash_session_token(cleaned)
    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_AUTH) as conn:
        res = conn.execute(
            delete(admin_sessions).where(admin_sessions.c.token_hash == token_hash)
        )
    return int(res.rowcount or 0) > 0


def revoke_all_admin_sessions(*, db_path: Path | None = None) -> int:
    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_AUTH) as conn:
        res = conn.execute(delete(admin_sessions))
    return int(res.rowcount or 0)


def change_admin_password(
    current_password: str,
    new_password: str,
    *,
    new_username: str | None = None,
    required_session_token: str | None = None,
    issue_new_session: bool = True,
    ttl_hours: int | None = None,
    db_path: Path | None = None,
) -> tuple[dict[str, Any], str | None, str | None]:
    """
    校验旧密码并在同一事务内更新密码哈希（及可选新用户名）、清除 must_change_password、吊销全部存量会话；
    若传入 required_session_token（Session Cookie 认证路径），在写锁事务内复核该会话仍存在且未过期，
    彻底阻断并发 CLI 重置吊销后的滞后改密；
    若账号当前处于 must_change_password=True，禁止新密码与当前初始密码相同；
    若 issue_new_session=True，则在同事务签发带最新用户名的新会话令牌返回。
    """
    with get_conn(db_path=db_path) as conn:
        row = conn.execute(
            select(admin_accounts).where(admin_accounts.c.id == ADMIN_ACCOUNT_ID)
        ).mappings().first()
    if row is None:
        raise AdminAuthNotFoundError("尚未初始化管理员账号")

    cur_pwd_str = current_password if isinstance(current_password, str) else ""
    if not verify_password(cur_pwd_str, str(row["password_hash"])):
        raise AdminAuthInvalidCredentialsError("当前密码不正确")

    clean_new_pass = validate_password(new_password)
    clean_new_user = (
        validate_username(new_username)
        if new_username is not None and new_username.strip() != ""
        else None
    )
    if bool(row["must_change_password"]) and clean_new_pass == cur_pwd_str:
        raise AdminAuthValidationError("新密码不能与初始密码相同，请设置新的密码")

    new_hash = hash_password(clean_new_pass)
    effective_ttl = ttl_hours if ttl_hours is not None else get_effective_session_ttl_hours(db_path=db_path)

    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_AUTH) as conn:
        now = _utc_now()
        now_iso = _format_utc_iso(now)
        if required_session_token is not None:
            cleaned_req_tok = required_session_token.strip() if isinstance(required_session_token, str) else ""
            if not cleaned_req_tok:
                raise AdminAuthSessionRevokedError("当前登录会话已失效，请重新登录")
            req_token_hash = hash_session_token(cleaned_req_tok)
            sess_row = conn.execute(
                select(admin_sessions.c.expires_at).where(
                    admin_sessions.c.token_hash == req_token_hash
                )
            ).mappings().first()
            if sess_row is None:
                raise AdminAuthSessionRevokedError("当前登录会话已失效，请重新登录")
            sess_exp = _parse_utc_iso(str(sess_row["expires_at"]))
            if sess_exp is None or sess_exp <= now:
                raise AdminAuthSessionRevokedError("当前登录会话已失效，请重新登录")

        current = conn.execute(
            select(admin_accounts).where(admin_accounts.c.id == ADMIN_ACCOUNT_ID)
        ).mappings().first()
        if current is None:
            raise AdminAuthNotFoundError("尚未初始化管理员账号")
        if not verify_password(cur_pwd_str, str(current["password_hash"])):
            raise AdminAuthInvalidCredentialsError("当前密码不正确")
        if bool(current["must_change_password"]) and clean_new_pass == cur_pwd_str:
            raise AdminAuthValidationError("新密码不能与初始密码相同，请设置新的密码")

        target_username = clean_new_user if clean_new_user is not None else str(current["username"])
        conn.execute(
            update(admin_accounts)
            .where(admin_accounts.c.id == ADMIN_ACCOUNT_ID)
            .values(
                username=target_username,
                password_hash=new_hash,
                must_change_password=0,
                updated_at=now_iso,
            )
        )
        conn.execute(delete(admin_sessions))

        raw_token: str | None = None
        expires_iso: str | None = None
        if issue_new_session:
            raw_token, expires_iso = _insert_session_in_conn(
                conn, target_username, effective_ttl, now
            )

        account = {
            "id": ADMIN_ACCOUNT_ID,
            "username": target_username,
            "must_change_password": False,
            "created_at": str(current["created_at"]),
            "updated_at": now_iso,
        }
    return account, raw_token, expires_iso


def reset_admin_password(
    new_password: str,
    *,
    username: str | None = None,
    must_change_password: bool = False,
    forbid_same_if_must_change: bool = False,
    issue_new_session: bool = False,
    ttl_hours: int | None = None,
    db_path: Path | None = None,
) -> tuple[dict[str, Any], str | None, str | None]:
    """
    无需旧密码重置管理员密码（供 ADMIN_TOKEN 认证或运维 CLI 使用），
    在同一事务内更新密码哈希（及可选新用户名与 must_change_password 状态）并强制吊销全部存量会话。
    """
    clean_new_pass = validate_password(new_password)
    clean_user = validate_username(username) if username is not None and username.strip() != "" else None
    new_hash = hash_password(clean_new_pass)
    now = _utc_now()
    now_iso = _format_utc_iso(now)
    effective_ttl = ttl_hours if ttl_hours is not None else get_effective_session_ttl_hours(db_path=db_path)
    must_change_int = 1 if must_change_password else 0

    with get_write_conn(db_path=db_path, lock_id=ADVISORY_LOCK_AUTH) as conn:
        current = conn.execute(
            select(admin_accounts).where(admin_accounts.c.id == ADMIN_ACCOUNT_ID)
        ).mappings().first()
        if current is None:
            raise AdminAuthNotFoundError("尚未初始化管理员账号，请先执行 init-admin 创建账号")

        if (
            forbid_same_if_must_change
            and bool(current["must_change_password"])
            and verify_password(clean_new_pass, str(current["password_hash"]))
        ):
            raise AdminAuthValidationError("新密码不能与初始密码相同，请设置新的密码")

        target_username = clean_user if clean_user is not None else str(current["username"])
        conn.execute(
            update(admin_accounts)
            .where(admin_accounts.c.id == ADMIN_ACCOUNT_ID)
            .values(
                username=target_username,
                password_hash=new_hash,
                must_change_password=must_change_int,
                updated_at=now_iso,
            )
        )
        conn.execute(delete(admin_sessions))

        raw_token: str | None = None
        expires_iso: str | None = None
        if issue_new_session:
            raw_token, expires_iso = _insert_session_in_conn(
                conn, target_username, effective_ttl, now
            )

        account = {
            "id": ADMIN_ACCOUNT_ID,
            "username": target_username,
            "must_change_password": bool(must_change_int),
            "created_at": str(current["created_at"]),
            "updated_at": now_iso,
        }
    return account, raw_token, expires_iso
