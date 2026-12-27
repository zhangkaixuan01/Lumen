"""Personal BYOK Remote HTTP MCP Connectors CRUD, probe, and tool-sync REST API."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import encrypt_secret, is_masked_secret
from app.core.database import get_db, release_readonly_tx
from app.core.security import get_current_user
from app.mcp.client import (
    MCP_CONNECTOR_PRESETS,
    MCPPermissionMode,
    MCPToolAccessKind,
    MCPTransportKind,
    MCPTransportProbeKind,
    decrypt_connector_credentials,
    probe_mcp_endpoint,
    sanitize_discovered_tools,
)
from app.mcp.security import (
    MAX_CONNECTORS_PER_USER,
    MAX_ENABLED_CONNECTORS_PER_USER,
    MCPConfigError,
    MCPSecurityError,
    clean_mcp_header_value,
    mask_mcp_secret,
    validate_and_normalize_mcp_url,
    validate_connector_slug,
    validate_user_custom_headers,
)
from app.models.mcp_connector import UserMcpConnector
from app.models.user import User
from app.services.usage_audit import audit_scope

router = APIRouter(prefix="/mcp-connectors", tags=["mcp-connectors"])

VALID_TRANSPORTS = ("streamable_http", "sse")
VALID_PERMISSION_MODES = ("read_only", "confirm_writes", "auto")
VALID_AUTH_TYPES = ("none", "bearer", "api_key_header")


class McpConnectorProbeRequest(BaseModel):
    endpoint_url: str = Field(..., max_length=2048)
    transport: MCPTransportProbeKind = "auto"
    auth_type: Literal["none", "bearer", "api_key_header"] = "none"
    auth_header_name: str | None = Field(default=None, max_length=64)
    auth_token: str | None = Field(default=None, max_length=4096)
    custom_headers: dict[str, str] | None = None
    connector_id: str | None = Field(default=None, max_length=64)


class McpConnectorCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    slug: str = Field(..., min_length=2, max_length=32)
    preset_key: str | None = Field(default=None, max_length=48)
    transport: MCPTransportKind = "streamable_http"
    endpoint_url: str = Field(..., max_length=2048)
    auth_type: Literal["none", "bearer", "api_key_header"] = "none"
    auth_header_name: str | None = Field(default=None, max_length=64)
    auth_token: str | None = Field(default=None, max_length=4096)
    custom_headers: dict[str, str] | None = None
    permission_mode: MCPPermissionMode = "confirm_writes"
    is_enabled: bool = True
    tools_snapshot: list[dict[str, Any]] | None = Field(default=None, max_length=200)
    enabled_tool_names: list[str] | None = Field(default=None, max_length=200)
    tool_access_overrides: dict[str, MCPToolAccessKind] | None = None


class McpConnectorUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    slug: str | None = Field(default=None, min_length=2, max_length=32)
    preset_key: str | None = Field(default=None, max_length=48)
    transport: MCPTransportKind | None = None
    endpoint_url: str | None = Field(default=None, max_length=2048)
    auth_type: Literal["none", "bearer", "api_key_header"] | None = None
    auth_header_name: str | None = Field(default=None, max_length=64)
    auth_token: str | None = Field(default=None, max_length=4096)
    custom_headers: dict[str, str] | None = None
    permission_mode: MCPPermissionMode | None = None
    is_enabled: bool | None = None
    tools_snapshot: list[dict[str, Any]] | None = Field(default=None, max_length=200)
    enabled_tool_names: list[str] | None = Field(default=None, max_length=200)
    tool_access_overrides: dict[str, MCPToolAccessKind] | None = None


def _is_postgresql_session(db: AsyncSession) -> bool:
    bind = getattr(db, "bind", None)
    if bind is None:
        try:
            bind = db.get_bind()
        except Exception:
            bind = None
    return bool(bind is not None and getattr(getattr(bind, "dialect", None), "name", "") == "postgresql")


def _extract_origin_tuple(url: str) -> tuple[str, str, int]:
    _, scheme, host, port = validate_and_normalize_mcp_url(url)
    return (scheme, host, port)


def _apply_tool_access_overrides(
    tools: list[dict[str, Any]],
    overrides: dict[str, MCPToolAccessKind] | None,
) -> None:
    if not overrides:
        return
    for t in tools:
        tname = str(t.get("name") or "")
        if tname in overrides:
            ov = overrides[tname]
            if ov in ("read", "write"):
                t["access_kind"] = ov
                t["user_overridden"] = True


def _serialize_connector(c: UserMcpConnector) -> dict[str, Any]:
    auth_token, custom_headers, corrupted = decrypt_connector_credentials(c)
    tools = [dict(t) for t in list(c.tools_snapshot or []) if isinstance(t, dict)]
    valid_names = {str(t.get("name") or "") for t in tools if t.get("name")}
    enabled_names = [str(nm) for nm in list(c.enabled_tool_names or []) if str(nm) in valid_names]
    return {
        "id": c.id,
        "slug": c.slug,
        "name": c.name,
        "preset_key": c.preset_key,
        "transport": c.transport,
        "endpoint_url": c.endpoint_url,
        "auth_type": c.auth_type,
        "auth_header_name": c.auth_header_name,
        "has_auth_token": bool(c.auth_token_encrypted),
        "auth_token_masked": mask_mcp_secret(auth_token) if auth_token else "",
        "custom_headers_masked": {k: mask_mcp_secret(v) for k, v in custom_headers.items()},
        "credential_corrupted": corrupted,
        "permission_mode": c.permission_mode,
        "is_enabled": bool(c.is_enabled),
        "tools": tools,
        "enabled_tool_names": enabled_names,
        "tool_count": len(tools),
        "enabled_tool_count": len(enabled_names),
        "last_tested_at": c.last_tested_at.isoformat() if c.last_tested_at else None,
        "last_error": c.last_error,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
    }


def _compute_effective_enabled_tools(
    tools: list[dict[str, Any]],
    requested_names: list[str] | None,
    permission_mode: str,
) -> list[str]:
    tool_map = {str(t["name"]): t for t in tools if isinstance(t, dict) and t.get("name")}
    if requested_names is not None:
        picked = list(dict.fromkeys(str(n).strip() for n in requested_names if str(n).strip() in tool_map))
    else:
        picked = list(tool_map.keys())

    if permission_mode == "read_only":
        picked = [n for n in picked if tool_map[n].get("access_kind") == "read"]
    return picked


def _resolve_custom_headers_update(
    incoming: dict[str, str] | None,
    existing_plain: dict[str, str],
    *,
    origin_changed: bool,
    has_existing_encrypted: bool = False,
) -> dict[str, str]:
    if incoming is None:
        if origin_changed and (existing_plain or has_existing_encrypted):
            raise MCPConfigError("修改连接器目标域名或端口时，必须重新填写或清空已保存的自定义请求头密钥")
        return existing_plain
    existing_by_lower = {k.lower(): v for k, v in existing_plain.items()}
    resolved: dict[str, str] = {}
    for k, v in incoming.items():
        clean_k = str(k or "").strip()
        if not clean_k:
            continue
        str_v = str(v if v is not None else "").strip()
        if is_masked_secret(str_v):
            if origin_changed:
                raise MCPConfigError("修改连接器目标域名或端口时，必须重新填写自定义请求头密钥")
            k_low = clean_k.lower()
            if k_low not in existing_by_lower:
                raise MCPConfigError(f"自定义请求头 {clean_k} 不能直接保存掩码占位符，请填写真实值")
            resolved[clean_k] = existing_by_lower[k_low]
        else:
            resolved[clean_k] = clean_mcp_header_value(str_v)
    return resolved


async def _get_owned_connector(db: AsyncSession, connector_id: str, user_id: str) -> UserMcpConnector:
    row = await db.scalar(
        select(UserMcpConnector).where(
            UserMcpConnector.id == connector_id,
            UserMcpConnector.user_id == user_id,
        )
    )
    if row is None:
        raise HTTPException(status_code=404, detail="未找到该 MCP 连接器")
    return row


def _sync_inputs(connector: UserMcpConnector) -> tuple[Any, ...]:
    """Values used by a probe, independent of display-only changes and session refreshes."""
    return (
        connector.endpoint_url,
        connector.transport,
        connector.slug,
        connector.auth_type,
        connector.auth_header_name,
        connector.auth_token_encrypted,
        connector.custom_headers_encrypted,
        connector.tools_snapshot,
        connector.enabled_tool_names,
        connector.permission_mode,
    )


async def _write_probe_result(db: AsyncSession, connector: UserMcpConnector, **changes: Any) -> None:
    # SQLite has no SELECT FOR UPDATE. Check the version again in the actual write.
    saved = await db.execute(
        update(UserMcpConnector)
        .where(
            UserMcpConnector.id == connector.id,
            UserMcpConnector.user_id == connector.user_id,
            UserMcpConnector.updated_at == connector.updated_at,
        )
        .values(**changes)
        .execution_options(synchronize_session=False)
    )
    if not saved.rowcount:
        raise HTTPException(409, "同步期间连接器配置已变化，请重新发起同步")
    await db.commit()


async def _reload_owned_connector_fresh(db: AsyncSession, connector_id: str, user_id: str) -> UserMcpConnector | None:
    stmt = (
        select(UserMcpConnector)
        .where(
            UserMcpConnector.id == connector_id,
            UserMcpConnector.user_id == user_id,
        )
        .execution_options(populate_existing=True)
    )
    if _is_postgresql_session(db):
        stmt = stmt.with_for_update()
    return await db.scalar(stmt)


@router.get("")
async def list_mcp_connectors(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    rows = list(
        (
            await db.scalars(
                select(UserMcpConnector)
                .where(UserMcpConnector.user_id == current_user.id)
                .order_by(UserMcpConnector.created_at.asc())
            )
        ).all()
    )
    return {
        "connectors": [_serialize_connector(r) for r in rows],
        "presets": MCP_CONNECTOR_PRESETS,
        "limits": {
            "max_connectors": MAX_CONNECTORS_PER_USER,
            "max_enabled": MAX_ENABLED_CONNECTORS_PER_USER,
        },
    }


@router.post("/probe")
async def probe_mcp_connector_endpoint(
    payload: McpConnectorProbeRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    existing: UserMcpConnector | None = None
    existing_token: str | None = None
    existing_headers: dict[str, str] = {}
    existing_snapshot: list[dict[str, Any]] | None = None
    existing_corrupted = False
    origin_changed = False

    try:
        normalized_url, scheme, host, port = validate_and_normalize_mcp_url(payload.endpoint_url)
        if payload.connector_id:
            existing = await _get_owned_connector(db, payload.connector_id, current_user.id)
            tok, hdrs, corrupted = decrypt_connector_credentials(existing)
            existing_corrupted = corrupted
            if not corrupted:
                existing_token = tok
                existing_headers = hdrs
            existing_snapshot = list(existing.tools_snapshot or [])
            try:
                old_origin = _extract_origin_tuple(existing.endpoint_url)
                origin_changed = old_origin != (scheme, host, port)
            except MCPSecurityError:
                origin_changed = True

        explicit_clear_token = payload.auth_token is not None and not payload.auth_token.strip()
        raw_in_tok = (payload.auth_token or "").strip()
        if existing is not None and existing_corrupted:
            has_fresh_tok = bool(raw_in_tok) and not is_masked_secret(raw_in_tok)
            if payload.auth_type != "none" and not has_fresh_tok and not explicit_clear_token:
                raise MCPConfigError("该连接器已保存的认证密钥无法解密，请重新填写真实密钥")
            if existing.custom_headers_encrypted and (
                payload.custom_headers is None
                or any(is_masked_secret(str(v or "")) for v in payload.custom_headers.values())
            ):
                raise MCPConfigError("该连接器已保存的认证密钥无法解密，请重新填写真实密钥")

        if explicit_clear_token or payload.auth_type == "none":
            eff_token: str | None = None
        elif raw_in_tok and is_masked_secret(raw_in_tok):
            if existing is None or existing_token is None:
                raise MCPConfigError("请填写真实的认证密钥，不能提交掩码占位符")
            if origin_changed:
                raise MCPConfigError("修改连接器目标域名或端口时，出于安全保护必须重新填写认证密钥")
            eff_token = existing_token
        elif not raw_in_tok and existing is not None:
            if origin_changed and (existing_token or existing.auth_token_encrypted):
                raise MCPConfigError("修改连接器目标域名或端口时，出于安全保护必须重新填写认证密钥")
            eff_token = existing_token
        else:
            eff_token = (clean_mcp_header_value(raw_in_tok) or None) if raw_in_tok else None

        eff_custom_headers = _resolve_custom_headers_update(
            payload.custom_headers,
            existing_headers,
            origin_changed=origin_changed,
            has_existing_encrypted=bool(existing and existing.custom_headers_encrypted),
        )
        slug_hint = existing.slug if existing is not None else "probe"
    except MCPSecurityError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Release idle read-only DB transaction before opening 20s outbound HTTP probe
    await release_readonly_tx(db)

    try:
        with audit_scope(
            user_id=current_user.id,
            preloaded_user=current_user,
        ):
            probe_res = await probe_mcp_endpoint(
                endpoint_url=normalized_url,
                transport=payload.transport,
                auth_type=payload.auth_type,
                auth_header_name=payload.auth_header_name,
                auth_token=eff_token,
                custom_headers=eff_custom_headers,
                existing_snapshot=existing_snapshot,
                connector_slug=slug_hint,
            )
    except MCPSecurityError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {
        "ok": True,
        "detected_transport": probe_res.detected_transport,
        "normalized_url": probe_res.normalized_url,
        "server_name": probe_res.server_name,
        "server_version": probe_res.server_version,
        "latency_ms": probe_res.latency_ms,
        "tools": probe_res.tools,
        "dropped_tool_count": probe_res.dropped_tool_count,
    }


@router.post("", status_code=201)
async def create_mcp_connector(
    payload: McpConnectorCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    try:
        clean_name = payload.name.strip()
        if not clean_name:
            raise MCPConfigError("连接器名称不能为空")
        clean_slug = validate_connector_slug(payload.slug)
        normalized_url, _, _, _ = validate_and_normalize_mcp_url(payload.endpoint_url)

        if payload.auth_token and is_masked_secret(payload.auth_token):
            raise MCPConfigError("新建连接器请填写真实密钥，不能使用掩码占位符")
        raw_tok = clean_mcp_header_value(payload.auth_token) or None if payload.auth_token is not None else None

        if payload.custom_headers:
            for k, v in payload.custom_headers.items():
                if is_masked_secret(str(v or "")):
                    raise MCPConfigError(f"自定义请求头 {k} 不能使用掩码占位符")

        clean_auth_hdr, clean_custom = validate_user_custom_headers(
            payload.custom_headers,
            auth_type=payload.auth_type,
            auth_header_name=payload.auth_header_name,
            auth_token=raw_tok,
        )
    except MCPSecurityError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if _is_postgresql_session(db):
        await db.scalar(select(User.id).where(User.id == current_user.id).with_for_update())

    total_count = int(
        await db.scalar(select(func.count(UserMcpConnector.id)).where(UserMcpConnector.user_id == current_user.id)) or 0
    )
    if total_count >= MAX_CONNECTORS_PER_USER:
        raise HTTPException(
            status_code=400,
            detail=f"单个账号最多可添加 {MAX_CONNECTORS_PER_USER} 个外部 MCP 连接器",
        )

    if payload.is_enabled:
        enabled_count = int(
            await db.scalar(
                select(func.count(UserMcpConnector.id)).where(
                    UserMcpConnector.user_id == current_user.id,
                    UserMcpConnector.is_enabled.is_(True),
                )
            )
            or 0
        )
        if enabled_count >= MAX_ENABLED_CONNECTORS_PER_USER:
            raise HTTPException(
                status_code=400,
                detail=(f"最多可同时启用 {MAX_ENABLED_CONNECTORS_PER_USER} 个 MCP 连接器，请先关闭不常用的连接器"),
            )

    dup = await db.scalar(
        select(UserMcpConnector.id).where(
            UserMcpConnector.user_id == current_user.id,
            UserMcpConnector.slug == clean_slug,
        )
    )
    if dup is not None:
        raise HTTPException(
            status_code=409,
            detail=f"连接器标识「{clean_slug}」已存在，请使用其他英文短标识",
        )

    cleaned_tools: list[dict[str, Any]] = []
    if payload.tools_snapshot is not None:
        cleaned_tools, _ = sanitize_discovered_tools(
            payload.tools_snapshot,
            trust_item_access_kind=True,
        )
    _apply_tool_access_overrides(cleaned_tools, payload.tool_access_overrides)

    enabled_names = _compute_effective_enabled_tools(
        cleaned_tools,
        payload.enabled_tool_names,
        payload.permission_mode,
    )

    tok_enc = encrypt_secret(raw_tok) if raw_tok and payload.auth_type != "none" else None
    hdrs_enc = encrypt_secret(json.dumps(clean_custom, ensure_ascii=False)) if clean_custom else None

    connector = UserMcpConnector(
        user_id=current_user.id,
        slug=clean_slug,
        name=clean_name,
        preset_key=(payload.preset_key or "").strip() or None,
        transport=payload.transport,
        endpoint_url=normalized_url,
        auth_type=payload.auth_type,
        auth_header_name=clean_auth_hdr if payload.auth_type == "api_key_header" else None,
        auth_token_encrypted=tok_enc,
        custom_headers_encrypted=hdrs_enc,
        permission_mode=payload.permission_mode,
        is_enabled=bool(payload.is_enabled),
        tools_snapshot=cleaned_tools,
        enabled_tool_names=enabled_names,
        last_tested_at=datetime.now(UTC) if cleaned_tools else None,
        last_error=None,
    )
    db.add(connector)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail=f"连接器标识「{clean_slug}」已存在，请使用其他英文短标识",
        ) from exc
    await db.refresh(connector)
    return _serialize_connector(connector)


@router.patch("/{connector_id}")
async def update_mcp_connector(
    connector_id: str,
    payload: McpConnectorUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    connector = await _get_owned_connector(db, connector_id, current_user.id)
    fields_set = payload.model_fields_set

    existing_token, existing_custom_headers, _ = decrypt_connector_credentials(connector)

    try:
        old_origin: tuple[str, str, int] | None = None
        try:
            old_origin = _extract_origin_tuple(connector.endpoint_url)
        except MCPSecurityError:
            old_origin = None

        next_url = connector.endpoint_url
        origin_changed = False
        if "endpoint_url" in fields_set and payload.endpoint_url is not None:
            next_url, n_scheme, n_host, n_port = validate_and_normalize_mcp_url(payload.endpoint_url)
            origin_changed = old_origin is None or old_origin != (n_scheme, n_host, n_port)

        if "name" in fields_set and payload.name is not None:
            clean_name = payload.name.strip()
            if not clean_name:
                raise MCPConfigError("连接器名称不能为空")
            connector.name = clean_name

        if "slug" in fields_set and payload.slug is not None:
            next_slug = validate_connector_slug(payload.slug)
            if next_slug != connector.slug:
                dup = await db.scalar(
                    select(UserMcpConnector.id).where(
                        UserMcpConnector.user_id == current_user.id,
                        UserMcpConnector.slug == next_slug,
                        UserMcpConnector.id != connector.id,
                    )
                )
                if dup is not None:
                    raise HTTPException(
                        status_code=409,
                        detail=f"连接器标识「{next_slug}」已存在，请使用其他英文短标识",
                    )
                connector.slug = next_slug

        if "preset_key" in fields_set:
            connector.preset_key = (payload.preset_key or "").strip() or None

        if "transport" in fields_set and payload.transport is not None:
            connector.transport = payload.transport

        next_auth_type = (
            payload.auth_type if ("auth_type" in fields_set and payload.auth_type is not None) else connector.auth_type
        )
        next_auth_hdr = payload.auth_header_name if "auth_header_name" in fields_set else connector.auth_header_name

        # Resolve auth_token: `payload.auth_token is None` keeps existing token; only explicit `""`
        # or `next_auth_type == "none"` clears `auth_token_encrypted`.
        explicit_clear_token = (
            "auth_token" in fields_set and payload.auth_token is not None and not payload.auth_token.strip()
        )
        fresh_unmasked_token = False
        if next_auth_type == "none" or explicit_clear_token:
            next_token: str | None = None
        elif "auth_token" in fields_set and payload.auth_token is not None:
            raw_in_tok = payload.auth_token.strip()
            if is_masked_secret(raw_in_tok):
                if origin_changed and connector.auth_token_encrypted:
                    raise MCPConfigError("修改连接器目标域名或端口时，出于安全保护必须重新填写认证密钥")
                if existing_token is None and connector.auth_token_encrypted:
                    raise MCPConfigError("原保存密钥已失效，请重新填写真实密钥")
                next_token = existing_token
            else:
                next_token = clean_mcp_header_value(raw_in_tok)
                if not next_token:
                    explicit_clear_token = True
                    next_token = None
                else:
                    fresh_unmasked_token = True
        else:
            if origin_changed and connector.auth_token_encrypted:
                raise MCPConfigError("修改连接器目标域名或端口时，出于安全保护必须重新填写认证密钥")
            next_token = existing_token

        next_custom = (
            _resolve_custom_headers_update(
                payload.custom_headers,
                existing_custom_headers,
                origin_changed=origin_changed,
                has_existing_encrypted=bool(connector.custom_headers_encrypted),
            )
            if "custom_headers" in fields_set or origin_changed
            else existing_custom_headers
        )

        clean_auth_hdr, clean_custom = validate_user_custom_headers(
            next_custom,
            auth_type=next_auth_type,
            auth_header_name=next_auth_hdr,
            auth_token=next_token,
        )

        connector.endpoint_url = next_url
        connector.auth_type = next_auth_type
        connector.auth_header_name = clean_auth_hdr if next_auth_type == "api_key_header" else None
        if next_auth_type == "none" or explicit_clear_token:
            connector.auth_token_encrypted = None
        elif fresh_unmasked_token and next_token is not None:
            connector.auth_token_encrypted = encrypt_secret(next_token)

        if "custom_headers" in fields_set and payload.custom_headers is not None:
            connector.custom_headers_encrypted = (
                encrypt_secret(json.dumps(clean_custom, ensure_ascii=False)) if clean_custom else None
            )
    except MCPSecurityError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if "is_enabled" in fields_set and payload.is_enabled is True and not connector.is_enabled:
        if _is_postgresql_session(db):
            await db.scalar(select(User.id).where(User.id == current_user.id).with_for_update())
        enabled_count = int(
            await db.scalar(
                select(func.count(UserMcpConnector.id)).where(
                    UserMcpConnector.user_id == current_user.id,
                    UserMcpConnector.is_enabled.is_(True),
                    UserMcpConnector.id != connector.id,
                )
            )
            or 0
        )
        if enabled_count >= MAX_ENABLED_CONNECTORS_PER_USER:
            raise HTTPException(
                status_code=400,
                detail=(f"最多可同时启用 {MAX_ENABLED_CONNECTORS_PER_USER} 个 MCP 连接器，请先关闭不常用的连接器"),
            )

    if "is_enabled" in fields_set and payload.is_enabled is not None:
        connector.is_enabled = bool(payload.is_enabled)

    if "permission_mode" in fields_set and payload.permission_mode is not None:
        connector.permission_mode = payload.permission_mode

    had_prev_tools = bool(connector.tools_snapshot)
    cur_tools = [dict(t) for t in list(connector.tools_snapshot or []) if isinstance(t, dict)]
    if "tools_snapshot" in fields_set and payload.tools_snapshot is not None:
        cur_tools, _ = sanitize_discovered_tools(
            payload.tools_snapshot,
            existing_snapshot=cur_tools,
            trust_item_access_kind=True,
        )
        connector.last_tested_at = datetime.now(UTC)
        connector.last_error = None

    _apply_tool_access_overrides(cur_tools, payload.tool_access_overrides)

    connector.tools_snapshot = cur_tools
    if "enabled_tool_names" in fields_set and payload.enabled_tool_names is not None:
        req_enabled: list[str] | None = payload.enabled_tool_names
    elif "tools_snapshot" in fields_set and payload.tools_snapshot is not None and not had_prev_tools:
        req_enabled = None
    else:
        req_enabled = list(connector.enabled_tool_names or [])
    connector.enabled_tool_names = _compute_effective_enabled_tools(
        cur_tools,
        req_enabled,
        connector.permission_mode,
    )

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail="连接器标识冲突") from exc
    await db.refresh(connector)
    return _serialize_connector(connector)


@router.post("/{connector_id}/sync-tools")
async def sync_mcp_connector_tools(
    connector_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    connector = await _get_owned_connector(db, connector_id, current_user.id)
    auth_token, custom_headers, corrupted = decrypt_connector_credentials(connector)
    if corrupted:
        raise HTTPException(
            status_code=400,
            detail="该连接器已保存的认证密钥无法解密，请重新填写密钥后再同步",
        )

    probe_inputs = _sync_inputs(connector)
    endpoint_url = connector.endpoint_url
    transport: MCPTransportProbeKind = "sse" if (connector.transport or "").lower() == "sse" else "streamable_http"
    auth_type = connector.auth_type
    auth_header_name = connector.auth_header_name
    existing_snap = list(connector.tools_snapshot or [])
    slug = connector.slug

    # Release read-only DB transaction before opening 20s outbound HTTP probe
    await release_readonly_tx(db)

    try:
        with audit_scope(
            user_id=current_user.id,
            preloaded_user=current_user,
        ):
            probe_res = await probe_mcp_endpoint(
                endpoint_url=endpoint_url,
                transport=transport,
                auth_type=auth_type,
                auth_header_name=auth_header_name,
                auth_token=auth_token,
                custom_headers=custom_headers,
                existing_snapshot=existing_snap,
                connector_slug=slug,
            )
    except MCPSecurityError as exc:
        err_msg = str(exc)
        fresh_err = await _reload_owned_connector_fresh(db, connector_id, current_user.id)
        if fresh_err is not None and _sync_inputs(fresh_err) == probe_inputs:
            await _write_probe_result(db, fresh_err, last_error=err_msg[:500])
        raise HTTPException(status_code=400, detail=err_msg) from exc

    fresh = await _reload_owned_connector_fresh(db, connector_id, current_user.id)
    if fresh is None:
        raise HTTPException(status_code=404, detail="未找到该 MCP 连接器")
    if _sync_inputs(fresh) != probe_inputs:
        raise HTTPException(
            status_code=409,
            detail="同步期间连接器配置已发生变更，请重新发起同步",
        )

    latest_snap = [dict(t) for t in list(fresh.tools_snapshot or []) if isinstance(t, dict)]
    latest_overrides: dict[str, MCPToolAccessKind] = {}
    for prev_t in latest_snap:
        if prev_t.get("user_overridden") and prev_t.get("name"):
            ak = str(prev_t.get("access_kind") or "").strip().lower()
            if ak in ("read", "write"):
                latest_overrides[str(prev_t["name"])] = ak  # type: ignore[assignment]

    synced_tools = [dict(t) for t in probe_res.tools]
    _apply_tool_access_overrides(synced_tools, latest_overrides)

    fresh_prev_names = {str(t.get("name") or "") for t in latest_snap if t.get("name")}
    merged_candidates = [str(n) for n in list(fresh.enabled_tool_names or [])]
    for t in synced_tools:
        tn = str(t["name"])
        if tn not in fresh_prev_names and tn not in merged_candidates:
            # Never auto-enable newly discovered `write` tools when `permission_mode == "auto"`
            if t.get("access_kind") == "read" or fresh.permission_mode != "auto":
                merged_candidates.append(tn)

    await _write_probe_result(
        db,
        fresh,
        tools_snapshot=synced_tools,
        transport=probe_res.detected_transport,
        last_tested_at=datetime.now(UTC),
        last_error=None,
        enabled_tool_names=_compute_effective_enabled_tools(
            synced_tools,
            merged_candidates,
            fresh.permission_mode,
        ),
    )
    await db.refresh(fresh)
    return _serialize_connector(fresh)


@router.delete("/{connector_id}")
async def delete_mcp_connector(
    connector_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    connector = await _get_owned_connector(db, connector_id, current_user.id)
    await db.delete(connector)
    await db.commit()
    return {"ok": True, "deleted_id": connector_id}
