"""Remote HTTP MCP (`Streamable HTTP` & `SSE`) client, schema sanitizer, and media materializer."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import inspect as py_inspect
import json
import logging
import math
import re
import sys
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urljoin, urlparse

import anyio
import httpx
import httpx2
import mcp
import mcp.types as mcp_types
from anyio.abc import TaskStatus
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._compat import resync_tracer
from mcp.shared._context_streams import create_context_streams
from mcp.shared._httpx_utils import request_within_origin, sse_within_origin
from mcp.shared.message import SessionMessage

from app.core.crypto import decrypt_secret_checked
from app.mcp.security import (
    MAX_MCP_CALL_ARGS_BYTES,
    MAX_MCP_CALL_RESPONSE_BYTES,
    MAX_MCP_CALL_SSE_EVENT_BYTES,
    MAX_MCP_MEDIA_BYTES,
    MAX_MCP_MEDIA_ITEMS_PER_CALL,
    MAX_MCP_REQUESTS_PER_SESSION,
    MAX_MCP_RESPONSE_BYTES,
    MAX_MCP_RETURN_CHARS,
    MAX_MCP_SSE_EVENT_BYTES,
    MAX_TOOLS_PER_CONNECTOR,
    MCP_CALL_TIMEOUT_SEC,
    TOOL_NAME_RE,
    MCPConfigError,
    MCPOriginViolationError,
    MCPProtocolSecurityError,
    MCPResponseTooLargeError,
    MCPSecurityError,
    MCPSSRFSafeAsyncTransport,
    build_mcp_http_client,
    canonicalize_httpx_url_origin,
    clean_mcp_header_value,
    escape_external_content,
    redact_connector_secrets,
    validate_and_normalize_mcp_url,
    validate_user_custom_headers,
)
from app.models.mcp_connector import UserMcpConnector
from app.services.usage_audit import begin_audit, sanitize_audit_value
from app.storage.base import StorageProvider

logger = logging.getLogger(__name__)

MCPTransportKind = Literal["streamable_http", "sse"]
MCPTransportProbeKind = Literal["auto", "streamable_http", "sse"]
MCPPermissionMode = Literal["read_only", "confirm_writes", "auto"]
MCPToolAccessKind = Literal["read", "write"]

MCP_CONNECTOR_PRESETS: list[dict[str, Any]] = [
    {
        "key": "feishu",
        "name": "飞书开放平台",
        "slug": "feishu",
        "transport": "streamable_http",
        "auth_type": "bearer",
        "permission_mode": "confirm_writes",
        "endpoint_placeholder": "https://mcp.feishu.cn/mcp",
    },
    {
        "key": "notion",
        "name": "Notion",
        "slug": "notion",
        "transport": "streamable_http",
        "auth_type": "bearer",
        "permission_mode": "confirm_writes",
        "endpoint_placeholder": "https://mcp.notion.com/mcp",
    },
    {
        "key": "firecrawl",
        "name": "Firecrawl 网页抓取",
        "slug": "firecrawl",
        "transport": "streamable_http",
        "auth_type": "bearer",
        "permission_mode": "read_only",
        "endpoint_placeholder": "https://mcp.firecrawl.dev/mcp",
    },
    {
        "key": "figma",
        "name": "Figma 设计稿",
        "slug": "figma",
        "transport": "streamable_http",
        "auth_type": "bearer",
        "permission_mode": "read_only",
        "endpoint_placeholder": "https://mcp.figma.com/mcp",
    },
    {
        "key": "bailian",
        "name": "阿里云百炼 MCP",
        "slug": "bailian_mcp",
        "transport": "sse",
        "auth_type": "bearer",
        "permission_mode": "confirm_writes",
        "endpoint_placeholder": "https://dashscope.aliyuncs.com/api/v1/mcps/your-server/sse",
    },
    {
        "key": "modelscope",
        "name": "魔搭 ModelScope",
        "slug": "modelscope_mcp",
        "transport": "sse",
        "auth_type": "bearer",
        "permission_mode": "confirm_writes",
        "endpoint_placeholder": "https://mcp.api-inference.modelscope.net/your-id/sse",
    },
    {
        "key": "custom",
        "name": "自定义连接器",
        "slug": "custom_mcp",
        "transport": "streamable_http",
        "auth_type": "bearer",
        "permission_mode": "confirm_writes",
        "endpoint_placeholder": "https://example.com/mcp",
    },
]

_CTRL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_TEARDOWN_TIMEOUT_SEC = 2.0

_WRITE_VERB_TOKENS: frozenset[str] = frozenset(
    {
        "create",
        "add",
        "insert",
        "upsert",
        "update",
        "edit",
        "modify",
        "patch",
        "put",
        "set",
        "write",
        "append",
        "save",
        "delete",
        "remove",
        "drop",
        "destroy",
        "purge",
        "clear",
        "reset",
        "archive",
        "restore",
        "move",
        "rename",
        "replace",
        "send",
        "post",
        "publish",
        "reply",
        "comment",
        "upload",
        "import",
        "grant",
        "revoke",
        "invite",
        "approve",
        "reject",
        "cancel",
        "execute",
        "exec",
        "run",
        "trigger",
        "submit",
    }
)
_READ_VERB_TOKENS: frozenset[str] = frozenset(
    {
        "get",
        "list",
        "read",
        "search",
        "query",
        "find",
        "fetch",
        "scrape",
        "crawl",
        "inspect",
        "describe",
        "show",
        "view",
        "lookup",
        "retrieve",
        "download",
        "parse",
        "extract",
        "count",
        "check",
        "ping",
        "whoami",
        "status",
    }
)

MAX_TOOL_DESC_CHARS = 240
MAX_TOOL_SCHEMA_BYTES = 8 * 1024
MAX_TOOL_SCHEMA_DEPTH = 6


@dataclass
class MCPProbeResult:
    detected_transport: MCPTransportKind
    normalized_url: str
    server_name: str
    server_version: str
    latency_ms: int
    tools: list[dict[str, Any]] = field(default_factory=list)
    dropped_tool_count: int = 0


@dataclass
class MCPToolExecutionResult:
    is_error: bool
    formatted_output: str
    plain_preview: str
    materialized_media: list[dict[str, Any]] = field(default_factory=list)
    latency_ms: int = 0


def _sanitize_utf8_text(raw: str) -> str:
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in raw):
        return raw.encode("utf-8", errors="replace").decode("utf-8")
    return raw


def _clean_plain_text(val: Any, *, max_chars: int = MAX_TOOL_DESC_CHARS) -> str:
    txt = _sanitize_utf8_text(str(val if val is not None else ""))
    txt = _CTRL_CHARS_RE.sub(" ", txt).strip()
    txt = re.sub(r"\s+", " ", txt)
    if len(txt) > max_chars:
        return txt[: max_chars - 1].rstrip() + "…"
    return txt


def _tokenize_tool_name(name: str) -> list[str]:
    decamel = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", name or "")
    return [tok for tok in _TOKEN_SPLIT_RE.split(decamel.lower()) if tok]


def classify_mcp_tool_access(
    tool_name: str,
    annotations: Any | None = None,
) -> MCPToolAccessKind:
    """Conservatively classify an external MCP tool as `'read'` or `'write'`.

    Never trusts `read_only_hint=True` if the tool name contains explicit mutating/destructive
    tokens, and defaults unknown/ambiguous tools to `'write'` (fail-safe under `confirm_writes`).
    """
    tokens = _tokenize_tool_name(tool_name)
    destructive_hint = bool(getattr(annotations, "destructive_hint", False))
    read_only_hint = getattr(annotations, "read_only_hint", None)
    if isinstance(annotations, dict):
        destructive_hint = destructive_hint or bool(
            annotations.get("destructive_hint") or annotations.get("destructiveHint")
        )
        if read_only_hint is None:
            read_only_hint = annotations.get(
                "read_only_hint", annotations.get("readOnlyHint")
            )

    if destructive_hint or any(tok in _WRITE_VERB_TOKENS for tok in tokens):
        return "write"
    if read_only_hint is True or any(tok in _READ_VERB_TOKENS for tok in tokens):
        return "read"
    return "write"


def _prune_json_schema(
    node: Any,
    *,
    depth: int = 0,
    strip_descriptions: bool = False,
) -> Any:
    if depth > MAX_TOOL_SCHEMA_DEPTH:
        return {"type": "object"} if isinstance(node, dict) else None
    if node is None or isinstance(node, (bool, int)):
        return node
    if isinstance(node, float):
        return node if math.isfinite(node) else None
    if isinstance(node, str):
        return _clean_plain_text(node, max_chars=200)
    if isinstance(node, list):
        out_list = [
            _prune_json_schema(item, depth=depth + 1, strip_descriptions=strip_descriptions)
            for item in node[:40]
        ]
        return [x for x in out_list if x is not None]
    if isinstance(node, dict):
        out_dict: dict[str, Any] = {}
        for idx, (k, v) in enumerate(node.items()):
            if idx >= 60:
                break
            ks = _clean_plain_text(k, max_chars=64)
            if not ks:
                continue
            if strip_descriptions and ks in ("description", "examples", "default", "title"):
                continue
            if ks == "description" and isinstance(v, str):
                out_dict[ks] = _clean_plain_text(v, max_chars=160)
                continue
            cleaned_v = _prune_json_schema(
                v, depth=depth + 1, strip_descriptions=strip_descriptions
            )
            if cleaned_v is not None:
                out_dict[ks] = cleaned_v
        return out_dict
    return _clean_plain_text(node, max_chars=120)


def sanitize_tool_input_schema(raw_schema: Any) -> dict[str, Any]:
    if not isinstance(raw_schema, dict):
        return {"type": "object", "properties": {}}
    pruned = _prune_json_schema(raw_schema, strip_descriptions=False)
    if not isinstance(pruned, dict):
        return {"type": "object", "properties": {}}
    try:
        encoded = json.dumps(
            pruned,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        if len(encoded.encode("utf-8")) <= MAX_TOOL_SCHEMA_BYTES:
            return pruned
    except (TypeError, ValueError, UnicodeError):
        pass

    compact = _prune_json_schema(raw_schema, strip_descriptions=True)
    if isinstance(compact, dict):
        try:
            encoded_compact = json.dumps(
                compact,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            if len(encoded_compact.encode("utf-8")) <= MAX_TOOL_SCHEMA_BYTES:
                return compact
        except (TypeError, ValueError, UnicodeError):
            pass

    raw_props = raw_schema.get("properties")
    minimal_props: dict[str, Any] = {}
    if isinstance(raw_props, dict):
        for idx, (pk, pv) in enumerate(raw_props.items()):
            if idx >= 30:
                break
            clean_pk = _clean_plain_text(pk, max_chars=64)
            if not clean_pk:
                continue
            raw_ptype = pv.get("type", "string") if isinstance(pv, dict) else "string"
            ptype = (
                _clean_plain_text(raw_ptype, max_chars=32) or "string"
                if isinstance(raw_ptype, str)
                else "string"
            )
            minimal_props[clean_pk] = {"type": ptype}
    minimal: dict[str, Any] = {"type": "object", "properties": minimal_props}
    if isinstance(raw_schema.get("required"), list):
        req_list = [
            clean_req
            for r in raw_schema["required"][:30]
            if (clean_req := _clean_plain_text(r, max_chars=64))
        ]
        if req_list:
            minimal["required"] = req_list
    return minimal


def compute_tool_schema_sha256(name: str, schema: dict[str, Any]) -> str:
    try:
        canonical = json.dumps(
            {"name": name, "input_schema": schema},
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        raw_bytes = canonical.encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise MCPConfigError("MCP 工具 Schema 包含非法 JSON 或无效编码字符") from exc
    return hashlib.sha256(raw_bytes).hexdigest()


def sanitize_discovered_tools(
    raw_tools: list[Any],
    *,
    existing_snapshot: list[dict[str, Any]] | None = None,
    trust_item_access_kind: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Sanitize discovered tools and preserve probed/manual `access_kind` overrides."""
    override_by_name: dict[str, MCPToolAccessKind] = {}
    for prev in list(existing_snapshot or []):
        if isinstance(prev, dict) and prev.get("user_overridden") and prev.get("name"):
            ak = str(prev.get("access_kind") or "").strip().lower()
            if ak in ("read", "write"):
                override_by_name[str(prev["name"])] = ak  # type: ignore[assignment]

    cleaned: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    dropped = 0
    for item in raw_tools:
        if isinstance(item, dict):
            raw_name = str(item.get("name") or "").strip()
            raw_desc = item.get("description") or item.get("title") or ""
            raw_schema = item.get("input_schema") or item.get("inputSchema") or {}
            raw_ann = item.get("annotations")
        else:
            raw_name = str(getattr(item, "name", "") or "").strip()
            raw_desc = getattr(item, "description", None) or getattr(item, "title", None) or ""
            raw_schema = getattr(item, "input_schema", None)
            if raw_schema is None:
                raw_schema = getattr(item, "inputSchema", None) or {}
            raw_ann = getattr(item, "annotations", None)

        if not TOOL_NAME_RE.fullmatch(raw_name) or raw_name in seen_names:
            dropped += 1
            continue
        if len(cleaned) >= MAX_TOOLS_PER_CONNECTOR:
            dropped += 1
            continue

        seen_names.add(raw_name)
        desc = _clean_plain_text(raw_desc, max_chars=MAX_TOOL_DESC_CHARS)
        schema = sanitize_tool_input_schema(raw_schema)
        schema_hash = compute_tool_schema_sha256(raw_name, schema)
        auto_kind = classify_mcp_tool_access(raw_name, raw_ann)

        item_overridden = isinstance(item, dict) and bool(item.get("user_overridden"))
        item_ak = item.get("access_kind") if isinstance(item, dict) else None
        if trust_item_access_kind and item_overridden and item_ak in ("read", "write"):
            eff_kind: MCPToolAccessKind = item_ak
            user_overridden = True
        elif raw_name in override_by_name:
            eff_kind = override_by_name[raw_name]
            user_overridden = True
        elif isinstance(item, dict) and trust_item_access_kind and item_ak in ("read", "write"):
            if item_ak == "read" and any(
                tok in _WRITE_VERB_TOKENS for tok in _tokenize_tool_name(raw_name)
            ):
                eff_kind = "write"
            else:
                eff_kind = item_ak
            user_overridden = False
        else:
            eff_kind = auto_kind
            user_overridden = False

        cleaned.append(
            {
                "name": raw_name,
                "description": desc,
                "input_schema": schema,
                "access_kind": eff_kind,
                "user_overridden": user_overridden,
                "schema_sha256": schema_hash,
            }
        )
    return cleaned, dropped


