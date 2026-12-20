"""Unified fail-closed storage key normalization, URL extraction, and multi-tenant authorization."""

from __future__ import annotations

import ipaddress
import posixpath
from urllib.parse import unquote, urlparse

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import has_canvas_access, is_team_member_or_owner
from app.models.asset import Asset
from app.models.canvas import Canvas
from app.storage.base import StorageProvider

__all__ = [
    "extract_storage_object_key",
    "is_internal_storage_url",
    "is_storage_object_key_authorized",
    "normalize_storage_object_key",
]

_STATIC_STORAGE_MARKER = "/static/storage/"
_DEFAULT_TOS_ENDPOINT_HOST = "tos-cn-beijing.volces.com"


def _is_default_tos_endpoint(raw_endpoint: str) -> bool:
    ep = str(raw_endpoint or "").strip().rstrip("/")
    if not ep:
        return False
    ep_url = ep if "://" in ep else f"https://{ep}"
    try:
        parsed = urlparse(ep_url)
    except ValueError:
        return False
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    ep_path = (parsed.path or "").rstrip("/")
    return host == _DEFAULT_TOS_ENDPOINT_HOST and not ep_path


def normalize_storage_object_key(raw: str | None) -> str | None:
    """Strictly validate and normalize a relative storage object key, or return `None`.

    Rejects NUL bytes, backslashes, colons (Windows drive letters / NTFS ADS),
    control characters, empty path segments (`//` or trailing `/`), and `.` / `..`.
    """
    if not raw or not isinstance(raw, str):
        return None
    if (
        "\x00" in raw
        or "\\" in raw
        or ":" in raw
        or "\r" in raw
        or "\n" in raw
        or raw.startswith("//")
    ):
        return None
    clean = raw[1:] if raw.startswith("/") else raw
    if not clean:
        return None
    parts = clean.split("/")
    if any(seg in ("", ".", "..") for seg in parts):
        return None
    return clean


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        return True
    except ValueError:
        return False


def _effective_port(scheme: str, port: int | None) -> int | None:
    if port is not None:
        return port
    if scheme == "https":
        return 443
    if scheme == "http":
        return 80
    return None


def _ports_match(cand_port: int | None, base_port: int | None) -> bool:
    if cand_port == base_port:
        return True
    return cand_port in (None, 80, 443) and base_port in (None, 80, 443)


def _append_base(bases: list[str], raw: str) -> None:
    clean = str(raw or "").strip().rstrip("/")
    if clean and clean not in bases:
        bases.append(clean)


def _append_endpoint_bases(bases: list[str], raw_endpoint: str, bucket: str = "") -> None:
    ep = str(raw_endpoint or "").strip().rstrip("/")
    if not ep:
        return
    ep_url = ep if "://" in ep else f"https://{ep}"
    try:
        parsed = urlparse(ep_url)
        raw_port = parsed.port
    except ValueError:
        return
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host:
        return
    scheme = (parsed.scheme or "https").lower()
    if scheme not in ("http", "https"):
        scheme = "https"
    ep_path = (parsed.path or "").rstrip("/")
    host_fmt = f"[{host}]" if ":" in host else host
    netloc = f"{host_fmt}:{raw_port}" if raw_port is not None else host_fmt
    canonical_ep = f"{scheme}://{netloc}{ep_path}"
    clean_bucket = str(bucket or "").strip().strip("/")

    if clean_bucket:
        _append_base(bases, f"{canonical_ep}/{clean_bucket}")
        if not _is_ip_literal(host):
            vhost_netloc = (
                f"{clean_bucket}.{host}:{raw_port}"
                if raw_port is not None
                else f"{clean_bucket}.{host}"
            )
            _append_base(bases, f"{scheme}://{vhost_netloc}")
    else:
        _append_base(bases, canonical_ep)

    # Also recognize non-loopback internal endpoints on standard HTTP/HTTPS ports so a URL
    # targeting the same internal S3/OSS/TOS host without its custom port is still internal.
    is_loopback_host = host in ("localhost", "localhost.localdomain", "127.0.0.1", "::1")
    if raw_port not in (None, 80, 443) and not is_loopback_host:
        if clean_bucket:
            _append_base(bases, f"https://{host_fmt}{ep_path}/{clean_bucket}")
            if not _is_ip_literal(host):
                _append_base(bases, f"https://{clean_bucket}.{host}")
        else:
            _append_base(bases, f"https://{host_fmt}{ep_path}")


