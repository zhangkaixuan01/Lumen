"""DeepSeek native web search & web fetch tools (always registered for KV prefix-cache stability)."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from pydantic_ai import RunContext

from app.agents.deps import AgentDeps
from app.agents.tools.common import _check_loop_breaker, _emit_cost, emit_step
from app.providers.deepseek.search import call_deepseek_fetch_api, call_deepseek_search_api

_CLOSING_EXT_TAG_RE = re.compile(r"</\s*external_content\s*>", re.IGNORECASE)


def _escape_external_content(text: str) -> str:
    return _CLOSING_EXT_TAG_RE.sub("&lt;/external_content&gt;", text or "")


def _coerce_lease_epoch(deps: AgentDeps) -> int | None:
    raw = getattr(deps, "lease_epoch", None)
    if raw is None:
        return None
    if isinstance(raw, int):
        return raw
    cleaned = str(raw).strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except ValueError:
        return None


def _reserve_tool_cost(deps: AgentDeps, amount: float) -> None:
    cur_tool = float(getattr(deps, "_in_flight_tool_reserved_cny", 0.0) or 0.0)
    deps._in_flight_tool_reserved_cny = round(cur_tool + amount, 6)  # type: ignore[attr-defined]
    deps.cost.reserved_cny = round(deps.cost.reserved_cny + amount, 6)


def _release_tool_cost(deps: AgentDeps, amount: float) -> None:
    cur_tool = float(getattr(deps, "_in_flight_tool_reserved_cny", 0.0) or 0.0)
    deps._in_flight_tool_reserved_cny = round(max(0.0, cur_tool - amount), 6)  # type: ignore[attr-defined]
    deps.cost.reserved_cny = round(max(0.0, deps.cost.reserved_cny - amount), 6)


async def _persist_tool_run_state(deps: AgentDeps) -> None:
    if not (deps.run_id and deps.db is not None):
        return
    from app.orchestration.lease import _persist_run_state

    await _persist_run_state(deps.run_id, deps, lease_epoch=_coerce_lease_epoch(deps))
    # `_persist_run_state` recomputes `reserved_cny` from TaskItems only; restore any parallel in-flight tool reserve.
    in_flight = round(float(getattr(deps, "_in_flight_tool_reserved_cny", 0.0) or 0.0), 6)
    if in_flight > 0:
        deps.cost.reserved_cny = round(deps.cost.reserved_cny + in_flight, 6)


def merge_search_results_round_robin(
    per_query_results: list[list[dict[str, Any]]],
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Merge multi-query search hits via Rank Round-Robin deduplicated by URL."""
    if not per_query_results:
        return []
    max_rank = max((len(r) for r in per_query_results), default=0)
    seen_urls: set[str] = set()
    merged: list[dict[str, Any]] = []
    for rank in range(max_rank):
        for res_list in per_query_results:
            if rank >= len(res_list):
                continue
            item = res_list[rank]
            url = str(item.get("url") or "").strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            merged.append(item)
            if limit is not None and len(merged) >= limit:
                return merged
    return merged


