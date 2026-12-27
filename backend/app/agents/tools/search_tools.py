"""DeepSeek native web search & web fetch tools (always registered for KV prefix-cache stability)."""

from __future__ import annotations

import asyncio
import contextlib
import inspect as py_inspect
import re
import sys
from typing import Any
from urllib.parse import urlparse

from pydantic_ai import RunContext

from app.agents.deps import AgentDeps
from app.agents.model_hints import _extract_latest_turn_text
from app.agents.tool_lease import STALE_TURN, current_turn
from app.agents.tools.common import (
    _check_loop_breaker,
    _emit_cost,
    check_mid_turn_probe_write_block,
    emit_step,
)
from app.core.database import release_readonly_tx
from app.core.pricing import DEEPSEEK_TOOL_REQUEST_CNY, VOLCENGINE_WEB_SEARCH_CNY_PER_CALL, calculate_actual_cost_cny
from app.providers.base import TextGenerationRequest
from app.providers.deepseek.search import call_deepseek_fetch_api, call_deepseek_search_api
from app.services.usage_audit import begin_audit

_ORIG_CALL_DEEPSEEK_SEARCH_API = call_deepseek_search_api
_ORIG_CALL_DEEPSEEK_FETCH_API = call_deepseek_fetch_api


def web_search_guidance(enabled: bool, settings: Any, sandbox: bool) -> str:
    """Describe the active route at runtime without changing the cached tool schemas."""
    prefix = "智能搜索开关状态: "
    if not enabled:
        return prefix + "未开启（请勿调用 web_search / web_fetch）"
    if sandbox or settings is None:
        return prefix + "已开启（需要最新资讯时可调用 web_search / web_fetch）"
    if str(getattr(settings, "deepseek_api_key", "") or "").strip():
        return prefix + f"已开启（DeepSeek 搜索与网页读取，预计每个有效请求 ¥{DEEPSEEK_TOOL_REQUEST_CNY:g}）"
    if str(getattr(settings, "volcengine_ark_api_key", "") or "").strip():
        return prefix + (
            f"已开启（方舟联网搜索，预计每次搜索 ¥{VOLCENGINE_WEB_SEARCH_CNY_PER_CALL:g}。"
            "web_fetch 仅提供搜索摘要，无法验证指定网页原文）"
        )
    return prefix + "未就绪（需配置 DeepSeek 或火山方舟 Key，请勿调用 web_search / web_fetch）"


def _add_ark_sources(deps: AgentDeps, sources: list[dict[str, str]]) -> None:
    seen = {s["url"] for s in deps.search_sources}
    for src in sources:
        if src["url"] not in seen and len(deps.search_sources) < 12:
            seen.add(src["url"])
            deps.search_sources.append(src)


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


_ARK_MD_LINK_RE = re.compile(r"\[([^\]]{1,120})\]\((https?://[^\s)]+)\)")
_ARK_BARE_URL_RE = re.compile(r"https?://[^\s<>)\"'\]]+")


def _extract_ark_search_sources(text: str) -> list[dict[str, str]]:
    sources: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for m in _ARK_MD_LINK_RE.finditer(text or ""):
        title, raw_url = m.group(1).strip(), m.group(2).strip().rstrip(".,;，。；")
        if raw_url and raw_url not in seen_urls:
            seen_urls.add(raw_url)
            host = urlparse(raw_url).hostname or ""
            sources.append(
                {
                    "title": title or raw_url,
                    "url": raw_url,
                    "site": host,
                    "snippet": title[:160],
                }
            )
    for m in _ARK_BARE_URL_RE.finditer(text or ""):
        raw_url = m.group(0).strip().rstrip(".,;，。；")
        if raw_url and raw_url not in seen_urls:
            seen_urls.add(raw_url)
            host = urlparse(raw_url).hostname or ""
            sources.append(
                {
                    "title": host or raw_url,
                    "url": raw_url,
                    "site": host,
                    "snippet": "",
                }
            )
    return sources


