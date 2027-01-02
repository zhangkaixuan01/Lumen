"""Node direct execution & one-click prompt polish endpoints ('自己写提示词' fast-path)."""

from __future__ import annotations

import asyncio
import re
from typing import Any
from weakref import WeakKeyDictionary

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.aliases import is_group_node
from app.agents.audio_guardrails import check_spoken_script_length
from app.agents.character_cards import (
    classify_image_studio_char_card_policy,
    match_character_cards_in_prompt,
    merge_character_cards,
    merge_production_bible,
)
from app.agents.context import _escape_memory_guidance_tags
from app.agents.model_policy import sync_video_mode_params
from app.agents.model_selection import resolve_audio_smart_default_with_cards, resolve_smart_default_node_model
from app.agents.ops.edge_rules import _is_derived_provenance_edge, normalize_edge_slot
from app.api.deps import get_accessible_node, get_editable_node
from app.core.canvas_values import _as_str_list
from app.core.client_ip import get_current_client_ip
from app.core.database import get_db, release_readonly_tx
from app.core.model_catalog import normalize_node_model_spec
from app.core.model_params import is_enabled_param as _coerce_param_bool
from app.core.redis import get_arq_pool, is_node_locked
from app.core.security import get_current_user
from app.core.user_credentials import (
    _has_kling_credentials,
    read_user_credentials,
    require_user_credentials_for_generation,
    resolve_user_registry,
)
from app.core.video_audio import video_audio_params
from app.models.canvas import Canvas, CanvasEdge, CanvasNode
from app.models.direct_job import DirectJob
from app.models.folder import CanvasFolder
from app.models.user import User
from app.orchestration.direct_runner import (
    _encode_url_for_cloud_provider,
    _has_valid_media_caption,
    _is_seedance_2_0_model,
    _is_uploaded_media_node,
    collect_upstream_context,
    compute_node_input_ref_mapping,
    fetch_upstream_nodes,
    format_node_input_ref_mapping,
)
from app.orchestration.video_pricing import load_video_quote_context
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
from app.services import direct_jobs, group_plan
from app.services.audio_clip import execute_node_audio_clip
from app.services.usage_audit import audit_scope, begin_audit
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

_HEAVY_FFMPEG_SEMAPHORES: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()


def _get_heavy_ffmpeg_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _HEAVY_FFMPEG_SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(2)
        _HEAVY_FFMPEG_SEMAPHORES[loop] = sem
    return sem


_VISUAL_TO_AUDIO_SIGNAL_RE = re.compile(
    r"镜头\s*\d+|景别|运镜|推镜|拉镜|摇镜|移镜|首帧|尾帧|@图片|16:9|9:16|4K|胶片颗粒|【生成目标】|【事件脚本】",
    re.IGNORECASE,
)
_VIDEO_COMPAT_DURATION_RE = re.compile(r"(?:改为|改成长?为?|变成|调整为)\s*\d+\s*(?:秒|s(?![a-z]))", re.IGNORECASE)
_VIDEO_COMPAT_ASPECT_KEYWORDS = ("横转竖", "竖转横", "横屏转竖屏", "竖屏转横屏", "改画幅", "换画幅", "改比例")
_SA15_QUOTED_DIALOGUE_RE = re.compile(r'[“"「『‘\'][^”"」』’\']{2,}[”"」』’\']')
_SA15_QUOTED_SPEECH_CUE_RE = re.compile(
    r"(?:(?<!无)(?<!不)(?<!没)(?:说|道|喊|唱|念|读|旁白|独白|配音|台词|口播|问道|答道|低语|轻声|高喊)"
    r"[^。\n]{0,16}[“\"「『][^”\"」』]{2,}[”\"」』]"
    r"|[“\"「『][^”\"」』]{2,}[”\"」』][^。\n]{0,12}"
    r"(?<!无)(?<!不)(?<!没)(?:说|道|喊|唱|念|读|旁白|独白|配音|台词|口播|问道|答道|低语|轻声|高喊))"
)
_GENERIC_REF_TITLES = frozenset({"图片", "视频", "音频", "文本", "image", "video", "audio", "text"})


def _classify_video_polish_dialect(model_spec: str | None) -> str:
    """Classify video `model_spec` into `'s2v' | 'kling_omni' | 'kling' | 'minimax' | 'bailian' | 's20' | 's25'`."""
    low = (model_spec or "").strip().lower()
    if "wan2.2-s2v" in low or low in ("s2v", "dashscope:s2v", "bailian:s2v"):
        return "s2v"
    if "kling-v3-omni" in low or "v3-omni" in low:
        return "kling_omni"
    if low.startswith("kling:") or "kling" in low:
        return "kling"
    if low.startswith("minimax:") or "hailuo" in low or "minimax-" in low:
        return "minimax"
    if low.startswith(("dashscope:", "bailian:")) or "happywan" in low or "wan3" in low:
        return "bailian"
    if _is_seedance_2_0_model(model_spec):
        return "s20"
    return "s25"


def _is_non_sa15_explicit_audio_model(model_spec: str | None) -> bool:
    low = (model_spec or "").strip().lower()
    if not low or is_seed_audio_1_5_model(model_spec):
        return False
    return (
        low.startswith(("minimax:", "dashscope:", "deepseek:"))
        or "speech-2.8" in low
        or "music-3.0" in low
        or "cosyvoice" in low
        or "qwen3-tts" in low
        or "qwen-tts" in low
        or "seed-icl" in low
        or "seed-audio-1.0" in low
    )


def _card_has_voice_binding(mc: dict[str, Any]) -> bool:
    if not isinstance(mc, dict):
        return False
    c_vcl = str(mc.get("voice_clone_id") or "").strip()
    c_vref = str(mc.get("voice_reference_audio_url") or "").strip()
    c_vms = str(mc.get("voice_model_spec") or "").strip()
    c_vid = str(mc.get("voice_id") or "").strip()
    return bool(c_vcl or c_vref or c_vms or (c_vid and c_vid.lower() != "auto"))


def _count_matched_card_visual_refs(
    matched_cards: list[dict[str, Any]] | None,
    *,
    upstream_img_nodes: list[CanvasNode] | None = None,
    ark_enabled: bool = True,
) -> int:
    if not matched_cards:
        return 0
    seen_nids = {sn.id for sn in (upstream_img_nodes or ()) if sn is not None}
    seen_urls = {
        str((sn.output or {}).get("url") or "").strip()
        for sn in (upstream_img_nodes or ())
        if sn is not None and str((sn.output or {}).get("url") or "").strip()
    }
    cnt = 0
    for mc in matched_cards:
        if not isinstance(mc, dict):
            continue
        c_urls = [
            str(u or "").strip()
            for u in list(mc.get("reference_image_urls") or [])
            if str(u or "").strip() and (ark_enabled or not str(u or "").strip().startswith(("asset://", "asset-")))
        ]
        c_sids = [str(sid or "").strip() for sid in list(mc.get("source_node_ids") or []) if str(sid or "").strip()]
        c_ark = str(mc.get("ark_asset_id") or "").strip() if ark_enabled else ""
        has_new_url = any(u not in seen_urls for u in c_urls)
        has_new_sid = any(sid not in seen_nids for sid in c_sids)
        if has_new_url or has_new_sid or (c_ark and c_ark not in seen_urls):
            cnt += 1
            for u in c_urls:
                seen_urls.add(u)
            for sid in c_sids:
                seen_nids.add(sid)
            if c_ark:
                seen_urls.add(c_ark)
    return cnt


def _format_kling_omni_ref_mapping(ref_mapping: dict[str, Any] | None) -> str:
    if not isinstance(ref_mapping, dict):
        return ""
    bits: list[str] = []
    for idx, entry in enumerate(list(ref_mapping.get("images") or [])[:7], start=1):
        lbl = str(entry[1] if isinstance(entry, (list, tuple)) and len(entry) >= 2 else entry).strip()
        bits.append(f"<<<image_{idx}>>>={lbl or f'参考图{idx}'}")
    for idx, entry in enumerate(list(ref_mapping.get("videos") or [])[:3], start=1):
        lbl = str(entry[1] if isinstance(entry, (list, tuple)) and len(entry) >= 2 else entry).strip()
        bits.append(f"<<<video_{idx}>>>={lbl or f'参考视频{idx}'}")
    return ", ".join(bits)


def _format_bailian_video_ref_mapping(ref_mapping: dict[str, Any] | None) -> str:
    if not isinstance(ref_mapping, dict):
        return ""
    bits: list[str] = []
    for idx, entry in enumerate(list(ref_mapping.get("images") or [])[:10], start=1):
        lbl = str(entry[1] if isinstance(entry, (list, tuple)) and len(entry) >= 2 else entry).strip()
        bits.append(f"图{idx}={lbl or f'参考图{idx}'}")
    for idx, entry in enumerate(list(ref_mapping.get("videos") or [])[:5], start=1):
        lbl = str(entry[1] if isinstance(entry, (list, tuple)) and len(entry) >= 2 else entry).strip()
        bits.append(f"视频{idx}={lbl or f'参考视频{idx}'}")
    for idx, entry in enumerate(list(ref_mapping.get("audios") or [])[:5], start=1):
        lbl = str(entry[1] if isinstance(entry, (list, tuple)) and len(entry) >= 2 else entry).strip()
        bits.append(f"音频{idx}={lbl or f'参考音频{idx}'}")
    return ", ".join(bits)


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


def _infer_ratio_bucket_simple(width: Any, height: Any) -> str:
    try:
        w = float(width or 0)
        h = float(height or 0)
    except (TypeError, ValueError):
        return ""
    if w <= 0 or h <= 0:
        return ""
    r = w / h
    buckets = (
        ("16:9", 16 / 9),
        ("9:16", 9 / 16),
        ("1:1", 1.0),
        ("4:3", 4 / 3),
        ("3:4", 3 / 4),
        ("3:2", 3 / 2),
        ("2:3", 2 / 3),
        ("4:5", 4 / 5),
        ("21:9", 21 / 9),
    )
    return min(buckets, key=lambda item: abs(item[1] - r))[0]


def _detect_unused_video_refs(
    ref_mapping: dict[str, Any] | None,
    draft_prompt: str,
) -> list[str]:
    """Return connected `@图片N/@视频N/@音频N` tokens not referenced in `draft_prompt`."""
    if not ref_mapping or ref_mapping.get("use_frame_roles"):
        return []
    draft = (draft_prompt or "").strip()
    if not draft:
        return []
    draft_low = draft.lower()
    all_entries: list[tuple[str, str, str]] = []
    for idx, lbl in enumerate(list(ref_mapping.get("images") or []), start=1):
        all_entries.append((f"@图片{idx}", f"图片{idx}", str(lbl or "").strip()))
    for idx, lbl in enumerate(list(ref_mapping.get("videos") or []), start=1):
        all_entries.append((f"@视频{idx}", f"视频{idx}", str(lbl or "").strip()))
    for idx, lbl in enumerate(list(ref_mapping.get("audios") or []), start=1):
        all_entries.append((f"@音频{idx}", f"音频{idx}", str(lbl or "").strip()))
    if len(all_entries) < 2:
        return []

    mentioned_count = 0
    unused: list[str] = []
    for at_tok, bare_tok, lbl in all_entries:
        clean_lbl = re.sub(r"\([^)]*\)|（[^）]*）", "", lbl).strip()
        is_hit = (
            bool(re.search(rf"{re.escape(at_tok)}(?!\d)", draft))
            or bool(re.search(rf"{re.escape(bare_tok)}(?!\d)", draft))
            or (len(clean_lbl) >= 2 and clean_lbl.lower() not in _GENERIC_REF_TITLES and clean_lbl.lower() in draft_low)
        )
        if is_hit:
            mentioned_count += 1
        else:
            unused.append(f"{at_tok}({lbl})" if lbl else at_tok)
    return unused if mentioned_count >= 1 and unused else []


