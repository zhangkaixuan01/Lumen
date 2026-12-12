"""Safe client IP extraction behind Nginx / Uvicorn proxy headers + async ContextVar."""

from __future__ import annotations

import ipaddress
from contextvars import ContextVar
from functools import lru_cache

from fastapi import Request, WebSocket

from app.core.config import get_settings

_LOOPBACK_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("127.0.0.1/32"),
    ipaddress.ip_network("::1/128"),
)

current_client_ip_var: ContextVar[str | None] = ContextVar("lumen_current_client_ip", default=None)


@lru_cache(maxsize=16)
def _parse_trusted_proxy_networks(
    raw_entries: str,
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = list(_LOOPBACK_NETWORKS)
    for part in (raw_entries or "").split(","):
        token = part.strip()
        if not token:
            continue
        if token.startswith("[") and "]" in token:
            end_idx = token.index("]")
            host = token[1:end_idx]
            rest = token[end_idx + 1 :]
            if rest.startswith("/"):
                token = f"{host}{rest}"
            elif not rest or (rest.startswith(":") and rest[1:].isdigit()):
                token = host
        elif "/" not in token and token.count(":") == 1:
            host, port = token.split(":", 1)
            if port.isdigit():
                token = host
        try:
            net = ipaddress.ip_network(token, strict=False)
        except ValueError:
            continue
        if (
            isinstance(net, ipaddress.IPv6Network)
            and net.network_address.ipv4_mapped is not None
            and net.prefixlen >= 96
        ):
            net = ipaddress.IPv4Network(
                (net.network_address.ipv4_mapped, net.prefixlen - 96),
                strict=False,
            )
        nets.append(net)
    return tuple(nets)


def _is_trusted_proxy(ip_str: str | None) -> bool:
    norm = normalize_ip(ip_str)
    if not norm:
        return False
    try:
        ip_obj = ipaddress.ip_address(norm)
    except ValueError:
        return False
    raw_cfg = getattr(get_settings(), "trusted_proxy_ips", "") or ""
    for net in _parse_trusted_proxy_networks(raw_cfg):
        if ip_obj.version == net.version and ip_obj in net:
            return True
    return False


def normalize_ip(raw: str | None) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    # Strip optional surrounding brackets (with optional :port, e.g. [2001:db8::1]:8080)
    if text.startswith("[") and "]" in text:
        end_idx = text.index("]")
        rest = text[end_idx + 1 :]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return None
        text = text[1:end_idx]
    elif text.count(":") == 1:
        host, port = text.split(":", 1)
        if port.isdigit():
            text = host
    # Strip optional IPv6 zone index
    text = text.split("%", 1)[0].strip()
    try:
        ip_obj = ipaddress.ip_address(text)
    except ValueError:
        return None
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    return str(mapped if mapped is not None else ip_obj)


def _extract_xff_string(headers: dict[str, str] | object) -> str:
    getlist = getattr(headers, "getlist", None)
    if callable(getlist):
        parts: list[str] = []
        raw_list = getlist("x-forwarded-for")
        if not raw_list:
            raw_list = getlist("X-Forwarded-For")
        for item in raw_list or ():
            s = str(item or "").strip()
            if s:
                parts.append(s)
        if parts:
            return ", ".join(parts)
    getter = getattr(headers, "get", None)
    if callable(getter):
        return str(getter("x-forwarded-for") or getter("X-Forwarded-For") or "")
    return ""


def extract_client_ip_from_headers(
    peer_host: str | None,
    headers: dict[str, str] | object,
) -> str | None:
    peer = normalize_ip(peer_host)
    if _is_trusted_proxy(peer):
        # Walk X-Forwarded-For RIGHT-to-LEFT skipping trusted proxy hops so a client cannot
        # spoof leftmost XFF or an un-overwritten X-Real-IP behind proxies that only set XFF.
        xff = _extract_xff_string(headers).strip()
        if xff:
            for part in reversed(xff.split(",")):
                if not part.strip():
                    continue
                cand = normalize_ip(part)
                if cand is None:
                    break
                if not _is_trusted_proxy(cand):
                    return cand
        else:
            # Fall back to X-Real-IP ONLY when X-Forwarded-For is completely absent/blank.
            getter = getattr(headers, "get", None)
            if callable(getter):
                x_real = normalize_ip(str(getter("x-real-ip") or getter("X-Real-IP") or ""))
                if x_real and not _is_trusted_proxy(x_real):
                    return x_real
    return peer


def extract_client_ip(conn: Request | WebSocket | None) -> str | None:
    if conn is None:
        return current_client_ip_var.get()
    peer_host = conn.client.host if conn.client else None
    return extract_client_ip_from_headers(peer_host, conn.headers)


def get_current_client_ip() -> str | None:
    return current_client_ip_var.get()
