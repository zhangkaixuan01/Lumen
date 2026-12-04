"""SSE delta coalescer (`DeltaStreamThrottler`) and PydanticAI `agent.iter()` streaming turn driver."""

from __future__ import annotations

import re
import time
from typing import Any

from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ThinkingPart,
    ThinkingPartDelta,
    ToolCallPart,
    ToolCallPartDelta,
)

from app.agents.aliases import AliasRegistry, sanitize_reply_aliases
from app.agents.canvas_agent import _emit_step
from app.agents.deps import AgentDeps
from app.core.events import CanvasEvent
from app.orchestration.lease import _safe_publish

DELTA_FLUSH_INTERVAL_SEC = 0.075
DELTA_FLUSH_MIN_CHARS = 16
_TRAILING_PARTIAL_ID_RE = re.compile(r"(?:[ng][0-9a-z]{0,7}|(?:nod|edg)_[A-Za-z0-9_-]{0,60})$")
_JSON_TITLE_RE = re.compile(r'"title"\s*:\s*"([^"\\]{1,40})"')


class DeltaStreamThrottler:
    """Coalesce streaming deltas to ~75ms or >=16 chars with alias sanitization & cross-suspend continuity."""

    def __init__(
        self,
        *,
        canvas_id: str,
        run_id: str,
        thread_id: str | None,
        aliases: AliasRegistry,
        initial_step: int = 0,
        emitted_any_text: bool = False,
        initial_seq: int = 0,
        initial_text: str = "",
        initial_thinking: str = "",
    ) -> None:
        self.canvas_id = canvas_id
        self.run_id = run_id
        self.thread_id = thread_id
        self.aliases = aliases
        self._buf_thinking = ""
        self._buf_text = ""
        self.accumulated_thinking = initial_thinking
        self.accumulated_text = initial_text
        self._thinking_t0: float | None = None
        self._thinking_t_end: float | None = None
        self._last_flush = time.perf_counter()
        self.step_idx = initial_step
        self._text_new_segment = False
        self.emitted_any_text = emitted_any_text or bool(initial_text)
        self.seq = initial_seq

    @property
    def real_thinking_seconds(self) -> int | None:
        if self._thinking_t0 is None or self._thinking_t_end is None:
            return None
        return max(1, int(round(self._thinking_t_end - self._thinking_t0)))

    def reset_for_retry(self) -> None:
        self._buf_thinking = ""
        self._buf_text = ""

    def begin_model_step(self, step_idx: int) -> None:
        self.step_idx = step_idx
        if self.emitted_any_text:
            self._text_new_segment = True

    async def push_thinking(self, delta: str) -> None:
        if not delta:
            return
        now = time.perf_counter()
        if self._thinking_t0 is None:
            self._thinking_t0 = now
        self._thinking_t_end = now
        self._buf_thinking += delta
        self.accumulated_thinking += delta
        await self._maybe_flush()

    async def push_text(self, delta: str) -> None:
        if not delta:
            return
        self._buf_text += delta
        self.emitted_any_text = True
        await self._maybe_flush()

    async def _maybe_flush(self, *, force: bool = False) -> None:
        now = time.perf_counter()
        elapsed = now - self._last_flush
        if (
            not force
            and elapsed < DELTA_FLUSH_INTERVAL_SEC
            and len(self._buf_thinking) < DELTA_FLUSH_MIN_CHARS
            and len(self._buf_text) < DELTA_FLUSH_MIN_CHARS
        ):
            return
        if self._buf_thinking:
            chunk = self._buf_thinking
            self._buf_thinking = ""
            self.seq += 1
            await _safe_publish(
                self.canvas_id,
                CanvasEvent(
                    type="reception.thinking.delta",
                    canvas_id=self.canvas_id,
                    run_id=self.run_id,
                    thread_id=self.thread_id,
                    data={
                        "run_id": self.run_id,
                        "step": self.step_idx,
                        "seq": self.seq,
                        "delta": chunk,
                    },
                ),
            )
        if self._buf_text:
            emit_raw = self._buf_text
            hold_tail = ""
            if not force:
                # Hold back any trailing incomplete word that could be part of an internal alias/ID
                m = _TRAILING_PARTIAL_ID_RE.search(emit_raw)
                if m and (m.start() > 0 or len(self._buf_text) <= 64):
                    hold_tail = emit_raw[m.start() :]
                    emit_raw = emit_raw[: m.start()]
            if emit_raw:
                self._buf_text = hold_tail
                clean_chunk = sanitize_reply_aliases(emit_raw, self.aliases)
                if clean_chunk:
                    new_seg = self._text_new_segment
                    if new_seg and self.accumulated_text:
                        self.accumulated_text += "\n\n" + clean_chunk
                    else:
                        self.accumulated_text += clean_chunk
                    self._text_new_segment = False
                    self.seq += 1
                    await _safe_publish(
                        self.canvas_id,
                        CanvasEvent(
                            type="reception.message.delta",
                            canvas_id=self.canvas_id,
                            run_id=self.run_id,
                            thread_id=self.thread_id,
                            data={
                                "run_id": self.run_id,
                                "step": self.step_idx,
                                "seq": self.seq,
                                "delta": clean_chunk,
                                "new_segment": new_seg,
                            },
                        ),
                    )
        self._last_flush = now

    async def flush(self) -> None:
        await self._maybe_flush(force=True)


