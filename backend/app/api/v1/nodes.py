"""Node direct execution & one-click prompt polish endpoints ('自己写提示词' fast-path)."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.aliases import is_group_node
from app.agents.character_cards import (
    match_character_cards_in_prompt,
    merge_character_cards,
    merge_production_bible,
)
from app.api.deps import get_accessible_node, get_editable_node
from app.core.database import get_db
from app.core.redis import get_arq_pool
from app.core.security import get_current_user
from app.core.user_credentials import (
    require_user_credentials_for_generation,
    resolve_user_registry,
)
from app.models.canvas import Canvas, CanvasNode
from app.models.folder import CanvasFolder
from app.models.user import User
from app.orchestration.direct_runner import (
    _encode_url_for_cloud_provider,
    _has_valid_media_caption,
    collect_upstream_context,
    fetch_upstream_nodes,
)
from app.providers import TextGenerationRequest
from app.schemas.execution import (
    NodeAudioClipRequest,
    NodeDirectExecuteRequest,
    NodeExecuteResponse,
    NodePolishPromptRequest,
    NodePolishPromptResponse,
    NodeVideoClipRequest,
)
from app.services.audio_clip import execute_node_audio_clip
from app.services.video_breakdown import (
    VideoBreakdownAnalyzeRequest,
    VideoBreakdownAnalyzeResponse,
    VideoBreakdownApplyRequest,
    analyze_node_video_breakdown,
    apply_video_breakdown_to_canvas,
)
from app.services.video_clip import execute_node_video_clip
from app.storage import get_storage_provider

router = APIRouter(prefix="/nodes", tags=["node-execution"])


def _build_polish_system_prompt(modality: str, params: dict[str, Any]) -> str:
    if modality == "video":
        return (
            "你是 Lumen 影视工作室的 Seedance 2.5 专业导演提示词扩写师。\n"
            "硬性规则：\n"
            "1. 严格保留用户原意以及所有 `@引用` 标记（如 `@角色名`、`@节点名`，必须原封不动保留标记本身！）。\n"
            "2. 补充专业景别机位、主体连贯动作节拍、镜头运动方式（推拉摇移跟/环绕/固定）、"
            "光影色调氛围与自然物理防畸变约束。\n"
            "3. 直接输出润色后的单段纯文本中文提示词（100~220字），严禁加引号、标题、Markdown 代码块或任何解释前后缀。"
        )
    if modality == "image":
        return (
            "你是 Lumen 视觉工作室的 Seedream 5.5 专业美术提示词扩写师。\n"
            "硬性规则：\n"
            "1. 严格保留用户原意以及所有 `@引用` 标记（如 `@角色名`、`@节点名`，必须原封不动保留标记本身！）。\n"
            "2. 补充主体外观细节、构图景别与透视层次、光影色温、材质肌理与统一艺术画风氛围。\n"
            "3. 直接输出润色后的纯文本提示词（80~180字），严禁加引号、标题、Markdown 代码块或任何解释前后缀。"
        )
    if modality == "audio":
        purpose = str(params.get("purpose") or "music").strip().lower()
        if purpose == "voice":
            return (
                "你是专业配音台词润色师。请仅润色口播/配音台词的自然口语断句、呼吸韵律与情绪感染力。\n"
                "硬性规则：保留原意，严禁输出任何括号导演旁注、语气标注、音效提示或解释说明，直接输出可直接朗读的纯文本台词。"
            )
        return (
            "你是 Seed Audio 专业声音与配乐提示词扩写师。\n"
            "硬性规则：保留用户原意，扩写曲风流派、核心乐器编配、速度律动、空间混响与音色质感（60~150字），"
            "直接输出纯文本提示词，不加引号、标题或解释。"
        )
    return (
        "你是专业提示词润色助手。请在严格保留用户核心意图与所有 `@引用` 标记的前提下，"
        "将草稿润色为清晰、准确、结构化的高质量提示词指令。直接输出润色后的纯文本正文，不加引号或解释。"
    )


def _clean_polished_output(raw: str, fallback: str) -> str:
    txt = (raw or "").strip()
    txt = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", txt)
    txt = re.sub(r"\s*```$", "", txt).strip()
    if len(txt) >= 2 and txt[0] == txt[-1] and txt[0] in ('"', "'", "“", "”"):
        txt = txt[1:-1].strip()
    if txt.startswith("“") and txt.endswith("”") and len(txt) >= 2:
        txt = txt[1:-1].strip()
    return txt or fallback


async def _get_executable_node(db: AsyncSession, node_id: str, user_id: str) -> CanvasNode:
    node = await get_editable_node(db, node_id, user_id)
    if is_group_node(node):
        raise HTTPException(status_code=400, detail="分组容器不支持执行生成")
    if bool((node.config or {}).get("locked")):
        raise HTTPException(status_code=409, detail="节点已锁定，请先解锁后再生成")
    return node


def _extract_enabled_memory_lines(
    *,
    user_memories: list[Any],
    folder_memories: list[Any],
    canvas_memories: list[Any],
) -> list[str]:
    lines: list[str] = []
    seen: set[str] = set()
    for tier_label, items in (
        ("画布记忆", canvas_memories),
        ("项目记忆", folder_memories),
        ("个人偏好", user_memories),
    ):
        count_in_tier = 0
        for raw_m in items:
            if not isinstance(raw_m, dict) or raw_m.get("enabled", True) is False:
                continue
            txt = str(raw_m.get("content") or raw_m.get("text") or "").strip()
            if not txt or txt in seen:
                continue
            seen.add(txt)
            lines.append(f"- [{tier_label}] {txt[:180]}")
            count_in_tier += 1
            if count_in_tier >= 5 or len(lines) >= 12:
                break
        if len(lines) >= 12:
            break
    return lines


@router.post(
    "/{node_id}/polish-prompt",
    response_model=NodePolishPromptResponse,
)
async def polish_node_prompt_endpoint(
    node_id: str,
    payload: NodePolishPromptRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> NodePolishPromptResponse:
    clean_prompt = (payload.prompt or "").strip()
    if not clean_prompt:
        raise HTTPException(status_code=400, detail="提示词不能为空")
    if len(clean_prompt) > 4000:
        raise HTTPException(status_code=400, detail="提示词长度不能超过 4000 字符")

    node = await _get_executable_node(db, node_id, current_user.id)
    models = await resolve_user_registry(db, current_user.id)

    if models.settings.deepseek_api_key:
        llm_prov, llm_mid = models.resolve_agent_llm("deepseek:deepseek-flash")
        extra_p: dict[str, Any] = {"thinking_effort": "none"}
        think_flag = False
    elif models.settings.volcengine_ark_api_key:
        llm_prov, llm_mid = models.resolve_llm()
        extra_p = {}
        think_flag = False
    else:
        raise HTTPException(
            status_code=400,
            detail="请先在「个人设置 → 模型服务」配置 DeepSeek 或火山方舟 API Key",
        )

    storage = get_storage_provider()
    upstream_text, _, _, _ = await collect_upstream_context(
        db,
        node.canvas_id,
        node.id,
        storage=None,
        requester_user_id=current_user.id,
    )

    # Supplement any upstream connected image nodes that lack a valid `media_caption`
    src_nodes = await fetch_upstream_nodes(db, node.canvas_id, node.id)
    uncaptioned_img_notes: list[str] = []
    for sn in src_nodes:
        if sn.node_type != "image":
            continue
        sn_out = dict(sn.output or {})
        sn_url = str(sn_out.get("url") or "").strip()
        if not sn_url or _has_valid_media_caption(sn_out):
            continue
        quick_caption = ""
        try:
            enc_u = await _encode_url_for_cloud_provider(
                sn_url,
                db=db,
                node=sn,
                storage=storage,
                requester_user_id=current_user.id,
            )
            if enc_u:
                cap_res = await asyncio.wait_for(
                    llm_prov.generate_text(
                        TextGenerationRequest(
                            model_id=llm_mid,
                            prompt="请用80字以内客观简述这张参考画面的主体形象、构图景别与光影色调。",
                            image_urls=[enc_u],
                            thinking_enabled=False,
                            params=extra_p,
                        )
                    ),
                    timeout=8.0,
                )
                quick_caption = (cap_res.text or "").strip()[:240]
        except Exception:
            quick_caption = ""
        if quick_caption:
            uncaptioned_img_notes.append(f"[{sn.title or '参考图'} 画面摘要]: {quick_caption}")
        else:
            fallback_hint = (
                str((sn.config or {}).get("prompt") or "").strip()
                or str(sn.summary or "").strip()
                or "已连接的参考图像节点"
            )
            uncaptioned_img_notes.append(f"[{sn.title or '参考图'}]: {fallback_hint[:200]}")

    if uncaptioned_img_notes:
        upstream_text = "\n".join(
            [p for p in (upstream_text, *uncaptioned_img_notes) if p and p.strip()]
        )

    canvas = await db.get(Canvas, node.canvas_id)
    folder = (
        await db.get(CanvasFolder, canvas.folder_id)
        if (canvas is not None and canvas.folder_id)
        else None
    )
    all_cards = merge_character_cards(
        list((folder.settings or {}).get("character_cards") or []) if folder is not None else [],
        list((canvas.settings or {}).get("character_cards") or []) if canvas is not None else [],
    )
    production_bible = merge_production_bible(
        (folder.settings or {}).get("production_bible") if folder is not None else None,
        (canvas.settings or {}).get("production_bible") if canvas is not None else None,
    )
    memory_lines = _extract_enabled_memory_lines(
        user_memories=list((current_user.preferences or {}).get("memories") or []),
        folder_memories=(
            list((folder.settings or {}).get("memories") or []) if folder is not None else []
        ),
        canvas_memories=(
            list((canvas.settings or {}).get("memories") or []) if canvas is not None else []
        ),
    )

    eff_params = dict((node.config or {}).get("params") or {})
    if isinstance(payload.params, dict):
        eff_params.update(payload.params)

    matched_cards = match_character_cards_in_prompt(
        clean_prompt,
        all_cards,
        eff_params.get("character_ids") if isinstance(eff_params.get("character_ids"), list) else None,
    )

    eff_modality = (payload.modality or node.node_type or "image").strip().lower()
    purpose = str(eff_params.get("purpose") or "music").strip().lower()
    sys_prompt = _build_polish_system_prompt(eff_modality, eff_params)

    prompt_parts: list[str] = [f"用户原始草稿：\n{clean_prompt}"]
    if production_bible:
        bible_bits: list[str] = []
        if production_bible.get("default_ratio"):
            bible_bits.append(f"- 默认画幅：{production_bible['default_ratio']}")
        if production_bible.get("visual_style") and eff_modality in ("image", "video", "text"):
            bible_bits.append(f"- 全片视觉风格：{production_bible['visual_style']}")
        if production_bible.get("negative_constraints"):
            bible_bits.append(
                f"- 全片严禁元素（润色中绝不可引入）：{production_bible['negative_constraints']}"
            )
        if production_bible.get("audio_pacing") and eff_modality in ("audio", "video"):
            bible_bits.append(f"- 声音与节奏规范：{production_bible['audio_pacing']}")
        if bible_bits:
            prompt_parts.append("画布全片创作圣经（必须严格对齐）：\n" + "\n".join(bible_bits))

    if memory_lines:
        prompt_parts.append(
            "用户/项目/画布长期创作记忆（润色风格与用词须一致遵守）：\n" + "\n".join(memory_lines)
        )

    if upstream_text:
        if eff_modality == "audio" and purpose == "voice":
            prompt_parts.append(
                f"上游连接剧本/画面语境（仅供把握台词人物情绪与上下文，严禁将画面说明拼入最终朗读台词）：\n{upstream_text[:800]}"
            )
        elif eff_modality == "audio":
            prompt_parts.append(
                f"上游连接画面/剧情参考（请紧扣画面氛围与情节节奏扩写配乐/音效提示词）：\n{upstream_text[:800]}"
            )
        else:
            prompt_parts.append(
                f"上游连接节点参考信息（供保持剧情/视觉衔接）：\n{upstream_text[:800]}"
            )

    if matched_cards and eff_modality in ("image", "video", "text", "audio"):
        card_lines: list[str] = []
        for c in matched_cards:
            v_hint = (
                f" · 绑定音色:{c['voice_id']}"
                if c.get("voice_id") and str(c["voice_id"]).lower() != "auto"
                else ""
            )
            neg_hint = f" · 禁忌:{str(c['negative_prompt'])[:100]}" if c.get("negative_prompt") else ""
            card_lines.append(
                f"- @{c['name']}（{c.get('role_tag') or '角色'}{v_hint}）："
                f"{str(c.get('description') or '')[:240]}{neg_hint}"
            )
        if eff_modality == "audio" and purpose == "voice":
            prompt_parts.append(
                "关联角色人设与音色特征（请贴合角色性格口吻润色纯台词，不要输出导演括号旁注）：\n"
                + "\n".join(card_lines)
            )
        else:
            prompt_parts.append(
                "匹配到的角色资产卡设定（润色后务必原样保留 `@角色名` 标记，并自然融入角色连续性细节）：\n"
                + "\n".join(card_lines)
            )

    try:
        res = await llm_prov.generate_text(
            TextGenerationRequest(
                model_id=llm_mid,
                prompt="\n\n".join(prompt_parts),
                system_prompt=sys_prompt,
                thinking_enabled=think_flag,
                params=extra_p,
            )
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"提示词润色调用失败：{exc}") from exc

    cleaned_text = _clean_polished_output(res.text, clean_prompt)
    return NodePolishPromptResponse(
        polished_prompt=cleaned_text,
        provider=llm_prov.provider_name,
        model_id=llm_mid,
    )


@router.post(
    "/{node_id}/execute-direct",
    response_model=NodeExecuteResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def execute_node_direct_endpoint(
    node_id: str,
    payload: NodeDirectExecuteRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> NodeExecuteResponse:
    node = await _get_executable_node(db, node_id, current_user.id)
    eff_model = payload.model or (node.config or {}).get("model")
    require_user_credentials_for_generation(
        current_user, modality=node.node_type, model_spec=eff_model
    )

    pool = await get_arq_pool()
    job = await pool.enqueue_job(
        "job_execute_node_direct",
        node.id,
        payload.prompt,
        payload.model,
        payload.params,
        current_user.id,
    )

    return NodeExecuteResponse(
        node_id=node.id,
        job_id=job.job_id if job else "",
        mode="manual",
        status="queued",
    )


@router.post("/{node_id}/video-clip")
async def clip_video_node_endpoint(
    node_id: str,
    payload: NodeVideoClipRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if payload.save_to_canvas:
        node = await _get_executable_node(db, node_id, current_user.id)
    else:
        node = await get_accessible_node(db, node_id, current_user.id)
        if is_group_node(node):
            raise HTTPException(status_code=400, detail="分组容器不支持视频剪辑")

    return await execute_node_video_clip(
        db=db,
        node=node,
        payload=payload,
        requester_user_id=current_user.id,
        storage=get_storage_provider(),
    )


@router.post("/{node_id}/audio-clip")
async def clip_audio_node_endpoint(
    node_id: str,
    payload: NodeAudioClipRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    if payload.save_to_canvas:
        node = await _get_executable_node(db, node_id, current_user.id)
    else:
        node = await get_accessible_node(db, node_id, current_user.id)
        if is_group_node(node):
            raise HTTPException(status_code=400, detail="分组容器不支持音频处理")

    return await execute_node_audio_clip(
        db=db,
        node=node,
        payload=payload,
        requester_user_id=current_user.id,
        storage=get_storage_provider(),
    )


@router.post(
    "/{node_id}/video-breakdown",
    response_model=VideoBreakdownAnalyzeResponse,
)
async def analyze_video_breakdown_endpoint(
    node_id: str,
    payload: VideoBreakdownAnalyzeRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> VideoBreakdownAnalyzeResponse:
    node = await get_editable_node(db, node_id, current_user.id)
    if is_group_node(node) or node.node_type != "video":
        raise HTTPException(status_code=400, detail="仅视频节点支持分镜拉片拆解")
    return await analyze_node_video_breakdown(
        db=db,
        node=node,
        requester_user_id=current_user.id,
        payload=payload,
        storage=get_storage_provider(),
    )


@router.post("/{node_id}/video-breakdown/apply")
async def apply_video_breakdown_endpoint(
    node_id: str,
    payload: VideoBreakdownApplyRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    node = await get_editable_node(db, node_id, current_user.id)
    if is_group_node(node) or node.node_type != "video":
        raise HTTPException(status_code=400, detail="仅视频节点支持铺入分镜拉片")
    return await apply_video_breakdown_to_canvas(
        db=db,
        node=node,
        requester_user_id=current_user.id,
        payload=payload,
        storage=get_storage_provider(),
    )