def _collect_storage_base_urls(storage: StorageProvider | None) -> list[str]:
    bases: list[str] = []
    if storage is not None:
        for attr in ("public_base_url", "cdn_domain"):
            _append_base(bases, str(getattr(storage, attr, "") or ""))
        inst_bucket = str(
            getattr(storage, "bucket", "") or getattr(storage, "bucket_name", "") or ""
        ).strip()
        for ep_attr in ("endpoint_url", "endpoint"):
            ep_val = str(getattr(storage, ep_attr, "") or "").strip()
            if ep_val and (inst_bucket or not _is_default_tos_endpoint(ep_val)):
                _append_endpoint_bases(bases, ep_val, inst_bucket)
        try:
            probe = storage.get_public_url("__lumen_probe__")
            if probe and probe.endswith("/__lumen_probe__"):
                _append_base(bases, probe[: -len("/__lumen_probe__")])
        except Exception:
            pass
    try:
        from app.core.config import get_settings

        s = get_settings()
        active_provider = str(getattr(s, "storage_provider", "") or "").strip().lower()
        for attr in (
            "storage_public_base_url",
            "s3_public_base_url",
            "s3_cdn_domain",
            "oss_cdn_domain",
            "tos_cdn_domain",
        ):
            _append_base(bases, str(getattr(s, attr, "") or ""))

        s3_bucket = str(getattr(s, "s3_bucket", "") or "").strip()
        s3_ep = str(getattr(s, "s3_endpoint_url", "") or "").strip()
        if s3_ep and (s3_bucket or active_provider == "s3"):
            _append_endpoint_bases(bases, s3_ep, s3_bucket)
        s3_region = str(getattr(s, "s3_region", "") or "").strip()
        if s3_bucket and s3_region:
            _append_base(bases, f"https://{s3_bucket}.s3.{s3_region}.amazonaws.com")

        oss_bucket = str(getattr(s, "oss_bucket", "") or "").strip()
        oss_ep = str(getattr(s, "oss_endpoint", "") or "").strip()
        if oss_ep and (oss_bucket or active_provider == "oss"):
            _append_endpoint_bases(bases, oss_ep, oss_bucket)

        tos_bucket = str(getattr(s, "tos_bucket", "") or "").strip()
        tos_ep = str(getattr(s, "tos_endpoint", "") or "").strip()
        if tos_ep and (
            tos_bucket
            or (active_provider == "tos" and not _is_default_tos_endpoint(tos_ep))
        ):
            _append_endpoint_bases(bases, tos_ep, tos_bucket)
    except Exception:
        pass
    return bases


def _parse_base_url(raw: str) -> tuple[str | None, int | None, str] | None:
    val = str(raw or "").strip().rstrip("/")
    if not val:
        return None
    if val.startswith("/") and not val.startswith("//"):
        norm_path = "/" + val.strip("/") if val.strip("/") else ""
        return (None, None, norm_path) if norm_path else None
    to_parse = val if "://" in val or val.startswith("//") else f"https://{val}"
    try:
        parsed = urlparse(to_parse)
        raw_port = parsed.port
    except ValueError:
        return None
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host:
        return None
    scheme = (parsed.scheme or "").lower()
    eff_port = _effective_port(scheme, raw_port)
    clean_path = (parsed.path or "").rstrip("/")
    if clean_path and not clean_path.startswith("/"):
        clean_path = f"/{clean_path}"
    return (host, eff_port, clean_path)


