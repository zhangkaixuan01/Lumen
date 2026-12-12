"""Official DeepSeek account balance helper (`GET https://api.deepseek.com/user/balance`)."""

from __future__ import annotations

from typing import Any

import httpx

from app.providers.deepseek.search import _deepseek_api_root


class DeepSeekAPIError(RuntimeError):
    """Raised when an official DeepSeek utility endpoint returns an error."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


async def fetch_deepseek_user_balance(
    api_key: str,
    *,
    base_url: str = "https://api.deepseek.com",
) -> dict[str, Any]:
    """Query `GET /user/balance` on DeepSeek official API using the user's own key."""
    cleaned_key = api_key.strip()
    if not cleaned_key:
        raise DeepSeekAPIError("未配置 DeepSeek API Key", status_code=400)

    url = f"{_deepseek_api_root(base_url)}/user/balance"
    try:
        async with httpx.AsyncClient(
            timeout=12.0, trust_env=False, follow_redirects=False
        ) as client:
            res = await client.get(
                url,
                headers={
                    "Authorization": f"Bearer {cleaned_key}",
                    "Accept": "application/json",
                },
            )
    except httpx.HTTPError as exc:
        raise DeepSeekAPIError(f"连接 DeepSeek 官方服务失败：{exc}", status_code=502) from exc

    if res.status_code in (401, 403):
        raise DeepSeekAPIError("DeepSeek API Key 无效或已失效，请检查后重试", status_code=400)
    if res.status_code >= 400:
        raise DeepSeekAPIError(
            f"查询 DeepSeek 余额失败（HTTP {res.status_code}）", status_code=502
        )

    try:
        data = res.json()
    except ValueError as exc:
        raise DeepSeekAPIError("DeepSeek 余额接口返回非 JSON 响应", status_code=502) from exc
    raw_infos = data.get("balance_infos") if isinstance(data, dict) else []
    infos: list[dict[str, str]] = []
    if isinstance(raw_infos, list):
        for item in raw_infos:
            if not isinstance(item, dict):
                continue
            infos.append(
                {
                    "currency": str(item.get("currency") or "CNY"),
                    "total_balance": str(item.get("total_balance") or "0.00"),
                    "granted_balance": str(item.get("granted_balance") or "0.00"),
                    "topped_up_balance": str(item.get("topped_up_balance") or "0.00"),
                }
            )
    return {
        "is_available": bool(data.get("is_available", False)) if isinstance(data, dict) else False,
        "balance_infos": infos,
    }
