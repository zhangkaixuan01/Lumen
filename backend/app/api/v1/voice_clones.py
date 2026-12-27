"""Personal BYOK Voice Clones CRUD & Enrollment REST API."""

from __future__ import annotations

import base64
import binascii
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.model_policy import is_voice_clone_audio_model
from app.agents.perception import _extract_storage_object_key, load_node_media
from app.api.deps import get_accessible_node
from app.core.database import get_db, release_readonly_tx
from app.core.model_catalog import normalize_node_model_spec
from app.core.security import get_current_user
from app.core.user_credentials import (
    registry_for_user,
    require_user_credentials_for_generation,
)
from app.models.user import User
from app.models.voice_clone import UserVoiceClone
from app.providers.dashscope.audio import (
    COSYVOICE_V3_FLASH_MODEL_ID,
    LEGACY_QWEN_TTS_VC_MODEL_ID,
    QWEN_TTS_VC_MODEL_ID,
    DashScopeAudioProvider,
    is_dashscope_voice_clone_model,
    normalize_dashscope_audio_model_id,
)
from app.services.usage_audit import audit_scope
from app.services.voice_clone_prep import (
    VOLCENGINE_ICL_MAX_TRAIN_COUNT,
    VoiceCloneOverwriteConfirmRequiredError,
    resolve_or_enroll_voice_clone,
)
from app.storage import get_storage_provider
from app.storage.auth import (
    extract_storage_object_key,
    is_internal_storage_url,
    is_storage_object_key_authorized,
    normalize_storage_object_key,
)
from app.storage.base import (
    StorageObjectTooLargeError,
    create_ssrf_safe_async_client,
    is_safe_remote_http_url,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/voice-clones", tags=["voice-clones"])

_MAX_ENROLL_SOURCE_BYTES = 25 * 1024 * 1024


class VoiceCloneEnrollRequest(BaseModel):
    audio_node_id: str | None = Field(default=None, max_length=64)
    source_audio_url: str | None = Field(default=None, max_length=36_000_000)
    target_model: str = Field(
        default=f"dashscope:{COSYVOICE_V3_FLASH_MODEL_ID}",
        max_length=128,
    )
    name: str = Field(default="", max_length=120)
    start_sec: float | None = Field(default=None, ge=0.0)
    end_sec: float | None = Field(default=None, gt=0.0)
    speaker_id: str | None = Field(default=None, max_length=128)
    confirm_overwrite: bool = False


def _serialize_voice_clone(row: UserVoiceClone) -> dict[str, Any]:
    meta = dict(row.meta or {})
    return {
        "id": row.id,
        "provider": row.provider,
        "target_model": row.target_model,
        "model_spec": f"{row.provider}:{row.target_model}",
        "vendor_voice_id": row.vendor_voice_id,
        "name": row.name,
        "source_audio_sha256": row.source_audio_sha256,
        "source_asset_id": row.source_asset_id,
        "source_audio_url": row.source_audio_url,
        "source_duration_sec": row.source_duration_sec,
        "status": row.status,
        "train_count": int(row.train_count or 1),
        "max_train_count": (VOLCENGINE_ICL_MAX_TRAIN_COUNT if row.provider == "volcengine" else None),
        "meta": meta,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _guess_audio_ext(url_or_mime: str, *, fallback: str = ".wav") -> str:
    low = (url_or_mime or "").strip().lower()
    if low.startswith("audio/") or low.startswith("video/"):
        mapping = {
            "audio/wav": ".wav",
            "audio/x-wav": ".wav",
            "audio/mpeg": ".mp3",
            "audio/mp3": ".mp3",
            "audio/mp4": ".m4a",
            "audio/x-m4a": ".m4a",
            "audio/aac": ".aac",
            "audio/ogg": ".ogg",
            "audio/flac": ".flac",
            "audio/webm": ".webm",
            "video/mp4": ".mp4",
            "video/quicktime": ".mov",
            "video/webm": ".webm",
        }
        return mapping.get(low.split(";", 1)[0].strip(), fallback)
    clean_path = low.split("?", 1)[0].split("#", 1)[0]
    ext = Path(clean_path).suffix.lower()
    if ext in (".wav", ".mp3", ".m4a", ".aac", ".ogg", ".flac", ".webm", ".mp4", ".mov", ".mkv"):
        return ext
    return fallback


async def _load_source_audio_from_url(
    db: AsyncSession,
    *,
    source_url: str,
    current_user: User,
) -> tuple[bytes, str]:
    """Load audio bytes from a data URI, authorized internal storage URL, or SSRF-checked HTTP(S) URL."""
    clean = (source_url or "").strip()
    if not clean:
        raise HTTPException(status_code=400, detail="请提供有效的参考音频 URL 或画布音频节点 ID")

    if not clean.startswith("data:") and len(clean) > 2048:
        raise HTTPException(status_code=400, detail="参考音频 URL 长度超出 2048 字符限制")

    if clean.startswith("data:"):
        hdr, sep, b64_part = clean.partition(",")
        if not sep or ";base64" not in hdr.lower():
            raise HTTPException(status_code=400, detail="参考音频 Data URI 格式无效")
        mime = hdr[5:].split(";", 1)[0].strip().lower()
        try:
            raw = base64.b64decode("".join(b64_part.split()), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"参考音频 Base64 解码失败：{exc}") from exc
        if not raw or len(raw) > _MAX_ENROLL_SOURCE_BYTES:
            raise HTTPException(status_code=400, detail="参考音频体积为空或超出 25MB 限制")
        return raw, _guess_audio_ext(mime)

    storage = get_storage_provider()
    if is_internal_storage_url(clean, storage=storage):
        obj_key = extract_storage_object_key(clean, storage=storage)
        if not obj_key:
            raise HTTPException(status_code=403, detail="无权访问该内部存储音频地址")
        authorized = await is_storage_object_key_authorized(
            obj_key,
            db=db,
            requester_user_id=current_user.id,
        )
        if not authorized:
            raise HTTPException(status_code=403, detail="无权访问该音频素材")
        await release_readonly_tx(db)
        try:
            data = await storage.get_bytes(obj_key, max_bytes=_MAX_ENROLL_SOURCE_BYTES)
        except StorageObjectTooLargeError as exc:
            raise HTTPException(status_code=400, detail="参考音频文件体积超出 25MB 限制") from exc
        if not data:
            raise HTTPException(status_code=404, detail="未找到对应的参考音频文件")
        return data, _guess_audio_ext(obj_key)

    # External HTTP(S) URL with strict SSRF protection
    await release_readonly_tx(db)
    current_url = clean
    try:
        async with create_ssrf_safe_async_client(
            timeout=30.0,
            follow_redirects=False,
            allow_configured_storage=False,
        ) as client:
            for _hop in range(5):
                if not await is_safe_remote_http_url(current_url):
                    raise HTTPException(status_code=400, detail="参考音频 URL 不安全或指向受限内网地址")
                async with client.stream("GET", current_url, timeout=30.0, follow_redirects=False) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = (resp.headers.get("location") or "").strip()
                        if not loc or _hop == 4:
                            raise HTTPException(status_code=400, detail="下载参考音频时重定向超限")
                        current_url = urljoin(current_url, loc)
                        continue
                    if not (200 <= resp.status_code < 300):
                        raise HTTPException(
                            status_code=400,
                            detail=f"拉取参考音频失败（HTTP {resp.status_code}）",
                        )
                    clen = resp.headers.get("content-length")
                    if clen and clen.isdigit() and int(clen) > _MAX_ENROLL_SOURCE_BYTES:
                        raise HTTPException(status_code=400, detail="参考音频文件体积超出 25MB 限制")
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        total += len(chunk)
                        if total > _MAX_ENROLL_SOURCE_BYTES:
                            raise HTTPException(status_code=400, detail="参考音频流超出 25MB 限制")
                        chunks.append(chunk)
                    ct = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                    ext = _guess_audio_ext(ct, fallback=_guess_audio_ext(current_url))
                    return b"".join(chunks), ext
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="参考音频 URL 不安全或指向受限内网地址") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=400, detail=f"下载参考音频失败：{exc}") from exc

    raise HTTPException(status_code=400, detail="下载参考音频失败")


@router.get("")
async def list_my_voice_clones(
    provider: str | None = Query(default=None),
    target_model: str | None = Query(default=None),
    include_enrolling: bool = Query(default=True),
    include_cleanup: bool = False,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """List personal ready/enrolling voice clones (strictly scoped to `current_user.id`)."""
    statuses = ["ready", "enrolling"] if include_enrolling else ["ready"]
    if include_cleanup:
        statuses.extend(["delete_pending", "deleting"])
    stmt = (
        select(UserVoiceClone)
        .where(
            UserVoiceClone.user_id == current_user.id,
            UserVoiceClone.status.in_(statuses),
        )
        .order_by(UserVoiceClone.created_at.desc())
    )
    if provider and provider.strip():
        prov_clean = provider.strip().lower()
        if prov_clean == "bailian":
            prov_clean = "dashscope"
        stmt = stmt.where(UserVoiceClone.provider == prov_clean)
    if target_model and target_model.strip():
        norm_m, _ = normalize_node_model_spec("audio", target_model.strip())
        bare_m = (norm_m or target_model.strip()).split(":", 1)[-1].strip()
        if is_dashscope_voice_clone_model(bare_m):
            bare_m = normalize_dashscope_audio_model_id(bare_m)
        if bare_m == QWEN_TTS_VC_MODEL_ID:
            stmt = stmt.where(UserVoiceClone.target_model.in_([QWEN_TTS_VC_MODEL_ID, LEGACY_QWEN_TTS_VC_MODEL_ID]))
        else:
            stmt = stmt.where(UserVoiceClone.target_model == bare_m)

    rows = [
        r
        for r in (await db.scalars(stmt)).all()
        if r.status in {"delete_pending", "deleting"}
        or not (r.target_model == LEGACY_QWEN_TTS_VC_MODEL_ID and not (r.source_audio_url or "").strip())
    ]
    items = [_serialize_voice_clone(r) for r in rows]
    return {"items": items, "total": len(items)}


@router.post("/enroll")
async def enroll_voice_clone(
    payload: VoiceCloneEnrollRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Preprocess reference audio and enroll/reuse a personal voice clone under the caller's own BYOK account."""
    if not (payload.audio_node_id or payload.source_audio_url):
        raise HTTPException(status_code=400, detail="请提供 `audio_node_id`（画布音频/视频节点）或 `source_audio_url`")
    if payload.start_sec is not None and payload.end_sec is not None and payload.end_sec <= payload.start_sec:
        raise HTTPException(status_code=400, detail="裁剪结束时间 `end_sec` 必须大于开始时间 `start_sec`")

    norm_model, norm_err = normalize_node_model_spec("audio", payload.target_model)
    if (norm_err or not norm_model) and is_dashscope_voice_clone_model(payload.target_model):
        norm_model = f"dashscope:{normalize_dashscope_audio_model_id(payload.target_model)}"
        norm_err = None
    elif norm_model and is_dashscope_voice_clone_model(norm_model):
        norm_model = f"dashscope:{normalize_dashscope_audio_model_id(norm_model)}"
    if norm_err or not norm_model or not is_voice_clone_audio_model(norm_model):
        raise HTTPException(
            status_code=400,
            detail=norm_err
            or (
                f"模型 `{payload.target_model}` 不是支持的声音复刻模型（支持 "
                "dashscope:cosyvoice-v3-flash / dashscope:cosyvoice-v3-plus / "
                "dashscope:qwen3-tts-vc-realtime-2026-01-15 / volcengine:seed-icl-2.0）"
            ),
        )

    require_user_credentials_for_generation(
        current_user,
        modality="audio",
        model_spec=norm_model,
    )

    prov_name, bare_model = norm_model.split(":", 1)
    source_asset_id: str | None = None
    eff_source_url: str | None = None
    eff_name = (payload.name or "").strip()
    canvas_id: str | None = None
    node_id: str | None = None
    source_is_video = False
    storage = get_storage_provider()

    if payload.audio_node_id:
        node = await get_accessible_node(db, payload.audio_node_id.strip(), current_user.id)
        if node.node_type not in ("audio", "video"):
            raise HTTPException(status_code=400, detail="声音复刻仅支持从音频或视频节点提取参考人声")
        out = dict(node.output or {})
        node_url = str(out.get("url") or "").strip()
        if not node_url:
            raise HTTPException(status_code=400, detail="目标节点尚未包含可用的音频/视频文件")
        source_is_video = node.node_type == "video"
        source_asset_id = str(out.get("asset_id") or "").strip() or None
        eff_source_url = node_url
        if not eff_name:
            eff_name = (node.title or "").strip()[:80]
        canvas_id = node.canvas_id
        node_id = node.id
        preauthorized_keys: set[str] = set()
        if not node_url.startswith("data:"):
            obj_key = _extract_storage_object_key({}, node_url, storage)
            norm_key = normalize_storage_object_key(obj_key) if obj_key else None
            if norm_key and await is_storage_object_key_authorized(
                norm_key,
                db=db,
                requester_user_id=current_user.id,
                canvas_id=canvas_id,
                allow_unauthenticated_same_canvas=False,
            ):
                preauthorized_keys.add(norm_key)
        await release_readonly_tx(db)
        try:
            media = await load_node_media(
                node,
                storage,
                target_url=node_url,
                max_inline_bytes=_MAX_ENROLL_SOURCE_BYTES,
                db=None,
                requester_user_id=current_user.id,
                preauthorized_keys=preauthorized_keys,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="参考音频 URL 不安全或指向受限内网地址") from exc
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=400, detail=f"下载参考音频失败：{exc}") from exc
        if media and not media.data and media.size and media.size > _MAX_ENROLL_SOURCE_BYTES:
            raise HTTPException(status_code=400, detail="参考音频文件体积超出 25MB 限制")
        if not media or not media.data:
            raise HTTPException(status_code=400, detail="无法读取目标节点的音视频素材，请确认文件存在")
        raw_audio_bytes = media.data
        src_ext = _guess_audio_ext(media.mime_type, fallback=_guess_audio_ext(node_url))
    else:
        await release_readonly_tx(db)
        raw_audio_bytes, src_ext = await _load_source_audio_from_url(
            db,
            source_url=payload.source_audio_url or "",
            current_user=current_user,
        )
        eff_source_url = (payload.source_audio_url or "").strip()
        if eff_source_url.startswith("data:"):
            eff_source_url = None
        if src_ext in (".mp4", ".mov", ".mkv", ".webm"):
            source_is_video = True

    needs_clean_wav_upload = (
        payload.start_sec is not None or payload.end_sec is not None or source_is_video or eff_source_url is None
    )
    persist_clean_wav_category = (
        (f"canvas/{canvas_id}/voice_clones" if canvas_id else f"users/{current_user.id}/voice_clones")
        if needs_clean_wav_upload
        else None
    )

    models = registry_for_user(current_user)
    with audit_scope(
        user_id=current_user.id,
        canvas_id=canvas_id,
        node_id=node_id,
        preloaded_user=current_user,
    ):
        try:
            clone_row, cache_hit = await resolve_or_enroll_voice_clone(
                db=db,
                requester_user_id=current_user.id,
                models=models,
                provider_name=prov_name,
                target_model=bare_model,
                raw_audio_bytes=raw_audio_bytes,
                source_audio_ext=src_ext,
                name=eff_name,
                source_asset_id=source_asset_id,
                source_audio_url=eff_source_url,
                start_sec=payload.start_sec,
                end_sec=payload.end_sec,
                speaker_id=payload.speaker_id,
                confirm_overwrite=payload.confirm_overwrite,
                require_overwrite_confirm=True,
                canvas_id=canvas_id,
                node_id=node_id,
                storage=storage if persist_clean_wav_category else None,
                persist_clean_wav_category=persist_clean_wav_category,
            )
        except VoiceCloneOverwriteConfirmRequiredError as ov_exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "overwrite_confirmation_required",
                    "message": str(ov_exc),
                    "speaker_id": ov_exc.speaker_id,
                    "train_count": ov_exc.train_count,
                    "max_train_count": ov_exc.max_train_count,
                    "remaining_train_count": ov_exc.remaining_train_count,
                    "existing_name": ov_exc.existing_name,
                },
            ) from ov_exc
        except ValueError as val_exc:
            raise HTTPException(status_code=400, detail=str(val_exc)) from val_exc
        except TimeoutError as to_exc:
            raise HTTPException(status_code=504, detail=str(to_exc)) from to_exc
        except RuntimeError as rt_exc:
            msg = str(rt_exc)
            code_num = 400 if ("未配置" in msg or "请先在" in msg or "需要先在" in msg) else 502
            raise HTTPException(status_code=code_num, detail=msg) from rt_exc

    return {
        **_serialize_voice_clone(clone_row),
        "cache_hit": cache_hit,
    }


@router.delete("/{clone_id}")
async def delete_my_voice_clone(
    clone_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Delete a personal voice clone (marks `deleted` and frees DashScope cloud quota when applicable)."""
    row = await db.scalar(
        select(UserVoiceClone)
        .where(
            UserVoiceClone.id == clone_id,
            UserVoiceClone.user_id == current_user.id,
        )
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise HTTPException(status_code=404, detail="未找到对应的复刻音色或无权删除")

    if row.status == "deleted":
        return {"ok": True, "id": row.id, "status": "deleted", "vendor_deleted": False}

    started = datetime.now(UTC)
    if row.status == "enrolling":
        raise HTTPException(status_code=409, detail="音色仍在复刻中，请完成后重试")
    if row.status == "deleting" and started - row.updated_at.replace(tzinfo=UTC) < timedelta(minutes=2):
        raise HTTPException(status_code=409, detail="正在清理云端音色，请稍后刷新")

    # Commit the claim before network I/O. A stale worker cannot finalize a newer retry.
    scope = (UserVoiceClone.id == clone_id, UserVoiceClone.user_id == current_user.id)
    vendor_vid = (row.vendor_voice_id or "").strip()
    remote = row.provider == "dashscope" and bool(vendor_vid)
    target_m = row.target_model
    meta = dict(row.meta or {})
    claimed = await db.execute(
        update(UserVoiceClone)
        .where(*scope, UserVoiceClone.status == row.status, UserVoiceClone.updated_at == row.updated_at)
        .values(status="deleting" if remote else "deleted", updated_at=started)
        .execution_options(synchronize_session=False)
    )
    if not claimed.rowcount:
        raise HTTPException(status_code=409, detail="音色状态已变化，请刷新后重试")
    await db.commit()
    if not remote:
        return {"ok": True, "id": clone_id, "status": "deleted", "vendor_deleted": False}

    vendor_deleted = False
    warning = None
    try:
        ds_audio, _ = registry_for_user(current_user).resolve_audio(f"dashscope:{target_m}")
        if not isinstance(ds_audio, DashScopeAudioProvider):
            raise RuntimeError("Unavailable voice provider")
        # False means the vendor already has no such voice.
        vendor_deleted = await ds_audio.delete_voice(vendor_vid, target_m)
    except Exception as exc:
        warning = "云端清理未完成，请检查百炼配置后重试"
        logger.warning("Voice cleanup failed for clone %s (%s)", clone_id, type(exc).__name__)

    status = "delete_pending" if warning else "deleted"
    meta.pop("delete_vendor_warning", None)
    if warning:
        meta["delete_vendor_warning"] = warning
    saved = await db.execute(
        update(UserVoiceClone)
        .where(*scope, UserVoiceClone.status == "deleting", UserVoiceClone.updated_at == started)
        .values(status=status, meta=meta)
        .execution_options(synchronize_session=False)
    )
    if not saved.rowcount:
        raise HTTPException(status_code=409, detail="音色状态已变化，请刷新后重试")
    await db.commit()
    return {
        "ok": True,
        "id": clone_id,
        "status": status,
        "vendor_deleted": vendor_deleted,
        **({"warning": warning} if warning else {}),
    }