def _is_ark_model_not_open_error(exc: BaseException) -> bool:
    if isinstance(exc, asyncio.CancelledError) or not isinstance(exc, Exception):
        return False
    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
    if status_code == 404:
        return True
    msg_low = f"{type(exc).__name__} {exc}".lower()
    resp_obj = getattr(exc, "response", None)
    if resp_obj is not None:
        with contextlib.suppress(Exception):
            msg_low += " " + str(getattr(resp_obj, "text", "") or "").lower()
    return any(
        tok in msg_low
        for tok in (
            "modelnotopen",
            "servicenotopen",
            "notfound",
            "not found",
            "404",
            "does not exist",
            "未开通",
        )
    )


async def _call_volcengine_ark_native_search(
    deps: AgentDeps,
    *,
    queries: list[str],
    count: int = 5,
    ori_question: str = "",
    action: str = "web_search",
) -> tuple[str, list[dict[str, str]], float]:
    """Fallback web search via Volcengine Ark Responses API (`tools=[{"type": "web_search"}]`)."""
    try:
        llm_provider, ark_model_id = deps.models.resolve_llm("volcengine:doubao-seed-evolving")
    except Exception:
        llm_provider, ark_model_id = deps.models.resolve_llm(deps.models.default_spec("llm"))

    limit_n = max(1, min(10, int(count or 5)))
    joined_q = " / ".join(queries)
    ctx_line = f"\n背景问题：{ori_question}" if ori_question else ""
    prompt_txt = (
        f"请联网检索以下查询并按要点汇总最新事实、数据与来源链接（格式：[标题](URL) + 摘要）：\n"
        f"检索词：{joined_q}{ctx_line}"
    )
    req_params: dict[str, Any] = {
        "tools": [{"type": "web_search", "limit": limit_n}],
        "max_tokens": 1536,
    }
    sys_prompt_ws = "你是精准的实时联网检索助手。仅依据联网搜索结果输出客观事实与来源 URL，不编造链接。"
    audit_h = await begin_audit(
        category="web_search",
        provider="volcengine",
        model_id=ark_model_id,
        action=action,
        input_summary=joined_q[:200],
        input_payload={"queries": list(queries), "ori_question": ori_question},
        params={"limit": limit_n, "web_search": True},
    )
    try:
        with audit_h.bind():
            res = await llm_provider.generate_text(
                TextGenerationRequest(
                    model_id=ark_model_id,
                    prompt=prompt_txt,
                    system_prompt=sys_prompt_ws,
                    thinking_enabled=False,
                    params=req_params,
                )
            )
    except BaseException as exc:
        st = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
        await audit_h.finish(status=st, error=exc)
        if not ("doubao-seed-evolving" in str(ark_model_id or "").lower() and _is_ark_model_not_open_error(exc)):
            raise
        llm_provider, ark_model_id = deps.models.resolve_llm("volcengine:doubao-seed-2-1-pro-260915")
        audit_h = await begin_audit(
            category="web_search",
            provider="volcengine",
            model_id=ark_model_id,
            action=action,
            input_summary=joined_q[:200],
            input_payload={"queries": list(queries), "ori_question": ori_question},
            params={"limit": limit_n, "web_search": True},
        )
        try:
            with audit_h.bind():
                res = await llm_provider.generate_text(
                    TextGenerationRequest(
                        model_id=ark_model_id,
                        prompt=prompt_txt,
                        system_prompt=sys_prompt_ws,
                        thinking_enabled=False,
                        params=req_params,
                    )
                )
        except BaseException as retry_exc:
            retry_st = "cancelled" if isinstance(retry_exc, asyncio.CancelledError) else "failed"
            await audit_h.finish(status=retry_st, error=retry_exc)
            raise

    raw_usage = dict(res.usage or {})
    tool_u = raw_usage.get("tool_usage") if isinstance(raw_usage.get("tool_usage"), dict) else {}
    raw_ws_cnt = tool_u.get("web_search")
    try:
        ws_calls = int(raw_ws_cnt) if raw_ws_cnt is not None else (1 if res.text.strip() else 0)
    except (TypeError, ValueError):
        ws_calls = 1 if res.text.strip() else 0
    ws_calls = max(0, ws_calls)
    audit_usage = {**raw_usage, "search_calls": ws_calls}
    out_text = (res.text or "").strip()
    await audit_h.finish(
        status="success",
        usage=audit_usage,
        media_count=ws_calls,
        vendor_request_id=getattr(res, "vendor_request_id", None),
        output_summary=out_text[:300],
        output_payload={"search_calls": ws_calls},
    )
    ws_bd = calculate_actual_cost_cny(
        category="web_search",
        provider="volcengine",
        model_id=ark_model_id,
        usage=audit_usage,
        media_count=ws_calls,
    )
    total_cny = round(float(ws_bd.cost_cny or 0.0), 6)
    return out_text, _extract_ark_search_sources(out_text), total_cny


