"""Fail-safe UsageAuditRecorder service for full-lifecycle model invocation auditing.

Design guarantees:
- Independent short-lived DB transactions: an audit write failure NEVER breaks user generation.
- Two-phase persistence for async media tasks (`begin_audit` -> `attach_vendor_ids` -> `finish`):
  third-party task IDs survive crashes, cancellations, and restarts.
- Automatic payload sanitization: strips inline Base64 blobs, redacts secrets, caps JSON sizes.
- Exact post-completion cost settlement via `app.core.pricing.calculate_actual_cost_cny`.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import sys
import time
import weakref
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import database as db_mod
from app.core.client_ip import get_current_client_ip
from app.core.pricing import PRICING_VERSION, calculate_actual_cost_cny
from app.models.audit import UsageAuditLog
from app.models.canvas import Canvas, CanvasNode
from app.models.folder import CanvasFolder
from app.models.team import Team
from app.models.user import User

logger = logging.getLogger(__name__)

_SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|private[_-]?key|access[_-]?key"
    r"|(?:session|signing|encryption|master)[_-]?key"
    r"|secret|password|passwd|passphrase"
    r"|authorization|cookie|credential|jwt"
    r"|(?:access|auth|refresh|session|csrf|oauth|bearer|api)[_-]?tokens?(?![a-z0-9])"
    r"|(?<![a-z0-9])(?:id|x)[_-]?tokens?(?![a-z0-9])"
    r"|(?<!first_)(?<!first-)(?<!max_)(?<!max-)(?<!max)token"
    r"(?![a-z]|[_-]?(?:count|usage|limit|budget|ms|rate|price|details?)(?![a-z0-9])))",
    re.IGNORECASE,
)
_INLINE_DATA_URI_RE = re.compile(
    r"data:([a-z0-9.+-]+/[a-z0-9.+-]+)(?:;[a-z0-9._+-]+=[a-z0-9._+-]+)*;base64,[A-Za-z0-9+/=\s]{64,}",
    re.IGNORECASE,
)
_BEARER_TOKEN_RE = re.compile(r"\b(Bearer(?:\s+|;))([A-Za-z0-9._~+/=-]{8,})", re.IGNORECASE)
_BASIC_AUTH_RE = re.compile(r"(Basic\s+)[A-Za-z0-9+/=]{8,}", re.IGNORECASE)
_RAW_SK_KEY_RE = re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{16,}")
_X_API_KEY_HDR_RE = re.compile(r"(X-Api-Key\s*:\s*)\S+", re.IGNORECASE)
_URL_USERINFO_RE = re.compile(r"(://)[^/\s@:]*:[^/\s@]+@")
_SECRET_QS_RE = re.compile(
    r"([?&](?:"
    r"x-(?:tos|amz|oss|goog)-(?:signature|security-token|credential|date|algorithm|signedheaders)"
    r"|ossaccesskeyid|x-api-key|api[_-]?key|apikey|access[_-]?token|token"
    r"|sig|signature|key|secret|password|auth"
    r")=)[^&\s\"'<>]+",
    re.IGNORECASE,
)

_DEFAULT_MAX_AUDIT_NODES = 500
_DEFAULT_MAX_AUDIT_BYTES = 64 * 1024
_MAX_COST_CNY = 999999.999999
_AUDIT_COMMIT_TIMEOUT_SEC = 5.0
_PENDING_AUDIT_TASKS: set[asyncio.Task[Any]] = set()


@dataclass(frozen=True)
class AuditScopeContext:
    user_id: str | None = None
    canvas_id: str | None = None
    node_id: str | None = None
    thread_id: str | None = None
    run_id: str | None = None
    task_item_id: str | None = None
    client_ip: str | None = None
    user_provider_credentials: dict[str, Any] | None = None
    preloaded_user: Any = None
    preloaded_canvas: Any = None
    preloaded_folder: Any = None
    preloaded_team: Any = None
    preloaded_node: Any = None


current_audit_context_var: ContextVar[AuditScopeContext | None] = ContextVar(
    "lumen_current_audit_context", default=None
)
current_audit_handle_var: ContextVar[AuditHandle | None] = ContextVar("lumen_current_audit_handle", default=None)

_custom_session_factory: async_sessionmaker[AsyncSession] | None = None
_VERIFIED_SPEC_VERSION_CACHE: set[tuple[int, str]] = set()
_SPEC_CACHE_FINALIZED_BINDS: set[int] = set()
_MAX_VERIFIED_SPEC_VERSION_CACHE = 256


def _evict_bind_from_spec_cache(bind_id: int) -> None:
    _SPEC_CACHE_FINALIZED_BINDS.discard(bind_id)
    stale = [k for k in _VERIFIED_SPEC_VERSION_CACHE if k[0] == bind_id]
    for k in stale:
        _VERIFIED_SPEC_VERSION_CACHE.discard(k)


def clear_spec_version_existence_cache() -> None:
    """Clear cached verified `(bind_id, agent_spec_version_id)` pairs."""
    _VERIFIED_SPEC_VERSION_CACHE.clear()


def set_audit_session_factory(factory: async_sessionmaker[AsyncSession] | None) -> None:
    """Override session factory (primarily for isolated SQLite unit tests)."""
    global _custom_session_factory
    _custom_session_factory = factory
    clear_spec_version_existence_cache()


def _get_active_spec_version_id() -> str | None:
    sb_mod = sys.modules.get("app.evals.sandbox_context")
    if sb_mod is not None:
        return sb_mod.get_active_spec_version_id()
    return None


async def _resolve_valid_spec_version_id(db: AsyncSession, spec_ver_id: str | None) -> str | None:
    if not spec_ver_id or getattr(UsageAuditLog, "agent_spec_version_id", None) is None:
        return None
    clean_id = str(spec_ver_id)
    bind: Any = None
    bind_id: int | None = None
    try:
        bind = db.get_bind()
        if bind is not None:
            bind_id = id(bind)
    except Exception:
        bind = None
        bind_id = None
    if bind_id is not None and (bind_id, clean_id) in _VERIFIED_SPEC_VERSION_CACHE:
        return clean_id
    from app.models.evals import AgentSpecVersion

    exists = await db.scalar(select(AgentSpecVersion.id).where(AgentSpecVersion.id == clean_id))
    if not exists:
        return None
    resolved = str(exists)
    if bind_id is not None:
        if len(_VERIFIED_SPEC_VERSION_CACHE) >= _MAX_VERIFIED_SPEC_VERSION_CACHE:
            _VERIFIED_SPEC_VERSION_CACHE.clear()
        _VERIFIED_SPEC_VERSION_CACHE.add((bind_id, resolved))
        if bind_id not in _SPEC_CACHE_FINALIZED_BINDS:
            _SPEC_CACHE_FINALIZED_BINDS.add(bind_id)
            with suppress(TypeError):
                weakref.finalize(bind, _evict_bind_from_spec_cache, bind_id)
    return resolved


def _get_session_factory() -> async_sessionmaker[AsyncSession]:
    sb_mod = sys.modules.get("app.evals.sandbox_context")
    if sb_mod is not None:
        eval_override = sb_mod.eval_audit_session_factory_override.get()
        if eval_override is not None:
            return eval_override
    return _custom_session_factory or db_mod.get_session_factory()


async def _after_audit_commit(run_id: str | None) -> None:
    """Never roll back the audit (or fail user work) due to a late run update."""
    if not run_id:
        return
    from app.services.run_costs import reconcile_finished_run

    try:
        await asyncio.wait_for(
            reconcile_finished_run(_get_session_factory(), run_id), timeout=_AUDIT_COMMIT_TIMEOUT_SEC
        )
    except Exception as exc:
        logger.warning("Late cost reconciliation failed for %s: %s", run_id, exc)


def _track_pending_audit_task(task: asyncio.Task[Any]) -> None:
    _PENDING_AUDIT_TASKS.add(task)
    task.add_done_callback(_PENDING_AUDIT_TASKS.discard)
    sb_mod = sys.modules.get("app.evals.sandbox_context")
    eval_tasks = sb_mod.eval_pending_audit_tasks.get() if sb_mod is not None else None
    if eval_tasks is not None:
        eval_tasks.add(task)
        task.add_done_callback(eval_tasks.discard)


async def drain_pending_audit_tasks(timeout_sec: float = 5.0) -> None:
    """Await or cancel in-flight background audit tasks cleanly on API/worker shutdown."""
    cur_loop = asyncio.get_running_loop()
    pending: list[asyncio.Task[Any]] = []
    for t in list(_PENDING_AUDIT_TASKS):
        if t.done():
            _PENDING_AUDIT_TASKS.discard(t)
            continue
        try:
            if t.get_loop() is not cur_loop:
                continue
        except Exception:
            continue
        pending.append(t)
    if not pending:
        return
    _, still_pending = await asyncio.wait(pending, timeout=max(0.05, float(timeout_sec)))
    if still_pending:
        for t in still_pending:
            t.cancel()
        await asyncio.gather(*still_pending, return_exceptions=True)


async def drain_eval_pending_audit_tasks(
    tasks: set[asyncio.Task[Any]],
    timeout: float = 3.0,
) -> None:
    """Await or cancel trial-scoped background audit tasks cleanly before disposing a trial DB engine."""
    if not tasks:
        return
    pending = [t for t in list(tasks) if not t.done()]
    if not pending:
        tasks.clear()
        return
    _, still_pending = await asyncio.wait(pending, timeout=max(0.05, float(timeout)))
    if still_pending:
        for t in still_pending:
            t.cancel()
        await asyncio.gather(*still_pending, return_exceptions=True)
    tasks.clear()


_USER_SNAPSHOT_ATTRS: tuple[str, ...] = ("id", "username", "nickname", "provider_credentials")
_CANVAS_SNAPSHOT_ATTRS: tuple[str, ...] = (
    "id",
    "title",
    "space_type",
    "team_id",
    "folder_id",
    "user_id",
)
_TEAM_SNAPSHOT_ATTRS: tuple[str, ...] = ("id", "name")
_FOLDER_SNAPSHOT_ATTRS: tuple[str, ...] = ("id", "name")
_NODE_SNAPSHOT_ATTRS: tuple[str, ...] = ("id", "title")


def _snapshot_entity(obj: Any, required_attrs: tuple[str, ...]) -> dict[str, Any] | None:
    """Fail-safely extract a plain primitive snapshot dict without triggering ORM lazy loads."""
    if obj is None:
        return None
    try:
        if isinstance(obj, dict):
            if not obj.get("id"):
                return None
            snap: dict[str, Any] = {}
            for attr in required_attrs:
                val = obj.get(attr)
                if attr == "provider_credentials" and isinstance(val, dict):
                    val = dict(val)
                snap[attr] = val
            return snap

        insp = sa_inspect(obj, raiseerr=False)
        if insp is not None:
            state_dict = getattr(insp, "dict", None)
            if not isinstance(state_dict, dict):
                return None
            expired = getattr(insp, "expired_attributes", None)
            if expired and any(attr in expired for attr in required_attrs):
                return None
            if not all(attr in state_dict for attr in required_attrs):
                return None
            if not state_dict.get("id"):
                return None
            snap = {}
            for attr in required_attrs:
                val = state_dict.get(attr)
                if attr == "provider_credentials" and isinstance(val, dict):
                    val = dict(val)
                snap[attr] = val
            return snap

        if not getattr(obj, "id", None):
            return None
        snap = {}
        for attr in required_attrs:
            val = getattr(obj, attr, None)
            if attr == "provider_credentials" and isinstance(val, dict):
                val = dict(val)
            snap[attr] = val
        return snap
    except Exception:
        return None


def _resolve_preloaded_entity(
    explicit: Any,
    ctx_val: Any,
    required_attrs: tuple[str, ...],
) -> dict[str, Any] | None:
    snap = _snapshot_entity(explicit, required_attrs)
    if snap is not None:
        return snap
    return _snapshot_entity(ctx_val, required_attrs)


@contextmanager
def audit_scope(
    *,
    user_id: str | None = None,
    canvas_id: str | None = None,
    node_id: str | None = None,
    thread_id: str | None = None,
    run_id: str | None = None,
    task_item_id: str | None = None,
    client_ip: str | None = None,
    user_provider_credentials: dict[str, Any] | None = None,
    preloaded_user: Any = None,
    preloaded_canvas: Any = None,
    preloaded_folder: Any = None,
    preloaded_team: Any = None,
    preloaded_node: Any = None,
):
    prev = current_audit_context_var.get() or AuditScopeContext()
    snap_user = _snapshot_entity(preloaded_user, _USER_SNAPSHOT_ATTRS)
    snap_canvas = _snapshot_entity(preloaded_canvas, _CANVAS_SNAPSHOT_ATTRS)
    snap_folder = _snapshot_entity(preloaded_folder, _FOLDER_SNAPSHOT_ATTRS)
    snap_team = _snapshot_entity(preloaded_team, _TEAM_SNAPSHOT_ATTRS)
    snap_node = _snapshot_entity(preloaded_node, _NODE_SNAPSHOT_ATTRS)
    merged = replace(
        prev,
        user_id=user_id if user_id is not None else prev.user_id,
        canvas_id=canvas_id if canvas_id is not None else prev.canvas_id,
        node_id=node_id if node_id is not None else prev.node_id,
        thread_id=thread_id if thread_id is not None else prev.thread_id,
        run_id=run_id if run_id is not None else prev.run_id,
        task_item_id=task_item_id if task_item_id is not None else prev.task_item_id,
        client_ip=client_ip if client_ip is not None else (prev.client_ip or get_current_client_ip()),
        user_provider_credentials=(
            user_provider_credentials if user_provider_credentials is not None else prev.user_provider_credentials
        ),
        preloaded_user=snap_user if snap_user is not None else prev.preloaded_user,
        preloaded_canvas=snap_canvas if snap_canvas is not None else prev.preloaded_canvas,
        preloaded_folder=snap_folder if snap_folder is not None else prev.preloaded_folder,
        preloaded_team=snap_team if snap_team is not None else prev.preloaded_team,
        preloaded_node=snap_node if snap_node is not None else prev.preloaded_node,
    )
    tok = current_audit_context_var.set(merged)
    try:
        yield merged
    finally:
        current_audit_context_var.reset(tok)


def resolve_key_source(
    provider: str,
    *,
    category: str = "",
    model_id: str = "",
    user_credentials: dict[str, Any] | None = None,
) -> str:
    """Return `'byok'` when the user supplied their own credential for this provider, else `'platform'`."""
    if not isinstance(user_credentials, dict) or not user_credentials:
        return "platform"
    prov = (provider or "").strip().lower()
    cat = (category or "").strip().lower()
    if prov == "deepseek":
        return "byok" if user_credentials.get("deepseek_api_key") else "platform"
    if prov == "volcengine":
        if cat == "asr":
            if user_credentials.get("volcengine_speech_api_key") or user_credentials.get(
                "volcengine_speech_access_token"
            ):
                return "byok"
            return "platform"
        if cat in ("audio", "voice_enroll"):
            from app.providers.volcengine.audio import is_seed_audio_1_5_model

            if is_seed_audio_1_5_model(model_id):
                return "byok" if user_credentials.get("volcengine_ark_api_key") else "platform"
            if user_credentials.get("volcengine_speech_api_key") or user_credentials.get(
                "volcengine_speech_access_token"
            ):
                return "byok"
            return "platform"
        return "byok" if user_credentials.get("volcengine_ark_api_key") else "platform"
    if prov in ("dashscope", "bailian"):
        return "byok" if user_credentials.get("dashscope_api_key") else "platform"
    if prov == "minimax":
        return "byok" if user_credentials.get("minimax_api_key") else "platform"
    if prov == "kling":
        has_user_kling = bool(
            user_credentials.get("kling_api_key")
            or (user_credentials.get("kling_access_key") and user_credentials.get("kling_secret_key"))
        )
        return "byok" if has_user_kling else "platform"
    if prov == "openai":
        return "byok" if user_credentials.get("openai_api_key") else "platform"
    return "platform"


def _scrub_sensitive_text(text: str) -> str:
    s = _INLINE_DATA_URI_RE.sub(lambda m: f"[inline_media:{m.group(1)}]", text)
    s = _BEARER_TOKEN_RE.sub(r"\1***REDACTED***", s)
    s = _BASIC_AUTH_RE.sub(r"\1***REDACTED***", s)
    s = _X_API_KEY_HDR_RE.sub(r"\1***REDACTED***", s)
    s = _RAW_SK_KEY_RE.sub("***REDACTED***", s)
    s = _URL_USERINFO_RE.sub(r"\1***REDACTED***@", s)
    s = _SECRET_QS_RE.sub(r"\1***REDACTED***", s)
    return s


def _truncate_text(text: str | None, limit: int = 500) -> str | None:
    if text is None:
        return None
    raw = str(text).strip()
    if not raw:
        return None
    if len(raw) > max(limit * 8, 65536):
        raw = raw[: max(limit * 8, 65536)]
    clean = _scrub_sensitive_text(raw)
    if not clean:
        return None
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 1)] + "…"


def _fast_data_uri_placeholder(val: str) -> str | None:
    if len(val) < 13 or val[:5].lower() != "data:":
        return None
    head = val[:160]
    b64_idx = head.lower().find(";base64,")
    if b64_idx == -1:
        return None
    mime = head[5:b64_idx].split(";", 1)[0].strip() or "application/octet-stream"
    b64_len = max(0, len(val) - (b64_idx + 8))
    approx_kb = max(1, int(b64_len * 3 / 4 / 1024))
    return f"[inline_media:{mime},~{approx_kb}KB]"


def _sanitize_str_with_budget(val: str, *, max_str: int, budget: list[int]) -> str:
    placeholder = _fast_data_uri_placeholder(val)
    if placeholder is not None:
        budget[1] = max(0, budget[1] - (len(placeholder) + 2))
        return placeholder

    raw = val[: max(max_str * 8, 65536)] if len(val) > max(max_str * 8, 65536) else val
    scrubbed = _scrub_sensitive_text(raw)
    if len(scrubbed) > max_str:
        scrubbed = scrubbed[: max(1, max_str - 1)] + "…"
    est_bytes = len(scrubbed.encode("utf-8", errors="ignore")) + 4
    if est_bytes > budget[1]:
        if budget[1] < 24:
            budget[1] = 0
            return "[truncated]"
        trimmed_b = scrubbed.encode("utf-8", errors="ignore")[: max(1, budget[1] - 8)]
        scrubbed = trimmed_b.decode("utf-8", errors="ignore") + "…"
        budget[1] = 0
        return scrubbed
    budget[1] -= est_bytes
    return scrubbed


def _sanitize_audit_inner(
    val: Any,
    *,
    max_str: int,
    max_depth: int,
    budget: list[int],
) -> Any:
    if budget[0] <= 0 or budget[1] <= 0:
        return "[truncated]"
    budget[0] -= 1

    if val is None or isinstance(val, (bool, int)):
        budget[1] = max(0, budget[1] - 8)
        return val
    if isinstance(val, float):
        budget[1] = max(0, budget[1] - 12)
        return val if math.isfinite(val) else None
    if isinstance(val, Decimal):
        budget[1] = max(0, budget[1] - 12)
        fv = float(val)
        return fv if math.isfinite(fv) else None
    if isinstance(val, bytes):
        res = f"[binary:{len(val)}B]"
        budget[1] = max(0, budget[1] - (len(res) + 2))
        return res
    if isinstance(val, str):
        return _sanitize_str_with_budget(val, max_str=max_str, budget=budget)
    if max_depth <= 0:
        # Never stringify nested dicts/lists raw at depth cap (could leak secret keys or base64)
        budget[1] = max(0, budget[1] - 14)
        return "[truncated]"
    if isinstance(val, (list, tuple, set)):
        items = list(val)
        out: list[Any] = []
        capped = items[:30]
        truncated_by_budget = False
        for idx, x in enumerate(capped):
            if budget[0] <= 0 or budget[1] <= 0:
                out.append(f"...(+{len(items) - idx} truncated)")
                truncated_by_budget = True
                break
            out.append(_sanitize_audit_inner(x, max_str=max_str, max_depth=max_depth - 1, budget=budget))
        if not truncated_by_budget and len(items) > 30:
            out.append(f"...(+{len(items) - 30} items)")
        return out
    if isinstance(val, dict):
        cleaned: dict[str, Any] = {}
        total_keys = len(val)
        for idx, (k, v) in enumerate(val.items()):
            if idx >= 60:
                cleaned["_truncated_keys"] = total_keys - 60
                break
            if budget[0] <= 0 or budget[1] <= 0:
                cleaned["_truncated_keys"] = total_keys - idx
                break
            ks = str(k)
            budget[1] = max(0, budget[1] - (len(ks.encode("utf-8", errors="ignore")) + 6))
            if _SECRET_KEY_RE.search(ks):
                cleaned[ks] = "***REDACTED***"
                budget[1] = max(0, budget[1] - 16)
            else:
                cleaned[ks] = _sanitize_audit_inner(v, max_str=max_str, max_depth=max_depth - 1, budget=budget)
        return cleaned
    return _sanitize_str_with_budget(str(val), max_str=max_str, budget=budget)


def sanitize_audit_value(
    val: Any,
    *,
    max_str: int = 2000,
    max_depth: int = 5,
    max_nodes: int = _DEFAULT_MAX_AUDIT_NODES,
    max_bytes: int = _DEFAULT_MAX_AUDIT_BYTES,
) -> Any:
    """Strip inline base64 blobs, redact secrets, and bound JSON node count & serialized size."""
    budget = [max(1, int(max_nodes)), max(64, int(max_bytes))]
    return _sanitize_audit_inner(val, max_str=max_str, max_depth=max_depth, budget=budget)


def _safe_cost_decimal(raw_cost: Any) -> Decimal:
    try:
        val = float(raw_cost)
        if not math.isfinite(val):
            val = 0.0
    except (TypeError, ValueError, OverflowError):
        val = 0.0
    clamped = max(0.0, min(val, _MAX_COST_CNY))
    return Decimal(f"{clamped:.6f}")


def _normalize_utc(dt: datetime | None, fallback: datetime) -> datetime:
    if dt is None:
        return fallback
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _split_model_spec(provider: str | None, model_id: str | None) -> tuple[str, str]:
    raw_p = (provider or "").strip().lower()
    raw_m = (model_id or "").strip()
    if ":" in raw_m:
        p2, m2 = raw_m.split(":", 1)
        if not raw_p:
            raw_p = p2.strip().lower()
        raw_m = m2.strip()
    if raw_p == "bailian":
        raw_p = "dashscope"
    elif raw_p in ("ark", "doubao"):
        raw_p = "volcengine"
    if not raw_p:
        low_m = raw_m.lower()
        if "deepseek" in low_m:
            raw_p = "deepseek"
        elif low_m.startswith("kling") or "kling-" in low_m:
            raw_p = "kling"
        elif low_m.startswith(("minimax", "hailuo", "speech-2", "speech-0", "music-")) or any(
            k in low_m for k in ("minimax", "hailuo")
        ):
            raw_p = "minimax"
        elif low_m.startswith(("happywan", "happy-wan", "wan", "wanx", "qwen", "cosyvoice", "z-image")) or any(
            k in low_m
            for k in (
                "happywan",
                "happy-wan",
                "qwen3-tts",
                "qwen-tts",
                "cosyvoice",
                "voice-enrollment",
            )
        ):
            raw_p = "dashscope"
        elif any(k in low_m for k in ("doubao", "seedream", "seedance", "seed-audio", "seed-icl", "icl-2", "ep-")):
            raw_p = "volcengine"
        else:
            raw_p = "unknown"
    return raw_p[:32], (raw_m or "unknown")[:128]


def _clean_id_str(raw: Any, *, limit: int = 128) -> str | None:
    if isinstance(raw, (str, int)) and not isinstance(raw, bool):
        clean = str(raw).strip()
        if clean:
            return clean[:limit]
    return None


def _extract_error_meta(
    error: BaseException | str | None,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Walk `error` and its `__cause__` chain to extract `(code, message, vendor_task_id, vendor_request_id)`."""
    if error is None:
        return None, None, None, None
    if isinstance(error, str):
        return None, _truncate_text(error, 2000), None, None

    found_code: str | None = None
    found_v_task: str | None = None
    found_v_req: str | None = None

    seen: set[int] = set()
    cur: BaseException | None = error
    depth = 0
    while cur is not None and id(cur) not in seen and depth < 8:
        seen.add(id(cur))
        depth += 1

        if found_v_task is None:
            found_v_task = _clean_id_str(getattr(cur, "vendor_task_id", None))

        if found_v_req is None:
            for attr in ("vendor_request_id", "request_id", "_request_id", "log_id"):
                cand = _clean_id_str(getattr(cur, attr, None))
                if cand:
                    found_v_req = cand
                    break

        resp = getattr(cur, "response", None)
        if found_v_req is None and resp is not None:
            headers = getattr(resp, "headers", None)
            if headers is not None and hasattr(headers, "get"):
                for hdr in ("x-request-id", "X-Request-Id", "x-tt-logid", "X-Tt-Logid"):
                    cand = _clean_id_str(headers.get(hdr))
                    if cand:
                        found_v_req = cand
                        break

        if found_code is None:
            for attr in ("code", "error_code", "status_code"):
                cand_c = _clean_id_str(getattr(cur, attr, None), limit=64)
                if cand_c:
                    found_code = cand_c
                    break
            if found_code is None and resp is not None:
                found_code = _clean_id_str(getattr(resp, "status_code", None), limit=64)

        next_cause = getattr(cur, "__cause__", None)
        cur = next_cause if isinstance(next_cause, BaseException) else None

    code_str = found_code or type(error).__name__[:64]
    msg = _truncate_text(str(error), 2000)
    return code_str, msg, found_v_task, found_v_req


