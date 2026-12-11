"""DeepSeek standalone Search & Fetch APIs (`/v1/tools/search`, `/v1/tools/fetch`) & reasoning telemetry.

Both `deepseek-flash` and `deepseek-v4-pro` use DeepSeek's standalone Search & Fetch APIs
as client function tools (dynamically registered only when the user enables「智能搜索」).
Pricing: ¥0.005 per successful non-empty request (failed or empty requests are free).
"""

from __future__ import annotations

import asyncio
import ipaddress
import math
import time
from collections import deque
from collections.abc import Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlparse

import httpx
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    ThinkingPart,
)

from app.core.pricing import DEEPSEEK_TOOL_REQUEST_CNY

_SEARCH_QPS_LIMIT = 50
_FETCH_QPS_LIMIT = 15
_RATE_WINDOW_SEC = 1.01
_SEARCH_TIMESTAMPS: deque[float] = deque()
_SEARCH_LOCK_BY_LOOP: dict[int, asyncio.Lock] = {}
_FETCH_TIMESTAMPS: deque[float] = deque()
_FETCH_LOCK_BY_LOOP: dict[int, asyncio.Lock] = {}
_RETRYABLE_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
_MAX_TRANSIENT_RETRIES = 2


async def _acquire_rate_slot(
    timestamps: deque[float],
    lock_by_loop: dict[int, asyncio.Lock],
    qps_limit: int,
) -> None:
    """Process-wide sliding-window rate limiter (`qps_limit` requests per `1.01s`)."""
    loop_id = id(asyncio.get_running_loop())
    lock = lock_by_loop.get(loop_id)
    if lock is None:
        if len(lock_by_loop) > 16:
            lock_by_loop.clear()
        lock = asyncio.Lock()
        lock_by_loop[loop_id] = lock

    while True:
        async with lock:
            now = time.monotonic()
            while timestamps and (now - timestamps[0]) >= _RATE_WINDOW_SEC:
                timestamps.popleft()
            if len(timestamps) < qps_limit:
                timestamps.append(now)
                return
            wait_sec = max(0.01, _RATE_WINDOW_SEC - (now - timestamps[0]))
        await asyncio.sleep(wait_sec)


async def _acquire_search_rate_slot() -> None:
    """Process-wide sliding-window rate limiter for DeepSeek Search (`50` QPS)."""
    await _acquire_rate_slot(_SEARCH_TIMESTAMPS, _SEARCH_LOCK_BY_LOOP, _SEARCH_QPS_LIMIT)


async def _acquire_fetch_rate_slot() -> None:
    """Process-wide sliding-window rate limiter for DeepSeek Fetch (`15` QPS)."""
    await _acquire_rate_slot(_FETCH_TIMESTAMPS, _FETCH_LOCK_BY_LOOP, _FETCH_QPS_LIMIT)


