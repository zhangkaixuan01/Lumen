"""3-Tier Scoped Memory (`user` / `project` / `canvas`) persistence, deduplication & sanitization."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.events import CanvasEvent
from app.core.redis import publish_canvas_event
from app.models.base import generate_id
from app.models.canvas import Canvas
from app.models.folder import CanvasFolder
from app.models.user import User

MAX_USER_MEMORIES = 50
MAX_FOLDER_MEMORIES = 60
MAX_PROJECT_MEMORIES = 60

MemoryScope = Literal["canvas", "project", "user"]
MemoryCategory = Literal["style", "character", "workflow", "constraint", "general"]
VALID_MEMORY_CATEGORIES = frozenset({"style", "character", "workflow", "constraint", "general"})

_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_CJK_NEGATION_TOKENS = (
    "不要",
    "别用",
    "禁止",
    "切忌",
    "避免",
    "不能",
    "不可",
    "禁用",
    "无需",
    "绝不",
    "勿用",
    "不用",
    "去掉",
    "取消",
    "改用",
    "换成",
)
_EN_NEGATION_PATTERNS = tuple(
    re.compile(rf"\b{tok}\b", re.IGNORECASE) for tok in ("never", "no", "not", "without")
)
_CJK_SINGLE_NEGATION_RE = re.compile(
    r"不(?!错|仅|断|俗|失|凡|赖)|勿|莫|(?<![景特分区级类告个性识鉴差])别"
)


async def _can_edit_folder_memories(
    db: AsyncSession,
    folder: CanvasFolder,
    requester_user_id: str | None,
) -> bool:
    """Verify edit permission on `folder` via `resolve_folder_access` (fail-closed)."""
    from app.api.deps import resolve_folder_access

    if requester_user_id:
        can_edit, _ = await resolve_folder_access(db, folder, requester_user_id)
        return bool(can_edit)
    return folder.space_type != "team" and not folder.user_id


def normalize_memory_category(category: str | None) -> str:
    raw = (category or "general").strip().lower()
    return raw if raw in VALID_MEMORY_CATEGORIES else "general"


def sanitize_memory_items(
    raw_items: Any,
    *,
    max_items: int = MAX_PROJECT_MEMORIES,
) -> list[dict[str, Any]]:
    """Normalize and cap memory items to canonical `MemoryItem` shape (backward-compatible)."""
    if not isinstance(raw_items, list):
        return []
    now_iso = datetime.now(UTC).isoformat()
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        cleaned_text = re.sub(r"\s+", " ", str(item.get("text") or "").strip())[:160]
        if not cleaned_text:
            continue
        mem_id = str(item.get("id") or "").strip()[:64] or generate_id("mem")
        while mem_id in seen_ids:
            mem_id = generate_id("mem")
        seen_ids.add(mem_id)
        cat = normalize_memory_category(str(item.get("category") or "general"))
        enabled = True if item.get("enabled") is None else bool(item.get("enabled"))
        created_at = str(item.get("created_at") or "").strip()[:64] or now_iso
        clean_entry: dict[str, Any] = {
            "id": mem_id,
            "text": cleaned_text,
            "category": cat,
            "enabled": enabled,
            "created_at": created_at,
        }
        raw_updated = item.get("updated_at")
        if raw_updated is not None and str(raw_updated).strip():
            clean_entry["updated_at"] = str(raw_updated).strip()[:64]
        out.append(clean_entry)
    if len(out) > max_items:
        out = out[-max_items:]
    return out


def _normalize_mem_key(text: str) -> str:
    return re.sub(r"[\s，。！？、：；,.!?:;\"'“”‘’（）()\[\]【】]+", "", text.lower())


def _has_negation_flip(raw_a: str, raw_b: str) -> bool:
    low_a = raw_a.lower()
    low_b = raw_b.lower()
    for tok in _CJK_NEGATION_TOKENS:
        if (tok in low_a) != (tok in low_b):
            return True
    if len(_CJK_SINGLE_NEGATION_RE.findall(low_a)) != len(_CJK_SINGLE_NEGATION_RE.findall(low_b)):
        return True
    for pat in _EN_NEGATION_PATTERNS:
        if bool(pat.search(low_a)) != bool(pat.search(low_b)):
            return True
    return False


def _is_near_duplicate(
    norm_new: str,
    norm_old: str,
    *,
    raw_new: str | None = None,
    raw_old: str | None = None,
) -> bool:
    key_new = _normalize_mem_key(norm_new) if raw_new is None else norm_new
    key_old = _normalize_mem_key(norm_old) if raw_old is None else norm_old
    if key_new == key_old:
        return True
    src_new = raw_new if raw_new is not None else norm_new
    src_old = raw_old if raw_old is not None else norm_old
    if _has_negation_flip(src_new, src_old):
        return False
    shorter, longer = (
        (key_new, key_old) if len(key_new) <= len(key_old) else (key_old, key_new)
    )
    if len(shorter) >= 6 and shorter in longer and (len(shorter) / len(longer)) >= 0.75:
        return True
    return False


def _has_enabled_duplicate(
    memories: list[dict[str, Any]],
    norm_new: str,
    *,
    raw_new: str | None = None,
) -> bool:
    for existing in memories:
        if not isinstance(existing, dict):
            continue
        if existing.get("enabled", True) is False:
            continue
        existing_txt = str(existing.get("text") or "").strip()
        norm_old = _normalize_mem_key(existing_txt)
        if norm_old and _is_near_duplicate(
            norm_new, norm_old, raw_new=raw_new, raw_old=existing_txt
        ):
            return True
    return False


def remove_memory_id_from_list(
    raw_memories: list[dict[str, Any]] | None,
    target_id: str | None,
) -> tuple[list[dict[str, Any]], bool]:
    """Remove a memory item by `target_id` from a list; returns `(filtered_list, removed)`."""
    clean_tid = (target_id or "").strip()
    items = [m for m in (raw_memories or []) if isinstance(m, dict)]
    if not clean_tid:
        return items, False
    filtered = [m for m in items if str(m.get("id") or "").strip() != clean_tid]
    return filtered, len(filtered) != len(items)


async def remove_memory_id_across_scopes(
    db: AsyncSession,
    *,
    replaces_id: str | None,
    exclude_scope: MemoryScope | None = None,
    canvas: Canvas | None = None,
    requester_user_id: str | None = None,
) -> list[MemoryScope]:
    """Cross-scope cleanup for `replaces_id`: remove stale memory ID from `user` / `project` / `canvas`."""
    clean_rep = (replaces_id or "").strip()
    if not clean_rep:
        return []
    is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"
    cleaned_scopes: list[MemoryScope] = []
    acquired_pg_lock = False

    # Follow canonical PostgreSQL lock order: Canvas -> CanvasFolder -> User
    eff_folder_id: str | None = canvas.folder_id if canvas is not None else None
    if exclude_scope != "canvas" and canvas is not None:
        c_stmt = (
            select(Canvas)
            .where(Canvas.id == canvas.id)
            .execution_options(populate_existing=True)
        )
        if is_pg:
            c_stmt = c_stmt.with_for_update()
            acquired_pg_lock = True
        fresh_canvas = await db.scalar(c_stmt)
        if fresh_canvas is not None:
            eff_folder_id = fresh_canvas.folder_id
            c_settings = dict(fresh_canvas.settings or {})
            next_mems, removed = remove_memory_id_from_list(c_settings.get("memories"), clean_rep)
            if removed:
                c_settings["memories"] = next_mems
                fresh_canvas.settings = c_settings
                flag_modified(fresh_canvas, "settings")
                cleaned_scopes.append("canvas")

    if exclude_scope != "project" and canvas is not None and eff_folder_id:
        f_stmt = (
            select(CanvasFolder)
            .where(CanvasFolder.id == eff_folder_id)
            .execution_options(populate_existing=True)
        )
        if is_pg:
            f_stmt = f_stmt.with_for_update()
            acquired_pg_lock = True
        folder = await db.scalar(f_stmt)
        if folder is not None and await _can_edit_folder_memories(db, folder, requester_user_id):
            f_settings = dict(folder.settings or {})
            next_mems, removed = remove_memory_id_from_list(f_settings.get("memories"), clean_rep)
            if removed:
                f_settings["memories"] = next_mems
                folder.settings = f_settings
                flag_modified(folder, "settings")
                cleaned_scopes.append("project")

    if exclude_scope != "user" and requester_user_id:
        u_stmt = (
            select(User)
            .where(User.id == requester_user_id)
            .execution_options(populate_existing=True)
        )
        if is_pg:
            u_stmt = u_stmt.with_for_update()
            acquired_pg_lock = True
        user = await db.scalar(u_stmt)
        if user is not None:
            u_prefs = dict(user.preferences or {})
            next_mems, removed = remove_memory_id_from_list(u_prefs.get("memories"), clean_rep)
            if removed:
                u_prefs["memories"] = next_mems
                user.preferences = u_prefs
                flag_modified(user, "preferences")
                cleaned_scopes.append("user")

    if cleaned_scopes or acquired_pg_lock:
        await db.commit()
    return cleaned_scopes


def _apply_memory_mutation(
    raw_memories: list[dict[str, Any]],
    *,
    cleaned: str,
    norm_new: str,
    norm_cat: str,
    clean_rep: str | None,
    allow_reenable: bool,
    max_items: int,
) -> tuple[str, list[dict[str, Any]], dict[str, Any] | None]:
    """Apply `replaces_id`, enabled-dup skip, and pause-respecting disabled re-enable.
    Returns `(status, updated_memories, saved_item)` where `status` is `'saved' | 'duplicate' | 'paused_duplicate'`.
    """
    memories, _ = remove_memory_id_from_list(raw_memories, clean_rep)
    if _has_enabled_duplicate(memories, norm_new, raw_new=cleaned):
        return "duplicate", memories, None

    disabled_indices: list[int] = []
    for idx, existing in enumerate(memories):
        if existing.get("enabled") is False:
            existing_txt = str(existing.get("text") or "").strip()
            norm_old = _normalize_mem_key(existing_txt)
            if norm_old and _is_near_duplicate(
                norm_new, norm_old, raw_new=cleaned, raw_old=existing_txt
            ):
                disabled_indices.append(idx)

    now_iso = datetime.now(UTC).isoformat()
    if disabled_indices:
        if not allow_reenable:
            return "paused_duplicate", memories, None
        first_item = memories[disabled_indices[0]]
        saved_item: dict[str, Any] = {
            **first_item,
            "id": str(first_item.get("id") or "").strip()[:64] or generate_id("mem"),
            "text": cleaned,
            "category": norm_cat,
            "enabled": True,
            "created_at": str(first_item.get("created_at") or "").strip()[:64] or now_iso,
            "updated_at": now_iso,
        }
        drop_set = set(disabled_indices)
        memories = [m for i, m in enumerate(memories) if i not in drop_set]
        memories.append(saved_item)
    else:
        saved_item = {
            "id": generate_id("mem"),
            "text": cleaned,
            "category": norm_cat,
            "enabled": True,
            "created_at": now_iso,
        }
        memories.append(saved_item)

    if len(memories) > max_items:
        memories = memories[-max_items:]
    return "saved", memories, saved_item


async def persist_scoped_memory(
    db: AsyncSession,
    canvas: Canvas | None = None,
    *,
    run_id: str = "",
    thread_id: str | None = None,
    memory_text: str | None,
    scope: MemoryScope = "canvas",
    category: str = "general",
    replaces_id: str | None = None,
    requester_user_id: str | None = None,
    allow_reenable: bool = True,
) -> dict[str, Any] | None:
    """Persist a deduplicated memory into `user` / `project` (CanvasFolder) / `canvas` scope."""
    if not memory_text:
        return None
    cleaned = re.sub(r"\s+", " ", memory_text.strip())[:160]
    min_len = 2 if _CJK_CHAR_RE.search(cleaned) else 3
    if len(cleaned) < min_len:
        return None

    norm_new = _normalize_mem_key(cleaned)
    if not norm_new:
        return None

    norm_cat = normalize_memory_category(category)
    req_scope: MemoryScope = scope if scope in ("canvas", "project", "user") else "canvas"
    clean_rep = replaces_id.strip() if replaces_id and replaces_id.strip() else None
    is_pg = db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql"

    effective_scope: MemoryScope = req_scope
    fallback_note = False
    fallback_reason: str | None = None
    folder_id_val: str | None = canvas.folder_id if canvas is not None else None
    saved_item: dict[str, Any] | None = None
    replaced_in_target = False

    async def _finalize_duplicate_replace() -> dict[str, Any] | None:
        cross_cleaned: list[MemoryScope] = []
        if clean_rep and not replaced_in_target:
            cross_cleaned = await remove_memory_id_across_scopes(
                db,
                replaces_id=clean_rep,
                exclude_scope=effective_scope,
                canvas=canvas,
                requester_user_id=requester_user_id,
            )
        if replaced_in_target or cross_cleaned:
            return {
                "duplicate_replaced": True,
                "replaced_id": clean_rep,
                "scope": effective_scope,
                "effective_scope": effective_scope,
                "fallback_note": fallback_note,
                "fallback_reason": fallback_reason,
                "folder_id": folder_id_val,
                "cleaned_scopes": (
                    [effective_scope, *cross_cleaned] if replaced_in_target else cross_cleaned
                ),
                "memory": None,
            }
        return None

    locked_canvas: Canvas | None = None

    if req_scope == "user":
        if not requester_user_id:
            raise ValueError("requester_user_id is required when scope='user'")
        u_stmt = (
            select(User)
            .where(User.id == requester_user_id)
            .execution_options(populate_existing=True)
        )
        if is_pg:
            u_stmt = u_stmt.with_for_update()
        user = await db.scalar(u_stmt)
        if user is None:
            raise ValueError(f"User {requester_user_id} not found")

        u_prefs = dict(user.preferences or {})
        raw_u_mems = list(u_prefs.get("memories") or [])
        if clean_rep:
            _, replaced_in_target = remove_memory_id_from_list(raw_u_mems, clean_rep)
        mut_status, memories, saved_item = _apply_memory_mutation(
            raw_u_mems,
            cleaned=cleaned,
            norm_new=norm_new,
            norm_cat=norm_cat,
            clean_rep=clean_rep,
            allow_reenable=allow_reenable,
            max_items=MAX_USER_MEMORIES,
        )
        if mut_status == "duplicate":
            if replaced_in_target:
                u_prefs["memories"] = memories
                user.preferences = u_prefs
                flag_modified(user, "preferences")
                await db.commit()
            elif is_pg:
                # Release `User` row lock before cross-scope cleanup acquires `Canvas -> CanvasFolder`.
                await db.commit()
            return await _finalize_duplicate_replace()
        if mut_status == "paused_duplicate":
            if is_pg:
                await db.commit()
            return {"paused_duplicate": True, "scope": effective_scope, "effective_scope": effective_scope}

        u_prefs["memories"] = memories
        user.preferences = u_prefs
        flag_modified(user, "preferences")
        await db.commit()

    elif req_scope == "project":
        if canvas is None:
            return None
        # Lock `Canvas` BEFORE `CanvasFolder` so fallback to `canvas` scope never violates
        # canonical PostgreSQL lock order (`Canvas -> CanvasFolder -> User`).
        c_pre_stmt = (
            select(Canvas)
            .where(Canvas.id == canvas.id)
            .execution_options(populate_existing=True)
        )
        if is_pg:
            c_pre_stmt = c_pre_stmt.with_for_update()
        locked_canvas = (await db.scalar(c_pre_stmt)) or canvas
        folder_id_val = locked_canvas.folder_id
        if not locked_canvas.folder_id:
            effective_scope = "canvas"
            fallback_note = True
            fallback_reason = "no_folder"
            folder_id_val = None
        else:
            f_stmt = (
                select(CanvasFolder)
                .where(CanvasFolder.id == locked_canvas.folder_id)
                .execution_options(populate_existing=True)
            )
            if is_pg:
                f_stmt = f_stmt.with_for_update()
            folder = await db.scalar(f_stmt)
            if folder is None:
                effective_scope = "canvas"
                fallback_note = True
                fallback_reason = "no_folder"
                folder_id_val = None
            elif not await _can_edit_folder_memories(db, folder, requester_user_id):
                effective_scope = "canvas"
                fallback_note = True
                fallback_reason = "no_permission"
                folder_id_val = None
            else:
                effective_scope = "project"
                folder_id_val = folder.id
                f_settings = dict(folder.settings or {})
                raw_f_mems = list(f_settings.get("memories") or [])
                if clean_rep:
                    _, replaced_in_target = remove_memory_id_from_list(raw_f_mems, clean_rep)
                mut_status, memories, saved_item = _apply_memory_mutation(
                    raw_f_mems,
                    cleaned=cleaned,
                    norm_new=norm_new,
                    norm_cat=norm_cat,
                    clean_rep=clean_rep,
                    allow_reenable=allow_reenable,
                    max_items=MAX_FOLDER_MEMORIES,
                )
                if mut_status == "duplicate":
                    if replaced_in_target:
                        f_settings["memories"] = memories
                        folder.settings = f_settings
                        flag_modified(folder, "settings")
                        await db.commit()
                    elif is_pg:
                        await db.commit()
                    return await _finalize_duplicate_replace()
                if mut_status == "paused_duplicate":
                    if is_pg:
                        await db.commit()
                    return {
                        "paused_duplicate": True,
                        "scope": effective_scope,
                        "effective_scope": effective_scope,
                    }

                f_settings["memories"] = memories
                folder.settings = f_settings
                flag_modified(folder, "settings")
                await db.commit()

    if effective_scope == "canvas" and saved_item is None:
        if canvas is None:
            return None
        if locked_canvas is not None:
            fresh_canvas = locked_canvas
        else:
            c_stmt = (
                select(Canvas)
                .where(Canvas.id == canvas.id)
                .execution_options(populate_existing=True)
            )
            if is_pg:
                c_stmt = c_stmt.with_for_update()
            fresh_canvas = (await db.scalar(c_stmt)) or canvas
        folder_id_val = fresh_canvas.folder_id
        c_settings = dict(fresh_canvas.settings or {})
        raw_c_mems = list(c_settings.get("memories") or [])
        if clean_rep:
            _, replaced_in_target = remove_memory_id_from_list(raw_c_mems, clean_rep)
        mut_status, memories, saved_item = _apply_memory_mutation(
            raw_c_mems,
            cleaned=cleaned,
            norm_new=norm_new,
            norm_cat=norm_cat,
            clean_rep=clean_rep,
            allow_reenable=allow_reenable,
            max_items=MAX_PROJECT_MEMORIES,
        )
        if mut_status == "duplicate":
            if replaced_in_target:
                c_settings["memories"] = memories
                fresh_canvas.settings = c_settings
                flag_modified(fresh_canvas, "settings")
                await db.commit()
            elif is_pg:
                await db.commit()
            return await _finalize_duplicate_replace()
        if mut_status == "paused_duplicate":
            if is_pg:
                await db.commit()
            return {"paused_duplicate": True, "scope": effective_scope, "effective_scope": effective_scope}

        c_settings["memories"] = memories
        fresh_canvas.settings = c_settings
        flag_modified(fresh_canvas, "settings")
        await db.commit()

    if saved_item is None:
        return None

    if clean_rep and not replaced_in_target:
        await remove_memory_id_across_scopes(
            db,
            replaces_id=clean_rep,
            exclude_scope=effective_scope,
            canvas=canvas,
            requester_user_id=requester_user_id,
        )

    if canvas is not None:
        try:
            await publish_canvas_event(
                canvas.id,
                CanvasEvent(
                    type="memory.saved",
                    canvas_id=canvas.id,
                    run_id=run_id,
                    thread_id=thread_id,
                    data={
                        "memory": saved_item,
                        "scope": effective_scope,
                        "folder_id": folder_id_val,
                        "user_id": requester_user_id,
                        **({"replaced_id": clean_rep} if clean_rep else {}),
                    },
                ),
            )
        except Exception:
            pass

    return {
        **saved_item,
        "memory": saved_item,
        "effective_scope": effective_scope,
        "fallback_note": fallback_note,
        "fallback_reason": fallback_reason,
        "folder_id": folder_id_val,
        "replaced_id": clean_rep,
    }


async def persist_semantic_project_memory(
    db: AsyncSession,
    canvas: Canvas | None,
    *,
    run_id: str,
    thread_id: str | None,
    memory_text: str | None,
    replaces_id: str | None = None,
) -> dict[str, Any] | None:
    """Deduplicate, optionally replace a conflicting rule (`replaces_id`), and save to `canvas.settings['memories']`."""
    res = await persist_scoped_memory(
        db,
        canvas,
        run_id=run_id,
        thread_id=thread_id,
        memory_text=memory_text,
        scope="canvas",
        category="general",
        replaces_id=replaces_id,
    )
    if res is None or res.get("paused_duplicate") or res.get("duplicate_replaced"):
        return None
    return res["memory"]
