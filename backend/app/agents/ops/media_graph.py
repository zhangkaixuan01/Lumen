"""Isolated, ordered preflight graph. References resolve through node IDs, never copied snapshots."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.agents.aliases import AliasRegistry, is_group_node
from app.agents.deps import AgentDeps
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.storage.auth import (
    extract_storage_object_key,
    is_internal_storage_url,
    is_storage_object_key_authorized,
    normalize_storage_object_key,
)

Spec = dict[str, Any]


def clone_spec(sp: dict[str, Any]) -> dict[str, Any]:
    cloned = dict(sp)
    raw_out = dict(sp.get("output") or {})
    raw_vers = raw_out.pop("versions", None)
    cloned_out = copy.deepcopy(raw_out)
    if raw_vers is not None:
        cloned_out["versions"] = raw_vers
    cloned["output"] = cloned_out
    cloned["config"] = copy.deepcopy(dict(sp.get("config") or {}))
    return cloned


def has_content(sp: dict[str, Any]) -> bool:
    if sp.get("is_group"):
        return False
    if sp.get("url") or sp.get("text") or sp.get("from_stage_b_ref"):
        return True
    if list((sp.get("output") or {}).get("versions") or []):
        return True
    return False


@dataclass(slots=True)
class MediaPlan:
    deps: AgentDeps
    canvas: Canvas
    aliases: AliasRegistry
    nodes: dict[str, Spec]
    edges: list[Spec]
    remote_urls: dict[str, bool]
    removed: set[str] = field(default_factory=set)
    jobs: dict[int, Spec] = field(default_factory=dict)
    results: dict[int, Spec] = field(default_factory=dict)
    _team_ids: set[str] | None = None
    _teams_loaded: bool = False
    _asr_models: Any = None
    _asr_loaded: bool = False

    async def accessible_teams(self) -> set[str] | None:
        from app.services.library_ops import get_user_team_ids

        if not self._teams_loaded and self.deps.requester_user_id:
            self._team_ids = await get_user_team_ids(self.deps.db, self.deps.requester_user_id)
            self._teams_loaded = True
        return self._team_ids

    async def asr_models(self, user_id: str) -> Any:
        from app.core.user_credentials import resolve_user_registry

        if not self._asr_loaded:
            try:
                models = await resolve_user_registry(self.deps.db, user_id)
                if models.settings.volcengine_ark_api_key:
                    self._asr_models = models
            except Exception:
                self._asr_models = None
            self._asr_loaded = True
        return self._asr_models

    def register(self, vspec: Spec, *, ref: str | None = None) -> None:
        vid = str(vspec["id"])
        self.nodes[vid] = vspec
        if vid not in self.aliases.id_to_alias:
            self.aliases.id_to_alias[vid] = vid
            self.aliases.alias_to_id[vid] = vid
            self.aliases.node_order.append(vid)
        self.aliases.id_to_title[vid] = str(vspec.get("title") or vspec.get("node_type") or "").strip()
        vspec["ref"] = ref.strip() if ref and ref.strip() else None
        self.aliases.bind_ref(ref, vid)

    def resolve(self, token: str | None) -> Spec | None:
        if not token:
            return None
        nid = self.aliases.resolve(token, preferred_ids=self.deps.selected_node_ids or None)
        return self.nodes.get(nid) if nid and nid not in self.removed else None

    def remove(self, rid: str) -> None:
        self.removed.add(rid)
        self.nodes.pop(rid, None)
        self.aliases.unregister_node(rid)
        for key, group in list(self.nodes.items()):
            if not group.get("is_group"):
                continue
            members = (group.get("config") or {}).get("member_node_ids") or []
            if rid in members:
                updated = clone_spec(group)
                updated["config"]["member_node_ids"] = [str(m) for m in members if str(m) != rid]
                self.nodes[key] = updated
        self.edges = [edge for edge in self.edges if rid not in (edge["source_node_id"], edge["target_node_id"])]

    async def authorize_url(
        self,
        url: str,
        object_key: str | None,
        auth_node: Any,
    ) -> str | None:
        deps, canvas, db = self.deps, self.canvas, self.deps.db
        _ = auth_node
        clean_u = str(url or "").strip()
        raw_ok = str(object_key or "").strip() if object_key is not None else ""
        is_int_u = bool(clean_u and is_internal_storage_url(clean_u, storage=deps.storage))
        if not raw_ok and not is_int_u:
            return None

        cands: list[str] = []
        if raw_ok:
            norm_ok = extract_storage_object_key(object_key=raw_ok, storage=deps.storage)
            if norm_ok is None:
                return "拒绝越界或非法存储路径访问"
            cands.append(norm_ok)
        if is_int_u:
            norm_u = extract_storage_object_key(clean_u, storage=deps.storage)
            if norm_u is None:
                return "拒绝越界或非法内部存储链接"
            cands.append(norm_u)

        local_root: Path | None = getattr(deps.storage, "root", None)
        root_resolved = local_root.resolve() if local_root is not None else None
        is_unowned_canvas = bool(not canvas.user_id and not canvas.team_id)
        allow_anon_same = bool(deps.requester_user_id is None or is_unowned_canvas)
        for cand_key in dict.fromkeys(cands):
            if normalize_storage_object_key(cand_key) is None:
                return "拒绝越界存储路径访问"
            if root_resolved is not None:
                if hasattr(deps.storage, "_resolve_safe_path"):
                    try:
                        deps.storage._resolve_safe_path(cand_key)  # type: ignore[attr-defined]
                    except ValueError:
                        return "拒绝越界存储路径访问"
                else:
                    try:
                        (root_resolved / cand_key).resolve().relative_to(root_resolved)
                    except ValueError:
                        return "拒绝越界存储路径访问"
            eff_req_uid = (
                None
                if (cand_key.lower().startswith(f"canvas/{deps.canvas_id.lower()}/") and is_unowned_canvas)
                else deps.requester_user_id
            )
            allowed = await is_storage_object_key_authorized(
                cand_key,
                db=db,
                requester_user_id=eff_req_uid,
                canvas_id=deps.canvas_id,
                allow_unauthenticated_same_canvas=allow_anon_same,
            )
            if not allowed:
                return "无权访问目标节点的本地媒体文件"
        return None

    async def authorize(
        self,
        sp: dict[str, Any],
        *,
        check_last_frame: bool = False,
    ) -> str | None:
        if sp.get("from_stage_b_ref"):
            return None
        auth_nd = sp.get("auth_orm_node") or sp.get("orm_node")
        err = await self.authorize_url(
            str(sp.get("url") or ""),
            sp.get("object_key"),
            auth_nd,
        )
        if err:
            return err
        if check_last_frame and sp.get("last_frame_url"):
            lf_err = await self.authorize_url(
                str(sp.get("last_frame_url") or ""),
                None,
                auth_nd,
            )
            if lf_err:
                return lf_err
        return None


async def load_plan(deps: AgentDeps, remote_urls: dict[str, bool]) -> MediaPlan | None:
    db = deps.db
    canvas = await db.scalar(
        select(Canvas).where(Canvas.id == deps.canvas_id).execution_options(populate_existing=True)
    )
    if canvas is None:
        return None

    stage_a_nodes = list(
        (
            await db.scalars(
                select(CanvasNode)
                .execution_options(populate_existing=True)
                .where(CanvasNode.canvas_id == deps.canvas_id)
                .order_by(CanvasNode.created_at.asc(), CanvasNode.id.asc())
            )
        ).all()
    )
    stage_a_edges = list(
        (
            await db.scalars(
                select(CanvasEdge)
                .where(CanvasEdge.canvas_id == deps.canvas_id)
                .execution_options(populate_existing=True)
            )
        ).all()
    )

    from app.agents.execution_scope import current_scope

    excluded = current_scope(deps).excluded
    if excluded:
        stage_a_nodes = [node for node in stage_a_nodes if node.id not in excluded]
        stage_a_edges = [e for e in stage_a_edges if not excluded.intersection((e.source_node_id, e.target_node_id))]
    sim_aliases = AliasRegistry()
    sim_aliases.restore(deps.aliases.snapshot())
    for nd in stage_a_nodes:
        sim_aliases.register_node(nd)

    # Lightweight read-only views of nodes & edges in Stage A; only `_clone_vspec` copies nodes actually
    # referenced/mutated by ops (avoiding O(N_canvas) deep copies of multi-version `output` arrays!).
    virtual_nodes: dict[str, dict[str, Any]] = {}
    for nd in stage_a_nodes:
        out_d = nd.output if isinstance(nd.output, dict) else {}
        cfg_d = nd.config if isinstance(nd.config, dict) else {}
        virtual_nodes[nd.id] = {
            "id": nd.id,
            "ref": None,
            "from_stage_b_ref": None,
            "from_stage_b_tl_ref": None,
            "source_op_idx": None,
            "source_sub_idx": 0,
            "node_type": nd.node_type,
            "status": str(nd.status or "idle"),
            "title": nd.title or nd.node_type,
            "is_group": is_group_node(nd),
            "position_x": float(nd.position_x),
            "position_y": float(nd.position_y),
            "url": str(out_d.get("url") or "").strip(),
            "object_key": str(out_d.get("object_key") or "").strip() or None,
            "mime_type": str(out_d.get("mime_type") or "").strip(),
            "last_frame_url": str(out_d.get("last_frame_url") or "").strip(),
            "text": str(out_d.get("text") or "").strip(),
            "transcript": str(out_d.get("transcript") or "").strip(),
            "prompt": str(cfg_d.get("prompt") or "").strip(),
            "output": out_d,
            "config": cfg_d,
            "orm_node": nd,
            "auth_orm_node": nd,
        }

    sim_edges: list[dict[str, Any]] = [
        {
            "id": e.id,
            "source_node_id": e.source_node_id,
            "target_node_id": e.target_node_id,
            "edge_meta": dict(e.edge_meta or {}),
        }
        for e in stage_a_edges
    ]

    return MediaPlan(deps, canvas, sim_aliases, virtual_nodes, sim_edges, remote_urls)
