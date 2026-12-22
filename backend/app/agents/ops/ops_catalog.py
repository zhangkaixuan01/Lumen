"""Canonical catalog of all supported `canvas_ops` operations & AST parity scanner.

Because the `canvas_ops` tool accepts `ops: list[dict[str, Any]]`, PydanticAI's JSON Schema
reflection alone cannot detect newly added, removed, or renamed `op_name` branches inside
`batch_executor.py`. This module is the single authoritative catalog hashed into
`AgentSpecVersion` and validated against `batch_executor.py` via AST in unit tests.
"""

from __future__ import annotations

import ast
from pathlib import Path

CANVAS_OPS_CATALOG: tuple[str, ...] = (
    "add_comment",
    "apply_template",
    "audio_clip",
    "auto_layout",
    "connect",
    "create_node",
    "cutout",
    "delete_assets",
    "delete_character_card",
    "delete_nodes",
    "delete_templates",
    "disconnect",
    "duplicate_node",
    "edit_timeline",
    "erase",
    "export_rough_cut",
    "extend_video",
    "extract_video_frame",
    "group",
    "image_process",
    "image_studio_prompt",
    "lock",
    "manage_asset_folder",
    "move_nodes",
    "multi_angle",
    "pin",
    "relight",
    "rename_canvas",
    "reopen_comment",
    "reply_comment",
    "resolve_comment",
    "save_template",
    "save_to_assets",
    "set_active_version",
    "split_version",
    "ungroup",
    "unlock",
    "update_asset",
    "update_group",
    "update_node",
    "update_template",
    "upsert_character_card",
    "upsert_production_bible",
    "video_breakdown",
    "video_clip",
)

CANVAS_OPS_SET: frozenset[str] = frozenset(CANVAS_OPS_CATALOG)

MEDIA_STUDIO_OPS: frozenset[str] = frozenset(
    {
        "video_clip",
        "video_breakdown",
        "extract_video_frame",
        "extend_video",
        "audio_clip",
        "image_process",
        "export_rough_cut",
        "edit_timeline",
    }
)

IMAGE_STUDIO_PROMPT_MODES: frozenset[str] = frozenset(
    {"multi_angle", "relight", "erase", "cutout", "outpaint"}
)

VALID_IMAGE_PROCESS_MODES: tuple[str, ...] = (
    "split_grid",
    "crop",
    "resize",
    "relight",
    "multi_angle",
    "erase",
    "cutout",
    "outpaint",
)

CANVAS_SETTINGS_OPS: frozenset[str] = frozenset(
    {
        "rename_canvas",
        "add_comment",
        "resolve_comment",
        "reopen_comment",
        "reply_comment",
        "upsert_character_card",
        "delete_character_card",
        "upsert_production_bible",
        "apply_template",
    }
)

FOLDER_SETTINGS_OPS: frozenset[str] = frozenset(
    {
        "upsert_character_card",
        "delete_character_card",
        "upsert_production_bible",
        "save_template",
    }
)

DESTRUCTIVE_CONFIRM_OPS: frozenset[str] = frozenset(
    {
        "delete_nodes",
        "delete_assets",
        "delete_character_card",
        "delete_templates",
    }
)


def _extract_str_literals(
    expr: ast.AST,
    module_sets: dict[str, set[str]],
) -> set[str]:
    """Extract literal strings from a tuple/list/set/frozenset call or module constant."""
    out: set[str] = set()
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        out.add(expr.value)
    elif isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        for elt in expr.elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                out.add(elt.value)
    elif (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id in ("frozenset", "set", "tuple", "list")
        and expr.args
    ):
        out.update(_extract_str_literals(expr.args[0], module_sets))
    elif isinstance(expr, ast.Name) and expr.id in module_sets:
        out.update(module_sets[expr.id])
    return out


def extract_batch_executor_op_names(executor_path: Path | None = None) -> set[str]:
    """Parse `batch_executor.py` via AST and return all `op_name` branch values in `execute_canvas_ops_batch`."""
    target_path = executor_path or (Path(__file__).resolve().with_name("batch_executor.py"))
    source = target_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(target_path))

    # Index module-level constant string collections (seeded with ops_catalog constants so
    # single-source-of-truth imports in batch_executor.py resolve cleanly via AST).
    module_sets: dict[str, set[str]] = {
        "MEDIA_STUDIO_OPS": set(MEDIA_STUDIO_OPS),
        "IMAGE_STUDIO_PROMPT_MODES": set(IMAGE_STUDIO_PROMPT_MODES),
        "VALID_IMAGE_PROCESS_MODES": set(VALID_IMAGE_PROCESS_MODES),
        "CANVAS_SETTINGS_OPS": set(CANVAS_SETTINGS_OPS),
        "FOLDER_SETTINGS_OPS": set(FOLDER_SETTINGS_OPS),
        "DESTRUCTIVE_CONFIRM_OPS": set(DESTRUCTIVE_CONFIRM_OPS),
    }
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            vals = _extract_str_literals(stmt.value, module_sets)
            if vals:
                for tgt in stmt.targets:
                    if isinstance(tgt, ast.Name):
                        module_sets[tgt.id] = vals
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value:
            vals = _extract_str_literals(stmt.value, module_sets)
            if vals:
                module_sets[stmt.target.id] = vals

    exec_fn: ast.AsyncFunctionDef | ast.FunctionDef | None = None
    for stmt in tree.body:
        if isinstance(stmt, (ast.AsyncFunctionDef, ast.FunctionDef)) and stmt.name == "execute_canvas_ops_batch":
            exec_fn = stmt
            break
    if exec_fn is None:
        raise RuntimeError(f"`execute_canvas_ops_batch` not found in {target_path}")

    found_ops: set[str] = set()
    for node in ast.walk(exec_fn):
        if not isinstance(node, ast.Compare):
            continue
        # Normal orientation: `op_name == "create_node"` or `op_name in ("lock", "unlock")`
        if isinstance(node.left, ast.Name) and node.left.id == "op_name":
            for op, comparator in zip(node.ops, node.comparators, strict=False):
                if isinstance(op, ast.Eq):
                    if isinstance(comparator, ast.Constant) and isinstance(comparator.value, str):
                        found_ops.add(comparator.value)
                elif isinstance(op, ast.In):
                    found_ops.update(_extract_str_literals(comparator, module_sets))
        # Reversed orientation: `"create_node" == op_name`
        elif (
            isinstance(node.left, ast.Constant)
            and isinstance(node.left.value, str)
            and len(node.ops) == 1
            and isinstance(node.ops[0], ast.Eq)
            and len(node.comparators) == 1
            and isinstance(node.comparators[0], ast.Name)
            and node.comparators[0].id == "op_name"
        ):
            found_ops.add(node.left.value)

    return found_ops


__all__ = [
    "CANVAS_OPS_CATALOG",
    "CANVAS_OPS_SET",
    "CANVAS_SETTINGS_OPS",
    "DESTRUCTIVE_CONFIRM_OPS",
    "FOLDER_SETTINGS_OPS",
    "IMAGE_STUDIO_PROMPT_MODES",
    "MEDIA_STUDIO_OPS",
    "VALID_IMAGE_PROCESS_MODES",
    "extract_batch_executor_op_names",
]