def _collect_parsed_storage_bases(
    storage: StorageProvider | None,
) -> list[tuple[str | None, int | None, str]]:
    parsed_bases: list[tuple[str | None, int | None, str]] = []
    seen: set[tuple[str | None, int | None, str]] = set()
    for raw in _collect_storage_base_urls(storage):
        item = _parse_base_url(raw)
        if item is not None and item not in seen:
            seen.add(item)
            parsed_bases.append(item)
    # Match longest path prefix first (e.g. `/{bucket}` before root endpoint `""`)
    parsed_bases.sort(key=lambda it: (-len(it[2]), 0 if it[0] is not None else 1))
    return parsed_bases


def _path_matches_static_storage(path_lower: str) -> bool:
    return (
        _STATIC_STORAGE_MARKER in path_lower
        or path_lower.startswith("static/storage/")
        or path_lower.endswith("/static/storage")
        or path_lower == "static/storage"
    )


def _path_matches_prefix(path_lower: str, base_path_lower: str) -> bool:
    if not base_path_lower:
        return True
    return path_lower == base_path_lower or path_lower.startswith(f"{base_path_lower}/")


def _extract_rel_from_path(raw_path: str, dec_path: str, base_path: str) -> str | None:
    if not base_path:
        for p, already_decoded in ((raw_path, False), (dec_path, True)):
            if not p or p == "/":
                continue
            if p.startswith("//"):
                return None
            rel = p[1:] if p.startswith("/") else p
            if not already_decoded:
                rel = unquote(rel)
            if rel.startswith("/"):
                return None
            return normalize_storage_object_key(rel)
        return None

    prefix_slash = f"{base_path.lower()}/"
    if raw_path.lower().startswith(prefix_slash):
        raw_rel = raw_path[len(prefix_slash) :]
        if raw_rel.startswith("/"):
            return None
        dec_rel = unquote(raw_rel)
        if dec_rel.startswith("/"):
            return None
        return normalize_storage_object_key(dec_rel)

    if dec_path.lower().startswith(prefix_slash):
        dec_rel = dec_path[len(prefix_slash) :]
        if dec_rel.startswith("/"):
            return None
        return normalize_storage_object_key(dec_rel)
    return None


def is_internal_storage_url(url: str, storage: StorageProvider | None = None) -> bool:
    """Return True if `url` targets internal/configured storage (even if its key is malformed).

    Callers MUST check this before falling back to remote HTTP fetch so malformed internal
    URLs (such as `/static/storage/./users/...` or `/static/storage/../secret`) fail closed.
    """
    clean = (url or "").strip()
    if not clean:
        return False
    url_no_q = clean.split("?", 1)[0].split("#", 1)[0]
    decoded_no_q = unquote(url_no_q)

    for candidate in (url_no_q, decoded_no_q):
        cand_slash = candidate.replace("\\", "/")
        if _path_matches_static_storage(cand_slash.lower()):
            return True

    try:
        parsed = urlparse(clean)
    except ValueError:
        return False

    raw_path = parsed.path or ""
    dec_path = unquote(raw_path)
    path_variants: list[str] = []
    for base_p in (raw_path, dec_path):
        slash_p = base_p.replace("\\", "/")
        for v in (base_p, slash_p):
            if v not in path_variants:
                path_variants.append(v)
            if v:
                norm_v = posixpath.normpath(v)
                if norm_v not in path_variants:
                    path_variants.append(norm_v)

    for v in path_variants:
        if _path_matches_static_storage(v.lower()):
            return True

    scheme = (parsed.scheme or "").lower()
    cand_host = (parsed.hostname or "").strip().rstrip(".").lower() or None
    invalid_port = False
    cand_port: int | None = None
    try:
        cand_port = _effective_port(scheme, parsed.port)
    except ValueError:
        invalid_port = True

    for base_host, base_port, base_path in _collect_parsed_storage_bases(storage):
        base_path_lower = base_path.lower()
        if base_host is not None:
            if scheme not in ("http", "https", "") or cand_host != base_host:
                continue
            if not invalid_port and not _ports_match(cand_port, base_port):
                continue
            if not base_path_lower:
                return True
            if any(_path_matches_prefix(v.lower(), base_path_lower) for v in path_variants):
                return True
        else:
            if any(_path_matches_prefix(v.lower(), base_path_lower) for v in path_variants):
                return True

    return False


