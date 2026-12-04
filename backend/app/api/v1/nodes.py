"""Node direct execution & one-click prompt polish endpoints ('自己写提示词' fast-path)."""

from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.aliases import is_group_node
from app.agents.character_cards import match_character_cards_in_prompt, merge_character_cards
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
from app.orchestration.direct_runner import collect_upstream_context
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

    upstream_text, _, _, _ = await collect_upstream_context(
        db,
        node.canvas_id,
        node.id,
        storage=None,
        requester_user_id=current_user.id,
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

    eff_params = dict((node.config or {}).get("params") or {})
    if isinstance(payload.params, dict):
        eff_params.update(payload.params)

    matched_cards = match_character_cards_in_prompt(
        clean_prompt,
        all_cards,
        eff_params.get("character_ids") if isinstance(eff_params.get("character_ids"), list) else None,
    )

    eff_modality = (payload.modality or node.node_type or "image").strip().lower()
    sys_prompt = _build_polish_system_prompt(eff_modality, eff_params)

    prompt_parts: list[str] = [f"用户原始草稿：\n{clean_prompt}"]
    if upstream_text and eff_modality != "audio":
        prompt_parts.append(f"上游连接节点参考信息（供保持剧情/视觉衔接）：\n{upstream_text[:800]}")
    if matched_cards and eff_modality in ("image", "video", "text"):
        card_lines = [
            f"- @{c['name']}（{c.get('role_tag') or '角色'}）：{str(c.get('description') or '')[:240]}"
            for c in matched_cards
        ]
        prompt_parts.append(
            "匹配到的角色资产卡设定（润色后务必原样保留 `@角色名` 标记，并自然融入角色视觉连续性细节）：\n"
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
