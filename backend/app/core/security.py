"""Password hashing (stdlib scrypt) and JWT Bearer authentication helpers."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import math
import secrets
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db
from app.models.user import User

bearer_scheme = HTTPBearer(auto_error=False)

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 64


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    salt_b64 = base64.urlsafe_b64encode(salt).decode("ascii")
    hash_b64 = base64.urlsafe_b64encode(derived).decode("ascii")
    return f"scrypt${salt_b64}${hash_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        scheme, salt_b64, hash_b64 = stored_hash.split("$", 2)
        if scheme != "scrypt":
            return False
        salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
        expected = base64.urlsafe_b64decode(hash_b64.encode("ascii"))
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=_SCRYPT_N,
            r=_SCRYPT_R,
            p=_SCRYPT_P,
            dklen=_SCRYPT_DKLEN,
        )
        return hmac.compare_digest(derived, expected)
    except Exception:
        return False


async def hash_password_async(password: str) -> str:
    return await asyncio.to_thread(hash_password, password)


async def verify_password_async(password: str, stored_hash: str) -> bool:
    return await asyncio.to_thread(verify_password, password, stored_hash)


def compute_password_fingerprint(password_hash: str) -> str:
    settings = get_settings()
    return hmac.new(
        settings.jwt_secret_key.encode("utf-8"),
        (password_hash or "").encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:16]


def _derive_scoped_token_key(purpose: str) -> str:
    settings = get_settings()
    return hmac.new(
        settings.jwt_secret_key.encode("utf-8"),
        f"lumen:scoped:{purpose}:v1".encode(),
        hashlib.sha256,
    ).hexdigest()


def create_scoped_token(
    subject: str,
    *,
    purpose: str,
    expires_minutes: int | float = 30,
    extra_claims: dict[str, Any] | None = None,
) -> str:
    settings = get_settings()
    now = datetime.now(UTC)
    expire = now + timedelta(minutes=expires_minutes)
    payload: dict[str, Any] = {
        **(extra_claims or {}),
        "sub": subject,
        "purpose": purpose,
        "typ": f"scoped:{purpose}",
        "iat": int(now.timestamp()),
        "exp": int(expire.timestamp()),
    }
    return jwt.encode(
        payload,
        _derive_scoped_token_key(purpose),
        algorithm=settings.jwt_algorithm,
    )


def decode_scoped_token(
    token: str,
    *,
    expected_purpose: str,
) -> dict[str, Any] | None:
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            _derive_scoped_token_key(expected_purpose),
            algorithms=[settings.jwt_algorithm],
            options={"require": ["exp", "sub", "purpose"]},
        )
    except jwt.PyJWTError:
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("purpose") != expected_purpose:
        return None
    if payload.get("typ") not in (None, f"scoped:{expected_purpose}"):
        return None
    sub = payload.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        return None
    return payload


def create_access_token(user_id: str, *, password_hash: str | None = None) -> str:
    settings = get_settings()
    now = datetime.now(UTC)
    expire = now + timedelta(minutes=settings.access_token_expire_minutes)
    payload: dict[str, Any] = {
        "sub": user_id,
        "typ": "access",
        "iat": int(now.timestamp()),
        "exp": int(expire.timestamp()),
    }
    if password_hash is not None:
        payload["pfp"] = compute_password_fingerprint(password_hash)
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def decode_access_token_payload(token: str) -> dict[str, Any]:
    settings = get_settings()
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret_key,
            algorithms=[settings.jwt_algorithm],
            options={"require": ["exp", "sub"]},
        )
        if not isinstance(payload, dict):
            raise jwt.InvalidTokenError("Invalid token payload")
        if "purpose" in payload:
            raise jwt.InvalidTokenError("Scoped token cannot be used as access token")
        if payload.get("typ") not in (None, "access"):
            raise jwt.InvalidTokenError("Invalid token type")
        sub = payload.get("sub")
        if not isinstance(sub, str) or not sub.strip():
            raise jwt.InvalidTokenError("Missing subject")
        return payload
    except jwt.PyJWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="登录已过期或凭证无效，请重新登录",
        ) from exc


def decode_access_token(token: str) -> str:
    payload = decode_access_token_payload(token)
    return str(payload["sub"])


def is_token_payload_expired(payload: dict[str, Any]) -> bool:
    exp = payload.get("exp")
    if exp is None:
        return False
    if isinstance(exp, bool):
        return True
    try:
        exp_ts = float(exp)
    except (TypeError, ValueError):
        return True
    if not math.isfinite(exp_ts):
        return True
    return time.time() >= exp_ts


def verify_token_password_fingerprint(payload: dict[str, Any], user: User) -> bool:
    if "pfp" in payload:
        token_pfp = payload.get("pfp")
        if not isinstance(token_pfp, str) or not token_pfp:
            return False
        expected = compute_password_fingerprint(getattr(user, "password_hash", "") or "")
        return hmac.compare_digest(token_pfp, expected)
    prefs = user.preferences if isinstance(user.preferences, dict) else {}
    if prefs.get("_password_changed_at"):
        return False
    return True


async def get_authenticated_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> User:
    """Authenticate Bearer JWT without enforcing `must_change_password` (only for `/auth/me` and
    `/auth/change-password`)."""
    raw_token = credentials.credentials if credentials else None
    if not raw_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="请先登录",
        )
    payload = decode_access_token_payload(raw_token)
    user_id = str(payload["sub"])
    user = await db.get(User, user_id)
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="用户不存在或已被禁用",
        )
    if not verify_token_password_fingerprint(payload, user):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="密码已变更或登录已失效，请重新登录",
        )
    return user


async def get_current_user(
    user: User = Depends(get_authenticated_user),
) -> User:
    if bool(getattr(user, "must_change_password", False)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="首次登录请先修改默认密码后再继续使用",
            headers={"X-Lumen-Error-Code": "PASSWORD_CHANGE_REQUIRED"},
        )
    return user


async def require_admin(current_user: User = Depends(get_current_user)) -> User:
    if not bool(getattr(current_user, "is_admin", False)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="仅超级管理员可执行此操作",
        )
    return current_user
