"""Per-trial ContextVar isolation primitives, in-memory Redis/ARQ sandboxes & EvalTraceCollector.

This module intentionally avoids importing any other `app.*` modules so it can be imported safely
from low-level core choke points (`database.py`, `redis.py`, `storage/factory.py`, `usage_audit.py`)
with zero circular-import risk and zero overhead in production (every ContextVar defaults to `None`
or `False`).
"""

from __future__ import annotations

import asyncio
import json
import math
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

MAX_TRACE_STR_CHARS = 20_000


def _truncate_trace_str(value: str, limit: int = MAX_TRACE_STR_CHARS) -> str:
    if len(value) <= limit:
        return value
    omitted = len(value) - limit
    return f"{value[:limit]}...[truncated {omitted} chars]"


def _to_json_safe(val: Any, *, max_str: int = MAX_TRACE_STR_CHARS, depth: int = 0) -> Any:
    """Recursively coerce arbitrary Python / PydanticAI objects into bounded JSON-safe primitives."""
    if depth > 12:
        return "[max_depth]"
    if val is None or isinstance(val, (bool, int)):
        return val
    if isinstance(val, float):
        return val if math.isfinite(val) else None
    if isinstance(val, str):
        return _truncate_trace_str(val, max_str)
    if isinstance(val, (bytes, bytearray)):
        return f"[binary:{len(val)}B]"
    if isinstance(val, dict):
        return {
            str(k): _to_json_safe(v, max_str=max_str, depth=depth + 1)
            for k, v in val.items()
        }
    if isinstance(val, (list, tuple, set)):
        return [_to_json_safe(item, max_str=max_str, depth=depth + 1) for item in val]
    raw_data = getattr(val, "data", None)
    if isinstance(raw_data, (bytes, bytearray)):
        media_type = str(getattr(val, "media_type", "application/octet-stream"))
        return {"type": "binary", "media_type": media_type, "bytes": len(raw_data)}
    raw_url = getattr(val, "url", None)
    if isinstance(raw_url, str) and not isinstance(val, type):
        return {"type": type(val).__name__, "url": _truncate_trace_str(raw_url, min(max_str, 2000))}
    if hasattr(val, "model_dump") and callable(val.model_dump):
        try:
            return _to_json_safe(val.model_dump(mode="json"), max_str=max_str, depth=depth + 1)
        except Exception:
            pass
    return _truncate_trace_str(str(val), max_str)