def _extract_error_code_and_message(error: BaseException | str | None) -> tuple[str | None, str | None]:
    code_str, msg, _, _ = _extract_error_meta(error)
    return code_str, msg


def _extract_preloaded_snapshots(
    *,
    user_id: str | None,
    canvas_id: str | None,
    node_id: str | None,
    preloaded_user: Any = None,
    preloaded_canvas: Any = None,
    preloaded_folder: Any = None,
    preloaded_team: Any = None,
    preloaded_node: Any = None,
) -> dict[str, Any]:
    """Extract primitive snapshot fields from caller ORM objects or dicts before opening audit session."""
    out: dict[str, Any] = {}
    u_snap = _snapshot_entity(preloaded_user, _USER_SNAPSHOT_ATTRS)
    if u_snap is not None:
        pu_id = u_snap.get("id")
        if not user_id or pu_id == user_id:
            uname = u_snap.get("username") or u_snap.get("nickname") or ""
            creds = u_snap.get("provider_credentials")
            out["user_loaded"] = True
            out["username_snapshot"] = str(uname)[:100] or None
            out["user_creds"] = dict(creds) if isinstance(creds, dict) else None
    c_snap = _snapshot_entity(preloaded_canvas, _CANVAS_SNAPSHOT_ATTRS)
    if c_snap is not None:
        pc_id = c_snap.get("id")
        if not canvas_id or pc_id == canvas_id:
            out["canvas_loaded"] = True
            out["canvas_title_snapshot"] = str(c_snap.get("title") or "")[:200] or None
            out["space_type"] = c_snap.get("space_type") or "personal"
            out["team_id"] = c_snap.get("team_id")
            out["folder_id"] = c_snap.get("folder_id")
            out["canvas_user_id"] = c_snap.get("user_id")
    t_snap = _snapshot_entity(preloaded_team, _TEAM_SNAPSHOT_ATTRS)
    if t_snap is not None:
        pt_id = t_snap.get("id")
        target_tid = out.get("team_id")
        if pt_id and (target_tid is None or pt_id == target_tid):
            out["team_loaded_id"] = pt_id
            out["team_name_snapshot"] = str(t_snap.get("name") or "")[:200] or None
    f_snap = _snapshot_entity(preloaded_folder, _FOLDER_SNAPSHOT_ATTRS)
    if f_snap is not None:
        pf_id = f_snap.get("id")
        target_fid = out.get("folder_id")
        if pf_id and (target_fid is None or pf_id == target_fid):
            out["folder_loaded_id"] = pf_id
            out["folder_name_snapshot"] = str(f_snap.get("name") or "")[:200] or None
    n_snap = _snapshot_entity(preloaded_node, _NODE_SNAPSHOT_ATTRS)
    if n_snap is not None:
        pn_id = n_snap.get("id")
        if not node_id or pn_id == node_id:
            out["node_loaded"] = True
            out["node_title_snapshot"] = str(n_snap.get("title") or "")[:200] or None
    return out


