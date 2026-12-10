"""Node direct execution & one-click prompt polish endpoints ('自己写提示词' fast-path)."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.aliases import is_group_node
from app.agents.character_cards import (
    match_character_cards_in_prompt,
    merge_character_cards,
    merge_production_bible,
)
from app.agents.ops.serializers import sync_video_mode_params
from app.api.deps import get_accessible_node, get_editable_node
from app.core.database import get_db
from app.core.redis import get_arq_pool, is_node_locked
from app.core.security import get_current_user
from app.core.user_credentials import (
    require_user_credentials_for_generation,
    resolve_user_registry,
)
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.folder import CanvasFolder
from app.models.user import User
from app.orchestration.direct_runner import (
    _encode_url_for_cloud_provider,
    _has_valid_media_caption,
    _is_seedance_2_0_model,
    collect_upstream_context,
    compute_node_input_ref_mapping,
    fetch_upstream_nodes,
    format_node_input_ref_mapping,
)
from app.providers import TextGenerationRequest
from app.providers.volcengine.audio import SEED_AUDIO_1_5_MODEL_ID, is_seed_audio_1_5_model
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


def _parse_polish_duration_seconds(raw_dur: Any) -> int | None:
    if raw_dur is None or isinstance(raw_dur, bool):
        return None
    s = str(raw_dur).strip().lower()
    if not s:
        return None
    if s in ("-1", "-1s", "auto", "adaptive"):
        return -1
    m = re.search(r"-?\d+", s)
    if not m:
        return None
    try:
        return int(m.group(0))
    except ValueError:
        return None


def _build_polish_system_prompt(
    modality: str,
    params: dict[str, Any],
    *,
    model_spec: str | None = None,
    draft_prompt: str = "",
    has_audio_video_ref: bool = False,
) -> str:
    if modality == "video":
        low_m = (model_spec or "").strip().lower()
        is_hw = low_m.startswith(("dashscope:", "bailian:")) or "happywan" in low_m
        is_s20 = (not is_hw) and _is_seedance_2_0_model(model_spec)
        engine_label = (
            "阿里云百炼 HappyWan"
            if is_hw
            else "Seedance 2.0"
            if is_s20
            else "Seedance 2.5"
        )
        vmode = str(
            params.get("omni_reference_task_type") or params.get("video_mode") or ""
        ).strip().lower()
        dur_sec = _parse_polish_duration_seconds(params.get("duration"))
        is_long_or_multishot = bool(
            (dur_sec is not None and (dur_sec > 8 or dur_sec == -1))
            or any(k in (draft_prompt or "") for k in ("镜头", "分镜", "切镜", "切换", "秒", "转场"))
        )
        word_budget = (
            "180~500字（多镜头或长片段按节拍充分展开画面与声音细节）"
            if is_long_or_multishot
            else "100~220字（短单镜保持聚焦精炼）"
        )

        if is_hw:
            model_rules = (
                "2. 适配 HappyWan 长镜头/音画同步表达：补充景别机位、多节拍连贯叙事动作、"
                "镜头运动（推/拉/摇/移/跟/环绕/固定机位）、光影色调氛围与自然物理防畸变约束。\n"
            )
        elif is_s20:
            mode_rule = ""
            if vmode == "edit":
                mode_rule = (
                    "- 当前为视频编辑模式：明确使用编辑触发词（把/将视频1中的……改成/替换为/加上/去掉……，"
                    "其余画面构图与光影保持不变）；**严禁出现「参考视频1/参考视频N」字样**！\n"
                )
            elif vmode == "extend":
                mode_rule = (
                    "- 当前为视频延长模式：清晰描写承接原视频末尾（或开头）的自然延续动作与运镜；"
                    "**严禁出现「参考视频1/参考视频N」字样**！\n"
                )
            elif vmode == "first_last":
                mode_rule = (
                    "- 当前为首尾帧过渡模式：聚焦首帧到尾帧之间的物理连贯动作与平滑运镜过渡，"
                    "不要写 `@图片N` 编号引用。\n"
                )
            else:
                mode_rule = (
                    "- 若存在多参考素材，按主体首次出场顺序自然绑定 `@图片N/@视频N/@音频N`（防串脸）。\n"
                )
            model_rules = (
                "2. Seedance 2.0 专属编排铁律：\n"
                "- 多镜头使用 `镜头1（景别+主体动作+运镜）……镜头2（景别+主体动作+运镜）……` 分镜写法，"
                "**禁止使用具体秒数时间戳（如 0-3秒）**。\n"
                f"{mode_rule}"
                "- 镜头运动使用自然语言描述（推/拉/摇/移/跟/环绕/固定机位，禁止写参数词 `camera_fixed`）。\n"
            )
        else:
            mode_rule = ""
            if vmode == "edit":
                mode_rule = (
                    "- 当前为编辑（edit）模式：使用明确触发词（如「把@视频1中的……改成/替换为/加上/去掉……，"
                    "其余主体、构图与光影严格保持原视频一致」）。\n"
                )
            elif vmode == "extend":
                mode_rule = (
                    "- 当前为延长（extend）模式：清晰描写承接原视频动作的延续段落（单段延长只描写新增段；"
                    "如需与原视频连播可写「最后接@视频1」）。\n"
                )
            elif vmode == "first_last":
                mode_rule = (
                    "- 当前为首尾帧（first_last）模式：聚焦首帧至尾帧之间的自然物理运动、情绪变化与平滑运镜，"
                    "不要编造 `@图片N` 编号。\n"
                )
            else:
                mode_rule = (
                    "- 若存在参考素材映射，按主体首次出场顺序绑定 `@图片N/@视频N/@音频N`（防串脸），"
                    "严禁错位或编造不存在的编号。\n"
                )
            model_rules = (
                "2. Seedance 2.5 专属导演铁律：\n"
                "- 长片段或多镜头使用连续整数秒时间戳（如 `0-3秒…… 3-7秒…… 7-10秒……`，严禁跳秒或重叠），"
                "单镜单核心运镜（推/拉/摇/移/跟/环绕/固定机位，固定镜头直接写「固定机位」，禁止写 `camera_fixed`）。\n"
                f"{mode_rule}"
            )

        common_director_rules = (
            "3. 避坑与质感底线：\n"
            "- 对白防画面字幕泄露：有对白时必须用 `角色台词（情绪）：“内容”` 格式（画外音标 `V.O.` 并注明嘴唇闭合）；"
            "**严禁随意使用 `【】` 方头括号**（`【】` 专用于显式画面字幕，除非用户明确要求显示屏幕字幕）。\n"
            "- 防瞳孔异常发光：避免写「眼中发光/瞳孔闪烁光芒」等易引发发光眼畸变的词，改用「眼神坚定/眼中映着微光」。\n"
            "- 写实人像稳脸约束：保持自然五官比例、稳定中近景/半身构图与真实肤质光影，避免过度剧烈形变。\n"
            "- 严禁在提示词中输出任何 `asset-` / `asset://` 原始资产 ID。\n"
        )
        return (
            f"你是 Lumen 影视工作室的 {engine_label} 专业导演提示词扩写师。\n"
            "硬性规则：\n"
            "1. 严格保留用户原意以及所有 `@引用` 标记"
            "（如 `@角色名`、`@节点名`、`@图片N`、`@视频N`、`@音频N`，必须原封不动保留标记本身！）。\n"
            f"{model_rules}"
            f"{common_director_rules}"
            f"4. 直接输出润色后的纯文本中文提示词（{word_budget}），"
            "严禁加外层引号、标题、Markdown 代码块或任何解释前后缀。"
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
        audio_task_type = str(params.get("audio_task_type") or "").strip().lower()
        is_sep = audio_task_type in ("separate", "split", "stem", "stems") or (
            audio_task_type not in ("generate", "dubbing", "dub", "translate_dub")
            and purpose in ("separate", "split", "stem", "stems")
        )
        is_sa15 = is_seed_audio_1_5_model(model_spec) or is_sep or has_audio_video_ref
        if is_sep:
            return (
                "你是火山方舟 Seed Audio 1.5 音频分轨（separate_audio）专业提示词扩写师。\n"
                "必须严格遵守官方分轨 7 条铁律：\n"
                "1. 仅用听觉特征描述目标音轨（性别/音区/音色质感/语种、乐器类型、音效听感），"
                "严禁写入画面或剧情等不可听信息。\n"
                "2. 先正向写清每轨要保留的声音，再显式写出要排除的干扰声，最多拆分为 6 轨且轨间边界清晰互斥。\n"
                "3. 多人对话复杂拆分时，尽量引用对应说话人的原话关键台词（可从上游转写获取）辅助精准分离。\n"
                "4. 若音乐/伴奏轨需要保留歌曲演唱人声或和声，必须显式写明「保留演唱人声」（否则默认仅分离纯器乐）。\n"
                "5. 音效轨必须按「材质 + 动作 + 听感质感」具体描述"
                "（如「清脆的玻璃杯碰撞声」「沉闷持续的雨滴敲打车窗声」）。\n"
                "6. 若上游音频超过 60 秒，提示词保持分段统一表述"
                "（并在思考中注意平台建议 >60 秒先切片再分轨，无需写入无关闲聊）。\n"
                "7. 直接输出清晰、可直接执行的中文分轨指令正文，不加 Markdown 代码块或任何解释前后缀。"
            )
        if is_sa15:
            return (
                "你是火山方舟 Seed Audio 1.5 专业声音导演与提示词扩写师。\n"
                "硬性规则（严格遵循 Seed Audio 1.5 官方提示词指南）：\n"
                "1. 必须保留具体台词内容（Seed Audio 1.5 不支持纯音乐/纯音效无台词生成），"
                "所有实际要朗读的台词必须使用双引号（“...” 或 \"...\"）清晰包裹；"
                "严格保留所有 `@音频N` / `@引用` 标记。\n"
                "2. 按草稿复杂度自适应选择三档粒度（无需人为压短字数）：\n"
                "   - 简单单句/口播：精炼声线与情绪描述 + 台词引号"
                " + 附带 `【录音约束】只朗读引号内台词，其余指示不朗读。`；\n"
                "   - 多元素声音脚本：结构化写清 `[整体要求]`、`[Speakers]`、`[Background]` 与带引号台词；\n"
                "   - 多人对话/对画面精确卡点：使用 `[0.0s:5.0s]` 时间轴脚本并明确标注 `只朗读引号内台词`。\n"
                "3. 音色 6 要素刻画：具体写出性别与年龄段、音区厚薄、声线质感（清脆/沙哑/温润/低沉等）、"
                "语速节奏、情绪态度、口音/表达风格；"
                "**严禁使用「好听、高级、专业、有质感」等空泛形容词**。\n"
                "4. 副语言与节奏：自然融入可表演的呼吸声、轻叹、微顿、笑意、重音强调。\n"
                "5. 音效与 BGM 克制：单段精准设计 3~5 个贴合动作情绪的音效；"
                "配乐严格遵循「人声优先、音乐垫底」原则不喧宾夺主。\n"
                "6. TA2A/参考音频绑定：若已连接参考音频或角色音色，务必按提供的 `@音频N` 序号绑定说话人音色。\n"
                "7. 直接输出润色后的完整中文声音脚本/指令正文，保留台词引号，严禁输出 Markdown 代码块或任何解释前后缀。"
            )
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


def _clean_polished_output(
    raw: str,
    fallback: str,
    *,
    preserve_dialogue_quotes: bool = False,
) -> str:
    txt = (raw or "").strip()
    txt = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", txt)
    txt = re.sub(r"\s*```$", "", txt).strip()
    if not preserve_dialogue_quotes:
        for q_open, q_close in (('"', '"'), ("'", "'"), ("“", "”"), ("“", "“"), ("”", "”")):
            if (
                len(txt) >= 2
                and txt[0] == q_open
                and txt[-1] == q_close
                and q_close not in txt[1:-1]
            ):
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
    node = await _get_executable_node(db, node_id, current_user.id)
    eff_params = dict((node.config or {}).get("params") or {})
    if isinstance(payload.params, dict):
        eff_params.update(payload.params)
    eff_modality = (payload.modality or node.node_type or "image").strip().lower()
    if eff_modality == "video" and isinstance(payload.params, dict):
        sync_video_mode_params(eff_params, payload.params)

    # Caller-provided `model` overrides DB `node.config.model`; caller `audio_task_type`/`purpose`
    # overrides stale DB `audio_task_type` so switching UI modes never stays trapped in old modes!
    node_model_spec = (
        (payload.model or "").strip()
        or str(eff_params.get("model") or "").strip()
        or str((node.config or {}).get("model") or "").strip()
        or None
    )
    caller_task_type = (payload.audio_task_type or "").strip().lower()
    if not caller_task_type and isinstance(payload.params, dict) and "audio_task_type" in payload.params:
        caller_task_type = str(payload.params.get("audio_task_type") or "").strip().lower()
    caller_purpose = (
        str(payload.params.get("purpose") or "").strip().lower()
        if isinstance(payload.params, dict) and "purpose" in payload.params
        else ""
    )
    if caller_task_type:
        audio_task_type = caller_task_type
        eff_params["audio_task_type"] = audio_task_type
        if (
            audio_task_type == "generate"
            and caller_purpose
            not in ("dubbing", "dub", "translate_dub", "separate", "split", "stem", "stems")
            and str(eff_params.get("purpose") or "").strip().lower()
            in ("dubbing", "dub", "translate_dub", "separate", "split", "stem", "stems")
        ):
            eff_params["purpose"] = "voice" if is_seed_audio_1_5_model(node_model_spec) else "music"
        elif (
            audio_task_type in ("separate", "split", "stem", "stems")
            and caller_purpose not in ("dubbing", "dub", "translate_dub")
            and str(eff_params.get("purpose") or "").strip().lower()
            in ("dubbing", "dub", "translate_dub")
        ):
            eff_params["purpose"] = "separate"
    elif caller_purpose:
        if caller_purpose in ("separate", "split", "stem", "stems"):
            audio_task_type = "separate"
        elif caller_purpose in ("dubbing", "dub", "translate_dub"):
            audio_task_type = "dubbing"
        else:
            audio_task_type = "generate"
        eff_params["audio_task_type"] = audio_task_type
    else:
        audio_task_type = str(eff_params.get("audio_task_type") or "").strip().lower()
    purpose = str(eff_params.get("purpose") or "music").strip().lower()

    if (
        eff_modality == "audio"
        and bool((payload.model or "").strip())
        and not is_seed_audio_1_5_model(payload.model)
    ):
        eff_params.pop("audio_task_type", None)
        audio_task_type = ""
        if purpose in (
            "dubbing",
            "dub",
            "translate_dub",
            "separate",
            "split",
            "stem",
            "stems",
        ):
            purpose = "voice"
            eff_params["purpose"] = "voice"

    is_dubbing_audio = audio_task_type in ("dubbing", "dub", "translate_dub") or (
        audio_task_type not in ("generate", "separate", "split", "stem", "stems")
        and purpose in ("dubbing", "dub", "translate_dub")
    )
    if eff_modality == "audio" and is_dubbing_audio:
        raise HTTPException(status_code=400, detail="视频翻配模式无需文本提示词")

    clean_prompt = (payload.prompt or "").strip()
    if not clean_prompt:
        raise HTTPException(status_code=400, detail="提示词不能为空")
    if len(clean_prompt) > 4000:
        raise HTTPException(status_code=400, detail="提示词长度不能超过 4000 字符")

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

    # Supplement up to 4 uncaptioned upstream image nodes concurrently (prevents sequential VLM timeout bomb!)
    src_nodes = await fetch_upstream_nodes(db, node.canvas_id, node.id)
    incoming_edges = list(
        (
            await db.scalars(
                select(CanvasEdge)
                .where(
                    CanvasEdge.canvas_id == node.canvas_id,
                    CanvasEdge.target_node_id == node.id,
                )
                .order_by(CanvasEdge.created_at.asc(), CanvasEdge.id.asc())
            )
        ).all()
    )
    src_by_id = {sn.id: sn for sn in src_nodes}

    uncaptioned_img_nodes: list[CanvasNode] = []
    for sn in src_nodes:
        if sn.node_type != "image":
            continue
        sn_out = dict(sn.output or {})
        sn_url = str(sn_out.get("url") or "").strip()
        if not sn_url or _has_valid_media_caption(sn_out):
            continue
        uncaptioned_img_nodes.append(sn)

    # Encode URLs sequentially first (SQLAlchemy AsyncSession is not concurrency-safe), then run VLM concurrently!
    encoded_caption_targets: list[tuple[CanvasNode, str | None]] = []
    for sn in uncaptioned_img_nodes[:4]:
        sn_url = str((sn.output or {}).get("url") or "").strip()
        enc_u: str | None = None
        try:
            enc_u = await _encode_url_for_cloud_provider(
                sn_url,
                db=db,
                node=sn,
                storage=storage,
                requester_user_id=current_user.id,
                allow_ark_asset=False,
            )
        except Exception:
            enc_u = None
        encoded_caption_targets.append((sn, enc_u))

    async def _run_quick_vlm(enc_u: str | None) -> str:
        if not enc_u:
            return ""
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
        return (cap_res.text or "").strip()[:240]

    uncaptioned_img_notes: list[str] = []
    if encoded_caption_targets:
        vlm_results = await asyncio.gather(
            *(_run_quick_vlm(enc_u) for _, enc_u in encoded_caption_targets),
            return_exceptions=True,
        )
        for (sn, _), cap_out in zip(encoded_caption_targets, vlm_results, strict=True):
            quick_caption = cap_out if isinstance(cap_out, str) else ""
            if quick_caption:
                uncaptioned_img_notes.append(f"[{sn.title or '参考图'} 画面摘要]: {quick_caption}")
            else:
                fallback_hint = (
                    str((sn.config or {}).get("prompt") or "").strip()
                    or str(sn.summary or "").strip()
                    or "已连接的参考图像节点"
                )
                uncaptioned_img_notes.append(f"[{sn.title or '参考图'}]: {fallback_hint[:200]}")

    for sn in uncaptioned_img_nodes[4:]:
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

    matched_cards = match_character_cards_in_prompt(
        clean_prompt,
        all_cards,
        eff_params.get("character_ids") if isinstance(eff_params.get("character_ids"), list) else None,
        order_by_appearance=True,
    )

    upstream_img_nodes = [sn for sn in src_nodes if sn.node_type == "image"]
    upstream_vid_nodes = [sn for sn in src_nodes if sn.node_type == "video"]
    upstream_aud_nodes = [sn for sn in src_nodes if sn.node_type == "audio"]
    has_audio_video_ref = bool(upstream_vid_nodes)
    is_sep_audio = eff_modality == "audio" and (
        audio_task_type in ("separate", "split", "stem", "stems")
        or (
            audio_task_type not in ("generate", "dubbing", "dub", "translate_dub")
            and purpose in ("separate", "split", "stem", "stems")
        )
    )
    is_sa15 = eff_modality == "audio" and (
        is_seed_audio_1_5_model(node_model_spec) or is_sep_audio or has_audio_video_ref
    )

    mapping_model_spec = (
        SEED_AUDIO_1_5_MODEL_ID
        if (
            node.node_type == "audio"
            and is_sa15
            and not is_seed_audio_1_5_model(node_model_spec)
        )
        else node_model_spec
    )
    ref_mapping = (
        compute_node_input_ref_mapping(
            node,
            incoming_edges,
            src_by_id,
            matched_cards=matched_cards,
            model_spec=mapping_model_spec,
            params=eff_params,
        )
        if eff_modality == "video" or (eff_modality == "audio" and is_sa15)
        else None
    )
    ref_map_str = (
        format_node_input_ref_mapping(ref_mapping, node_type=eff_modality) if ref_mapping else ""
    )

    sys_prompt = _build_polish_system_prompt(
        eff_modality,
        eff_params,
        model_spec=node_model_spec,
        draft_prompt=clean_prompt,
        has_audio_video_ref=has_audio_video_ref,
    )

    prompt_parts: list[str] = [f"用户原始草稿：\n{clean_prompt}"]

    if eff_modality == "video":
        v_ctx_bits: list[str] = []
        if node_model_spec:
            v_ctx_bits.append(f"- 目标模型：{node_model_spec}")
        vmode_val = str(
            eff_params.get("omni_reference_task_type") or eff_params.get("video_mode") or ""
        ).strip()
        if vmode_val:
            v_ctx_bits.append(f"- 生成模式：{vmode_val}")
        if eff_params.get("duration") not in (None, ""):
            v_ctx_bits.append(f"- 目标时长：{eff_params['duration']}s")
        if eff_params.get("ratio"):
            v_ctx_bits.append(f"- 目标画幅：{eff_params['ratio']}")
        if ref_map_str:
            v_ctx_bits.append(
                f"- 当前节点确定性参考素材序号映射（润色时务必严格按此绑定，严禁错位或编造编号）：{ref_map_str}"
            )
        if v_ctx_bits:
            prompt_parts.append("当前视频节点参数与参考绑定：\n" + "\n".join(v_ctx_bits))

    if eff_modality == "audio":
        a_ctx_bits: list[str] = []
        if node_model_spec:
            a_ctx_bits.append(f"- 目标模型：{node_model_spec}")
        if ref_map_str:
            a_ctx_bits.append(f"- 上游确定性音频/参考序号映射：{ref_map_str}")
        if upstream_vid_nodes:
            v_names = "、".join((vn.title or "参考视频") for vn in upstream_vid_nodes[:2])
            a_ctx_bits.append(
                f"- 已连接上游参考视频：「{v_names}」（TV2A/TAV2A 模式，声音节奏与音效须紧贴视频画面）"
            )
        if upstream_img_nodes and not upstream_aud_nodes and not upstream_vid_nodes:
            i_names = "、".join((in_n.title or "参考图") for in_n in upstream_img_nodes[:2])
            if is_sa15:
                a_ctx_bits.append(
                    f"- 已连接上游参考图片：「{i_names}」"
                    "（TI2A 模式，声音氛围与情绪须贴合画面场景，勿额外绑定参考音色）"
                )
            else:
                a_ctx_bits.append(
                    f"- 已连接上游参考图片：「{i_names}」（看图配乐模式，音乐曲风与氛围须贴合画面场景）"
                )
        if is_sep_audio and upstream_aud_nodes:
            for an in upstream_aud_nodes[:2]:
                a_out = dict(an.output or {})
                raw_adur = a_out.get("duration")
                dur_note = ""
                if raw_adur is not None:
                    try:
                        d_sec = float(raw_adur)
                        if d_sec > 3600.0:
                            d_sec /= 1000.0
                        if d_sec > 60.0:
                            dur_note = f"（时长 {d_sec:.1f}s，已超 60 秒建议分段切片）"
                        elif d_sec > 0:
                            dur_note = f"（时长 {d_sec:.1f}s）"
                    except (TypeError, ValueError):
                        pass
                tr_txt = str(a_out.get("transcript") or a_out.get("media_caption") or "").strip()[:300]
                a_ctx_bits.append(
                    f"- 待分轨音频「{an.title or '音频'}」{dur_note}"
                    + (f" · 台词/听觉内容参考：{tr_txt}" if tr_txt else "")
                )
        if a_ctx_bits:
            prompt_parts.append("当前音频节点参考素材状态：\n" + "\n".join(a_ctx_bits))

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
        if eff_modality == "audio" and purpose == "voice" and not is_sa15:
            prompt_parts.append(
                f"上游连接剧本/画面语境（仅供把握台词人物情绪与上下文，严禁将画面说明拼入最终朗读台词）：\n{upstream_text[:800]}"
            )
        elif eff_modality == "audio" and is_sa15:
            prompt_parts.append(
                f"上游连接画面/剧情参考（可结合语境补充说话人情绪、停顿、环境音/音效/配乐氛围与时间轴表演说明）：\n{upstream_text[:800]}"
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
        if eff_modality == "audio" and purpose == "voice" and not is_sa15:
            prompt_parts.append(
                "关联角色人设与音色特征（请贴合角色性格口吻润色纯台词，不要输出导演括号旁注）：\n"
                + "\n".join(card_lines)
            )
        elif eff_modality == "audio" and is_sa15:
            prompt_parts.append(
                "关联角色人设与音色特征（可结合角色声线质感与情绪节奏润色声音表演指令与台词）：\n"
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

    cleaned_text = _clean_polished_output(
        res.text,
        clean_prompt,
        preserve_dialogue_quotes=bool(is_sa15 and not is_sep_audio),
    )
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
    eff_model = (payload.model or "").strip() or (node.config or {}).get("model") or None
    require_user_credentials_for_generation(
        current_user, modality=node.node_type, model_spec=eff_model
    )

    if await is_node_locked(node.id, default_on_error=False):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="该节点正在生成中，请勿重复提交",
        )

    pool = await get_arq_pool()
    job = await pool.enqueue_job(
        "job_execute_node_direct",
        node.id,
        payload.prompt,
        eff_model,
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
