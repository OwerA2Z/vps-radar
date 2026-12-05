from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from app.config import get_app_secret_key, get_app_secret_key_previous

ENCRYPTED_PREFIX = "enc:v1:"
_KEY_DERIVATION_PREFIX = "vps-radar:secret:v1:"


class CryptoDecryptionError(Exception):
    """静态加密凭据无法解密（缺少 APP_SECRET_KEY 或密钥不匹配 / 密文损坏）。"""


def _derive_fernet_key(raw_key: str) -> bytes:
    digest = hashlib.sha256(f"{_KEY_DERIVATION_PREFIX}{raw_key}".encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def _build_fernet() -> MultiFernet | None:
    primary = get_app_secret_key()
    if not primary:
        return None
    fernets = [Fernet(_derive_fernet_key(primary))]
    previous = get_app_secret_key_previous()
    if previous and previous != primary:
        fernets.append(Fernet(_derive_fernet_key(previous)))
    return MultiFernet(fernets)


def is_encryption_enabled() -> bool:
    return bool(get_app_secret_key())


def is_encrypted_secret(value: str | None) -> bool:
    return isinstance(value, str) and value.startswith(ENCRYPTED_PREFIX)


def is_forbidden_plaintext_secret(value: str | None) -> bool:
    """未启用静态加密时，禁止明文凭据以系统保留密文前缀 enc:v1: 开头，避免读回误判为密文导致整体降级。"""
    return bool(value) and (not is_encryption_enabled()) and is_encrypted_secret(value)


def encrypt_secret(plaintext: str | None) -> str:
    """
    若配置了 APP_SECRET_KEY，使用 Fernet 对非空凭据加密并返回 'enc:v1:...'；
    未配置时保持明文以向后兼容零配置部署。
    """
    if not plaintext:
        return ""
    fernet = _build_fernet()
    if fernet is None:
        return plaintext
    token = fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")
    return f"{ENCRYPTED_PREFIX}{token}"


def decrypt_secret(stored: str | None) -> str:
    """
    透明解密持久化凭据：
    - 空值返回空串；
    - 非 'enc:v1:' 前缀按旧明文兼容返回；
    - 'enc:v1:' 密文在未配置 APP_SECRET_KEY 或密钥不匹配/损坏时严格抛出 CryptoDecryptionError，
      绝不将密文当作明文放行。
    """
    if not stored:
        return ""
    if not stored.startswith(ENCRYPTED_PREFIX):
        return stored

    fernet = _build_fernet()
    if fernet is None:
        raise CryptoDecryptionError("检测到加密凭据但未配置 APP_SECRET_KEY")

    raw_token = stored[len(ENCRYPTED_PREFIX) :]
    try:
        token_bytes = raw_token.encode("ascii")
    except UnicodeEncodeError:
        raise CryptoDecryptionError("加密凭据格式无效") from None

    try:
        plaintext_bytes = fernet.decrypt(token_bytes)
        return plaintext_bytes.decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError):
        raise CryptoDecryptionError("加密凭据解密失败，请检查 APP_SECRET_KEY 配置") from None