_DeltaThrottler = DeltaStreamThrottler


def _friendly_tool_running_label(tool_name: str) -> str:
    return {
        "canvas_ops": "正在编排画布节点与空间布局...",
        "generate": "正在配置多模态生成参数与任务队列...",
        "inspect": "正在深度读取画布节点详情...",
        "search_workspace": "正在检索画布与素材库...",
        "web_search": "正在检索实时网页资讯...",
        "web_fetch": "正在读取参考网页正文...",
        "load_skill": "正在加载专业参数规范...",
        "save_memory": "正在记录项目偏好记忆...",
        "revert_run": "正在回滚上一次画布变更...",
        "await_generations": "正在同步生成队列状态...",
        "cancel_generations": "正在取消排队中的生成任务...",
        "ui_action": "正在准备界面快捷操作...",
    }.get(tool_name, f"正在调用 {tool_name}...")


def _extract_latest_step_tokens(
    messages: list[ModelMessage], fallback_usage: Any
) -> tuple[int, int, int]:
    """Return `(latest_single_step_input_tokens, latest_cache_read_tokens, total_output_tokens)`."""
    last_in = 0
    last_cache = 0
    for m in reversed(messages):
        if isinstance(m, ModelResponse) and getattr(m, "usage", None) is not None:
            u = m.usage
            in_t = int(getattr(u, "input_tokens", 0) or 0)
            if in_t > 0:
                last_in = in_t
                last_cache = int(getattr(u, "cache_read_tokens", 0) or 0)
                break
    if last_in == 0 and fallback_usage is not None:
        last_in = int(getattr(fallback_usage, "input_tokens", 0) or 0)
        last_cache = int(getattr(fallback_usage, "cache_read_tokens", 0) or 0)
    out_t = int(getattr(fallback_usage, "output_tokens", 0) or 0) if fallback_usage is not None else 0
    return last_in, last_cache, out_t


async def stream_model_request_step(
    *,
    node: Any,
    agent_run: Any,
    deps: AgentDeps,
    throttler: DeltaStreamThrottler,
) -> None:
    """Stream one PydanticAI `ModelRequestNode` into `DeltaStreamThrottler` & live tool progress."""
    streaming_tc_by_idx: dict[int, list[Any]] = {}
    last_tc_emit = 0.0
    try:
        async with node.stream(agent_run.ctx) as req_stream:
            async for ev in req_stream:
                if isinstance(ev, PartStartEvent):
                    if isinstance(ev.part, ThinkingPart) and ev.part.content:
                        await throttler.push_thinking(ev.part.content)
                    elif isinstance(ev.part, TextPart) and ev.part.content:
                        await throttler.push_text(ev.part.content)
                    elif isinstance(ev.part, ToolCallPart):
                        t_name = ev.part.tool_name
                        tc_id_str = str(ev.part.tool_call_id or "")
                        sid = await _emit_step(
                            deps,
                            tool=t_name,
                            summary=_friendly_tool_running_label(t_name),
                            status="running",
                        )
                        if tc_id_str:
                            deps.active_tool_step_ids[tc_id_str] = sid
                        streaming_tc_by_idx[ev.index] = [sid, t_name, tc_id_str, ""]
                elif isinstance(ev, PartDeltaEvent):
                    if isinstance(ev.delta, ThinkingPartDelta) and ev.delta.content_delta:
                        await throttler.push_thinking(ev.delta.content_delta)
                    elif isinstance(ev.delta, TextPartDelta) and ev.delta.content_delta:
                        await throttler.push_text(ev.delta.content_delta)
                    elif (
                        isinstance(ev.delta, ToolCallPartDelta)
                        and ev.index in streaming_tc_by_idx
                    ):
                        rec = streaming_tc_by_idx[ev.index]
                        if ev.delta.tool_call_id and not rec[2]:
                            rec[2] = str(ev.delta.tool_call_id)
                            deps.active_tool_step_ids[rec[2]] = rec[0]
                        arg_d = ev.delta.args_delta
                        if isinstance(arg_d, str) and arg_d:
                            rec[3] += arg_d
                            now_tc = time.perf_counter()
                            if (now_tc - last_tc_emit) >= 0.30 and rec[1] in (
                                "canvas_ops",
                                "generate",
                            ):
                                titles = _JSON_TITLE_RE.findall(rec[3])
                                if titles:
                                    last_tc_emit = now_tc
                                    await _emit_step(
                                        deps,
                                        tool=rec[1],
                                        summary=(
                                            f"正在构建「{titles[-1][:18]}」"
                                            f"(已规划 {len(titles)} 项)..."
                                        ),
                                        status="running",
                                        step_id=rec[0],
                                    )
    finally:
        await throttler.flush()
