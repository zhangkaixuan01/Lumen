"""Reduce the run journal to a public receipt without exposing stored snapshots."""

from typing import Any


def summarize_changeset(changeset: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {
        "created": 0,
        "updated": 0,
        "deleted": 0,
        "connected": 0,
        "grouped": 0,
        "layout": 0,
        "generated": 0,
        "total": 0,
    }
    created_ids = {entry.get("node_id") for entry in changeset if entry.get("kind") == "create_node"}
    content_ids: set[str] = set()
    moved: set[str] = set()
    changed: set[str] = set()
    result_versions: dict[str, int] = {}
    discussions: set[str] = set()
    outside = 0
    for entry in changeset:
        kind = str(entry.get("kind") or "")
        node_id = entry.get("node_id")
        if (
            kind
            in (
                "create_node",
                "update_node",
                "move_node",
                "node_flag",
                "set_version",
                "create_group",
                "update_group",
            )
            and node_id
        ):
            changed.add(node_id)
        elif kind == "generate" and entry.get("completed") and node_id:
            changed.add(node_id)
        elif kind == "layout":
            changed.update(
                p["node_id"] for p in entry.get("before_positions") or [] if p.get("node_id") and not p.get("unchanged")
            )
        elif kind in ("delete_node", "delete_group"):
            changed.discard(node_id)
        elif kind == "comment" and entry.get("action") == "reply" and entry.get("discussion_changed"):
            discussions.add(entry["comment_id"])
        # CanvasNode.version defaults to 1 even on an empty card. Only report a
        # recorded version for a media write, never for a submission or a move.
        if node_id and (
            (kind == "generate" and entry.get("completed"))
            or kind == "set_version"
            or (kind == "update_node" and entry.get("bumped_media_version"))
        ):
            version = entry.get("after_version")
            if type(version) is int and version > 0:
                result_versions[node_id] = version
            else:
                result_versions.pop(node_id, None)
        elif kind == "delete_node":
            result_versions.pop(node_id, None)
        if kind == "create_node" and entry.get("outside_group"):
            outside += 1
        if kind in ("update_node", "set_version") and node_id and node_id not in created_ids:
            content_ids.add(node_id)
        if kind == "create_node":
            counts["created"] += 1
        elif kind == "move_node":
            if node_id and node_id not in created_ids:
                moved.add(node_id)
        elif kind in (
            "update_node",
            "set_version",
            "node_flag",
            "rename_canvas",
            "comment",
            "upsert_character_card",
            "upsert_production_bible",
            "save_template",
            "update_template",
            "create_asset",
            "update_asset",
            "manage_asset_folder",
        ):
            counts["updated"] += 1
        elif kind in (
            "delete_node",
            "delete_asset",
            "delete_template",
            "delete_character_card",
        ):
            counts["deleted"] += 1
        elif kind in ("create_edge", "delete_edge", "update_edge"):
            counts["connected"] += 1
        elif kind in ("create_group", "delete_group", "update_group"):
            counts["grouped"] += 1
        elif kind == "layout":
            counts["layout"] += 1
        elif kind == "generate":
            counts["generated"] += 1
        if kind:
            counts["total"] += 1
    counts["content"] = len(content_ids)
    counts["moved"] = len(moved)
    return {
        **counts,
        "changed_node_ids": sorted(changed),
        **({"changed_node_versions": result_versions} if result_versions else {}),
        "outside_group": outside,
        "discussion_updates": len(discussions),
    }
