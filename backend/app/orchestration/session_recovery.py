"""Provider recovery guidance and retry classification for model calls."""

from __future__ import annotations

import random
from typing import Any

from pydantic_ai.messages import (
    ToolCallPart,
)

from app.providers.volcengine.client import translate_volcengine_error


def _has_kling_creds(m_set_entry: Any) -> bool:
    return bool(
        getattr(m_set_entry, "kling_api_key", None)
        or (getattr(m_set_entry, "kling_access_key", None) and getattr(m_set_entry, "kling_secret_key", None))
    )


def _build_configured_media_engines_line(m_set_entry: Any) -> str:
    """Render blackboard media engine availability across Volcengine, Bailian, MiniMax, and Kling."""
    has_ark_eng = bool(getattr(m_set_entry, "volcengine_ark_api_key", ""))
    has_ds_audio_eng = bool(getattr(m_set_entry, "dashscope_api_key", None))
    has_ds_eng = bool(has_ds_audio_eng and getattr(m_set_entry, "dashscope_base_url", ""))
    has_sp_eng = bool(
        getattr(m_set_entry, "volcengine_speech_api_key", "")
        or (
            getattr(m_set_entry, "volcengine_speech_app_id", "")
            and getattr(m_set_entry, "volcengine_speech_access_token", "")
        )
    )
    has_volc_icl_eng = bool(has_sp_eng and getattr(m_set_entry, "volcengine_icl_speaker_id", None))
    has_mm_eng = bool(getattr(m_set_entry, "minimax_api_key", None))
    has_kl_eng = _has_kling_creds(m_set_entry)

    eng_bits: list[str] = []
    if has_ark_eng:
        eng_bits.append(
            "火山方舟(Seedream生图/Seedance视频/Seed Audio 1.5配乐音效与分轨翻配)[含 Seedance 2.6 / Seed Evolving]"
        )
    if has_ds_eng:
        eng_bits.append(
            "阿里云百炼(HappyWan/HappyWan Prime 2~45s视频；"
            "高保真声音复刻首选 CosyVoice v3 Flash / v3 Plus / Qwen3-TTS-VC)"
            "[含 Wan 3.0 / Wan 2.2 数字人口型 / Qwen-Image 3.0 Pro / Wan 2.7 Image Pro / Qwen 3.8 Omni]"
        )
    elif has_ds_audio_eng:
        eng_bits.append(
            "阿里云百炼语音(高保真声音复刻首选 CosyVoice v3 Flash / v3 Plus / Qwen3-TTS-VC)"
            "[仅凭百炼Key亦可用 Wan 3.0 / Wan 3.0 Prime 2~30s视频、"
            "Qwen-Image 3.0 Pro / Wan 2.7 Image Pro 生图、Wan 2.2 数字人口型、Qwen 3.8 Omni]"
        )
    if has_sp_eng:
        eng_bits.append(
            "火山语音(ICL 2.0声音复刻已配 S_ 槽位 / Seed Audio 1.0)"
            if has_volc_icl_eng
            else "火山语音(Seed Audio 1.0；ICL 2.0复刻需配 S_ 槽位)"
        )
    if has_mm_eng:
        eng_bits.append("MiniMax(Speech 2.8 / Music 3.0 / 海螺视频 / M4)")
    if has_kl_eng:
        eng_bits.append("可灵Kling(Kling 3.0 / Omni / 4.5)")

    unavail_bits: list[str] = []
    if eng_bits:
        if not has_ds_eng and not has_ds_audio_eng:
            unavail_bits.append(
                "阿里云百炼(dashscope:happywan / happywan-prime 未配齐百炼 Key 与业务空间域名，"
                "严禁建该模型节点或作为默认执行方案，仅可在补充选项提示用户去个人设置配置)"
            )
        elif has_ds_audio_eng and not has_ds_eng:
            unavail_bits.append(
                "阿里云百炼视频(仅 dashscope:happywan / happywan-prime 需配业务空间域名；"
                "Wan 3.0 / Wan 2.2 S2V / 生图 / CosyVoice v3 仅凭百炼 Key 可直接执行)"
            )
        if not has_ark_eng:
            unavail_bits.append("火山方舟(Seedream/Seedance/Seed Audio 1.5 未配置方舟 Key，不可直接执行生成)")
        if not has_sp_eng:
            unavail_bits.append(
                "火山语音(volcengine:seed-audio-1.0 未配置语音 Key，配音/音效请用方舟 1.5)"
                if has_ark_eng
                else "火山语音(volcengine:seed-audio-1.0 未配置语音 Key)"
            )
    return "已配置媒体引擎: " + (
        " | ".join(eng_bits) + (f"；未配置不可直接执行: {' | '.join(unavail_bits)}" if unavail_bits else "")
        if eng_bits
        else "暂未配置生图/视频引擎（派发生成会提示用户去个人设置配置 Key）"
    )