async def web_search_tool(
    ctx: RunContext[AgentDeps],
    query: str = "",
    count: int = 5,
    queries: list[str] | None = None,
    need_content: bool = False,
) -> str:
    """检索实时网页（单条 query 或最多 5 条 queries，仅开启「智能搜索」时可用，按当前搜索引擎计价）。
    支持语法：`site:`、`-site:`、`OR`、`after:YYYY-MM-DD`、`lang:zh,en`、`"精确短语"`（单条 ≤128 字符）；
    DeepSeek 模式设 `need_content=True` 可直返前 2 条高分结果的截断正文。方舟模式提供搜索摘要。
    """
    deps = ctx.deps
    tc_id = getattr(ctx, "tool_call_id", None)
    probe_block = check_mid_turn_probe_write_block(deps)
    if probe_block:
        return probe_block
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
        out = "当前未开启「智能搜索」开关，请直接基于画布与已有知识处理，或提示用户开启「智能搜索」后再联网查询。"
        return f"{out}\n\n{reminder}" if reminder else out

    if not q_list:
        return "请提供至少一个有效的搜索关键词（query 或 queries）。"

    search_stub = _get_eval_search_stub()
    if (
        search_stub is None
        and call_deepseek_search_api is _ORIG_CALL_DEEPSEEK_SEARCH_API
        and not (deps.models.settings.deepseek_api_key or "").strip()
        and not (deps.models.settings.volcengine_ark_api_key or "").strip()
    ):
        out = (
            "当前账号未配置联网搜索所需的 DeepSeek 或火山方舟 API Key，"
            "已跳过外部搜索，请直接基于画布素材与已有知识完成任务。"
        )
        return f"{out}\n\n{reminder}" if reminder else out
    use_ark_search_fallback = (
        search_stub is None
        and call_deepseek_search_api is _ORIG_CALL_DEEPSEEK_SEARCH_API
        and not bool((deps.models.settings.deepseek_api_key or "").strip())
        and bool((deps.models.settings.volcengine_ark_api_key or "").strip())
    )
    affordable_q: list[str] = []
    est_reserve = 0.0
    async with deps.op_lock:
        if not await current_turn(deps):
            return STALE_TURN
        if use_ark_search_fallback:
            if not deps.cost.can_spend(VOLCENGINE_WEB_SEARCH_CNY_PER_CALL):
                return "预算不足，已跳过本次联网搜索。"
            affordable_q = list(q_list)
            est_reserve = round(VOLCENGINE_WEB_SEARCH_CNY_PER_CALL, 6)
            _reserve_tool_cost(deps, est_reserve)
        else:
            for idx, q_item in enumerate(q_list, start=1):
                if deps.cost.can_spend(DEEPSEEK_TOOL_REQUEST_CNY * idx):
                    affordable_q.append(q_item)
            if not affordable_q:
                return "预算不足，已跳过本次联网搜索。"
            est_reserve = round(DEEPSEEK_TOOL_REQUEST_CNY * len(affordable_q), 6)
            _reserve_tool_cost(deps, est_reserve)
        await release_readonly_tx(deps.db)

    per_query_lists: list[list[dict[str, Any]]] = []
    total_cost = 0.0
    errors: list[str] = []
    if search_stub is not None:
        try:
            stub_kind, stub_payload, stub_cost = await _invoke_eval_search_stub(
                search_stub,
                affordable_q=affordable_q,
                count=count,
                need_content=bool(need_content),
            )
        except Exception as exc:
            label_q = (
                f"{affordable_q[0][:18]} 等 {len(affordable_q)} 组词" if len(affordable_q) > 1 else affordable_q[0][:26]
            )
            async with deps.op_lock:
                _release_tool_cost(deps, est_reserve)
                await emit_step(
                    deps,
                    tool="web_search",
                    summary=f"联网搜索失败「{label_q}」",
                    status="error",
                    tool_call_id=tc_id,
                )
                await _persist_tool_run_state(deps)
            err_out = f"联网搜索失败：{exc}"
            return f"{err_out}\n\n{reminder}" if reminder else err_out
        except BaseException:
            _release_tool_cost(deps, est_reserve)
            raise
        if stub_kind == "str":
            label_q = (
                f"{affordable_q[0][:18]} 等 {len(affordable_q)} 组词" if len(affordable_q) > 1 else affordable_q[0][:26]
            )
            async with deps.op_lock:
                _release_tool_cost(deps, est_reserve)
                if stub_cost > 0:
                    deps.cost.tools_cny = round(deps.cost.tools_cny + stub_cost, 6)
                    await _emit_cost(deps)
                await emit_step(
                    deps,
                    tool="web_search",
                    summary=f"搜索「{label_q}」(eval_stub)",
                    tool_call_id=tc_id,
                )
                await _persist_tool_run_state(deps)
            stub_text = str(stub_payload or "")
            return f"{stub_text}\n\n{reminder}" if reminder else stub_text
        per_query_lists = list(stub_payload or [])
        total_cost = float(stub_cost or 0.0)
    elif use_ark_search_fallback:
        raw_ori_q = (
            str(getattr(deps, "latest_user_prompt", None) or "").strip()
            or _extract_latest_turn_text(str(getattr(deps, "latest_user_text", None) or ""))
            or str(deps.goal or "").strip()
        )
        try:
            ark_txt, ark_sources, ark_cost = await _call_volcengine_ark_native_search(
                deps,
                queries=affordable_q,
                count=count,
                ori_question=raw_ori_q[:128],
                action="web_search",
            )
        except Exception as exc:
            label_q = (
                f"{affordable_q[0][:18]} 等 {len(affordable_q)} 组词" if len(affordable_q) > 1 else affordable_q[0][:26]
            )
            async with deps.op_lock:
                _release_tool_cost(deps, est_reserve)
                await emit_step(
                    deps,
                    tool="web_search",
                    summary=f"联网搜索失败「{label_q}」",
                    status="error",
                    tool_call_id=tc_id,
                )
                await _persist_tool_run_state(deps)
            err_out = f"联网搜索失败：{exc}"
            return f"{err_out}\n\n{reminder}" if reminder else err_out
        except BaseException:
            _release_tool_cost(deps, est_reserve)
            raise

        label_q = (
            f"{affordable_q[0][:18]} 等 {len(affordable_q)} 组词" if len(affordable_q) > 1 else affordable_q[0][:26]
        )
        async with deps.op_lock:
            _release_tool_cost(deps, est_reserve)
            if ark_cost > 0:
                deps.cost.tools_cny = round(deps.cost.tools_cny + ark_cost, 6)
            _add_ark_sources(deps, ark_sources)
            if ark_cost > 0:
                await _emit_cost(deps)
            await emit_step(
                deps,
                tool="web_search",
                summary=f"搜索「{label_q}」(方舟联网)",
                tool_call_id=tc_id,
            )
            await _persist_tool_run_state(deps)
        if not ark_txt:
            empty_out = f"未搜索到关于「{' / '.join(affordable_q)}」的网页结果。"
            return f"{empty_out}\n\n{reminder}" if reminder else empty_out
        body = (
            "<external_content type='web_search' untrusted='true'>\n"
            + _escape_external_content(ark_txt)
            + "\n</external_content>"
        )
        return f"{body}\n\n{reminder}" if reminder else body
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

    label_q = f"{affordable_q[0][:18]} 等 {len(affordable_q)} 组词" if len(affordable_q) > 1 else affordable_q[0][:26]
    if not results and errors:
        async with deps.op_lock:
            _release_tool_cost(deps, est_reserve)
            if total_cost > 0:
                deps.cost.tools_cny = round(deps.cost.tools_cny + total_cost, 6)
                await _emit_cost(deps)
            await emit_step(
                deps,
                tool="web_search",
                summary=f"联网搜索失败「{label_q}」",
                status="error",
                tool_call_id=tc_id,
            )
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
        await emit_step(
            deps,
            tool="web_search",
            summary=f"搜索「{label_q}」({len(results)} 条)",
            tool_call_id=tc_id,
        )
        await _persist_tool_run_state(deps)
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
        entry = f"[{i + 1}] {auth_badge}{r['title']}{meta_str}\nURL: {r['url']}\n摘要: {r['summary']}"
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
    """读取指定网页。仅智能搜索开启时可用，按引擎计价。方舟只提供搜索摘要，不能视为网页正文。"""
    deps = ctx.deps
    tc_id = getattr(ctx, "tool_call_id", None)
    probe_block = check_mid_turn_probe_write_block(deps)
    if probe_block:
        return probe_block
    reminder = _check_loop_breaker(deps, "web_fetch", {"url": url}, is_mutating=False)
    if deps.loop_breaker_triggered and reminder:
        return reminder
    if not deps.web_search_enabled:
        out = "当前未开启「智能搜索」开关，无法抓取外部网页正文。"
        return f"{out}\n\n{reminder}" if reminder else out
    fetch_stub = _get_eval_search_stub()
    if (
        fetch_stub is None
        and call_deepseek_fetch_api is _ORIG_CALL_DEEPSEEK_FETCH_API
        and not (deps.models.settings.deepseek_api_key or "").strip()
        and not (deps.models.settings.volcengine_ark_api_key or "").strip()
    ):
        out = (
            "当前账号未配置联网搜索所需的 DeepSeek 或火山方舟 API Key，"
            "已跳过外部网页抓取，请直接基于画布素材与已有知识完成任务。"
        )
        return f"{out}\n\n{reminder}" if reminder else out
    use_ark_fetch_fallback = bool(
        fetch_stub is None
        and call_deepseek_fetch_api is _ORIG_CALL_DEEPSEEK_FETCH_API
        and not bool((deps.models.settings.deepseek_api_key or "").strip())
        and bool((deps.models.settings.volcengine_ark_api_key or "").strip())
    )
    est_fetch_reserve = VOLCENGINE_WEB_SEARCH_CNY_PER_CALL if use_ark_fetch_fallback else DEEPSEEK_TOOL_REQUEST_CNY
    async with deps.op_lock:
        if not await current_turn(deps):
            return STALE_TURN
        if not deps.cost.can_spend(est_fetch_reserve):
            return "预算不足，已跳过本次网页抓取。"
        _reserve_tool_cost(deps, est_fetch_reserve)
        await release_readonly_tx(deps.db)
    try:
        if fetch_stub is not None:
            stub_fetch_res = fetch_stub.web_fetch(url)
            if py_inspect.isawaitable(stub_fetch_res):
                stub_fetch_res = await stub_fetch_res
            if isinstance(stub_fetch_res, str):
                async with deps.op_lock:
                    _release_tool_cost(deps, est_fetch_reserve)
                    await emit_step(
                        deps,
                        tool="web_fetch",
                        summary=f"读取网页「{url[:26]}」",
                        tool_call_id=tc_id,
                    )
                    await _persist_tool_run_state(deps)
                return f"{stub_fetch_res}\n\n{reminder}" if reminder else stub_fetch_res
            if isinstance(stub_fetch_res, tuple) and len(stub_fetch_res) == 2:
                page, cost = dict(stub_fetch_res[0] or {}), float(stub_fetch_res[1] or 0.0)
            elif isinstance(stub_fetch_res, dict):
                page, cost = dict(stub_fetch_res), 0.0
            else:
                page, cost = {"url": url, "title": url, "content": str(stub_fetch_res or "")}, 0.0
        elif use_ark_fetch_fallback:
            clean_fetch_url = (url or "").strip()
            if not clean_fetch_url.startswith(("http://", "https://")):
                raise ValueError("网页抓取仅支持 http:// 或 https:// 链接")
            ark_txt, ark_sources, cost = await _call_volcengine_ark_native_search(
                deps,
                queries=[clean_fetch_url],
                count=3,
                ori_question=f"读取并提炼网页要点：{clean_fetch_url[:100]}",
                action="web_fetch",
            )
            page = {"content": ark_txt}
        else:
            page, cost = await call_deepseek_fetch_api(
                api_key=deps.models.settings.deepseek_api_key,
                base_url=deps.models.settings.deepseek_base_url,
                url=url,
            )
    except Exception as exc:
        async with deps.op_lock:
            _release_tool_cost(deps, est_fetch_reserve)
            await emit_step(
                deps,
                tool="web_fetch",
                summary=f"网页抓取失败「{(url or '')[:22]}」",
                status="error",
                tool_call_id=tc_id,
            )
            await _persist_tool_run_state(deps)
        err_out = f"网页抓取失败：{exc}"
        return f"{err_out}\n\n{reminder}" if reminder else err_out
    except BaseException:
        _release_tool_cost(deps, est_fetch_reserve)
        raise
    page_err = str(page.get("error") or "").strip()
    page_status = str(page.get("status") or "").strip()
    is_restricted = bool(page_err or page_status in ("blocked_403", "not_found_404", "http_5xx"))
    async with deps.op_lock:
        _release_tool_cost(deps, est_fetch_reserve)
        if cost > 0:
            deps.cost.tools_cny = round(deps.cost.tools_cny + cost, 6)
        if use_ark_fetch_fallback:
            _add_ark_sources(deps, ark_sources)
        elif (
            not is_restricted
            and page.get("content")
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
        if use_ark_fetch_fallback:
            await emit_step(
                deps,
                tool="web_search",
                summary="方舟联网搜索摘要，未直接读取目标网页" if ark_txt else "方舟联网搜索未返回摘要",
                tool_call_id=tc_id,
            )
        elif is_restricted:
            await emit_step(
                deps,
                tool="web_fetch",
                summary=f"网页抓取受限「{(page.get('title') or url)[:22]}」",
                status="error",
                tool_call_id=tc_id,
            )
        else:
            await emit_step(
                deps,
                tool="web_fetch",
                summary=f"读取网页「{(page.get('title') or url)[:26]}」",
                tool_call_id=tc_id,
            )
        await _persist_tool_run_state(deps)
    if use_ark_fetch_fallback:
        body = "仅有方舟联网搜索摘要，未直接验证目标网页。不可将摘要当作该页原文或声称已读取该页。"
        if ark_txt:
            body += "\n<external_content type='web_search' untrusted='true'>\n"
            body += _escape_external_content(ark_txt[:6000]) + "\n</external_content>"
        else:
            body = "方舟联网搜索未返回可用摘要，未直接验证目标网页。"
        return f"{body}\n\n{reminder}" if reminder else body
    if is_restricted:
        err_out = f"网页抓取受限（{page_status or 'error'}）：{page_err or '无法读取该网页，请勿重复请求。'}"
        return f"{err_out}\n\n{reminder}" if reminder else err_out
    if not page.get("content"):
        empty_out = f"未能从 {url} 提取到可用正文。"
        return f"{empty_out}\n\n{reminder}" if reminder else empty_out
    safe_url = _escape_external_content(url).replace("'", "%27").replace("\n", "").replace("\r", "")
    safe_inner = _escape_external_content(f"# {page.get('title', '')}\n\n{page['content'][:6000]}")
    body = f"<external_content type='web_fetch' url='{safe_url}' untrusted='true'>\n{safe_inner}\n</external_content>"
    return f"{body}\n\n{reminder}" if reminder else body
