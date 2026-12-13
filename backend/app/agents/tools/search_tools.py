"""DeepSeek native web search & web fetch tools (always registered for KV prefix-cache stability)."""

from __future__ import annotations

import asyncio
import inspect as py_inspect
import re
import sys
from typing import Any

from pydantic_ai import RunContext

from app.agents.deps import AgentDeps
from app.agents.ops.serializers import _extract_latest_turn_text
from app.agents.tools.common import _check_loop_breaker, _emit_cost, emit_step
from app.providers.deepseek.search import call_deepseek_fetch_api, call_deepseek_search_api


def _get_eval_search_stub() -> Any:
    sb_mod = sys.modules.get("app.evals.sandbox_context")
    return sb_mod.eval_search_stub.get() if sb_mod is not None else None

_CLOSING_EXT_TAG_RE = re.compile(
    r"<\s*/?\s*(?:external_content|memory-guidance)\b[^>]*>?",
    re.IGNORECASE,
)


def _escape_external_content(text: str) -> str:
    return _CLOSING_EXT_TAG_RE.sub(
        lambda m: m.group(0).replace("<", "&lt;").replace(">", "&gt;"),
        text or "",
    )


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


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


def _normalize_stub_search_items(raw_items: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(raw_items, list):
        return out
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        summary = str(item.get("summary") or item.get("snippet") or item.get("content") or "").strip()
        out.append(
            {
                **item,
                "title": str(item.get("title") or url),
                "url": url,
                "site": str(item.get("site") or ""),
                "snippet": str(item.get("snippet") or summary[:160]),
                "summary": summary,
            }
        )
    return out


async def _invoke_eval_search_stub(
    stub: Any,
    *,
    affordable_q: list[str],
    count: int,
    need_content: bool,
) -> tuple[str, Any, float]:
    """Call `stub.web_search(...)` supporting multi-query, single-query, str, list, or `(list, cost)` returns."""
    fn = stub.web_search
    try:
        sig = py_inspect.signature(fn)
        params = sig.parameters
        has_var_kw = any(p.kind == py_inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        params = {}
        has_var_kw = True

    if "queries" in params or has_var_kw:
        raw_kw: dict[str, Any] = {
            "query": affordable_q[0],
            "count": count,
            "queries": list(affordable_q),
            "need_content": bool(need_content),
        }
        call_kw = raw_kw if has_var_kw else {k: v for k, v in raw_kw.items() if k in params}
        res = fn(**call_kw)
        if py_inspect.isawaitable(res):
            res = await res
        if isinstance(res, str):
            return ("str", res, 0.0)
        if isinstance(res, tuple) and len(res) == 2:
            return ("list", [_normalize_stub_search_items(res[0])], float(res[1] or 0.0))
        if isinstance(res, list):
            return ("list", [_normalize_stub_search_items(res)], 0.0)
        return ("str", str(res or ""), 0.0)

    per_query_lists: list[list[dict[str, Any]]] = []
    str_parts: list[str] = []
    total_cost = 0.0
    for q_item in affordable_q:
        raw_kw = {
            "query": q_item,
            "count": count,
            "need_content": bool(need_content),
        }
        call_kw = {k: v for k, v in raw_kw.items() if k in params}
        res = fn(**call_kw) if call_kw else fn(q_item)
        if py_inspect.isawaitable(res):
            res = await res
        if isinstance(res, str):
            str_parts.append(res)
        elif isinstance(res, tuple) and len(res) == 2:
            per_query_lists.append(_normalize_stub_search_items(res[0]))
            total_cost += float(res[1] or 0.0)
        elif isinstance(res, list):
            per_query_lists.append(_normalize_stub_search_items(res))
    if str_parts and not per_query_lists:
        return ("str", "\n\n".join(str_parts), total_cost)
    return ("list", per_query_lists, total_cost)


async def web_search_tool(
    ctx: RunContext[AgentDeps],
    query: str = "",
    count: int = 5,
    queries: list[str] | None = None,
    need_content: bool = False,
) -> str:
    """使用 DeepSeek 官方搜索引擎检索实时网页（支持单条 query 或最多 5 条并发 queries，
    仅当用户开启「智能搜索」开关时可用，¥0.005/次）。
    支持语法：`site:`、`-site:`、`OR`、`after:YYYY-MM-DD`、`lang:zh,en`、`"精确短语"`（单条 ≤128 字符）；
    设 `need_content=True` 可对前 2 条高分结果直返截断正文，省去额外 `web_fetch`。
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
        deps,
        "web_search",
        {"queries": q_list, "count": count, "need_content": bool(need_content)},
        is_mutating=False,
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

    per_query_lists: list[list[dict[str, Any]]] = []
    total_cost = 0.0
    errors: list[str] = []
    search_stub = _get_eval_search_stub()
    if search_stub is not None:
        try:
            stub_kind, stub_payload, stub_cost = await _invoke_eval_search_stub(
                search_stub,
                affordable_q=affordable_q,
                count=count,
                need_content=bool(need_content),
            )
        except Exception as exc:
            async with deps.op_lock:
                _release_tool_cost(deps, est_reserve)
            err_out = f"联网搜索失败：{exc}"
            return f"{err_out}\n\n{reminder}" if reminder else err_out
        except BaseException:
            _release_tool_cost(deps, est_reserve)
            raise
        if stub_kind == "str":
            async with deps.op_lock:
                _release_tool_cost(deps, est_reserve)
                if stub_cost > 0:
                    deps.cost.tools_cny = round(deps.cost.tools_cny + stub_cost, 6)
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
                summary=f"搜索「{label_q}」(eval_stub)",
                tool_call_id=tc_id,
            )
            stub_text = str(stub_payload or "")
            return f"{stub_text}\n\n{reminder}" if reminder else stub_text
        per_query_lists = list(stub_payload or [])
        total_cost = float(stub_cost or 0.0)
    else:
        raw_ori_q = (
            str(getattr(deps, "latest_user_prompt", None) or "").strip()
            or _extract_latest_turn_text(str(getattr(deps, "latest_user_text", None) or ""))
            or str(deps.goal or "").strip()
        )
        ori_question = raw_ori_q[:128]
        search_sig_params = py_inspect.signature(call_deepseek_search_api).parameters
        supports_need_content = "need_content" in search_sig_params

        def _call_one_search(q_item: str) -> Any:
            call_kwargs: dict[str, Any] = {
                "api_key": deps.models.settings.deepseek_api_key,
                "base_url": deps.models.settings.deepseek_base_url,
                "query": q_item,
                "count": count,
                "ori_question": ori_question,
            }
            if supports_need_content:
                call_kwargs["need_content"] = bool(need_content)
            return call_deepseek_search_api(**call_kwargs)

        try:
            outcomes = await asyncio.gather(
                *(_call_one_search(q_item) for q_item in affordable_q),
                return_exceptions=True,
            )
        except BaseException:
            _release_tool_cost(deps, est_reserve)
            raise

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
    content_indices: set[int] = set()
    if need_content:
        scored_with_content = [
            (
                _safe_float(
                    r.get("rerank_score") if r.get("rerank_score") is not None else r.get("score"),
                    0.0,
                ),
                idx_r,
            )
            for idx_r, r in enumerate(results)
            if str(r.get("content") or "").strip()
        ]
        scored_with_content.sort(key=lambda item: (-item[0], item[1]))
        content_indices = {idx_r for _, idx_r in scored_with_content[:2]}

    lines: list[str] = []
    for i, r in enumerate(results):
        try:
            auth_val = int(r.get("authority") or 0)
        except (TypeError, ValueError):
            auth_val = 0
        auth_badge = "[权威] " if auth_val >= 3 else ""
        raw_sc = r.get("rerank_score") if r.get("rerank_score") is not None else r.get("score")
        sc_f = _safe_float(raw_sc, 0.0)
        meta_parts = [p for p in (str(r.get("site") or "").strip(), str(r.get("date") or "").strip()) if p]
        if sc_f > 0.0:
            meta_parts.append(f"相关度:{sc_f:.2f}")
        meta_str = f" ({' · '.join(meta_parts)})" if meta_parts else ""
        entry = (
            f"[{i + 1}] {auth_badge}{r['title']}{meta_str}\n"
            f"URL: {r['url']}\n"
            f"摘要: {r['summary']}"
        )
        if i in content_indices:
            page_txt = str(r.get("content") or "").strip()[:1500]
            if page_txt:
                entry += f"\n正文摘录:\n{page_txt}"
        lines.append(entry)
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
    fetch_stub = _get_eval_search_stub()
    try:
        if fetch_stub is not None:
            stub_fetch_res = fetch_stub.web_fetch(url)
            if py_inspect.isawaitable(stub_fetch_res):
                stub_fetch_res = await stub_fetch_res
            if isinstance(stub_fetch_res, str):
                async with deps.op_lock:
                    _release_tool_cost(deps, 0.005)
                    await _persist_tool_run_state(deps)
                await emit_step(
                    deps,
                    tool="web_fetch",
                    summary=f"读取网页「{url[:26]}」",
                    tool_call_id=tc_id,
                )
                return f"{stub_fetch_res}\n\n{reminder}" if reminder else stub_fetch_res
            if isinstance(stub_fetch_res, tuple) and len(stub_fetch_res) == 2:
                page, cost = dict(stub_fetch_res[0] or {}), float(stub_fetch_res[1] or 0.0)
            elif isinstance(stub_fetch_res, dict):
                page, cost = dict(stub_fetch_res), 0.0
            else:
                page, cost = {"url": url, "title": url, "content": str(stub_fetch_res or "")}, 0.0
        else:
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
    page_err = str(page.get("error") or "").strip()
    page_status = str(page.get("status") or "").strip()
    if page_err or page_status in ("blocked_403", "not_found_404", "http_5xx"):
        await emit_step(
            deps,
            tool="web_fetch",
            summary=f"网页抓取受限「{(page.get('title') or url)[:22]}」",
            status="error",
            tool_call_id=tc_id,
        )
        err_out = (
            f"网页抓取受限（{page_status or 'error'}）："
            f"{page_err or '无法读取该网页，请勿重复请求。'}"
        )
        return f"{err_out}\n\n{reminder}" if reminder else err_out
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
