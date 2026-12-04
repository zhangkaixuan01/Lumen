"""User Registration (unique alphanumeric username), Login, and Session Profile endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.memory import MAX_USER_MEMORIES, sanitize_memory_items
from app.core.database import get_db
from app.core.security import (
    create_access_token,
    get_current_user,
    hash_password,
    verify_password,
)
from app.models.team import Team
from app.models.user import User
from app.schemas.auth import (
    AuthTokenResponse,
    LoginRequest,
    RegisterRequest,
    UserPreferencesUpdate,
    UserProfileUpdate,
    UserRead,
)

router = APIRouter(prefix="/auth", tags=["auth"])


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
        password_hash=hash_password(payload.password),
        email=payload.email,
        phone=payload.phone,
    )
    db.add(user)
    await db.flush()
    db.add(
        Team(
            owner_id=user.id,
            name=f"{(user.nickname or user.username).strip()}的团队",
            is_default=True,
        )
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该用户名或邮箱已被使用，请更换后重试",
        ) from exc
    await db.refresh(user)

    token = create_access_token(user.id)
    return AuthTokenResponse(
        access_token=token,
        user=UserRead.model_validate(user),
    )


@router.post("/login", response_model=AuthTokenResponse)
async def login_user(
    payload: LoginRequest,
    db: AsyncSession = Depends(get_db),
) -> AuthTokenResponse:
    uname = payload.username.strip()
    user = await db.scalar(select(User).where(func.lower(User.username) == uname.lower()))
    if user is None or not verify_password(payload.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="用户名或密码不正确",
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="账号已被禁用",
        )

    token = create_access_token(user.id)
    return AuthTokenResponse(
        access_token=token,
        user=UserRead.model_validate(user),
    )


@router.get("/me", response_model=UserRead)
async def get_me(current_user: User = Depends(get_current_user)) -> UserRead:
    return UserRead.model_validate(current_user)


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
        if k == "memories" and v is not None:
            v = sanitize_memory_items(v, max_items=MAX_USER_MEMORIES)
        merged[k] = v
    user.preferences = merged
    flag_modified(user, "preferences")
    await db.commit()
    await db.refresh(user)
    return UserRead.model_validate(user)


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
    if "bio" in data and data["bio"] is not None:
        merged = dict(user.preferences or {})
        merged["bio"] = data["bio"].strip()
        user.preferences = merged
        flag_modified(user, "preferences")
    await db.commit()
    await db.refresh(user)
    return UserRead.model_validate(user)
