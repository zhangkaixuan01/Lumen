"""Mutable state for exactly one transactional pass over the canvas operation list."""

from __future__ import annotations

import copy
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.agents.aliases import is_group_node
from app.agents.character_cards import (
    match_character_cards_in_prompt,
)
from app.agents.deps import AgentDeps
from app.agents.execution_scope import ExecutionScope, current_scope, filter_turn_cards
from app.agents.ops.batch_rules import _resolve_split_grid_refs
from app.agents.ops.event_snapshots import _edge_snapshot, _node_snapshot
from app.agents.ops.insertion import reserve_derived_space
from app.agents.ops.serializers import VALID_MODALITIES, _check_node_writable
from app.agents.ops.source_urls import _extract_create_node_raw_url
from app.agents.ops.spatial import (
    _find_containing_group,
    _recompute_group_bounds,
)
from app.core.canvas_values import _as_str_list
from app.core.events import CanvasEvent
from app.core.user_credentials import assert_registry_can_generate
from app.models.base import generate_id
from app.models.canvas import Canvas, CanvasEdge, CanvasNode


@dataclass(slots=True, kw_only=True)
class BatchContext:
    deps: AgentDeps
    canvas: Canvas
    all_nodes: list[CanvasNode]
    all_edges: list[CanvasEdge]
    by_id: dict[str, CanvasNode]
    edge_by_id: dict[str, CanvasEdge]
    is_pg: bool
    stage_b_uploaded_keys: list[str]
    preflight_remote_urls: dict[str, bool]
    staged_media: dict[int, dict[str, Any]]
    comment_tasks: dict[str, Any] = field(default_factory=dict)
    upserted_nodes: dict[str, CanvasNode] = field(default_factory=dict)
    upserted_edges: dict[str, CanvasEdge] = field(default_factory=dict)
    removed_node_ids: set[str] = field(default_factory=set)
    removed_edge_ids: set[str] = field(default_factory=set)
    touched_node_ids: list[str] = field(default_factory=list)
    results_lines: list[str] = field(default_factory=list)
    new_confirmations: list[dict[str, Any]] = field(default_factory=list)
    new_changeset_entries: list[dict[str, Any]] = field(default_factory=list)
    recorded_group_snapshots: set[str] = field(default_factory=set)
    recorded_push_node_snapshots: set[str] = field(default_factory=set)
    summary_tags: list[str] = field(default_factory=list)
    renamed_canvas_title: str | None = None
    deferred_sse_events: list[tuple[str, CanvasEvent]] = field(default_factory=list)
    deferred_preview_zadd_keys: list[str] = field(default_factory=list)
    unused_stage_b_keys: list[str] = field(default_factory=list)
    created_ids_by_op: dict[int, list[str]] = field(default_factory=lambda: defaultdict(list))
    touched_character_cards: bool = False
    folder_bible_pb_loaded: bool = False
    folder_bible_pb_cache: dict[str, Any] | None = None
    folder_char_cards_loaded: bool = False
    folder_char_cards_cache: list[dict[str, Any]] = field(default_factory=list)
    team_ids: set[str] | None = None
    team_ids_loaded: bool = False
    create_counts: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    incoming_sources_by_target: dict[str, list[tuple[int, str]]] = field(default_factory=lambda: defaultdict(list))
    planned_modality_by_ref: dict[str, str] = field(default_factory=dict)
    explicitly_positioned_nids: set[str] = field(default_factory=set)
    changed_discussions: set[str] = field(default_factory=set)
    locked_group_ids: set[str] = field(default_factory=set)
    outside_group_ids: set[str] = field(default_factory=set)
    created_node_ids: set[str] = field(default_factory=set)
    creates_video: bool = False

    @property
    def db(self) -> AsyncSession:
        return self.deps.db

    async def read_group_locks(self) -> None:
        # Synchronous placement handlers share one lock read across all derived cards.
        group_ids = [n.id for n in self.all_nodes if is_group_node(n)]
        if group_ids:
            from app.core.redis import is_nodes_locked_batch

            self.locked_group_ids = await is_nodes_locked_batch(group_ids, default_on_error=True)

    def record_committed_changes(self, tool_call_id: str | None) -> None:
        """Capture post-commit versions and discussion receipts only for durable edits."""
        from app.agents.comment_review import remember_edits
        from app.agents.ops.changeset import new_changeset_entry_id

        deps, by_id = self.deps, self.by_id
        # Record unique `entry_id` + post-commit `updated_at` & `version` on ALL touched changeset entries
        for entry in self.new_changeset_entries:
            if not entry.get("entry_id"):
                entry["entry_id"] = new_changeset_entry_id()
            edge = self.upserted_edges.get(entry.get("edge_id"))
            if edge is not None and entry.get("kind") in ("create_edge", "update_edge"):
                entry["after_edge"] = _edge_snapshot(edge)
            nid = entry.get("node_id")
            if entry.get("kind") == "create_node" and nid in self.outside_group_ids:
                entry["outside_group"] = True
            if nid and nid in by_id and nid not in self.removed_node_ids:
                nd = by_id[nid]
                entry["after_updated_at"] = nd.updated_at.isoformat() if nd.updated_at else ""
                entry["after_version"] = int(nd.version or 1)
                tl_after = (nd.config or {}).get("timeline_spec") if isinstance(nd.config, dict) else None
                if (
                    isinstance(tl_after, dict)
                    and isinstance(tl_after.get("revision"), (int, float))
                    and not isinstance(tl_after.get("revision"), bool)
                ):
                    entry["after_timeline_revision"] = int(tl_after["revision"])
            elif entry.get("kind") == "layout":
                for pos in list(entry.get("before_positions") or []):
                    lnid = str(pos.get("node_id") or "")
                    if lnid and lnid in by_id and lnid not in self.removed_node_ids:
                        nd = by_id[lnid]
                        if (nd.position_x, nd.position_y) == (pos.get("x"), pos.get("y")):
                            pos["unchanged"] = True
                        pos["after_updated_at"] = nd.updated_at.isoformat() if nd.updated_at else ""
                        pos["after_version"] = int(nd.version or 1)
            if tool_call_id:
                entry["tool_call_id"] = tool_call_id
        remember_edits(self)
        deps.changeset.extend(self.new_changeset_entries)
        # Reply and resolve can arrive in separate tool calls. Annotate only an actual committed reply.
        for cid in self.changed_discussions:
            for change in reversed(deps.changeset[deps.comment_baselines[cid]["changes"] :]):
                if change.get("comment_id") == cid and change.get("action") == "reply":
                    change["discussion_changed"] = True
                    break

    def validate_scope(self, scope: ExecutionScope) -> None:
        """Check actual graph changes, including implicit edges created by operations."""
        protected = scope.excluded | scope.references
        if protected:
            # A reference may feed another node, but its own inputs are read-only.
            changed_edges = [
                *self.upserted_edges.values(),
                *(self.edge_by_id[eid] for eid in self.removed_edge_ids if eid in self.edge_by_id),
            ]
            if any(edge.target_node_id in protected for edge in changed_edges):
                raise ValueError("不能修改只读参考或排除对象的输入连线。")
        blocked_sources = scope.excluded | scope.descriptive
        if any(e.source_node_id in blocked_sources for e in self.upserted_edges.values()):
            raise ValueError("不能将排除对象或仅借用描述的素材连接为输入。")
        if protected.intersection(self.upserted_nodes.keys() | self.removed_node_ids):
            raise ValueError("本批改变了仅供参考或被排除的对象，请只提交已授权的修改。")

    def record_op_node(self, op_idx: int, nid: str) -> None:
        if nid not in self.created_ids_by_op[op_idx]:
            self.created_ids_by_op[op_idx].append(nid)

    async def get_character_cards(
        self,
    ) -> list[dict[str, Any]]:
        from app.agents.character_cards import merge_character_cards

        fallback_cc = [dict(c) for c in list(getattr(self.deps, "character_cards", None) or []) if isinstance(c, dict)]
        if self.canvas.folder_id and (not self.folder_char_cards_loaded or self.touched_character_cards):
            self.folder_char_cards_loaded = True
            from app.models.folder import CanvasFolder

            fld_cc = await self.db.get(CanvasFolder, self.canvas.folder_id)
            self.folder_char_cards_cache = (
                [dict(c) for c in list((fld_cc.settings or {}).get("character_cards") or []) if isinstance(c, dict)]
                if fld_cc is not None
                else []
            )
        canvas_cc = [
            dict(c) for c in list((self.canvas.settings or {}).get("character_cards") or []) if isinstance(c, dict)
        ]
        merged_cc = merge_character_cards(self.folder_char_cards_cache, canvas_cc, include_scope=True)
        if (
            not merged_cc
            and fallback_cc
            and not self.touched_character_cards
            and "character_cards" not in (self.canvas.settings or {})
            and not self.folder_char_cards_cache
        ):
            return filter_turn_cards(self.deps, fallback_cc)
        return filter_turn_cards(self.deps, merged_cc)

    def normalize_explicit_character_ids_tokens(
        self,
        raw_tokens: list[str],
        cards_list: list[dict[str, Any]],
    ) -> list[str]:
        cards_by_id_m: dict[str, dict[str, Any]] = {}
        cards_by_name_m: dict[str, str] = {}
        alias_owners_m: dict[str, set[str]] = {}
        for c_it in cards_list:
            if not isinstance(c_it, dict):
                continue
            cid_s = str(c_it.get("id") or "").strip()
            cn_low = str(c_it.get("name") or "").strip().lstrip("@").strip().lower()
            if cid_s:
                cards_by_id_m[cid_s] = c_it
            if cid_s and cn_low and cn_low not in cards_by_name_m:
                cards_by_name_m[cn_low] = cid_s
            raw_al = c_it.get("aliases")
            if cid_s and isinstance(raw_al, (list, tuple)):
                for ra in raw_al:
                    al_l = re.sub(r"\s+", " ", str(ra or "").strip()).lstrip("@").strip().lower()
                    if al_l and al_l not in cards_by_name_m:
                        alias_owners_m.setdefault(al_l, set()).add(cid_s)
        for al_l, owners in alias_owners_m.items():
            if len(owners) == 1:
                cards_by_name_m[al_l] = next(iter(owners))

        def _norm_cid(tok_s: str) -> str:
            cl = re.sub(r"\s+", " ", tok_s.strip()).lstrip("@").strip()
            if cl in cards_by_id_m:
                return cl
            return cards_by_name_m.get(cl.lower(), cl)

        return list(dict.fromkeys(_norm_cid(t) for t in raw_tokens if str(t or "").strip()))

    def resolve_audio_op_character_ids(
        self,
        raw_op_d: dict[str, Any],
        params_d: dict[str, Any],
        prompt_s: str,
        cards_list: list[dict[str, Any]],
        *,
        multi_audio_batch: bool = False,
    ) -> list[str]:
        op_exp = self.normalize_explicit_character_ids_tokens(
            _as_str_list(raw_op_d.get("character_ids"))
            + _as_str_list(params_d.get("character_ids"))
            + _as_str_list(params_d.get("_explicit_character_ids")),
            cards_list,
        )
        turn_exp = self.normalize_explicit_character_ids_tokens(
            [str(c) for c in list(getattr(self.deps, "explicit_character_ids", None) or []) if str(c or "").strip()],
            cards_list,
        )
        aud_purp = str(params_d.get("purpose") or "").strip().lower()
        if aud_purp in ("music", "sfx", "bgm", "sound_effect"):
            return op_exp
        if not multi_audio_batch:
            return list(dict.fromkeys([*op_exp, *turn_exp]))
        if not turn_exp:
            return op_exp
        matched_ids_p = {
            str(c.get("id") or "").strip()
            for c in match_character_cards_in_prompt(prompt_s or "", cards_list, explicit_ids=[])
            if isinstance(c, dict) and str(c.get("id") or "").strip()
        }
        out_cids = list(op_exp)
        for tc in turn_exp:
            if tc not in out_cids and tc in matched_ids_p:
                out_cids.append(tc)
        return out_cids

    async def get_bible_default_ratio(
        self,
    ) -> str | None:
        from app.agents.character_cards import merge_production_bible

        c_pb = (self.canvas.settings or {}).get("production_bible")
        if self.canvas.folder_id and not self.folder_bible_pb_loaded:
            self.folder_bible_pb_loaded = True
            from app.models.folder import CanvasFolder

            fld_pb = await self.db.get(CanvasFolder, self.canvas.folder_id)
            if fld_pb is not None:
                raw_f_pb = (fld_pb.settings or {}).get("production_bible")
                self.folder_bible_pb_cache = copy.deepcopy(raw_f_pb) if isinstance(raw_f_pb, dict) else None
        eff_pb = merge_production_bible(
            self.folder_bible_pb_cache if self.canvas.folder_id else None,
            c_pb if isinstance(c_pb, dict) else None,
        )
        if isinstance(eff_pb, dict):
            r_eff = str(eff_pb.get("default_ratio") or "").strip()
            return r_eff or None
        return None

    def touch(self, nid: str) -> None:
        if nid not in self.touched_node_ids:
            self.touched_node_ids.append(nid)

    def resolve_node(self, token: str | None) -> CanvasNode | None:
        nid = self.deps.aliases.resolve(token, preferred_ids=self.deps.selected_node_ids or None)
        if not nid or nid in self.removed_node_ids or nid in current_scope(self.deps).excluded:
            return None
        return self.by_id.get(nid)

    def record_group_before_once(self, grp: CanvasNode) -> None:
        if grp.id not in self.recorded_group_snapshots:
            self.recorded_group_snapshots.add(grp.id)
            self.new_changeset_entries.append(
                {
                    "kind": "update_group",
                    "node_id": grp.id,
                    "title": grp.title,
                    "before": _node_snapshot(grp),
                }
            )

    def record_pushed_entity_before_once(self, pnd: CanvasNode) -> None:
        if is_group_node(pnd):
            self.record_group_before_once(pnd)
        elif pnd.id not in self.recorded_push_node_snapshots:
            self.recorded_push_node_snapshots.add(pnd.id)
            self.new_changeset_entries.append(
                {
                    "kind": "move_node",
                    "node_id": pnd.id,
                    "title": pnd.title,
                    "before": _node_snapshot(pnd),
                }
            )

    def sync_group_bounds(self, grp: CanvasNode) -> None:
        # An implicit boundary refresh never grants permission to move other objects.
        self.record_group_before_once(grp)
        _recompute_group_bounds(grp, self.by_id, push_apart=False, removed_ids=self.removed_node_ids)
        self.upserted_nodes[grp.id] = grp

    def auto_enroll_derived_node(
        self,
        anchor_src: CanvasNode | None,
        derived_nd: CanvasNode,
        placement: str | None,
    ) -> None:
        """Auto-enroll branched/derived node into `anchor_src`'s group unless `placement == 'outside_group'`."""
        pl = (placement or "").strip().lower()
        if pl == "outside_group" or anchor_src is None or is_group_node(derived_nd):
            return
        parent_grp: CanvasNode | None = None
        if is_group_node(anchor_src):
            if pl in ("in_group", ""):
                parent_grp = anchor_src
        elif pl in ("", "right_of", "below", "left_of", "above"):
            parent_grp = _find_containing_group(anchor_src.id, self.all_nodes, self.removed_node_ids)

        if parent_grp is not None and parent_grp.id not in self.removed_node_ids:
            scope = current_scope(self.deps)
            cfg = dict(parent_grp.config or {})
            members = list(cfg.get("member_node_ids") or [])
            if derived_nd.id in members:
                return
            bounds = reserve_derived_space(
                parent_grp,
                derived_nd,
                [n for n in self.all_nodes if n.id not in self.removed_node_ids],
                allow_join=not cfg.get("locked")
                and parent_grp.status not in ("queued", "planning", "generating")
                and parent_grp.id not in self.locked_group_ids
                and parent_grp.id not in self.deps.active_node_ids
                and parent_grp.id not in scope.excluded | scope.references,
            )
            if bounds is None:
                self.outside_group_ids.add(derived_nd.id)
                self.results_lines.append(
                    f"分组受保护或附近空间不足，「{derived_nd.title}」已在组外就近放置，可手动整理。"
                )
                return
            self.record_group_before_once(parent_grp)
            parent_grp.config = {**cfg, "member_node_ids": [*members, derived_nd.id]}
            flag_modified(parent_grp, "config")
            parent_grp.position_x, parent_grp.position_y, parent_grp.width, parent_grp.height = bounds
            self.upserted_nodes[parent_grp.id] = parent_grp

    def enqueue_comments_sse(self, comments: list[dict[str, Any]]) -> None:
        self.deferred_sse_events = [
            ev_pair for ev_pair in self.deferred_sse_events if ev_pair[1].type != "canvas.comments.updated"
        ]
        self.deferred_sse_events.append(
            (
                self.deps.canvas_id,
                CanvasEvent(
                    type="canvas.comments.updated",
                    canvas_id=self.deps.canvas_id,
                    run_id=self.deps.run_id or None,
                    thread_id=self.deps.thread_id,
                    data={"items": comments},
                ),
            )
        )

    def create_edge_internal(
        self,
        src_id: str,
        dst_id: str,
        *,
        edge_meta: dict[str, Any] | None = None,
    ) -> CanvasEdge | None:
        if src_id == dst_id:
            return None
        dup = next(
            (
                e
                for e in self.all_edges
                if e.id not in self.removed_edge_ids and e.source_node_id == src_id and e.target_node_id == dst_id
            ),
            None,
        )
        if dup is not None:
            return dup
        ed = CanvasEdge(
            id=generate_id("edg"),
            canvas_id=self.deps.canvas_id,
            source_node_id=src_id,
            target_node_id=dst_id,
            edge_meta=dict(edge_meta or {}),
        )
        self.db.add(ed)
        self.all_edges.append(ed)
        self.edge_by_id[ed.id] = ed
        self.upserted_edges[ed.id] = ed
        self.new_changeset_entries.append({"kind": "create_edge", "edge_id": ed.id})
        return ed

    async def accessible_team_ids(
        self,
    ) -> set[str] | None:
        if not self.team_ids_loaded:
            self.team_ids_loaded = True
            if self.deps.requester_user_id:
                from app.services.library_ops import get_user_team_ids as get_user_accessible_team_ids

                self.team_ids = await get_user_accessible_team_ids(self.db, self.deps.requester_user_id)
        return self.team_ids

    async def clear_stale_slot_frame_url_if_matching(
        self,
        src_nd: CanvasNode,
        dst_nd: CanvasNode,
        removed_slot: str | None,
    ) -> None:
        if removed_slot not in ("first_frame", "last_frame"):
            return
        if await _check_node_writable(dst_nd, self.deps) is not None:
            return
        src_out = dict(src_nd.output or {})
        cand_urls: set[str] = set()
        for k_u in ("url", "last_frame_url", "thumbnail_url"):
            u_val = str(src_out.get(k_u) or "").strip()
            if u_val:
                cand_urls.add(u_val)
        for v_item in list(src_out.get("versions") or []):
            if isinstance(v_item, dict):
                for k_u in ("url", "last_frame_url", "thumbnail_url"):
                    u_val = str(v_item.get(k_u) or "").strip()
                    if u_val:
                        cand_urls.add(u_val)
        if not cand_urls:
            return
        dcfg = dict(dst_nd.config or {})
        dparams = dict(dcfg.get("params") or {})
        pkey = "first_frame_url" if removed_slot == "first_frame" else "last_frame_url"
        cur_val = str(dparams.get(pkey) or "").strip()
        if not cur_val or cur_val not in cand_urls:
            return
        dst_before = _node_snapshot(dst_nd)
        dparams.pop(pkey, None)
        dcfg["params"] = dparams
        dst_nd.config = dcfg
        flag_modified(dst_nd, "config")
        self.upserted_nodes[dst_nd.id] = dst_nd
        self.touch(dst_nd.id)
        self.new_changeset_entries.append(
            {
                "kind": "update_node",
                "node_id": dst_nd.id,
                "title": dst_nd.title,
                "before": dst_before,
            }
        )

    def normalize_node_ref_token(self, raw_tok: str | None) -> str:
        if not raw_tok:
            return ""
        raw_clean = str(raw_tok).strip()
        return raw_clean.strip("[]「」【】\"'“”‘’").lstrip("@").strip("[]「」【】\"'“”‘’").strip()

    def index_planned_ref(self, raw_ref_val: Any, mod_val: str) -> None:
        norm_r = self.normalize_node_ref_token(str(raw_ref_val or ""))
        if norm_r and mod_val in VALID_MODALITIES:
            self.planned_modality_by_ref[norm_r] = mod_val

    def build_unconfigured_model_warning(
        self,
        mod_name: str,
        resolved_model_spec: str | None,
        is_auto_m: bool,
    ) -> str:
        if self.deps.allow_sandbox or is_auto_m or not resolved_model_spec:
            return ""
        if mod_name not in ("image", "video", "audio"):
            return ""
        m_set_chk = getattr(getattr(self.deps, "models", None), "settings", None)
        if m_set_chk is None:
            return ""
        has_any_media_key = bool(
            getattr(m_set_chk, "volcengine_ark_api_key", "")
            or getattr(m_set_chk, "dashscope_api_key", "")
            or getattr(m_set_chk, "minimax_api_key", "")
            or getattr(m_set_chk, "kling_api_key", "")
            or (getattr(m_set_chk, "kling_access_key", "") and getattr(m_set_chk, "kling_secret_key", ""))
            or getattr(m_set_chk, "volcengine_speech_api_key", "")
            or (
                getattr(m_set_chk, "volcengine_speech_app_id", "")
                and getattr(m_set_chk, "volcengine_speech_access_token", "")
            )
        )
        if not has_any_media_key:
            return ""
        try:
            assert_registry_can_generate(
                self.deps.models,
                modality=mod_name,
                requires_agent=False,
                model_spec=resolved_model_spec,
            )
        except RuntimeError as exc:
            return (
                f"（⚠️ 注意：{exc}；当前账号无法直接执行该模型生成，"
                "请改用已配置引擎或仅通过 suggest_replies 提示用户配置）"
            )
        return ""

    def plan_references(self, executable_ops: list[dict[str, Any]]) -> None:
        for pre_idx, pre_op in enumerate(executable_ops):
            if not isinstance(pre_op, dict):
                continue
            pre_name = str(pre_op.get("op") or pre_op.get("type") or "").strip().lower()
            s_pre = self.staged_media.get(pre_idx)
            s_pre_failed = isinstance(s_pre, dict) and s_pre.get("ok") is False
            if pre_name == "create_node":
                pre_mod = str(pre_op.get("node_type") or pre_op.get("modality") or "text").strip().lower()
                if pre_mod in VALID_MODALITIES:
                    self.index_planned_ref(pre_op.get("ref"), pre_mod)
                    if pre_op.get("attachment_index") is None and not _extract_create_node_raw_url(pre_op):
                        self.create_counts[pre_mod] += 1
            elif pre_name == "audio_clip" and not s_pre_failed:
                mode_ac_pre = str((s_pre or {}).get("mode") or pre_op.get("mode") or "").strip().lower()
                self.index_planned_ref(
                    pre_op.get("ref"),
                    "text" if mode_ac_pre == "extract_subtitles" else "audio",
                )
            elif pre_name == "video_clip" and not s_pre_failed:
                mode_vc_pre = str((s_pre or {}).get("mode") or pre_op.get("mode") or "").strip().lower()
                vc_mod_pre = "audio" if mode_vc_pre == "extract_audio" else "video"
                self.index_planned_ref(pre_op.get("ref"), vc_mod_pre)
                for r_vc_pre in _as_str_list(pre_op.get("refs")):
                    self.index_planned_ref(r_vc_pre, vc_mod_pre)
            elif pre_name == "extract_video_frame" and not s_pre_failed:
                self.index_planned_ref(pre_op.get("ref"), "image")
            elif (
                pre_name
                in (
                    "image_process",
                    "image_studio_prompt",
                    "multi_angle",
                    "relight",
                    "erase",
                    "cutout",
                )
                and not s_pre_failed
            ):
                im_mode_pre = str((s_pre or {}).get("mode") or pre_op.get("mode") or "").strip().lower()
                if pre_name == "image_process" and im_mode_pre == "split_grid":
                    tile_refs_pre, _ = _resolve_split_grid_refs(
                        str(pre_op.get("ref") or "").strip() or None,
                        _as_str_list(pre_op.get("refs")),
                        str(pre_op.get("group_ref") or "").strip() or None,
                    )
                    for tr_pre in tile_refs_pre:
                        if tr_pre:
                            self.index_planned_ref(tr_pre, "image")
                else:
                    self.index_planned_ref(pre_op.get("ref"), "image")
                    for r_ip_pre in _as_str_list(pre_op.get("refs")):
                        self.index_planned_ref(r_ip_pre, "image")
            elif pre_name == "extend_video" and not s_pre_failed:
                self.index_planned_ref(pre_op.get("ref"), "video")
                self.index_planned_ref(pre_op.get("frame_ref"), "image")
            elif pre_name == "export_rough_cut" and not s_pre_failed:
                self.index_planned_ref(pre_op.get("ref"), "video")
            elif pre_name == "connect":
                raw_pre_src = str(pre_op.get("source") or "")
                raw_pre_dst = str(pre_op.get("target") or "")
                norm_src = self.normalize_node_ref_token(raw_pre_src) or raw_pre_src.strip()
                norm_dst = self.normalize_node_ref_token(raw_pre_dst) or raw_pre_dst.strip()
                if norm_src and norm_dst and norm_src != norm_dst:
                    self.incoming_sources_by_target[norm_dst].append((pre_idx, norm_src))
        self.creates_video = self.create_counts.get("video", 0) > 0
