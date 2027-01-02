"""Personal settings: each user's own Volcengine API keys (encrypted at rest)."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.crypto import is_masked_secret, mask_secret
from app.core.database import get_db, release_readonly_tx
from app.core.security import get_current_user
from app.core.user_credentials import (
    MISSING_DEEPSEEK_KEY_DETAIL,
    USER_CREDENTIAL_KEYS,
    credential_revision,
    inspect_user_credentials,
    read_user_credentials,
    updated_user_credentials,
)
from app.models.user import User
from app.providers.dashscope import (
    BAILIAN_CONSOLE_URL,
    probe_dashscope_connection,
    resolve_dashscope_base_url,
)
from app.providers.dashscope.audio import (
    probe_dashscope_audio_connection,
    resolve_dashscope_audio_base_url,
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
    unreadable: bool = False


class ProviderSettingsRead(BaseModel):
    revision: str
    fields: dict[str, ProviderFieldState] = Field(default_factory=dict)
    deepseek_enabled: bool = False
    ark_enabled: bool = False
    speech_enabled: bool = False
    dashscope_enabled: bool = False
    dashscope_audio_enabled: bool = False
    dashscope_key_enabled: bool = False
    dashscope_workspace_enabled: bool = False
    minimax_enabled: bool = False
    kling_enabled: bool = False
    volcengine_icl_enabled: bool = False
    volcengine_icl_train_enabled: bool = False


class ProviderSettingsUpdate(BaseModel):
    """Partial update: omitted/None = unchanged, empty string = remove my key."""

    model_config = ConfigDict(extra="ignore")

    expected_revision: str | None = Field(None, max_length=64)
    confirm_unreadable: list[str] = Field(default_factory=list, max_length=len(USER_CREDENTIAL_KEYS))
    deepseek_api_key: str | None = None
    volcengine_ark_api_key: str | None = None
    volcengine_speech_api_key: str | None = None
    volcengine_speech_app_id: str | None = None
    volcengine_speech_access_token: str | None = None
    volcengine_icl_speaker_id: str | None = None
    dashscope_api_key: str | None = None
    dashscope_endpoint: str | None = None
    minimax_api_key: str | None = None
    kling_api_key: str | None = None
    kling_access_key: str | None = None
    kling_secret_key: str | None = None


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
    model_id: str | None = None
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


class MinimaxCheckQuery(BaseModel):
    api_key: str | None = None


class MinimaxCheckRead(BaseModel):
    ok: bool = False
    status: str = "error"
    detail: str = ""
    resolved_base_url: str = ""
    checked_at: str
    console_url: str = "https://platform.minimaxi.com"


class KlingCheckQuery(BaseModel):
    api_key: str | None = None
    access_key: str | None = None
    secret_key: str | None = None


class KlingCheckRead(BaseModel):
    ok: bool = False
    status: str = "error"
    detail: str = ""
    auth_mode: str = ""
    resolved_base_url: str = ""
    checked_at: str
    console_url: str = "https://app.klingai.com/cn/dev"


_UNMASKED_CREDENTIAL_FIELDS = frozenset(
    {
        "dashscope_endpoint",
        "volcengine_speech_app_id",
        "volcengine_icl_speaker_id",
    }
)


def _unmasked_draft_or_empty(raw: str | None) -> str:
    val = (raw or "").strip()
    if not val or "•" in val or is_masked_secret(val):
        return ""
    return val


def _settings_snapshot(user: User) -> tuple[dict[str, str], set[str]]:
    if not isinstance(user.provider_credentials, dict):
        raise HTTPException(
            status_code=409,
            detail="模型配置无法读取，请联系管理员恢复原配置",
            headers={"X-Lumen-Error-Code": "provider_settings_unreadable"},
        )
    return inspect_user_credentials(user)


def _build_state(user: User) -> ProviderSettingsRead:
    creds, unreadable = _settings_snapshot(user)
    fields = {
        key: ProviderFieldState(
            value=creds.get(key, "") if key in _UNMASKED_CREDENTIAL_FIELDS else mask_secret(creds.get(key, "")),
            configured=bool(creds.get(key)),
            unreadable=key in unreadable,
        )
        for key in USER_CREDENTIAL_KEYS
    }
    speech_enabled = bool(
        creds.get("volcengine_speech_api_key")
        or (creds.get("volcengine_speech_app_id") and creds.get("volcengine_speech_access_token"))
    )
    volcengine_icl_train_enabled = bool(
        creds.get("volcengine_speech_app_id") and creds.get("volcengine_speech_access_token")
    )
    dashscope_key_enabled = bool(creds.get("dashscope_api_key"))
    dashscope_workspace_enabled = bool(creds.get("dashscope_api_key") and creds.get("dashscope_endpoint"))
    minimax_enabled = bool(creds.get("minimax_api_key"))
    kling_enabled = bool(
        creds.get("kling_api_key") or (creds.get("kling_access_key") and creds.get("kling_secret_key"))
    )
    return ProviderSettingsRead(
        fields=fields,
        revision=credential_revision(user, unreadable),
        deepseek_enabled=bool(creds.get("deepseek_api_key")),
        ark_enabled=bool(creds.get("volcengine_ark_api_key")),
        speech_enabled=speech_enabled,
        dashscope_enabled=dashscope_workspace_enabled,
        dashscope_audio_enabled=dashscope_key_enabled,
        dashscope_key_enabled=dashscope_key_enabled,
        dashscope_workspace_enabled=dashscope_workspace_enabled,
        minimax_enabled=minimax_enabled,
        kling_enabled=kling_enabled,
        volcengine_icl_enabled=speech_enabled,
        volcengine_icl_train_enabled=volcengine_icl_train_enabled,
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
    patch = payload.model_dump(exclude_unset=True, include=set(USER_CREDENTIAL_KEYS))
    raw_dash_ep = patch.get("dashscope_endpoint")
    if isinstance(raw_dash_ep, str) and raw_dash_ep.strip() and not is_masked_secret(raw_dash_ep):
        try:
            resolve_dashscope_base_url(raw_dash_ep.strip())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if db.get_bind().dialect.name == "sqlite":
        # SQLite ignores FOR UPDATE. Reserve the writer before refreshing a stale session.
        await db.execute(
            update(User)
            .where(User.id == current_user.id)
            .values(updated_at=User.updated_at)
            .execution_options(synchronize_session=False)
        )
    stmt = (
        select(User)
        .where(User.id == current_user.id, User.is_active.is_(True))
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    user = await db.scalar(stmt)
    if user is None:
        raise HTTPException(status_code=401, detail="登录已失效")
    _, unreadable = _settings_snapshot(user)
    if payload.expected_revision is not None and payload.expected_revision != credential_revision(user, unreadable):
        raise HTTPException(status_code=409, detail="模型配置已变更，请重新打开设置后再保存")
    candidate = updated_user_credentials(user, patch)
    affected = {k for k in unreadable if user.provider_credentials[k] != candidate.get(k)}
    if affected and (not payload.expected_revision or affected != set(payload.confirm_unreadable)):
        raise HTTPException(status_code=409, detail="原配置无法读取，请先确认要替换或清除的字段")
    user.provider_credentials = candidate
    await db.commit()
    await db.refresh(user)
    return _build_state(user)


@router.get("/providers/deepseek/balance", response_model=DeepSeekBalanceRead)
async def get_my_deepseek_balance(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DeepSeekBalanceRead:
    creds = read_user_credentials(current_user)
    api_key = creds.get("deepseek_api_key", "").strip()
    if not api_key:
        raise HTTPException(status_code=400, detail=MISSING_DEEPSEEK_KEY_DETAIL)

    await release_readonly_tx(db)
    try:
        result = await fetch_deepseek_user_balance(api_key, base_url=get_settings().deepseek_base_url)
    except DeepSeekAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return DeepSeekBalanceRead.model_validate(result)


@router.post("/providers/deepseek/balance", response_model=DeepSeekBalanceRead)
async def query_my_deepseek_balance(
    payload: DeepSeekBalanceQuery | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DeepSeekBalanceRead:
    raw_key = (payload.api_key or "").strip() if payload else ""
    draft_key = "" if is_masked_secret(raw_key) else raw_key
    creds = read_user_credentials(current_user)
    api_key = draft_key or creds.get("deepseek_api_key", "").strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="请先填写或保存你的 DeepSeek API Key")

    await release_readonly_tx(db)
    try:
        result = await fetch_deepseek_user_balance(api_key, base_url=get_settings().deepseek_base_url)
    except DeepSeekAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return DeepSeekBalanceRead.model_validate(result)


@router.post("/providers/volcengine/check-models", response_model=VolcengineModelCheckRead)
async def check_my_volcengine_models(
    payload: VolcengineModelCheckQuery | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> VolcengineModelCheckRead:
    raw_key = (payload.api_key or "").strip() if payload else ""
    draft_key = "" if is_masked_secret(raw_key) else raw_key
    creds = read_user_credentials(current_user)
    api_key = draft_key or creds.get("volcengine_ark_api_key", "").strip()
    if not api_key:
        raise HTTPException(status_code=400, detail="请先填写或保存你的火山方舟 API Key")

    await release_readonly_tx(db)
    result = await probe_volcengine_models(
        api_key,
        base_url=get_settings().volcengine_ark_base_url,
        **({"model_id": payload.model_id} if payload and payload.model_id else {}),
    )
    return VolcengineModelCheckRead.model_validate(result)


@router.post("/providers/dashscope/check", response_model=DashScopeCheckRead)
async def check_my_dashscope_connection(
    payload: DashScopeCheckQuery | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DashScopeCheckRead:
    raw_key = (payload.api_key or "").strip() if payload else ""
    draft_key = "" if is_masked_secret(raw_key) else raw_key
    draft_ep = (payload.endpoint or "").strip() if payload else ""
    creds = read_user_credentials(current_user)
    api_key = draft_key or creds.get("dashscope_api_key", "").strip()
    endpoint = draft_ep or creds.get("dashscope_endpoint", "").strip()
    await release_readonly_tx(db)
    if endpoint:
        result = await probe_dashscope_connection(api_key, endpoint)
        return DashScopeCheckRead.model_validate(result)
    if api_key:
        ok, detail = await probe_dashscope_audio_connection(api_key)
        if ok and "Qwen-Image" not in detail:
            detail = (
                "百炼 API Key 连通正常（基础能力就绪 · 补专属域名可解锁 HappyWan："
                "声音复刻可用，Qwen-Image 3.0 Pro / Wan 2.7 Image Pro 生图、"
                "Wan 3.0 / Wan 3.0 Prime 视频、Wan 2.2 数字人口型、Qwen 3.8 Omni 均已就绪；"
                "如需 HappyWan / HappyWan Prime 视频请再配置业务空间专属部署 URL）"
            )
        status = (
            "available"
            if ok
            else (
                "unreachable"
                if "无法连接" in detail
                else ("auth_error" if ("无效" in detail or "无权" in detail) else "error")
            )
        )
        return DashScopeCheckRead(
            ok=ok,
            status=status,
            detail=detail,
            resolved_base_url=resolve_dashscope_audio_base_url(None),
            checked_at=datetime.now(UTC).isoformat(),
            console_url=BAILIAN_CONSOLE_URL,
        )
    result = await probe_dashscope_connection(api_key, endpoint)
    return DashScopeCheckRead.model_validate(result)


@router.post("/providers/minimax/check", response_model=MinimaxCheckRead)
async def check_my_minimax_connection(
    payload: MinimaxCheckQuery | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MinimaxCheckRead:
    from app.providers.minimax import MINIMAX_CONSOLE_URL, probe_minimax_connection

    draft_key = _unmasked_draft_or_empty(payload.api_key if payload else None)
    creds = read_user_credentials(current_user)
    eff_key = draft_key or creds.get("minimax_api_key", "").strip()
    await release_readonly_tx(db)
    result = await probe_minimax_connection(
        api_key=eff_key,
        base_url=get_settings().minimax_base_url,
    )
    if isinstance(result, dict):
        data = dict(result)
        data.setdefault("checked_at", datetime.now(UTC).isoformat())
        data.setdefault("console_url", MINIMAX_CONSOLE_URL)
        return MinimaxCheckRead.model_validate(data)
    return MinimaxCheckRead.model_validate(result)


@router.post("/providers/kling/check", response_model=KlingCheckRead)
async def check_my_kling_connection(
    payload: KlingCheckQuery | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> KlingCheckRead:
    from app.providers.kling import KLING_CONSOLE_URL, probe_kling_connection

    draft_api_key = _unmasked_draft_or_empty(payload.api_key if payload else None)
    draft_ak = _unmasked_draft_or_empty(payload.access_key if payload else None)
    draft_sk = _unmasked_draft_or_empty(payload.secret_key if payload else None)
    creds = read_user_credentials(current_user)
    explicitly_cleared_api_key = bool(
        payload is not None and payload.api_key is not None and payload.api_key.strip() == ""
    )
    eff_ak = draft_ak or creds.get("kling_access_key", "").strip()
    eff_sk = draft_sk or creds.get("kling_secret_key", "").strip()
    if draft_api_key:
        eff_api_key = draft_api_key
    elif (draft_ak or draft_sk) or (explicitly_cleared_api_key and (eff_ak or eff_sk)):
        eff_api_key = ""
    else:
        eff_api_key = creds.get("kling_api_key", "").strip()
    await release_readonly_tx(db)
    result = await probe_kling_connection(
        api_key=eff_api_key,
        access_key=eff_ak,
        secret_key=eff_sk,
        base_url=get_settings().kling_base_url,
    )
    if isinstance(result, dict):
        data = dict(result)
        data.setdefault("checked_at", datetime.now(UTC).isoformat())
        data.setdefault("console_url", KLING_CONSOLE_URL)
        return KlingCheckRead.model_validate(data)
    return KlingCheckRead.model_validate(result)