async def _load_snapshots(
    db: AsyncSession,
    *,
    user_id: str | None,
    canvas_id: str | None,
    node_id: str | None,
    preloaded: dict[str, Any] | None = None,
) -> dict[str, Any]:
    pre = preloaded or {}
    snap: dict[str, Any] = {
        "username_snapshot": None,
        "space_type": "personal",
        "team_id": None,
        "team_name_snapshot": None,
        "folder_id": None,
        "folder_name_snapshot": None,
        "canvas_title_snapshot": None,
        "node_title_snapshot": None,
        "user_creds": None,
    }
    if user_id:
        if pre.get("user_loaded"):
            snap["username_snapshot"] = pre.get("username_snapshot")
            snap["user_creds"] = pre.get("user_creds")
        else:
            user = await db.get(User, user_id)
            if user is not None:
                snap["username_snapshot"] = (user.username or user.nickname or "")[:100] or None
                snap["user_creds"] = user.provider_credentials if isinstance(user.provider_credentials, dict) else None
    if canvas_id:
        c_team_id: str | None = None
        c_folder_id: str | None = None
        c_user_id: str | None = None
        if pre.get("canvas_loaded"):
            snap["canvas_title_snapshot"] = pre.get("canvas_title_snapshot")
            snap["space_type"] = pre.get("space_type") or "personal"
            c_team_id = pre.get("team_id")
            c_folder_id = pre.get("folder_id")
            c_user_id = pre.get("canvas_user_id")
            snap["team_id"] = c_team_id
            snap["folder_id"] = c_folder_id
        else:
            canvas = await db.get(Canvas, canvas_id)
            if canvas is not None:
                snap["canvas_title_snapshot"] = (canvas.title or "")[:200] or None
                snap["space_type"] = canvas.space_type or "personal"
                c_team_id = canvas.team_id
                c_folder_id = canvas.folder_id
                c_user_id = canvas.user_id
                snap["team_id"] = c_team_id
                snap["folder_id"] = c_folder_id
        if not user_id and c_user_id:
            snap["resolved_user_id"] = c_user_id
            owner = await db.get(User, c_user_id)
            if owner is not None:
                snap["username_snapshot"] = (owner.username or owner.nickname or "")[:100] or None
                snap["user_creds"] = (
                    owner.provider_credentials if isinstance(owner.provider_credentials, dict) else None
                )
        if c_team_id:
            if pre.get("team_loaded_id") == c_team_id:
                snap["team_name_snapshot"] = pre.get("team_name_snapshot")
            else:
                team = await db.get(Team, c_team_id)
                if team is not None:
                    snap["team_name_snapshot"] = (team.name or "")[:200] or None
        if c_folder_id:
            if pre.get("folder_loaded_id") == c_folder_id:
                snap["folder_name_snapshot"] = pre.get("folder_name_snapshot")
            else:
                folder = await db.get(CanvasFolder, c_folder_id)
                if folder is not None:
                    snap["folder_name_snapshot"] = (folder.name or "")[:200] or None
    if node_id:
        if pre.get("node_loaded"):
            snap["node_title_snapshot"] = pre.get("node_title_snapshot")
        else:
            node = await db.get(CanvasNode, node_id)
            if node is not None:
                snap["node_title_snapshot"] = (node.title or "")[:200] or None
    return snap


