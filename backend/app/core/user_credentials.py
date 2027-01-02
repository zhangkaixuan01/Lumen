"""Per-user model provider credentials (每个人只用自己的火山引擎 Key，未配置则无法生成).

Only the personal API keys live per user. Base URLs, default models and any
OpenAI-compatible vendor stay global in `.env`. A user's generation request
NEVER falls back to `.env` keys or to the canvas owner's keys.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import get_settings
from app.core.crypto import decrypt_secret_checked, encrypt_secret, is_masked_secret
from app.models.user import User
from app.providers.registry import (
    ALLOWED_AGENT_SPECS,
    ModelRegistry,
    get_registry_for_credentials,
)
from app.providers.volcengine.audio import is_seed_audio_1_5_model, is_seed_icl_2_0_model

USER_CREDENTIAL_KEYS: tuple[str, ...] = (
    "deepseek_api_key",
    "volcengine_ark_api_key",
    "volcengine_speech_api_key",
    "volcengine_speech_app_id",
    "volcengine_speech_access_token",
    "volcengine_icl_speaker_id",
    "dashscope_api_key",
    "dashscope_endpoint",
    "minimax_api_key",
    "kling_api_key",
    "kling_access_key",
    "kling_secret_key",
)

MISSING_DEEPSEEK_KEY_DETAIL = "未配置 DeepSeek API Key，请先在「个人设置 → 模型服务配置」中配置你自己的 Key"
MISSING_ARK_KEY_DETAIL = "未配置火山方舟 API Key，请先在「个人设置 → 模型服务配置」中配置你自己的 Key"
MISSING_AGENT_ARK_KEY_DETAIL = (
    "当前所选 Agent 主脑需要火山方舟 API Key，请先在「个人设置 → 模型服务配置」中配置你自己的 Key"
)
MISSING_SPEECH_KEY_DETAIL = "未配置豆包语音 API Key，请先在「个人设置 → 模型服务配置」中配置你自己的 Key"
MISSING_DASHSCOPE_KEY_DETAIL = (
    "未配置阿里云百炼 API Key，请先在「个人设置 → 模型服务」中填写你的百炼 API Key 与业务空间 ID"
)
MISSING_DASHSCOPE_KEY_ONLY_DETAIL = "未配置阿里云百炼 API Key，请先在「个人设置 → 模型服务配置」中填写你的百炼 API Key"
MISSING_DASHSCOPE_AUDIO_KEY_DETAIL = (
    "未配置阿里云百炼 API Key，请先在「个人设置 → 模型服务」中填写你的百炼 API Key"
    "（Qwen3-TTS-VC / CosyVoice v3 声音复刻无需强制填写业务空间域名）"
)
MISSING_DASHSCOPE_ENDPOINT_DETAIL = (
    "未配置阿里云百炼业务空间 ID 或专属域名（HappyWan 必须使用 "
    "https://{WorkspaceId}.{region}.maas.aliyuncs.com），请先在「个人设置 → 模型服务」中补充"
)
MISSING_MINIMAX_KEY_DETAIL = "未配置 MiniMax API Key，请先在「个人设置 → 模型服务配置」中填写你的 MiniMax API Key"
MISSING_KLING_KEY_DETAIL = (
    "未配置快手可灵凭证（API Key 或 Access Key + Secret Key），请先在「个人设置 → 模型服务配置」中填写"
)
MISSING_OPENAI_KEY_DETAIL = "未配置 OpenAI / OpenAI 兼容 API Key，请先配置对应的 API Key"


def inspect_user_credentials(user: User | None) -> tuple[dict[str, str], set[str]]:
    if user is None or not isinstance(user.provider_credentials, dict):
        return {}, set()
    raw = user.provider_credentials
    values: dict[str, str] = {}
    unreadable: set[str] = set()
    for key in USER_CREDENTIAL_KEYS:
        token = raw.get(key)
        if token is None or token == "":
            continue
        plain, valid = decrypt_secret_checked(token) if isinstance(token, str) else ("", False)
        if not valid:
            unreadable.add(key)
        elif plain:
            values[key] = plain
    return values, unreadable


def read_user_credentials(user: User | None) -> dict[str, str]:
    return inspect_user_credentials(user)[0]


def credential_revision(user: User, unreadable: set[str]) -> str:
    """Bind edits to the encrypted snapshot *and* its readability on this instance."""
    snapshot = json.dumps([user.id, user.provider_credentials, sorted(unreadable)], sort_keys=True)
    return hashlib.sha256(snapshot.encode()).hexdigest()


def updated_user_credentials(user: User, patch: dict[str, str | None]) -> dict[str, Any]:
    """None = unchanged, '' = remove, masked placeholder = unchanged, other = encrypt & store."""
    stored: dict[str, Any] = dict(user.provider_credentials or {})
    # Older clients sent empty values for the opposite Kling mode on any draft,
    # including a masked placeholder. Ignore only those ambiguous companion clears.
    pair = {"kling_access_key", "kling_secret_key"}
    keep = set()
    if is_masked_secret(patch.get("kling_api_key") or ""):
        keep.update(pair)
    if any(is_masked_secret(patch.get(k) or "") for k in pair):
        keep.add("kling_api_key")
    updated_non_empty: set[str] = set()
    for key, value in patch.items():
        if key not in USER_CREDENTIAL_KEYS or value is None:
            continue
        clean = value.strip()
        if is_masked_secret(clean) or (value and not clean):
            continue
        if clean:
            stored[key] = encrypt_secret(clean)
            updated_non_empty.add(key)
        elif key not in keep:
            stored.pop(key, None)
    has_new_kling_api_key = "kling_api_key" in updated_non_empty
    has_new_kling_ak_sk = bool(pair & updated_non_empty)
    if has_new_kling_api_key and not has_new_kling_ak_sk:
        stored.pop("kling_access_key", None)
        stored.pop("kling_secret_key", None)
    elif has_new_kling_ak_sk and not has_new_kling_api_key:
        stored.pop("kling_api_key", None)
    return stored


def apply_user_credentials_patch(user: User, patch: dict[str, str | None]) -> None:
    user.provider_credentials = updated_user_credentials(user, patch)
    flag_modified(user, "provider_credentials")


def registry_for_user(user: User | None) -> ModelRegistry:
    creds = read_user_credentials(user)
    try:
        return get_registry_for_credentials(
            deepseek_api_key=creds.get("deepseek_api_key", ""),
            ark_api_key=creds.get("volcengine_ark_api_key", ""),
            speech_api_key=creds.get("volcengine_speech_api_key", ""),
            speech_app_id=creds.get("volcengine_speech_app_id", ""),
            speech_access_token=creds.get("volcengine_speech_access_token", ""),
            icl_speaker_id=creds.get("volcengine_icl_speaker_id", ""),
            dashscope_api_key=creds.get("dashscope_api_key", ""),
            dashscope_base_url=creds.get("dashscope_endpoint", ""),
            minimax_api_key=creds.get("minimax_api_key", ""),
            kling_api_key=creds.get("kling_api_key", ""),
            kling_access_key=creds.get("kling_access_key", ""),
            kling_secret_key=creds.get("kling_secret_key", ""),
        )
    except TypeError:
        try:
            return get_registry_for_credentials(
                deepseek_api_key=creds.get("deepseek_api_key", ""),
                ark_api_key=creds.get("volcengine_ark_api_key", ""),
                speech_api_key=creds.get("volcengine_speech_api_key", ""),
                speech_app_id=creds.get("volcengine_speech_app_id", ""),
                speech_access_token=creds.get("volcengine_speech_access_token", ""),
                icl_speaker_id=creds.get("volcengine_icl_speaker_id", ""),
                dashscope_api_key=creds.get("dashscope_api_key", ""),
                dashscope_base_url=creds.get("dashscope_endpoint", ""),
            )
        except TypeError:
            try:
                return get_registry_for_credentials(
                    deepseek_api_key=creds.get("deepseek_api_key", ""),
                    ark_api_key=creds.get("volcengine_ark_api_key", ""),
                    speech_api_key=creds.get("volcengine_speech_api_key", ""),
                    dashscope_api_key=creds.get("dashscope_api_key", ""),
                    dashscope_base_url=creds.get("dashscope_endpoint", ""),
                )
            except TypeError:
                return get_registry_for_credentials(
                    deepseek_api_key=creds.get("deepseek_api_key", ""),
                    ark_api_key=creds.get("volcengine_ark_api_key", ""),
                    speech_api_key=creds.get("volcengine_speech_api_key", ""),
                )


async def resolve_user_registry(
    db: AsyncSession,
    user_id: str | None,
) -> ModelRegistry:
    """Registry bound strictly to the requesting user's own keys (never canvas owner)."""
    user: User | None = await db.get(User, user_id) if user_id else None
    return registry_for_user(user)