def _build_dynamic_cross_vendor_recovery_note(
    m_settings: Any,
    *,
    modality: str,
    failed_model: str,
    err_low: str,
    reason_kind: str,
) -> str:
    """Recommend ONLY the user's actually configured alternate engines on vendor failure."""
    if m_settings is None:
        return ""
    has_ark = bool(getattr(m_settings, "volcengine_ark_api_key", ""))
    has_ds_key = bool(getattr(m_settings, "dashscope_api_key", None))
    has_ds_full = bool(has_ds_key and getattr(m_settings, "dashscope_base_url", ""))
    has_mm = bool(getattr(m_settings, "minimax_api_key", None))
    has_kl = _has_kling_creds(m_settings)
    has_sp = bool(
        getattr(m_settings, "volcengine_speech_api_key", "")
        or (
            getattr(m_settings, "volcengine_speech_app_id", "")
            and getattr(m_settings, "volcengine_speech_access_token", "")
        )
    )

    fm_low = str(failed_model or "").strip().lower()
    failed_prov = ""
    if ":" in fm_low:
        failed_prov = fm_low.split(":", 1)[0].strip()
    elif any(k in fm_low or k in err_low for k in ("kling", "可灵")):
        failed_prov = "kling"
    elif any(k in fm_low or k in err_low for k in ("minimax", "hailuo", "海螺", "speech-2", "music-3")):
        failed_prov = "minimax"
    elif any(
        k in fm_low or k in err_low for k in ("dashscope", "happywan", "wan3", "wan2", "qwen", "cosyvoice", "百炼")
    ):
        failed_prov = "dashscope"
    elif any(k in fm_low or k in err_low for k in ("seedance", "seedream", "doubao", "seed-audio", "方舟", "volc")):
        failed_prov = "volcengine"

    mod_low = str(modality or "video").strip().lower()
    alts: list[str] = []
    if mod_low == "video":
        if has_ark and failed_prov != "volcengine":
            alts.append("火山方舟 volcengine:doubao-seedance-2-6-261215 / doubao-seedance-2-5-flash")
        is_failed_happywan = "happywan" in fm_low or "happy-wan" in fm_low
        if has_ds_full and failed_prov != "dashscope":
            alts.append("百炼视频 dashscope:wan3.0-video / dashscope:happywan")
        elif has_ds_key and (
            (not has_ds_full and (failed_prov != "dashscope" or is_failed_happywan))
            or (has_ds_full and is_failed_happywan)
        ):
            alts.append("百炼视频 dashscope:wan3.0-video / dashscope:wan3.0-video-prime")
        if has_ds_key and (failed_prov != "dashscope" or "wan2.2-s2v" not in fm_low):
            alts.append("百炼数字人口型 dashscope:wan2.2-s2v（1图+≤20s语音直出说话视频）")
        if has_kl and failed_prov != "kling":
            alts.append("可灵 kling:kling-v3 / kling:kling-v3-omni / kling:kling-4.5-preview")
        if has_mm and failed_prov != "minimax":
            alts.append("海螺 minimax:MiniMax-Hailuo-2.3 / minimax:MiniMax-H3")
    elif mod_low == "image":
        if has_ark and failed_prov != "volcengine":
            alts.append("火山方舟 volcengine:doubao-seedream-5-5-261028 / doubao-seedream-5-0-flash")
        if has_ds_key and failed_prov != "dashscope":
            alts.append("百炼生图 dashscope:wan2.7-image-pro / dashscope:qwen-image-3.0-pro")
    elif mod_low == "audio":
        if has_ark and failed_prov != "volcengine":
            alts.append("火山方舟 volcengine:doubao-seed-audio-1-5-261128")
        if has_mm and failed_prov != "minimax":
            alts.append("MiniMax minimax:speech-2.8-hd（配音） / minimax:music-3.0（歌曲配乐）")
        if has_ds_key and failed_prov != "dashscope":
            alts.append("百炼声音复刻 dashscope:cosyvoice-v3-flash")
        if has_sp and failed_prov != "volcengine":
            alts.append("火山语音 volcengine:seed-audio-1.0")

    if reason_kind == "portrait_privacy":
        if alts:
            return (
                "；④ 当前账号已配置可直接落地的跨平台替代引擎："
                + "、".join(alts)
                + "，可保留原真人参考图用 suggest_replies 询问或切换至上述已配置模型出片！"
            )
        return (
            "（若当前账号未配百炼/可灵/海螺凭证，仅可补充提示配置后可用 HappyWan / Wan 3.0 / 可灵 / 海螺，"
            "严禁直接建无 Key 模型节点）"
        )
    if not alts:
        return ""
    if reason_kind == "task_type_mismatch":
        return (
            "（输入素材槽位组合不被当前模型支持 TaskTypeMismatch：严禁同参数原样重试；"
            f"当前账号已配置可切换引擎：{'、'.join(alts)}）"
        )
    if reason_kind == "quota_or_balance":
        return (
            "（当前厂商账户额度或余额不足：严禁继续重试同一厂商；"
            f"当前账号已配置可切换的跨平台引擎：{'、'.join(alts)}，请建议或切换至已配置引擎继续）"
        )
    if reason_kind == "timeout_or_congestion":
        return f"（当前厂商队列拥堵或轮询超时：若无需死等同一模型，当前账号已配置可切换的备选引擎：{'、'.join(alts)}）"
    return ""