class AuditHandle:
    """Live handle for a single in-flight model invocation audit row."""

    def __init__(
        self,
        *,
        audit_id: str | None,
        category: str,
        provider: str,
        model_id: str,
        started_at: datetime,
        started_mono: float,
        params: dict[str, Any] | None = None,
    ) -> None:
        self.audit_id = audit_id
        self.category = category
        self.provider = provider
        self.model_id = model_id
        self.started_at = started_at
        self.started_mono = started_mono
        self.params = dict(params or {})
        self.first_token_ms: int | None = None
        self.vendor_task_id: str | None = None
        self.vendor_request_id: str | None = None
        self.parent_vendor_task_id: str | None = None
        self._last_vendor_task_id: str | None = None
        self._last_vendor_request_id: str | None = None
        self._last_parent_vendor_task_id: str | None = None
        self._finished = False

    @contextmanager
    def bind(self):
        """Bind this handle into `current_audit_handle_var` so providers can attach vendor IDs live."""
        tok = current_audit_handle_var.set(self)
        try:
            yield self
        finally:
            current_audit_handle_var.reset(tok)

    def mark_first_token(self) -> None:
        if self.first_token_ms is None:
            self.first_token_ms = max(0, int((time.monotonic() - self.started_mono) * 1000))

    async def attach_vendor_ids(
        self,
        *,
        vendor_task_id: str | None = None,
        vendor_request_id: str | None = None,
        parent_vendor_task_id: str | None = None,
    ) -> None:
        new_task = str(vendor_task_id).strip()[:128] if vendor_task_id else None
        new_req = str(vendor_request_id).strip()[:128] if vendor_request_id else None
        new_parent = str(parent_vendor_task_id).strip()[:128] if parent_vendor_task_id else None

        if new_task:
            self.vendor_task_id = new_task
        if new_req:
            self.vendor_request_id = new_req
        if new_parent:
            self.parent_vendor_task_id = new_parent
        if not self.audit_id or self._finished:
            return

        has_change = (
            (bool(new_task) and new_task != self._last_vendor_task_id)
            or (bool(new_req) and new_req != self._last_vendor_request_id)
            or (bool(new_parent) and new_parent != self._last_parent_vendor_task_id)
        )
        if not has_change:
            return

        async def _commit_vendor_ids() -> None:
            async with _get_session_factory()() as db:
                row = await db.get(UsageAuditLog, self.audit_id)
                if row is None or row.status == "success":
                    return
                if self.vendor_task_id:
                    row.vendor_task_id = self.vendor_task_id
                if self.vendor_request_id:
                    row.vendor_request_id = self.vendor_request_id
                if self.parent_vendor_task_id:
                    row.parent_vendor_task_id = self.parent_vendor_task_id
                await db.commit()

        try:
            await asyncio.wait_for(_commit_vendor_ids(), timeout=_AUDIT_COMMIT_TIMEOUT_SEC)
            if self.vendor_task_id:
                self._last_vendor_task_id = self.vendor_task_id
            if self.vendor_request_id:
                self._last_vendor_request_id = self.vendor_request_id
            if self.parent_vendor_task_id:
                self._last_parent_vendor_task_id = self.parent_vendor_task_id
        except Exception as exc:
            logger.warning("Audit attach_vendor_ids failed for %s: %s", self.audit_id, exc)

    async def finish(
        self,
        *,
        status: str = "success",
        usage: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        output_summary: str | None = None,
        output_payload: dict[str, Any] | None = None,
        vendor_task_id: str | None = None,
        vendor_request_id: str | None = None,
        parent_vendor_task_id: str | None = None,
        media_count: int = 0,
        duration_sec: float | None = None,
        error: BaseException | str | None = None,
        error_code: str | None = None,
    ) -> None:
        if self._finished:
            return
        self._finished = True
        if not self.audit_id:
            return

        try:
            completed_at = datetime.now(UTC)
            latency_ms = max(0, int((time.monotonic() - self.started_mono) * 1000))
            eff_params = {**self.params, **(params or {})}
            clean_usage = sanitize_audit_value(usage or {}, max_str=500)
            if not isinstance(clean_usage, dict):
                clean_usage = {}

            err_c, err_m, err_v_task, err_v_req = _extract_error_meta(error)
            if error_code:
                err_c = str(error_code).strip()[:64]

            # Extract vendor IDs from error chain if caller didn't pass explicitly
            eff_v_task = vendor_task_id or self.vendor_task_id or err_v_task
            eff_v_req = vendor_request_id or self.vendor_request_id or err_v_req
            eff_parent = parent_vendor_task_id or self.parent_vendor_task_id

            breakdown = calculate_actual_cost_cny(
                category=self.category,
                provider=self.provider,
                model_id=self.model_id,
                usage=usage,
                params=eff_params,
                status=status,
                media_count=media_count,
                duration_sec=duration_sec,
                now=completed_at,
            )
            cost_decimal = _safe_cost_decimal(breakdown.cost_cny)
            sanitized_params = sanitize_audit_value(eff_params, max_str=1000) if params else None
            if sanitized_params is not None and not isinstance(sanitized_params, dict):
                sanitized_params = {}
            sanitized_out = sanitize_audit_value(output_payload, max_str=2000) if output_payload is not None else None
            if sanitized_out is not None and not isinstance(sanitized_out, dict):
                sanitized_out = {}
            clean_pricing = sanitize_audit_value({"version": PRICING_VERSION, **breakdown.pricing_detail}, max_str=500)
            if not isinstance(clean_pricing, dict):
                clean_pricing = {}
            trunc_out_summary = _truncate_text(output_summary, 500) if output_summary is not None else None
        except Exception as exc:
            logger.warning("Audit finish preparation failed for %s: %s", self.audit_id, exc)
            return

        audit_id = self.audit_id
        first_token_ms = self.first_token_ms

        async def _commit_finish() -> str | None:
            async with _get_session_factory()() as db:
                row = await db.get(UsageAuditLog, audit_id, with_for_update=True)
                if row is None or row.status == "success":
                    return None
                row.status = status[:24]
                row.completed_at = completed_at
                row.latency_ms = latency_ms
                if first_token_ms is not None:
                    row.first_token_ms = first_token_ms
                if eff_v_task:
                    row.vendor_task_id = str(eff_v_task).strip()[:128]
                if eff_v_req:
                    row.vendor_request_id = str(eff_v_req).strip()[:128]
                if eff_parent:
                    row.parent_vendor_task_id = str(eff_parent).strip()[:128]
                if sanitized_params is not None:
                    row.params = sanitized_params
                if output_summary is not None:
                    row.output_summary = trunc_out_summary
                if sanitized_out is not None:
                    row.output_payload = sanitized_out
                if status == "success" and not err_c and not err_m:
                    row.error_code = None
                    row.error_message = None
                else:
                    if err_c:
                        row.error_code = err_c
                    if err_m:
                        row.error_message = err_m
                # A retry of the same vendor task may only observe delivery
                # status. Never downgrade its previously metered usage to a
                # polling error or a fallback estimate.
                preserve_meter = (
                    row.cost_basis == "exact_usage"
                    and row.cost_cny > 0
                    and (breakdown.cost_basis != "exact_usage" or cost_decimal <= 0)
                )
                if not preserve_meter:
                    row.input_tokens = breakdown.input_tokens
                    row.cache_read_tokens = breakdown.cache_read_tokens
                    row.output_tokens = breakdown.output_tokens
                    row.reasoning_tokens = breakdown.reasoning_tokens
                    row.billing_tokens = breakdown.billing_tokens
                    row.media_count = breakdown.media_count
                    row.duration_sec = breakdown.duration_sec
                    row.vendor_usage = clean_usage
                    row.cost_cny = cost_decimal
                    row.cost_basis = breakdown.cost_basis
                    row.pricing_detail = clean_pricing
                run_id = row.run_id
                await db.commit()
                return run_id

        async def _run_bounded() -> None:
            try:
                run_id = await asyncio.wait_for(_commit_finish(), timeout=_AUDIT_COMMIT_TIMEOUT_SEC)
                await _after_audit_commit(run_id)
            except Exception as exc:
                logger.warning("Audit finish DB commit failed for %s: %s", audit_id, exc)

        task = asyncio.create_task(_run_bounded())
        _track_pending_audit_task(task)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            logger.warning(
                "Audit finish cancelled while awaiting shield (continuing in background) for %s",
                audit_id,
            )
            raise
        except Exception as exc:
            logger.warning("Audit finish failed for %s: %s", audit_id, exc)