def _is_ark_seed_audio_1_5(model_spec: str | None) -> bool:
    return is_seed_audio_1_5_model(model_spec)


def _extract_provider_prefix(model_spec: str | None) -> str:
    raw = (model_spec or "").strip().lower()
    if not raw:
        return ""
    if ":" in raw:
        prov = raw.split(":", 1)[0].strip()
        if prov == "bailian":
            return "dashscope"
        if prov in ("ark", "doubao"):
            return "volcengine"
        return prov
    if raw in ("deepseek", "deepseek-tts", "deepseek-flash", "deepseek-v4-pro") or raw.startswith("deepseek-"):
        return "deepseek"
    if raw == "volcengine" or raw.startswith(
        ("doubao-", "seed-", "seedream-", "seedance-", "seed-icl-", "icl-2", "icl2")
    ):
        return "volcengine"
    if (
        raw
        in (
            "dashscope",
            "bailian",
            "happywan",
            "happy-wan",
            "happywan-prime",
            "happy-wan-prime",
            "wan",
            "wanx",
            "qwen",
            "cosyvoice",
            "z-image",
            "voice-enrollment",
        )
        or raw.startswith(
            (
                "happywan",
                "happy-wan",
                "wan",
                "wanx",
                "qwen",
                "cosyvoice",
                "z-image",
                "dashscope-",
                "bailian-",
            )
        )
        or "happywan" in raw
        or "happy-wan" in raw
    ):
        return "dashscope"
    if raw in ("minimax", "hailuo") or raw.startswith(("minimax", "hailuo", "speech-2", "speech-0", "music-")):
        return "minimax"
    if raw == "kling" or raw.startswith("kling"):
        return "kling"
    return ""


def _has_kling_credentials(creds_or_settings: dict[str, Any] | Any) -> bool:
    if isinstance(creds_or_settings, dict):
        api_key = str(creds_or_settings.get("kling_api_key") or "").strip()
        ak = str(creds_or_settings.get("kling_access_key") or "").strip()
        sk = str(creds_or_settings.get("kling_secret_key") or "").strip()
    else:
        api_key = str(getattr(creds_or_settings, "kling_api_key", "") or "").strip()
        ak = str(getattr(creds_or_settings, "kling_access_key", "") or "").strip()
        sk = str(getattr(creds_or_settings, "kling_secret_key", "") or "").strip()
    return bool(api_key or (ak and sk))


def _requires_dashscope_workspace_endpoint(model_spec: str | None) -> bool:
    """Return True strictly for `happywan` / `happywan-prime` which reject generic DashScope domains upfront."""
    raw = (model_spec or "").strip().lower()
    if not raw:
        return False
    bare = raw.split(":", 1)[1].strip() if ":" in raw else raw
    norm = bare.replace("_", "-")
    return norm.startswith(("happywan", "happy-wan")) or "happywan" in norm or "happy-wan" in norm


def _normalize_agent_spec_alias(spec: str | None) -> str:
    normalized = (spec or "").strip()
    norm_low = normalized.lower()
    if norm_low in (
        "deepseek-v4-pro",
        "deepseek-flash",
        "deepseek:deepseek-v4-pro",
        "deepseek:deepseek-flash",
    ):
        bare = norm_low.split(":", 1)[-1]
        return f"deepseek:{bare}"
    if norm_low in (
        "doubao-seed-evolving",
        "volcengine:doubao-seed-evolving",
        "ark:doubao-seed-evolving",
    ):
        return "volcengine:doubao-seed-evolving"
    return normalized


def _resolve_restricted_agent_provider(
    model_spec: str | None,
    *,
    default_agent_spec: str | None,
    has_deepseek_key: bool,
    has_ark_key: bool,
) -> str:
    raw_clean = (model_spec or "").strip()
    norm_default = _normalize_agent_spec_alias(default_agent_spec)
    if norm_default not in ALLOWED_AGENT_SPECS:
        norm_default = "deepseek:deepseek-flash"
    if not raw_clean:
        if norm_default == "volcengine:doubao-seed-evolving" or (not has_deepseek_key and has_ark_key):
            return "volcengine"
        return _extract_provider_prefix(norm_default) or "deepseek"
    normalized = _normalize_agent_spec_alias(raw_clean)
    if normalized not in ALLOWED_AGENT_SPECS:
        normalized = norm_default
    return _extract_provider_prefix(normalized) or "deepseek"