def _detect_video_compat_gate(
    vmode: str,
    eff_params: dict[str, Any],
    upstream_vid_nodes: list[CanvasNode],
    draft_prompt: str,
) -> str | None:
    """Detect Seedance reference-mode aspect/duration compatibility gate (>0.3s or aspect change)."""
    if vmode in ("edit", "extend", "first_last") or not upstream_vid_nodes:
        return None
    clean_p = (draft_prompt or "").strip()
    reasons: list[str] = []
    if any(kw in clean_p for kw in _VIDEO_COMPAT_ASPECT_KEYWORDS):
        reasons.append("草稿涉及参考视频改画幅/横竖屏转换")
    if _VIDEO_COMPAT_DURATION_RE.search(clean_p):
        reasons.append("草稿涉及参考视频改时长")

    target_ratio = str(eff_params.get("ratio") or "").strip().lower()
    target_dur = _parse_polish_duration_seconds(eff_params.get("duration"))
    for vn in upstream_vid_nodes[:2]:
        vout = dict(vn.output or {})
        vcfg_p = dict((vn.config or {}).get("params") or {})
        up_ratio = str(vout.get("ratio") or vcfg_p.get("ratio") or "").strip().lower() or _infer_ratio_bucket_simple(
            vout.get("width"), vout.get("height")
        )
        if (
            target_ratio
            and target_ratio != "adaptive"
            and up_ratio
            and up_ratio != "adaptive"
            and target_ratio != up_ratio
        ):
            reasons.append(f"目标画幅 {target_ratio} 与上游视频 {up_ratio} 不同")
        raw_ud = vout.get("duration")
        if raw_ud is not None and not isinstance(raw_ud, bool) and target_dur is not None and target_dur > 0:
            try:
                ud_f = float(raw_ud)
                if ud_f > 3600.0:
                    ud_f /= 1000.0
                if ud_f > 0 and abs(float(target_dur) - ud_f) > 0.3:
                    reasons.append(f"目标时长 {target_dur}s 与上游视频 {ud_f:.1f}s 差值 >0.3s")
            except (TypeError, ValueError):
                pass
    if not reasons:
        return None
    return "；".join(dict.fromkeys(reasons))


