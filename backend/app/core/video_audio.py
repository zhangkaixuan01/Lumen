"""Sound controls for video requests. Asset references are never boolean switches."""

from __future__ import annotations

from typing import Any

from app.core.model_catalog import DEFAULT_NODE_MODELS, normalize_node_model_spec


def _switch(raw: Any) -> bool:
    value = str(raw).strip().lower()
    if value in ("1", "true", "on", "yes", "native"):
        return True
    if value in ("0", "false", "off", "no", "mute", "silent"):
        return False
    raise ValueError("视频声音设置无效，请重新选择有声或无声")


def video_audio_params(model: str | None, params: dict[str, Any], *, audio_reference: bool = False) -> dict[str, Any]:
    canonical, _ = normalize_node_model_spec("video", model)
    spec = (canonical or model or DEFAULT_NODE_MODELS["video"]).lower()
    seedance = "seedance" in spec
    keys = ["generate_audio", "with_audio"]
    if seedance and isinstance(params.get("audio"), bool):
        keys.append("audio")
    if spec.startswith("kling"):
        keys.append("sound")
    values = {_switch(params[key]) for key in keys if params.get(key) is not None}
    if len(values) > 1:
        raise ValueError("视频声音设置冲突，请重新选择有声或无声")
    hailuo = "hailuo-2.3" in spec or "hailuo-2-3" in spec
    if not values:
        clean = {k: v for k, v in params.items() if k not in keys or v is not None}
        if hailuo:
            clean["generate_audio"] = False
        return clean
    enabled = values.pop()
    if enabled and hailuo:
        raise ValueError("当前模型不支持生成声音，请改选无声或更换模型")
    if not enabled and (
        "wan2.2-s2v" in spec
        or (
            seedance
            and (
                audio_reference
                or "audio_drive_duration" in params
                or params.get("has_audio_reference") is True
                or any(
                    params.get(k)
                    for k in ("reference_audios", "reference_audio_urls", "reference_audio_url", "audio_url")
                )
                or (not isinstance(params.get("audio"), bool) and params.get("audio"))
            )
        )
    ):
        raise ValueError("无声视频与音频参考冲突，请移除音频参考或更换模型")
    # A raw Kling sound option would override the canonical switch in the adapter.
    result = {k: v for k, v in params.items() if k not in keys}
    result["generate_audio"] = enabled
    return result
