"""Transactional canvas operations: library ops. The caller owns commit and publication."""

from __future__ import annotations

from typing import Any

from app.agents.ops.batch_context import BatchContext
from app.agents.ops.batch_rules import _format_missing_node_hint
from app.agents.ops.library_handlers import (
    handle_delete_assets,
    handle_delete_character_card,
    handle_delete_templates,
    handle_manage_asset_folder,
    handle_save_to_assets,
    handle_update_asset,
    handle_update_template,
)


async def dispatch_save_to_assets(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    await handle_save_to_assets(
        idx=idx,
        raw_op=raw_op,
        deps=batch.deps,
        db=batch.db,
        canvas=batch.canvas,
        resolve_node=batch.resolve_node,
        format_missing_hint=lambda tok: _format_missing_node_hint(
            tok, batch.all_nodes, batch.removed_node_ids, batch.deps.aliases, want_group=False
        ),
        results_lines=batch.results_lines,
        summary_tags=batch.summary_tags,
        new_changeset_entries=batch.new_changeset_entries,
        deferred_sse_events=batch.deferred_sse_events,
        stage_b_uploaded_keys=batch.stage_b_uploaded_keys,
    )


async def dispatch_update_asset(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    await handle_update_asset(
        idx=idx,
        raw_op=raw_op,
        deps=batch.deps,
        db=batch.db,
        canvas=batch.canvas,
        results_lines=batch.results_lines,
        summary_tags=batch.summary_tags,
        new_changeset_entries=batch.new_changeset_entries,
        deferred_sse_events=batch.deferred_sse_events,
    )


async def dispatch_manage_asset_folder(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    await handle_manage_asset_folder(
        idx=idx,
        raw_op=raw_op,
        deps=batch.deps,
        db=batch.db,
        canvas=batch.canvas,
        results_lines=batch.results_lines,
        summary_tags=batch.summary_tags,
        new_changeset_entries=batch.new_changeset_entries,
        deferred_sse_events=batch.deferred_sse_events,
    )


async def dispatch_delete_assets(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    await handle_delete_assets(
        idx=idx,
        raw_op=raw_op,
        deps=batch.deps,
        db=batch.db,
        results_lines=batch.results_lines,
        summary_tags=batch.summary_tags,
        new_confirmations=batch.new_confirmations,
    )


async def dispatch_delete_character_card(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    await handle_delete_character_card(
        idx=idx,
        raw_op=raw_op,
        deps=batch.deps,
        db=batch.db,
        canvas=batch.canvas,
        results_lines=batch.results_lines,
        summary_tags=batch.summary_tags,
        new_confirmations=batch.new_confirmations,
    )


async def dispatch_update_template(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    await handle_update_template(
        idx=idx,
        raw_op=raw_op,
        deps=batch.deps,
        db=batch.db,
        results_lines=batch.results_lines,
        summary_tags=batch.summary_tags,
        new_changeset_entries=batch.new_changeset_entries,
        deferred_sse_events=batch.deferred_sse_events,
    )


async def dispatch_delete_templates(batch: BatchContext, idx: int, raw_op: dict[str, Any]) -> None:
    await handle_delete_templates(
        idx=idx,
        raw_op=raw_op,
        deps=batch.deps,
        db=batch.db,
        results_lines=batch.results_lines,
        summary_tags=batch.summary_tags,
        new_confirmations=batch.new_confirmations,
    )
