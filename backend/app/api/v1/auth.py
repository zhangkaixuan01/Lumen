"""User Registration (unique alphanumeric username), Login, and Session Profile endpoints."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.memory import MAX_USER_MEMORIES, sanitize_memory_items
from app.core.database import get_db, release_readonly_tx
from app.core.redis import publish_user_revocation
from app.core.security import (
    create_access_token,
    get_authenticated_user,
    get_current_user,
    hash_password_async,
    verify_password_async,
)
from app.models.team import Team
from app.models.user import User
from app.schemas.auth import (
    AuthTokenResponse,
    ChangePasswordRequest,
    LoginRequest,
    RegisterRequest,
    UserPreferencesUpdate,
    UserProfileUpdate,
    UserRead,
)
from app.storage import get_storage_provider
from app.storage.auth import extract_storage_object_key, normalize_storage_object_key
from app.storage.base import cleanup_orphan_storage_keys

router = APIRouter(prefix="/auth", tags=["auth"])

MAX_AVATAR_BYTES = 10 * 1024 * 1024  # 10 MB


def _detect_avatar_image_mime(raw: bytes) -> tuple[str, str]:
    """Validate raster image magic bytes (PNG / JPEG / WEBP / GIF; blocks SVG XSS)."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp", ".webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", ".gif"
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="仅支持上传 JPG、PNG、WEBP 或 GIF 格式的头像图片",
    )


async def _try_delete_owned_avatar(old_url: str | None, user_id: str) -> None:
    """Best-effort cleanup of a user's previous uploaded avatar object."""
    if not old_url or not user_id:
        return
    try:
        storage = get_storage_provider()
        raw_key = extract_storage_object_key(old_url, storage=storage)
        object_key = normalize_storage_object_key(raw_key)
        if object_key and object_key.startswith(f"avatars/{user_id}/"):
            await storage.delete(object_key)
    except Exception:
        pass


def _serialize_user_read(user: User) -> UserRead:
    """Serialize UserRead while hiding internal `_`-prefixed preference metadata."""
    raw_prefs = user.preferences if isinstance(user.preferences, dict) else {}
    public_prefs = {k: v for k, v in raw_prefs.items() if not str(k).startswith("_")}
    return UserRead.model_validate(user).model_copy(update={"preferences": public_prefs})


@router.post(
    "/register",
    response_model=AuthTokenResponse,
    status_code=status.HTTP_201_CREATED,
)
async def register_user(
    payload: RegisterRequest,
    db: AsyncSession = Depends(get_db),
) -> AuthTokenResponse:
    existing = await db.scalar(
        select(User).where(func.lower(User.username) == payload.username.lower())
    )
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该用户名已被使用，请更换其他用户名",
        )

    user = User(
        username=payload.username,
        nickname=payload.nickname,
        password_hash=await hash_password_async(payload.password),
        email=payload.email,
        phone=payload.phone,
        is_admin=False,
    )
    try:
        db.add(user)
        await db.flush()
        db.add(
            Team(
                owner_id=user.id,
                name=f"{(user.nickname or user.username).strip()}的团队",
                is_default=True,
            )
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该用户名或邮箱已被使用，请更换后重试",
        ) from exc
    await db.refresh(user)

    token = create_access_token(user.id, password_hash=user.password_hash)
    return AuthTokenResponse(
        access_token=token,
        user=_serialize_user_read(user),
    )


@router.post("/login", response_model=AuthTokenResponse)
async def login_user(
    payload: LoginRequest,
    db: AsyncSession = Depends(get_db),
) -> AuthTokenResponse:
    uname = payload.username.strip()
    user = await db.scalar(select(User).where(func.lower(User.username) == uname.lower()))
    if user is None or not await verify_password_async(payload.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="用户名或密码不正确",
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="账号已被禁用",
        )

    token = create_access_token(user.id, password_hash=user.password_hash)
    return AuthTokenResponse(
        access_token=token,
        user=_serialize_user_read(user),
    )


@router.get("/me", response_model=UserRead)
async def get_me(current_user: User = Depends(get_authenticated_user)) -> UserRead:
    return _serialize_user_read(current_user)


