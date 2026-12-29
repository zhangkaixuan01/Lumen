"""Verify the bound input and measure an Agent image revision without a model call."""

import io

from PIL import Image, ImageChops, ImageOps, ImageStat
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.media_versions import effective_version
from app.models.canvas import CanvasNode


async def verify_edit_source(db: AsyncSession, canvas_id: str, target_id: str, edit: dict) -> None:
    """Manual drafts can outlive their origin version. Check the live row at dispatch too."""
    src = edit["edit_source"]
    if not isinstance(src, dict) or not isinstance(src.get("id"), str) or type(src.get("version")) is not int:
        raise ValueError("局部修改缺少有效的底图版本。")
    row = (
        await db.execute(
            select(CanvasNode.version, CanvasNode.output, CanvasNode.status).where(
                CanvasNode.id == src["id"], CanvasNode.canvas_id == canvas_id, CanvasNode.node_type == "image"
            )
        )
    ).one_or_none()
    if (
        row is None
        or not row.output
        or not row.output.get("url")
        or row.output["url"] != edit.get("source_image_url")
        or effective_version(row.output, row.version) != src["version"]
        or row.output.get("active_version_id") != src.get("version_id")
        or (src["id"] != target_id and row.status in ("failed", "cancelled", "generating", "queued", "needs_review"))
    ):
        raise ValueError("局部修改底图已换版或不可用，请重新核对后再生成。")


def _open(data: bytes) -> Image.Image:
    if not data:
        raise ValueError("无法读取局部修改底图或蒙版。")
    with Image.open(io.BytesIO(data)) as im:
        if im.width * im.height > 36_000_000:
            raise ValueError("局部修改图片过大，请缩小后重试。")
        return ImageOps.exif_transpose(im)


def visual_size(data: bytes) -> tuple[int, int]:
    return _open(data).size


def _mask(data: bytes, size: tuple[int, int]) -> Image.Image:
    raw = _open(data).convert("RGBA")
    if abs(raw.width * size[1] / (raw.height * size[0]) - 1) > 0.03:
        raise ValueError("蒙版与底图的方向或画幅不一致，请重新标记。")
    mask = ImageChops.multiply(raw.convert("L"), raw.getchannel("A"))
    mask = mask.resize(size, Image.Resampling.NEAREST)
    if not mask.getbbox():
        raise ValueError("蒙版没有可编辑区域。")
    return mask


def measure_region(original: bytes, mask: bytes) -> dict:
    base = _open(original)
    area = _mask(mask, base.size)
    return {
        "size": list(base.size),
        "bounds": list(area.getbbox() or ()),
        "coverage": round(ImageStat.Stat(area).mean[0] / 255, 5),
    }


def apply_region(original: bytes, result: bytes, mask: bytes) -> tuple[bytes, str]:
    """Keep the requested output resolution and never feather into protected pixels."""
    base, candidate = _open(original), _open(result)
    if abs(base.width * candidate.height / (base.height * candidate.width) - 1) > 0.03:
        raise ValueError("生成结果与底图画幅不匹配，未用整图替代局部修改。")
    mode = "RGBA" if "A" in base.getbands() or "transparency" in base.info else "RGB"
    area = _mask(mask, candidate.size)
    background = base.convert(mode).resize(candidate.size, Image.Resampling.LANCZOS)
    output = Image.composite(candidate.convert(mode), background, area)
    buf = io.BytesIO()
    output.save(buf, format="PNG")
    return buf.getvalue(), "image/png"


def compare_images(original: bytes, result: bytes) -> dict:
    """A changed-pixel fraction is a review cue, never a semantic judgement."""
    base, candidate = _open(original), _open(result)
    if abs(base.width * candidate.height / (base.height * candidate.width) - 1) > 0.01:
        return {"comparable": False, "reason": "ratio"}
    size = base.size
    base.thumbnail((384, 384))
    diff = ImageChops.difference(
        base.convert("RGB"), candidate.convert("RGB").resize(base.size, Image.Resampling.LANCZOS)
    )
    r, g, b = diff.split()
    changed = ImageChops.lighter(ImageChops.lighter(r, g), b).point(lambda v: 255 if v > 24 else 0)
    return {
        "comparable": True,
        "original_size": list(size),
        "sample_size": list(base.size),
        "threshold": 24,
        "changed_fraction": round(ImageStat.Stat(changed).mean[0] / 255, 4),
        "changed_bounds": list(changed.getbbox() or ()),
    }
