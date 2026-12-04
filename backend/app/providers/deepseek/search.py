"""DeepSeek standalone Search & Fetch APIs (`/v1/tools/search`, `/v1/tools/fetch`) & reasoning telemetry.

Both `deepseek-flash` and `deepseek-v4-pro` use DeepSeek's standalone Search & Fetch APIs
as client function tools (dynamically registered only when the user enables「智能搜索」).
Pricing: ¥0.005 per successful non-empty request (failed or empty requests are free).
"""

from __future__ import annotations

import asyncio
import ipaddress
import time
from collections import deque
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlparse

import httpx
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    ThinkingPart,
)

from app.core.pricing import DEEPSEEK_TOOL_REQUEST_CNY

_SEARCH_QPS_LIMIT = 5
_SEARCH_WINDOW_SEC = 1.01
_SEARCH_TIMESTAMPS: deque[float] = deque()
_SEARCH_LOCK_BY_LOOP: dict[int, asyncio.Lock] = {}


async def _acquire_search_rate_slot() -> None:
    """Process-wide sliding-window rate limiter (`5` requests per `1.01s`)."""
    loop_id = id(asyncio.get_running_loop())
    lock = _SEARCH_LOCK_BY_LOOP.get(loop_id)
    if lock is None:
        if len(_SEARCH_LOCK_BY_LOOP) > 16:
            _SEARCH_LOCK_BY_LOOP.clear()
        lock = asyncio.Lock()
        _SEARCH_LOCK_BY_LOOP[loop_id] = lock

    while True:
        async with lock:
            now = time.monotonic()
            while _SEARCH_TIMESTAMPS and (now - _SEARCH_TIMESTAMPS[0]) >= _SEARCH_WINDOW_SEC:
                _SEARCH_TIMESTAMPS.popleft()
            if len(_SEARCH_TIMESTAMPS) < _SEARCH_QPS_LIMIT:
                _SEARCH_TIMESTAMPS.append(now)
                return
            wait_sec = max(0.01, _SEARCH_WINDOW_SEC - (now - _SEARCH_TIMESTAMPS[0]))
        await asyncio.sleep(wait_sec)


def _deepseek_api_root(base_url: str) -> str:
    clean = (base_url or "https://api.deepseek.com").strip().rstrip("/")
    if clean.endswith("/v1"):
        clean = clean[:-3]
    return clean


def _is_safe_public_fetch_url(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")) or len(url) > 8192:
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.username or parsed.password:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port not in (None, 80, 443):
        return False
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if (
        not host
        or host in ("localhost", "0.0.0.0")
        or host.endswith((".local", ".internal", ".localhost"))
    ):
        return False
    if host.isdigit() or host.startswith("0x"):
        return False
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        return bool(
            ip.is_global
            and not (
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_reserved
                or ip.is_multicast
                or ip.is_unspecified
            )
        )
    except ValueError:
        return "." in host


async def call_deepseek_search_api(
    *,
    api_key: str,
    base_url: str = "https://api.deepseek.com",
    query: str,
    count: int = 5,
    ori_question: str | None = None,
) -> tuple[list[dict[str, Any]], float]:
    """Execute `POST https://api.deepseek.com/v1/tools/search`. Returns `(results, cost_cny)`."""
    if not api_key:
        raise RuntimeError("未配置 DeepSeek API Key，无法使用联网搜索")
    clean_q = (query or "").strip()[:128]
    if not clean_q:
        return [], 0.0
    clean_count = max(1, min(15, int(count or 5)))
    payload: dict[str, Any] = {
        "query": clean_q,
        "count": clean_count,
        "need_content": False,
    }
    if ori_question and ori_question.strip():
        payload["ori_question"] = ori_question.strip()[:128]

    endpoint = f"{_deepseek_api_root(base_url)}/v1/tools/search"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    await _acquire_search_rate_slot()
    async with httpx.AsyncClient(timeout=30.0, trust_env=False) as client:
        resp = await client.post(endpoint, headers=headers, json=payload)
        if resp.status_code == 401:
            raise RuntimeError("DeepSeek API Key 无效或已失效")
        if resp.status_code == 402:
            raise RuntimeError("DeepSeek 账号余额不足，无法执行搜索")
        resp.raise_for_status()
        body = resp.json()

    raw_results = body.get("results") if isinstance(body, dict) else []
    results: list[dict[str, Any]] = []
    if isinstance(raw_results, list):
        for item in raw_results[:clean_count]:
            if not isinstance(item, dict) or not item.get("url"):
                continue
            url = str(item.get("url") or "").strip()
            host = str(item.get("site_name") or "").strip() or urlparse(url).netloc
            results.append(
                {
                    "title": str(item.get("title") or host or "网页来源").strip(),
                    "url": url,
                    "site": host,
                    "date": str(item.get("date") or "")[:10],
                    "score": round(float(item.get("rerank_score") or 0.0), 2),
                    "snippet": str(item.get("snippet") or "").strip()[:200],
                    "summary": str(item.get("summary") or item.get("snippet") or "").strip()[:800],
                }
            )
    cost = DEEPSEEK_TOOL_REQUEST_CNY if results else 0.0
    return results, cost


async def call_deepseek_fetch_api(
    *,
    api_key: str,
    base_url: str = "https://api.deepseek.com",
    url: str,
) -> tuple[dict[str, str], float]:
    """Execute `POST https://api.deepseek.com/v1/tools/fetch`. Returns `({title, url, content}, cost_cny)`."""
    if not api_key:
        raise RuntimeError("未配置 DeepSeek API Key，无法抓取网页")
    clean_url = (url or "").strip()
    if not _is_safe_public_fetch_url(clean_url):
        raise ValueError("仅支持有效的公网 HTTP/HTTPS 网页地址")

    endpoint = f"{_deepseek_api_root(base_url)}/v1/tools/fetch"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=35.0, trust_env=False) as client:
        resp = await client.post(endpoint, headers=headers, json={"url": clean_url})
        if resp.status_code == 401:
            raise RuntimeError("DeepSeek API Key 无效或已失效")
        if resp.status_code == 402:
            raise RuntimeError("DeepSeek 账号余额不足，无法抓取网页")
        if resp.status_code in (403, 404, 500, 502, 503):
            return {"title": "", "url": clean_url, "content": ""}, 0.0
        resp.raise_for_status()
        body = resp.json()

    title = str(body.get("title") or "").strip() if isinstance(body, dict) else ""
    content = str(body.get("content") or "").strip() if isinstance(body, dict) else ""
    cost = DEEPSEEK_TOOL_REQUEST_CNY if content else 0.0
    return {"title": title, "url": clean_url, "content": content}, cost


def extract_deepseek_response_telemetry(
    messages: Sequence[ModelMessage],
) -> str | None:
    """Extract accumulated chain-of-thought reasoning text from PydanticAI response messages."""
    reasoning_chunks: list[str] = []
    for msg_item in messages:
        if not isinstance(msg_item, ModelResponse):
            continue
        for part in msg_item.parts:
            if isinstance(part, ThinkingPart):
                if part.content and part.content.strip():
                    reasoning_chunks.append(part.content.strip())
                else:
                    raw_list = (part.provider_details or {}).get("raw_content")
                    if isinstance(raw_list, list):
                        for raw_txt in raw_list:
                            if isinstance(raw_txt, str) and raw_txt.strip():
                                reasoning_chunks.append(raw_txt.strip())

    return "\n\n".join(c for c in reasoning_chunks if c) or None