@router.post("/change-password", response_model=AuthTokenResponse)
async def change_password(
    payload: ChangePasswordRequest,
    current_user: User = Depends(get_authenticated_user),
    db: AsyncSession = Depends(get_db),
) -> AuthTokenResponse:
    user = await _load_user_for_preferences_update(db, current_user)
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="用户不存在或已被禁用",
        )
    if not await verify_password_async(payload.current_password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="当前密码不正确",
        )
    if payload.new_password == payload.current_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="新密码不能与当前密码相同",
        )
    user.password_hash = await hash_password_async(payload.new_password)
    user.must_change_password = False
    prefs = dict(user.preferences or {})
    prefs["_password_changed_at"] = int(datetime.now(UTC).timestamp())
    user.preferences = prefs
    flag_modified(user, "preferences")
    await db.commit()
    try:
        await publish_user_revocation(current_user.id, "password_changed")
    except Exception:
        pass
    await db.refresh(user)
    token = create_access_token(user.id, password_hash=user.password_hash)
    return AuthTokenResponse(
        access_token=token,
        user=_serialize_user_read(user),
    )


async def _load_user_for_preferences_update(db: AsyncSession, fallback_user: User) -> User:
    stmt = (
        select(User)
        .where(User.id == fallback_user.id)
        .execution_options(populate_existing=True)
    )
    if db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql":
        stmt = stmt.with_for_update()
    return (await db.scalar(stmt)) or fallback_user


@router.patch("/preferences", response_model=UserRead)
async def update_user_preferences(
    payload: UserPreferencesUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UserRead:
    user = await _load_user_for_preferences_update(db, current_user)
    merged = dict(user.preferences or {})
    for k, v in payload.model_dump(exclude_unset=True).items():
        if str(k).startswith("_"):
            continue
        if k == "memories" and v is not None:
            v = sanitize_memory_items(v, max_items=MAX_USER_MEMORIES)
        merged[k] = v
    user.preferences = merged
    flag_modified(user, "preferences")
    await db.commit()
    await db.refresh(user)
    return _serialize_user_read(user)


@router.patch("/profile", response_model=UserRead)
async def update_user_profile(
    payload: UserProfileUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UserRead:
    data = payload.model_dump(exclude_unset=True)
    user = (
        await _load_user_for_preferences_update(db, current_user)
        if "bio" in data and data["bio"] is not None
        else current_user
    )
    if data.get("nickname"):
        user.nickname = data["nickname"]
    if "email" in data and data["email"] is not None:
        user.email = data["email"] or None
    if "phone" in data and data["phone"] is not None:
        user.phone = data["phone"] or None
    if "avatar_url" in data and data["avatar_url"] is not None:
        user.avatar_url = data["avatar_url"] or None
    if "bio" in data and data["bio"] is not None:
        merged = dict(user.preferences or {})
        merged["bio"] = data["bio"].strip()
        user.preferences = merged
        flag_modified(user, "preferences")
    await db.commit()
    await db.refresh(user)
    return _serialize_user_read(user)


@router.post("/avatar", response_model=UserRead)
async def upload_user_avatar(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UserRead:
    await release_readonly_tx(db)
    raw = await file.read(MAX_AVATAR_BYTES + 1)
    if not raw:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="上传的头像文件为空")
    if len(raw) > MAX_AVATAR_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="头像图片大小不能超过 10MB",
        )
    mime_type, ext = _detect_avatar_image_mime(raw)

    storage = get_storage_provider()
    object_key = storage.build_object_key(
        category=f"avatars/{current_user.id}",
        filename=f"avatar{ext}",
        content_type=mime_type,
    )
    stored = await storage.put_bytes(raw, object_key=object_key, content_type=mime_type)

    try:
        user = await _load_user_for_preferences_update(db, current_user)
        old_url = user.avatar_url
        user.avatar_url = stored.public_url
        await db.commit()
    except BaseException:
        try:
            await db.rollback()
        except BaseException:
            pass
        await cleanup_orphan_storage_keys(storage, [stored.object_key])
        raise
    await db.refresh(user)

    if old_url and old_url != stored.public_url:
        await _try_delete_owned_avatar(old_url, user.id)
    return _serialize_user_read(user)


@router.delete("/avatar", response_model=UserRead)
async def delete_user_avatar(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UserRead:
    user = await _load_user_for_preferences_update(db, current_user)
    old_url = user.avatar_url
    user.avatar_url = None
    await db.commit()
    await db.refresh(user)

    if old_url:
        await _try_delete_owned_avatar(old_url, user.id)
    return _serialize_user_read(user)