async def web_search_tool(
    ctx: RunContext[AgentDeps],
    query: str = "",
    count: int = 5,
    queries: list[str] | None = None,
) -> str:
    """使用 DeepSeek 官方搜索引擎检索实时网页（支持单条 query 或最多 5 条并发 queries，
    仅当用户开启「智能搜索」开关时可用，¥0.005/次）。
    """
    deps = ctx.deps
    tc_id = getattr(ctx, "tool_call_id", None)
    q_list: list[str] = []
    if isinstance(queries, list):
        for raw_q in queries:
            sq = str(raw_q or "").strip()
            if sq and sq not in q_list:
                q_list.append(sq)
    clean_single = (query or "").strip()
    if clean_single and clean_single not in q_list:
        q_list.insert(0, clean_single)
    q_list = q_list[:5]

    reminder = _check_loop_breaker(
        deps, "web_search", {"queries": q_list, "count": count}, is_mutating=False
    )
    if deps.loop_breaker_triggered and reminder:
        return reminder

    if not deps.web_search_enabled:
        out = (
            "当前未开启「智能搜索」开关，请直接基于画布与已有知识处理，"
            "或提示用户开启「智能搜索」后再联网查询。"
        )
        return f"{out}\n\n{reminder}" if reminder else out

    if not q_list:
        return "请提供至少一个有效的搜索关键词（query 或 queries）。"

    affordable_q: list[str] = []
    est_reserve = 0.0
    async with deps.op_lock:
        for idx, q_item in enumerate(q_list, start=1):
            if deps.cost.can_spend(0.005 * idx):
                affordable_q.append(q_item)
        if not affordable_q:
            return "预算不足，已跳过本次联网搜索。"
        est_reserve = round(0.005 * len(affordable_q), 6)
        _reserve_tool_cost(deps, est_reserve)

    try:
        outcomes = await asyncio.gather(
            *(
                call_deepseek_search_api(
                    api_key=deps.models.settings.deepseek_api_key,
                    base_url=deps.models.settings.deepseek_base_url,
                    query=q_item,
                    count=count,
                    ori_question=deps.goal[:128],
                )
                for q_item in affordable_q
            ),
            return_exceptions=True,
        )
    except BaseException:
        _release_tool_cost(deps, est_reserve)
        raise

    per_query_lists: list[list[dict[str, Any]]] = []
    total_cost = 0.0
    errors: list[str] = []
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            errors.append(str(outcome))
            continue
        r_list, c_val = outcome
        per_query_lists.append(r_list)
        total_cost += c_val

    results = merge_search_results_round_robin(
        per_query_lists, limit=max(5, min(20, int(count or 5) * len(affordable_q)))
    )

    if not results and errors:
        async with deps.op_lock:
            _release_tool_cost(deps, est_reserve)
            if total_cost > 0:
                deps.cost.tools_cny = round(deps.cost.tools_cny + total_cost, 6)
                await _emit_cost(deps)
                await _persist_tool_run_state(deps)
        err_out = f"联网搜索失败：{errors[0]}"
        return f"{err_out}\n\n{reminder}" if reminder else err_out

    async with deps.op_lock:
        _release_tool_cost(deps, est_reserve)
        if total_cost > 0:
            deps.cost.tools_cny = round(deps.cost.tools_cny + total_cost, 6)
        seen = {s["url"] for s in deps.search_sources}
        for r in results:
            if r["url"] not in seen and len(deps.search_sources) < 12:
                seen.add(r["url"])
                deps.search_sources.append(
                    {
                        "title": r["title"],
                        "url": r["url"],
                        "site": r["site"],
                        "snippet": r["snippet"],
                    }
                )
        if total_cost > 0:
            await _emit_cost(deps)
        await _persist_tool_run_state(deps)
    label_q = (
        f"{affordable_q[0][:18]} 等 {len(affordable_q)} 组词"
        if len(affordable_q) > 1
        else affordable_q[0][:26]
    )
    await emit_step(
        deps,
        tool="web_search",
        summary=f"搜索「{label_q}」({len(results)} 条)",
        tool_call_id=tc_id,
    )
    if not results:
        empty_out = f"未搜索到关于「{' / '.join(affordable_q)}」的网页结果。"
        return f"{empty_out}\n\n{reminder}" if reminder else empty_out
    lines = [
        f"[{i + 1}] {r['title']} ({r['site']} {r['date']})\nURL: {r['url']}\n摘要: {r['summary']}"
        for i, r in enumerate(results)
    ]
    body = (
        "<external_content type='web_search' untrusted='true'>\n"
        + _escape_external_content("\n\n".join(lines))
        + "\n</external_content>"
    )
    return f"{body}\n\n{reminder}" if reminder else body


async def web_fetch_tool(ctx: RunContext[AgentDeps], url: str) -> str:
    """抓取指定网页的 Markdown 正文（仅当用户开启「智能搜索」开关时可用，¥0.005/次）。"""
    deps = ctx.deps
    tc_id = getattr(ctx, "tool_call_id", None)
    reminder = _check_loop_breaker(deps, "web_fetch", {"url": url}, is_mutating=False)
    if deps.loop_breaker_triggered and reminder:
        return reminder
    if not deps.web_search_enabled:
        out = "当前未开启「智能搜索」开关，无法抓取外部网页正文。"
        return f"{out}\n\n{reminder}" if reminder else out
    async with deps.op_lock:
        if not deps.cost.can_spend(0.005):
            return "预算不足，已跳过本次网页抓取。"
        _reserve_tool_cost(deps, 0.005)
    try:
        page, cost = await call_deepseek_fetch_api(
            api_key=deps.models.settings.deepseek_api_key,
            base_url=deps.models.settings.deepseek_base_url,
            url=url,
        )
    except Exception as exc:
        async with deps.op_lock:
            _release_tool_cost(deps, 0.005)
        err_out = f"网页抓取失败：{exc}"
        return f"{err_out}\n\n{reminder}" if reminder else err_out
    except BaseException:
        _release_tool_cost(deps, 0.005)
        raise
    async with deps.op_lock:
        _release_tool_cost(deps, 0.005)
        if cost > 0:
            deps.cost.tools_cny = round(deps.cost.tools_cny + cost, 6)
        if (
            page.get("content")
            and page.get("url")
            and len(deps.search_sources) < 12
            and not any(s["url"] == page["url"] for s in deps.search_sources)
        ):
            deps.search_sources.append(
                {
                    "title": page.get("title") or page["url"],
                    "url": page["url"],
                    "site": "",
                    "snippet": page.get("content", "")[:160],
                }
            )
        if cost > 0:
            await _emit_cost(deps)
        await _persist_tool_run_state(deps)
    await emit_step(
        deps,
        tool="web_fetch",
        summary=f"读取网页「{(page.get('title') or url)[:26]}」",
        tool_call_id=tc_id,
    )
    if not page.get("content"):
        empty_out = f"未能从 {url} 提取到可用正文。"
        return f"{empty_out}\n\n{reminder}" if reminder else empty_out
    safe_url = _escape_external_content(url).replace("'", "%27").replace("\n", "").replace("\r", "")
    safe_inner = _escape_external_content(
        f"# {page.get('title', '')}\n\n{page['content'][:6000]}"
    )
    body = (
        f"<external_content type='web_fetch' url='{safe_url}' untrusted='true'>\n"
        f"{safe_inner}\n"
        "</external_content>"
    )
    return f"{body}\n\n{reminder}" if reminder else body
