"""Personal settings: each user's own Volcengine API keys (encrypted at rest)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db
from app.core.security import get_current_user
from app.core.user_credentials import (
    MISSING_DEEPSEEK_KEY_DETAIL,
    USER_CREDENTIAL_KEYS,
    apply_user_credentials_patch,
    read_user_credentials,
)
from app.models.user import User
from app.providers.dashscope import (
    BAILIAN_CONSOLE_URL,
    probe_dashscope_connection,
    resolve_dashscope_base_url,
)
from app.providers.deepseek import DeepSeekAPIError, fetch_deepseek_user_balance
from app.providers.volcengine.client import (
    ARK_OPEN_MANAGEMENT_URL,
    VolcengineProbeCategory,
    VolcengineProbeStatus,
    probe_volcengine_models,
)

router = APIRouter(prefix="/settings", tags=["settings"])


class ProviderFieldState(BaseModel):
    value: str = ""
    configured: bool = False


class ProviderSettingsRead(BaseModel):
    fields: dict[str, ProviderFieldState] = Field(default_factory=dict)
    deepseek_enabled: bool = False
    ark_enabled: bool = False
    speech_enabled: bool = False
    dashscope_enabled: bool = False


class ProviderSettingsUpdate(BaseModel):
    """Partial update: omitted/None = unchanged, empty string = remove my key."""

    model_config = ConfigDict(extra="ignore")

    deepseek_api_key: str | None = None
    volcengine_ark_api_key: str | None = None
    volcengine_speech_api_key: str | None = None
    dashscope_api_key: str | None = None
    dashscope_endpoint: str | None = None


class DeepSeekBalanceInfo(BaseModel):
    currency: str = "CNY"
    total_balance: str = "0.00"
    granted_balance: str = "0.00"
    topped_up_balance: str = "0.00"


class DeepSeekBalanceRead(BaseModel):
    is_available: bool = False
    balance_infos: list[DeepSeekBalanceInfo] = Field(default_factory=list)


class DeepSeekBalanceQuery(BaseModel):
    api_key: str | None = None


class VolcengineModelCheckQuery(BaseModel):
    api_key: str | None = None


class VolcengineModelProbeItem(BaseModel):
    model_id: str
    label: str
    category: VolcengineProbeCategory
    status: VolcengineProbeStatus
    detail: str


class VolcengineModelCheckRead(BaseModel):
    checked_at: str
    open_management_url: str = ARK_OPEN_MANAGEMENT_URL
    models: list[VolcengineModelProbeItem] = Field(default_factory=list)


class DashScopeCheckQuery(BaseModel):
    api_key: str | None = None
    endpoint: str | None = None


class DashScopeCheckRead(BaseModel):
    ok: bool = False
    status: str = "error"
    detail: str = ""
    resolved_base_url: str = ""
    checked_at: str
    console_url: str = BAILIAN_CONSOLE_URL


_UNMASKED_CREDENTIAL_FIELDS = frozenset({"dashscope_endpoint"})


def mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "•" * len(value)
    return f"{value[:4]}••••••{value[-4:]}"


def _build_state(user: User) -> ProviderSettingsRead:
    creds = read_user_credentials(user)
    fields = {
        key: ProviderFieldState(
            value=creds.get(key, "") if key in _UNMASKED_CREDENTIAL_FIELDS else mask_secret(creds.get(key, "")),
            configured=bool(creds.get(key)),
        )
        for key in USER_CREDENTIAL_KEYS
    }
    return ProviderSettingsRead(
        fields=fields,
        deepseek_enabled=bool(creds.get("deepseek_api_key")),
        ark_enabled=bool(creds.get("volcengine_ark_api_key")),
        speech_enabled=bool(creds.get("volcengine_speech_api_key")),
        dashscope_enabled=bool(creds.get("dashscope_api_key") and creds.get("dashscope_endpoint")),
    )


@router.get("/providers", response_model=ProviderSettingsRead)
async def get_my_provider_settings(
    current_user: User = Depends(get_current_user),
) -> ProviderSettingsRead:
    return _build_state(current_user)


@router.put("/providers", response_model=ProviderSettingsRead)
async def update_my_provider_settings(
    payload: ProviderSettingsUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ProviderSettingsRead:
    patch = payload.model_dump(exclude_unset=True)
    raw_dash_ep = patch.get("dashscope_endpoint")
    if isinstance(raw_dash_ep, str) and raw_dash_ep.strip():
        try:
            resolve_dashscope_base_url(raw_dash_ep.strip())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    apply_user_credentials_patch(current_user, patch)
    await db.commit()
    await db.refresh(current_user)
    return _build_state(current_user)


@router.get("/providers/deepseek/balance", response_model=DeepSeekBalanceRead)
async def get_my_deepseek_balance(
    current_user: User = Depends(get_current_user),
) -> DeepSeekBalanceRead:
    creds = read_user_credentials(current_user)
    api_key = creds.get("deepseek_api_key", "").strip()
    if not api_key:
        raise HTTPException(status_code=400, detail=MISSING_DEEPSEEK_KEY_DETAIL)

    try:
        result = await fetch_deepseek_user_balance(
            api_key, base_url=get_settings().deepseek_base_url
        )
    except DeepSeekAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return DeepSeekBalanceRead.model_validate(result)


@router.post("/providers/deepseek/balance", response_model=DeepSeekBalanceRead)
async def query_my_deepseek_balance(
    payload: DeepSeekBalanceQuery | None = None,
    current_user: User = Depends(get_current_user),
) -> DeepSeekBalanceRead:
    raw_key = (payload.api_key or "").strip() if payload else ""
    draft_key = "" if ("••••" in raw_key or (raw_key and set(raw_key) == {"•"})) else raw_key
    creds = read_user_credentials(current_user)
    api_key = draft_key or creds.get("deepseek_api_key", "").strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="请先填写或保存你的 DeepSeek API Key")

    try:
        result = await fetch_deepseek_user_balance(
            api_key, base_url=get_settings().deepseek_base_url
        )
    except DeepSeekAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return DeepSeekBalanceRead.model_validate(result)


@router.post("/providers/volcengine/check-models", response_model=VolcengineModelCheckRead)
async def check_my_volcengine_models(
    payload: VolcengineModelCheckQuery | None = None,
    current_user: User = Depends(get_current_user),
) -> VolcengineModelCheckRead:
    raw_key = (payload.api_key or "").strip() if payload else ""
    draft_key = "" if ("••••" in raw_key or (raw_key and set(raw_key) == {"•"})) else raw_key
    creds = read_user_credentials(current_user)
    api_key = draft_key or creds.get("volcengine_ark_api_key", "").strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="请先填写或保存你的火山方舟 API Key")

    result = await probe_volcengine_models(
        api_key,
        base_url=get_settings().volcengine_ark_base_url,
    )
    return VolcengineModelCheckRead.model_validate(result)


@router.post("/providers/dashscope/check", response_model=DashScopeCheckRead)
async def check_my_dashscope_connection(
    payload: DashScopeCheckQuery | None = None,
    current_user: User = Depends(get_current_user),
) -> DashScopeCheckRead:
    raw_key = (payload.api_key or "").strip() if payload else ""
    draft_key = "" if ("••••" in raw_key or (raw_key and set(raw_key) == {"•"})) else raw_key
    draft_ep = (payload.endpoint or "").strip() if payload else ""
    creds = read_user_credentials(current_user)
    api_key = draft_key or creds.get("dashscope_api_key", "").strip()
    endpoint = draft_ep or creds.get("dashscope_endpoint", "").strip()
    result = await probe_dashscope_connection(api_key, endpoint)
    return DashScopeCheckRead.model_validate(result)
