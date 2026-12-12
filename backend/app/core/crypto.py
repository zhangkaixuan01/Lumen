"""Symmetric encryption for per-user secrets (e.g. personal Volcengine API keys) at rest."""

from __future__ import annotations

import base64
import hashlib
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import get_settings


@lru_cache(maxsize=1)
def _fernet() -> Fernet:
    digest = hashlib.sha256(
        f"lumen-user-secrets::{get_settings().jwt_secret_key}".encode()
    ).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(plain: str) -> str:
    if not plain:
        return ""
    return _fernet().encrypt(plain.encode()).decode("ascii")


def decrypt_secret_checked(token: str) -> tuple[str, bool]:
    """Decrypt a Fernet ciphertext and report whether decryption succeeded.

    Returns `(plaintext, True)` when `token` is empty or decrypts cleanly, and
    `("", False)` when `JWT_SECRET_KEY` rotated or the ciphertext is corrupted.
    """
    if not token:
        return "", True
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8"), True
    except (InvalidToken, ValueError):
        return "", False


def decrypt_secret(token: str) -> str:
    return decrypt_secret_checked(token)[0]


def mask_secret(raw: str) -> str:
    if not raw:
        return ""
    if len(raw) <= 8:
        return "•" * len(raw)
    return f"{raw[:4]}••••••{raw[-4:]}"


def is_masked_secret(raw: str) -> bool:
    clean = (raw or "").strip()
    if not clean:
        return False
    return "••••" in clean or set(clean) == {"•"}
