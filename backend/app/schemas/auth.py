"""Pydantic v2 schemas for User Registration (nickname + alphanumeric username + password) and Login."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal
from urllib.parse import unquote

from pydantic import BaseModel, EmailStr, Field, TypeAdapter, field_validator

from app.agents.memory import MAX_USER_MEMORIES, sanitize_memory_items
from app.core.installation import MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH

USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9]+$")
PHONE_PATTERN = re.compile(r"^\+?[0-9]{6,20}$")
_email_adapter = TypeAdapter(EmailStr)


class RegisterRequest(BaseModel):
    nickname: str = Field(..., min_length=1, max_length=100)
    username: str = Field(..., min_length=2, max_length=64)
    password: str = Field(..., min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)
    email: str | None = Field(default=None, max_length=255)
    phone: str | None = Field(default=None, max_length=32)

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("密码不能全为空格")
        return v

    @field_validator("nickname")
    @classmethod
    def validate_nickname(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("昵称不能为空")
        return cleaned

    @field_validator("username")
    @classmethod
    def validate_username(cls, v: str) -> str:
        cleaned = v.strip()
        if len(cleaned) < 2:
            raise ValueError("用户名长度至少 2 个字符")
        if not USERNAME_PATTERN.fullmatch(cleaned):
            raise ValueError("用户名仅支持英文字母和数字，不支持特殊符号")
        return cleaned

    @field_validator("email")
    @classmethod
    def validate_optional_email(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip().lower()
        if not cleaned:
            return None
        _email_adapter.validate_python(cleaned)
        return cleaned

    @field_validator("phone")
    @classmethod
    def validate_optional_phone(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return None
        if not PHONE_PATTERN.fullmatch(cleaned):
            raise ValueError("手机号格式不正确")
        return cleaned


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=MAX_PASSWORD_LENGTH)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=MAX_PASSWORD_LENGTH)
    new_password: str = Field(..., min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)

    @field_validator("new_password")
    @classmethod
    def validate_new_password(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("新密码长度至少 6 位且不能全为空格")
        return v


class UserPreferencesUpdate(BaseModel):
    custom_instructions: str | None = Field(default=None, max_length=8000)
    generation_mode: Literal["manual", "smart", "auto"] | None = None
    media_tier: Literal["auto", "economy", "quality"] | None = None
    learn_from_generations: bool | None = None
    ai_watermark: bool | None = None
    preferred_models: dict[str, str] | None = None
    agent_model: str | None = Field(default=None, max_length=64)
    agent_thinking_effort: str | None = Field(default=None, max_length=32)
    agent_web_search: bool | None = None
    agent_budget_cny: float | None = Field(default=None, gt=0.0, le=100000.0)
    memories: list[dict[str, Any]] | None = None

    @field_validator("generation_mode", "media_tier", mode="before")
    @classmethod
    def normalize_mode_or_tier(cls, v: Any) -> Any:
        if v is None:
            return None
        if isinstance(v, str):
            return v.strip().lower()
        return v

    @field_validator("preferred_models")
    @classmethod
    def validate_preferred_models(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        if v is None:
            return None
        if len(v) > 32:
            raise ValueError("preferred_models 最多支持 32 项配置")
        cleaned: dict[str, str] = {}
        for k, val in v.items():
            ks = str(k or "").strip()
            vs = str(val or "").strip()
            if not ks or len(ks) > 64 or len(vs) > 128:
                raise ValueError("preferred_models 键值长度超出限制")
            cleaned[ks] = vs
        return cleaned

    @field_validator("memories")
    @classmethod
    def validate_memories(cls, v: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
        if v is None:
            return None
        return sanitize_memory_items(v, max_items=MAX_USER_MEMORIES)


class UserProfileUpdate(BaseModel):
    nickname: str | None = Field(default=None, max_length=100)
    email: str | None = Field(default=None, max_length=255)
    phone: str | None = Field(default=None, max_length=32)
    bio: str | None = Field(default=None, max_length=200)
    avatar_url: str | None = Field(default=None, max_length=2048)

    @field_validator("avatar_url")
    @classmethod
    def validate_optional_avatar_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return ""
        if (
            "\\" in cleaned
            or ".." in cleaned
            or ".." in unquote(cleaned)
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned)
        ):
            raise ValueError("头像地址包含非法字符")
        if not (cleaned.startswith("/static/") or cleaned.startswith("http://") or cleaned.startswith("https://")):
            raise ValueError("头像地址格式无效")
        return cleaned

    @field_validator("nickname")
    @classmethod
    def validate_nickname(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("昵称不能为空")
        return cleaned

    @field_validator("email")
    @classmethod
    def validate_optional_email(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip().lower()
        if not cleaned:
            return ""
        _email_adapter.validate_python(cleaned)
        return cleaned

    @field_validator("phone")
    @classmethod
    def validate_optional_phone(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return ""
        if not PHONE_PATTERN.fullmatch(cleaned):
            raise ValueError("手机号格式不正确")
        return cleaned


class UserRead(BaseModel):
    id: str
    username: str
    nickname: str
    email: str | None = None
    phone: str | None = None
    avatar_url: str | None = None
    preferences: dict[str, Any] = Field(default_factory=dict)
    is_admin: bool = False
    must_change_password: bool = False
    created_at: datetime

    model_config = {"from_attributes": True}


class AuthTokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserRead
