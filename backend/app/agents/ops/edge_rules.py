"""Value-only rules shared by edge validation, editing and serialization."""

from typing import Any

VALID_EDGE_SLOTS = ("first_frame", "last_frame", "reference", "audio_drive", "video_ref")
EDGE_SLOT_SYNONYMS: dict[str, str] = {
    "start_frame": "first_frame",
    "end_frame": "last_frame",
    "ref": "reference",
    "reference_image": "reference",
    "audio": "audio_drive",
    "ref_audio": "audio_drive",
    "reference_audio": "audio_drive",
    "video": "video_ref",
    "ref_video": "video_ref",
    "reference_video": "video_ref",
}


def _is_derived_provenance_edge(ce: Any) -> bool:
    """Return True when `ce` is a non-input provenance edge (`edge_meta.relation == 'derived'`)."""
    edge_meta = getattr(ce, "edge_meta", None)
    return isinstance(edge_meta, dict) and str(edge_meta.get("relation") or "").strip().lower() == "derived"


def normalize_edge_slot(raw_slot: Any) -> tuple[str | None, str | None]:
    """Normalize an edge slot value, returning `(canonical_slot, error_msg)`."""
    if raw_slot is None:
        return None, None
    s = str(raw_slot).strip().lower()
    if not s or s == "none":
        return None, None
    mapped = EDGE_SLOT_SYNONYMS.get(s, s)
    if mapped in VALID_EDGE_SLOTS:
        return mapped, None
    return None, (f"不支持的连线槽位 '{raw_slot}'，可选值为: {', '.join(VALID_EDGE_SLOTS)}")
