"""Volcengine Ark shared official AsyncArk & OpenAI-compatible clients + error translation."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
from arkruntime import AsyncArk
from openai import AsyncOpenAI

from app.core.config import Settings

ARK_OPEN_MANAGEMENT_URL = "https://console.volcengine.com/ark/region:ark+cn-beijing/openManagement"

VolcengineProbeCategory = Literal["llm", "image", "video"]
VolcengineProbeStatus = Literal[
    "available",
    "not_activated",
    "not_found",
    "auth_error",
    "quota_error",
    "error",
]

ARK_PROBE_MODELS: tuple[tuple[str, str, VolcengineProbeCategory], ...] = (
    ("doubao-seed-2-1-pro-260915", "Doubao Seed 2.1 Pro", "llm"),
    ("doubao-seed-2-1-lite-260915", "Doubao Seed 2.1 Lite", "llm"),
    ("doubao-seedream-5-5-261028", "Seedream 5.5", "image"),
    ("doubao-seedream-5-0-pro", "Seedream 5.0 Pro", "image"),
    ("doubao-seedream-5-0-flash", "Seedream 5.0 Flash", "image"),
    ("doubao-seedance-2-5-260628", "Seedance 2.5", "video"),
    ("doubao-seedance-2-5-flash", "Seedance 2.5 Flash", "video"),
    ("doubao-seedance-2-0", "Seedance 2.0", "video"),
)


def classify_ark_probe_response(
    status_code: int,
    body: Any,
) -> tuple[VolcengineProbeStatus, str]:
    """Classify a zero-cost Volcengine Ark probe HTTP response into `(status, detail)`."""
    err_obj = body.get("error") if isinstance(body, dict) else None
    if isinstance(err_obj, dict):
        code = str(err_obj.get("code") or "")
        message = str(err_obj.get("message") or "")
    elif isinstance(err_obj, str):
        code = ""
        message = err_obj
    else:
        code = ""
        message = ""

    code_low = code.lower()
    msg_low = message.lower()
    combined_low = f"{code_low} {msg_low}"

    if status_code == 200:
        return "available", "已开通可用"
    if status_code == 401 or "authentication" in combined_low or "invalidapikey" in combined_low:
        return "auth_error", "API Key 无效或无权限"
    if "modelnotopen" in combined_low or "has not activated" in msg_low:
        return "not_activated", "未开通（需在火山方舟『开通管理』启用）"
    if status_code == 404 or "notfound" in code_low:
        return "not_found", "模型未找到或当前地域未开放"
    if (
        any(
            k in combined_low
            for k in ("accountoverdue", "quotaexceeded", "balancenotenough", "insufficientquota")
        )
        or status_code == 402
    ):
        return "quota_error", "账户欠费或免费额度已用尽"
    if status_code == 400:
        return "available", "已开通可用"
    return "error", f"探测失败 ({status_code})"


async def probe_volcengine_models(
    api_key: str,
    *,
    base_url: str,
) -> dict[str, Any]:
    """Concurrently probe all 8 Ark models at ¥0.00 cost (0 tasks created, 0 images generated)."""
    clean_base = base_url.rstrip("/")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    async def _probe_one(
        client: httpx.AsyncClient,
        model_id: str,
        label: str,
        category: VolcengineProbeCategory,
    ) -> dict[str, Any]:
        if category == "llm":
            url = f"{clean_base}/tokenization"
            req_json: dict[str, Any] = {"model": model_id, "text": ["ok"]}
        elif category == "image":
            url = f"{clean_base}/images/generations"
            req_json = {"model": model_id, "prompt": "", "size": "0x0"}
        else:
            url = f"{clean_base}/contents/generations/tasks"
            req_json = {"model": model_id, "content": []}

        try:
            resp = await client.post(url, headers=headers, json=req_json)
            try:
                body = resp.json()
            except Exception:
                body = {}
            status_val, detail = classify_ark_probe_response(resp.status_code, body)
        except Exception as exc:
            status_val, detail = "error", f"探测失败 ({type(exc).__name__})"

        return {
            "model_id": model_id,
            "label": label,
            "category": category,
            "status": status_val,
            "detail": detail,
        }

    async with httpx.AsyncClient(timeout=8.0, trust_env=False) as client:
        results = await asyncio.gather(
            *(_probe_one(client, mid, lbl, cat) for mid, lbl, cat in ARK_PROBE_MODELS)
        )

    return {
        "checked_at": datetime.now(UTC).isoformat(),
        "open_management_url": ARK_OPEN_MANAGEMENT_URL,
        "models": list(results),
    }


def translate_volcengine_error(exc: Exception, *, model_id: str = "") -> RuntimeError | None:
    """Translate raw `arkruntime` HTTP errors (`ModelNotOpen`, `401`, `QuotaExceeded`, etc.) into actionable Chinese."""
    raw = str(exc)
    low = raw.lower()
    target_model = model_id
    if not target_model:
        m = re.search(r"model\s+([a-zA-Z0-9._-]+)", raw)
        if m:
            target_model = m.group(1)
    model_label = f"「{target_model}」" if target_model else ""

    if "modelnotopen" in low or "has not activated the model" in low:
        return RuntimeError(
            f"当前火山方舟账号尚未开通模型{model_label}（404 ModelNotOpen）。"
            f"请前往火山方舟控制台「开通管理」（{ARK_OPEN_MANAGEMENT_URL}）启用该模型，或在节点中切换已开通模型后重试。"
        )
    if "invalidendpointormodel.notfound" in low or (
        "404" in low and ("notfound" in low or "not found" in low) and ("model" in low or "endpoint" in low)
    ):
        return RuntimeError(
            f"火山方舟未找到模型或推理接入点{model_label}（404 NotFound）。"
            f"请前往火山方舟控制台「开通管理」（{ARK_OPEN_MANAGEMENT_URL}）确认该模型已开通并可用。"
        )
    if "401" in low or "authenticationerror" in low or "invalidapikey" in low:
        return RuntimeError("火山方舟 API Key 无效或已失效（401），请前往「个人设置 → 模型服务」检查更新。")
    if any(k in low for k in ("accountoverdue", "quotaexceeded", "balancenotenough", "insufficientquota")):
        return RuntimeError("火山方舟账号余额或免费额度不足，请前往火山引擎控制台充值或检查额度后重试。")
    return None


def build_volcengine_ark_client(settings: Settings) -> AsyncArk:
    """Create the official Volcengine Ark async runtime client (`arkruntime.AsyncArk`)."""
    return AsyncArk(
        api_key=settings.volcengine_ark_api_key or "UNSET_ARK_API_KEY",
        base_url=settings.volcengine_ark_base_url,
        timeout=180.0,
    )


def build_volcengine_openai_client(settings: Settings) -> AsyncOpenAI:
    """Create an AsyncOpenAI client pointed at Ark v3 for PydanticAI OpenAIChatModel."""
    return AsyncOpenAI(
        api_key=settings.volcengine_ark_api_key or "UNSET_ARK_API_KEY",
        base_url=settings.volcengine_ark_base_url,
        timeout=180.0,
    )