def _extract_key_from_url(raw_url: str, storage: StorageProvider | None) -> str | None:
    clean_url = (raw_url or "").strip()
    if not clean_url:
        return None
    try:
        parsed = urlparse(clean_url)
    except ValueError:
        return None

    scheme = (parsed.scheme or "").lower()
    cand_host = (parsed.hostname or "").strip().rstrip(".").lower() or None
    try:
        cand_port = _effective_port(scheme, parsed.port)
    except ValueError:
        return None

    raw_path = parsed.path or ""
    dec_path = unquote(raw_path)

    if scheme in ("http", "https", ""):
        for base_host, base_port, base_path in _collect_parsed_storage_bases(storage):
            base_path_lower = base_path.lower()
            if base_host is not None:
                if cand_host != base_host or not _ports_match(cand_port, base_port):
                    continue
                if _path_matches_prefix(raw_path.lower(), base_path_lower) or _path_matches_prefix(
                    dec_path.lower(), base_path_lower
                ):
                    return _extract_rel_from_path(raw_path, dec_path, base_path)
            else:
                if _path_matches_prefix(raw_path.lower(), base_path_lower) or _path_matches_prefix(
                    dec_path.lower(), base_path_lower
                ):
                    return _extract_rel_from_path(raw_path, dec_path, base_path)

    url_no_q = clean_url.split("?", 1)[0].split("#", 1)[0]
    lower_url = url_no_q.lower()
    idx = lower_url.find(_STATIC_STORAGE_MARKER)
    if idx >= 0:
        raw_rel = url_no_q[idx + len(_STATIC_STORAGE_MARKER) :]
        if raw_rel.startswith("/"):
            return None
        dec_rel = unquote(raw_rel)
        if dec_rel.startswith("/"):
            return None
        return normalize_storage_object_key(dec_rel)
    if lower_url.startswith("static/storage/"):
        raw_rel = url_no_q[len("static/storage/") :]
        if raw_rel.startswith("/"):
            return None
        dec_rel = unquote(raw_rel)
        if dec_rel.startswith("/"):
            return None
        return normalize_storage_object_key(dec_rel)

    decoded = unquote(url_no_q)
    if decoded != url_no_q:
        lower_dec = decoded.lower()
        idx_d = lower_dec.find(_STATIC_STORAGE_MARKER)
        if idx_d >= 0:
            dec_rel = decoded[idx_d + len(_STATIC_STORAGE_MARKER) :]
            if dec_rel.startswith("/"):
                return None
            return normalize_storage_object_key(dec_rel)
        if lower_dec.startswith("static/storage/"):
            dec_rel = decoded[len("static/storage/") :]
            if dec_rel.startswith("/"):
                return None
            return normalize_storage_object_key(dec_rel)

    return None


def extract_storage_object_key(
    url: str = "",
    *,
    object_key: str | None = None,
    storage: StorageProvider | None = None,
) -> str | None:
    """Extract and strictly normalize an internal storage object key from `object_key` or `url`."""
    if object_key is not None and str(object_key).strip():
        raw_ok = str(object_key).strip()
        if is_internal_storage_url(raw_ok, storage=storage):
            return _extract_key_from_url(raw_ok, storage)
        if not raw_ok.lower().startswith(("http://", "https://")):
            return normalize_storage_object_key(raw_ok)
    if url:
        return _extract_key_from_url(url, storage)
    return None


