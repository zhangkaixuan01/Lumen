"""Official DeepSeek LLM provider powered by the Responses API (`https://api.deepseek.com/responses`).

Supports:
- Agent base models: `deepseek-v4-pro` and `deepseek-flash`
- Official DeepSeek thinking / reasoning effort levels: `none` | `low` | `high` | `max`
- PydanticAI `OpenAIResponsesModel` + `DeepSeekProvider` (enabling server-side strict `json_schema`
  structured outputs even while Thinking Mode is active)
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from typing import Any, Literal

import httpx
from httpx import AsyncClient as _RealHttpxAsyncClient
from openai import AsyncOpenAI
from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.providers.deepseek import DeepSeekProvider

from app.core.config import Settings
from app.providers._async_utils import before_submission
from app.providers.base import (
    LLMProvider,
    TextGenerationRequest,
    TextGenerationResult,
    coerce_enum_str,
)
from app.services.usage_audit import begin_audit

DeepSeekEffort = Literal["none", "low", "high", "max"]

_LEGACY_EFFORT_MAP: dict[str, DeepSeekEffort] = {
    "auto": "high",
    "none": "none",
    "off": "none",
    "low": "low",
    "minimal": "low",
    "fast": "low",
    "high": "high",
    "medium": "high",
    "xhigh": "high",
    "expert": "high",
    "max": "max",
    "ultra": "max",
}

_PURE_STRUCTURAL_KEYWORDS: tuple[str, ...] = (
    "重命名",
    "改名",
    "改标题",
    "改个名",
    "排版",
    "自动排版",
    "整理布局",
    "对齐",
    "打组",
    "编组",
    "建组",
    "分组",
    "解组",
    "取消分组",
    "移到",
    "移动",
    "挪到",
    "删除",
    "删掉",
    "移除",
    "清空",
    "连接",
    "连线",
    "连到",
    "断开",
    "取消连线",
    "上锁",
    "锁定",
    "解锁",
    "标绿",
    "标黄",
    "标橙",
    "标红",
    "标蓝",
    "标紫",
    "钉色",
    "钉选",
    "卡片颜色",
    "切换版本",
    "切回v",
    "设为当前版本",
    "rename",
    "auto_layout",
    "layout",
    "align",
    "ungroup",
    "unlock",
    "disconnect",
    "pin",
)

_NON_STRUCTURAL_CREATIVE_KEYWORDS: tuple[str, ...] = (
    "生成",
    "出图",
    "出一",
    "生一",
    "画一",
    "制作",
    "创作",
    "新建图片",
    "新建视频",
    "新建音频",
    "配音",
    "配乐",
    "音效",
    "字幕",
    "分镜",
    "脚本",
    "故事",
    "短片",
    "广告",
    "宣传片",
    "粗剪",
    "合成",
    "导出",
    "抠图",
    "扩图",
    "修图",
    "重绘",
    "局部",
    "微调",
    "改画面",
    "改背景",
    "改光影",
    "改表情",
    "改动作",
    "改台词",
    "改文案",
    "重写",
    "润色",
    "换脸",
    "换背景",
    "换装",
    "提示词",
    "prompt",
    "审阅",
    "审片",
    "检查",
    "看看",
    "评价",
    "分析",
    "对比",
    "比稿",
    "为什么",
    "风格",
    "画风",
    "调色",
    "配色",
    "色调",
    "打光",
    "擦除",
    "消除",
    "抹掉",
    "去水印",
    "去杂物",
    "杂物",
    "路人",
    "/review",
    "generate",
    "render",
    "critique",
    "review",
    "inpaint",
    "upscale",
    "storyboard",
)

_NON_STRUCTURAL_LIBRARY_CJK_KEYWORDS: tuple[str, ...] = (
    "素材",
    "角色",
    "模板",
    "团队",
    "目录",
    "文件夹",
    "别名",
    "参考图",
    "描述",
    "标签",
    "资产",
    "历史",
    "收藏",
)
_NON_STRUCTURAL_LIBRARY_ASCII_RE = re.compile(
    r"(?<![a-z])(?:assets?|characters?|templates?|folders?|alias(?:es)?|tags?|teams?)(?![a-z])",
    re.IGNORECASE,
)

_COMPLEX_GOAL_KEYWORDS: tuple[str, ...] = (
    "分镜",
    "脚本",
    "全套",
    "方案",
    "工作流",
    "策划",
    "故事",
    "短片",
    "广告片",
    "宣传片",
    "系列",
    "对比",
    "比稿",
    "多机位",
    "首尾帧",
    "审片",
    "审阅",
    "检查画布",
    "/review",
    "storyboard",
    "workflow",
    "campaign",
    "critique",
)

_MAX_SCALE_KEYWORDS: tuple[str, ...] = (
    "全片分镜",
    "完整短片",
    "多幕短片",
    "多场戏",
    "多场景短片",
    "全套分镜",
    "微电影",
    "mv全片",
    "漫剧全流程",
    "九宫格分镜",
    "full storyboard",
    "short film",
    "multi-scene",
)

_QUICK_EDIT_KEYWORDS: tuple[str, ...] = (
    "保存记忆",
    "记住",
    "撤销",
    "改成16:9",
    "改成9:16",
    "改成1:1",
    "改成竖屏",
    "改成横屏",
    "改成4k",
    "改成2k",
    "改成1080p",
    "换个音色",
    "语速",
    "音量",
    "改一下文案",
)

_SHOT_COUNT_RE = re.compile(
    r"(\d+)\s*(?:个|组|张|条|段|格)?\s*(?:镜头|分镜|镜|幕|场戏|场景|shots?|scenes?|panels?|clips?)",
    re.IGNORECASE,
)
_CJK_SHOT_COUNT_MAP: tuple[tuple[str, int], ...] = (
    ("十二", 12),
    ("十一", 11),
    ("十", 10),
    ("九", 9),
    ("八", 8),
    ("七", 7),
    ("六", 6),
    ("五", 5),
    ("四", 4),
    ("三", 3),
    ("两", 2),
    ("二", 2),
)
_DURATION_MIN_RE = re.compile(r"(\d+)\s*(?:分钟|min\b)", re.IGNORECASE)
_DURATION_SEC_RE = re.compile(r"(\d+)\s*(?:秒|s\b|sec\b)", re.IGNORECASE)


def _extract_requested_shot_count(text: str) -> int:
    low = (text or "").lower()
    best = 0
    for m in _SHOT_COUNT_RE.finditer(low):
        try:
            best = max(best, int(m.group(1)))
        except ValueError:
            pass
    for cjk_num, val in _CJK_SHOT_COUNT_MAP:
        if re.search(rf"{cjk_num}\s*(?:个|组|张|条|段|格)?\s*(?:镜头|分镜|镜|幕|场戏|场景|宫格)", low):
            best = max(best, val)
    if any(k in low for k in ("短片", "分镜", "视频", "宣传片", "广告", "故事", "film", "video")):
        for m_min in _DURATION_MIN_RE.finditer(low):
            if int(m_min.group(1)) >= 1:
                best = max(best, 8)
        for m_sec in _DURATION_SEC_RE.finditer(low):
            secs = int(m_sec.group(1))
            if secs >= 30:
                best = max(best, secs // 5)
    return best


def is_pure_structural_canvas_goal(
    text: str,
    *,
    has_spatial_annotations: bool = False,
    has_attachments: bool = False,
) -> bool:
    """True when `text` is a pure structural/meta canvas operation without creative generation/review."""
    if has_spatial_annotations or has_attachments:
        return False
    clean = (text or "").strip()
    if not clean or len(clean) > 80:
        return False
    low = clean.lower()
    if any(bad_kw in low for bad_kw in _NON_STRUCTURAL_CREATIVE_KEYWORDS):
        return False
    if any(lib_kw in low for lib_kw in _NON_STRUCTURAL_LIBRARY_CJK_KEYWORDS):
        return False
    if _NON_STRUCTURAL_LIBRARY_ASCII_RE.search(low):
        return False
    if any(struct_kw in low for struct_kw in _PURE_STRUCTURAL_KEYWORDS):
        return True
    # Word-bounded English structural verbs (`move`, `group`, `lock`, `delete`, `connect`)
    if re.search(r"\b(?:move|group|lock|delete|connect)\b", low):
        return True
    return False


def normalize_deepseek_effort(raw: str | None) -> DeepSeekEffort:
    """Normalize effort string to official DeepSeek Responses API `reasoning.effort` values."""
    if not raw:
        return "high"
    return _LEGACY_EFFORT_MAP.get(raw.strip().lower(), "high")


def resolve_adaptive_deepseek_effort(
    raw: str | None = "auto",
    *,
    goal: str = "",
    is_wrapup_step: bool = False,
    resume_reason: str | None = None,
    has_media_or_attachments: bool = False,
    has_attachments: bool = False,
    has_spatial_annotations: bool = False,
    has_style_cards: bool = False,
    selected_count: int = 0,
    canvas_node_count: int = 0,
    all_generations_succeeded: bool = False,
) -> DeepSeekEffort:
    """Route `"auto"` across all 4 DeepSeek effort tiers (`none`|`low`|`high`|`max`) while preserving overrides."""
    raw_str = (raw or "").strip()
    clean = (raw_str or "auto").lower()
    eff_goal = goal
    if (
        not eff_goal
        and clean
        and clean != "auto"
        and clean not in _LEGACY_EFFORT_MAP
        and (not clean.isascii() or " " in raw_str)
    ):
        eff_goal = raw_str
        clean = "auto"
    if clean and clean != "auto":
        return normalize_deepseek_effort(clean)
    if is_wrapup_step:
        return "low"

    text = (eff_goal or "").strip()
    low_text = text.lower()
    shot_count = _extract_requested_shot_count(text)
    is_multi_shot_goal = bool(
        shot_count >= 2
        or selected_count >= 3
        or any(k in low_text for k in ("分镜", "短片", "广告片", "宣传片", "全套", "系列", "storyboard", "campaign"))
    )

    if resume_reason == "generation_done":
        if all_generations_succeeded and not has_spatial_annotations and not is_multi_shot_goal:
            return "low"
        return "high"

    # Checked BEFORE `has_media_or_attachments` so selecting an image to rename/pin/move uses `"none"`,
    # while uploaded chat attachments (`has_attachments=True`) or explicit style cards (`has_style_cards=True`)
    # never downgrade to `"none"`.
    if (
        not has_style_cards
        and resume_reason
        in (
            None,
            "",
            "user_steer",
            "approval_replaced",
        )
        and is_pure_structural_canvas_goal(
            text,
            has_spatial_annotations=has_spatial_annotations,
            has_attachments=has_attachments,
        )
    ):
        return "none"

    # `"max"`: >= 6-shot full storyboard / short-film / multi-scene orchestration
    if (
        shot_count >= 6
        or any(mk in low_text for mk in _MAX_SCALE_KEYWORDS)
        or (canvas_node_count >= 24 and is_multi_shot_goal and len(text) > 80)
    ):
        return "max"

    # `"high"`: annotations, multimodal critique, style cards, failed-gen diagnosis, or 2~5 shot workflows
    if has_spatial_annotations or has_media_or_attachments or has_attachments or has_style_cards:
        return "high"
    if (
        2 <= shot_count <= 5
        or any(kw in low_text for kw in _COMPLEX_GOAL_KEYWORDS)
        or any(err_kw in low_text for err_kw in ("失败", "报错", "崩了", "穿模", "不对", "重做"))
        or len(text) > 68
    ):
        return "high"

    # `"low"`: single-node quick text/param tweak without spatial annotations
    if selected_count <= 1 and (any(kw in low_text for kw in _QUICK_EDIT_KEYWORDS) or len(text) <= 36):
        return "low"

    return "high"


resolve_auto_thinking_effort = resolve_adaptive_deepseek_effort


def _extract_vendor_request_id(resp: Any) -> str | None:
    if resp is None:
        return None
    if isinstance(resp, dict):
        raw = resp.get("id") or resp.get("request_id")
    else:
        raw = getattr(resp, "id", None) or getattr(resp, "request_id", None) or getattr(resp, "_request_id", None)
    if isinstance(raw, (str, int)) and not isinstance(raw, bool):
        clean = str(raw).strip()
        if clean:
            return clean
    headers = getattr(resp, "headers", None)
    if headers is None:
        http_resp = getattr(resp, "response", None)
        headers = getattr(http_resp, "headers", None) if http_resp is not None else None
    if headers is not None and hasattr(headers, "get"):
        h = headers.get("x-request-id") or headers.get("X-Request-Id")
        if isinstance(h, str) and h.strip():
            return h.strip()
    return None


def _extract_deepseek_text_only(response: Any) -> str:
    parts: list[str] = []
    output_items = (response.get("output") if isinstance(response, dict) else getattr(response, "output", None)) or []
    for item in output_items:
        itype = item.get("type") if isinstance(item, dict) else getattr(item, "type", None)
        if itype == "message":
            contents = (item.get("content") if isinstance(item, dict) else getattr(item, "content", None)) or []
            for part in contents:
                ptype = part.get("type") if isinstance(part, dict) else getattr(part, "type", None)
                ptext = part.get("text") if isinstance(part, dict) else getattr(part, "text", None)
                if ptype == "output_text" and ptext:
                    parts.append(str(ptext))
    fallback_txt = (
        response.get("output_text", "") if isinstance(response, dict) else getattr(response, "output_text", "")
    ) or ""
    return ("\n".join(p for p in parts if p) or str(fallback_txt)).strip()


def _check_deepseek_response_error(
    response: Any,
    *,
    out_text: str | None = None,
) -> None:
    """Raise a clear RuntimeError if a non-streaming DeepSeek `/responses` payload failed or is unusable."""
    resp_status = response.get("status") if isinstance(response, dict) else getattr(response, "status", None)
    resp_err = response.get("error") if isinstance(response, dict) else getattr(response, "error", None)
    status_str = coerce_enum_str(resp_status)
    status_low = status_str.lower()
    if resp_err is not None or status_low == "failed":
        err_code = resp_err.get("code") if isinstance(resp_err, dict) else getattr(resp_err, "code", None)
        err_msg = resp_err.get("message") if isinstance(resp_err, dict) else getattr(resp_err, "message", None)
        detail = f"{err_code or ''}: {err_msg or ''}".strip(": ") or str(resp_err or f"status={status_str}")
        exc = RuntimeError(f"DeepSeek response failed: {detail}")
        req_id = _extract_vendor_request_id(response)
        if req_id:
            exc.vendor_request_id = req_id  # type: ignore[attr-defined]
        if err_code is not None and not isinstance(err_code, bool) and str(err_code).strip():
            exc.code = str(err_code).strip()  # type: ignore[attr-defined]
        raise exc
    if status_low == "incomplete":
        inc_details = (
            response.get("incomplete_details")
            if isinstance(response, dict)
            else getattr(response, "incomplete_details", None)
        )
        inc_reason = (
            (inc_details.get("reason") if isinstance(inc_details, dict) else getattr(inc_details, "reason", None))
            if inc_details is not None
            else None
        )
        effective_text = out_text.strip() if out_text is not None else _extract_deepseek_text_only(response)
        inc_reason_str = coerce_enum_str(inc_reason)
        if not effective_text or inc_reason_str.lower() == "content_filter":
            detail = inc_reason_str or (str(inc_details) if inc_details else "") or "incomplete"
            exc = RuntimeError(f"DeepSeek response incomplete: {detail}")
            req_id = _extract_vendor_request_id(response)
            if req_id:
                exc.vendor_request_id = req_id  # type: ignore[attr-defined]
            if inc_reason_str:
                exc.code = inc_reason_str  # type: ignore[attr-defined]
            raise exc


class DeepSeekLLMProvider(LLMProvider):
    provider_name = "deepseek"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._http_client: _RealHttpxAsyncClient | None = None
        self._client: AsyncOpenAI | None = None
        self._pydantic_provider: DeepSeekProvider | None = None

    def _get_client(self) -> AsyncOpenAI:
        if self._client is None:
            self._http_client = _RealHttpxAsyncClient(
                timeout=httpx.Timeout(
                    connect=20.0,
                    read=float(self.settings.deepseek_stream_idle_timeout_sec),
                    write=60.0,
                    pool=20.0,
                ),
                trust_env=False,
                follow_redirects=False,
            )
            self._client = AsyncOpenAI(
                api_key=self.settings.deepseek_api_key or "UNSET_API_KEY",
                base_url=self.settings.deepseek_base_url.rstrip("/"),
                http_client=self._http_client,
            )
        return self._client

    async def aclose(self) -> None:
        client = self._client
        http_client = self._http_client
        self._client = None
        self._http_client = None
        self._pydantic_provider = None
        try:
            if client is not None:
                await client.close()
        finally:
            if http_client is not None:
                await http_client.aclose()

    def build_pydantic_ai_model(self, model_id: str) -> Any:
        """Build PydanticAI `OpenAIResponsesModel` targeting `https://api.deepseek.com/responses`."""
        if self._pydantic_provider is None:
            self._pydantic_provider = DeepSeekProvider(openai_client=self._get_client())
        return OpenAIResponsesModel(model_id, provider=self._pydantic_provider)

    async def _summarize_images_with_flash(self, image_urls: list[str]) -> str:
        """Best-effort visual caption fallback via `deepseek-flash` when a text-only model receives `image_urls`."""
        valid_urls = [str(u).strip() for u in image_urls[:4] if str(u or "").strip()]
        if not valid_urls:
            return ""
        audit = await begin_audit(
            category="vlm",
            provider=self.provider_name,
            model_id="deepseek-flash",
            action="vision_fallback_caption",
            input_summary=f"参考图视觉摘要 ({len(valid_urls)}张)",
            input_payload={"image_count": len(valid_urls), "image_urls": valid_urls},
            params={"reasoning_effort": "none", "max_output_tokens": 512},
        )
        # The nested audit may wait on SQL. A rejected dispatch must stop
        # both the paid caption request and the subsequent text request.
        try:
            await before_submission()
        except (Exception, asyncio.CancelledError) as exc:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await audit.finish(status="cancelled", error=exc)
            raise
        try:
            flash_content: list[dict[str, Any]] = [{"type": "input_image", "image_url": u} for u in valid_urls]
            flash_content.append(
                {
                    "type": "input_text",
                    "text": (
                        "请简明、客观地描述以上参考图的核心主体、外貌特征、构图景别、色彩光影、艺术风格及画面内可见文字，"
                        "供后续文本推理模型使用。控制在 260 字以内，直接输出描述正文。"
                    ),
                }
            )
            with audit.bind():
                flash_resp = await self._get_client().responses.create(
                    model="deepseek-flash",
                    input=[{"role": "user", "content": flash_content}],  # type: ignore[arg-type]
                    reasoning={"effort": "none"},  # type: ignore[arg-type]
                    max_output_tokens=512,
                )
            parts: list[str] = []
            for item in getattr(flash_resp, "output", None) or []:
                if getattr(item, "type", None) == "message":
                    for part in getattr(item, "content", None) or []:
                        if getattr(part, "type", None) == "output_text" and getattr(part, "text", None):
                            parts.append(str(part.text))
            summary = (
                "\n".join(p for p in parts if p).strip() or str(getattr(flash_resp, "output_text", "") or "").strip()
            )
            _check_deepseek_response_error(flash_resp, out_text=summary)
            usage_obj = getattr(flash_resp, "usage", None)
            flash_usage = (
                usage_obj.model_dump()
                if hasattr(usage_obj, "model_dump")
                else (dict(usage_obj) if isinstance(usage_obj, dict) else {})
            )
            flash_req_id = _extract_vendor_request_id(flash_resp)
        except asyncio.CancelledError as c_exc:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await audit.finish(status="cancelled", error=c_exc)
            raise
        except Exception as exc:
            await audit.finish(status="failed", error=exc)
            return ""
        await audit.finish(
            status="success",
            usage=flash_usage or None,
            vendor_request_id=flash_req_id,
            output_summary=summary[:500] if summary else None,
            output_payload={"text_length": len(summary)},
        )
        return summary[:1200]

    async def generate_text(self, req: TextGenerationRequest) -> TextGenerationResult:
        """Execute direct text/reasoning request over DeepSeek's official `/responses` endpoint."""
        if not self.settings.deepseek_api_key:
            raise RuntimeError("DEEPSEEK_API_KEY is not configured.")

        raw_effort = req.params.get("reasoning_effort") or req.params.get("thinking_effort")
        if req.thinking_enabled is False and raw_effort is None:
            effort: DeepSeekEffort = "none"
        elif raw_effort is not None:
            raw_effort_s = str(raw_effort).strip()
            if raw_effort_s.lower() == "auto":
                effort = resolve_adaptive_deepseek_effort(
                    "auto",
                    goal=req.prompt,
                    has_media_or_attachments=bool(req.image_urls or req.video_urls),
                )
            else:
                effort = normalize_deepseek_effort(raw_effort_s)
        else:
            effort = "high"

        extra_params = {
            k: v
            for k, v in req.params.items()
            if k not in ("reasoning_effort", "thinking_effort", "reasoning", "max_tokens")
        }
        if (
            "max_tokens" in req.params
            and "max_output_tokens" not in extra_params
            and req.params["max_tokens"] is not None
        ):
            extra_params["max_output_tokens"] = req.params["max_tokens"]

        effective_prompt = req.prompt
        user_content: list[dict[str, Any]] = []
        if "flash" in req.model_id.lower():
            for image_url in req.image_urls:
                user_content.append({"type": "input_image", "image_url": image_url})
        elif req.image_urls:
            vision_summary = await self._summarize_images_with_flash(req.image_urls)
            if vision_summary:
                effective_prompt = f"[上游参考图视觉摘要]\n{vision_summary}\n\n{req.prompt}"
        user_content.append({"type": "input_text", "text": effective_prompt})

        await before_submission()
        response = await self._get_client().responses.create(
            model=req.model_id,
            instructions=req.system_prompt or None,
            input=[{"role": "user", "content": user_content}],  # type: ignore[arg-type]
            reasoning={"effort": effort},  # type: ignore[arg-type]
            **extra_params,
        )
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        for item in getattr(response, "output", None) or []:
            itype = getattr(item, "type", None)
            if itype == "reasoning":
                for s in getattr(item, "summary", None) or []:
                    if getattr(s, "text", None):
                        reasoning_parts.append(str(s.text))
                for c in getattr(item, "content", None) or []:
                    if getattr(c, "text", None):
                        reasoning_parts.append(str(c.text))
            elif itype == "message":
                for part in getattr(item, "content", None) or []:
                    if getattr(part, "type", None) == "output_text" and getattr(part, "text", None):
                        text_parts.append(str(part.text))

        out_text = "\n".join(p for p in text_parts if p) or getattr(response, "output_text", "") or ""
        _check_deepseek_response_error(response, out_text=out_text)
        usage_obj = getattr(response, "usage", None)
        usage = usage_obj.model_dump() if hasattr(usage_obj, "model_dump") else {}

        details = (
            response.get("incomplete_details")
            if isinstance(response, dict)
            else getattr(response, "incomplete_details", None)
        )
        reason = details.get("reason") if isinstance(details, dict) else getattr(details, "reason", None)
        return TextGenerationResult(
            provider=self.provider_name,
            model_id=req.model_id,
            finish_reason=coerce_enum_str(reason) or None,
            text=out_text,
            reasoning="\n".join(p for p in reasoning_parts if p) or None,
            usage=usage,
            vendor_request_id=_extract_vendor_request_id(response),
        )