def _compute_retry_delay(attempt: int, resp: httpx.Response | None = None) -> float:
    if resp is not None:
        raw_ra = (resp.headers.get("retry-after") or "").strip()
        if raw_ra:
            try:
                parsed = float(raw_ra)
                if math.isfinite(parsed) and parsed > 0:
                    return max(0.1, min(5.0, parsed))
            except ValueError:
                try:
                    dt = parsedate_to_datetime(raw_ra)
                    if dt is not None:
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=UTC)
                        delta = (dt - datetime.now(UTC)).total_seconds()
                        return max(0.1, min(5.0, delta))
                except (TypeError, ValueError, OverflowError):
                    pass
    return min(5.0, 0.5 * (2**attempt))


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
    need_content: bool = False,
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
        "need_content": bool(need_content),
    }
    if ori_question and ori_question.strip():
        payload["ori_question"] = ori_question.strip()[:128]

    endpoint = f"{_deepseek_api_root(base_url)}/v1/tools/search"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    body: Any = None
    async with httpx.AsyncClient(timeout=30.0, trust_env=False) as client:
        for attempt in range(_MAX_TRANSIENT_RETRIES + 1):
            await _acquire_search_rate_slot()
            try:
                resp = await client.post(endpoint, headers=headers, json=payload)
            except (
                httpx.TimeoutException,
                httpx.ConnectError,
                httpx.RemoteProtocolError,
                httpx.ReadError,
            ):
                if attempt < _MAX_TRANSIENT_RETRIES:
                    await asyncio.sleep(_compute_retry_delay(attempt))
                    continue
                raise
            if resp.status_code == 401:
                raise RuntimeError("DeepSeek API Key 无效或已失效")
            if resp.status_code == 402:
                raise RuntimeError("DeepSeek 账号余额不足，无法执行搜索")
            if resp.status_code in _RETRYABLE_HTTP_STATUSES and attempt < _MAX_TRANSIENT_RETRIES:
                await asyncio.sleep(_compute_retry_delay(attempt, resp))
                continue
            resp.raise_for_status()
            body = resp.json()
            break

    raw_results = body.get("results") if isinstance(body, dict) else []
    results: list[dict[str, Any]] = []
    if isinstance(raw_results, list):
        for item in raw_results[:clean_count]:
            if not isinstance(item, dict) or not item.get("url"):
                continue
            url = str(item.get("url") or "").strip()
            host = str(item.get("site_name") or "").strip() or urlparse(url).netloc
            raw_rerank = item.get("rerank_score")
            rerank_val = round(float(raw_rerank or 0.0), 4)
            entry: dict[str, Any] = {
                "title": str(item.get("title") or host or "网页来源").strip(),
                "url": url,
                "site": host,
                "date": str(item.get("date") or "")[:10],
                "score": round(float(raw_rerank or 0.0), 2),
                "rerank_score": rerank_val,
                "snippet": str(item.get("snippet") or "").strip()[:200],
                "summary": str(item.get("summary") or item.get("snippet") or "").strip()[:800],
            }
            if item.get("authority") is not None:
                try:
                    entry["authority"] = int(item["authority"])
                except (TypeError, ValueError):
                    entry["authority"] = item["authority"]
            raw_content = item.get("content")
            if isinstance(raw_content, str) and raw_content.strip():
                entry["content"] = raw_content.strip()
            results.append(entry)
    cost = DEEPSEEK_TOOL_REQUEST_CNY if results else 0.0
    return results, cost


async def call_deepseek_fetch_api(
    *,
    api_key: str,
    base_url: str = "https://api.deepseek.com",
    url: str,
) -> tuple[dict[str, str], float]:
    """Execute `POST https://api.deepseek.com/v1/tools/fetch`. Returns `({title, url, content, ...}, cost_cny)`."""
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
    body: Any = None
    async with httpx.AsyncClient(timeout=35.0, trust_env=False) as client:
        for attempt in range(_MAX_TRANSIENT_RETRIES + 1):
            await _acquire_fetch_rate_slot()
            try:
                resp = await client.post(endpoint, headers=headers, json={"url": clean_url})
            except (
                httpx.TimeoutException,
                httpx.ConnectError,
                httpx.RemoteProtocolError,
                httpx.ReadError,
            ):
                if attempt < _MAX_TRANSIENT_RETRIES:
                    await asyncio.sleep(_compute_retry_delay(attempt))
                    continue
                raise
            if resp.status_code == 401:
                raise RuntimeError("DeepSeek API Key 无效或已失效")
            if resp.status_code == 402:
                raise RuntimeError("DeepSeek 账号余额不足，无法抓取网页")
            if resp.status_code == 403:
                return (
                    {
                        "title": "",
                        "url": clean_url,
                        "content": "",
                        "status": "blocked_403",
                        "error": "目标网页受安全策略或访问权限限制（HTTP 403），无法抓取，请勿重复请求该链接。",
                    },
                    0.0,
                )
            if resp.status_code == 404:
                return (
                    {
                        "title": "",
                        "url": clean_url,
                        "content": "",
                        "status": "not_found_404",
                        "error": "目标网页不存在或无可提取正文（HTTP 404），请勿重复请求该链接。",
                    },
                    0.0,
                )
            if resp.status_code in _RETRYABLE_HTTP_STATUSES:
                if attempt < _MAX_TRANSIENT_RETRIES:
                    await asyncio.sleep(_compute_retry_delay(attempt, resp))
                    continue
                return (
                    {
                        "title": "",
                        "url": clean_url,
                        "content": "",
                        "status": f"http_{resp.status_code}",
                        "error": f"目标网页暂时无法访问（HTTP {resp.status_code}）。",
                    },
                    0.0,
                )
            resp.raise_for_status()
            body = resp.json()
            break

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