_NON_RETRYABLE_LLM_ERR_TOKENS: tuple[str, ...] = (
    "401",
    "402",
    "unauthorized",
    "invalid_api_key",
    "invalidapikey",
    "invalidaccountstatus",
    "insufficient",
    "setlimitexceeded",
    "accountquotaexceeded",
    "agentplanquotaexceeded",
    "modelaccounttpdratelimitexceeded",
    "doubaosearchfreequotaexceeded",
    "freetrialquota",
    "free trial quota",
    "accountoverdue",
    "serviceoverdue",
    "balancenotenough",
    "insufficientquota",
    "arrearage",
    "modelnotopen",
    "servicenotopen",
)


def _classify_llm_error(
    exc: Exception,
    *,
    turn_provider: str | None = None,
    turn_model_id: str | None = None,
) -> tuple[str | None, str]:
    msg = str(exc)
    low = msg.lower()
    tp = str(turn_provider or "").strip().lower()
    if tp == "volcengine" or (not tp and any(k in low for k in ("volcengine", "volces.com", "火山方舟", "doubao"))):
        vendor_label = "火山方舟"
    elif tp in ("dashscope", "bailian") or (not tp and any(k in low for k in ("dashscope", "阿里云百炼"))):
        vendor_label = "阿里云百炼"
    elif tp == "minimax" or (not tp and "minimax" in low):
        vendor_label = "MiniMax"
    else:
        vendor_label = "DeepSeek"

    if vendor_label == "火山方舟":
        eff_mid = str(turn_model_id or getattr(exc, "model_name", "") or "").strip()
        translated = translate_volcengine_error(exc, model_id=eff_mid)
        if translated is not None:
            if any(
                k in low
                for k in (
                    "401",
                    "unauthorized",
                    "authenticationerror",
                    "invalid_api_key",
                    "invalidapikey",
                    "invalidaccountstatus",
                )
            ):
                mapped_code = "invalid_api_key"
            elif any(
                k in low
                for k in (
                    "402",
                    "setlimitexceeded",
                    "accountquotaexceeded",
                    "agentplanquotaexceeded",
                    "doubaosearchfreequotaexceeded",
                    "freetrialquota",
                    "free trial quota",
                    "accountoverdue",
                    "serviceoverdue",
                    "balancenotenough",
                    "insufficientquota",
                    "insufficient",
                    "arrearage",
                    "balance",
                )
            ) or ("quotaexceeded" in low and "the request has exceeded the quota" not in low):
                mapped_code = "insufficient_balance"
            else:
                mapped_code = "agent_runtime_error"
            return mapped_code, str(translated)

    if "401" in low or "unauthorized" in low or "invalid_api_key" in low or "authentication" in low:
        return (
            "invalid_api_key",
            f"{vendor_label} API Key 无效或已失效，请前往「个人设置」检查更新。",
        )
    if "402" in low or "insufficient" in low or "balance" in low or "arrearage" in low:
        return "insufficient_balance", f"{vendor_label} 账号余额不足，请充值后重试。"
    if "failed to download image" in low:
        return "media_download_error", "参考图片外链无法被云端模型拉取，请重新上传本地图片到画布后重试。"
    return "agent_runtime_error", f"执行遇到异常：{msg[:300]}"