def _build_polish_system_prompt(
    modality: str,
    params: dict[str, Any],
    *,
    model_spec: str | None = None,
    draft_prompt: str = "",
    has_audio_video_ref: bool = False,
    has_multi_assets: bool = False,
    unused_video_refs: list[str] | None = None,
    video_compat_gate_reason: str | None = None,
    has_image_refs: bool = False,
    trigger_visual_to_audio: bool = False,
) -> str:
    if modality == "video":
        low_m = (model_spec or "").strip().lower()
        dialect = _classify_video_polish_dialect(model_spec)
        if dialect == "kling_omni":
            engine_label = "可灵 Kling 3.0 Omni"
        elif dialect == "kling":
            engine_label = "可灵 Kling 4.5 Preview" if "4.5" in low_m else "可灵 Kling 3.0"
        elif dialect == "minimax":
            engine_label = "海螺 MiniMax H3" if ("h3" in low_m) else "海螺 Hailuo 2.3"
        elif dialect == "bailian":
            engine_label = "阿里云百炼万相 Wan 3.0" if "wan3" in low_m else "阿里云百炼 HappyWan"
        elif dialect == "s20":
            engine_label = "Seedance 2.0"
        else:
            engine_label = "Seedance 2.6" if ("2-6" in low_m or "2.6" in low_m) else "Seedance 2.5"
        vmode = str(params.get("omni_reference_task_type") or params.get("video_mode") or "").strip().lower()
        dur_sec = _parse_polish_duration_seconds(params.get("duration"))
        is_long_or_multishot = bool(
            has_multi_assets
            or (dur_sec is not None and (dur_sec > 8 or dur_sec == -1))
            or any(k in (draft_prompt or "") for k in ("镜头", "分镜", "切镜", "切换", "转场", "阶段"))
        )
        word_budget = (
            "按多素材职责绑定、事件阶段与可观察结束状态充分展开，不硬性截断字数"
            if is_long_or_multishot
            else "100~220字（短单镜保持聚焦精炼）"
        )

        if dialect == "kling_omni":
            return (
                f"你是 Lumen 影视工作室的 {engine_label} 专业导演提示词扩写师。\n"
                "硬性规则（可灵 Omni 官方多模态语法）：\n"
                "1. **参考素材标记规范**：必须使用可灵 Omni 官方尖括号标记 "
                "`<<<image_1>>>`、`<<<image_2>>>`、`<<<video_1>>>` 指代参考图与参考视频"
                "（若草稿含有 `@图片1`/`图1`/`@视频1`，请严格按参考序号映射替换为对应的 "
                "`<<<image_N>>>`/`<<<video_N>>>`；同时原样保留任何 `@角色名`）。\n"
                "2. **严禁混入异厂方言**：**绝对禁止**输出 `@图片N`/`@视频N`/`@音频N`，"
                "**绝对禁止**输出 Seedance `【生成目标】`/`【事件脚本】`/`【未采用素材】` 结构头，"
                "**绝对禁止**使用 `{台词}`、`<音效>`、`(配乐)` 四通道括号语法！\n"
                "3. 聚焦大动态镜头调度（推/拉/摇/移/跟/环绕/手持焦点跟随）、"
                "人物物理受力动作链、微表情变化与电影级光影质感；"
                "如有对白或环境声，用自然中文平实写出（如 `角色低声说：“……”`）。\n"
                f"4. 直接输出润色后的纯文本中文提示词（{word_budget}），"
                "严禁加外层引号、Markdown 代码块或任何解释前后缀。"
            )
        if dialect in ("kling", "minimax"):
            focus_hint = (
                "聚焦大动态物理爆发动作、连贯运动轨迹、镜头推拉跟移与景深光影层次"
                if dialect == "kling"
                else (
                    "聚焦细腻人物微表情（眼神流转、呼吸起伏、嘴角细微牵动）、自然肢体表演、平稳电影感运镜与真实光影色调"
                )
            )
            return (
                f"你是 Lumen 影视工作室的 {engine_label} 专业导演提示词扩写师。\n"
                "硬性规则（纯净电影镜头语法）：\n"
                "1. 严格保留用户核心剧情意图及任何 `@角色名` 标记，"
                "**严禁**输出 `@图片1`/`@视频1`/`<<<image_1>>>` 等编号标签。\n"
                "2. **严禁混入 Seedance 方言**：**绝对禁止**输出 "
                "`【生成目标】`/`【参考素材职责】`/`【未采用素材】`/`【事件脚本】`/`【保持一致】` 结构头，"
                "**绝对禁止**使用 `{台词}`、`<音效>`、`(配乐)` 四通道括号！\n"
                f"3. {focus_hint}；严禁把节点 duration/ratio 参数值或 `0-3s` 数字时间戳硬写进正文；"
                "如有声音或对白需求，用自然电影语言描写。\n"
                f"4. 直接输出润色后的纯文本中文提示词（{word_budget}），"
                "严禁加外层引号、Markdown 代码块或任何解释前后缀。"
            )
        if dialect == "bailian":
            return (
                f"你是 Lumen 影视工作室的 {engine_label} 专业导演提示词扩写师。\n"
                "硬性规则（阿里云百炼万相官方自然电影语法）：\n"
                "1. **参考素材标记规范**：若连接了参考图/视频/音频，"
                "统一使用百炼自然标记 `图1`、`图2`、`视频1`、`音频1` 指代"
                "（如草稿写了 `@图片1`/`@视频1`/`@音频1`，请转换为 `图1`/`视频1`/`音频1`；"
                "同时原样保留 `@角色名`，如 `@角色名（图1）`）。\n"
                "2. **严禁混入异厂括号方言**：**严禁**输出 Seedance `【生成目标】`/`【事件脚本】` 结构头，"
                "**严禁**使用 `{台词}`/`<音效>`/`(音乐)` 或 `<<<image_1>>>` 符号；"
                "对白、环境音效与配乐请用自然中文流畅融入镜头叙事"
                "（如 `角色转身说道：“……”，伴随远处海浪与低沉大提琴氛围`）。\n"
                "3. 补充景别机位、多节拍连贯叙事动作、"
                "镜头运动（推/拉/摇/移/跟/环绕/固定机位）、光影色调氛围与自然物理真实感；"
                "严禁输出任何 `asset-` / `asset://` 原始资产 ID。\n"
                f"4. 直接输出润色后的纯文本中文提示词（{word_budget}），"
                "严禁加外层引号、Markdown 代码块或任何解释前后缀。"
            )
        elif dialect == "s20":
            mode_rule = ""
            if vmode == "edit":
                mode_rule = (
                    "- 当前为 2.0 视频编辑模式：必须以 `严格编辑 @视频1` 开头并使用清晰编辑动词"
                    "（增加/删除/修改/替换/改成），写明其余画面构图、主体与光影保持原样；"
                    "**严禁出现「参考 @视频1 / 参考视频1」字样**！\n"
                )
            elif vmode == "extend":
                mode_rule = (
                    "- 当前为 2.0 视频延长模式：必须写 `向前延长 @视频1` 或 `向后延长 @视频1`，"
                    "清晰描写承接原视频首/尾帧的自然延续动作、主体拓扑单一连续与平滑运镜；"
                    "**严禁出现「参考 @视频1 / 参考视频1」字样**！\n"
                )
            elif vmode == "first_last":
                mode_rule = (
                    "- 当前为首尾帧过渡模式：聚焦首帧到尾帧之间的物理连贯动作与平滑运镜过渡，"
                    "不要写 `@图片N` 编号引用。\n"
                )
            else:
                mode_rule = (
                    "- 若存在多参考素材，按首次出场顺序绑定角色"
                    "（写法如 `角色（@图片1）……`，避免 `@图片1` 裸接动词产生数字粘连）。\n"
                )
            model_rules = (
                "2. Seedance 2.0 专属编排与必挂兜底铁律：\n"
                "- **A/B 复杂度分流**：简单单镜/单主体用紧凑 1 段式；"
                "复杂多镜/多角色用 3 段式并配 `镜头1 / 镜头2 / 镜头3` 切镜结构，"
                "**禁止使用具体秒数时间戳（如 0-3秒）**；动作设计以低缓、流畅、物理可控的小动作为主。\n"
                f"{mode_rule}"
                "- 镜头运动用自然语言描述（推/拉/摇/移/跟/环绕/固定机位，禁止写 `camera_fixed`）。\n"
                "- **2.0 必挂兜底包**：文末必须补齐画质清晰、主体五官/结构稳定、无水印无 Logo 约束；"
                "多人同框补「人物身份分明不串脸、不出现双胞胎/复制人」；无屏幕字幕需求补「画面纯净无任何字幕」。\n"
            )
            common_director_rules = (
                "3. 避坑与符号底线：\n"
                "- 优先使用官方四通道符号：`()` 音乐、`<>` 音效（禁包人物/道具名）、"
                "`{}` 台词（外语标明 `语种+口音/表达+说话人+{台词}`，严禁复述台词解释语气）、"
                "`【】` 画面字幕（正文非字幕禁随意用 `【】`）。\n"
                "- 防瞳孔发光：写「人物为正常人眼、不发光」；严禁输出 `asset-` / `asset://` 原始资产 ID。\n"
            )
        else:
            mode_rule = ""
            if vmode == "edit":
                mode_rule = (
                    "- 当前为 2.5 视频编辑（edit）五段母版模式：\n"
                    "  ① 明确声明 `@视频1是唯一编辑母版` 并含官方触发词"
                    "（`编辑视频/增加/加上/删除/去掉/修改/替换/改成`）；\n"
                    "  ② 逐项写清具体修改对象与目标效果"
                    "（动态主体替换须写「运动槽位覆盖」：新主体沿原主体轨迹与节拍运动）；\n"
                    "  ③ 若为纯声音/台词编辑，明示锁死原视频全部画面、口型、景别、光影与节奏不变；\n"
                    "  ④ 末尾必附范围闭环兜底句："
                    "`除以上修改对象外，原视频其余主体、构图、景别、光影、节奏与声音严格保持原样。`；\n"
                    "  ⑤ **严禁写「请注意这不是视频编辑。」**，且不要把编辑与延长混写进同一次生成。\n"
                )
            elif vmode == "extend":
                mode_rule = (
                    "- 当前为 2.5 视频延长（extend）模式：\n"
                    "  ① 必含触发词 `向前延长@视频1` 或 `向后延长@视频1`"
                    "（单段延长仅描写新增片段；需与原视频连播才写「最后接@视频1」）；\n"
                    "  ② 写清边界衔接：向后延长首画面直接承接 `@视频1` 尾帧，向前延长尾画面自然衔接 `@视频1` 首帧；\n"
                    "  ③ 必加拓扑防分裂锁：`同一主体保持单一连续实例，不复制分裂`；\n"
                    "  ④ 向前延长必加防剧透约束：`@视频1中后续才出现的角色、道具与特效不得提前出现`；\n"
                    "  ⑤ **严禁写「请注意这不是视频编辑。」**。\n"
                )
            elif vmode == "first_last":
                mode_rule = (
                    "- 当前为首尾帧（first_last）模式：聚焦首帧至尾帧之间的自然物理运动、可观察情绪变化与平滑运镜，"
                    "不要编造 `@图片N` 编号。\n"
                )
            else:
                compat_clause = (
                    f"- **⚠️ 画幅/时长兼容性闸门已触发**（{video_compat_gate_reason}）："
                    "**严禁使用任何编辑动词**（编辑/修改/替换/改成/删除/去掉/增加/加上），"
                    "并在【生成目标】句之后紧跟独立一句：`请注意这不是视频编辑。`\n"
                    if video_compat_gate_reason
                    else (
                        "- 如草稿涉及参考视频改画幅或改时长（非编辑/延长），走参考生成并禁写编辑动词；"
                        "否则**严禁无故写入「请注意这不是视频编辑。」**。\n"
                    )
                )
                unused_clause = (
                    f"- **未采用素材显式屏蔽**：以下已连入素材未在草稿中使用（{'、'.join(unused_video_refs)}），"
                    "若本镜确实不需要它们，请单列 `【未采用素材】` "
                    "显式声明「@图片X未参与本任务，不引入其主体/景物/风格」。\n"
                    if unused_video_refs
                    else ""
                )
                mode_rule = (
                    "- 参考素材绑定（防串脸/防串戏）：每个启用素材写清「用什么 + 不用什么」；"
                    "一行只绑 1 个主体（禁范围映射、禁单人图分饰两角），"
                    "避免 `@图片N` 裸接动词（写作 `角色（@图片N）`）；\n"
                    "- 若草稿在参考模式下指定首尾帧（软首尾帧），拆写独立双句："
                    "`@图片1作为首帧。` / `@图片2作为尾帧。` + `其余参考图不改变首尾帧构图`。\n"
                    f"{compat_clause}"
                    f"{unused_clause}"
                )
            model_rules = (
                "2. Seedance 2.5 专属导演铁律（严格参数分离）：\n"
                "- **叙事结构默认无数字阶段**：优先用 `阶段一 / 阶段二 / 阶段三`"
                "（每段聚焦单一主变化 + 可观察结束状态）+ `保持一致`；"
                "仅当用户草稿已给出时间戳或明确要求按秒卡点时，才使用连续整数秒（如 `0-3s / 3-6s`）；"
                "**严禁根据目标时长参数反造数字时间段，严禁把节点 duration/ratio 参数值写进提示词正文！**\n"
                "- **禁止滥挂 2.0 通用兜底包**：Seedance 2.5 **严禁自动追加**"
                "「高清画质/电影级/无水印/无Logo/防畸变/稳脸」等通用负向套话"
                "（仅保留剧情真正需要的一致性约束）。\n"
                "- 单镜单一主导运镜（推/拉/摇/移/跟/环绕/固定机位，禁止写 `camera_fixed`）；"
                "空间站位用门/桌/柜台等固定环境锚点（非仅画面左右），道具交接写清唯一归属防复制，"
                "动作先因后果，情绪外化为 2~4 个可观察微表情与动作。\n"
                f"{mode_rule}"
            )
            common_director_rules = (
                "3. 官方四通道符号与底线：\n"
                "- `()` 写音乐、`<>` 写音效（**严禁包裹人物/道具/场景名**）、"
                "`{}` 写台词（外语/特定口音写 `语种+口音/表达+说话人+{台词}` 防外语漂移中文，"
                "严禁复述台词解释语气；无对白镜头用四重锁：闭口 + 无旁白 + 仅保留指定环境声 + 无字幕标牌）、"
                "`【】` 专用于画面可见字幕（仅允许官方 2.5 顶层结构头如 "
                "`【生成目标】`/`【参考素材职责】`/`【未采用素材】`/`【事件脚本】`/`【保持一致】`，"
                "正文叙事严禁随意使用 `【】`）。\n"
                "- 防瞳孔异常发光：避免「眼中发光/瞳孔放光」，改写「人物为正常人眼、不发光，眼神坚定」。\n"
                "- 严禁在提示词中输出任何 `asset-` / `asset://` 原始资产 ID；"
                "复杂精确屏幕文字/字幕留待后期 `video_clip` 烧录。\n"
            )
        return (
            f"你是 Lumen 影视工作室的 {engine_label} 专业导演提示词扩写师。\n"
            "硬性规则：\n"
            "1. 严格保留用户原意以及所有 `@引用` 标记"
            "（如 `@角色名`、`@节点名`、`@图片N`、`@视频N`、`@音频N`，必须原封不动保留标记本身！）。\n"
            f"{model_rules}"
            f"{common_director_rules}"
            f"4. 直接输出润色后的纯文本中文提示词（{word_budget}），"
            "严禁加外层引号、Markdown 代码块或任何解释前后缀。"
        )
    if modality == "image":
        low_im = (model_spec or "").strip().lower()
        is_qwen_img = "qwen-image" in low_im
        is_wan_img = "wan2.7-image" in low_im or ("wan2.7" in low_im and "image" in low_im)
        im_label = (
            "阿里云百炼 Qwen-Image 3.0 Pro"
            if is_qwen_img
            else "阿里云百炼万相 Wan 2.7 Image Pro"
            if is_wan_img
            else "Seedream 5.0 Pro"
            if "5-0-pro" in low_im or "5.0-pro" in low_im
            else "Seedream 5.0 Flash"
            if "flash" in low_im
            else "Seedream 5.5"
        )
        is_ld = _coerce_param_bool(params.get("layer_decomposition")) and not (is_qwen_img or is_wan_img)
        is_trans = (
            _coerce_param_bool(params.get("transparent_bg"))
            or str(params.get("background") or "").strip().lower() == "transparent"
        ) and not (is_qwen_img or is_wan_img)
        if is_ld:
            img_mode_rule = (
                "2. 当前为图层拆解模式：保持指令简洁精准，清晰列出需拆离的前景主体、文字元素与底层背景层次，"
                "不要重写画面风格或编造原图不存在的元素（若原意为自动全拆保持极简即可）。\n"
            )
        elif is_trans:
            img_mode_rule = (
                "2. 当前为透明底 RGBA / 抠图模式：重点描述主体完整轮廓、细节、发丝/边缘材质与柔和受光，"
                "明确输出纯透明背景，严禁描写复杂背景环境。\n"
            )
        elif has_image_refs:
            img_mode_rule = (
                "2. 当前为参考图/多轮编辑模式：严格对照提供的 `图1 / 图2` 确定性映射精准指代各参考图，"
                "明确写清「修改什么」以及「保持什么不变」（五官、构图、光影或其余区域）；"
                "涉及跨图放置或涂鸦标注图编修时写清「移除所有标注/涂鸦线条」。\n"
            )
        elif is_qwen_img:
            img_mode_rule = (
                "2. 发挥 Qwen-Image 3.0 Pro 中英海报排版与字体渲染专长：补充视觉层级、构图版式、材质光影与色调；"
                "凡涉及标题/标语/海报文字，必须用引号写清逐字准确的文本内容、字体气质（如粗黑体/手写书法/衬线体）与版面位置。\n"
            )
        else:
            img_mode_rule = (
                "2. 补充主体外观细节、构图景别与透视层次、光影色温、材质肌理与统一艺术画风氛围；"
                "如需画面文字（支持 14 语种原生文字），用引号写清精确文字内容与版式位置。\n"
            )
        return (
            f"你是 Lumen 视觉工作室的 {im_label} 专业美术提示词扩写师。\n"
            "硬性规则：\n"
            "1. 严格保留用户原意、所有 `@引用` 标记（如 `@角色名`、`@节点名`、`图1`/`图2`），"
            "**并必须原封不动逐字符保留任何 `<point>...</point>` 与 `<bbox>...</bbox>` "
            "交互坐标标签（严禁删改数字或格式）！**\n"
            f"{img_mode_rule}"
            "3. 直接输出润色后的纯文本提示词（80~200字），严禁加外层引号、标题、Markdown 代码块或任何解释前后缀。"
        )
    if modality == "audio":
        low_am = (model_spec or "").strip().lower()
        is_minimax_speech = "speech-2.8" in low_am or (low_am.startswith("minimax:") and "music" not in low_am)
        is_minimax_music = "music-3.0" in low_am or "minimax:music" in low_am
        purpose = str(params.get("purpose") or "music").strip().lower()
        audio_task_type = str(params.get("audio_task_type") or "").strip().lower()
        is_sep = audio_task_type in ("separate", "split", "stem", "stems") or (
            audio_task_type not in ("generate", "dubbing", "dub", "translate_dub")
            and purpose in ("separate", "split", "stem", "stems")
        )
        is_sa15 = not _is_non_sa15_explicit_audio_model(model_spec) and (
            is_seed_audio_1_5_model(model_spec) or is_sep or has_audio_video_ref
        )
        if is_minimax_speech:
            return (
                "你是 MiniMax Speech 2.8 专业配音台词与副语言韵律润色师。\n"
                "硬性规则：\n"
                "1. **仅输出纯朗读台词正文**：严禁添加任何导演前缀（如 `参考 @音频1…说：`）、"
                "`40.00 kHz` 规格头、角色冒号或中文括号舞台指示（如 `（开心地）`）。\n"
                "2. **支持并原样保留副语言与停顿标签**：保留草稿已有的英文副语言标签 "
                "`(laughs)`、`(sighs)`、`(gasps)`、`(coughs)`、`(chuckle)` "
                "与精确停顿标记 `<#0.5#>`（单位秒，0.01~99.99）；"
                "在情绪气口自然处可克制点缀上述官方标签增强真人呼吸与表演张力，绝不自造其他英文标签。\n"
                "3. 保持原意逐句自然顺口，直接输出纯文本台词，严禁加外层引号、Markdown 代码块或任何解释前后缀。"
            )
        if is_minimax_music:
            has_inline_lyric_tags = bool(
                re.search(
                    r"\[(?:verse|chorus|intro|outro|bridge|pre-chorus|hook|主歌|副歌)\b",
                    draft_prompt or "",
                    re.IGNORECASE,
                )
            )
            if has_inline_lyric_tags:
                return (
                    "你是 MiniMax Music 3.0 专业编曲风格与结构化歌词润色师。\n"
                    "硬性规则：\n"
                    "1. 开头用精炼的一句话刻画曲风流派（Genre）、情绪氛围（Mood）、"
                    "节拍速度（BPM/Tempo）、主奏编曲乐器与人声质感；\n"
                    "2. 下方保留并规整 `[Intro]` / `[Verse]` / `[Chorus]` / `[Bridge]` / `[Outro]` "
                    "段落标签与歌词押韵律动（忠实保留用户核心词句）；\n"
                    "3. 严禁输出 `40.00 kHz` 规格头、Markdown 代码块或任何解释说明。"
                )
            return (
                "你是 MiniMax Music 3.0 专业音乐制作与编曲风格提示词扩写师。\n"
                "硬性规则：\n"
                "1. 保留用户原意，聚焦扩写曲风流派（Genre）、情绪张力（Mood）、"
                "速度律动（BPM/Groove）、核心乐器编配层次、人声/纯器乐定位与录音室混音空间质感（60~160字）；\n"
                "2. 若节点已单独填写歌词或开启纯音乐模式，请只输出纯粹的音乐风格编曲提示词"
                "（不要在风格框里重复编造整首歌词，严禁加 `40.00 kHz` 规格头）；\n"
                "3. 直接输出纯文本提示词，不加外层引号、标题、Markdown 代码块或解释。"
            )
        if is_sep:
            return (
                "你是火山方舟 Seed Audio 1.5 音频分轨（separate_audio）专业提示词扩写师。\n"
                "必须严格遵守官方分轨核心铁律：\n"
                "1. 仅用听觉特征描述目标音轨（性别/音区/音色质感/语种、乐器类型、音效听感），"
                "严禁写入衣服颜色、站位等任何不可听的视觉信息。\n"
                "2. **正向定义为主**：清晰界定每轨保留的听觉目标（最多 6 轨，1 目标 = 1 轨），"
                "**避免罗列大量无关排除声源以防反向串音**。\n"
                "3. 多人对话、同性别或长音频拆分时，务必保留 "
                "**1~3 句带原始标点的代表性原话台词**辅助精准分离（绝不改写原词）。\n"
                "4. 音乐/伴奏轨默认仅分离纯器乐，若需保留歌曲演唱人声或和声，必须显式写明「包含男声/女声演唱部分」。\n"
                "5. 音效轨按「材质 + 动作 + 听感质感」具体描述。\n"
                "6. **严禁**在分轨指令中添加 `40.00 kHz` 音频规格头或电影声景风格修饰；"
                "直接输出清晰、可直接执行的中文分轨指令正文，不加 Markdown 代码块或任何解释前后缀。"
            )
        if is_sa15:
            has_quoted_dlg = bool(_SA15_QUOTED_SPEECH_CUE_RE.search(draft_prompt or ""))
            is_pure_music_sfx_15 = purpose in ("music", "sfx") and not has_quoted_dlg
            v2a_block = (
                "\n【跨模态转写：画面脚本 → 声音脚本 5 条铁律】\n"
                "A. 剥离纯视觉指令（画幅/4K/景别/运镜/镜头编号），仅保留有声学意义的空间混响与物体材质线索；"
                "**严禁删除或改动台词引号内的任何字词（含 4K/16:9 等产品词）**；\n"
                "B. **过滤所有 `【】` 屏幕字幕/招牌/花字（绝不朗读）**；"
                "将 `{台词}` 转为 `角色（已知属性，@音频X）说：“原台词”`，`()` 转为配乐，`<>` 转为动作/环境音效；\n"
                "C. **严守 6 大反幻觉禁令**：推拉摇移运镜≠呼啸风声、雨后湿街≠正在下雨、"
                "静物特写≠喷洒/开盖/咔哒声、慢放≠台词变慢、人物闭眼≠叹气声、胶片颗粒≠底噪"
                "（高速行车不默认燃油引擎/急刹）；\n"
                "D. 时间双轨锁：绝不把 `镜头1/2` 或上游视频总时长反算编造为 `[0.0s:5.0s]` 数字时间轴；\n"
                "E. 无对白风景/产品画面仅输出纯声景或纯器乐配乐，严禁擅自编造旁白或台词。\n"
                if trigger_visual_to_audio
                else ""
            )
            if is_pure_music_sfx_15:
                return (
                    "你是火山方舟 Seed Audio 1.5 纯器乐配乐与环境声景提示词扩写师。\n"
                    "硬性规则（Seed Audio 1.5 原生支持无台词纯音乐与纯音效）：\n"
                    "1. **严禁编造任何对白、旁白或歌词**！背景音乐仅限纯器乐演奏（禁人声歌唱）。\n"
                    "2. 精准刻画曲风流派、核心乐器编配、速度律动、空间声场混响、"
                    "动态起伏与自然收尾淡出（纯音效写清声源材质、动作与环境空间感）。\n"
                    "3. **时间轴授权锁**：严禁凭空自造 `[0.0s:5.0s]` 或 `<end_of_timestamp>` 时间轴"
                    "（仅用户草稿已提供或明确要求时使用）。\n"
                    "4. 完整成片声景可选在开头加 `音频规格：采样率约为40.00 kHz，双声道。整体为……风格。`；"
                    "保留所有 `@音频N`/`@引用` 标记。\n"
                    f"{v2a_block}"
                    "5. 直接输出润色后的纯文本中文声音提示词，严禁输出 Markdown 代码块或任何解释前后缀。"
                )
            return (
                "你是火山方舟 Seed Audio 1.5 专业声音导演与提示词扩写师。\n"
                "硬性规则（严格遵循官方 `seed-audio-1-5-pe` 四大铁律）：\n"
                '1. **台词 100% 逐字保真**：双引号（“...” 或 "..."）清晰包裹原台词，'
                "**零增删改字、零改动数字或叠词**（仅可微调句间标点）；"
                "重音与语气强调写在引号外（如 `重音轻落在“...”`）；"
                "严禁朗读屏幕字幕或招牌；原样保留所有 `@音频N` / `@引用` 标记。\n"
                "2. **严禁脑补未提供的音色 6 要素**："
                "标准格式为 `角色（用户已给固有属性，@音频X）以…语气/语速说：“原台词”`——"
                "**绝不猜填用户未给出的年龄、性别、音区、音色质感或口音**"
                "（仅当用户明确要求从零设计新音色且无 `@音频X` 时，才按 6 要素具体刻画，禁用「好听/高级」等空词）；"
                "电话/对讲机/哭腔/远近距离等渠道与表演提示写在括号外。\n"
                "3. **时间轴授权锁**：**严禁仅凭总时长、镜头号或参考视频自造 `[0.0s:5.0s]` 时间轴、"
                "`<end_of_timestamp>` 或硬塞 `[整体要求]/[Speakers]/[Timeline]` 三段头**——"
                "仅当用户草稿已给出或明确要求卡点时间轴时，才使用 `[0.0s:5.0s]` 格式并注明不朗读时间码与说明。\n"
                "4. **克制声景、规格头与语速容量**：不机械堆砌 `【录音约束】`，"
                "不硬凑 3~5 条音效，无人声时不盲目压低配乐；"
                "完整成片声景（非纯干声）可选开头附 `音频规格：采样率约为40.00 kHz，双声道。整体为……风格。`；"
                "中文语速容量约 3~5 字/秒，如明显偏紧保持原台词一字不删，仅用紧凑语速与自然衔接适配。\n"
                "5. TA2A/参考音频绑定：若已连接参考音频或角色音色，务必按提供的 `@音频N` 序号绑定对应说话人。\n"
                f"{v2a_block}"
                "6. 直接输出润色后的完整中文声音脚本正文，保留台词引号，严禁输出 Markdown 代码块或任何解释前后缀。"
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
            if len(txt) >= 2 and txt[0] == q_open and txt[-1] == q_close and q_close not in txt[1:-1]:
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
            and caller_purpose not in ("dubbing", "dub", "translate_dub", "separate", "split", "stem", "stems")
            and str(eff_params.get("purpose") or "").strip().lower()
            in ("dubbing", "dub", "translate_dub", "separate", "split", "stem", "stems")
        ):
            eff_params["purpose"] = "voice" if is_seed_audio_1_5_model(node_model_spec) else "music"
        elif (
            audio_task_type in ("separate", "split", "stem", "stems")
            and caller_purpose not in ("dubbing", "dub", "translate_dub")
            and str(eff_params.get("purpose") or "").strip().lower() in ("dubbing", "dub", "translate_dub")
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

    if eff_modality == "audio" and bool((payload.model or "").strip()) and not is_seed_audio_1_5_model(payload.model):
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
    if eff_modality == "video" and _classify_video_polish_dialect(node_model_spec) == "s2v":
        raise HTTPException(
            status_code=400,
            detail="万相 Wan 2.2 数字人口型由输入人像与音频直驱，无需文本提示词润色",
        )

    clean_prompt = (payload.prompt or "").strip()
    if not clean_prompt:
        raise HTTPException(status_code=400, detail="提示词不能为空")
    if len(clean_prompt) > 10000:
        raise HTTPException(status_code=400, detail="提示词长度不能超过 10000 字符")
    _explicit_sa15_len = eff_modality == "audio" and (
        is_seed_audio_1_5_model(node_model_spec)
        or audio_task_type in ("separate", "split", "stem", "stems")
        or purpose in ("separate", "split", "stem", "stems")
    )
    if len(clean_prompt) > 4000 and eff_modality != "audio":
        raise HTTPException(status_code=400, detail="提示词长度不能超过 4000 字符")

    models = await resolve_user_registry(db, current_user.id)

    llm_candidates: list[tuple[Any, str, dict[str, Any], bool, bool]] = []
    if models.settings.deepseek_api_key:
        p_ds, m_ds = models.resolve_agent_llm("deepseek:deepseek-flash")
        llm_candidates.append((p_ds, m_ds, {"thinking_effort": "none"}, False, True))
    if models.settings.volcengine_ark_api_key:
        p_ark, m_ark = models.resolve_llm()
        llm_candidates.append((p_ark, m_ark, {}, False, True))
    if getattr(models.settings, "dashscope_api_key", None):
        p_qwen, m_qwen = models.resolve_llm("dashscope:qwen3.8-omni-flash")
        llm_candidates.append((p_qwen, m_qwen, {}, False, True))
    if getattr(models.settings, "minimax_api_key", None):
        p_mm, m_mm = models.resolve_llm("minimax:MiniMax-M4")
        llm_candidates.append((p_mm, m_mm, {"reasoning_effort": "low"}, False, False))

    if not llm_candidates:
        raise HTTPException(
            status_code=400,
            detail="请先在「个人设置 → 模型服务」配置 DeepSeek、火山方舟、阿里云百炼或 MiniMax API Key",
        )
    llm_prov, llm_mid, extra_p, think_flag, primary_supports_vlm = llm_candidates[0]
    extra_p = dict(extra_p)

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

    # Hoist Canvas/CanvasFolder reads BEFORE releasing the read-only DB transaction for VLM/LLM I/O
    canvas = await db.get(Canvas, node.canvas_id)
    folder = await db.get(CanvasFolder, canvas.folder_id) if (canvas is not None and canvas.folder_id) else None
    canvas_media_by_id: dict[str, CanvasNode] = dict(src_by_id)
    if eff_modality in ("video", "image"):
        canvas_media_rows = (
            await db.scalars(
                select(CanvasNode).where(
                    CanvasNode.canvas_id == node.canvas_id,
                    CanvasNode.node_type.in_(("image", "video")),
                )
            )
        ).all()
        for cm_nd in canvas_media_rows:
            canvas_media_by_id.setdefault(cm_nd.id, cm_nd)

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

    # Release idle read-only transaction before concurrent VLM & main LLM network calls (BE-P0-1)
    await release_readonly_tx(db)

    client_ip = get_current_client_ip()
    user_creds = current_user.provider_credentials if isinstance(current_user.provider_credentials, dict) else None

    async def _run_quick_vlm(sn_ref: CanvasNode, enc_u: str | None) -> str:
        if not enc_u or not primary_supports_vlm:
            return ""
        vlm_req_kwargs: dict[str, Any] = {
            "model_id": llm_mid,
            "prompt": "请用80字以内客观简述这张参考画面的主体形象、构图景别与光影色调。",
            "image_urls": [enc_u],
            "thinking_enabled": False,
            "params": extra_p,
        }
        if "image_detail" in TextGenerationRequest.__dataclass_fields__:
            vlm_req_kwargs["image_detail"] = "low"
        quick_audit = await begin_audit(
            category="vlm",
            provider=getattr(llm_prov, "provider_name", None),
            model_id=llm_mid,
            action="polish_quick_vlm",
            input_summary=f"润色上游参考图速览: {(sn_ref.title or sn_ref.id)[:80]}",
            input_payload={"source_node_id": sn_ref.id, "image_count": 1},
            params={"image_detail": "low", **extra_p},
            user_id=current_user.id,
            canvas_id=node.canvas_id,
            node_id=sn_ref.id,
            client_ip=client_ip,
            preloaded_node=sn_ref,
        )
        try:
            with quick_audit.bind():
                cap_res = await asyncio.wait_for(
                    llm_prov.generate_text(TextGenerationRequest(**vlm_req_kwargs)),
                    timeout=8.0,
                )
        except BaseException as exc:
            st = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
            await quick_audit.finish(status=st, error=exc)
            raise
        cap_txt = (cap_res.text or "").strip()[:240]
        await quick_audit.finish(
            status="success",
            usage=getattr(cap_res, "usage", None),
            vendor_request_id=getattr(cap_res, "vendor_request_id", None),
            output_summary=cap_txt,
            output_payload={"text_length": len(cap_txt)},
        )
        return cap_txt

    uncaptioned_img_notes: list[str] = []
    if encoded_caption_targets:
        with audit_scope(
            user_id=current_user.id,
            canvas_id=node.canvas_id,
            node_id=node.id,
            client_ip=client_ip,
            user_provider_credentials=user_creds,
            preloaded_user=current_user,
            preloaded_canvas=canvas,
            preloaded_folder=folder,
        ):
            vlm_results = await asyncio.gather(
                *(_run_quick_vlm(sn_ref, enc_u) for sn_ref, enc_u in encoded_caption_targets),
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
        upstream_text = "\n".join([p for p in (upstream_text, *uncaptioned_img_notes) if p and p.strip()])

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
        folder_memories=(list((folder.settings or {}).get("memories") or []) if folder is not None else []),
        canvas_memories=(list((canvas.settings or {}).get("memories") or []) if canvas is not None else []),
    )

    raw_cids_list = list(
        dict.fromkeys(
            [
                *_as_str_list(eff_params.get("character_ids")),
                *_as_str_list(eff_params.get("_explicit_character_ids")),
            ]
        )
    )
    _pol_studio_mode = (
        str(
            eff_params.get("studio_mode")
            or eff_params.get("image_process_mode")
            or eff_params.get("studio_action")
            or eff_params.get("action")
            or eff_params.get("mode")
            or ""
        )
        .strip()
        .lower()
    )
    _pol_inpaint_meta = (
        eff_params.get("_ephemeral_inpaint") if isinstance(eff_params.get("_ephemeral_inpaint"), dict) else {}
    )
    if eff_modality == "image":
        _pol_skip_char_cards, _pol_require_at_char = classify_image_studio_char_card_policy(
            clean_prompt, eff_params, _pol_inpaint_meta
        )
    else:
        _pol_skip_char_cards, _pol_require_at_char = False, False
    matched_cards = (
        []
        if _pol_skip_char_cards
        else match_character_cards_in_prompt(
            clean_prompt,
            all_cards,
            None if _pol_require_at_char else (raw_cids_list or None),
            order_by_appearance=True,
            require_at_prefix=_pol_require_at_char,
        )
    )

    upstream_img_nodes = [sn for sn in src_nodes if sn.node_type == "image"]
    upstream_vid_nodes = [sn for sn in src_nodes if sn.node_type == "video"]
    upstream_aud_nodes = [sn for sn in src_nodes if sn.node_type == "audio"]
    has_audio_video_ref = bool(upstream_vid_nodes)

    # Partial-BYOK smart dialect inference when node has no explicit model pinned:
    # if Volcengine is unconfigured (or video duration > 30s with HappyWan configured) and user has
    # configured an alternative media vendor key, resolve target model so `/polish-prompt` uses
    # the matching vendor prompt dialect (`<<<image_1>>>` / `图1` / `(laughs)`).
    if node_model_spec is None and eff_modality in ("image", "video", "audio"):
        _p_set = models.settings
        _pol_ark_ok = bool(getattr(_p_set, "volcengine_ark_api_key", ""))
        _pol_sp_ok = bool(
            getattr(_p_set, "volcengine_speech_api_key", "")
            or (
                getattr(_p_set, "volcengine_speech_app_id", "")
                and getattr(_p_set, "volcengine_speech_access_token", "")
            )
        )
        _pol_icl_ok = bool(_pol_sp_ok and getattr(_p_set, "volcengine_icl_speaker_id", ""))
        _pol_ds_key_ok = bool(getattr(_p_set, "dashscope_api_key", ""))
        _pol_ds_full_ok = bool(_pol_ds_key_ok and getattr(_p_set, "dashscope_base_url", ""))
        _pol_mm_ok = bool(getattr(_p_set, "minimax_api_key", ""))
        _pol_kl_ok = bool(
            getattr(_p_set, "kling_api_key", "")
            or (getattr(_p_set, "kling_access_key", "") and getattr(_p_set, "kling_secret_key", ""))
        )
        _pol_dsk_ok = bool(getattr(_p_set, "deepseek_api_key", ""))
        _pol_dur_f = float(_parse_polish_duration_seconds(eff_params.get("duration")) or 0.0)
        if eff_modality == "audio":
            _has_any_media_audio_key = bool(_pol_sp_ok or _pol_ark_ok or _pol_ds_key_ok or _pol_mm_ok)
            _has_voice_bound_cards = any(_card_has_voice_binding(mc) for mc in (matched_cards or ()))
            _should_infer_pol_audio = bool(_has_any_media_audio_key or _has_voice_bound_cards)
            if _should_infer_pol_audio:
                inferred_aud_spec = resolve_audio_smart_default_with_cards(
                    title=node.title or "",
                    prompt=clean_prompt,
                    params=eff_params,
                    upstream_image_ref_count=len(upstream_img_nodes),
                    upstream_video_ref_count=len(upstream_vid_nodes),
                    upstream_audio_ref_count=len(upstream_aud_nodes),
                    has_multimodal_video_ref=bool(upstream_vid_nodes),
                    has_explicit_characters=bool(matched_cards or raw_cids_list),
                    ark_enabled=_pol_ark_ok,
                    speech_enabled=_pol_sp_ok,
                    volcengine_icl_enabled=_pol_icl_ok,
                    dashscope_enabled=_pol_ds_full_ok,
                    dashscope_key_enabled=_pol_ds_key_ok,
                    dashscope_audio_enabled=_pol_ds_key_ok,
                    minimax_enabled=_pol_mm_ok,
                    kling_enabled=_pol_kl_ok,
                    deepseek_enabled=_pol_dsk_ok,
                    character_cards=all_cards,
                    explicit_character_ids=raw_cids_list,
                )
                if _has_any_media_audio_key or inferred_aud_spec != "volcengine:seed-audio-1.0":
                    node_model_spec = inferred_aud_spec
        else:
            _should_infer_pol_model = False
            if eff_modality == "image":
                _should_infer_pol_model = not _pol_ark_ok and _pol_ds_key_ok
            elif eff_modality == "video":
                _should_infer_pol_model = (not _pol_ark_ok and (_pol_ds_key_ok or _pol_mm_ok or _pol_kl_ok)) or (
                    _pol_ds_full_ok and _pol_dur_f > 30.0
                )
            if _should_infer_pol_model:
                _pol_char_img_cnt = (
                    0
                    if (eff_modality == "image" and _coerce_param_bool(eff_params.get("layer_decomposition")))
                    else _count_matched_card_visual_refs(
                        matched_cards,
                        upstream_img_nodes=upstream_img_nodes,
                        ark_enabled=_pol_ark_ok,
                    )
                )
                node_model_spec = resolve_smart_default_node_model(
                    eff_modality,
                    title=node.title or "",
                    prompt=clean_prompt,
                    params=eff_params,
                    upstream_image_ref_count=len(upstream_img_nodes) + _pol_char_img_cnt,
                    upstream_video_ref_count=len(upstream_vid_nodes),
                    upstream_audio_ref_count=len(upstream_aud_nodes),
                    has_multimodal_video_ref=(
                        eff_modality == "video" and bool(upstream_vid_nodes or upstream_aud_nodes)
                    ),
                    ark_enabled=_pol_ark_ok,
                    speech_enabled=_pol_sp_ok,
                    volcengine_icl_enabled=_pol_icl_ok,
                    dashscope_enabled=_pol_ds_full_ok,
                    dashscope_key_enabled=_pol_ds_key_ok,
                    dashscope_audio_enabled=_pol_ds_key_ok,
                    minimax_enabled=_pol_mm_ok,
                    kling_enabled=_pol_kl_ok,
                    deepseek_enabled=_pol_dsk_ok,
                )
    if eff_modality == "video" and _classify_video_polish_dialect(node_model_spec) == "s2v":
        raise HTTPException(
            status_code=400,
            detail="万相 Wan 2.2 数字人口型由输入人像与音频直驱，无需文本提示词润色",
        )
    is_sep_audio = eff_modality == "audio" and (
        audio_task_type in ("separate", "split", "stem", "stems")
        or (
            audio_task_type not in ("generate", "dubbing", "dub", "translate_dub")
            and purpose in ("separate", "split", "stem", "stems")
        )
    )
    is_sa15 = eff_modality == "audio" and (
        not _is_non_sa15_explicit_audio_model(node_model_spec)
        and (is_seed_audio_1_5_model(node_model_spec) or is_sep_audio or has_audio_video_ref)
    )
    if len(clean_prompt) > 4000 and not (is_sa15 or _explicit_sa15_len):
        raise HTTPException(status_code=400, detail="提示词长度不能超过 4000 字符")

    mapping_model_spec = (
        SEED_AUDIO_1_5_MODEL_ID
        if (node.node_type == "audio" and is_sa15 and not is_seed_audio_1_5_model(node_model_spec))
        else node_model_spec
    )
    ref_mapping = (
        compute_node_input_ref_mapping(
            node,
            incoming_edges,
            canvas_media_by_id,
            matched_cards=matched_cards,
            model_spec=mapping_model_spec,
            params=eff_params,
        )
        if eff_modality in ("image", "video") or (eff_modality == "audio" and is_sa15)
        else None
    )
    ref_map_str = format_node_input_ref_mapping(ref_mapping, node_type=eff_modality) if ref_mapping else ""
    if (
        eff_modality == "image"
        and not ref_map_str
        and (upstream_img_nodes or eff_params.get("reference_images") or matched_cards)
    ):
        img_fb: list[str] = []
        seen_ifb: set[str] = set()
        for sn_i in upstream_img_nodes:
            sk = str((sn_i.output or {}).get("url") or sn_i.id).strip()
            if sk not in seen_ifb:
                seen_ifb.add(sk)
                img_fb.append((sn_i.title or "参考图").strip()[:32])
        for rtok in eff_params.get("reference_images") if isinstance(eff_params.get("reference_images"), list) else []:
            rs = str(rtok or "").strip()
            if rs and rs not in seen_ifb:
                seen_ifb.add(rs)
                img_fb.append("参数参考图")
        for mc in matched_cards or []:
            mc_u = list(mc.get("reference_image_urls") or [])
            if mc_u and str(mc_u[0]).strip() not in seen_ifb:
                seen_ifb.add(str(mc_u[0]).strip())
                img_fb.append(f"{str(mc.get('name') or '角色').strip()[:24]}(角色卡)")
        if img_fb:
            ref_map_str = ", ".join(f"图{i}={lbl}" for i, lbl in enumerate(img_fb[:14], start=1))

    eff_vmode = str(eff_params.get("omni_reference_task_type") or eff_params.get("video_mode") or "").strip().lower()
    vid_dialect = _classify_video_polish_dialect(node_model_spec) if eff_modality == "video" else "s25"
    if eff_modality == "video":
        if vid_dialect == "kling_omni":
            ref_map_str = _format_kling_omni_ref_mapping(ref_mapping)
        elif vid_dialect == "bailian":
            ref_map_str = _format_bailian_video_ref_mapping(ref_mapping)
        elif vid_dialect in ("kling", "minimax"):
            ref_map_str = ""
    is_seedance_2_5 = (eff_modality == "video") and (vid_dialect == "s25")
    unused_video_refs = _detect_unused_video_refs(ref_mapping, clean_prompt) if is_seedance_2_5 else []
    video_compat_gate_reason = (
        _detect_video_compat_gate(eff_vmode, eff_params, upstream_vid_nodes, clean_prompt) if is_seedance_2_5 else None
    )
    total_video_refs = (
        len(list((ref_mapping or {}).get("images") or []))
        + len(list((ref_mapping or {}).get("videos") or []))
        + len(list((ref_mapping or {}).get("audios") or []))
    )
    has_image_refs = bool(
        eff_modality == "image" and (upstream_img_nodes or eff_params.get("reference_images") or matched_cards)
    )
    clean_prompt_no_quotes = _SA15_QUOTED_DIALOGUE_RE.sub("", clean_prompt or "")
    prompt_has_visual_cue = bool(_VISUAL_TO_AUDIO_SIGNAL_RE.search(clean_prompt_no_quotes))
    upstream_no_quotes = _SA15_QUOTED_DIALOGUE_RE.sub("", upstream_text or "")
    trigger_visual_to_audio = bool(
        eff_modality == "audio"
        and is_sa15
        and not is_sep_audio
        and (
            has_audio_video_ref or prompt_has_visual_cue or bool(_VISUAL_TO_AUDIO_SIGNAL_RE.search(upstream_no_quotes))
        )
    )

    sys_prompt = _build_polish_system_prompt(
        eff_modality,
        eff_params,
        model_spec=node_model_spec,
        draft_prompt=clean_prompt,
        has_audio_video_ref=has_audio_video_ref,
        has_multi_assets=(total_video_refs >= 2),
        unused_video_refs=unused_video_refs,
        video_compat_gate_reason=video_compat_gate_reason,
        has_image_refs=has_image_refs,
        trigger_visual_to_audio=trigger_visual_to_audio,
    )

    prompt_parts: list[str] = [f"用户原始草稿：\n{clean_prompt}"]

    low_im_polish = (node_model_spec or "").strip().lower()
    is_qwen_or_wan_im = "qwen-image" in low_im_polish or (
        "wan2.7-image" in low_im_polish or ("wan2.7" in low_im_polish and "image" in low_im_polish)
    )
    is_ld = (
        eff_modality == "image" and _coerce_param_bool(eff_params.get("layer_decomposition")) and not is_qwen_or_wan_im
    )
    is_trans = (
        eff_modality == "image"
        and (
            _coerce_param_bool(eff_params.get("transparent_bg"))
            or str(eff_params.get("background") or "").strip().lower() == "transparent"
        )
        and not is_qwen_or_wan_im
    )
    img_studio_mode = (
        str(
            eff_params.get("studio_mode")
            or eff_params.get("image_process_mode")
            or eff_params.get("studio_action")
            or eff_params.get("action")
            or eff_params.get("mode")
            or ""
        )
        .strip()
        .lower()
    )

    if eff_modality == "image":
        i_ctx_bits: list[str] = []
        if node_model_spec:
            i_ctx_bits.append(f"- 目标模型：{node_model_spec}")
        if eff_params.get("ratio"):
            i_ctx_bits.append(f"- 画幅：{eff_params['ratio']}")
        if eff_params.get("size") or eff_params.get("resolution"):
            i_ctx_bits.append(f"- 分辨率：{eff_params.get('size') or eff_params.get('resolution')}")
        if is_ld:
            i_ctx_bits.append("- 模式：图层拆解 (layer_decomposition)")
        elif is_trans:
            i_ctx_bits.append("- 背景：透明底 (transparent)")
        if ref_map_str:
            i_ctx_bits.append(f"- 当前图像节点确定性参考图映射（润色时请按 `图1/图2` 精准指代）：{ref_map_str}")
        if i_ctx_bits:
            prompt_parts.append("当前图像节点参数与参考绑定：\n" + "\n".join(i_ctx_bits))

    if eff_modality == "video":
        v_ctx_bits: list[str] = []
        if node_model_spec:
            v_ctx_bits.append(f"- 目标模型：{node_model_spec}")
        vmode_val = str(eff_params.get("omni_reference_task_type") or eff_params.get("video_mode") or "").strip()
        if vmode_val:
            v_ctx_bits.append(f"- 生成模式：{vmode_val}")
        if eff_params.get("duration") not in (None, ""):
            v_ctx_bits.append(
                f"- 目标时长：{eff_params['duration']}s（仅供规划叙事密度，严禁写进正文，严禁据此反造 0-3s 数字时间段）"
            )
        if eff_params.get("ratio"):
            v_ctx_bits.append(f"- 目标画幅：{eff_params['ratio']}（仅供规划构图，严禁写进正文）")
        if ref_map_str:
            v_ctx_bits.append(
                f"- 当前节点确定性参考素材序号映射（润色时务必严格按此绑定，严禁错位或编造编号）：{ref_map_str}"
            )
        if unused_video_refs:
            v_ctx_bits.append(
                f"- 草稿未提及的已连入素材：{'、'.join(unused_video_refs)}（若本镜不采用请单列【未采用素材】明确屏蔽）"
            )
        if is_seedance_2_5 and video_compat_gate_reason:
            v_ctx_bits.append(
                f"- ⚠️ 兼容性闸门（{video_compat_gate_reason}）："
                "严禁使用编辑动词，请在目标句后紧跟「请注意这不是视频编辑。」"
            )
        if v_ctx_bits:
            prompt_parts.append("当前视频节点参数与参考绑定：\n" + "\n".join(v_ctx_bits))

    if eff_modality == "audio":
        a_ctx_bits: list[str] = []
        if node_model_spec:
            a_ctx_bits.append(f"- 目标模型：{node_model_spec}")
        low_aud_spec = (node_model_spec or "").strip().lower()
        if "music-3.0" in low_aud_spec or "minimax:music" in low_aud_spec:
            if _coerce_param_bool(eff_params.get("is_instrumental")):
                a_ctx_bits.append("- 模式：纯音乐伴奏 (is_instrumental=true，无人声演唱)")
            elif str(eff_params.get("lyrics") or "").strip():
                lyr_snip = str(eff_params.get("lyrics") or "").strip()[:360]
                a_ctx_bits.append(f"- 节点已配置歌词节选（请使曲风编配契合词意情绪）：\n{lyr_snip}")
        elif ("speech-2.8" in low_aud_spec or low_aud_spec.startswith("minimax:")) and eff_params.get("emotion"):
            a_ctx_bits.append(f"- 节点目标情绪参数 (emotion)：{eff_params['emotion']}")
        if ref_map_str:
            a_ctx_bits.append(f"- 上游确定性音频/参考序号映射：{ref_map_str}")
        if upstream_vid_nodes:
            v_names = "、".join((vn.title or "参考视频") for vn in upstream_vid_nodes[:2])
            a_ctx_bits.append(
                f"- 已连接上游参考视频：「{v_names}」"
                "（TV2A/TAV2A 模式，声音节奏与音效须紧贴视频真实动作，绝不虚构未出现的旁白或时间轴）"
            )
            for vn in upstream_vid_nodes[:2]:
                v_out_a = dict(vn.output or {})
                v_prompt_a = str((vn.config or {}).get("prompt") or "").strip()[:1200]
                v_dur_a = v_out_a.get("duration")
                dur_tag_a = ""
                if v_dur_a is not None and not isinstance(v_dur_a, bool):
                    try:
                        vd_f = float(v_dur_a)
                        if vd_f > 3600.0:
                            vd_f /= 1000.0
                        if vd_f > 0:
                            dur_tag_a = f"（实测/输出时长 {vd_f:.1f}s，仅供容量参考，严禁据此编造数字时间轴）"
                    except (TypeError, ValueError):
                        pass
                if v_prompt_a:
                    a_ctx_bits.append(
                        f"- 上游参考视频「{vn.title or '参考视频'}」{dur_tag_a}原画面脚本：\n{v_prompt_a}"
                    )
                elif dur_tag_a:
                    a_ctx_bits.append(
                        f"- 上游参考视频「{vn.title or '参考视频'}」{dur_tag_a}"
                        "无文字脚本（请据真实画面动作配声，严禁虚构镜头与旁白）"
                    )
        if upstream_img_nodes and not upstream_aud_nodes and not upstream_vid_nodes:
            i_names = "、".join((in_n.title or "参考图") for in_n in upstream_img_nodes[:2])
            if is_sa15:
                a_ctx_bits.append(
                    f"- 已连接上游参考图片：「{i_names}」"
                    "（TI2A 模式，声音氛围与情绪须贴合画面场景，勿额外绑定参考音色）"
                )
            else:
                a_ctx_bits.append(f"- 已连接上游参考图片：「{i_names}」（看图配乐模式，音乐曲风与氛围须贴合画面场景）")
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

    skip_polish_bible = (
        _coerce_param_bool(eff_params.get("ignore_production_bible"))
        or is_sep_audio
        or (eff_modality == "audio" and purpose == "voice" and not is_sa15)
        or (eff_modality == "video" and eff_vmode in ("edit", "extend"))
        or (
            eff_modality == "image"
            and (
                is_ld
                or is_trans
                or _coerce_param_bool(eff_params.get("transparent_bg"))
                or _coerce_param_bool(eff_params.get("cutout"))
                or bool(str(eff_params.get("annotated_ref_url") or "").strip())
                or bool(str(eff_params.get("mask_url") or "").strip())
                or isinstance(eff_params.get("mask_bbox_pct"), dict)
                or str(eff_params.get("background") or "").strip().lower() == "transparent"
                or img_studio_mode
                in (
                    "erase",
                    "cutout",
                    "relight",
                    "multi_angle",
                    "annotate",
                    "inpaint",
                    "outpaint",
                    "upscale",
                )
            )
        )
    )
    if production_bible and not skip_polish_bible:

        def _esc_pb(val: Any) -> str:
            return _escape_memory_guidance_tags(str(val or "").strip())

        pol_vid_has_master_visual_lock = False
        if eff_modality == "video":
            non_derived_in_edges = [e for e in incoming_edges if not _is_derived_provenance_edge(e)]
            pol_param_ref_imgs = list(
                dict.fromkeys(
                    [
                        *_as_str_list(eff_params.get("reference_images")),
                        *_as_str_list(eff_params.get("reference_image_url")),
                        *_as_str_list(eff_params.get("image_url")),
                    ]
                )
            )
            pol_has_frame_lock = bool(
                eff_vmode == "first_last"
                or bool((ref_mapping or {}).get("first_frame") or (ref_mapping or {}).get("last_frame"))
                or any(
                    bool(str(eff_params.get(fk) or "").strip())
                    for fk in ("first_frame_url", "first_frame", "last_frame_url", "last_frame")
                )
                or any(
                    normalize_edge_slot((e.edge_meta or {}).get("slot"))[0] in ("first_frame", "last_frame")
                    for e in non_derived_in_edges
                )
            )
            pol_has_vid_lock = bool(
                upstream_vid_nodes
                or _as_str_list(eff_params.get("reference_videos"))
                or str(eff_params.get("reference_video_url") or "").strip()
            )
            pol_has_aud_drive_img_lock = bool(
                (
                    bool(upstream_aud_nodes)
                    or any(
                        normalize_edge_slot((e.edge_meta or {}).get("slot"))[0] == "audio_drive"
                        for e in non_derived_in_edges
                    )
                    or bool(_as_str_list(eff_params.get("reference_audios")))
                )
                and (bool(upstream_img_nodes) or bool(pol_param_ref_imgs))
            )
            pol_uploaded_img_lock = False
            if not (pol_has_frame_lock or pol_has_vid_lock or pol_has_aud_drive_img_lock):
                uploaded_by_url_pol: dict[str, bool] = {}
                uploaded_by_title_pol: dict[str, bool] = {}
                for cm_nd in canvas_media_by_id.values():
                    cm_up = _is_uploaded_media_node(cm_nd)
                    cm_out = dict(cm_nd.output or {})
                    cm_t = str(cm_nd.title or "").strip().lstrip("@").strip()
                    if cm_t:
                        uploaded_by_title_pol.setdefault(cm_t.lower(), cm_up)
                    for uk_p in ("url", "last_frame_url", "thumbnail_url"):
                        u_str_p = str(cm_out.get(uk_p) or "").strip()
                        if u_str_p:
                            uploaded_by_url_pol[u_str_p] = cm_up

                def _pol_tok_is_uploaded(raw_t: Any) -> bool | None:
                    ts = str(raw_t or "").strip()
                    if not ts:
                        return None
                    if ts in uploaded_by_url_pol:
                        return uploaded_by_url_pol[ts]
                    clean_ts = ts.lstrip("@").strip("[]「」【】").strip()
                    if clean_ts in canvas_media_by_id:
                        return _is_uploaded_media_node(canvas_media_by_id[clean_ts])
                    if clean_ts.lower() in uploaded_by_title_pol:
                        return uploaded_by_title_pol[clean_ts.lower()]
                    return None

                active_pol_ref_flags: list[bool] = []
                seen_pol_ref_keys: set[str] = set()
                for p_tok in pol_param_ref_imgs:
                    pk = p_tok.strip()
                    if pk and pk not in seen_pol_ref_keys:
                        seen_pol_ref_keys.add(pk)
                        active_pol_ref_flags.append(bool(_pol_tok_is_uploaded(pk)))
                for sn_i in upstream_img_nodes:
                    sk = str((sn_i.output or {}).get("url") or sn_i.id).strip()
                    if sk and sk not in seen_pol_ref_keys:
                        seen_pol_ref_keys.add(sk)
                        active_pol_ref_flags.append(_is_uploaded_media_node(sn_i))

                is_sd_pol = vid_dialect in ("s20", "s25")
                has_non_uploaded_visual_card_pol = False
                for mc_p in matched_cards or ():
                    if not isinstance(mc_p, dict):
                        continue
                    mc_sids = [
                        str(s or "").strip() for s in list(mc_p.get("source_node_ids") or []) if str(s or "").strip()
                    ]
                    mc_rurls = [
                        str(u or "").strip()
                        for u in list(mc_p.get("reference_image_urls") or [])
                        if str(u or "").strip()
                        and (is_sd_pol or not str(u or "").strip().startswith(("asset://", "asset-")))
                    ]
                    mc_ark = str(mc_p.get("ark_asset_id") or "").strip() if is_sd_pol else ""
                    if not (mc_sids or mc_rurls or mc_ark):
                        continue
                    c_flags: list[bool] = []
                    for sid_p in mc_sids:
                        if sid_p in canvas_media_by_id:
                            c_flags.append(_is_uploaded_media_node(canvas_media_by_id[sid_p]))
                    for ru_p in mc_rurls:
                        det_p = _pol_tok_is_uploaded(ru_p)
                        if det_p is not None:
                            c_flags.append(det_p)
                    card_up_pol = bool(c_flags) and all(c_flags) and not (mc_ark and not c_flags)
                    if not card_up_pol:
                        has_non_uploaded_visual_card_pol = True
                    card_ref_key = (
                        mc_ark if mc_ark else (mc_rurls[0] if mc_rurls else (f"sid:{mc_sids[0]}" if mc_sids else ""))
                    )
                    if card_ref_key and card_ref_key not in seen_pol_ref_keys:
                        seen_pol_ref_keys.add(card_ref_key)
                        active_pol_ref_flags.append(card_up_pol)

                pol_uploaded_img_lock = bool(
                    any(active_pol_ref_flags)
                    and (
                        all(active_pol_ref_flags) or (active_pol_ref_flags[0] and not has_non_uploaded_visual_card_pol)
                    )
                )

            pol_vid_has_master_visual_lock = bool(
                pol_has_frame_lock or pol_has_vid_lock or pol_has_aud_drive_img_lock or pol_uploaded_img_lock
            )

        bible_bits: list[str] = []
        pb_ratio = _esc_pb(production_bible.get("default_ratio"))
        pb_visual = _esc_pb(production_bible.get("visual_style"))
        pb_color = _esc_pb(production_bible.get("color_palette"))
        pb_light = _esc_pb(production_bible.get("lighting"))
        pb_cam = _esc_pb(production_bible.get("camera_language"))
        pb_safe = _esc_pb(production_bible.get("safe_zones"))
        pb_neg = _esc_pb(production_bible.get("negative_constraints"))
        pb_aud = _esc_pb(production_bible.get("audio_pacing"))

        if pb_ratio and eff_modality in ("image", "video") and not pol_vid_has_master_visual_lock:
            bible_bits.append(f"- 默认画幅：{pb_ratio}")
        if pb_visual and eff_modality in ("image", "video", "text") and not pol_vid_has_master_visual_lock:
            bible_bits.append(f"- 全片视觉介质基调：{pb_visual}")
        if pb_color and eff_modality in ("image", "video") and not pol_vid_has_master_visual_lock:
            bible_bits.append(f"- 参考色板与光影：{pb_color}")
        if (
            pb_light
            and pb_light != pb_color
            and eff_modality in ("image", "video")
            and not pol_vid_has_master_visual_lock
        ):
            bible_bits.append(f"- 参考布光基调：{pb_light}")
        if pb_cam and eff_modality in ("image", "video"):
            bible_bits.append(f"- 参考镜头语言（请按本镜具体景别灵活取舍，切勿违背单镜单一主导运镜）：{pb_cam}")
        if pb_safe and eff_modality in ("image", "video"):
            bible_bits.append(
                "- 参考版式负空间规范（仅终端海报/成片适用，请用纯构图几何与虚化留白表达，"
                f"禁写任何UI图标名词）：{pb_safe}"
            )
        if pb_neg and eff_modality != "audio":
            bible_bits.append(f"- 全片审美避坑：{pb_neg}")
        if pb_aud and eff_modality in ("audio", "video"):
            bible_bits.append(f"- 声音与节奏参考：{pb_aud}")
        if bible_bits:
            prompt_parts.append(
                "画布默认创作圣经参考（仅当用户原始草稿未另行指定独立画风、光影或异质媒介时自然贴合；"
                "若用户原始草稿已明确要求其他画风或跨界混搭，无条件以用户原始草稿为准，切勿强扭回旧圣经）：\n"
                + "\n".join(bible_bits)
            )

    if memory_lines:
        prompt_parts.append("用户/项目/画布长期创作记忆（润色风格与用词须一致遵守）：\n" + "\n".join(memory_lines))

    if upstream_text:
        if eff_modality == "audio" and purpose == "voice" and not is_sa15:
            prompt_parts.append(
                f"上游连接剧本/画面语境（仅供把握台词人物情绪与上下文，严禁将画面说明拼入最终朗读台词）：\n{upstream_text[:800]}"
            )
        elif eff_modality == "audio" and is_sa15:
            prompt_parts.append(
                f"上游连接画面/剧情参考（仅供把握声学空间材质、人物情绪与真实动作线索，严禁据此编造数字时间轴或虚构未出现的旁白/音效）：\n{upstream_text[:800]}"
            )
        elif eff_modality == "audio":
            prompt_parts.append(
                f"上游连接画面/剧情参考（请紧扣画面氛围与情节节奏扩写配乐/音效提示词）：\n{upstream_text[:800]}"
            )
        else:
            prompt_parts.append(f"上游连接节点参考信息（供保持剧情/视觉衔接）：\n{upstream_text[:800]}")

    if matched_cards and eff_modality in ("image", "video", "text", "audio"):
        card_lines: list[str] = []
        for c in matched_cards:
            v_hint = (
                f" · 绑定音色:{c['voice_id']}" if c.get("voice_id") and str(c["voice_id"]).lower() != "auto" else ""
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
                "关联角色人设与音色特征：可结合角色声线质感与情绪节奏润色声音表演指令（严禁改动原台词逐字内容）：\n"
                + "\n".join(card_lines)
            )
        else:
            prompt_parts.append(
                "匹配到的角色资产卡设定（润色后务必原样保留 `@角色名` 标记，并自然融入角色连续性细节）：\n"
                + "\n".join(card_lines)
            )

    max_tok_override = max(4096, min(16384, len(clean_prompt) * 2)) if (is_sa15 or len(clean_prompt) > 2000) else None

    await release_readonly_tx(db)

    res: Any = None
    last_exc: Exception | None = None
    joined_prompt = "\n\n".join(prompt_parts)
    with audit_scope(
        user_id=current_user.id,
        canvas_id=node.canvas_id,
        node_id=node.id,
        client_ip=client_ip,
        user_provider_credentials=user_creds,
        preloaded_user=current_user,
        preloaded_canvas=canvas,
        preloaded_folder=folder,
        preloaded_node=node,
    ):
        for cand_prov, cand_mid, cand_extra, cand_think, _cand_vlm in llm_candidates:
            cand_params = dict(cand_extra)
            if max_tok_override is not None:
                cand_params["max_tokens"] = max_tok_override
            polish_audit = await begin_audit(
                category="polish",
                provider=getattr(cand_prov, "provider_name", None),
                model_id=cand_mid,
                action=f"polish_{eff_modality}",
                input_summary=clean_prompt,
                input_payload={
                    "draft_prompt": clean_prompt,
                    "modality": eff_modality,
                    "target_model": node_model_spec,
                },
                params={
                    "modality": eff_modality,
                    "target_model": node_model_spec,
                    "thinking_enabled": cand_think,
                    **cand_params,
                },
            )
            try:
                with polish_audit.bind():
                    cand_res = await cand_prov.generate_text(
                        TextGenerationRequest(
                            model_id=cand_mid,
                            prompt=joined_prompt,
                            system_prompt=sys_prompt,
                            thinking_enabled=cand_think,
                            params=cand_params,
                        )
                    )
            except asyncio.CancelledError as exc:
                await polish_audit.finish(status="cancelled", error=exc)
                raise
            except Exception as exc:
                await polish_audit.finish(status="failed", error=exc)
                last_exc = exc
                continue

            cleaned_text = _clean_polished_output(
                cand_res.text,
                clean_prompt,
                preserve_dialogue_quotes=bool(is_sa15 and not is_sep_audio),
            )
            await polish_audit.finish(
                status="success",
                usage=getattr(cand_res, "usage", None),
                vendor_request_id=getattr(cand_res, "vendor_request_id", None),
                output_summary=cleaned_text,
                output_payload={"polished_prompt": cleaned_text},
            )
            res = cand_res
            llm_prov = cand_prov
            llm_mid = cand_mid
            break

    if res is None:
        raise HTTPException(status_code=502, detail=f"提示词润色调用失败：{last_exc}") from last_exc
    return NodePolishPromptResponse(
        polished_prompt=cleaned_text,
        provider=llm_prov.provider_name,
        model_id=llm_mid,
    )


@router.post("/{node_id}/group-plan")
async def preview_group_plan(
    node_id: str,
    payload: group_plan.Preview,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    group = await get_editable_node(db, node_id, current_user.id)
    return await group_plan.preview(db, group, current_user.id, payload)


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
    uid = current_user.id
    validated_target = direct_jobs.target_key(node)
    excluded = {"request_id"} if payload.group_plan_id else {"request_id", "group_plan_id"}
    key = direct_jobs.digest(payload.model_dump(exclude=excluded))

    def receipt(job: DirectJob) -> NodeExecuteResponse:
        # An ambiguous enqueue can race deletion and undo. A detached
        # receipt still reserves the request ID but no longer owns a node.
        if job.node_id != node_id:
            raise HTTPException(409, "原生成请求对应的节点已删除，请核对后使用新请求编号")
        return NodeExecuteResponse(node_id=node_id, job_id=job.id, mode="manual", status=job.status)

    if payload.request_id:
        prior = await direct_jobs.replay(db, uid, payload.request_id, node_id, key)
        if prior:
            return receipt(prior)
    payload_model_str = (payload.model or "").strip()
    cfg_model_str = str((node.config or {}).get("model") or "").strip()
    raw_model = payload_model_str or cfg_model_str or None
    norm_m: str | None = None
    if raw_model:
        norm_m, m_err = normalize_node_model_spec(node.node_type, raw_model)
        if m_err is not None:
            raise HTTPException(status_code=400, detail=m_err)

    if norm_m is not None:
        eff_model_for_cred: str | None = norm_m
        enqueue_model: str | None = norm_m
    else:
        creds = read_user_credentials(current_user)
        ark_ok = bool(creds.get("volcengine_ark_api_key"))
        sp_ok = bool(
            creds.get("volcengine_speech_api_key")
            or (creds.get("volcengine_speech_app_id") and creds.get("volcengine_speech_access_token"))
        )
        icl_ok = bool(sp_ok and creds.get("volcengine_icl_speaker_id"))
        ds_key_ok = bool(creds.get("dashscope_api_key"))
        ds_full_ok = bool(ds_key_ok and creds.get("dashscope_endpoint"))
        mm_ok = bool(creds.get("minimax_api_key"))
        kl_ok = _has_kling_credentials(creds)
        dsk_ok = bool(creds.get("deepseek_api_key"))
        merged_direct_params = {
            **dict((node.config or {}).get("params") or {}),
            **dict(payload.params or {}),
        }
        effective_direct_prompt = (payload.prompt or "").strip() or str((node.config or {}).get("prompt") or "")

        in_edges = [
            e
            for e in (
                await db.scalars(
                    select(CanvasEdge).where(
                        CanvasEdge.canvas_id == node.canvas_id,
                        CanvasEdge.target_node_id == node.id,
                    )
                )
            ).all()
            if not _is_derived_provenance_edge(e)
        ]
        up_img_cnt = 0
        up_vid_cnt = 0
        up_aud_cnt = 0
        up_img_nodes_direct: list[CanvasNode] = []
        if in_edges:
            src_ids = list(dict.fromkeys(e.source_node_id for e in in_edges if e.source_node_id))
            if src_ids:
                src_rows = (
                    await db.scalars(
                        select(CanvasNode).where(
                            CanvasNode.canvas_id == node.canvas_id,
                            CanvasNode.id.in_(src_ids),
                        )
                    )
                ).all()
                src_by_id = {sn.id: sn for sn in src_rows}
                seen_up_pairs: set[tuple[str, str]] = set()
                for e in in_edges:
                    sn = src_by_id.get(e.source_node_id)
                    if sn is None:
                        continue
                    slot_norm, _ = normalize_edge_slot((e.edge_meta or {}).get("slot"))
                    pair_key = (
                        sn.id,
                        slot_norm if slot_norm in ("first_frame", "last_frame") else "",
                    )
                    if pair_key in seen_up_pairs:
                        continue
                    seen_up_pairs.add(pair_key)
                    if sn.node_type == "image":
                        up_img_cnt += 1
                        up_img_nodes_direct.append(sn)
                    elif sn.node_type == "video":
                        up_vid_cnt += 1
                    elif sn.node_type == "audio":
                        up_aud_cnt += 1

        all_cards_direct: list[dict[str, Any]] = []
        explicit_cids: list[str] = []
        if node.node_type in ("audio", "video", "image"):
            canvas_direct = await db.get(Canvas, node.canvas_id)
            folder_direct = (
                await db.get(CanvasFolder, canvas_direct.folder_id)
                if (canvas_direct is not None and canvas_direct.folder_id)
                else None
            )
            all_cards_direct = merge_character_cards(
                list((folder_direct.settings or {}).get("character_cards") or []) if folder_direct is not None else [],
                list((canvas_direct.settings or {}).get("character_cards") or []) if canvas_direct is not None else [],
            )
            explicit_cids = list(
                dict.fromkeys(
                    [
                        *_as_str_list(merged_direct_params.get("character_ids")),
                        *_as_str_list(merged_direct_params.get("_explicit_character_ids")),
                    ]
                )
            )

        if node.node_type == "audio":
            smart_m = resolve_audio_smart_default_with_cards(
                title=node.title or "",
                prompt=effective_direct_prompt,
                params=merged_direct_params,
                upstream_image_ref_count=up_img_cnt,
                upstream_video_ref_count=up_vid_cnt,
                upstream_audio_ref_count=up_aud_cnt,
                has_multimodal_video_ref=(up_vid_cnt > 0),
                ark_enabled=ark_ok,
                speech_enabled=sp_ok,
                volcengine_icl_enabled=icl_ok,
                dashscope_enabled=ds_full_ok,
                dashscope_audio_enabled=ds_key_ok,
                dashscope_key_enabled=ds_key_ok,
                minimax_enabled=mm_ok,
                kling_enabled=kl_ok,
                deepseek_enabled=dsk_ok,
                character_cards=all_cards_direct,
                explicit_character_ids=explicit_cids,
            )
        else:
            matched_char_img_cnt = 0
            if node.node_type in ("video", "image"):
                if node.node_type == "image":
                    _dir_skip_cc, _dir_req_at_cc = classify_image_studio_char_card_policy(
                        effective_direct_prompt, merged_direct_params
                    )
                else:
                    _dir_skip_cc, _dir_req_at_cc = False, False
                if not _dir_skip_cc:
                    matched_cards_direct = match_character_cards_in_prompt(
                        effective_direct_prompt,
                        all_cards_direct,
                        None if _dir_req_at_cc else (explicit_cids or None),
                        order_by_appearance=True,
                        require_at_prefix=_dir_req_at_cc,
                    )
                    matched_char_img_cnt = _count_matched_card_visual_refs(
                        matched_cards_direct,
                        upstream_img_nodes=up_img_nodes_direct,
                        ark_enabled=ark_ok,
                    )
            smart_m = resolve_smart_default_node_model(
                node.node_type,
                title=node.title or "",
                prompt=effective_direct_prompt,
                params=merged_direct_params,
                upstream_image_ref_count=up_img_cnt + matched_char_img_cnt,
                upstream_video_ref_count=up_vid_cnt,
                upstream_audio_ref_count=up_aud_cnt,
                has_multimodal_video_ref=(node.node_type == "video" and (up_vid_cnt > 0 or up_aud_cnt > 0)),
                ark_enabled=ark_ok,
                speech_enabled=sp_ok,
                volcengine_icl_enabled=icl_ok,
                dashscope_enabled=ds_full_ok,
                dashscope_key_enabled=ds_key_ok,
                dashscope_audio_enabled=ds_key_ok,
                minimax_enabled=mm_ok,
                kling_enabled=kl_ok,
                deepseek_enabled=dsk_ok,
            )

        if node.node_type == "image":
            any_configured_for_mod = bool(ark_ok or ds_key_ok)
            volc_configured_for_mod = bool(ark_ok and smart_m.startswith("volcengine:"))
        elif node.node_type == "video":
            any_configured_for_mod = bool(ark_ok or ds_key_ok or mm_ok or kl_ok)
            volc_configured_for_mod = bool(ark_ok and smart_m.startswith("volcengine:"))
        elif node.node_type == "audio":
            any_configured_for_mod = bool(sp_ok or ark_ok or ds_key_ok or mm_ok or dsk_ok)
            volc_configured_for_mod = (
                sp_ok
                and smart_m.startswith("volcengine:")
                and not is_seed_audio_1_5_model(smart_m)
                and smart_m == resolve_smart_default_node_model("audio")
            )
        else:
            any_configured_for_mod = bool(dsk_ok or ark_ok or ds_key_ok or mm_ok)
            volc_configured_for_mod = bool(
                (dsk_ok and smart_m.startswith("deepseek:"))
                or (ark_ok and smart_m.startswith("volcengine:"))
                or (ark_ok and not dsk_ok and smart_m == "deepseek:deepseek-flash")
            )

        has_explicit_auto_override = bool(payload_model_str and cfg_model_str)
        if not any_configured_for_mod:
            eff_model_for_cred = None
            enqueue_model = None
        elif volc_configured_for_mod and not has_explicit_auto_override:
            eff_model_for_cred = smart_m if node.node_type == "audio" else None
            enqueue_model = None
        else:
            eff_model_for_cred = smart_m
            enqueue_model = smart_m

    if node.node_type == "audio":
        try:
            check_spoken_script_length(payload.prompt, eff_model_for_cred, payload.params)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    require_user_credentials_for_generation(current_user, modality=node.node_type, model_spec=eff_model_for_cred)

    # The group plan and replay digest describe the original wire command.
    # Normalize only the parameters we send to the worker.
    enqueue_params = payload.params
    if node.node_type == "video":
        try:
            resolved_video = video_audio_params(
                eff_model_for_cred,
                {
                    **dict((node.config or {}).get("params") or {}),
                    **dict(payload.params or {}),
                },
            )
            if resolved_video.get("generate_audio") is False and not resolved_video.get("draft_task_id"):
                context = (await load_video_quote_context(db, node.canvas_id, [node_id])).get(node_id, {})
                if "audio_drive_duration" in context or context.get("has_audio_reference"):
                    video_audio_params(eff_model_for_cred, resolved_video, audio_reference=True)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if "generate_audio" in resolved_video:
            enqueue_params = video_audio_params(
                eff_model_for_cred,
                {
                    **dict(payload.params or {}),
                    "generate_audio": resolved_video["generate_audio"],
                },
            )
    busy = await is_node_locked(node.id, default_on_error=False)
    if payload.group_plan_id:
        await group_plan.verify(db, uid, node_id, payload)
    job, created = await direct_jobs.reserve(
        db, node_id, uid, payload.request_id, key, payload.parent_requests, validated_target=validated_target, busy=busy
    )
    if not created:
        return receipt(job)
    job_id = job.id
    try:
        pool = await get_arq_pool()
        await pool.enqueue_job(
            "job_execute_node_direct",
            node_id,
            payload.prompt,
            enqueue_model,
            enqueue_params,
            uid,
            client_ip=get_current_client_ip(),
            direct_job_id=job_id,
            _job_id=job_id,
        )
    except Exception as exc:
        # An enqueue timeout is ambiguous. Fence an unclaimed delivery before
        # returning an error, never invalidate a worker that already claimed it.
        stopped = await direct_jobs.terminate(db, node_id, job_id, "生成排队未确认", only_queued=True)
        if stopped is None:
            current = await db.get(DirectJob, job_id, populate_existing=True)
            if current:
                return receipt(current)
        raise HTTPException(503, "生成排队未确认，请先核对任务状态") from exc
    return receipt(job)


@router.post("/{node_id}/video-clip")
async def clip_video_node_endpoint(
    node_id: str,
    payload: NodeVideoClipRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    if payload.save_to_canvas:
        if payload.mode == "extract_audio":
            # `extract_audio` never mutates the source video node; it spawns a new audio node
            # on the canvas, so locked reference videos can still have their audio track extracted.
            node = await get_editable_node(db, node_id, current_user.id)
            if is_group_node(node):
                raise HTTPException(status_code=400, detail="分组容器不支持视频音轨提取")
        else:
            node = await _get_executable_node(db, node_id, current_user.id)
    else:
        node = await get_accessible_node(db, node_id, current_user.id)
        if is_group_node(node):
            raise HTTPException(status_code=400, detail="分组容器不支持视频剪辑")

    await release_readonly_tx(db)
    async with _get_heavy_ffmpeg_semaphore():
        result = await execute_node_video_clip(
            db=db,
            node=node,
            payload=payload,
            requester_user_id=current_user.id,
            storage=get_storage_provider(),
        )
        if payload.preview_only:
            from fastapi.responses import Response

            return Response(
                content=result["preview_bytes"],
                media_type="image/png",
                headers={"Cache-Control": "no-store", "X-Frame-Seconds": str(result["frame_sec"])},
            )
        return result


@router.post("/{node_id}/audio-clip")
async def clip_audio_node_endpoint(
    node_id: str,
    payload: NodeAudioClipRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    if payload.save_to_canvas:
        node = await _get_executable_node(db, node_id, current_user.id)
    else:
        node = await get_accessible_node(db, node_id, current_user.id)
        if is_group_node(node):
            raise HTTPException(status_code=400, detail="分组容器不支持音频处理")

    user_creds = current_user.provider_credentials if isinstance(current_user.provider_credentials, dict) else None
    await release_readonly_tx(db)
    async with _get_heavy_ffmpeg_semaphore():
        with audit_scope(
            user_id=current_user.id,
            canvas_id=node.canvas_id,
            node_id=node.id,
            client_ip=get_current_client_ip(),
            user_provider_credentials=user_creds,
        ):
            result = await execute_node_audio_clip(
                db=db,
                node=node,
                payload=payload,
                requester_user_id=current_user.id,
                storage=get_storage_provider(),
            )
            if payload.preview_only:
                from fastapi.responses import Response

                return Response(
                    content=result["preview_bytes"],
                    media_type="audio/mpeg" if payload.output_format == "mp3" else "audio/wav",
                    headers={"Cache-Control": "no-store"},
                )
            return result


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
    user_creds = current_user.provider_credentials if isinstance(current_user.provider_credentials, dict) else None
    await release_readonly_tx(db)
    async with _get_heavy_ffmpeg_semaphore():
        with audit_scope(
            user_id=current_user.id,
            canvas_id=node.canvas_id,
            node_id=node.id,
            client_ip=get_current_client_ip(),
            user_provider_credentials=user_creds,
        ):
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
    if payload.extract_shot_clips:
        await release_readonly_tx(db)
        async with _get_heavy_ffmpeg_semaphore():
            return await apply_video_breakdown_to_canvas(
                db=db,
                node=node,
                requester_user_id=current_user.id,
                payload=payload,
                storage=get_storage_provider(),
            )
    return await apply_video_breakdown_to_canvas(
        db=db,
        node=node,
        requester_user_id=current_user.id,
        payload=payload,
        storage=get_storage_provider(),
    )