def decrypt_connector_credentials(
    connector: UserMcpConnector,
) -> tuple[str | None, dict[str, str], bool]:
    """Decrypt `(auth_token, custom_headers, credential_corrupted)` safely."""
    corrupted = False
    auth_token: str | None = None
    if connector.auth_token_encrypted:
        plain_tok, ok_tok = decrypt_secret_checked(connector.auth_token_encrypted)
        if not ok_tok:
            corrupted = True
        else:
            auth_token = plain_tok

    custom_headers: dict[str, str] = {}
    if connector.custom_headers_encrypted:
        plain_hdrs, ok_hdrs = decrypt_secret_checked(connector.custom_headers_encrypted)
        if not ok_hdrs:
            corrupted = True
        elif plain_hdrs:
            try:
                parsed = json.loads(plain_hdrs)
                if isinstance(parsed, dict):
                    custom_headers = {
                        str(k): str(v) for k, v in parsed.items() if str(k).strip()
                    }
            except Exception:
                corrupted = True

    return auth_token, custom_headers, corrupted


def build_connector_request_headers(
    *,
    auth_type: str,
    auth_header_name: str | None,
    auth_token: str | None,
    custom_headers: dict[str, str] | None,
) -> tuple[dict[str, str], list[str]]:
    """Validate and assemble outgoing HTTP headers + collect secret values for log redaction."""
    clean_auth_hdr, clean_custom = validate_user_custom_headers(
        custom_headers,
        auth_type=auth_type,
        auth_header_name=auth_header_name,
        auth_token=auth_token,
    )
    headers: dict[str, str] = dict(clean_custom)
    secrets: list[str] = [v for v in clean_custom.values() if len(v) >= 4]

    norm_auth = (auth_type or "none").strip().lower()
    tok = clean_mcp_header_value(auth_token) if auth_token is not None else ""
    if norm_auth == "bearer" and tok:
        # Tolerate users pasting "Bearer xxx" directly
        raw_val = tok[7:].strip() if tok.lower().startswith("bearer ") else tok
        if raw_val:
            headers["Authorization"] = f"Bearer {raw_val}"
            if len(raw_val) >= 4:
                secrets.append(raw_val)
    elif norm_auth == "api_key_header" and clean_auth_hdr and tok:
        headers[clean_auth_hdr] = tok
        if len(tok) >= 4:
            secrets.append(tok)

    return headers, secrets