def require_user_credentials_for_generation(
    user: User | None,
    *,
    modality: str | None = None,
    requires_agent: bool = False,
    model_spec: str | None = None,
) -> None:
    """Raise HTTP 400 if the requesting user has not configured the required API key."""
    creds = read_user_credentials(user)
    prefix = _extract_provider_prefix(model_spec)
    if requires_agent:
        agent_prov = _resolve_restricted_agent_provider(
            model_spec,
            default_agent_spec=get_settings().default_agent_model,
            has_deepseek_key=bool(creds.get("deepseek_api_key")),
            has_ark_key=bool(creds.get("volcengine_ark_api_key")),
        )
        if agent_prov == "volcengine":
            if not creds.get("volcengine_ark_api_key"):
                raise HTTPException(status_code=400, detail=MISSING_AGENT_ARK_KEY_DETAIL)
        elif not creds.get("deepseek_api_key"):
            raise HTTPException(status_code=400, detail=MISSING_DEEPSEEK_KEY_DETAIL)
    if modality == "text":
        if prefix == "deepseek":
            if not creds.get("deepseek_api_key"):
                raise HTTPException(status_code=400, detail=MISSING_DEEPSEEK_KEY_DETAIL)
        elif prefix == "volcengine":
            if not creds.get("volcengine_ark_api_key"):
                raise HTTPException(status_code=400, detail=MISSING_ARK_KEY_DETAIL)
        elif prefix == "dashscope":
            if not creds.get("dashscope_api_key"):
                raise HTTPException(status_code=400, detail=MISSING_DASHSCOPE_KEY_ONLY_DETAIL)
        elif prefix == "minimax":
            if not creds.get("minimax_api_key"):
                raise HTTPException(status_code=400, detail=MISSING_MINIMAX_KEY_DETAIL)
        elif prefix == "openai":
            if not creds.get("openai_api_key") and not get_settings().openai_api_key:
                raise HTTPException(status_code=400, detail=MISSING_OPENAI_KEY_DETAIL)
        else:
            if not (
                creds.get("volcengine_ark_api_key")
                or creds.get("deepseek_api_key")
                or creds.get("dashscope_api_key")
                or creds.get("minimax_api_key")
            ):
                raise HTTPException(status_code=400, detail=MISSING_DEEPSEEK_KEY_DETAIL)
    elif modality == "image":
        if prefix == "dashscope":
            if not creds.get("dashscope_api_key"):
                raise HTTPException(status_code=400, detail=MISSING_DASHSCOPE_KEY_ONLY_DETAIL)
        elif not creds.get("volcengine_ark_api_key"):
            raise HTTPException(status_code=400, detail=MISSING_ARK_KEY_DETAIL)
    elif modality == "video":
        if prefix == "dashscope":
            if _requires_dashscope_workspace_endpoint(model_spec):
                if not creds.get("dashscope_api_key"):
                    raise HTTPException(status_code=400, detail=MISSING_DASHSCOPE_KEY_DETAIL)
                if not creds.get("dashscope_endpoint"):
                    raise HTTPException(status_code=400, detail=MISSING_DASHSCOPE_ENDPOINT_DETAIL)
            elif not creds.get("dashscope_api_key"):
                raise HTTPException(status_code=400, detail=MISSING_DASHSCOPE_KEY_ONLY_DETAIL)
        elif prefix == "minimax":
            if not creds.get("minimax_api_key"):
                raise HTTPException(status_code=400, detail=MISSING_MINIMAX_KEY_DETAIL)
        elif prefix == "kling":
            if not _has_kling_credentials(creds):
                raise HTTPException(status_code=400, detail=MISSING_KLING_KEY_DETAIL)
        elif not creds.get("volcengine_ark_api_key"):
            raise HTTPException(status_code=400, detail=MISSING_ARK_KEY_DETAIL)
    elif modality == "audio":
        has_volc_speech = bool(
            creds.get("volcengine_speech_api_key")
            or (creds.get("volcengine_speech_app_id") and creds.get("volcengine_speech_access_token"))
        )
        if prefix == "minimax":
            if not creds.get("minimax_api_key"):
                raise HTTPException(status_code=400, detail=MISSING_MINIMAX_KEY_DETAIL)
        elif prefix == "dashscope":
            if not creds.get("dashscope_api_key"):
                raise HTTPException(status_code=400, detail=MISSING_DASHSCOPE_AUDIO_KEY_DETAIL)
        elif prefix == "deepseek":
            if not creds.get("deepseek_api_key"):
                raise HTTPException(status_code=400, detail=MISSING_DEEPSEEK_KEY_DETAIL)
        elif _is_ark_seed_audio_1_5(model_spec):
            if not creds.get("volcengine_ark_api_key"):
                raise HTTPException(status_code=400, detail=MISSING_ARK_KEY_DETAIL)
        elif is_seed_icl_2_0_model(model_spec):
            if not has_volc_speech:
                raise HTTPException(status_code=400, detail=MISSING_SPEECH_KEY_DETAIL)
        elif not has_volc_speech and not creds.get("deepseek_api_key"):
            raise HTTPException(status_code=400, detail=MISSING_SPEECH_KEY_DETAIL)
    elif modality is None and not requires_agent:
        if prefix == "deepseek" and not creds.get("deepseek_api_key"):
            raise HTTPException(status_code=400, detail=MISSING_DEEPSEEK_KEY_DETAIL)
        elif prefix == "minimax" and not creds.get("minimax_api_key"):
            raise HTTPException(status_code=400, detail=MISSING_MINIMAX_KEY_DETAIL)
        elif prefix == "kling" and not _has_kling_credentials(creds):
            raise HTTPException(status_code=400, detail=MISSING_KLING_KEY_DETAIL)
        elif prefix == "dashscope" and not creds.get("dashscope_api_key"):
            raise HTTPException(status_code=400, detail=MISSING_DASHSCOPE_KEY_ONLY_DETAIL)