def _is_retryable_llm_error(exc: Exception) -> bool:
    low = str(exc).lower()
    if any(k in low for k in _NON_RETRYABLE_LLM_ERR_TOKENS):
        return False
    return any(k in low for k in ("429", "500", "502", "503", "504", "timeout", "timed out", "connection"))


def _is_context_overflow_error(exc: Exception) -> bool:
    low = str(exc).lower()
    return any(
        k in low
        for k in (
            "context_length_exceeded",
            "context_window_exceeded",
            "outofcontexterror",
            "exceed max message tokens",
            "maximum context length",
            "context window",
            "prompt is too long",
        )
    )


def _compute_retry_delay_sec(exc: Exception, attempt: int) -> float:
    base = 1.5 * (2 ** max(0, attempt - 1))
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None)
    if headers is not None and hasattr(headers, "get"):
        ra = headers.get("retry-after") or headers.get("Retry-After")
        if ra is not None:
            try:
                base = min(60.0, max(0.2, float(str(ra).strip())))
            except ValueError:
                pass
    return base * random.uniform(0.85, 1.15)


def _build_dangling_tool_return_text(
    tc: ToolCallPart,
    executed_tool_calls: dict[str, str],
    resume_reason: str | None,
) -> str:
    tc_id = str(tc.tool_call_id or "")
    if tc_id and tc_id in executed_tool_calls:
        return f"TOOL_ALREADY_EXECUTED: {executed_tool_calls[tc_id]}\n（该操作已完成落盘，请勿重复调用！）"
    if resume_reason in (
        "waiting_generation",
        "generation_done",
        "waiting_approval",
        "approval_rejected",
        "approval_replaced",
        "user_steer",
    ):
        return "[已挂起或中断，现恢复执行]"
    return (
        "[工具调用因服务中断未记录最终返回（TOOL_OUTCOME_UNKNOWN）。"
        "若该操作为生图/生视频/改节点等有副作用或扣费操作，请先核对下方最新画布黑板状态，"
        "严禁盲目重复派发！只读查询可按需重试。]"
    )