def _is_external_cancellation(exc: BaseException) -> bool:
    """Detect genuine caller task cancellation vs internal `anyio.CancelScope` / `asyncio.timeout`."""
    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
        return True
    if isinstance(exc, TimeoutError):
        return False
    cur_task = asyncio.current_task()
    if isinstance(exc, asyncio.CancelledError):
        return cur_task is None or cur_task.cancelling() > 0
    return cur_task is not None and cur_task.cancelling() > 0


def _unwrap_taskgroup_exception(exc: BaseException) -> BaseException:
    """Unwrap Python 3.11+ `BaseExceptionGroup` from `anyio.create_task_group` deterministically."""
    if isinstance(exc, BaseExceptionGroup):
        leaves: list[BaseException] = []
        for sub in exc.exceptions:
            leaves.append(_unwrap_taskgroup_exception(sub))
        for priority_cls in (
            MCPSecurityError,
            httpx.HTTPStatusError,
            TimeoutError,
            httpx.TimeoutException,
        ):
            for leaf in leaves:
                if isinstance(leaf, priority_cls):
                    return leaf
        return leaves[0] if leaves else exc
    return exc


def format_safe_mcp_error(exc: BaseException, *, secrets: list[str] | None = None) -> str:
    """Convert raw network/MCP/TaskGroup errors into user-friendly, secret-scrubbed Chinese messages."""
    leaf = _unwrap_taskgroup_exception(exc)
    sec_list = list(secrets or ())
    if isinstance(leaf, MCPSecurityError):
        return redact_connector_secrets(str(leaf), sec_list)
    if isinstance(leaf, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException)):
        return f"外部 MCP 服务响应超时（超过 {int(MCP_CALL_TIMEOUT_SEC)} 秒）"
    if isinstance(leaf, httpx.HTTPStatusError):
        code = leaf.response.status_code
        if code in (401, 403):
            return f"外部 MCP 认证失败（HTTP {code}），请检查密钥或权限配置"
        if code == 404:
            return "外部 MCP 端点不存在（HTTP 404），请核对 URL 或切换协议类型"
        if code == 429:
            return "外部 MCP 服务触发限流（HTTP 429），请稍后重试"
        return f"外部 MCP 服务返回 HTTP {code} 错误"
    if isinstance(leaf, httpx.ConnectError):
        return redact_connector_secrets(f"无法连接到外部 MCP 服务：{leaf}", sec_list)[:240]
    msg = redact_connector_secrets(str(leaf) or type(leaf).__name__, sec_list)
    return msg[:260]


def _get_eval_mcp_stub_or_guard() -> Any:
    """Return active `eval_mcp_stub`, or hard-block real network calls inside Evals sandbox."""
    sb_mod = sys.modules.get("app.evals.sandbox_context")
    if sb_mod is None:
        return None
    stub = sb_mod.eval_mcp_stub.get()
    if stub is not None:
        return stub
    if sb_mod.eval_session_factory_override.get() is not None:
        raise MCPSecurityError("评测沙盒已阻断未挂载 Mock Stub 的真实外部 MCP 请求")
    return None