def serialize_pydantic_ai_messages(
    messages: list[Any],
    *,
    max_str: int = MAX_TRACE_STR_CHARS,
) -> list[dict[str, Any]]:
    """Safely serialize PydanticAI `ModelRequest` / `ModelResponse` objects into JSON-safe dicts."""
    try:
        import pydantic_ai.messages as _pai_messages
        from pydantic_ai.messages import (
            ModelRequest,
            ModelResponse,
            RetryPromptPart,
            TextPart,
            ThinkingPart,
            ToolCallPart,
            ToolReturnPart,
        )
    except Exception:  # pragma: no cover - defensive fallback if pydantic_ai unavailable
        _pai_messages = None  # type: ignore[assignment]
        ModelRequest = None  # type: ignore[assignment,misc]
        ModelResponse = None  # type: ignore[assignment,misc]
        RetryPromptPart = None  # type: ignore[assignment,misc]
        TextPart = None  # type: ignore[assignment,misc]
        ThinkingPart = None  # type: ignore[assignment,misc]
        ToolCallPart = None  # type: ignore[assignment,misc]
        ToolReturnPart = None  # type: ignore[assignment,misc]
    RetryFeedbackPart = (
        getattr(_pai_messages, "RetryFeedbackPart", None) if _pai_messages is not None else None
    )

    serialized: list[dict[str, Any]] = []
    for msg in messages:
        if isinstance(msg, dict):
            serialized.append(_to_json_safe(msg, max_str=max_str))
            continue

        if ModelRequest is not None and isinstance(msg, ModelRequest):
            kind = "request"
        elif ModelResponse is not None and isinstance(msg, ModelResponse):
            kind = "response"
        else:
            kind = str(getattr(msg, "kind", type(msg).__name__))

        parts_out: list[dict[str, Any]] = []
        for part in getattr(msg, "parts", None) or ():
            if ToolCallPart is not None and isinstance(part, ToolCallPart):
                raw_args: Any = getattr(part, "args", None)
                if hasattr(part, "args_as_dict"):
                    try:
                        parsed_args = part.args_as_dict()
                    except Exception:
                        parsed_args = raw_args
                elif isinstance(raw_args, str):
                    try:
                        parsed_args = json.loads(raw_args)
                    except Exception:
                        parsed_args = raw_args
                else:
                    parsed_args = raw_args
                parts_out.append(
                    {
                        "type": "ToolCallPart",
                        "part_kind": str(getattr(part, "part_kind", "tool-call")),
                        "tool_name": str(getattr(part, "tool_name", "") or ""),
                        "args": _to_json_safe(parsed_args, max_str=max_str),
                        "tool_call_id": getattr(part, "tool_call_id", None),
                    }
                )
            elif ToolReturnPart is not None and isinstance(part, ToolReturnPart):
                outcome = getattr(part, "outcome", None)
                is_error = bool(
                    getattr(part, "is_error", False)
                    or (outcome is not None and str(outcome) != "success")
                )
                part_dict: dict[str, Any] = {
                    "type": "ToolReturnPart",
                    "part_kind": str(getattr(part, "part_kind", "tool-return")),
                    "tool_name": str(getattr(part, "tool_name", "") or ""),
                    "tool_call_id": getattr(part, "tool_call_id", None),
                    "content": _to_json_safe(getattr(part, "content", None), max_str=max_str),
                    "is_error": is_error,
                }
                if outcome is not None:
                    part_dict["outcome"] = str(outcome)
                parts_out.append(part_dict)
            elif (RetryPromptPart is not None and isinstance(part, RetryPromptPart)) or (
                RetryFeedbackPart is not None and isinstance(part, RetryFeedbackPart)
            ):
                parts_out.append(
                    {
                        "type": type(part).__name__,
                        "part_kind": str(getattr(part, "part_kind", "retry-prompt")),
                        "tool_name": getattr(part, "tool_name", None),
                        "tool_call_id": getattr(part, "tool_call_id", None),
                        "content": _to_json_safe(getattr(part, "content", None), max_str=max_str),
                        "is_error": True,
                    }
                )
            elif TextPart is not None and isinstance(part, TextPart):
                parts_out.append(
                    {
                        "type": "TextPart",
                        "part_kind": str(getattr(part, "part_kind", "text")),
                        "content": _to_json_safe(getattr(part, "content", ""), max_str=max_str),
                    }
                )
            elif ThinkingPart is not None and isinstance(part, ThinkingPart):
                parts_out.append(
                    {
                        "type": "ThinkingPart",
                        "part_kind": str(getattr(part, "part_kind", "thinking")),
                        "content": _to_json_safe(getattr(part, "content", ""), max_str=max_str),
                    }
                )
            else:
                parts_out.append(
                    {
                        "type": type(part).__name__,
                        "part_kind": str(getattr(part, "part_kind", type(part).__name__)),
                        "content": _to_json_safe(getattr(part, "content", None), max_str=max_str),
                    }
                )

        msg_entry: dict[str, Any] = {"kind": kind, "parts": parts_out}
        if kind == "response":
            model_name = getattr(msg, "model_name", None)
            finish_reason = getattr(msg, "finish_reason", None)
            if model_name:
                msg_entry["model_name"] = str(model_name)
            if finish_reason:
                msg_entry["finish_reason"] = str(finish_reason)
        serialized.append(msg_entry)
    return serialized


_NODE_LOCK_PREFIX = "lumen:lock:node:"
_RUN_LEASE_PREFIX = "lumen:lease:run:"
_RUN_CANCEL_PREFIX = "lumen:cancel:run:"


