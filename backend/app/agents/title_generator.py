"""Asynchronous first-prompt Canvas & Thread title generator (`~10` CJK chars / `~5` words)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from typing import Any

from sqlalchemy import or_, select, update

from app.core.events import CanvasEvent
from app.models.audit import UsageAuditLog
from app.models.canvas import Canvas
from app.models.thread import Thread
from app.providers import ModelRegistry, TextGenerationRequest
from app.services.usage_audit import audit_scope, begin_audit

logger = logging.getLogger(__name__)

UNTITLED_CANVAS_NAMES: frozenset[str] = frozenset(
    {
        "未命名画布",
        "未命名畫布",
        "未命名项目",
        "新建画布",
        "Untitled",
        "Untitled Canvas",
        "",
    }
)
_NUMBERED_UNTITLED_RE = re.compile(
    r"^(?:未命名画布|未命名畫布|未命名项目|新建画布|untitled(?:\s+canvas)?)(?:\s*[-#]?\s*\d+|\s*\(\d+\))?$",
    re.IGNORECASE,
)


def is_untitled_canvas_name(title: str | None) -> bool:
    """Return True if `title` matches default untitled canvas names or numbered variants."""
    clean = (title or "").strip()
    if clean in UNTITLED_CANVAS_NAMES:
        return True
    return bool(_NUMBERED_UNTITLED_RE.match(clean))


_TITLE_SYSTEM_PROMPT = (
    "Create a concise title for an AI creative canvas session from the supplied human messages.\n"
    "Return only the title on one line, in plain text of natural language, with no quotes, prefix, "
    "explanation, Markdown, XML, or control codes. No code is allowed.\n"
    "Use the language of the messages.\n"
    "Aim for about 5 words in non-CJK languages or 10 CJK characters.\n"
    "If the messages give little to name, still return a short best-effort title instead of explaining."
)

_EMPHASIS_WRAPPER_RE = re.compile(r"^(?P<marker>\*{1,3})(?P<inner>\S(?:.*\S)?)(?P=marker)$")
_SURROUNDING_QUOTES: tuple[tuple[str, str], ...] = (
    ('"', '"'),
    ("'", "'"),
    ("“", "”"),
    ("‘", "’"),
    ("「", "」"),
    ("『", "』"),
    ("《", "》"),
    ("`", "`"),
)

_BG_TITLE_TASKS: set[asyncio.Task[None]] = set()


def clean_generated_title(raw_text: str) -> str:
    """Extract first non-empty line, strip wrapping emphasis (`**...**`) & quotes, and bound length."""
    line = ""
    for candidate in (raw_text or "").splitlines():
        stripped = candidate.strip()
        if stripped:
            line = stripped
            break
    if not line:
        return ""

    changed = True
    while changed and line:
        changed = False
        next_line = re.sub(r"^#+\s*", "", line).strip()
        if next_line != line:
            line = next_line
            changed = True
        next_line = re.sub(r"^(?:标题|Title)\s*[:：]\s*", "", line, flags=re.IGNORECASE).strip()
        if next_line != line:
            line = next_line
            changed = True
        if len(line) >= 2:
            m = _EMPHASIS_WRAPPER_RE.match(line)
            if m is not None:
                marker = m.group("marker")
                inner = m.group("inner")
                if marker not in inner:
                    line = inner.strip()
                    changed = True
            for left, right in _SURROUNDING_QUOTES:
                if len(line) >= 2 and line.startswith(left) and line.endswith(right):
                    line = line[len(left) : len(line) - len(right)].strip()
                    changed = True

    line = re.sub(r"\s+", " ", line).strip()
    return line[:40]


def _resolve_title_model_candidates(models: ModelRegistry) -> list[str]:
    m_set = getattr(models, "settings", None)
    if m_set is None:
        return []
    candidates: list[str] = []
    if bool((getattr(m_set, "deepseek_api_key", "") or "").strip()):
        candidates.append("deepseek:deepseek-flash")
    if bool((getattr(m_set, "volcengine_ark_api_key", "") or "").strip()):
        candidates.append("volcengine:doubao-seed-2-1-lite-260915")
        candidates.append("volcengine:doubao-seed-2-1-pro-260915")
    if bool((getattr(m_set, "dashscope_api_key", "") or "").strip()):
        candidates.append("dashscope:qwen3.8-omni-flash")
    if bool((getattr(m_set, "minimax_api_key", "") or "").strip()):
        candidates.append("minimax:MiniMax-M4")
    return candidates


def _resolve_title_model_spec(models: ModelRegistry) -> str | None:
    candidates = _resolve_title_model_candidates(models)
    return candidates[0] if candidates else None


async def generate_short_session_title(
    first_message: str,
    models: ModelRegistry,
) -> str:
    """Synthesize a ~10-char title using an ordered multi-vendor `resolve_llm` fallback chain."""
    snippet = (first_message or "").strip()[:1500]
    candidate_specs = _resolve_title_model_candidates(models)
    if not snippet or not candidate_specs:
        return ""

    framed_prompt = "Generate the session title from this JSON array of human messages:\n" + json.dumps(
        [snippet], ensure_ascii=False
    )
    last_exc: Exception | None = None
    for spec in candidate_specs:
        try:
            llm_provider, model_id = models.resolve_llm(spec)
        except Exception as exc:
            last_exc = exc
            logger.debug("Title model candidate %s failed to resolve: %s", spec, exc)
            continue

        title_audit = await begin_audit(
            category="text_gen",
            provider=getattr(llm_provider, "provider_name", None),
            model_id=model_id,
            action="title_gen",
            input_summary=snippet,
            input_payload={"first_message": snippet},
            params={"reasoning_effort": "none", "max_tokens": 256},
        )
        try:
            with title_audit.bind():
                res = await llm_provider.generate_text(
                    TextGenerationRequest(
                        model_id=model_id,
                        prompt=framed_prompt,
                        system_prompt=_TITLE_SYSTEM_PROMPT,
                        thinking_enabled=False,
                        params={"reasoning_effort": "none", "max_tokens": 256},
                    )
                )
        except BaseException as exc:
            st = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await title_audit.finish(status=st, error=exc)
            if isinstance(exc, asyncio.CancelledError) or not isinstance(exc, Exception):
                raise
            last_exc = exc
            logger.debug(
                "Title generation failed on candidate %s (%s), trying next fallback",
                spec,
                exc,
            )
            continue

        cleaned_title = clean_generated_title(res.text)
        await title_audit.finish(
            status="success",
            usage=getattr(res, "usage", None),
            vendor_request_id=getattr(res, "vendor_request_id", None),
            output_summary=cleaned_title or res.text,
            output_payload={"title": cleaned_title},
        )
        return cleaned_title

    if last_exc is not None:
        raise last_exc
    return ""


async def run_auto_title_task(
    *,
    session_factory: Any,
    canvas_id: str,
    thread_id: str,
    first_message: str,
    models: ModelRegistry,
    update_canvas: bool,
    update_thread: bool,
    fallback_thread_title: str = "",
) -> None:
    """Background task generating title and safely applying it only if canvas/thread wasn't renamed."""
    if not (update_canvas or update_thread):
        return
    if _resolve_title_model_spec(models) is None:
        return
    try:
        with audit_scope(canvas_id=canvas_id, thread_id=thread_id):
            generated = await generate_short_session_title(first_message, models)
        if not generated:
            return

        from app.core.redis import publish_canvas_event

        async with session_factory() as db:
            is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
            c_stmt = select(Canvas).where(Canvas.id == canvas_id).execution_options(populate_existing=True)
            if is_pg:
                c_stmt = c_stmt.with_for_update()
            fresh_canvas = await db.scalar(c_stmt)
            if fresh_canvas is None:
                return

            fresh_thread = await db.scalar(
                select(Thread)
                .where(Thread.id == thread_id, Thread.canvas_id == canvas_id)
                .execution_options(populate_existing=True)
            )

            did_change = False
            did_rename_canvas = False
            old_canvas_title = fresh_canvas.title
            if update_canvas and is_untitled_canvas_name(fresh_canvas.title):
                fresh_canvas.title = generated
                did_change = True
                did_rename_canvas = True

            if update_thread and fresh_thread is not None and fresh_thread.role == "general":
                cur_t = (fresh_thread.title or "").strip()
                if cur_t.startswith("新对话") or (fallback_thread_title and cur_t == fallback_thread_title):
                    fresh_thread.title = generated
                    did_change = True

            if not did_change:
                return

            if did_rename_canvas:
                # Backfill first-turn audit snapshots captured before auto-naming finished
                backfill_conds: list[Any] = [
                    UsageAuditLog.canvas_title_snapshot.is_(None),
                    UsageAuditLog.canvas_title_snapshot.in_(tuple(UNTITLED_CANVAS_NAMES)),
                ]
                if old_canvas_title is not None:
                    backfill_conds.append(UsageAuditLog.canvas_title_snapshot == old_canvas_title)
                await db.execute(
                    update(UsageAuditLog)
                    .where(
                        UsageAuditLog.canvas_id == canvas_id,
                        or_(*backfill_conds),
                    )
                    .values(canvas_title_snapshot=generated[:200])
                )

            await db.commit()
            updated_canvas_title = fresh_canvas.title
            updated_thread_title = fresh_thread.title if fresh_thread is not None else None

        await publish_canvas_event(
            canvas_id,
            CanvasEvent(
                type="canvas.renamed",
                canvas_id=canvas_id,
                thread_id=thread_id,
                data={
                    "canvas_id": canvas_id,
                    "title": updated_canvas_title,
                    "thread_id": thread_id,
                    "thread_title": updated_thread_title,
                },
            ),
        )
    except Exception as exc:
        logger.debug("Auto title generation skipped for canvas %s: %s", canvas_id, exc)


def schedule_auto_title_generation(
    *,
    session_factory: Any,
    canvas_id: str,
    thread_id: str,
    first_message: str,
    models: ModelRegistry,
    update_canvas: bool,
    update_thread: bool,
    fallback_thread_title: str = "",
) -> asyncio.Task[None] | None:
    if not (update_canvas or update_thread) or _resolve_title_model_spec(models) is None:
        return None
    try:
        task = asyncio.create_task(
            run_auto_title_task(
                session_factory=session_factory,
                canvas_id=canvas_id,
                thread_id=thread_id,
                first_message=first_message,
                models=models,
                update_canvas=update_canvas,
                update_thread=update_thread,
                fallback_thread_title=fallback_thread_title,
            )
        )
        _BG_TITLE_TASKS.add(task)
        task.add_done_callback(_BG_TITLE_TASKS.discard)
        return task
    except RuntimeError:
        return None