async def notify_current_audit_vendor_ids(
    *,
    vendor_task_id: str | None = None,
    vendor_request_id: str | None = None,
    parent_vendor_task_id: str | None = None,
) -> None:
    """Called by async providers right after task submission so vendor IDs persist immediately."""
    handle = current_audit_handle_var.get()
    if handle is None:
        return
    await handle.attach_vendor_ids(
        vendor_task_id=vendor_task_id,
        vendor_request_id=vendor_request_id,
        parent_vendor_task_id=parent_vendor_task_id,
    )


async def begin_audit(
    *,
    category: str,
    provider: str | None,
    model_id: str | None,
    action: str | None = None,
    input_summary: str | None = None,
    input_payload: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    user_id: str | None = None,
    canvas_id: str | None = None,
    node_id: str | None = None,
    thread_id: str | None = None,
    run_id: str | None = None,
    task_item_id: str | None = None,
    client_ip: str | None = None,
    key_source: str | None = None,
    parent_vendor_task_id: str | None = None,
    preloaded_user: Any = None,
    preloaded_canvas: Any = None,
    preloaded_folder: Any = None,
    preloaded_team: Any = None,
    preloaded_node: Any = None,
) -> AuditHandle:
    """Create a `status='running'` UsageAuditLog row and return its live `AuditHandle`."""
    ctx = current_audit_context_var.get()
    eff_uid = user_id or (ctx.user_id if ctx else None)
    eff_cid = canvas_id or (ctx.canvas_id if ctx else None)
    eff_nid = node_id or (ctx.node_id if ctx else None)
    eff_tid = thread_id or (ctx.thread_id if ctx else None)
    eff_rid = run_id or (ctx.run_id if ctx else None)
    eff_task = task_item_id or (ctx.task_item_id if ctx else None)
    eff_ip = client_ip or (ctx.client_ip if ctx else None) or get_current_client_ip()
    ctx_creds = ctx.user_provider_credentials if ctx else None

    prov, mid = _split_model_spec(provider, model_id)
    started_at = datetime.now(UTC)
    started_mono = time.monotonic()
    clean_parent = str(parent_vendor_task_id).strip()[:128] if parent_vendor_task_id else None
    spec_ver_id = _get_active_spec_version_id()
    has_spec_ver_col = getattr(UsageAuditLog, "agent_spec_version_id", None) is not None

    audit_id: str | None = None
    try:
        preloaded_snap = _extract_preloaded_snapshots(
            user_id=eff_uid,
            canvas_id=eff_cid,
            node_id=eff_nid,
            preloaded_user=_resolve_preloaded_entity(
                preloaded_user, ctx.preloaded_user if ctx else None, _USER_SNAPSHOT_ATTRS
            ),
            preloaded_canvas=_resolve_preloaded_entity(
                preloaded_canvas, ctx.preloaded_canvas if ctx else None, _CANVAS_SNAPSHOT_ATTRS
            ),
            preloaded_folder=_resolve_preloaded_entity(
                preloaded_folder, ctx.preloaded_folder if ctx else None, _FOLDER_SNAPSHOT_ATTRS
            ),
            preloaded_team=_resolve_preloaded_entity(
                preloaded_team, ctx.preloaded_team if ctx else None, _TEAM_SNAPSHOT_ATTRS
            ),
            preloaded_node=_resolve_preloaded_entity(
                preloaded_node, ctx.preloaded_node if ctx else None, _NODE_SNAPSHOT_ATTRS
            ),
        )
        sanitized_in = sanitize_audit_value(input_payload or {}, max_str=4000)
        sanitized_params = sanitize_audit_value(params or {}, max_str=1000)
        if not isinstance(sanitized_in, dict):
            sanitized_in = {}
        if not isinstance(sanitized_params, dict):
            sanitized_params = {}

        async def _insert_audit_row() -> str:
            async with _get_session_factory()() as db:
                snap = await _load_snapshots(
                    db,
                    user_id=eff_uid,
                    canvas_id=eff_cid,
                    node_id=eff_nid,
                    preloaded=preloaded_snap,
                )
                final_uid = eff_uid or snap.get("resolved_user_id")
                eff_creds = ctx_creds if ctx_creds is not None else snap.get("user_creds")
                eff_key_source = key_source or resolve_key_source(
                    prov, category=category, model_id=mid, user_credentials=eff_creds
                )
                extra_audit_cols: dict[str, Any] = (
                    {"agent_spec_version_id": await _resolve_valid_spec_version_id(db, spec_ver_id)}
                    if has_spec_ver_col
                    else {}
                )
                row = UsageAuditLog(
                    status="running",
                    user_id=final_uid,
                    username_snapshot=snap["username_snapshot"],
                    client_ip=eff_ip[:64] if eff_ip else None,
                    space_type=snap["space_type"],
                    team_id=snap["team_id"],
                    team_name_snapshot=snap["team_name_snapshot"],
                    folder_id=snap["folder_id"],
                    folder_name_snapshot=snap["folder_name_snapshot"],
                    canvas_id=eff_cid,
                    canvas_title_snapshot=snap["canvas_title_snapshot"],
                    node_id=eff_nid,
                    node_title_snapshot=snap["node_title_snapshot"],
                    thread_id=eff_tid,
                    run_id=eff_rid,
                    task_item_id=eff_task,
                    category=category[:32],
                    action=action[:64] if action else None,
                    provider=prov,
                    model_id=mid,
                    parent_vendor_task_id=clean_parent,
                    input_summary=_truncate_text(input_summary, 500),
                    input_payload=sanitized_in,
                    params=sanitized_params,
                    key_source=eff_key_source[:16],
                    started_at=started_at,
                    **extra_audit_cols,
                )
                db.add(row)
                await db.commit()
                return row.id

        audit_id = await asyncio.wait_for(_insert_audit_row(), timeout=_AUDIT_COMMIT_TIMEOUT_SEC)
    except Exception as exc:
        logger.warning("Audit begin_audit failed (%s/%s): %s", category, mid, exc)

    handle = AuditHandle(
        audit_id=audit_id,
        category=category,
        provider=prov,
        model_id=mid,
        started_at=started_at,
        started_mono=started_mono,
        params=params,
    )
    if clean_parent:
        handle.parent_vendor_task_id = clean_parent
        if audit_id:
            handle._last_parent_vendor_task_id = clean_parent
    return handle