@dataclass
class EvalRedisSandbox:
    """In-memory per-trial Redis sandbox isolating all locks, leases, streams, KV & presence."""

    published_events: list[dict[str, Any]] = field(default_factory=list)
    user_notifications: list[dict[str, Any]] = field(default_factory=list)
    node_locks: dict[str, str] = field(default_factory=dict)
    run_leases: dict[str, str] = field(default_factory=dict)
    cancelled_runs: set[str] = field(default_factory=set)
    kv: dict[str, Any] = field(default_factory=dict)
    hashes: dict[str, dict[str, str]] = field(default_factory=dict)
    streams: dict[str, list[tuple[str, dict[str, Any]]]] = field(default_factory=dict)
    pubsub_messages: list[tuple[str, Any]] = field(default_factory=list)
    _expirations: dict[str, float] = field(default_factory=dict)
    _stream_seq: int = 0

    def _sync_from_kv_set(self, key: str, value: Any) -> None:
        if key.startswith(_NODE_LOCK_PREFIX):
            self.node_locks[key[len(_NODE_LOCK_PREFIX) :]] = str(value)
        elif key.startswith(_RUN_LEASE_PREFIX):
            self.run_leases[key[len(_RUN_LEASE_PREFIX) :]] = str(value)
        elif key.startswith(_RUN_CANCEL_PREFIX):
            rid = key[len(_RUN_CANCEL_PREFIX) :]
            if str(value) == "1":
                self.cancelled_runs.add(rid)
            else:
                self.cancelled_runs.discard(rid)

    def _sync_from_kv_delete(self, key: str) -> bool:
        if key.startswith(_NODE_LOCK_PREFIX):
            return self.node_locks.pop(key[len(_NODE_LOCK_PREFIX) :], None) is not None
        if key.startswith(_RUN_LEASE_PREFIX):
            return self.run_leases.pop(key[len(_RUN_LEASE_PREFIX) :], None) is not None
        if key.startswith(_RUN_CANCEL_PREFIX):
            rid = key[len(_RUN_CANCEL_PREFIX) :]
            if rid in self.cancelled_runs:
                self.cancelled_runs.discard(rid)
                return True
            return False
        return False

    def _sync_mirror_into_kv(self, key: str) -> None:
        if key.startswith(_NODE_LOCK_PREFIX):
            nid = key[len(_NODE_LOCK_PREFIX) :]
            if nid in self.node_locks:
                self.kv[key] = self.node_locks[nid]
        elif key.startswith(_RUN_LEASE_PREFIX):
            rid = key[len(_RUN_LEASE_PREFIX) :]
            if rid in self.run_leases:
                self.kv[key] = self.run_leases[rid]
        elif key.startswith(_RUN_CANCEL_PREFIX):
            rid = key[len(_RUN_CANCEL_PREFIX) :]
            if rid in self.cancelled_runs:
                self.kv[key] = "1"

    def _purge_if_expired(self, key: str) -> None:
        exp = self._expirations.get(key)
        if exp is not None and time.monotonic() >= exp:
            self._expirations.pop(key, None)
            self.kv.pop(key, None)
            self.hashes.pop(key, None)
            self.streams.pop(key, None)
            self._sync_from_kv_delete(key)

    async def ping(self) -> bool:
        return True

    async def get(self, key: str) -> Any:
        self._purge_if_expired(key)
        self._sync_mirror_into_kv(key)
        return self.kv.get(key)

    async def set(
        self,
        name: str,
        value: Any,
        ex: int | None = None,
        px: int | None = None,
        nx: bool = False,
        xx: bool = False,
    ) -> bool:
        self._purge_if_expired(name)
        self._sync_mirror_into_kv(name)
        present = name in self.kv
        if nx and present:
            return False
        if xx and not present:
            return False
        self.kv[name] = value
        self._sync_from_kv_set(name, value)
        if ex is not None:
            self._expirations[name] = time.monotonic() + max(0.0, float(ex))
        elif px is not None:
            self._expirations[name] = time.monotonic() + max(0.0, float(px) / 1000.0)
        else:
            self._expirations.pop(name, None)
        return True

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            self._expirations.pop(key, None)
            hit = False
            if key in self.kv:
                del self.kv[key]
                hit = True
            if key in self.hashes:
                del self.hashes[key]
                hit = True
            if key in self.streams:
                del self.streams[key]
                hit = True
            if self._sync_from_kv_delete(key):
                hit = True
            if hit:
                removed += 1
        return removed

    async def expire(self, key: str, seconds: int) -> bool:
        self._purge_if_expired(key)
        self._sync_mirror_into_kv(key)
        if key not in self.kv and key not in self.hashes and key not in self.streams:
            return False
        self._expirations[key] = time.monotonic() + max(0.0, float(seconds))
        return True

    async def exists(self, *keys: str) -> int:
        count = 0
        for key in keys:
            self._purge_if_expired(key)
            self._sync_mirror_into_kv(key)
            if key in self.kv or key in self.hashes or key in self.streams:
                count += 1
        return count

    async def publish(self, channel: str, message: Any) -> int:
        self.pubsub_messages.append((channel, message))
        return 1

    async def xadd(
        self,
        name: str,
        fields: dict[str, Any],
        id: str = "*",  # noqa: A002
        maxlen: int | None = None,
        approximate: bool = True,
        **_kwargs: Any,
    ) -> str:
        del approximate
        self._purge_if_expired(name)
        self._stream_seq += 1
        entry_id = f"{int(time.time() * 1000)}-{self._stream_seq}" if id == "*" else str(id)
        bucket = self.streams.setdefault(name, [])
        bucket.append((entry_id, dict(fields)))
        if maxlen is not None and maxlen > 0 and len(bucket) > maxlen:
            del bucket[:-maxlen]
        return entry_id

    async def xrevrange(
        self,
        name: str,
        max: str = "+",  # noqa: A002
        min: str = "-",  # noqa: A002
        count: int | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        _ = (max, min)
        self._purge_if_expired(name)
        entries = list(reversed(self.streams.get(name) or []))
        if count is not None:
            limit = int(count)
            return entries[: limit if limit > 0 else 0]
        return entries

    async def xread(
        self,
        streams: dict[str, str],
        count: int | None = None,
        block: int | None = None,
    ) -> list[tuple[str, list[tuple[str, dict[str, Any]]]]]:
        out: list[tuple[str, list[tuple[str, dict[str, Any]]]]] = []
        for s_name, cursor in streams.items():
            self._purge_if_expired(s_name)
            entries = list(self.streams.get(s_name) or [])
            if not entries or cursor == "$":
                continue
            if cursor == "0-0":
                matched = entries
            else:
                matched = []
                seen = False
                for eid, fields in entries:
                    if seen:
                        matched.append((eid, fields))
                    elif eid == cursor:
                        seen = True
            if count is not None:
                matched = matched[: max(0, int(count))]
            if matched:
                out.append((s_name, matched))
        if not out and block and block > 0:
            await asyncio.sleep(min(0.05, block / 1000.0))
        return out

    async def hset(
        self,
        name: str,
        key: str | None = None,
        value: Any = None,
        mapping: dict[str, Any] | None = None,
    ) -> int:
        self._purge_if_expired(name)
        bucket = self.hashes.setdefault(name, {})
        added = 0
        if key is not None:
            if str(key) not in bucket:
                added += 1
            bucket[str(key)] = str(value)
        if mapping:
            for mk, mv in mapping.items():
                mks = str(mk)
                if mks not in bucket:
                    added += 1
                bucket[mks] = str(mv)
        return added

    async def hget(self, name: str, key: str) -> str | None:
        self._purge_if_expired(name)
        return (self.hashes.get(name) or {}).get(str(key))

    async def hdel(self, name: str, *keys: str) -> int:
        self._purge_if_expired(name)
        bucket = self.hashes.get(name)
        if not bucket:
            return 0
        removed = 0
        for key in keys:
            if str(key) in bucket:
                del bucket[str(key)]
                removed += 1
        return removed

    async def hgetall(self, name: str) -> dict[str, str]:
        self._purge_if_expired(name)
        return dict(self.hashes.get(name) or {})

    async def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> Any:
        """Minimal Lua lock-renew / lock-release compatibility for direct `get_redis().eval(...)` callers."""
        keys = keys_and_args[:numkeys]
        args = keys_and_args[numkeys:]
        if not keys or not args:
            return 0
        key = str(keys[0])
        owner = str(args[0])
        self._purge_if_expired(key)
        self._sync_mirror_into_kv(key)
        if not (key in self.kv and str(self.kv[key]) == owner):
            return 0
        lowered = script.lower()
        if '"del"' in lowered or "'del'" in lowered:
            await self.delete(key)
            return 1
        if '"expire"' in lowered or "'expire'" in lowered:
            ttl = int(args[1]) if len(args) > 1 else 60
            return 1 if await self.expire(key, ttl) else 0
        return 0

    async def close(self) -> None:
        return None

    async def aclose(self) -> None:
        return None


@dataclass(frozen=True)
class FakeArqJob:
    job_id: str


@dataclass
class FakeArqPool:
    """In-memory ARQ stub capturing enqueued jobs without opening any Redis connection."""

    enqueued_jobs: list[dict[str, Any]] = field(default_factory=list)

    async def enqueue_job(self, function: str, *args: Any, **kwargs: Any) -> FakeArqJob:
        raw_jid = kwargs.get("_job_id")
        job_id = (
            str(raw_jid).strip()
            if raw_jid
            else f"eval_job_{len(self.enqueued_jobs) + 1}_{uuid.uuid4().hex[:8]}"
        )
        self.enqueued_jobs.append(
            {
                "function": str(function),
                "args": list(args),
                "kwargs": dict(kwargs),
                "job_id": job_id,
            }
        )
        return FakeArqJob(job_id=job_id)

    async def close(self) -> None:
        return None

    async def aclose(self) -> None:
        return None


@dataclass
class EvalTraceCollector:
    """Per-trial trajectory recorder capturing full unpruned messages, raw/final replies & telemetry."""

    turns: list[dict[str, Any]] = field(default_factory=list)

    def record_turn(
        self,
        *,
        resume_reason: str | None = None,
        turn_intent: dict[str, Any] | None = None,
        routed_model: str | None = None,
        routed_effort: str | None = None,
        disable_tools: bool = False,
        messages: list[Any] | None = None,
        raw_reply: str = "",
        final_reply: str = "",
        steps: list[dict[str, Any]] | None = None,
        pending_confirmations: list[dict[str, Any]] | None = None,
        client_actions: list[dict[str, Any]] | None = None,
        ttft_ms: int | None = None,
        latency_ms: int | None = None,
        input_tokens: int = 0,
        cache_read_tokens: int = 0,
        output_tokens: int = 0,
        reasoning_tokens: int = 0,
        cost_cny: float = 0.0,
        final_run_status: str = "",
        error_code: str | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "resume_reason": resume_reason,
            "turn_intent": _to_json_safe(turn_intent) if turn_intent is not None else None,
            "routed_model": routed_model,
            "routed_effort": routed_effort,
            "disable_tools": bool(disable_tools),
            "messages": serialize_pydantic_ai_messages(list(messages or [])),
            "raw_reply": _truncate_trace_str(str(raw_reply or "")),
            "final_reply": _truncate_trace_str(str(final_reply or "")),
            "steps": _to_json_safe(list(steps or [])),
            "pending_confirmations": _to_json_safe(list(pending_confirmations or [])),
            "client_actions": _to_json_safe(list(client_actions or [])),
            "ttft_ms": int(ttft_ms) if ttft_ms is not None else None,
            "latency_ms": int(latency_ms) if latency_ms is not None else None,
            "input_tokens": int(input_tokens or 0),
            "cache_read_tokens": int(cache_read_tokens or 0),
            "output_tokens": int(output_tokens or 0),
            "reasoning_tokens": int(reasoning_tokens or 0),
            "cost_cny": round(float(cost_cny or 0.0), 6),
            "final_run_status": str(final_run_status or ""),
            "error_code": str(error_code) if error_code else None,
        }
        self.turns.append(entry)
        return entry


# --- Per-trial ContextVar isolation choke points (all default None / False for zero prod overhead) ---
eval_session_factory_override: ContextVar[Any | None] = ContextVar(
    "lumen_eval_session_factory_override", default=None
)
eval_redis_sandbox: ContextVar[EvalRedisSandbox | None] = ContextVar(
    "lumen_eval_redis_sandbox", default=None
)
eval_arq_sandbox: ContextVar[FakeArqPool | None] = ContextVar(
    "lumen_eval_arq_sandbox", default=None
)
eval_audit_session_factory_override: ContextVar[Any | None] = ContextVar(
    "lumen_eval_audit_session_factory_override", default=None
)
eval_storage_override: ContextVar[Any | None] = ContextVar(
    "lumen_eval_storage_override", default=None
)
eval_search_stub: ContextVar[Any | None] = ContextVar(
    "lumen_eval_search_stub", default=None
)
eval_mcp_stub: ContextVar[Any | None] = ContextVar(
    "lumen_eval_mcp_stub", default=None
)
eval_suppress_bg_precompact: ContextVar[bool] = ContextVar(
    "lumen_eval_suppress_bg_precompact", default=False
)
eval_suppress_spec_version_id: ContextVar[bool] = ContextVar(
    "lumen_eval_suppress_spec_version_id", default=False
)
eval_trace_collector: ContextVar[EvalTraceCollector | None] = ContextVar(
    "lumen_eval_trace_collector", default=None
)
eval_pending_audit_tasks: ContextVar[set[asyncio.Task[Any]] | None] = ContextVar(
    "lumen_eval_pending_audit_tasks", default=None
)

# --- Process-cached active AgentSpecVersion ID holder ---
_cached_spec_version_id: str | None = None


def set_cached_spec_version_id(version_id: str | None) -> None:
    """Cache the current process's active `agent_spec_versions.id` (set at API & Worker startup)."""
    global _cached_spec_version_id
    clean = str(version_id).strip() if version_id else ""
    _cached_spec_version_id = clean or None


def get_raw_cached_spec_version_id() -> str | None:
    """Return the process-cached `agent_spec_versions.id` ignoring sandbox suppression."""
    return _cached_spec_version_id


def get_active_spec_version_id() -> str | None:
    """Return active `agent_spec_versions.id`, or `None` inside isolated eval sandboxes."""
    if eval_suppress_spec_version_id.get():
        return None
    return _cached_spec_version_id


get_cached_spec_version_id = get_active_spec_version_id