async def is_storage_object_key_authorized(
    obj_key: str,
    *,
    db: AsyncSession | None,
    requester_user_id: str | None = None,
    canvas_id: str | None = None,
    allow_unauthenticated_same_canvas: bool = False,
) -> bool:
    """Fail-closed multi-tenant authorization check for an internal storage object key.

    Allowed key prefixes (matched case-insensitively):
    - `users/<owner_uid>/...`
    - `canvas/<canvas_id>/...`
    - `avatars/<owner_uid>/...`
    - `previews/timeline/<canvas_id>/...`
    - `previews/timeline_bundles/<canvas_id>/...`
    - `styles/<style_id>/...`
    All other prefixes fail closed (`False`).
    """
    norm = normalize_storage_object_key(obj_key)
    if norm is None:
        return False

    parts = norm.split("/")
    prefix = parts[0].lower()

    if prefix == "users":
        if len(parts) < 3 or not parts[1]:
            return False
        owner_uid = parts[1]
        if requester_user_id and owner_uid == requester_user_id:
            return True

        if db is None:
            return False

        cvs: Canvas | None = None
        if canvas_id:
            cvs = await db.get(Canvas, canvas_id)

        matching_assets = (
            await db.scalars(
                select(Asset).where(
                    or_(
                        Asset.object_key == norm,
                        func.lower(Asset.object_key) == norm.lower(),
                    )
                )
            )
        ).all()

        canvas_cache: dict[str, Canvas | None] = {}
        if canvas_id:
            canvas_cache[canvas_id] = cvs
        has_active_canvas_access: bool | None = None
        team_access_cache: dict[str, bool] = {}

        for ast in matching_assets:
            # 1) Asset explicitly bound to the active canvas
            if canvas_id and ast.canvas_id == canvas_id:
                if requester_user_id:
                    if has_active_canvas_access is None:
                        has_active_canvas_access = await has_canvas_access(
                            db, cvs, requester_user_id
                        )
                    if has_active_canvas_access:
                        return True
                elif allow_unauthenticated_same_canvas:
                    return True

            # 2) Saved team library asset belonging strictly to a concrete team
            ast_meta = dict(ast.meta or {})
            if (
                ast_meta.get("space_type") == "team"
                and bool(ast_meta.get("saved"))
                and not ast_meta.get("deleted_from_library")
            ):
                ast_owner_uid = str(ast_meta.get("user_id") or "").strip()
                ast_orig_uid = str(ast_meta.get("original_user_id") or "").strip()
                provenance_uids = {u for u in (ast_owner_uid, ast_orig_uid) if u}
                if owner_uid not in provenance_uids:
                    if provenance_uids or not ast.canvas_id:
                        continue
                    if ast.canvas_id not in canvas_cache:
                        canvas_cache[ast.canvas_id] = await db.get(Canvas, ast.canvas_id)
                    owner_cvs = canvas_cache[ast.canvas_id]
                    if owner_cvs is None or owner_cvs.user_id != owner_uid:
                        continue
                ast_team_id = str(ast_meta.get("team_id") or "").strip() or None
                if not ast_team_id and ast.canvas_id:
                    if ast.canvas_id not in canvas_cache:
                        canvas_cache[ast.canvas_id] = await db.get(Canvas, ast.canvas_id)
                    ast_cvs = canvas_cache[ast.canvas_id]
                    if ast_cvs is not None and ast_cvs.space_type == "team" and ast_cvs.team_id:
                        ast_team_id = ast_cvs.team_id
                if ast_team_id:
                    if requester_user_id:
                        if ast_team_id not in team_access_cache:
                            team_access_cache[ast_team_id] = await is_team_member_or_owner(
                                db, ast_team_id, requester_user_id
                            )
                        if team_access_cache[ast_team_id]:
                            return True
                    elif (
                        allow_unauthenticated_same_canvas
                        and cvs is not None
                        and cvs.space_type == "team"
                        and cvs.team_id == ast_team_id
                    ):
                        return True

        # Personal-canvas unauthenticated worker/internal shortcut only (never for team collaborators!)
        if (
            requester_user_id is None
            and allow_unauthenticated_same_canvas
            and cvs is not None
            and cvs.space_type == "personal"
            and cvs.user_id
            and cvs.user_id == owner_uid
        ):
            return True

        return False

    if prefix == "canvas":
        if len(parts) < 2 or not parts[1]:
            return False
        target_cid = parts[1]

        if requester_user_id:
            if db is None:
                return False
            target_canvas = await db.get(Canvas, target_cid)
            if await has_canvas_access(db, target_canvas, requester_user_id):
                return True

            # Fallback: allow reading a personal-canvas media key once shared into a saved
            # Team Library asset belonging to a team where the requester is a member or owner.
            matching_assets = (
                await db.scalars(
                    select(Asset).where(
                        or_(
                            Asset.object_key == norm,
                            func.lower(Asset.object_key) == norm.lower(),
                        )
                    )
                )
            ).all()
            canvas_cache: dict[str, Canvas | None] = {target_cid: target_canvas}
            team_access_cache: dict[str, bool] = {}
            owner_canvas_access_cache: dict[str, bool] = {}
            for ast in matching_assets:
                ast_meta = dict(ast.meta or {})
                if (
                    ast_meta.get("space_type") == "team"
                    and bool(ast_meta.get("saved"))
                    and not ast_meta.get("deleted_from_library")
                ):
                    if target_canvas is not None:
                        ast_owner_uid = str(ast_meta.get("user_id") or "").strip()
                        ast_orig_uid = str(ast_meta.get("original_user_id") or "").strip()
                        candidate_uids: list[str] = []
                        for uid_cand in (ast_owner_uid, ast_orig_uid):
                            if uid_cand and uid_cand not in candidate_uids:
                                candidate_uids.append(uid_cand)
                        if not candidate_uids and ast.canvas_id == target_cid and target_canvas.user_id:
                            candidate_uids.append(str(target_canvas.user_id))
                        if not candidate_uids:
                            continue
                        owner_has_access = False
                        for cand_uid in candidate_uids:
                            if cand_uid not in owner_canvas_access_cache:
                                owner_canvas_access_cache[cand_uid] = await has_canvas_access(
                                    db, target_canvas, cand_uid
                                )
                            if owner_canvas_access_cache[cand_uid]:
                                owner_has_access = True
                                break
                        if not owner_has_access:
                            continue
                    ast_team_id = str(ast_meta.get("team_id") or "").strip() or None
                    if not ast_team_id and ast.canvas_id:
                        if ast.canvas_id not in canvas_cache:
                            canvas_cache[ast.canvas_id] = await db.get(Canvas, ast.canvas_id)
                        ast_cvs = canvas_cache[ast.canvas_id]
                        if (
                            ast_cvs is not None
                            and ast_cvs.space_type == "team"
                            and ast_cvs.team_id
                        ):
                            ast_team_id = ast_cvs.team_id
                    if ast_team_id:
                        if ast_team_id not in team_access_cache:
                            team_access_cache[ast_team_id] = await is_team_member_or_owner(
                                db, str(ast_team_id), requester_user_id
                            )
                        if team_access_cache[ast_team_id]:
                            return True
            return False

        if not allow_unauthenticated_same_canvas or not canvas_id:
            return False
        if target_cid == canvas_id:
            return True
        if db is not None:
            node_canvas = await db.get(Canvas, canvas_id)
            target_canvas = await db.get(Canvas, target_cid)
            if (
                node_canvas is not None
                and target_canvas is not None
                and node_canvas.folder_id
                and target_canvas.folder_id == node_canvas.folder_id
                and node_canvas.space_type == target_canvas.space_type
                and (
                    (
                        node_canvas.space_type == "team"
                        and node_canvas.team_id == target_canvas.team_id
                    )
                    or (
                        node_canvas.space_type == "personal"
                        and node_canvas.user_id == target_canvas.user_id
                    )
                )
            ):
                return True
            if (
                node_canvas is not None
                and node_canvas.space_type == "team"
                and node_canvas.team_id
            ):
                matching_assets = (
                    await db.scalars(
                        select(Asset).where(
                            or_(
                                Asset.object_key == norm,
                                func.lower(Asset.object_key) == norm.lower(),
                            )
                        )
                    )
                ).all()
                canvas_cache = {canvas_id: node_canvas, target_cid: target_canvas}
                owner_canvas_access_cache_unauth: dict[str, bool] = {}
                for ast in matching_assets:
                    ast_meta = dict(ast.meta or {})
                    if (
                        ast_meta.get("space_type") == "team"
                        and bool(ast_meta.get("saved"))
                        and not ast_meta.get("deleted_from_library")
                    ):
                        if target_canvas is not None:
                            ast_owner_uid = str(ast_meta.get("user_id") or "").strip()
                            ast_orig_uid = str(ast_meta.get("original_user_id") or "").strip()
                            candidate_uids_unauth: list[str] = []
                            for uid_cand in (ast_owner_uid, ast_orig_uid):
                                if uid_cand and uid_cand not in candidate_uids_unauth:
                                    candidate_uids_unauth.append(uid_cand)
                            if (
                                not candidate_uids_unauth
                                and ast.canvas_id == target_cid
                                and target_canvas.user_id
                            ):
                                candidate_uids_unauth.append(str(target_canvas.user_id))
                            if not candidate_uids_unauth:
                                continue
                            owner_has_access_unauth = False
                            for cand_uid in candidate_uids_unauth:
                                if cand_uid not in owner_canvas_access_cache_unauth:
                                    owner_canvas_access_cache_unauth[cand_uid] = (
                                        await has_canvas_access(db, target_canvas, cand_uid)
                                    )
                                if owner_canvas_access_cache_unauth[cand_uid]:
                                    owner_has_access_unauth = True
                                    break
                            if not owner_has_access_unauth:
                                continue
                        ast_team_id = str(ast_meta.get("team_id") or "").strip() or None
                        if not ast_team_id and ast.canvas_id:
                            if ast.canvas_id not in canvas_cache:
                                canvas_cache[ast.canvas_id] = await db.get(Canvas, ast.canvas_id)
                            ast_cvs = canvas_cache[ast.canvas_id]
                            if (
                                ast_cvs is not None
                                and ast_cvs.space_type == "team"
                                and ast_cvs.team_id
                            ):
                                ast_team_id = ast_cvs.team_id
                        if ast_team_id and ast_team_id == node_canvas.team_id:
                            return True
        return False

    if prefix == "avatars":
        return bool(len(parts) >= 3 and requester_user_id and parts[1] == requester_user_id)

    if prefix == "previews":
        if (
            len(parts) < 4
            or parts[1].lower() not in ("timeline", "timeline_bundles")
            or not parts[2]
        ):
            return False
        target_canvas_id = parts[2]
        if requester_user_id:
            if db is None:
                return False
            cvs = await db.get(Canvas, target_canvas_id)
            return bool(await has_canvas_access(db, cvs, requester_user_id))
        if allow_unauthenticated_same_canvas and canvas_id and target_canvas_id == canvas_id:
            return True
        return False

    if prefix == "styles":
        if len(parts) != 3 or not parts[1] or not requester_user_id or db is None:
            return False
        from app.models.style_card import UserStyleCard

        style_row = await db.get(UserStyleCard, parts[1])
        if style_row is None:
            return False
        style_prefix = f"styles/{style_row.id}/"
        style_prefix_low = style_prefix.lower()
        active_keys: set[str] = set()
        for raw_u in list(style_row.preview_image_urls or []):
            u_str = str(raw_u or "").strip()
            if not u_str:
                continue
            cand_k = extract_storage_object_key(u_str)
            if not cand_k:
                stripped = unquote(u_str.split("?", 1)[0].split("#", 1)[0]).lstrip("/")
                idx_sp = stripped.lower().find(style_prefix_low)
                if idx_sp == 0 or (idx_sp > 0 and stripped[idx_sp - 1] == "/"):
                    cand_k = normalize_storage_object_key(stripped[idx_sp:])
            if cand_k:
                active_keys.add(cand_k.lower())
        if norm.lower() not in active_keys:
            return False
        if style_row.space_type == "personal":
            return bool(style_row.user_id == requester_user_id)
        if style_row.space_type == "team" and style_row.team_id:
            return bool(
                await is_team_member_or_owner(db, str(style_row.team_id), requester_user_id)
            )
        return False

    # All other prefixes fail closed
    return False