async def resume_audit_by_vendor_task(
    *,
    vendor_task_id: str,
    category: str,
    provider: str | None,
    model_id: str | None,
    action: str | None = None,
    input_summary: str | None = None,
    input_payload: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    user_id: str | None = None,
    canvas_id: str | None = None,
    node_id: str | None = None,
    thread_id: str | None = None,
    run_id: str | None = None,
    task_item_id: str | None = None,
    client_ip: str | None = None,
    key_source: str | None = None,
    parent_vendor_task_id: str | None = None,
) -> AuditHandle:
    """Resume and update an existing UsageAuditLog row in place for a retried vendor task (no double billing).

    Matches by `(task_item_id, vendor_task_id)` when `task_item_id` is present, else `(provider, vendor_task_id)`.
    Falls back to creating a fresh row via `begin_audit` if no matching row exists.
    """
    ctx = current_audit_context_var.get()
    eff_task = task_item_id or (ctx.task_item_id if ctx else None)
    eff_nid = node_id or (ctx.node_id if ctx else None)
    prov, mid = _split_model_spec(provider, model_id)
    clean_vtid = str(vendor_task_id or "").strip()[:128]
    clean_parent = str(parent_vendor_task_id).strip()[:128] if parent_vendor_task_id else None

    if clean_vtid:

        async def _lookup_and_resume() -> AuditHandle | None:
            async with _get_session_factory()() as db:
                stmt = select(UsageAuditLog).where(UsageAuditLog.vendor_task_id == clean_vtid)
                if eff_task:
                    stmt = stmt.where(UsageAuditLog.task_item_id == eff_task)
                else:
                    stmt = stmt.where(UsageAuditLog.provider == prov)
                    if eff_nid:
                        stmt = stmt.where(UsageAuditLog.node_id == eff_nid)
                # Serialize resume against finish so a stale retry cannot reopen a settled charge.
                stmt = stmt.order_by(UsageAuditLog.started_at.desc()).limit(1).with_for_update()
                row = await db.scalar(stmt)
                if row is None:
                    return None
                now = datetime.now(UTC)
                row_started = _normalize_utc(row.started_at, now)
                elapsed_s = max(0.0, (now - row_started).total_seconds())
                # A resume can fill missing values, never reprice an accepted
                # request from the current node's mutable settings.
                merged_params = {
                    **(params or {}),
                    **(row.params if isinstance(row.params, dict) else {}),
                }
                if row.status == "success":
                    # Already settled: NEVER reset to 'running' or overwrite settled cost/billing!
                    settled_handle = AuditHandle(
                        audit_id=row.id,
                        category=row.category or category,
                        provider=row.provider or prov,
                        model_id=row.model_id or mid,
                        started_at=row_started,
                        started_mono=time.monotonic() - elapsed_s,
                        params=merged_params,
                    )
                    settled_handle._finished = True
                    settled_handle.vendor_task_id = clean_vtid
                    settled_handle._last_vendor_task_id = clean_vtid
                    if row.vendor_request_id:
                        settled_handle.vendor_request_id = row.vendor_request_id
                        settled_handle._last_vendor_request_id = row.vendor_request_id
                    if row.parent_vendor_task_id:
                        settled_handle.parent_vendor_task_id = row.parent_vendor_task_id
                        settled_handle._last_parent_vendor_task_id = row.parent_vendor_task_id
                    return settled_handle

                row.status = "running"
                row.completed_at = None
                row.error_code = None
                row.error_message = None
                row.updated_at = now
                if clean_parent and not row.parent_vendor_task_id:
                    row.parent_vendor_task_id = clean_parent
                await db.commit()

                handle = AuditHandle(
                    audit_id=row.id,
                    category=row.category or category,
                    provider=row.provider or prov,
                    model_id=row.model_id or mid,
                    started_at=row_started,
                    started_mono=time.monotonic() - elapsed_s,
                    params=merged_params,
                )
                handle.vendor_task_id = clean_vtid
                handle._last_vendor_task_id = clean_vtid
                if row.vendor_request_id:
                    handle.vendor_request_id = row.vendor_request_id
                    handle._last_vendor_request_id = row.vendor_request_id
                if row.parent_vendor_task_id:
                    handle.parent_vendor_task_id = row.parent_vendor_task_id
                    handle._last_parent_vendor_task_id = row.parent_vendor_task_id
                return handle

        try:
            resumed = await asyncio.wait_for(_lookup_and_resume(), timeout=_AUDIT_COMMIT_TIMEOUT_SEC)
            if resumed is not None:
                return resumed
        except Exception as exc:
            logger.warning(
                "Audit resume_audit_by_vendor_task lookup failed (%s/%s): %s",
                prov,
                clean_vtid,
                exc,
            )
            now = datetime.now(UTC)
            noop_handle = AuditHandle(
                audit_id=None,
                category=category,
                provider=prov,
                model_id=mid,
                started_at=now,
                started_mono=time.monotonic(),
                params=params,
            )
            noop_handle._finished = True
            noop_handle.vendor_task_id = clean_vtid
            noop_handle._last_vendor_task_id = clean_vtid
            if clean_parent:
                noop_handle.parent_vendor_task_id = clean_parent
                noop_handle._last_parent_vendor_task_id = clean_parent
            return noop_handle

    handle = await begin_audit(
        category=category,
        provider=provider,
        model_id=model_id,
        action=action,
        input_summary=input_summary,
        input_payload=input_payload,
        params=params,
        user_id=user_id,
        canvas_id=canvas_id,
        node_id=node_id,
        thread_id=thread_id,
        run_id=run_id,
        task_item_id=task_item_id,
        client_ip=client_ip,
        key_source=key_source,
        parent_vendor_task_id=parent_vendor_task_id,
    )
    if clean_vtid:
        await handle.attach_vendor_ids(vendor_task_id=clean_vtid)
    return handle