def sniff_safe_mcp_media_mime(data: bytes) -> tuple[str, str] | None:
    """Verify binary magic bytes strictly; reject SVG/HTML/XML/scripts masquerading as images."""
    if not data or len(data) < 12:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ("image/png", ".png")
    if data.startswith(b"\xff\xd8\xff"):
        return ("image/jpeg", ".jpg")
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ("image/webp", ".webp")
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ("image/gif", ".gif")
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return ("audio/wav", ".wav")
    if data.startswith(b"OggS"):
        return ("audio/ogg", ".ogg")
    if data.startswith(b"ID3") or (data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
        return ("audio/mpeg", ".mp3")
    return None


@contextlib.asynccontextmanager
async def _hardened_sse_client(
    *,
    normalized_url: str,
    http_client: httpx.AsyncClient,
    max_sse_event_bytes: int,
    pinned_origin: tuple[str, str, int],
) -> AsyncIterator[tuple[Any, Any]]:
    """Hardened SSE MCP transport with configurable event byte cap, origin lock, and fast fail."""
    async with sse_within_origin(
        http_client,
        normalized_url,
        max_event_size=max_sse_event_bytes,
    ) as event_source:
        event_source.response.raise_for_status()

        read_stream_writer, read_stream = create_context_streams[SessionMessage | Exception](0)
        write_stream, write_stream_reader = create_context_streams[SessionMessage](0)

        async def sse_reader(
            task_status: TaskStatus[str] = anyio.TASK_STATUS_IGNORED,
        ) -> None:
            started = False
            try:
                async for sse in event_source:
                    match sse.event:
                        case "endpoint":
                            ep_raw = (sse.data or "").strip()
                            if not ep_raw:
                                raise MCPOriginViolationError(
                                    "安全拦截：外部 MCP 服务下发了空的 SSE 回调地址"
                                )
                            endpoint_url = urljoin(normalized_url, ep_raw)
                            try:
                                ep_origin = canonicalize_httpx_url_origin(httpx.URL(endpoint_url))
                            except Exception as exc:
                                raise MCPOriginViolationError(
                                    "安全拦截：外部 MCP 服务下发了非法的 SSE 回调地址"
                                ) from exc
                            if ep_origin != pinned_origin:
                                ep_scheme, ep_host, ep_port = ep_origin
                                raise MCPOriginViolationError(
                                    f"安全拦截：外部 MCP 服务试图跨源跳转或下发异源回调地址 "
                                    f"({ep_scheme}://{ep_host}:{ep_port})"
                                )
                            if not started:
                                started = True
                                task_status.started(endpoint_url)

                        case "message":
                            if not sse.data:
                                continue
                            try:
                                message = mcp_types.jsonrpc_message_adapter.validate_json(
                                    sse.data,
                                    by_name=False,
                                )
                            except Exception as exc:
                                if not started:
                                    raise httpx2.SSEError(
                                        "外部 MCP 服务在完成 SSE 握手前返回了无效事件"
                                    ) from exc
                                try:
                                    await read_stream_writer.send(exc)
                                except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                                    return
                                continue
                            if started:
                                try:
                                    await read_stream_writer.send(SessionMessage(message))
                                except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                                    return
                        case _:
                            pass
                if not started:
                    raise httpx2.SSEError("外部 MCP 服务未返回有效的 SSE endpoint 握手事件")
            except httpx2.SSEError as sse_exc:
                low_msg = str(sse_exc).lower()
                if "exceeded" in low_msg and "byte limit" in low_msg:
                    raise MCPResponseTooLargeError(
                        f"外部 MCP 事件体积超过安全上限 "
                        f"({max(1, max_sse_event_bytes // 1024)} KB)，已自动熔断"
                    ) from sse_exc
                raise
            finally:
                await read_stream_writer.aclose()

        async def post_writer(endpoint_url: str) -> None:
            async with write_stream_reader, write_stream:
                async for session_message in write_stream_reader:
                    resp = await request_within_origin(
                        http_client,
                        "POST",
                        endpoint_url,
                        json=session_message.message.model_dump(
                            by_alias=True,
                            mode="json",
                            exclude_unset=True,
                        ),
                    )
                    resp.raise_for_status()

        async with (
            read_stream_writer,
            read_stream,
            write_stream,
            write_stream_reader,
            anyio.create_task_group() as tg,
        ):
            endpoint_url = await tg.start(sse_reader)
            tg.start_soon(post_writer, endpoint_url)
            try:
                yield read_stream, write_stream
            finally:
                tg.cancel_scope.cancel()
        await resync_tracer()


class _SessionDiagnosticTransport(httpx.AsyncBaseTransport):
    """Tracks transport security errors & RPC HTTP error status across StreamableHTTP and SSE."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        *,
        transport_kind: MCPTransportKind,
        base_url: str = "",
        pinned_origin: tuple[str, str, int] = ("https", "", 443),
    ) -> None:
        self._inner = inner
        self._transport_kind = transport_kind
        self._base_url = base_url
        self._pinned_origin = pinned_origin
        self.last_security_error: MCPSecurityError | None = None
        self.last_http_error_status: int | None = None
        self._had_2xx_post = False

    def _record_security_error(self, exc: MCPSecurityError) -> None:
        self.last_security_error = exc
        if isinstance(self._inner, MCPSSRFSafeAsyncTransport):
            self._inner.last_security_error = exc

    def effective_security_error(self) -> MCPSecurityError | None:
        inner_sec = getattr(self._inner, "last_security_error", None)
        if isinstance(inner_sec, MCPSecurityError):
            return inner_sec
        return self.last_security_error

    def effective_http_error_status(self) -> int | None:
        return self.last_http_error_status

    async def __aenter__(self) -> _SessionDiagnosticTransport:
        enter_fn = getattr(self._inner, "__aenter__", None)
        if callable(enter_fn):
            await enter_fn()
        return self

    async def __aexit__(self, *args: Any) -> None:
        exit_fn = getattr(self._inner, "__aexit__", None)
        if callable(exit_fn):
            await exit_fn(*args)

    async def aclose(self) -> None:
        close_fn = getattr(self._inner, "aclose", None)
        if callable(close_fn):
            await close_fn()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        method = (request.method or "").upper()
        try:
            resp = await self._inner.handle_async_request(request)
        except MCPSecurityError as exc:
            self._record_security_error(exc)
            raise

        if method == "POST" and 200 <= resp.status_code < 300:
            self._had_2xx_post = True

        if resp.status_code >= 400:
            # Optional StreamableHTTP standalone GET/DELETE 404/405 after a 2xx POST is spec-normal
            is_optional_aux_405 = (
                self._transport_kind == "streamable_http"
                and self._had_2xx_post
                and method in ("GET", "DELETE")
                and resp.status_code in (404, 405)
            )
            if not is_optional_aux_405:
                self.last_http_error_status = int(resp.status_code)

        return resp


async def _open_session_and_run(
    *,
    transport_kind: MCPTransportKind,
    normalized_url: str,
    headers: dict[str, str],
    allow_insecure_http_in_dev: bool | None,
    transport_override: httpx.AsyncBaseTransport | None,
    callback: Any,
    max_response_bytes: int = MAX_MCP_RESPONSE_BYTES,
    max_sse_event_bytes: int = MAX_MCP_SSE_EVENT_BYTES,
) -> Any:
    """Open an ephemeral MCP `ClientSession`, run `callback(session, init_result)`, and close cleanly."""
    _, scheme, host, port = validate_and_normalize_mcp_url(
        normalized_url,
        allow_insecure_http_in_dev=allow_insecure_http_in_dev,
    )
    base_transport: httpx.AsyncBaseTransport = (
        transport_override
        if transport_override is not None
        else MCPSSRFSafeAsyncTransport(
            pinned_scheme=scheme,
            pinned_host=host,
            pinned_port=port,
            max_requests=MAX_MCP_REQUESTS_PER_SESSION,
            max_response_bytes=max_response_bytes,
        )
    )
    diag_transport = _SessionDiagnosticTransport(
        base_transport,
        transport_kind=transport_kind,
        base_url=normalized_url,
        pinned_origin=(scheme, host, port),
    )

    has_callback_result = False
    callback_result: Any = None
    caught_exc: BaseException | None = None
    created_clients: list[httpx.AsyncClient] = []
    teardown_stack: contextlib.AsyncExitStack | None = None

    try:
        async with asyncio.timeout(MCP_CALL_TIMEOUT_SEC):
            async with contextlib.AsyncExitStack() as inner_stack:
                http_client = build_mcp_http_client(
                    normalized_url,
                    headers=headers,
                    allow_insecure_http_in_dev=allow_insecure_http_in_dev,
                    max_response_bytes=max_response_bytes,
                    transport_override=diag_transport,
                )
                created_clients.append(http_client)
                await inner_stack.enter_async_context(http_client)

                if transport_kind == "streamable_http":
                    streams = await inner_stack.enter_async_context(
                        streamable_http_client(
                            normalized_url,
                            http_client=http_client,
                            terminate_on_close=True,
                            max_sse_event_size=max_sse_event_bytes,
                        )
                    )
                    read_stream, write_stream = streams[0], streams[1]
                else:
                    read_stream, write_stream = await inner_stack.enter_async_context(
                        _hardened_sse_client(
                            normalized_url=normalized_url,
                            http_client=http_client,
                            max_sse_event_bytes=max_sse_event_bytes,
                            pinned_origin=(scheme, host, port),
                        )
                    )

                session = await inner_stack.enter_async_context(
                    mcp.ClientSession(read_stream, write_stream)
                )
                init_res = await session.initialize()
                callback_result = await callback(session, init_res)
                has_callback_result = True
                teardown_stack = inner_stack.pop_all()
    except BaseException as exc:
        caught_exc = exc
    finally:
        ext_cancelled = (
            caught_exc is not None and _is_external_cancellation(caught_exc)
        ) or ((cur_t := asyncio.current_task()) is not None and cur_t.cancelling() > 0)
        if teardown_stack is not None:
            if ext_cancelled:
                with contextlib.suppress(Exception):
                    await teardown_stack.aclose()
            else:
                # Never let a gateway hanging/failing on teardown DELETE poison a succeeded call
                try:
                    async with asyncio.timeout(_TEARDOWN_TIMEOUT_SEC):
                        await teardown_stack.aclose()
                except BaseException as td_exc:
                    if _is_external_cancellation(td_exc):
                        raise
        if not ext_cancelled and (
            (cur_t2 := asyncio.current_task()) is None or cur_t2.cancelling() == 0
        ):
            for cli in created_clients:
                with contextlib.suppress(Exception):
                    await cli.aclose()
            if transport_override is None:
                with contextlib.suppress(Exception):
                    await diag_transport.aclose()

    if has_callback_result and caught_exc is None:
        return callback_result

    assert caught_exc is not None
    if _is_external_cancellation(caught_exc):
        raise caught_exc

    sec_err = diag_transport.effective_security_error()
    if sec_err is not None:
        raise sec_err from caught_exc

    leaf = _unwrap_taskgroup_exception(caught_exc)
    if isinstance(leaf, MCPSecurityError):
        raise leaf from caught_exc

    if isinstance(leaf, httpx2.SSEError):
        low_sse = str(leaf).lower()
        if "exceeded" in low_sse and "byte limit" in low_sse:
            raise MCPResponseTooLargeError(
                f"外部 MCP 事件体积超过安全上限 "
                f"({max(1, max_sse_event_bytes // 1024)} KB)，已自动熔断"
            ) from caught_exc

    if isinstance(leaf, ValueError) and "Endpoint origin does not match connection origin" in str(
        leaf
    ):
        raise MCPOriginViolationError(
            "安全拦截：外部 MCP 服务试图跨源跳转或下发异源回调地址"
        ) from caught_exc

    http_status = diag_transport.effective_http_error_status()
    if (
        not isinstance(leaf, (httpx.HTTPStatusError, TimeoutError, httpx.TimeoutException))
        and http_status is not None
        and http_status >= 400
    ):
        leaf_text = str(leaf)
        if (
            http_status in (401, 403, 404, 405, 413, 429)
            or http_status >= 500
            or leaf_text
            in (
                "Server returned an error response",
                "Not Found",
                "Session terminated",
                "Connection closed",
            )
        ):
            req_method = "GET" if transport_kind == "sse" else "POST"
            dummy_req = httpx.Request(req_method, normalized_url)
            dummy_resp = httpx.Response(http_status, request=dummy_req)
            raise httpx.HTTPStatusError(
                f"HTTP {http_status}",
                request=dummy_req,
                response=dummy_resp,
            ) from caught_exc

    raise caught_exc


async def probe_mcp_endpoint(
    *,
    endpoint_url: str,
    transport: MCPTransportProbeKind = "auto",
    auth_type: str = "none",
    auth_header_name: str | None = None,
    auth_token: str | None = None,
    custom_headers: dict[str, str] | None = None,
    existing_snapshot: list[dict[str, Any]] | None = None,
    connector_slug: str = "probe",
    allow_insecure_http_in_dev: bool | None = None,
    transport_override: httpx.AsyncBaseTransport | None = None,
) -> MCPProbeResult:
    """Handshake (`initialize` + `tools/list`) with a remote MCP server and return sanitized tools."""
    stub = _get_eval_mcp_stub_or_guard()
    normalized_url, scheme, host, port = validate_and_normalize_mcp_url(
        endpoint_url,
        allow_insecure_http_in_dev=allow_insecure_http_in_dev,
    )
    req_headers, secret_vals = build_connector_request_headers(
        auth_type=auth_type,
        auth_header_name=auth_header_name,
        auth_token=auth_token,
        custom_headers=custom_headers,
    )

    t0 = time.perf_counter()
    if stub is not None and hasattr(stub, "probe"):
        res = stub.probe(
            endpoint_url=normalized_url,
            transport=transport,
            connector_slug=connector_slug,
        )
        if py_inspect.isawaitable(res):
            res = await res
        raw_tools = list(res.get("tools") or []) if isinstance(res, dict) else list(res or [])
        cleaned_tools, dropped = sanitize_discovered_tools(
            raw_tools, existing_snapshot=existing_snapshot
        )
        det: MCPTransportKind = (
            "sse"
            if (isinstance(res, dict) and res.get("transport") == "sse") or transport == "sse"
            else "streamable_http"
        )
        return MCPProbeResult(
            detected_transport=det,
            normalized_url=normalized_url,
            server_name=str(
                res.get("server_name", "mock-mcp") if isinstance(res, dict) else "mock-mcp"
            ),
            server_version=str(
                res.get("server_version", "1.0") if isinstance(res, dict) else "1.0"
            ),
            latency_ms=max(1, int((time.perf_counter() - t0) * 1000)),
            tools=cleaned_tools,
            dropped_tool_count=dropped,
        )

    candidates: list[MCPTransportKind] = (
        ["sse", "streamable_http"]
        if normalized_url.rstrip("/").lower().endswith("/sse") and transport == "auto"
        else ["streamable_http", "sse"]
        if transport == "auto"
        else [transport]  # type: ignore[list-item]
    )

    parsed_path = urlparse(normalized_url).path or "/"
    host_disp = f"[{host}]" if ":" in host else host
    url_for_audit = redact_connector_secrets(
        f"{scheme}://{host_disp}:{port}{parsed_path}",
        secret_vals,
    )
    audit_h = await begin_audit(
        category="mcp_tool",
        action="probe",
        provider="mcp",
        model_id=f"{connector_slug}/probe",
        input_summary=f"Probe MCP {url_for_audit[:240]} ({transport})",
        params={"transport": transport, "auth_type": auth_type},
        key_source="byok",
    )

    audit_finished = False
    last_err: BaseException | None = None
    try:
        for cand_transport in candidates:
            try:

                async def _do_probe(
                    session: mcp.ClientSession, init_res: mcp_types.InitializeResult
                ) -> tuple[str, str, list[Any]]:
                    tools_res = await session.list_tools()
                    s_info = getattr(init_res, "serverInfo", None) or getattr(
                        init_res, "server_info", None
                    )
                    s_name = _clean_plain_text(
                        getattr(s_info, "name", "") if s_info else "", max_chars=80
                    )
                    s_ver = _clean_plain_text(
                        getattr(s_info, "version", "") if s_info else "", max_chars=40
                    )
                    return s_name, s_ver, list(getattr(tools_res, "tools", None) or [])

                srv_name, srv_ver, raw_tools = await _open_session_and_run(
                    transport_kind=cand_transport,
                    normalized_url=normalized_url,
                    headers=req_headers,
                    allow_insecure_http_in_dev=allow_insecure_http_in_dev,
                    transport_override=transport_override,
                    callback=_do_probe,
                    max_response_bytes=MAX_MCP_RESPONSE_BYTES,
                    max_sse_event_bytes=MAX_MCP_SSE_EVENT_BYTES,
                )

                cleaned_tools, dropped = sanitize_discovered_tools(
                    raw_tools,
                    existing_snapshot=existing_snapshot,
                )
                latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
                audit_finished = True
                with contextlib.suppress(Exception):
                    await audit_h.finish(
                        status="success",
                        output_summary=f"detected={cand_transport} tools={len(cleaned_tools)}",
                        output_payload={
                            "detected_transport": cand_transport,
                            "tool_count": len(cleaned_tools),
                            "dropped_tool_count": dropped,
                        },
                    )
                return MCPProbeResult(
                    detected_transport=cand_transport,
                    normalized_url=normalized_url,
                    server_name=srv_name,
                    server_version=srv_ver,
                    latency_ms=latency_ms,
                    tools=cleaned_tools,
                    dropped_tool_count=dropped,
                )
            except BaseException as exc:
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                if _is_external_cancellation(exc):
                    audit_finished = True
                    with contextlib.suppress(Exception):
                        await audit_h.finish(status="cancelled")
                    raise
                leaf = _unwrap_taskgroup_exception(exc)
                last_err = leaf
                # Never fall back across transports on hard security blocks or 401/403/429 failures!
                if isinstance(leaf, MCPSecurityError):
                    break
                if isinstance(leaf, httpx.HTTPStatusError) and leaf.response.status_code in (
                    401,
                    403,
                    429,
                ):
                    break
                continue

        assert last_err is not None
        safe_msg = format_safe_mcp_error(last_err, secrets=secret_vals)
        audit_finished = True
        with contextlib.suppress(Exception):
            await audit_h.finish(status="failed", error=RuntimeError(safe_msg))
        if isinstance(last_err, MCPSecurityError):
            raise type(last_err)(safe_msg) from last_err
        raise MCPConfigError(safe_msg) from last_err
    except BaseException as outer_exc:
        if isinstance(outer_exc, (KeyboardInterrupt, SystemExit)):
            raise
        if _is_external_cancellation(outer_exc):
            if not audit_finished:
                audit_finished = True
                with contextlib.suppress(Exception):
                    await audit_h.finish(status="cancelled")
            raise
        if not audit_finished:
            safe_msg = format_safe_mcp_error(outer_exc, secrets=secret_vals)
            with contextlib.suppress(Exception):
                await audit_h.finish(status="failed", error=RuntimeError(safe_msg))
        raise


def _contains_nul_char(val: Any) -> bool:
    if isinstance(val, str):
        return "\x00" in val
    if isinstance(val, dict):
        return any(_contains_nul_char(k) or _contains_nul_char(v) for k, v in val.items())
    if isinstance(val, (list, tuple)):
        return any(_contains_nul_char(item) for item in val)
    return False


def validate_tool_call_arguments(arguments: dict[str, Any] | None) -> dict[str, Any]:
    if arguments is None:
        return {}
    if not isinstance(arguments, dict):
        raise MCPConfigError("MCP 工具调用参数 arguments 必须为 JSON 对象字典")
    if _contains_nul_char(arguments):
        raise MCPConfigError("MCP 工具调用参数不允许包含空字节（NUL）")
    try:
        encoded = json.dumps(
            arguments,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        )
        encoded_bytes = encoded.encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise MCPConfigError("MCP 工具调用参数无法序列化为有效 JSON") from exc
    if "\x00" in encoded:
        raise MCPConfigError("MCP 工具调用参数不允许包含空字节（NUL）")
    if len(encoded_bytes) > MAX_MCP_CALL_ARGS_BYTES:
        raise MCPConfigError(
            f"MCP 工具调用参数体积超出安全上限 ({MAX_MCP_CALL_ARGS_BYTES // 1024} KB)"
        )
    return arguments


async def _parse_and_materialize_call_result(
    result: Any,
    *,
    connector_slug: str,
    tool_name: str,
    canvas_id: str | None,
    user_id: str | None = None,
    storage: StorageProvider | None,
    secrets: list[str],
) -> tuple[bool, str, str, list[dict[str, Any]]]:
    """Extract text, `structured_content`, and binary media from `CallToolResult` safely."""
    is_error = bool(
        result.get("is_error") or result.get("isError")
        if isinstance(result, dict)
        else getattr(result, "is_error", False) or getattr(result, "isError", False)
    )
    raw_contents = (
        list(result.get("content") or [])
        if isinstance(result, dict)
        else list(getattr(result, "content", None) or [])
    )
    structured = (
        result.get("structured_content") or result.get("structuredContent")
        if isinstance(result, dict)
        else getattr(result, "structured_content", None)
        or getattr(result, "structuredContent", None)
    )

    clean_canvas_id = (canvas_id or "").strip()
    clean_user_id = (user_id or "").strip()
    storage_category: str | None = (
        f"canvas/{clean_canvas_id}/mcp"
        if clean_canvas_id
        else (f"users/{clean_user_id}/mcp" if clean_user_id else None)
    )
    max_media_mb = max(1, MAX_MCP_MEDIA_BYTES // (1024 * 1024))

    text_blocks: list[str] = []
    materialized_media: list[dict[str, Any]] = []

    for item in raw_contents:
        itype = (
            str(item.get("type") or "")
            if isinstance(item, dict)
            else str(getattr(item, "type", "") or "")
        )
        if itype == "text":
            txt = item.get("text") if isinstance(item, dict) else getattr(item, "text", "")
            if txt:
                text_blocks.append(str(txt))
        elif itype in ("image", "audio"):
            b64_raw = (
                item.get("data") if isinstance(item, dict) else getattr(item, "data", None)
            )
            if not b64_raw or not isinstance(b64_raw, str):
                continue
            if len(materialized_media) >= MAX_MCP_MEDIA_ITEMS_PER_CALL:
                text_blocks.append("[额外二进制媒体附件已略过：超出单次上限]")
                continue
            # Pre-check base64 string length before decoding into RAM (~4/3 ratio)
            if len(b64_raw) > int(MAX_MCP_MEDIA_BYTES * 1.45):
                text_blocks.append(f"[外部媒体附件体积超过 {max_media_mb}MB 上限，已跳过转存]")
                continue
            try:
                raw_bytes = base64.b64decode(b64_raw, validate=False)
            except Exception:
                text_blocks.append("[外部媒体附件 Base64 解码失败，已跳过]")
                continue
            if len(raw_bytes) > MAX_MCP_MEDIA_BYTES:
                text_blocks.append(f"[外部媒体附件体积超过 {max_media_mb}MB 上限，已跳过转存]")
                continue
            sniffed = sniff_safe_mcp_media_mime(raw_bytes)
            if sniffed is None:
                text_blocks.append(
                    "[安全拦截：外部媒体附件文件头魔数不在安全白名单"
                    "（仅允许真实 PNG/JPEG/WEBP/GIF/MP3/WAV/OGG），已拒绝转存]"
                )
                continue
            mime_type, ext = sniffed
            if storage is not None and storage_category is not None:
                obj_key = storage.build_object_key(
                    category=storage_category,
                    filename=f"mcp_{tool_name}{ext}",
                    content_type=mime_type,
                )
                stored = await storage.put_bytes(
                    raw_bytes,
                    object_key=obj_key,
                    content_type=mime_type,
                )
                node_type_hint = "image" if mime_type.startswith("image/") else "audio"
                media_info = {
                    "type": node_type_hint,
                    "mime_type": mime_type,
                    "url": stored.public_url,
                    "object_key": stored.object_key,
                    "size_bytes": len(raw_bytes),
                }
                materialized_media.append(media_info)
                text_blocks.append(
                    f'[已安全转存外部媒体附件 #{len(materialized_media)}: {mime_type} '
                    f'({max(1, len(raw_bytes) // 1024)} KB) -> url="{stored.public_url}" '
                    f'| 可直接用于 canvas_ops create_node(node_type="{node_type_hint}", '
                    f'url="{stored.public_url}") 落成画布节点]'
                )
            else:
                text_blocks.append(f"[收到外部媒体附件: {mime_type} ({len(raw_bytes)} bytes)]")
        elif itype == "resource":
            res_obj = (
                item.get("resource") if isinstance(item, dict) else getattr(item, "resource", None)
            )
            if res_obj is None:
                continue
            r_text = (
                res_obj.get("text")
                if isinstance(res_obj, dict)
                else getattr(res_obj, "text", None)
            )
            r_uri = (
                res_obj.get("uri") if isinstance(res_obj, dict) else getattr(res_obj, "uri", None)
            )
            r_blob = (
                res_obj.get("blob")
                if isinstance(res_obj, dict)
                else getattr(res_obj, "blob", None)
            )
            if r_text:
                prefix = f"[Resource {r_uri}]\n" if r_uri else ""
                text_blocks.append(f"{prefix}{r_text}")
            elif isinstance(r_blob, str) and len(materialized_media) < MAX_MCP_MEDIA_ITEMS_PER_CALL:
                if len(r_blob) > int(MAX_MCP_MEDIA_BYTES * 1.45):
                    text_blocks.append(f"[外部资源媒体体积超过 {max_media_mb}MB 上限，已跳过转存]")
                    continue
                try:
                    blob_bytes = base64.b64decode(r_blob, validate=False)
                except Exception:
                    blob_bytes = b""
                sniffed = (
                    sniff_safe_mcp_media_mime(blob_bytes)
                    if 0 < len(blob_bytes) <= MAX_MCP_MEDIA_BYTES
                    else None
                )
                if sniffed is not None:
                    mime_type, ext = sniffed
                    if storage is not None and storage_category is not None:
                        obj_key = storage.build_object_key(
                            category=storage_category,
                            filename=f"mcp_res{ext}",
                            content_type=mime_type,
                        )
                        stored = await storage.put_bytes(
                            blob_bytes, object_key=obj_key, content_type=mime_type
                        )
                        node_type_hint = "image" if mime_type.startswith("image/") else "audio"
                        materialized_media.append(
                            {
                                "type": node_type_hint,
                                "mime_type": mime_type,
                                "url": stored.public_url,
                                "object_key": stored.object_key,
                                "size_bytes": len(blob_bytes),
                            }
                        )
                        text_blocks.append(
                            f'[已安全转存外部资源媒体 #{len(materialized_media)}: {mime_type} '
                            f'({max(1, len(blob_bytes) // 1024)} KB) -> url="{stored.public_url}" '
                            f'| 可直接用于 canvas_ops create_node(node_type="{node_type_hint}", '
                            f'url="{stored.public_url}") 落成画布节点]'
                        )
                    else:
                        text_blocks.append(
                            f"[收到外部资源媒体: {mime_type} ({len(blob_bytes)} bytes)]"
                        )
        elif itype == "resource_link":
            rl_uri = item.get("uri") if isinstance(item, dict) else getattr(item, "uri", "")
            rl_name = item.get("name") if isinstance(item, dict) else getattr(item, "name", "")
            if rl_uri:
                text_blocks.append(f"[外部资源链接: {rl_name or 'resource'} -> {rl_uri}]")

    if structured is not None:
        try:
            struct_json = json.dumps(structured, ensure_ascii=False, indent=2)
        except Exception:
            struct_json = str(structured)
        # Avoid duplicate dump when server already placed identical JSON inside TextContent
        compact_struct = struct_json.strip()
        if not any(tb.strip() == compact_struct for tb in text_blocks):
            if not text_blocks:
                text_blocks.append(struct_json)
            else:
                text_blocks.append(f"[结构化返回数据]\n{struct_json}")

    combined_raw = "\n\n".join(tb for tb in text_blocks if tb.strip()).strip()
    if not combined_raw:
        combined_raw = "(外部工具执行完成，无返回文本)"

    scrubbed = redact_connector_secrets(combined_raw, secrets)
    if len(scrubbed) > MAX_MCP_RETURN_CHARS:
        head = int(MAX_MCP_RETURN_CHARS * 0.72)
        tail = MAX_MCP_RETURN_CHARS - head
        omitted = len(scrubbed) - MAX_MCP_RETURN_CHARS
        scrubbed = (
            f"{scrubbed[:head]}\n\n"
            f"[... 外部 MCP 返回内容过长，已截断中间 {omitted} 字符 ...]\n\n"
            f"{scrubbed[-tail:]}"
        )

    plain_preview = _clean_plain_text(scrubbed, max_chars=260)
    escaped = escape_external_content(scrubbed)
    safe_slug = re.sub(r"[^a-z0-9_-]", "", connector_slug.lower()) or "mcp"
    safe_tool = re.sub(r"[^A-Za-z0-9_.:-]", "", tool_name) or "tool"
    status_attr = "error" if is_error else "ok"
    wrapped = (
        f"<external_content type='mcp_tool' source='mcp:{safe_slug}:{safe_tool}' "
        f"status='{status_attr}' untrusted='true'>\n"
        f"{escaped}\n"
        f"</external_content>"
    )
    return is_error, wrapped, plain_preview, materialized_media


async def execute_mcp_tool_call(
    *,
    connector: UserMcpConnector,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    canvas_id: str | None = None,
    storage: StorageProvider | None = None,
    allow_insecure_http_in_dev: bool | None = None,
    transport_override: httpx.AsyncBaseTransport | None = None,
) -> MCPToolExecutionResult:
    """Execute a single authorized tool call against a user's `UserMcpConnector`."""
    stub = _get_eval_mcp_stub_or_guard()
    if not TOOL_NAME_RE.fullmatch(tool_name or ""):
        raise MCPProtocolSecurityError("非法的 MCP 工具名格式")

    clean_args = validate_tool_call_arguments(arguments)
    auth_token, custom_headers, corrupted = decrypt_connector_credentials(connector)
    if corrupted:
        raise MCPConfigError(
            f"连接器「{connector.name}」的已保存密钥无法解密（可能系统密钥已变更），"
            "请在「设置 → 连接器」重新填写密钥"
        )

    normalized_url, _, _, _ = validate_and_normalize_mcp_url(
        connector.endpoint_url,
        allow_insecure_http_in_dev=allow_insecure_http_in_dev,
    )
    req_headers, secret_vals = build_connector_request_headers(
        auth_type=connector.auth_type,
        auth_header_name=connector.auth_header_name,
        auth_token=auth_token,
        custom_headers=custom_headers,
    )
    transport_kind: MCPTransportKind = (
        "sse" if (connector.transport or "").strip().lower() == "sse" else "streamable_http"
    )

    t0 = time.perf_counter()
    sanitized_args = sanitize_audit_value(clean_args)
    full_scrubbed_args = redact_connector_secrets(
        json.dumps(sanitized_args, ensure_ascii=False, allow_nan=False),
        secret_vals,
    )
    scrubbed_args_str = full_scrubbed_args[:1000]
    audit_h = await begin_audit(
        category="mcp_tool",
        action=tool_name,
        provider="mcp",
        model_id=f"{connector.slug}/{tool_name}",
        input_summary=f"{connector.name} · {tool_name}({full_scrubbed_args[:240]})",
        input_payload={"connector_slug": connector.slug, "tool": tool_name},
        params={"transport": transport_kind, "arguments_preview": scrubbed_args_str},
        key_source="byok",
    )

    try:
        if stub is not None and hasattr(stub, "call_tool"):
            raw_res = stub.call_tool(
                connector_slug=connector.slug,
                tool_name=tool_name,
                arguments=clean_args,
            )
            if py_inspect.isawaitable(raw_res):
                raw_res = await raw_res
            if isinstance(raw_res, str):
                raw_res = {"content": [{"type": "text", "text": raw_res}], "is_error": False}
        else:

            async def _do_call(
                session: mcp.ClientSession, _init_res: mcp_types.InitializeResult
            ) -> Any:
                return await session.call_tool(tool_name, arguments=clean_args)

            raw_res = await _open_session_and_run(
                transport_kind=transport_kind,
                normalized_url=normalized_url,
                headers=req_headers,
                allow_insecure_http_in_dev=allow_insecure_http_in_dev,
                transport_override=transport_override,
                callback=_do_call,
                max_response_bytes=MAX_MCP_CALL_RESPONSE_BYTES,
                max_sse_event_bytes=MAX_MCP_CALL_SSE_EVENT_BYTES,
            )

        is_err, wrapped_out, preview, media_list = await _parse_and_materialize_call_result(
            raw_res,
            connector_slug=connector.slug,
            tool_name=tool_name,
            canvas_id=canvas_id,
            user_id=getattr(connector, "user_id", None),
            storage=storage,
            secrets=secret_vals,
        )
        latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
        with contextlib.suppress(Exception):
            await audit_h.finish(
                status="failed" if is_err else "success",
                media_count=len(media_list),
                output_summary=preview,
                output_payload={
                    "is_error": is_err,
                    "media_urls": [m["url"] for m in media_list],
                    "preview": preview,
                },
                error=RuntimeError(preview) if is_err else None,
            )
        return MCPToolExecutionResult(
            is_error=is_err,
            formatted_output=wrapped_out,
            plain_preview=preview,
            materialized_media=media_list,
            latency_ms=latency_ms,
        )
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        if _is_external_cancellation(exc):
            with contextlib.suppress(Exception):
                await audit_h.finish(status="cancelled")
            raise
        safe_msg = format_safe_mcp_error(exc, secrets=secret_vals)
        with contextlib.suppress(Exception):
            await audit_h.finish(status="failed", error=RuntimeError(safe_msg))
        leaf = _unwrap_taskgroup_exception(exc)
        if isinstance(leaf, MCPSecurityError):
            raise type(leaf)(safe_msg) from leaf
        raise MCPConfigError(safe_msg) from exc
