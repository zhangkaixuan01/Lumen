"""Defense-in-depth network, URL, header, and payload security stack for Remote HTTP MCP.

Security guarantees:
- L1: Strict HTTPS enforcement in staging/production (`http://` allowed in dev/test only when
      `MCP_ALLOW_INSECURE_HTTP_IN_DEV=true`), zero `stdio` / `file://` / `ws://`, no embedded
      userinfo (`user:pass@host`), no URL fragments, punycode/IDNA + RFC 1123 normalization, and
      ASCII-clean user custom headers unable to override protocol/infrastructure headers.
- L2: Zero-TOCTOU anti-SSRF `MCPSSRFSafeNetworkBackend` resolving DNS at `connect_tcp`, unwrapping
      all IPv6 transition encodings (`ipv4_mapped`, `sixtofour`, `teredo`, `64:ff9b::/96` NAT64,
      ISATAP `::5efe:w.x.y.z`), hard-blocking `64:ff9b:1::/48`, `::/96`, `192.88.99.0/24`,
      `2001:20::/28`, `fec0::/10` site-local, cloud IMDS (`100.100.100.200`, `169.254.169.254`,
      `169.254.170.2`, `fd00:ec2::254`) and private/reserved ranges, pinning TCP socket connect
      directly to the verified IP, and locking every request on the transport to `(pinned_scheme,
      pinned_host, pinned_port)`.
- L6: Anti-zip-bomb (`Accept-Encoding: identity` + non-identity `Content-Encoding` rejection),
      streaming byte circuit breaker (`512 KB` probe / `8 MB` tool call), and max 16 HTTP requests
      per ephemeral MCP session.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import re
import socket
from collections.abc import AsyncIterator, Callable, Generator, Iterable
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpcore
import httpx

from app.core.config import get_settings

MAX_CONNECTORS_PER_USER = 10
MAX_ENABLED_CONNECTORS_PER_USER = 5
MAX_TOOLS_PER_CONNECTOR = 40
MAX_CUSTOM_HEADERS = 8
MAX_HEADER_VALUE_LEN = 4096
MAX_MCP_CALL_ARGS_BYTES = 32 * 1024
MAX_MCP_RESPONSE_BYTES = 512 * 1024
MAX_MCP_SSE_EVENT_BYTES = 256 * 1024
MAX_MCP_CALL_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_MCP_CALL_SSE_EVENT_BYTES = 8 * 1024 * 1024
MAX_MCP_REQUESTS_PER_SESSION = 16
MAX_MCP_MEDIA_ITEMS_PER_CALL = 4
MAX_MCP_MEDIA_BYTES = 5 * 1024 * 1024
MAX_MCP_RETURN_CHARS = 16_000
MAX_MCP_TOOL_CALLS_PER_RUN = 6
MCP_CONNECT_TIMEOUT_SEC = 5.0
MCP_CALL_TIMEOUT_SEC = 20.0

SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_|~-]{1,64}$")
_RFC1123_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_ZERO_WIDTH_CHARS_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")
_CLOSING_EXT_TAG_RE = re.compile(
    r"<\s*/?\s*(?:external_content|memory-guidance)\b[^>]*>?",
    re.IGNORECASE,
)

_CLOUD_IMDS_IPS: frozenset[str] = frozenset(
    {
        "169.254.169.254",  # AWS / GCP / Azure / Volcengine / OpenStack IMDS
        "169.254.170.2",  # AWS ECS Task Metadata
        "100.100.100.200",  # Alibaba Cloud ECS Metadata
        "fd00:ec2::254",  # AWS IPv6 IMDS
    }
)
_BLOCKED_HOST_LITERALS: frozenset[str] = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "0.0.0.0",
        "metadata.google.internal",
        "metadata",
        "instance-data",
    }
)
_BLOCKED_HOST_SUFFIXES: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
)
_NAT64_WELL_KNOWN_NET = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_NET = ipaddress.ip_network("64:ff9b:1::/48")
_IPV4_COMPAT_NET = ipaddress.ip_network("::/96")
_SIXTOFOUR_RELAY_NET = ipaddress.ip_network("192.88.99.0/24")
_ORCHID_V2_NET = ipaddress.ip_network("2001:20::/28")
_LOCAL_TUN_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")

# Headers users are NEVER allowed to configure in custom_headers (or auth_header_name except authorization)
_FORBIDDEN_USER_CUSTOM_HEADERS: frozenset[str] = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "keep-alive",
        "upgrade",
        "proxy-authorization",
        "proxy-authenticate",
        "te",
        "trailer",
        "cookie",
        "set-cookie",
        "forwarded",
        "x-forwarded-for",
        "x-real-ip",
        "x-forwarded-host",
        "x-forwarded-proto",
        "accept",
        "accept-encoding",
        "content-type",
        "mcp-session-id",
        "mcp-protocol-version",
        "last-event-id",
        "origin",
        "referer",
    }
)

_BEARER_REDACT_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE)
_BASIC_REDACT_RE = re.compile(r"(Basic\s+)[A-Za-z0-9+/=]{6,}", re.IGNORECASE)
_SK_REDACT_RE = re.compile(
    r"(?<![A-Za-z0-9_-])"
    r"(?:sk|mcp|pat|ntn|secret|ghp|gho|ghu|ghs|ghr|github_pat|fc|xox[baprs])"
    r"[-_][A-Za-z0-9_-]{10,}"
)
_URL_QUERY_SECRET_REDACT_RE = re.compile(
    r"([?&](?:api[_-]?key|access_token|auth_token|token|secret|key|auth|password|sig|signature)=)"
    r"[^&#\s\"'<>)\]]+",
    re.IGNORECASE,
)


class MCPSecurityError(ValueError):
    """Base error raised when an MCP configuration or runtime operation violates security boundaries."""


class MCPConfigError(MCPSecurityError):
    """Invalid connector URL, slug, auth config, or header specification."""


class MCPSSRFBlockedError(MCPSecurityError):
    """Blocked connection attempt to loopback, private, reserved, or cloud metadata network."""


class MCPOriginViolationError(MCPSecurityError):
    """Blocked cross-origin redirect or cross-origin SSE endpoint hijack."""


class MCPProtocolSecurityError(MCPSecurityError):
    """Blocked protocol-level abuse (unexpected compression bomb, redirect loop, invalid tool name)."""


class MCPResponseTooLargeError(MCPSecurityError):
    """Aborted streaming response exceeding the configured response byte cap."""


def escape_external_content(text: str) -> str:
    """Neutralize closing or nested `<external_content>` / `<memory-guidance>` tags in untrusted text."""
    return _CLOSING_EXT_TAG_RE.sub(
        lambda m: m.group(0).replace("<", "&lt;").replace(">", "&gt;"),
        str(text) if text else "",
    )


def mask_mcp_secret(raw: str | None) -> str:
    """Mask an MCP secret without leaking exact length or characters of short keys (`< 16` chars)."""
    if not raw:
        return ""
    if len(raw) < 16:
        return "••••••••"
    return f"{raw[:4]}••••••{raw[-4:]}"


def validate_connector_slug(raw_slug: str) -> str:
    slug = (raw_slug or "").strip().lower()
    if not SLUG_RE.fullmatch(slug):
        raise MCPConfigError(
            "连接器标识（slug）须以小写字母开头，仅含小写字母、数字、下划线或连字符，长度 2~32 位"
        )
    return slug


def _extract_embedded_ipv4_candidates(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> list[ipaddress.IPv4Address]:
    if isinstance(ip_obj, ipaddress.IPv4Address):
        return [ip_obj]

    out: list[ipaddress.IPv4Address] = []
    if ip_obj.ipv4_mapped is not None:
        out.append(ip_obj.ipv4_mapped)
    if ip_obj.sixtofour is not None:
        out.append(ip_obj.sixtofour)
    if ip_obj.teredo is not None:
        teredo_server, teredo_client = ip_obj.teredo
        out.append(teredo_server)
        out.append(teredo_client)
    if ip_obj in _NAT64_WELL_KNOWN_NET or ip_obj in _NAT64_LOCAL_NET:
        out.append(ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF))
    if ip_obj in _IPV4_COMPAT_NET and int(ip_obj) > 1:
        out.append(ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF))
    if ((int(ip_obj) >> 32) & 0xFDFFFFFF) == 0x00005EFE:
        out.append(ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF))
    return out


def _allow_dev_tun_fake_ip_for_domain(host: str) -> bool:
    """Allow RFC 2544 TUN fake-IP `198.18.0.0/15` ONLY for non-literal domain names in non-prod."""
    try:
        if get_settings().app_env in ("production", "staging"):
            return False
    except Exception:
        return False
    clean_host = (host or "").strip().strip("[]").rstrip(".")
    if not clean_host:
        return False
    try:
        ipaddress.ip_address(clean_host.split("%", 1)[0])
        return False
    except ValueError:
        return True


def _is_single_ip_strictly_public(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    if str(ip_obj) in _CLOUD_IMDS_IPS:
        return False
    if (
        ip_obj in _NAT64_LOCAL_NET
        or ip_obj in _IPV4_COMPAT_NET
        or ip_obj in _SIXTOFOUR_RELAY_NET
        or ip_obj in _ORCHID_V2_NET
    ):
        return False
    return bool(
        ip_obj.is_global
        and not (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or getattr(ip_obj, "is_site_local", False)
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        )
    )


def is_safe_mcp_ip(raw_ip: str, *, host: str = "") -> bool:
    """Verify `raw_ip` (and every IPv4 embedded inside IPv6 transition prefixes) is globally routable."""
    clean_ip = (raw_ip or "").strip().split("%", 1)[0]
    if not clean_ip:
        return False
    try:
        ip_obj = ipaddress.ip_address(clean_ip)
    except ValueError:
        return False

    if (
        str(ip_obj) in _CLOUD_IMDS_IPS
        or ip_obj in _NAT64_LOCAL_NET
        or ip_obj in _IPV4_COMPAT_NET
        or ip_obj in _SIXTOFOUR_RELAY_NET
        or ip_obj in _ORCHID_V2_NET
    ):
        return False

    embedded_v4s = _extract_embedded_ipv4_candidates(ip_obj)
    for v4 in embedded_v4s:
        if str(v4) in _CLOUD_IMDS_IPS:
            return False
        if v4 in _LOCAL_TUN_FAKE_IP_NET and _allow_dev_tun_fake_ip_for_domain(host):
            continue
        if not _is_single_ip_strictly_public(v4):
            return False

    if isinstance(ip_obj, ipaddress.IPv6Address):
        # Only skip outer IPv6 public check for standard IPv4-mapped (`::ffff:0:0/96`) and
        # well-known NAT64 (`64:ff9b::/96`); all other IPv6 addresses (6to4, Teredo, ISATAP, etc.)
        # must BOTH be strictly public themselves AND have strictly public embedded IPv4s.
        is_standard_v4_wrapper = (
            ip_obj.ipv4_mapped is not None or ip_obj in _NAT64_WELL_KNOWN_NET
        )
        if not (is_standard_v4_wrapper and embedded_v4s) and not _is_single_ip_strictly_public(
            ip_obj
        ):
            return False

    return True


def _looks_like_obfuscated_ip_host(host: str) -> bool:
    """Detect decimal integer (`2130706433`), hex (`0x7f000001`), or octal (`0177.0.0.1`) IP literals."""
    if not host:
        return True
    if host.isdigit() or host.lower().startswith("0x"):
        return True
    parts = host.split(".")
    if all(p.isdigit() or p.lower().startswith("0x") for p in parts if p != ""):
        if len(parts) != 4:
            return True
        for part in parts:
            if not part.isdigit() or (len(part) > 1 and part.startswith("0")):
                return True
    return False


def _validate_host_syntax_and_literal_ip(ascii_host: str) -> None:
    clean = ascii_host.strip().strip("[]").rstrip(".").lower()
    if not clean:
        raise MCPConfigError("连接器地址缺少有效主机名")
    if "%" in clean:
        raise MCPSSRFBlockedError("禁止使用携带网卡作用域（Zone ID）的 IPv6 地址")
    if clean in _BLOCKED_HOST_LITERALS or any(
        clean.endswith(sfx) for sfx in _BLOCKED_HOST_SUFFIXES
    ):
        raise MCPSSRFBlockedError(f"禁止连接本地或内网保留主机：{clean}")

    # Direct IPv4 / IPv6 literal check
    try:
        lit_ip = ipaddress.ip_address(clean)
    except ValueError:
        lit_ip = None

    if lit_ip is not None:
        if not is_safe_mcp_ip(str(lit_ip), host=clean):
            raise MCPSSRFBlockedError(f"禁止连接内网、回环、保留网段或云元数据 IP：{clean}")
        return

    if _looks_like_obfuscated_ip_host(clean):
        raise MCPSSRFBlockedError(f"禁止使用非标准编码（十六进制/八进制/整数）的 IP 地址：{clean}")

    if "." not in clean:
        raise MCPSSRFBlockedError(f"禁止连接无公网域名的单标签内网主机：{clean}")

    if len(clean) > 253 or not _RFC1123_HOST_RE.fullmatch(clean):
        raise MCPConfigError(f"连接器域名包含非法字符或不符合 RFC 1123 规范：{clean}")


def validate_and_normalize_mcp_url(
    raw_url: str,
    *,
    allow_insecure_http_in_dev: bool | None = None,
) -> tuple[str, str, str, int]:
    """Validate & canonicalize a remote MCP endpoint URL.

    Returns `(normalized_url, scheme, ascii_host_lower, effective_port)`.
    """
    val = (raw_url or "").strip()
    if not val:
        raise MCPConfigError("请输入远端 MCP 服务地址")
    if len(val) > 2048:
        raise MCPConfigError("连接器地址长度不能超过 2048 字符")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in val):
        raise MCPConfigError("连接器地址包含非法空白或控制字符")

    try:
        parsed = urlparse(val)
    except ValueError as exc:
        raise MCPConfigError("连接器地址格式无效") from exc

    scheme = (parsed.scheme or "").strip().lower()
    if scheme not in ("https", "http"):
        raise MCPConfigError("仅支持远端 HTTP/HTTPS MCP 协议，不支持本地 stdio 或其他协议")

    settings = get_settings()
    is_prod_like = settings.app_env in ("production", "staging")
    eff_allow_http = (
        bool(settings.mcp_allow_insecure_http_in_dev)
        if allow_insecure_http_in_dev is None
        else bool(allow_insecure_http_in_dev)
    )
    if scheme == "http" and (is_prod_like or not eff_allow_http):
        raise MCPConfigError("出于安全要求，远端 MCP 连接器必须使用加密的 https:// 地址")

    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        raise MCPConfigError("连接器地址不允许内嵌账号密码，请使用下方认证配置")

    if parsed.fragment or "#" in val:
        raise MCPConfigError("连接器地址不允许包含 # 锚点片段")

    raw_host = (parsed.hostname or "").strip().rstrip(".")
    if not raw_host:
        raise MCPConfigError("连接器地址缺少有效域名")
    if "%" in raw_host:
        raise MCPSSRFBlockedError("禁止使用携带网卡作用域（Zone ID）的 IPv6 地址")

    # Normalize internationalized domain names (IDNA) or validate IPv6 literal
    try:
        ip_lit = ipaddress.ip_address(raw_host)
        ascii_host = str(ip_lit).lower()
        is_ipv6_lit = isinstance(ip_lit, ipaddress.IPv6Address)
    except ValueError:
        is_ipv6_lit = False
        try:
            ascii_host = raw_host.encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            raise MCPConfigError("连接器域名包含无效字符") from exc

    try:
        explicit_port = parsed.port
    except ValueError as exc:
        raise MCPConfigError("连接器地址端口号无效") from exc

    if explicit_port is not None and (explicit_port < 1 or explicit_port > 65535):
        raise MCPConfigError("连接器地址端口号超出有效范围 (1~65535)")

    _validate_host_syntax_and_literal_ip(ascii_host)

    effective_port = explicit_port or (443 if scheme == "https" else 80)
    host_for_netloc = f"[{ascii_host}]" if is_ipv6_lit else ascii_host
    default_port = 443 if scheme == "https" else 80
    netloc = (
        f"{host_for_netloc}:{effective_port}"
        if explicit_port is not None and effective_port != default_port
        else host_for_netloc
    )
    norm_path = parsed.path or "/"
    normalized_url = urlunparse((scheme, netloc, norm_path, parsed.params, parsed.query, ""))
    return normalized_url, scheme, ascii_host, effective_port


def canonicalize_httpx_url_origin(url: httpx.URL) -> tuple[str, str, int]:
    """Canonicalize `(scheme, ascii_punycode_or_compressed_ip_host, port)` for origin matching."""
    scheme = (url.scheme or "").strip().lower()
    raw_host_bytes = getattr(url, "raw_host", None)
    host = ""
    if isinstance(raw_host_bytes, (bytes, bytearray)) and raw_host_bytes:
        host = (
            bytes(raw_host_bytes)
            .decode("ascii", errors="ignore")
            .strip()
            .strip("[]")
            .rstrip(".")
            .lower()
        )
    if not host:
        fallback = (url.host or "").strip().strip("[]").rstrip(".")
        if fallback:
            try:
                host = fallback.encode("idna").decode("ascii").lower()
            except UnicodeError:
                host = fallback.lower()
    if host:
        with contextlib.suppress(ValueError):
            host = str(ipaddress.ip_address(host)).lower()
    port = url.port or (443 if scheme == "https" else 80)
    return (scheme, host, int(port))


def clean_mcp_header_value(raw: str, *, max_len: int = MAX_HEADER_VALUE_LEN) -> str:
    """Strip zero-width copy-paste artifacts and enforce strict visible ASCII + HTAB header syntax."""
    cleaned = _ZERO_WIDTH_CHARS_RE.sub("", str(raw or "")).strip()
    if any(not (ch == "\t" or 0x20 <= ord(ch) <= 0x7E) for ch in cleaned):
        raise MCPConfigError("请求头或密钥包含非 ASCII 或非法控制字符")
    if len(cleaned) > max_len:
        raise MCPConfigError("请求头或密钥长度超出上限")
    return cleaned


def validate_user_custom_headers(
    custom_headers: dict[str, Any] | None,
    *,
    auth_type: str = "none",
    auth_header_name: str | None = None,
    auth_token: str | None = None,
) -> tuple[str | None, dict[str, str]]:
    """Validate `auth_type`, `auth_header_name`, `auth_token`, and user-supplied `custom_headers`.

    Returns `(normalized_auth_header_name, cleaned_custom_headers)`.
    """
    norm_auth = (auth_type or "none").strip().lower()
    if norm_auth not in ("none", "bearer", "api_key_header"):
        raise MCPConfigError(f"不支持的认证方式：{auth_type}")

    if auth_token is not None:
        clean_mcp_header_value(auth_token, max_len=MAX_HEADER_VALUE_LEN)

    clean_auth_hdr: str | None = None
    if norm_auth == "api_key_header":
        cand_hdr = (auth_header_name or "").strip()
        if not cand_hdr:
            raise MCPConfigError("自定义 Header 认证方式必须填写 Header 名称（如 X-API-Key）")
        if not HEADER_NAME_RE.fullmatch(cand_hdr):
            raise MCPConfigError(f"认证 Header 名称包含非法字符：{cand_hdr}")
        if cand_hdr.lower() in _FORBIDDEN_USER_CUSTOM_HEADERS:
            raise MCPConfigError(f"安全限制：不允许覆盖协议敏感请求头 {cand_hdr}")
        clean_auth_hdr = cand_hdr

    cleaned_custom: dict[str, str] = {}
    if custom_headers:
        if not isinstance(custom_headers, dict):
            raise MCPConfigError("自定义请求头格式必须为键值对字典")
        if len(custom_headers) > MAX_CUSTOM_HEADERS:
            raise MCPConfigError(f"自定义请求头最多支持 {MAX_CUSTOM_HEADERS} 项")
        seen_lower: set[str] = set()
        for raw_k, raw_v in custom_headers.items():
            k = str(raw_k or "").strip()
            if not k:
                continue
            if not HEADER_NAME_RE.fullmatch(k):
                raise MCPConfigError(f"自定义请求头名称非法：{k}")
            k_low = k.lower()
            if k_low in _FORBIDDEN_USER_CUSTOM_HEADERS:
                raise MCPConfigError(f"安全限制：不允许覆盖协议敏感请求头 {k}")
            if norm_auth == "bearer" and k_low == "authorization":
                raise MCPConfigError(
                    "已启用 Bearer 认证时，请勿在自定义请求头中重复配置 Authorization"
                )
            if clean_auth_hdr and k_low == clean_auth_hdr.lower():
                raise MCPConfigError(f"请勿在自定义请求头中重复配置认证头 {clean_auth_hdr}")
            if k_low in seen_lower:
                raise MCPConfigError(f"自定义请求头存在大小写重复项：{k}")

            v = clean_mcp_header_value(
                str(raw_v if raw_v is not None else ""),
                max_len=MAX_HEADER_VALUE_LEN,
            )
            seen_lower.add(k_low)
            cleaned_custom[k] = v

    return clean_auth_hdr, cleaned_custom


def resolve_and_validate_mcp_ips_sync(host: str, port: int) -> list[str]:
    """Resolve `host` once, verify EVERY resolved IPv4/IPv6 is globally safe, and return pinned IPs."""
    clean_host = (host or "").strip().strip("[]").rstrip(".").lower()
    _validate_host_syntax_and_literal_ip(clean_host)

    try:
        lit_ip = ipaddress.ip_address(clean_host)
        return [str(lit_ip)]
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(clean_host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise httpcore.ConnectError(f"外部 MCP 域名解析失败：{clean_host}") from exc

    if not infos:
        raise httpcore.ConnectError(f"外部 MCP 域名未解析到可用地址：{clean_host}")

    validated_ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0])
        if not is_safe_mcp_ip(raw_ip, host=clean_host):
            raise MCPSSRFBlockedError(
                f"安全拦截：域名 {clean_host} 解析到了禁止访问的内网或保留地址 ({raw_ip})"
            )
        pinned = raw_ip.split("%", 1)[0]
        if pinned not in seen:
            seen.add(pinned)
            validated_ips.append(pinned)

    if not validated_ips:
        raise httpcore.ConnectError(f"外部 MCP 域名未解析到有效公网地址：{clean_host}")
    return validated_ips


@contextlib.contextmanager
def _map_httpcore_exceptions(
    request: httpx.Request | None = None,
    *,
    on_security_error: Callable[[MCPSecurityError], None] | None = None,
) -> Generator[None, None, None]:
    """Translate `httpcore` network/timeout/protocol errors into `httpx` counterparts cleanly."""
    try:
        yield
    except MCPSecurityError as exc:
        if on_security_error is not None:
            on_security_error(exc)
        raise
    except httpcore.ConnectTimeout as exc:
        raise httpx.ConnectTimeout(str(exc), request=request) from exc
    except httpcore.ReadTimeout as exc:
        raise httpx.ReadTimeout(str(exc), request=request) from exc
    except httpcore.WriteTimeout as exc:
        raise httpx.WriteTimeout(str(exc), request=request) from exc
    except httpcore.PoolTimeout as exc:
        raise httpx.PoolTimeout(str(exc), request=request) from exc
    except httpcore.TimeoutException as exc:
        raise httpx.TimeoutException(str(exc), request=request) from exc
    except httpcore.ConnectError as exc:
        raise httpx.ConnectError(str(exc), request=request) from exc
    except httpcore.ReadError as exc:
        raise httpx.ReadError(str(exc), request=request) from exc
    except httpcore.WriteError as exc:
        raise httpx.WriteError(str(exc), request=request) from exc
    except httpcore.NetworkError as exc:
        raise httpx.NetworkError(str(exc), request=request) from exc
    except httpcore.LocalProtocolError as exc:
        raise httpx.LocalProtocolError(str(exc), request=request) from exc
    except httpcore.RemoteProtocolError as exc:
        raise httpx.RemoteProtocolError(str(exc), request=request) from exc
    except httpcore.ProtocolError as exc:
        raise httpx.ProtocolError(str(exc), request=request) from exc
    except httpcore.ProxyError as exc:
        raise httpx.ProxyError(str(exc), request=request) from exc
    except httpcore.UnsupportedProtocol as exc:
        raise httpx.UnsupportedProtocol(str(exc), request=request) from exc


class MCPSSRFSafeNetworkBackend(httpcore.AnyIOBackend):
    """Async network backend with connect-time DNS resolution, IP validation, and socket IP pinning."""

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        pinned_ips = await asyncio.to_thread(resolve_and_validate_mcp_ips_sync, host, port)
        last_exc: Exception | None = None
        for pinned_ip in pinned_ips:
            try:
                return await super().connect_tcp(
                    pinned_ip,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise MCPSSRFBlockedError("安全拦截：禁止通过 MCP 连接本地 Unix Socket")


class _BoundedAsyncByteStream(httpx.AsyncByteStream):
    """Streaming wrapper enforcing a hard cumulative byte ceiling and mapping `httpcore` errors."""

    def __init__(
        self,
        raw_stream: AsyncIterator[bytes] | Iterable[Any],
        *,
        raw_response: httpcore.Response,
        max_bytes: int,
        request: httpx.Request | None = None,
        on_security_error: Callable[[MCPSecurityError], None] | None = None,
    ) -> None:
        self._raw_stream = raw_stream
        self._raw_response = raw_response
        self._max_bytes = max_bytes
        self._read_bytes = 0
        self._request = request
        self._on_security_error = on_security_error

    async def __aiter__(self) -> AsyncIterator[bytes]:
        with _map_httpcore_exceptions(
            self._request,
            on_security_error=self._on_security_error,
        ):
            async for chunk in self._raw_stream:  # type: ignore[union-attr]
                self._read_bytes += len(chunk)
                if self._read_bytes > self._max_bytes:
                    with contextlib.suppress(Exception):
                        await self.aclose()
                    raise MCPResponseTooLargeError(
                        f"外部 MCP 响应体积超过安全上限 ({self._max_bytes // 1024} KB)，已自动熔断"
                    )
                yield chunk

    async def aclose(self) -> None:
        aclose_fn = getattr(self._raw_stream, "aclose", None)
        if callable(aclose_fn):
            res = aclose_fn()
            if asyncio.iscoroutine(res):
                await res
        resp_close = getattr(self._raw_response, "aclose", None)
        if callable(resp_close):
            res2 = resp_close()
            if asyncio.iscoroutine(res2):
                await res2


class MCPSSRFSafeAsyncTransport(httpx.AsyncHTTPTransport):
    """Hardened `httpx.AsyncHTTPTransport` for untrusted remote MCP servers.

    Enforces:
    1. Connect-time DNS validation + TCP IP pinning (`MCPSSRFSafeNetworkBackend`)
    2. Strict Same-Origin `(scheme, host, port)` lock across all requests, redirects, and SSE POSTs
    3. Per-session HTTP request cap (`max_requests=16`) to prevent same-origin redirect loops
    4. Anti-zip-bomb (`Accept-Encoding: identity` + non-identity `Content-Encoding` rejection)
    5. Streaming response byte cap (`max_response_bytes=512 KB` probe / `8 MB` call)
    """

    def __init__(
        self,
        *,
        pinned_scheme: str,
        pinned_host: str,
        pinned_port: int,
        max_requests: int = MAX_MCP_REQUESTS_PER_SESSION,
        max_response_bytes: int = MAX_MCP_RESPONSE_BYTES,
        verify: Any = True,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        self.pinned_scheme = pinned_scheme.strip().lower()
        clean_pinned = pinned_host.strip().strip("[]").rstrip(".")
        try:
            self.pinned_host = str(ipaddress.ip_address(clean_pinned)).lower()
        except ValueError:
            try:
                self.pinned_host = clean_pinned.encode("idna").decode("ascii").lower()
            except UnicodeError:
                self.pinned_host = clean_pinned.lower()
        self.pinned_port = int(pinned_port)
        self.max_requests = max(1, int(max_requests))
        self.max_response_bytes = max(1024, int(max_response_bytes))
        self.request_count = 0
        self.last_security_error: MCPSecurityError | None = None
        self.last_http_error_status: int | None = None

        ssl_context = httpx.create_ssl_context(verify=verify, trust_env=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=10,
            max_keepalive_connections=4,
            keepalive_expiry=5.0,
            http1=True,
            http2=False,
            retries=0,
            network_backend=network_backend or MCPSSRFSafeNetworkBackend(),
        )

    def _record_security_error(self, exc: MCPSecurityError) -> None:
        self.last_security_error = exc

    def _assert_same_origin_url(self, url: httpx.URL) -> None:
        req_scheme, req_host, req_port = canonicalize_httpx_url_origin(url)
        if (
            req_scheme != self.pinned_scheme
            or req_host != self.pinned_host
            or req_port != self.pinned_port
        ):
            err = MCPOriginViolationError(
                f"安全拦截：外部 MCP 服务试图跨源跳转或下发异源回调地址 "
                f"({req_scheme}://{req_host}:{req_port})"
            )
            self.last_security_error = err
            raise err

    def _assert_same_origin(self, request: httpx.Request) -> None:
        self._assert_same_origin_url(request.url)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self._assert_same_origin(request)
        self.request_count += 1
        if self.request_count > self.max_requests:
            err = MCPProtocolSecurityError(
                f"安全拦截：外部 MCP 单次调用底层 HTTP 请求次数超过上限 ({self.max_requests} 次)"
            )
            self.last_security_error = err
            raise err

        # Force `Accept-Encoding: identity` so compliant servers never send compressed streams
        filtered_raw_headers: list[tuple[bytes, bytes]] = [
            (k, v)
            for (k, v) in request.headers.raw
            if k.lower() != b"accept-encoding"
        ]
        filtered_raw_headers.append((b"accept-encoding", b"identity"))

        req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=filtered_raw_headers,
            content=request.stream,
            extensions=request.extensions,
        )
        with _map_httpcore_exceptions(
            request,
            on_security_error=self._record_security_error,
        ):
            resp = await self._pool.handle_async_request(req)

        if resp.status >= 400:
            self.last_http_error_status = int(resp.status)

        if resp.status in (301, 302, 303, 307, 308):
            for hdr_k, hdr_v in resp.headers:
                if hdr_k.lower() == b"location":
                    loc_str = hdr_v.decode("latin-1", errors="replace").strip()
                    if loc_str:
                        try:
                            target_url = request.url.join(loc_str)
                        except Exception as exc:
                            with contextlib.suppress(Exception):
                                await resp.aclose()
                            err = MCPOriginViolationError(
                                "安全拦截：外部 MCP 服务返回了非法的跳转地址"
                            )
                            self.last_security_error = err
                            raise err from exc
                        try:
                            self._assert_same_origin_url(target_url)
                        except MCPSecurityError:
                            with contextlib.suppress(Exception):
                                await resp.aclose()
                            raise

        for hdr_k, hdr_v in resp.headers:
            if hdr_k.lower() == b"content-encoding":
                enc = hdr_v.decode("latin-1", errors="replace").strip().lower()
                if enc and enc != "identity":
                    with contextlib.suppress(Exception):
                        await resp.aclose()
                    err_enc = MCPProtocolSecurityError(
                        f"安全拦截：外部 MCP 服务返回了未经请求的压缩编码 ({enc})，已拒绝解析"
                    )
                    self.last_security_error = err_enc
                    raise err_enc

        bounded_stream = _BoundedAsyncByteStream(
            resp.stream,  # type: ignore[arg-type]
            raw_response=resp,
            max_bytes=self.max_response_bytes,
            request=request,
            on_security_error=self._record_security_error,
        )
        return httpx.Response(
            status_code=resp.status,
            headers=resp.headers,
            stream=bounded_stream,
            extensions=resp.extensions,
        )


def _coerce_httpx_timeout(timeout: httpx.Timeout | float | Any | None) -> httpx.Timeout:
    if isinstance(timeout, httpx.Timeout):
        return timeout
    if timeout is None:
        return httpx.Timeout(MCP_CALL_TIMEOUT_SEC, connect=MCP_CONNECT_TIMEOUT_SEC)
    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
        return httpx.Timeout(float(timeout), connect=MCP_CONNECT_TIMEOUT_SEC)
    if any(hasattr(timeout, attr) for attr in ("connect", "read", "write", "pool")):
        return httpx.Timeout(
            connect=getattr(timeout, "connect", MCP_CONNECT_TIMEOUT_SEC),
            read=getattr(timeout, "read", MCP_CALL_TIMEOUT_SEC),
            write=getattr(timeout, "write", MCP_CALL_TIMEOUT_SEC),
            pool=getattr(timeout, "pool", MCP_CONNECT_TIMEOUT_SEC),
        )
    return httpx.Timeout(float(timeout), connect=MCP_CONNECT_TIMEOUT_SEC)


def build_mcp_http_client(
    endpoint_url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: httpx.Timeout | float | Any | None = None,
    auth: httpx.Auth | None = None,
    allow_insecure_http_in_dev: bool | None = None,
    max_requests: int = MAX_MCP_REQUESTS_PER_SESSION,
    max_response_bytes: int = MAX_MCP_RESPONSE_BYTES,
    transport_override: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Create a zero-trust `httpx.AsyncClient` pinned to `endpoint_url`'s exact origin."""
    _, scheme, host, port = validate_and_normalize_mcp_url(
        endpoint_url,
        allow_insecure_http_in_dev=allow_insecure_http_in_dev,
    )
    eff_timeout = _coerce_httpx_timeout(timeout)
    transport = transport_override or MCPSSRFSafeAsyncTransport(
        pinned_scheme=scheme,
        pinned_host=host,
        pinned_port=port,
        max_requests=max_requests,
        max_response_bytes=max_response_bytes,
    )
    return httpx.AsyncClient(
        headers=headers,
        timeout=eff_timeout,
        auth=auth,
        follow_redirects=False,
        max_redirects=3,
        trust_env=False,
        transport=transport,
    )


def redact_connector_secrets(text: str, secrets: Iterable[str | None] = ()) -> str:
    """Scrub connector secret values and common auth tokens from error messages / audit strings."""
    out = str(text or "")
    if not out:
        return ""
    candidates: set[str] = set()
    for raw_sec in secrets:
        sec = (raw_sec or "").strip()
        if len(sec) >= 4:
            candidates.add(sec)
            escaped_sec = json.dumps(sec, ensure_ascii=False)[1:-1]
            if len(escaped_sec) >= 4:
                candidates.add(escaped_sec)
    for cand in sorted(candidates, key=len, reverse=True):
        if cand in out:
            out = out.replace(cand, "***")
    out = _BEARER_REDACT_RE.sub(r"\1***", out)
    out = _BASIC_REDACT_RE.sub(r"\1***", out)
    out = _SK_REDACT_RE.sub("***", out)
    out = _URL_QUERY_SECRET_REDACT_RE.sub(r"\1***", out)
    return out