async def record_completed_audit(
    *,
    category: str,
    provider: str | None,
    model_id: str | None,
    action: str | None = None,
    status: str = "success",
    input_summary: str | None = None,
    input_payload: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    output_summary: str | None = None,
    output_payload: dict[str, Any] | None = None,
    usage: dict[str, Any] | None = None,
    vendor_task_id: str | None = None,
    vendor_request_id: str | None = None,
    parent_vendor_task_id: str | None = None,
    media_count: int = 0,
    duration_sec: float | None = None,
    latency_ms: int | None = None,
    first_token_ms: int | None = None,
    started_at: datetime | None = None,
    error: BaseException | str | None = None,
    error_code: str | None = None,
    user_id: str | None = None,
    canvas_id: str | None = None,
    node_id: str | None = None,
    thread_id: str | None = None,
    run_id: str | None = None,
    task_item_id: str | None = None,
    client_ip: str | None = None,
    key_source: str | None = None,
    preloaded_user: Any = None,
    preloaded_canvas: Any = None,
    preloaded_folder: Any = None,
    preloaded_team: Any = None,
    preloaded_node: Any = None,
) -> str | None:
    """Single-transaction atomic INSERT for completed/fast calls (e.g. ASR session close, web search)."""
    ctx = current_audit_context_var.get()
    eff_uid = user_id or (ctx.user_id if ctx else None)
    eff_cid = canvas_id or (ctx.canvas_id if ctx else None)
    eff_nid = node_id or (ctx.node_id if ctx else None)
    eff_tid = thread_id or (ctx.thread_id if ctx else None)
    eff_rid = run_id or (ctx.run_id if ctx else None)
    eff_task = task_item_id or (ctx.task_item_id if ctx else None)
    eff_ip = client_ip or (ctx.client_ip if ctx else None) or get_current_client_ip()
    ctx_creds = ctx.user_provider_credentials if ctx else None

    prov, mid = _split_model_spec(provider, model_id)
    spec_ver_id = _get_active_spec_version_id()
    has_spec_ver_col = getattr(UsageAuditLog, "agent_spec_version_id", None) is not None
    try:
        preloaded_snap = _extract_preloaded_snapshots(
            user_id=eff_uid,
            canvas_id=eff_cid,
            node_id=eff_nid,
            preloaded_user=_resolve_preloaded_entity(
                preloaded_user, ctx.preloaded_user if ctx else None, _USER_SNAPSHOT_ATTRS
            ),
            preloaded_canvas=_resolve_preloaded_entity(
                preloaded_canvas, ctx.preloaded_canvas if ctx else None, _CANVAS_SNAPSHOT_ATTRS
            ),
            preloaded_folder=_resolve_preloaded_entity(
                preloaded_folder, ctx.preloaded_folder if ctx else None, _FOLDER_SNAPSHOT_ATTRS
            ),
            preloaded_team=_resolve_preloaded_entity(
                preloaded_team, ctx.preloaded_team if ctx else None, _TEAM_SNAPSHOT_ATTRS
            ),
            preloaded_node=_resolve_preloaded_entity(
                preloaded_node, ctx.preloaded_node if ctx else None, _NODE_SNAPSHOT_ATTRS
            ),
        )
        completed_at = datetime.now(UTC)
        if started_at is not None:
            eff_started_at = _normalize_utc(started_at, completed_at)
        elif latency_ms is not None:
            eff_started_at = completed_at - timedelta(milliseconds=max(0, int(latency_ms)))
        else:
            eff_started_at = completed_at
        eff_latency_ms = (
            max(0, int(latency_ms))
            if latency_ms is not None
            else max(0, int((completed_at - eff_started_at).total_seconds() * 1000))
        )
        eff_first_token_ms = max(0, int(first_token_ms)) if first_token_ms is not None else None

        err_c, err_m, err_v_task, err_v_req = _extract_error_meta(error)
        if error_code:
            err_c = str(error_code).strip()[:64]
        eff_v_task = vendor_task_id or err_v_task
        eff_v_req = vendor_request_id or err_v_req
        eff_parent = parent_vendor_task_id

        eff_params = dict(params or {})
        breakdown = calculate_actual_cost_cny(
            category=category,
            provider=prov,
            model_id=mid,
            usage=usage,
            params=eff_params,
            status=status,
            media_count=media_count,
            duration_sec=duration_sec,
            now=completed_at,
        )
        cost_decimal = _safe_cost_decimal(breakdown.cost_cny)

        sanitized_in = sanitize_audit_value(input_payload or {}, max_str=4000)
        if not isinstance(sanitized_in, dict):
            sanitized_in = {}
        sanitized_params = sanitize_audit_value(eff_params, max_str=1000)
        if not isinstance(sanitized_params, dict):
            sanitized_params = {}
        sanitized_out = sanitize_audit_value(output_payload, max_str=2000) if output_payload is not None else {}
        if not isinstance(sanitized_out, dict):
            sanitized_out = {}
        clean_usage = sanitize_audit_value(usage or {}, max_str=500)
        if not isinstance(clean_usage, dict):
            clean_usage = {}
        clean_pricing = sanitize_audit_value({"version": PRICING_VERSION, **breakdown.pricing_detail}, max_str=500)
        if not isinstance(clean_pricing, dict):
            clean_pricing = {}
    except Exception as exc:
        logger.warning("Audit record_completed_audit preparation failed (%s/%s): %s", category, mid, exc)
        return None

    created_id: list[str | None] = [None]

    async def _commit_record() -> None:
        async with _get_session_factory()() as db:
            snap = await _load_snapshots(
                db,
                user_id=eff_uid,
                canvas_id=eff_cid,
                node_id=eff_nid,
                preloaded=preloaded_snap,
            )
            final_uid = eff_uid or snap.get("resolved_user_id")
            eff_creds = ctx_creds if ctx_creds is not None else snap.get("user_creds")
            eff_key_source = key_source or resolve_key_source(
                prov, category=category, model_id=mid, user_credentials=eff_creds
            )
            extra_audit_cols: dict[str, Any] = (
                {"agent_spec_version_id": await _resolve_valid_spec_version_id(db, spec_ver_id)}
                if has_spec_ver_col
                else {}
            )
            row = UsageAuditLog(
                status=status[:24],
                user_id=final_uid,
                username_snapshot=snap["username_snapshot"],
                client_ip=eff_ip[:64] if eff_ip else None,
                space_type=snap["space_type"],
                team_id=snap["team_id"],
                team_name_snapshot=snap["team_name_snapshot"],
                folder_id=snap["folder_id"],
                folder_name_snapshot=snap["folder_name_snapshot"],
                canvas_id=eff_cid,
                canvas_title_snapshot=snap["canvas_title_snapshot"],
                node_id=eff_nid,
                node_title_snapshot=snap["node_title_snapshot"],
                thread_id=eff_tid,
                run_id=eff_rid,
                task_item_id=eff_task,
                category=category[:32],
                action=action[:64] if action else None,
                provider=prov,
                model_id=mid,
                vendor_task_id=str(eff_v_task).strip()[:128] if eff_v_task else None,
                vendor_request_id=str(eff_v_req).strip()[:128] if eff_v_req else None,
                parent_vendor_task_id=str(eff_parent).strip()[:128] if eff_parent else None,
                input_summary=_truncate_text(input_summary, 500),
                input_payload=sanitized_in,
                params=sanitized_params,
                output_summary=(_truncate_text(output_summary, 500) if output_summary is not None else None),
                output_payload=sanitized_out,
                error_code=err_c,
                error_message=err_m,
                key_source=eff_key_source[:16],
                input_tokens=breakdown.input_tokens,
                cache_read_tokens=breakdown.cache_read_tokens,
                output_tokens=breakdown.output_tokens,
                reasoning_tokens=breakdown.reasoning_tokens,
                billing_tokens=breakdown.billing_tokens,
                media_count=breakdown.media_count,
                duration_sec=breakdown.duration_sec,
                vendor_usage=clean_usage,
                cost_cny=cost_decimal,
                cost_basis=breakdown.cost_basis,
                pricing_detail=clean_pricing,
                started_at=eff_started_at,
                completed_at=completed_at,
                latency_ms=eff_latency_ms,
                first_token_ms=eff_first_token_ms,
                **extra_audit_cols,
            )
            db.add(row)
            await db.commit()
            created_id[0] = row.id

    async def _run_bounded() -> None:
        try:
            await asyncio.wait_for(_commit_record(), timeout=_AUDIT_COMMIT_TIMEOUT_SEC)
            await _after_audit_commit(eff_rid)
        except Exception as exc:
            logger.warning("Audit record_completed_audit DB commit failed (%s/%s): %s", category, mid, exc)

    task = asyncio.create_task(_run_bounded())
    _track_pending_audit_task(task)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        logger.warning(
            "Audit record_completed_audit cancelled while awaiting shield (continuing in background) (%s/%s)",
            category,
            mid,
        )
        raise
    except Exception as exc:
        logger.warning("Audit record_completed_audit failed (%s/%s): %s", category, mid, exc)
    return created_id[0]
