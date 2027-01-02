"""Review completed generations and prepare the resumed agent turn."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.aliases import AliasRegistry
from app.agents.canvas_agent import _emit_step
from app.agents.character_cards import (
    match_character_cards_in_prompt,
)
from app.agents.context import (
    _format_assigned_comments_block,
    _format_pending_assigned_comments_reminder,
)
from app.agents.deps import AgentDeps
from app.agents.execution_scope import current_scope
from app.agents.perception import PerceptionBundle
from app.agents.result_review import (
    active_rows,
    batch_summary,
    cost_note,
    matches_receipt,
    record_evidence,
    review_nodes,
)
from app.agents.turn_intent import (
    TurnIntent,
    build_turn_intent_hint,
)
from app.core.delivery import file_summary
from app.core.media_receipt import content_key, derived_ids, output_problem
from app.core.media_versions import effective_version
from app.models.canvas import CanvasNode
from app.models.task import AgentRun, TaskItem
from app.orchestration.generation_outcomes import skipped_in_batch
from app.orchestration.session_context import (
    _build_model_override_wake_notice,
    _classify_drained_steer_probe_or_unsafe,
    _format_queued_steers_notes,
    _format_spatial_annotations,
)
from app.orchestration.session_recovery import _build_dynamic_cross_vendor_recovery_note
from app.providers import ModelRegistry
from app.providers.volcengine.client import is_portrait_privacy_error
from app.storage import StorageProvider


def _build_generation_critique_question(
    *,
    goal: str,
    done_nodes: list[CanvasNode],
    aliases: AliasRegistry,
    character_cards: list[dict[str, Any]],
    explicit_character_ids: list[str],
) -> str:
    """Build a modality-aware critique prompt for `generation_done` perception."""
    node_summaries: list[str] = []
    batch_nodes = done_nodes[:6]
    has_visual = any(dn.node_type in ("image", "video") for dn in batch_nodes)
    has_audio = any(dn.node_type == "audio" for dn in batch_nodes)
    has_video = any(dn.node_type == "video" for dn in batch_nodes)
    for dn in batch_nodes:
        al = aliases.alias_of(dn.id)
        p_txt = str((dn.config or {}).get("prompt") or (dn.output or {}).get("prompt") or "").strip()
        p_clip = p_txt.replace("\n", " ")[:140]
        node_summaries.append(f"- {al}「{dn.title}」({dn.node_type})" + (f" 目标提示词：{p_clip}" if p_clip else ""))

    if has_audio and not has_visual:
        return (
            f"请围绕用户目标「{(goal or '')[:220]}」对以下刚生成的音频进行审听质检：\n"
            + "\n".join(node_summaries)
            + "\n审听核查要点：\n"
            + "1. 台词与目标贴合度（逐字核对实际念出的内容是否与目标台词一致、有无吞字漏句；"
            "重点核查是否误把“参考音频/语气要求/重音落在/无配乐”等提示词指令也念了出来）；\n"
            + "2. 音色、情绪与语速节奏（说话人年龄性别质感、情绪张力、语速快慢及句间停顿是否自然匹配目标时长）；\n"
            + "3. 物理声学与首尾静音核查（清晰度、底噪杂音、有效人声真实起止秒数，以及尾部是否拖带异常长静音）。"
        )

    char_names: list[str] = []
    cid_set = set(explicit_character_ids)
    if cid_set and character_cards:
        for cc in character_cards:
            if isinstance(cc, dict) and str(cc.get("id") or "").strip() in cid_set:
                cname = str(cc.get("name") or "").strip().lstrip("@").strip()
                if cname and cname not in char_names:
                    char_names.append(cname)
    char_list_str = "、".join("@" + n for n in char_names[:6])
    char_clause = (
        f"2. `@角色` 一致性核查（重点核对 {char_list_str} 的五官、发型、服饰与关键特征是否一致无走样）；\n"
        if char_names
        else "2. 角色与风格一致性核查（如含人物或固定设定，核对前后特征是否稳定一致）；\n"
    )
    extra_clauses: list[str] = []
    next_idx = 4
    if has_video:
        extra_clauses.append(
            f"{next_idx}. 视频时间线与音画核查（检查动态流畅度、起止帧衔接、有无卡顿/闪烁/黑帧，"
            "以及人声/配乐/音效是否存在且与画面匹配）"
        )
        next_idx += 1
    if has_audio:
        extra_clauses.append(
            f"{next_idx}. 音频节点专项核查（逐字核对台词与目标是否一致、"
            "重点核查是否误把“参考音频/语气要求/重音落在/无配乐”等提示词指令也念了出来，"
            "以及音色情绪节奏、清晰度底噪与首尾静音是否正常）"
        )
    extra_suffix = ("\n" + "；\n".join(extra_clauses) + "。") if extra_clauses else ""
    return (
        f"请围绕用户目标「{(goal or '')[:220]}」对以下刚生成的媒体进行审片质检：\n"
        + "\n".join(node_summaries)
        + "\n审片核查要点：\n"
        + "1. 目标与提示词贴合度（主体、构图、景别、动作与画风是否准确还原预期）；\n"
        + char_clause
        + "3. 瑕疵与文字核查（是否存在畸形肢体、多指、人脸崩坏、乱码/错别字、水印或穿帮）；"
        + extra_suffix
    )


async def _summarize_completed_generations(
    deps: AgentDeps,
    t_rows: list[TaskItem],
) -> tuple[list[CanvasNode], list[str]]:
    """Build the wake-up report from fresh task results, including nodes absent from the initial graph."""
    wake_nodes_by_id = await review_nodes(deps, t_rows)
    done_nodes: list[CanvasNode] = []
    rep_lines: list[str] = []
    for tr in t_rows:
        nd = wake_nodes_by_id.get(str(tr.target_node_id)) if tr.target_node_id else None
        al = deps.aliases.alias_of(tr.target_node_id or "")
        tr_pl = dict(tr.result_payload or {})
        ov_notice = _build_model_override_wake_notice(tr_pl)
        if tr.status == "failed":
            if tr.target_node_id:
                deps.node_retry_counts[tr.target_node_id] = deps.node_retry_counts.get(tr.target_node_id, 0) + 1
            cnt = deps.node_retry_counts.get(tr.target_node_id or "", 1)
            cap_note = "（已达单节点重试上限 2 次，禁止继续重试）" if cnt >= 2 else ""
            err_low = (tr.error_message or "").lower()
            is_input_portrait_privacy = is_portrait_privacy_error(err_low, include_localized=True)
            is_output_safety = (not is_input_portrait_privacy) and any(
                k in err_low
                for k in (
                    "outputimagesensitivecontentdetected",
                    "outputvideosensitivecontentdetected",
                    "outputaudiosensitivecontentdetected",
                    "outputtextsensitivecontentdetected",
                    "deepfake",
                    "输出内容",
                    "生成结果",
                )
            )
            is_general_policy = (not is_input_portrait_privacy and not is_output_safety) and any(
                k in err_low
                for k in (
                    "policy",
                    "safety",
                    "sensitive",
                    "inputcontentblocked",
                    "content_filter",
                    "审核",
                    "违规",
                    "moderation",
                )
            )
            failed_mod_hint = nd.node_type if nd is not None else str(tr_pl.get("modality") or "video")
            failed_model_hint = str(
                ((nd.config or {}).get("model") if nd is not None else "") or tr_pl.get("model_spec") or ""
            )
            m_set_fail = getattr(deps.models, "settings", None)
            is_task_type_mismatch = (not is_input_portrait_privacy) and any(
                k in err_low for k in ("tasktypemismatch", "tasktypeconstraint")
            )
            is_quota_or_balance = (not is_input_portrait_privacy and not is_task_type_mismatch) and any(
                k in err_low
                for k in (
                    "insufficient",
                    "arrearage",
                    "余额不足",
                    "资源包不足",
                    "免费额度已用尽",
                    "额度不足",
                    "accountquotaexceeded",
                    "setlimitexceeded",
                    "(1008)",
                    "(1100)",
                    "(1101)",
                    "(1102)",
                )
            )
            is_timeout_or_congestion = (
                not is_input_portrait_privacy and not is_task_type_mismatch and not is_quota_or_balance
            ) and any(
                k in err_low
                for k in (
                    "轮询超时",
                    "vendorpollingtimeout",
                    "timed out",
                    "timeout",
                    "排队中任务数",
                    "admissionqueuefull",
                    "(1302)",
                    "(1303)",
                    "rate limit (1002)",
                )
            )
            if is_input_portrait_privacy:
                dyn_alt_note = _build_dynamic_cross_vendor_recovery_note(
                    m_set_fail,
                    modality=failed_mod_hint,
                    failed_model=failed_model_hint,
                    err_low=err_low,
                    reason_kind="portrait_privacy",
                )
                policy_note = (
                    "（输入素材触发火山方舟真人肖像/隐私白名单拒审 PrivacyInformation："
                    "不论外部实拍还是外部人脸派生的 Seedream I2I 图均会被拦，"
                    "改提示词或换首尾帧/参考槽位均无效，严禁同一模型重试！"
                    "止损红线：① 严禁删除已成功生成的高还原图片节点；"
                    "② 若用户要求保留原参考人物样貌，严禁擅自断线盲抽陌生人纯零图 T2I"
                    "（仅当用户同意改用全新虚拟角色时才可走纯零图 Seedream T2I 定妆路径）；"
                    "③ 请立即停止同模型重试，向用户清晰说明方舟仅放行同账号 30 天内"
                    "纯零图 T2I 原图或已认证 asset:// 资产，"
                    "并用 suggest_replies 提供当前账号立即可落地的替代方案："
                    "如 A. 保留原样貌用 Seedream I2I 出多张分镜图+配音音效+时间轴转场合成动态成片；"
                    "B. 保留五官穿搭特征转为 3D 萌偶/绘本动画风格关键帧进 Seedance；"
                    "C. 使用方舟已授权 asset:// 数字人资产或纯零图 Seedream 文生全新虚拟角色"
                    f"{dyn_alt_note}）"
                )
            elif is_task_type_mismatch:
                policy_note = _build_dynamic_cross_vendor_recovery_note(
                    m_set_fail,
                    modality=failed_mod_hint,
                    failed_model=failed_model_hint,
                    err_low=err_low,
                    reason_kind="task_type_mismatch",
                )
            elif is_quota_or_balance:
                policy_note = _build_dynamic_cross_vendor_recovery_note(
                    m_set_fail,
                    modality=failed_mod_hint,
                    failed_model=failed_model_hint,
                    err_low=err_low,
                    reason_kind="quota_or_balance",
                )
            elif is_output_safety:
                policy_note = (
                    "（生成输出内容触发安全审核拦截：可适当调整提示词表述、景别构图或动作后重试一次，"
                    "若仍未通过则直接向用户说明）"
                )
            elif is_general_policy:
                policy_note = (
                    "（内容审核未通过：请勿用相同提示词原样重试；若系输入素材违规请更换合规素材，"
                    "若系提示词/构图问题可微调表述后重试一次，或直接向用户说明）"
                )
            elif is_timeout_or_congestion:
                policy_note = _build_dynamic_cross_vendor_recovery_note(
                    m_set_fail,
                    modality=failed_mod_hint,
                    failed_model=failed_model_hint,
                    err_low=err_low,
                    reason_kind="timeout_or_congestion",
                )
            else:
                policy_note = ""
            from app.agents.rework import stop_on_failure

            if tr_pl.get("submission_uncertain"):
                policy_note = "供应商受理或结算待核实，请先核查原任务，禁止重发。"
            elif cnt >= 2 or stop_on_failure(deps.latest_user_text or deps.goal):
                policy_note = "请停止返工，说明原因和保留版本。"
            rep_lines.append(
                f"- [失败] {al}「{tr.title}」: {tr.error_message or '未知错误'}{ov_notice}{cap_note}{policy_note}"
            )
        elif tr.status == "completed":
            if nd is None or not matches_receipt(nd, tr) or output_problem(nd):
                rep_lines.append(
                    f"- [任务已返回] {al}「{tr.title}」当前内容已变更、不可用或缺少回执，不计本次成果。{ov_notice}"
                )
                continue
            if all(d.id != nd.id for d in done_nodes):
                done_nodes.append(nd)
            version = effective_version(nd.output or {}, nd.version)
            nd_out = dict(nd.output or {})
            landed = tr_pl.get("output") or {}
            keys = tr_pl.get("derived_content_keys") or {}
            valid_derived = {
                nid: child
                for nid in derived_ids(landed)
                if (child := wake_nodes_by_id.get(nid)) is not None
                and keys.get(nid) == content_key(child)
                and not output_problem(child)
            }
            if missing := len(derived_ids(landed)) - len(valid_derived):
                rep_lines.append(f"- {al} 有 {missing} 项派生结果不可用或版本待核对，不计本次成果。")
            for field in ("spawned_subtitle_node_id", "spawned_audio_derived_node_ids", "spawned_layer_node_ids"):
                nd_out[field] = landed.get(field) if isinstance(landed, dict) else None
            edit = nd_out.get("image_revision")
            if isinstance(edit, dict) and nd.node_type == "image":
                diff = edit.get("difference") or {}
                protection = (
                    "蒙版外已按底图合成" if edit.get("protected_outside") else "仅近似保持，须比较构图与非目标区域"
                )
                measured = ""
                if (
                    isinstance(diff, dict)
                    and diff.get("comparable")
                    and isinstance(diff.get("changed_fraction"), (float, int))
                ):
                    measured = f"。缩略图通道差超过 24 的像素约 {diff['changed_fraction']:.1%}，不代表语义一致"
                rep_lines.append(
                    f"- {al} 修改底图 v{edit.get('version')}，{protection}{measured}。不可仅凭指令宣称只改了目标。"
                )
            meta_bits_gd: list[str] = [nd.node_type]
            if nd.node_type in ("video", "image") and (facts := file_summary(nd_out)):
                meta_bits_gd.append(f"原件实测 {facts}")
            nd_model_used = str(
                nd_out.get("model_id") or (nd.config or {}).get("model") or tr_pl.get("model_spec") or ""
            ).strip()
            if nd_model_used:
                meta_bits_gd.append(f"模型 {nd_model_used}")
            if nd.node_type == "audio":
                if isinstance(nd_out.get("duration"), (int, float)):
                    meta_bits_gd.append(f"实测时长 {nd_out['duration']:.2f}s")
                sub_nid = str(nd_out.get("spawned_subtitle_node_id") or "").strip()
                sub_nd = valid_derived.get(sub_nid)
                if sub_nd is not None:
                    sub_al = deps.aliases.register_node(sub_nd)
                    meta_bits_gd.append(f"自动字幕节点 {sub_al}「{sub_nd.title}」")
                if nd_out.get("spawned_audio_derived_node_ids"):
                    derived_labels: list[str] = []
                    for raw_dnid in list(nd_out.get("spawned_audio_derived_node_ids") or []):
                        dnid_s = str(raw_dnid or "").strip()
                        if not dnid_s:
                            continue
                        d_nd = valid_derived.get(dnid_s)
                        if d_nd is not None:
                            d_al = deps.aliases.register_node(d_nd)
                            derived_labels.append(f"{d_al}「{d_nd.title}」")
                            if all(d.id != d_nd.id for d in done_nodes):
                                done_nodes.append(d_nd)
                    if derived_labels:
                        meta_bits_gd.append(f"已派生分轨/视频节点: {'、'.join(derived_labels)}")
                if nd_out.get("dubbed_video_error"):
                    meta_bits_gd.append(f"配音视频警告: {str(nd_out['dubbed_video_error'])[:80]}")
                if nd_out.get("partial_stem_errors"):
                    meta_bits_gd.append(f"部分分轨失败: {len(list(nd_out['partial_stem_errors']))}项")
            elif nd.node_type == "video":
                if nd_out.get("is_draft"):
                    meta_bits_gd.append("draft")
                    if draft_id := str(nd_out.get("vendor_task_id") or "").strip():
                        meta_bits_gd.append(f"draft_task_id={draft_id}（仅供内部升清，勿展示）")
                elif nd_out.get("resolution"):
                    meta_bits_gd.append(str(nd_out["resolution"]))
                if nd_out.get("seed") is not None:
                    meta_bits_gd.append(f"seed={nd_out['seed']}")
            elif nd.node_type == "image" and nd_out.get("spawned_layer_node_ids"):
                spawned_labels: list[str] = []
                for raw_lnid in list(nd_out.get("spawned_layer_node_ids") or []):
                    lnid_s = str(raw_lnid or "").strip()
                    if not lnid_s:
                        continue
                    l_nd = valid_derived.get(lnid_s)
                    if l_nd is not None:
                        l_al = deps.aliases.register_node(l_nd)
                        spawned_labels.append(f"{l_al}「{l_nd.title}」")
                        if all(d.id != l_nd.id for d in done_nodes):
                            done_nodes.append(l_nd)
                if spawned_labels:
                    meta_bits_gd.append(f"已派生子节点: {'、'.join(spawned_labels)}")
            rep_lines.append(f"- [已完成 v{version}] {al}「{nd.title}」({' · '.join(meta_bits_gd)}){ov_notice}")
        else:
            if tr.status == "cancelled" and tr_pl.get("approval_skipped"):
                rep_lines.append(f"- [已跳过] {al}「{tr.title}」未执行，不可自动重发。")
                continue
            err_bit = f": {tr.error_message}" if tr.error_message else ""
            rep_lines.append(f"- [{tr.status}] {al}「{tr.title}」{err_bit}")
    return done_nodes, rep_lines


@dataclass(slots=True, frozen=True)
class GenerationReview:
    user_prompt_input: Any
    turn_intent: TurnIntent | None
    has_media_context: bool
    turn_has_assigned_comments: bool
    turn_has_spatial_annotations: bool
    all_gen_succeeded: bool


async def review_completed_generations(
    *,
    db: AsyncSession,
    deps: AgentDeps,
    run: AgentRun,
    run_id: str,
    state: dict[str, Any],
    models: ModelRegistry,
    storage: StorageProvider,
    agent_model: str,
    req_uid: str | None,
    eff_canvas_id: str,
    existing_nodes: list[CanvasNode],
    active_turn_goal: str,
    blackboard_str: str,
    canvas_settings: dict[str, Any],
    merged_char_cards: list[dict[str, Any]],
    queued_steers_now: list[dict[str, Any]],
    steer_anns_now: list[dict[str, Any]],
    steer_comment_ids_now: list[str],
    steer_txts: list[str],
    perceive: Callable[..., Awaitable[Any]],
) -> GenerationReview:
    wake_parts: list[str] = []
    turn_intent: TurnIntent | None = None
    t_rows = await active_rows(deps)
    done_nodes, rep_lines = await _summarize_completed_generations(deps, t_rows)
    deps.delivery_files = [
        (nd.title or ("视频" if nd.node_type == "video" else "图像"), file_summary(nd.output or {}))
        for nd in done_nodes
        if nd.node_type in ("image", "video")
    ]
    task_summary = batch_summary(deps, t_rows)
    all_gen_succeeded = (
        bool(t_rows)
        and len(t_rows) == len(set(deps.active_generation_task_ids))
        and all(tr.status == "completed" and any(d.id == tr.target_node_id for d in done_nodes) for tr in t_rows)
    )
    skip_note = await skipped_in_batch(db, run.id, [t.id for t in t_rows])
    if skip_note:
        rep_lines.append(skip_note)
        all_gen_succeeded = False
    turn_has_spatial_annotations = bool(deps.spatial_annotations or steer_anns_now)
    deps.active_generation_task_ids = []
    steer_note_lines, _, steer_trans_gd = _format_queued_steers_notes(
        queued_steers_now,
        existing_nodes=existing_nodes,
        canvas_id=eff_canvas_id,
        deps=deps,
    )
    # Automatically include `@Character` IDs mentioned in completed nodes' prompts!
    effective_gd_char_ids = list(deps.explicit_character_ids)
    if done_nodes and merged_char_cards:
        combined_done_prompts = "\n".join(
            f"{dn.title or ''}\n{str((dn.config or {}).get('prompt') or (dn.output or {}).get('prompt') or '')}"
            for dn in done_nodes
        )
        for mc in match_character_cards_in_prompt(combined_done_prompts, merged_char_cards):
            mc_id = str(mc.get("id") or "").strip()
            if mc_id and mc_id not in effective_gd_char_ids:
                effective_gd_char_ids.append(mc_id)
            if mc_id and mc_id not in deps.explicit_character_ids:
                deps.explicit_character_ids.append(mc_id)
    excluded = current_scope(deps).excluded
    perceive_gd = [
        *done_nodes,
        *[tn for tn in steer_trans_gd if tn.id not in excluded and all(d.id != tn.id for d in done_nodes)],
    ]
    critique_question = (
        _build_generation_critique_question(
            goal=active_turn_goal or run.goal,
            done_nodes=done_nodes,
            aliases=deps.aliases,
            character_cards=merged_char_cards,
            explicit_character_ids=effective_gd_char_ids,
        )
        if done_nodes
        else None
    )
    perc_step_id: int | None = None
    done_node_ids_gd = [dn.id for dn in done_nodes]
    if done_nodes:
        perc_step_id = await _emit_step(
            deps,
            tool="perceive",
            summary=f"正在审看刚生成的 {len(done_nodes)} 项媒体结果...",
            node_ids=done_node_ids_gd,
            status="running",
        )

    async def _on_gd_perc_item_done(nd_done: CanvasNode, done_cnt: int, total_cnt: int) -> None:
        if perc_step_id is None:
            return
        t_lbl = (nd_done.title or "未命名").strip() or "未命名"
        await _emit_step(
            deps,
            tool="perceive",
            summary=f"正在审看「{t_lbl}」({done_cnt}/{total_cnt})...",
            node_ids=done_node_ids_gd,
            status="running",
            step_id=perc_step_id,
        )

    perception = (
        await perceive(
            db=db,
            nodes=perceive_gd,
            models=models,
            storage=storage,
            agent_model_spec=agent_model,
            requester_user_id=req_uid,
            aliases=deps.aliases,
            spatial_annotations=deps.spatial_annotations,
            character_cards=merged_char_cards,
            explicit_character_ids=effective_gd_char_ids,
            question=critique_question,
            deps=deps,
            on_item_done=_on_gd_perc_item_done if perc_step_id is not None else None,
        )
        if perceive_gd
        else PerceptionBundle()
    )
    received, notes = record_evidence(deps, perceive_gd, perception)
    rep_lines.extend(notes)
    covered = sum(d.id in received for d in done_nodes)
    if perc_step_id is not None:
        await _emit_step(
            deps,
            tool="perceive",
            summary=f"{task_summary} · 已取得 {covered}/{len(done_nodes)} 项审看依据",
            node_ids=[dn.id for dn in done_nodes],
            status="done",
            step_id=perc_step_id,
        )
    has_media_context = bool(received)
    wake_parts.append(blackboard_str)
    gd_wake_header = f"【{task_summary} · {cost_note(deps)}】只按任务数统计成功，派生文件另列。"
    if deps.delivery_files:
        gd_wake_header += (
            "尺寸、音轨、声音仅以原件实测为准，缺失只说已生成。"
            "预览尺寸不可代替原件，转写失败不代表无人声。报告偏差，禁止自动付费重试。"
        )
    if not all_gen_succeeded:
        gd_wake_header += "含未成功或待核对项，失败、跳过、取消和旧版不计作本次成果。"
    if covered:
        gd_wake_header += "已有信息足以核对时请直接推进下一步，不要对同一证据重复调用 inspect(keyframes/video_audio)。"
    elif done_nodes:
        gd_wake_header += "尚未取得可核实的媒体内容，不能称为已审看。"
    wake_parts.append(f"{gd_wake_header}\n" + "\n".join(rep_lines))
    if perception.context_block:
        wake_parts.append(perception.context_block)
    steer_cmt_set_gd = set(steer_comment_ids_now)
    pending_cmt_reminder = _format_pending_assigned_comments_reminder(
        [cid for cid in deps.assigned_comment_ids if cid not in steer_cmt_set_gd],
        list(canvas_settings.get("comments") or []),
        existing_nodes=existing_nodes,
        aliases=deps.aliases,
    )
    if pending_cmt_reminder:
        wake_parts.append(pending_cmt_reminder)
    if steer_comment_ids_now:
        gd_steer_cmt_blk, gd_cmt_nids, gd_cmt_pa = _format_assigned_comments_block(
            steer_comment_ids_now,
            list(canvas_settings.get("comments") or []),
            existing_nodes=existing_nodes,
            aliases=deps.aliases,
        )
        if gd_cmt_pa is not None and deps.point_anchor is None:
            deps.point_anchor = gd_cmt_pa
        for _gcnid in gd_cmt_nids:
            if _gcnid not in deps.selected_node_ids:
                deps.selected_node_ids.append(_gcnid)
        if gd_steer_cmt_blk:
            wake_parts.append(gd_steer_cmt_blk)
    turn_has_assigned_comments = bool(pending_cmt_reminder or steer_comment_ids_now)
    if steer_anns_now:
        formatted_gd_ann = _format_spatial_annotations(steer_anns_now)
        if formatted_gd_ann:
            wake_parts.append(formatted_gd_ann)
    if steer_note_lines:
        wake_parts.append("【用户在等待生成期间补充了指令】\n" + "\n".join(steer_note_lines))
    if steer_txts:
        turn_intent = await _classify_drained_steer_probe_or_unsafe(
            db,
            steer_txts=steer_txts,
            thread_id=run.thread_id,
            current_run_id=run_id,
            current_run_state=state,
        )
        if turn_intent is not None:
            gd_hint = build_turn_intent_hint(turn_intent)
            if gd_hint:
                wake_parts.append(gd_hint)
    wake_text = "\n\n".join(wake_parts)
    user_prompt_input = [wake_text, *perception.binary_images] if perception.binary_images else wake_text
    return GenerationReview(
        user_prompt_input=user_prompt_input,
        turn_intent=turn_intent,
        has_media_context=has_media_context,
        turn_has_assigned_comments=turn_has_assigned_comments,
        turn_has_spatial_annotations=turn_has_spatial_annotations,
        all_gen_succeeded=all_gen_succeeded,
    )