def assert_registry_can_generate(
    models: ModelRegistry,
    *,
    modality: str | None = None,
    requires_agent: bool = False,
    model_spec: str | None = None,
) -> None:
    """Worker-side guard ensuring generation never runs without the requester's own key."""
    prefix = _extract_provider_prefix(model_spec)
    if requires_agent:
        raw_agent_spec = (model_spec or "").strip()
        if bool(getattr(models, "allow_unrestricted_agent_models", False)) and raw_agent_spec:
            norm_unres = _normalize_agent_spec_alias(raw_agent_spec)
            eff_prefix = _extract_provider_prefix(norm_unres)
            if not eff_prefix:
                try:
                    resolved_prov, _ = models.resolve_agent_llm(norm_unres)
                    eff_prefix = str(getattr(resolved_prov, "provider_name", "") or "").strip().lower()
                except Exception:
                    eff_prefix = ""
            if eff_prefix == "volcengine":
                if not models.settings.volcengine_ark_api_key:
                    raise RuntimeError(MISSING_ARK_KEY_DETAIL)
            elif eff_prefix == "dashscope":
                if not models.settings.dashscope_api_key:
                    raise RuntimeError(MISSING_DASHSCOPE_KEY_ONLY_DETAIL)
            elif eff_prefix == "minimax":
                if not models.settings.minimax_api_key:
                    raise RuntimeError(MISSING_MINIMAX_KEY_DETAIL)
            elif eff_prefix == "openai":
                if not models.settings.openai_api_key:
                    raise RuntimeError(MISSING_OPENAI_KEY_DETAIL)
            else:
                if not models.settings.deepseek_api_key:
                    raise RuntimeError(MISSING_DEEPSEEK_KEY_DETAIL)
        else:
            agent_prov = _resolve_restricted_agent_provider(
                model_spec,
                default_agent_spec=models.default_spec("agent"),
                has_deepseek_key=bool(models.settings.deepseek_api_key),
                has_ark_key=bool(models.settings.volcengine_ark_api_key),
            )
            if agent_prov == "volcengine":
                if not models.settings.volcengine_ark_api_key:
                    raise RuntimeError(MISSING_AGENT_ARK_KEY_DETAIL)
            elif not models.settings.deepseek_api_key:
                raise RuntimeError(MISSING_DEEPSEEK_KEY_DETAIL)
    if modality == "text":
        if prefix == "deepseek":
            if not models.settings.deepseek_api_key:
                raise RuntimeError(MISSING_DEEPSEEK_KEY_DETAIL)
        elif prefix == "volcengine":
            if not models.settings.volcengine_ark_api_key:
                raise RuntimeError(MISSING_ARK_KEY_DETAIL)
        elif prefix == "dashscope":
            if not models.settings.dashscope_api_key:
                raise RuntimeError(MISSING_DASHSCOPE_KEY_ONLY_DETAIL)
        elif prefix == "minimax":
            if not models.settings.minimax_api_key:
                raise RuntimeError(MISSING_MINIMAX_KEY_DETAIL)
        elif prefix == "openai":
            if not models.settings.openai_api_key:
                raise RuntimeError(MISSING_OPENAI_KEY_DETAIL)
        else:
            if not (
                models.settings.volcengine_ark_api_key
                or models.settings.deepseek_api_key
                or models.settings.dashscope_api_key
                or models.settings.minimax_api_key
            ):
                raise RuntimeError(MISSING_DEEPSEEK_KEY_DETAIL)
    elif modality == "image":
        if prefix == "dashscope":
            if not models.settings.dashscope_api_key:
                raise RuntimeError(MISSING_DASHSCOPE_KEY_ONLY_DETAIL)
        elif not models.settings.volcengine_ark_api_key:
            raise RuntimeError(MISSING_ARK_KEY_DETAIL)
    elif modality == "video":
        if prefix == "dashscope":
            if _requires_dashscope_workspace_endpoint(model_spec):
                if not models.settings.dashscope_api_key:
                    raise RuntimeError(MISSING_DASHSCOPE_KEY_DETAIL)
                if not models.settings.dashscope_base_url:
                    raise RuntimeError(MISSING_DASHSCOPE_ENDPOINT_DETAIL)
            elif not models.settings.dashscope_api_key:
                raise RuntimeError(MISSING_DASHSCOPE_KEY_ONLY_DETAIL)
        elif prefix == "minimax":
            if not models.settings.minimax_api_key:
                raise RuntimeError(MISSING_MINIMAX_KEY_DETAIL)
        elif prefix == "kling":
            if not _has_kling_credentials(models.settings):
                raise RuntimeError(MISSING_KLING_KEY_DETAIL)
        elif not models.settings.volcengine_ark_api_key:
            raise RuntimeError(MISSING_ARK_KEY_DETAIL)
    elif modality == "audio":
        has_volc_speech = bool(
            models.settings.volcengine_speech_api_key
            or (models.settings.volcengine_speech_app_id and models.settings.volcengine_speech_access_token)
        )
        if prefix == "minimax":
            if not models.settings.minimax_api_key:
                raise RuntimeError(MISSING_MINIMAX_KEY_DETAIL)
        elif prefix == "dashscope":
            if not models.settings.dashscope_api_key:
                raise RuntimeError(MISSING_DASHSCOPE_AUDIO_KEY_DETAIL)
        elif prefix == "deepseek":
            if not models.settings.deepseek_api_key:
                raise RuntimeError(MISSING_DEEPSEEK_KEY_DETAIL)
        elif _is_ark_seed_audio_1_5(model_spec):
            if not models.settings.volcengine_ark_api_key:
                raise RuntimeError(MISSING_ARK_KEY_DETAIL)
        elif is_seed_icl_2_0_model(model_spec):
            if not has_volc_speech:
                raise RuntimeError(MISSING_SPEECH_KEY_DETAIL)
        elif not has_volc_speech and not models.settings.deepseek_api_key:
            raise RuntimeError(MISSING_SPEECH_KEY_DETAIL)
    elif modality is None and not requires_agent:
        if prefix == "deepseek" and not models.settings.deepseek_api_key:
            raise RuntimeError(MISSING_DEEPSEEK_KEY_DETAIL)
        elif prefix == "minimax" and not models.settings.minimax_api_key:
            raise RuntimeError(MISSING_MINIMAX_KEY_DETAIL)
        elif prefix == "kling" and not _has_kling_credentials(models.settings):
            raise RuntimeError(MISSING_KLING_KEY_DETAIL)
        elif prefix == "dashscope" and not models.settings.dashscope_api_key:
            raise RuntimeError(MISSING_DASHSCOPE_KEY_ONLY_DETAIL)
