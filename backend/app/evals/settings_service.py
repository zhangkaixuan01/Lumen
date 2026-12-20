"""Super-admin dedicated evaluation credentials & guardrail settings service.

Strict isolation guarantees:
- Resolution precedence: `admin_db` (`eval_settings` table) > `env` (dedicated `EVAL_*` vars) > `unconfigured`.
- NEVER falls back to user BYOK keys or general `.env` (`DEEPSEEK_API_KEY`, `OPENAI_API_KEY`, etc.).
- Encrypted secrets are decrypted via `decrypt_secret_checked()`, reporting `decryption_error_keys`
  without crashing or silently overwriting undecryptable ciphertext on partial updates.
- All custom endpoints are validated against SSRF (scheme + DNS resolution + private/metadata IP checks)
  before saving AND before any outbound connectivity probe.
"""

from __future__ import annotations

import asyncio
import ipaddress
import math
import socket
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import Settings, get_settings
from app.core.crypto import decrypt_secret_checked, encrypt_secret, is_masked_secret, mask_secret
from app.core.database import release_readonly_tx
from app.models.evals import EvalSettings
from app.providers.dashscope import probe_dashscope_connection, resolve_dashscope_base_url
from app.providers.dashscope.audio import probe_dashscope_audio_connection
from app.providers.minimax.audio import probe_minimax_connection
from app.providers.registry import _is_non_llm_media_model_id
from app.providers.volcengine.client import classify_ark_probe_response

EVAL_SETTINGS_ROW_ID = "default"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"

EVAL_SECRET_KEYS: tuple[str, ...] = (
    "eval_deepseek_api_key",
    "eval_volcengine_ark_api_key",
    "eval_volcengine_speech_api_key",
    "eval_dashscope_api_key",
    "eval_minimax_api_key",
    "eval_kling_api_key",
    "eval_kling_access_key",
    "eval_kling_secret_key",
    "eval_openai_api_key",
)

EVAL_ENDPOINT_KEYS: tuple[str, ...] = (
    "eval_openai_base_url",
    "eval_dashscope_endpoint",
)

EVAL_SCALAR_KEYS: tuple[str, ...] = (
    "default_candidate_model",
    "default_judge_model",
    "default_concurrency",
    "max_cost_cny_per_run",
    "max_total_tokens_per_run",
    "trial_timeout_sec",
    "judge_timeout_sec",
)

EvalSettingSource = Literal["admin_db", "env", "unconfigured", "decryption_error"]

_DEV_ENVS: frozenset[str] = frozenset({"development", "dev", "test", "local"})
_EVAL_LLM_PROVIDERS: frozenset[str] = frozenset(
    {"deepseek", "volcengine", "dashscope", "minimax", "openai"}
)
_NAT64_WELL_KNOWN_NET = ipaddress.IPv6Network("64:ff9b::/96")
_IPV4_COMPAT_NET = ipaddress.IPv6Network("::/96")

# Cloud instance metadata endpoints — blocked in ALL environments (including development/test).
_ALWAYS_BLOCKED_METADATA_IPS: frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address] = frozenset(
    {
        ipaddress.ip_address("169.254.169.254"),  # AWS / GCP / Azure / OpenStack IMDS
        ipaddress.ip_address("169.254.170.2"),  # AWS ECS task metadata
        ipaddress.ip_address("100.100.100.200"),  # Alibaba Cloud ECS metadata
        ipaddress.ip_address("fd00:ec2::254"),  # AWS IPv6 IMDS
    }
)
_ALWAYS_BLOCKED_METADATA_HOSTS: frozenset[str] = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata.azure.internal",
        "instance-data",
        "instance-data.ec2.internal",
    }
)


def _extract_embedded_ipv4s(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> list[ipaddress.IPv4Address]:
    """Extract embedded IPv4 addresses from IPv6 transition encodings (mapped/6to4/Teredo/NAT64/compat)."""
    if isinstance(ip_obj, ipaddress.IPv4Address):
        return []
    embedded: list[ipaddress.IPv4Address] = []
    if ip_obj.ipv4_mapped is not None:
        embedded.append(ip_obj.ipv4_mapped)
    if ip_obj.sixtofour is not None:
        embedded.append(ip_obj.sixtofour)
    if ip_obj.teredo is not None:
        embedded.extend(ip_obj.teredo)
    if ip_obj in _NAT64_WELL_KNOWN_NET:
        embedded.append(ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF))
    if ip_obj in _IPV4_COMPAT_NET and ip_obj not in (
        ipaddress.IPv6Address("::"),
        ipaddress.IPv6Address("::1"),
    ):
        embedded.append(ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF))
    return embedded


def _check_resolved_ip(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    is_dev: bool,
) -> None:
    norm_ip: ipaddress.IPv4Address | ipaddress.IPv6Address = (
        ipaddress.IPv6Address(int(ip_obj))
        if isinstance(ip_obj, ipaddress.IPv6Address)
        else ip_obj
    )
    candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [
        norm_ip,
        *_extract_embedded_ipv4s(norm_ip),
    ]
    for cand in candidates:
        norm_cand: ipaddress.IPv4Address | ipaddress.IPv6Address = (
            ipaddress.IPv6Address(int(cand))
            if isinstance(cand, ipaddress.IPv6Address)
            else cand
        )
        if norm_cand in _ALWAYS_BLOCKED_METADATA_IPS:
            raise ValueError(f"禁止指向云元数据地址：{ip_obj}")
        if not is_dev and (
            not norm_cand.is_global
            or norm_cand.is_loopback
            or norm_cand.is_private
            or norm_cand.is_link_local
            or norm_cand.is_multicast
            or norm_cand.is_reserved
            or norm_cand.is_unspecified
        ):
            raise ValueError(f"非开发环境禁止指向内网、回环、链路本地或保留 IP 地址：{ip_obj}")


def _parse_and_check_eval_endpoint(
    url: str,
    *,
    app_env: str,
) -> tuple[str, str, int, bool, ipaddress.IPv4Address | ipaddress.IPv6Address | None]:
    clean = (url or "").strip()
    if not clean:
        return "", "", 0, False, None
    if any(ch.isspace() or ord(ch) < 32 for ch in clean):
        raise ValueError("端点地址不能包含空白或控制字符")

    parsed = urlparse(clean)
    if parsed.query or parsed.fragment or "?" in clean or "#" in clean:
        raise ValueError("端点地址不允许包含查询参数或锚点片段")

    scheme = (parsed.scheme or "").lower()
    is_dev = (app_env or "").strip().lower() in _DEV_ENVS

    if not is_dev:
        if scheme != "https":
            raise ValueError("非开发环境仅允许使用 https:// 协议的端点地址")
    elif scheme not in ("http", "https"):
        raise ValueError("端点地址仅支持 http:// 或 https:// 协议")

    if parsed.username is not None or parsed.password is not None:
        raise ValueError("端点地址不允许包含嵌入式用户名或密码")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise ValueError("端点地址缺少有效的主机名")
    if "%" in hostname:
        raise ValueError(f"端点地址主机名不允许包含 IPv6 区域标识符 (%)：{hostname}")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("端点地址端口号无效") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("端点地址端口号超出合法范围 (1-65535)")

    if hostname in _ALWAYS_BLOCKED_METADATA_HOSTS:
        raise ValueError(f"禁止指向云元数据主机：{hostname}")

    if not is_dev and (
        hostname in ("localhost", "localhost.localdomain")
        or hostname.endswith((".localhost", ".local", ".internal"))
    ):
        raise ValueError(f"非开发环境禁止指向本机或内网域名：{hostname}")

    try:
        literal_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = ipaddress.ip_address(
            hostname
        )
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        _check_resolved_ip(literal_ip, is_dev=is_dev)

    target_port = port or (443 if scheme == "https" else 80)
    return clean.rstrip("/"), hostname, target_port, is_dev, literal_ip


def _validate_addr_infos(
    hostname: str,
    addr_infos: list[Any],
    *,
    is_dev: bool,
) -> list[str]:
    if not addr_infos:
        raise ValueError(f"端点域名 {hostname!r} 未解析到任何 IP 地址")
    checked_ips: list[str] = []
    seen_ips: set[str] = set()
    for info in addr_infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        if raw_ip in seen_ips:
            continue
        seen_ips.add(raw_ip)
        try:
            resolved_ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise ValueError(f"端点域名 {hostname!r} 解析出非法 IP 地址：{raw_ip!r}") from exc
        _check_resolved_ip(resolved_ip, is_dev=is_dev)
        checked_ips.append(str(resolved_ip))
    if not checked_ips:
        raise ValueError(f"端点域名 {hostname!r} 未解析到任何有效 IP 地址")
    return checked_ips


def validate_eval_endpoint_url(url: str, *, app_env: str) -> str:
    """Validate an evaluation endpoint URL against SSRF and protocol downgrade attacks.

    - Non-dev environments enforce `https://` and reject all non-global / loopback / private /
      link-local / multicast / reserved / metadata IPs (checking both literal IPs and DNS results).
    - Dev/local/test environments allow `http://` and loopback/dev hosts, while still always
      blocking cloud metadata endpoints (`169.254.169.254`, `100.100.100.200`, etc.).
    """
    clean_url, hostname, target_port, is_dev, literal_ip = _parse_and_check_eval_endpoint(
        url, app_env=app_env
    )
    if not clean_url:
        return ""
    if literal_ip is None:
        try:
            addr_infos = socket.getaddrinfo(hostname, target_port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ValueError(f"无法解析端点域名 {hostname!r}：{exc}") from exc
        _validate_addr_infos(hostname, addr_infos, is_dev=is_dev)
    return clean_url


async def validate_eval_endpoint_url_async(
    url: str,
    *,
    app_env: str,
) -> tuple[str, list[str]]:
    """Async SSRF validator using non-blocking `loop.getaddrinfo`, returning `(clean_url, resolved_ips)`."""
    clean_url, hostname, target_port, is_dev, literal_ip = _parse_and_check_eval_endpoint(
        url, app_env=app_env
    )
    if not clean_url:
        return "", []
    if literal_ip is not None:
        return clean_url, [str(literal_ip)]
    loop = asyncio.get_running_loop()
    try:
        addr_infos = await loop.getaddrinfo(hostname, target_port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"无法解析端点域名 {hostname!r}：{exc}") from exc
    resolved_ips = _validate_addr_infos(hostname, addr_infos, is_dev=is_dev)
    return clean_url, resolved_ips


def _validate_eval_dashscope_endpoint(raw: str, *, app_env: str) -> str:
    clean = (raw or "").strip()
    if not clean:
        return ""
    normalized_url = resolve_dashscope_base_url(clean)
    return validate_eval_endpoint_url(normalized_url, app_env=app_env)


async def _validate_eval_dashscope_endpoint_async(
    raw: str,
    *,
    app_env: str,
) -> tuple[str, list[str]]:
    clean = (raw or "").strip()
    if not clean:
        return "", []
    normalized_url = resolve_dashscope_base_url(clean)
    return await validate_eval_endpoint_url_async(normalized_url, app_env=app_env)


def parse_eval_model_spec(model_spec: str | None) -> tuple[str, str]:
    """Parse `<provider>:<model_id>` (with light inference for bare model IDs)."""
    raw = (model_spec or "").strip()
    if not raw:
        return "", ""
    if ":" in raw:
        provider, model_id = raw.split(":", 1)
        prov = provider.strip().lower()
        if prov == "bailian":
            prov = "dashscope"
        return prov, model_id.strip()

    low = raw.lower()
    if low == "deepseek" or low.startswith("deepseek-"):
        return "deepseek", raw
    if low == "volcengine" or low.startswith(("doubao-", "seed-", "seedream-", "seedance-", "ep-")):
        return "volcengine", raw
    if low in ("dashscope", "bailian") or low.startswith(
        ("happywan", "happy-wan", "wan", "qwen", "cosyvoice")
    ):
        return "dashscope", raw
    if (
        low == "minimax"
        or low == "minimax-m4"
        or low.startswith(("minimax-", "hailuo", "speech-", "music-"))
    ):
        return "minimax", ("MiniMax-M4" if low == "minimax-m4" else raw)
    if low.startswith(("gpt-", "o1", "o3", "o4", "chatgpt-", "claude-", "gemini-")):
        return "openai", raw
    return "", raw


def normalize_eval_llm_model_spec(raw: str, *, field_name: str = "model_spec") -> str:
    """Validate and canonicalize an eval LLM model spec to `<provider>:<model_id>`.

    Requires an eval LLM provider (`deepseek`, `volcengine`, `dashscope`, `minimax`, or `openai`),
    rejecting non-LLM media model IDs and rejecting unrecognized bare model strings.
    """
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} 必须为字符串")
    clean = raw.strip()
    if not clean:
        raise ValueError(f"{field_name} 不能为空")
    if any(ord(ch) < 32 for ch in clean):
        raise ValueError(f"{field_name} 不能包含控制字符")

    allowed = ", ".join(sorted(_EVAL_LLM_PROVIDERS))
    if ":" in clean:
        raw_prov, raw_mid = clean.split(":", 1)
        provider = raw_prov.strip().lower()
        if provider == "bailian":
            provider = "dashscope"
        model_id = raw_mid.strip()
        if provider == "minimax" and model_id.lower() == "minimax-m4":
            model_id = "MiniMax-M4"
        if not provider or not model_id:
            raise ValueError(
                f"{field_name} 缺少有效的 provider 或 model_id，请使用 '<provider>:<model_id>' 格式"
            )
        if any(ch.isspace() for ch in provider) or any(ch.isspace() for ch in model_id):
            raise ValueError(f"{field_name} 不能包含空白字符")
        if provider not in _EVAL_LLM_PROVIDERS:
            raise ValueError(f"{field_name} 仅支持 LLM 提供商 ({allowed})，不支持 {provider!r}")
        if _is_non_llm_media_model_id(model_id):
            raise ValueError(f"{field_name} 不支持非文本媒体生成模型: {clean!r}")
    else:
        if any(ch.isspace() for ch in clean):
            raise ValueError(f"{field_name} 不能包含空白字符")
        low = clean.lower()
        if low in _EVAL_LLM_PROVIDERS or low in ("dashscope", "bailian"):
            raise ValueError(
                f"{field_name} 缺少模型 ID，请使用 '<provider>:<model_id>' 格式（如 'deepseek:deepseek-flash'）"
            )
        if _is_non_llm_media_model_id(clean):
            raise ValueError(f"{field_name} 不支持非文本媒体生成模型: {clean!r}")
        provider = ""
        model_id = clean
        if low.startswith("deepseek-") and not low.endswith("-"):
            provider = "deepseek"
        elif low.startswith(("doubao-", "ep-")) and not low.endswith("-"):
            provider = "volcengine"
        elif low.startswith("qwen") and not low.endswith("-"):
            provider = "dashscope"
        elif low == "minimax-m4":
            provider = "minimax"
            model_id = "MiniMax-M4"
        elif (
            (low.startswith(("gpt-", "chatgpt-")) and not low.endswith("-"))
            or low in ("o1", "o3", "o4")
            or (low.startswith(("o1-", "o3-", "o4-")) and not low.endswith("-"))
        ):
            provider = "openai"

        if not provider:
            raise ValueError(
                f"{field_name} 格式无效：{clean!r}，无法唯一推断 LLM 提供商，请使用显式 '<provider>:<model_id>' 格式"
                "（如 'deepseek:deepseek-flash'、'openai:gpt-4.1-mini'）"
            )

    normalized = f"{provider}:{model_id}"
    if len(normalized) > 128:
        raise ValueError(f"{field_name} 长度不能超过 128 字符")
    return normalized


def _validate_model_spec_input(raw: Any, *, field_label: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{field_label} 必须为字符串")
    clean = raw.strip()
    if not clean:
        return ""
    if any(ch.isspace() or ord(ch) < 32 for ch in clean):
        raise ValueError(f"{field_label} 不能包含空白或控制字符")
    if ":" not in clean:
        raise ValueError(f"{field_label} 格式无效，请使用 '<provider>:<model_id>'（如 'deepseek:deepseek-flash'）")
    return normalize_eval_llm_model_spec(clean, field_name=field_label)


def _provider_has_credentials(
    provider: str,
    secrets: dict[str, str],
    endpoints: dict[str, str],
) -> bool:
    if provider == "deepseek":
        return bool(secrets.get("eval_deepseek_api_key"))
    if provider == "volcengine":
        return bool(secrets.get("eval_volcengine_ark_api_key"))
    if provider == "openai":
        return bool(secrets.get("eval_openai_api_key"))
    if provider == "dashscope":
        return bool(secrets.get("eval_dashscope_api_key"))
    if provider == "minimax":
        return bool(secrets.get("eval_minimax_api_key"))
    if provider == "kling":
        return bool(
            secrets.get("eval_kling_api_key")
            or (secrets.get("eval_kling_access_key") and secrets.get("eval_kling_secret_key"))
        )
    return False


@dataclass(frozen=True)
class ResolvedEvalSettings:
    secrets: dict[str, str]
    endpoints: dict[str, str]
    secret_sources: dict[str, EvalSettingSource]
    endpoint_sources: dict[str, EvalSettingSource]
    scalar_sources: dict[str, EvalSettingSource]
    decryption_error_keys: list[str]

    default_candidate_model: str
    default_judge_model: str
    default_concurrency: int
    max_cost_cny_per_run: float
    max_total_tokens_per_run: int
    trial_timeout_sec: int
    judge_timeout_sec: int

    agent_ready: bool
    judge_ready: bool
    updated_by: str | None = None
    updated_at: datetime | None = None

    @property
    def eval_deepseek_api_key(self) -> str:
        return self.secrets.get("eval_deepseek_api_key", "")

    @property
    def eval_volcengine_ark_api_key(self) -> str:
        return self.secrets.get("eval_volcengine_ark_api_key", "")

    @property
    def eval_volcengine_speech_api_key(self) -> str:
        return self.secrets.get("eval_volcengine_speech_api_key", "")

    @property
    def eval_dashscope_api_key(self) -> str:
        return self.secrets.get("eval_dashscope_api_key", "")

    @property
    def eval_minimax_api_key(self) -> str:
        return self.secrets.get("eval_minimax_api_key", "")

    @property
    def eval_kling_api_key(self) -> str:
        return self.secrets.get("eval_kling_api_key", "")

    @property
    def eval_kling_access_key(self) -> str:
        return self.secrets.get("eval_kling_access_key", "")

    @property
    def eval_kling_secret_key(self) -> str:
        return self.secrets.get("eval_kling_secret_key", "")

    @property
    def eval_openai_api_key(self) -> str:
        return self.secrets.get("eval_openai_api_key", "")

    @property
    def eval_openai_base_url(self) -> str:
        return self.endpoints.get("eval_openai_base_url", "")

    @property
    def eval_dashscope_endpoint(self) -> str:
        return self.endpoints.get("eval_dashscope_endpoint", "")

    @property
    def effective_openai_base_url(self) -> str:
        return self.eval_openai_base_url or DEFAULT_OPENAI_BASE_URL

    @property
    def has_decryption_errors(self) -> bool:
        return bool(self.decryption_error_keys)


def _resolve_required_endpoint_flags(
    required_providers: set[str] | None,
) -> tuple[bool, bool]:
    if required_providers is None:
        return True, True
    normalized = {str(p).strip().lower() for p in required_providers if str(p or "").strip()}
    return ("openai" in normalized), ("dashscope" in normalized)


def _compose_eval_runtime_settings(
    base: Settings,
    resolved: ResolvedEvalSettings,
    *,
    openai_base_url: str,
    dashscope_base_url: str,
) -> Settings:
    return base.model_copy(
        update={
            "deepseek_api_key": resolved.eval_deepseek_api_key,
            "volcengine_ark_api_key": resolved.eval_volcengine_ark_api_key,
            "volcengine_speech_api_key": resolved.eval_volcengine_speech_api_key,
            "volcengine_speech_app_id": "",
            "volcengine_speech_access_token": "",
            "volcengine_icl_speaker_id": "",
            "dashscope_api_key": resolved.eval_dashscope_api_key,
            "dashscope_base_url": dashscope_base_url,
            "minimax_api_key": resolved.eval_minimax_api_key,
            "kling_api_key": resolved.eval_kling_api_key,
            "kling_access_key": resolved.eval_kling_access_key,
            "kling_secret_key": resolved.eval_kling_secret_key,
            "openai_api_key": resolved.eval_openai_api_key,
            "openai_base_url": openai_base_url,
        }
    )


def build_eval_runtime_settings(
    resolved: ResolvedEvalSettings,
    *,
    base_settings: Settings | None = None,
    required_providers: set[str] | None = None,
) -> Settings:
    """Create a sandboxed `Settings` copy populated strictly with dedicated eval credentials.

    When `required_providers` is specified, only custom endpoints belonging to required providers
    undergo DNS/SSRF validation; unused custom endpoints are neutralized to safe defaults so
    unrelated stale/offline URLs neither fail the run nor remain usable unvalidated.
    """
    base = base_settings or get_settings()
    need_openai, need_dashscope = _resolve_required_endpoint_flags(required_providers)

    if need_openai and resolved.eval_openai_base_url:
        validated_openai_base = validate_eval_endpoint_url(
            resolved.eval_openai_base_url, app_env=base.app_env
        )
    else:
        validated_openai_base = DEFAULT_OPENAI_BASE_URL

    if need_dashscope and resolved.eval_dashscope_endpoint:
        validated_dashscope_ep = _validate_eval_dashscope_endpoint(
            resolved.eval_dashscope_endpoint, app_env=base.app_env
        )
    else:
        validated_dashscope_ep = ""

    return _compose_eval_runtime_settings(
        base,
        resolved,
        openai_base_url=validated_openai_base,
        dashscope_base_url=validated_dashscope_ep,
    )


async def build_eval_runtime_settings_async(
    resolved: ResolvedEvalSettings,
    *,
    base_settings: Settings | None = None,
    required_providers: set[str] | None = None,
) -> Settings:
    """Async variant of `build_eval_runtime_settings` using non-blocking DNS/SSRF validation."""
    base = base_settings or get_settings()
    need_openai, need_dashscope = _resolve_required_endpoint_flags(required_providers)

    if need_openai and resolved.eval_openai_base_url:
        validated_openai_base, _ = await validate_eval_endpoint_url_async(
            resolved.eval_openai_base_url, app_env=base.app_env
        )
    else:
        validated_openai_base = DEFAULT_OPENAI_BASE_URL

    if need_dashscope and resolved.eval_dashscope_endpoint:
        validated_dashscope_ep, _ = await _validate_eval_dashscope_endpoint_async(
            resolved.eval_dashscope_endpoint, app_env=base.app_env
        )
    else:
        validated_dashscope_ep = ""

    return _compose_eval_runtime_settings(
        base,
        resolved,
        openai_base_url=validated_openai_base,
        dashscope_base_url=validated_dashscope_ep,
    )


async def resolve_effective_eval_settings(
    db: AsyncSession,
    *,
    settings: Settings | None = None,
) -> ResolvedEvalSettings:
    """Resolve effective eval settings with strict `admin_db > env > unconfigured` precedence."""
    app_settings = settings or get_settings()
    row = await db.get(EvalSettings, EVAL_SETTINGS_ROW_ID)

    stored_secrets: dict[str, Any] = dict((row.encrypted_secrets_json or {}) if row else {})
    stored_endpoints: dict[str, Any] = dict((row.endpoints_json or {}) if row else {})

    secrets: dict[str, str] = {}
    secret_sources: dict[str, EvalSettingSource] = {}
    decryption_error_keys: list[str] = []

    for key in EVAL_SECRET_KEYS:
        token = stored_secrets.get(key)
        if isinstance(token, str) and token:
            plain, ok = decrypt_secret_checked(token)
            if not ok:
                decryption_error_keys.append(key)
                secret_sources[key] = "decryption_error"
                secrets[key] = ""
                continue
            cleaned = plain.strip()
            if cleaned:
                secret_sources[key] = "admin_db"
                secrets[key] = cleaned
                continue

        env_val = str(getattr(app_settings, key, "") or "").strip()
        if env_val:
            secret_sources[key] = "env"
            secrets[key] = env_val
        else:
            secret_sources[key] = "unconfigured"
            secrets[key] = ""

    endpoints: dict[str, str] = {}
    endpoint_sources: dict[str, EvalSettingSource] = {}
    for key in EVAL_ENDPOINT_KEYS:
        db_val = stored_endpoints.get(key)
        if isinstance(db_val, str) and db_val.strip():
            endpoints[key] = db_val.strip()
            endpoint_sources[key] = "admin_db"
            continue
        env_val = str(getattr(app_settings, key, "") or "").strip()
        if env_val:
            endpoints[key] = env_val
            endpoint_sources[key] = "env"
        else:
            endpoints[key] = ""
            endpoint_sources[key] = "unconfigured"

    scalar_sources: dict[str, EvalSettingSource] = {}

    if row and row.default_candidate_model and row.default_candidate_model.strip():
        default_candidate_model = row.default_candidate_model.strip()
        scalar_sources["default_candidate_model"] = "admin_db"
    else:
        default_candidate_model = app_settings.eval_default_candidate_model
        scalar_sources["default_candidate_model"] = "env"

    if row and row.default_judge_model and row.default_judge_model.strip():
        default_judge_model = row.default_judge_model.strip()
        scalar_sources["default_judge_model"] = "admin_db"
    else:
        default_judge_model = app_settings.eval_default_judge_model
        scalar_sources["default_judge_model"] = "env"

    if row and row.default_concurrency is not None:
        default_concurrency = int(row.default_concurrency)
        scalar_sources["default_concurrency"] = "admin_db"
    else:
        default_concurrency = int(app_settings.eval_default_concurrency)
        scalar_sources["default_concurrency"] = "env"

    if row and row.max_cost_cny_per_run is not None:
        max_cost_cny_per_run = float(row.max_cost_cny_per_run)
        scalar_sources["max_cost_cny_per_run"] = "admin_db"
    else:
        max_cost_cny_per_run = float(app_settings.eval_max_cost_cny_per_run)
        scalar_sources["max_cost_cny_per_run"] = "env"

    if row and row.max_total_tokens_per_run is not None:
        max_total_tokens_per_run = int(row.max_total_tokens_per_run)
        scalar_sources["max_total_tokens_per_run"] = "admin_db"
    else:
        max_total_tokens_per_run = int(app_settings.eval_max_total_tokens_per_run)
        scalar_sources["max_total_tokens_per_run"] = "env"

    if row and row.trial_timeout_sec is not None:
        trial_timeout_sec = int(row.trial_timeout_sec)
        scalar_sources["trial_timeout_sec"] = "admin_db"
    else:
        trial_timeout_sec = int(app_settings.eval_trial_timeout_sec)
        scalar_sources["trial_timeout_sec"] = "env"

    if row and row.judge_timeout_sec is not None:
        judge_timeout_sec = int(row.judge_timeout_sec)
        scalar_sources["judge_timeout_sec"] = "admin_db"
    else:
        judge_timeout_sec = int(app_settings.eval_judge_timeout_sec)
        scalar_sources["judge_timeout_sec"] = "env"

    cand_provider, cand_mid = parse_eval_model_spec(default_candidate_model)
    judge_provider, judge_mid = parse_eval_model_spec(default_judge_model)
    agent_ready = (
        cand_provider in _EVAL_LLM_PROVIDERS
        and bool(cand_mid)
        and not _is_non_llm_media_model_id(cand_mid)
        and _provider_has_credentials(cand_provider, secrets, endpoints)
    )
    judge_ready = (
        judge_provider in _EVAL_LLM_PROVIDERS
        and bool(judge_mid)
        and not _is_non_llm_media_model_id(judge_mid)
        and _provider_has_credentials(judge_provider, secrets, endpoints)
    )

    return ResolvedEvalSettings(
        secrets=secrets,
        endpoints=endpoints,
        secret_sources=secret_sources,
        endpoint_sources=endpoint_sources,
        scalar_sources=scalar_sources,
        decryption_error_keys=decryption_error_keys,
        default_candidate_model=default_candidate_model,
        default_judge_model=default_judge_model,
        default_concurrency=default_concurrency,
        max_cost_cny_per_run=max_cost_cny_per_run,
        max_total_tokens_per_run=max_total_tokens_per_run,
        trial_timeout_sec=trial_timeout_sec,
        judge_timeout_sec=judge_timeout_sec,
        agent_ready=agent_ready,
        judge_ready=judge_ready,
        updated_by=row.updated_by if row else None,
        updated_at=row.updated_at if row else None,
    )


def build_public_eval_settings_view(resolved: ResolvedEvalSettings) -> dict[str, Any]:
    """Serialize resolved eval settings safely for UI/API consumers (masked secrets only)."""
    fields = {
        key: {
            "value": mask_secret(resolved.secrets.get(key, "")),
            "configured": bool(resolved.secrets.get(key)),
            "source": resolved.secret_sources.get(key, "unconfigured"),
            "decryption_error": key in resolved.decryption_error_keys,
        }
        for key in EVAL_SECRET_KEYS
    }
    endpoints = {
        key: {
            "value": resolved.endpoints.get(key, ""),
            "configured": bool(resolved.endpoints.get(key)),
            "source": resolved.endpoint_sources.get(key, "unconfigured"),
        }
        for key in EVAL_ENDPOINT_KEYS
    }
    return {
        "fields": fields,
        "endpoints": endpoints,
        "defaults": {
            "default_candidate_model": resolved.default_candidate_model,
            "default_judge_model": resolved.default_judge_model,
            "default_concurrency": resolved.default_concurrency,
            "max_cost_cny_per_run": resolved.max_cost_cny_per_run,
            "max_total_tokens_per_run": resolved.max_total_tokens_per_run,
            "trial_timeout_sec": resolved.trial_timeout_sec,
            "judge_timeout_sec": resolved.judge_timeout_sec,
        },
        "default_sources": dict(resolved.scalar_sources),
        "decryption_error_keys": list(resolved.decryption_error_keys),
        "agent_ready": resolved.agent_ready,
        "judge_ready": resolved.judge_ready,
        "updated_by": resolved.updated_by,
        "updated_at": resolved.updated_at.isoformat() if resolved.updated_at else None,
    }


def _parse_int_range(raw: Any, *, field_label: str, min_val: int, max_val: int) -> int:
    if isinstance(raw, bool):
        raise ValueError(f"{field_label} 必须为整数")
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            raise ValueError(f"{field_label} 必须为整数")
        val = int(raw)
    elif isinstance(raw, Decimal):
        if not raw.is_finite() or raw != int(raw):
            raise ValueError(f"{field_label} 必须为整数")
        val = int(raw)
    elif isinstance(raw, str):
        try:
            val = int(raw.strip())
        except ValueError as exc:
            raise ValueError(f"{field_label} 必须为整数") from exc
    else:
        raise ValueError(f"{field_label} 必须为整数")
    if val < min_val or val > max_val:
        raise ValueError(f"{field_label} 必须在 {min_val} 到 {max_val} 之间")
    return val


def _parse_decimal_range(
    raw: Any,
    *,
    field_label: str,
    min_exclusive: Decimal,
    max_inclusive: Decimal,
) -> Decimal:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, Decimal, str)):
        raise ValueError(f"{field_label} 必须为数值")
    try:
        val = Decimal(str(raw).strip() if isinstance(raw, str) else str(raw))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field_label} 必须为有效数值") from exc
    if not val.is_finite() or val <= min_exclusive or val > max_inclusive:
        raise ValueError(f"{field_label} 必须大于 {min_exclusive} 且不超过 {max_inclusive}")
    return val.quantize(Decimal("0.0001"))


async def update_eval_settings(
    db: AsyncSession,
    payload: dict[str, Any],
    *,
    updated_by: str,
    settings: Settings | None = None,
) -> ResolvedEvalSettings:
    """Apply a validated partial update to the singleton `eval_settings` row.

    Partial update semantics for secrets:
    - Omitted key or `None`: preserve existing stored ciphertext (even if undecryptable).
    - Masked placeholder (`is_masked_secret(val)`): ignore and preserve existing stored ciphertext.
    - Empty string `""`: delete DB override so resolution falls back to `.env`.
    - Non-empty plaintext: encrypt via Fernet and store.
    """
    app_settings = settings or get_settings()

    # 1. Validate & stage endpoint deltas asynchronously BEFORE acquiring DB row lock
    endpoint_ops: dict[str, str | None] = {}
    for key in EVAL_ENDPOINT_KEYS:
        if key not in payload or payload[key] is None:
            continue
        raw_val = payload[key]
        if not isinstance(raw_val, str):
            raise ValueError(f"端点配置 {key} 必须为字符串")
        raw_ep = raw_val.strip()
        if not raw_ep:
            endpoint_ops[key] = None
            continue
        if key == "eval_openai_base_url":
            clean_ep, _ = await validate_eval_endpoint_url_async(
                raw_ep, app_env=app_settings.app_env
            )
            endpoint_ops[key] = clean_ep
        elif key == "eval_dashscope_endpoint":
            clean_ep, _ = await _validate_eval_dashscope_endpoint_async(
                raw_ep, app_env=app_settings.app_env
            )
            endpoint_ops[key] = clean_ep

    # 2. Validate & stage scalar guardrails BEFORE mutating persistent state
    staged_scalars: dict[str, Any] = {}
    if "default_candidate_model" in payload:
        raw_val = payload["default_candidate_model"]
        if raw_val is None:
            staged_scalars["default_candidate_model"] = None
        else:
            if not isinstance(raw_val, str):
                raise ValueError("默认候选模型必须为字符串")
            staged_scalars["default_candidate_model"] = (
                None
                if raw_val.strip() == ""
                else _validate_model_spec_input(raw_val, field_label="默认候选模型")
            )

    if "default_judge_model" in payload:
        raw_val = payload["default_judge_model"]
        if raw_val is None:
            staged_scalars["default_judge_model"] = None
        else:
            if not isinstance(raw_val, str):
                raise ValueError("默认裁判模型必须为字符串")
            staged_scalars["default_judge_model"] = (
                None
                if raw_val.strip() == ""
                else _validate_model_spec_input(raw_val, field_label="默认裁判模型")
            )

    if "default_concurrency" in payload:
        raw_val = payload["default_concurrency"]
        staged_scalars["default_concurrency"] = (
            None
            if raw_val is None or raw_val == ""
            else _parse_int_range(raw_val, field_label="默认并发度", min_val=1, max_val=16)
        )

    if "max_cost_cny_per_run" in payload:
        raw_val = payload["max_cost_cny_per_run"]
        staged_scalars["max_cost_cny_per_run"] = (
            None
            if raw_val is None or raw_val == ""
            else _parse_decimal_range(
                raw_val,
                field_label="单次运行费用上限",
                min_exclusive=Decimal("0"),
                max_inclusive=Decimal("10000"),
            )
        )

    if "max_total_tokens_per_run" in payload:
        raw_val = payload["max_total_tokens_per_run"]
        staged_scalars["max_total_tokens_per_run"] = (
            None
            if raw_val is None or raw_val == ""
            else _parse_int_range(
                raw_val,
                field_label="单次运行 Token 上限",
                min_val=1_000,
                max_val=100_000_000,
            )
        )

    if "trial_timeout_sec" in payload:
        raw_val = payload["trial_timeout_sec"]
        staged_scalars["trial_timeout_sec"] = (
            None
            if raw_val is None or raw_val == ""
            else _parse_int_range(raw_val, field_label="单次 Trial 超时秒数", min_val=10, max_val=1800)
        )

    if "judge_timeout_sec" in payload:
        raw_val = payload["judge_timeout_sec"]
        staged_scalars["judge_timeout_sec"] = (
            None
            if raw_val is None or raw_val == ""
            else _parse_int_range(raw_val, field_label="裁判调用超时秒数", min_val=5, max_val=600)
        )

    # 3. Validate & stage secret operations (preserving omitted / masked / undecryptable entries verbatim)
    secret_ops: dict[str, str | None] = {}
    for key in EVAL_SECRET_KEYS:
        if key not in payload or payload[key] is None:
            continue
        raw_val = payload[key]
        if not isinstance(raw_val, str):
            raise ValueError(f"密钥配置 {key} 必须为字符串")
        raw_secret = raw_val.strip()
        if is_masked_secret(raw_secret):
            continue
        if not raw_secret:
            secret_ops[key] = None
        else:
            secret_ops[key] = encrypt_secret(raw_secret)

    # 4. Lock singleton row on PG (and gracefully retry concurrent first-insert races)
    is_pg = bool(db.bind is not None and getattr(db.bind.dialect, "name", "") == "postgresql")
    clean_updated_by = (updated_by or "").strip() or None
    for attempt in range(2):
        stmt = (
            select(EvalSettings)
            .where(EvalSettings.id == EVAL_SETTINGS_ROW_ID)
            .execution_options(populate_existing=True)
        )
        if is_pg:
            stmt = stmt.with_for_update()
        row = await db.scalar(stmt)
        created_new = row is None
        if row is None:
            row = EvalSettings(id=EVAL_SETTINGS_ROW_ID)

        staged_secrets = dict(row.encrypted_secrets_json or {})
        for s_key, s_val in secret_ops.items():
            if s_val is None:
                staged_secrets.pop(s_key, None)
            else:
                staged_secrets[s_key] = s_val

        staged_endpoints = dict(row.endpoints_json or {})
        for e_key, e_val in endpoint_ops.items():
            if e_val is None:
                staged_endpoints.pop(e_key, None)
            else:
                staged_endpoints[e_key] = e_val

        row.encrypted_secrets_json = staged_secrets
        row.endpoints_json = staged_endpoints
        flag_modified(row, "encrypted_secrets_json")
        flag_modified(row, "endpoints_json")

        for scalar_key, scalar_val in staged_scalars.items():
            setattr(row, scalar_key, scalar_val)

        row.updated_by = clean_updated_by
        db.add(row)
        try:
            await db.commit()
            await db.refresh(row)
            break
        except IntegrityError:
            await db.rollback()
            if not created_new or attempt >= 1:
                raise

    return await resolve_effective_eval_settings(db, settings=app_settings)


def _is_literal_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


class _PinnedIPAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    """AsyncHTTPTransport pinning a validated hostname to pre-resolved IPs (prevents DNS rebinding)."""

    def __init__(self, *, expected_host: str, pinned_ips: list[str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._expected_host = expected_host.strip().lower().rstrip(".")
        self._pinned_ips = list(dict.fromkeys(ip for ip in pinned_ips if ip))

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        req_host = (request.url.host or "").strip().lower().rstrip(".")
        if not self._pinned_ips or req_host != self._expected_host:
            return await super().handle_async_request(request)

        host_header = request.headers.get("host") or request.url.netloc.decode("ascii")
        headers = request.headers.copy()
        headers["host"] = host_header
        extensions = dict(request.extensions)
        if request.url.scheme == "https" and not _is_literal_ip(req_host):
            extensions["sni_hostname"] = req_host

        last_exc: Exception | None = None
        body_bytes = getattr(request, "_content", None)
        for idx, pinned_ip in enumerate(self._pinned_ips):
            pinned_url = request.url.copy_with(host=pinned_ip)
            req_kwargs: dict[str, Any] = {
                "method": request.method,
                "url": pinned_url,
                "headers": headers,
                "extensions": extensions,
            }
            if body_bytes is not None:
                req_kwargs["content"] = body_bytes
            else:
                req_kwargs["stream"] = request.stream
            pinned_req = httpx.Request(**req_kwargs)
            try:
                return await super().handle_async_request(pinned_req)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                last_exc = exc
                if body_bytes is None and idx == 0:
                    raise
                continue
        assert last_exc is not None
        raise last_exc


def _build_pinned_probe_client(
    base_url: str,
    pinned_ips: list[str] | None,
    *,
    timeout: float = 10.0,
) -> httpx.AsyncClient:
    parsed = urlparse(base_url)
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if hostname and pinned_ips and not _is_literal_ip(hostname):
        transport = _PinnedIPAsyncHTTPTransport(
            expected_host=hostname,
            pinned_ips=pinned_ips,
        )
        return httpx.AsyncClient(
            timeout=timeout,
            trust_env=False,
            follow_redirects=False,
            transport=transport,
        )
    return httpx.AsyncClient(
        timeout=timeout,
        trust_env=False,
        follow_redirects=False,
    )


async def _probe_provider_model(
    model_spec: str,
    *,
    secrets: dict[str, str],
    endpoints: dict[str, str],
    app_settings: Settings,
    prevalidated_endpoints: dict[str, tuple[str, list[str]]] | None = None,
) -> dict[str, Any]:
    provider, model_id = parse_eval_model_spec(model_spec)
    provider_label = provider or "unknown"

    def _result(ok: bool, latency_ms: int, error: str | None = None) -> dict[str, Any]:
        return {
            "ok": ok,
            "provider": provider_label,
            "model": model_spec,
            "latency_ms": latency_ms,
            "error": error,
        }

    if not provider or not model_id:
        return _result(False, 0, f"模型标识格式无效：{model_spec!r}")

    if provider == "deepseek":
        api_key = secrets.get("eval_deepseek_api_key", "").strip()
        if not api_key:
            return _result(False, 0, "未配置评测专用 DeepSeek API Key")
        from app.providers.deepseek.search import _deepseek_api_root

        base_url = _deepseek_api_root(app_settings.deepseek_base_url or "https://api.deepseek.com")
        headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
        t0 = time.perf_counter()
        used_balance_endpoint = True
        try:
            async with httpx.AsyncClient(
                timeout=10.0, trust_env=False, follow_redirects=False
            ) as client:
                resp = await client.get(f"{base_url}/user/balance", headers=headers)
                if resp.status_code in (404, 405):
                    used_balance_endpoint = False
                    resp = await client.get(f"{base_url}/models", headers=headers)
            latency_ms = int((time.perf_counter() - t0) * 1000)
        except httpx.TimeoutException:
            return _result(False, int((time.perf_counter() - t0) * 1000), "连接 DeepSeek 超时 (10s)")
        except httpx.HTTPError as exc:
            return _result(
                False,
                int((time.perf_counter() - t0) * 1000),
                f"连接 DeepSeek 失败 ({type(exc).__name__})",
            )

        if resp.status_code == 200:
            if used_balance_endpoint:
                try:
                    bal_body = resp.json()
                except ValueError:
                    bal_body = None
                if isinstance(bal_body, dict) and bal_body.get("is_available") is False:
                    return _result(
                        False,
                        latency_ms,
                        "DeepSeek 账户余额不足或当前不可用 (is_available=false)",
                    )
            return _result(True, latency_ms, None)
        if resp.status_code in (401, 403):
            return _result(False, latency_ms, f"DeepSeek API Key 无效或无权限 (HTTP {resp.status_code})")
        if 300 <= resp.status_code < 400:
            return _result(False, latency_ms, f"DeepSeek 端点返回重定向 (HTTP {resp.status_code})，已拒绝跟随")
        return _result(False, latency_ms, f"DeepSeek 连通性检测失败 (HTTP {resp.status_code})")

    if provider == "volcengine":
        api_key = secrets.get("eval_volcengine_ark_api_key", "").strip()
        if not api_key:
            return _result(False, 0, "未配置评测专用火山方舟 API Key")
        base_url = (
            app_settings.volcengine_ark_base_url or "https://ark.cn-beijing.volces.com/api/v3"
        ).strip().rstrip("/")
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        t0 = time.perf_counter()
        try:
            async with httpx.AsyncClient(
                timeout=10.0, trust_env=False, follow_redirects=False
            ) as client:
                resp = await client.post(
                    f"{base_url}/chat/completions",
                    headers=headers,
                    json={"model": model_id, "messages": []},
                )
            latency_ms = int((time.perf_counter() - t0) * 1000)
        except httpx.TimeoutException:
            return _result(False, int((time.perf_counter() - t0) * 1000), "连接火山方舟超时 (10s)")
        except httpx.HTTPError as exc:
            return _result(
                False,
                int((time.perf_counter() - t0) * 1000),
                f"连接火山方舟失败 ({type(exc).__name__})",
            )

        if 300 <= resp.status_code < 400:
            return _result(False, latency_ms, f"火山方舟端点返回重定向 (HTTP {resp.status_code})，已拒绝跟随")
        try:
            body = resp.json()
        except ValueError:
            body = {}
        status_val, detail = classify_ark_probe_response(resp.status_code, body)
        if status_val == "available":
            return _result(True, latency_ms, None)
        return _result(False, latency_ms, f"{detail} ({status_val})")

    if provider == "openai":
        api_key = secrets.get("eval_openai_api_key", "").strip()
        if not api_key:
            return _result(False, 0, "未配置评测专用 OpenAI / 兼容网关 API Key")
        custom_base = endpoints.get("eval_openai_base_url", "").strip()
        if custom_base:
            cached_ep = (
                prevalidated_endpoints.get(f"openai:{custom_base}")
                if prevalidated_endpoints
                else None
            )
            if cached_ep is not None:
                base_url, pinned_ips = cached_ep
            else:
                base_url, pinned_ips = await validate_eval_endpoint_url_async(
                    custom_base, app_env=app_settings.app_env
                )
        else:
            base_url, pinned_ips = DEFAULT_OPENAI_BASE_URL, []

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

        async def _chat_completion_probe(client: httpx.AsyncClient) -> httpx.Response:
            r = await client.post(
                f"{base_url}/chat/completions",
                headers=headers,
                json={
                    "model": model_id,
                    "messages": [{"role": "user", "content": "ping"}],
                    "max_tokens": 1,
                },
            )
            if r.status_code == 400 and "max_completion_tokens" in (r.text or "").lower():
                r = await client.post(
                    f"{base_url}/chat/completions",
                    headers=headers,
                    json={
                        "model": model_id,
                        "messages": [{"role": "user", "content": "ping"}],
                        "max_completion_tokens": 1,
                    },
                )
            return r

        t0 = time.perf_counter()
        missing_model_error: str | None = None
        try:
            async with _build_pinned_probe_client(base_url, pinned_ips, timeout=10.0) as client:
                resp = await client.get(f"{base_url}/models", headers=headers)
                if resp.status_code in (404, 405):
                    resp = await _chat_completion_probe(client)
                elif 200 <= resp.status_code < 300:
                    try:
                        models_body = resp.json()
                    except ValueError:
                        models_body = None
                    data_items = (
                        models_body.get("data")
                        if isinstance(models_body, dict)
                        and isinstance(models_body.get("data"), list)
                        else None
                    )
                    if data_items is not None:
                        listed_ids = {
                            str(item.get("id")).strip()
                            for item in data_items
                            if isinstance(item, dict) and item.get("id")
                        }
                        if listed_ids and model_id not in listed_ids:
                            missing_model_error = (
                                f"OpenAI 兼容端点可用模型列表中未找到指定模型 {model_id!r}"
                            )
                        elif not listed_ids or (
                            (urlparse(base_url).hostname or "").strip().lower().endswith("openrouter.ai")
                        ):
                            resp = await _chat_completion_probe(client)
                    else:
                        # /models returned 200 without standard OpenAI model list: verify auth & model via chat probe
                        resp = await _chat_completion_probe(client)
            latency_ms = int((time.perf_counter() - t0) * 1000)
        except httpx.TimeoutException:
            return _result(
                False, int((time.perf_counter() - t0) * 1000), "连接 OpenAI 兼容端点超时 (10s)"
            )
        except httpx.HTTPError as exc:
            return _result(
                False,
                int((time.perf_counter() - t0) * 1000),
                f"连接 OpenAI 兼容端点失败 ({type(exc).__name__})",
            )

        if missing_model_error is not None:
            return _result(False, latency_ms, missing_model_error)
        if 200 <= resp.status_code < 300:
            return _result(True, latency_ms, None)
        if resp.status_code in (401, 403):
            return _result(
                False, latency_ms, f"OpenAI 兼容 API Key 无效或无权限 (HTTP {resp.status_code})"
            )
        if 300 <= resp.status_code < 400:
            return _result(
                False,
                latency_ms,
                f"OpenAI 兼容端点返回重定向 (HTTP {resp.status_code})，已拒绝跟随",
            )
        return _result(False, latency_ms, f"OpenAI 兼容端点探测失败 (HTTP {resp.status_code})")

    if provider == "dashscope":
        api_key = secrets.get("eval_dashscope_api_key", "").strip()
        if not api_key:
            return _result(False, 0, "未配置评测专用阿里云百炼 API Key")
        endpoint = endpoints.get("eval_dashscope_endpoint", "").strip()
        if endpoint:
            cached_ep = (
                prevalidated_endpoints.get(f"dashscope:{endpoint}")
                if prevalidated_endpoints
                else None
            )
            if cached_ep is not None:
                validated_ep = cached_ep[0]
            else:
                validated_ep, _ = await _validate_eval_dashscope_endpoint_async(
                    endpoint, app_env=app_settings.app_env
                )
            t0 = time.perf_counter()
            res = await probe_dashscope_connection(api_key, validated_ep)
            latency_ms = int((time.perf_counter() - t0) * 1000)
            if res.get("ok"):
                return _result(True, latency_ms, None)
            return _result(
                False, latency_ms, str(res.get("detail") or "阿里云百炼连通性检测失败")
            )
        t0 = time.perf_counter()
        ok_audio, detail_audio = await probe_dashscope_audio_connection(api_key)
        latency_ms = int((time.perf_counter() - t0) * 1000)
        if ok_audio:
            return _result(True, latency_ms, None)
        return _result(False, latency_ms, detail_audio or "阿里云百炼连通性检测失败")

    if provider == "minimax":
        api_key = secrets.get("eval_minimax_api_key", "").strip()
        if not api_key:
            return _result(False, 0, "未配置评测专用 MiniMax API Key")
        t0 = time.perf_counter()
        res_mm = await probe_minimax_connection(api_key=api_key)
        latency_ms = int((time.perf_counter() - t0) * 1000)
        if res_mm.get("ok"):
            return _result(True, latency_ms, None)
        return _result(
            False, latency_ms, str(res_mm.get("detail") or "MiniMax 连通性检测失败")
        )

    return _result(False, 0, f"暂不支持对提供商 {provider!r} 执行评测连通性检测")


async def test_eval_settings_connectivity(
    db: AsyncSession,
    draft_overrides: dict[str, Any] | None = None,
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Merge optional unsaved draft overrides, enforce anti-SSRF validation, and probe candidate & judge."""
    app_settings = settings or get_settings()
    resolved = await resolve_effective_eval_settings(db, settings=app_settings)
    await release_readonly_tx(db)

    merged_secrets = dict(resolved.secrets)
    merged_endpoints = dict(resolved.endpoints)
    candidate_model = resolved.default_candidate_model
    judge_model = resolved.default_judge_model
    prevalidated_endpoints: dict[str, tuple[str, list[str]]] = {}

    if draft_overrides:
        for key in EVAL_SECRET_KEYS:
            if key not in draft_overrides or draft_overrides[key] is None:
                continue
            raw_item = draft_overrides[key]
            if not isinstance(raw_item, str):
                raise ValueError(f"密钥配置 {key} 必须为字符串")
            raw_val = raw_item.strip()
            if is_masked_secret(raw_val):
                continue
            if not raw_val:
                merged_secrets[key] = str(getattr(app_settings, key, "") or "").strip()
            else:
                merged_secrets[key] = raw_val

        # Validate draft endpoints ONCE asynchronously BEFORE any outbound HTTP request!
        for key in EVAL_ENDPOINT_KEYS:
            if key not in draft_overrides or draft_overrides[key] is None:
                continue
            raw_item = draft_overrides[key]
            if not isinstance(raw_item, str):
                raise ValueError(f"端点配置 {key} 必须为字符串")
            raw_ep = raw_item.strip()
            if not raw_ep:
                merged_endpoints[key] = str(getattr(app_settings, key, "") or "").strip()
            elif key == "eval_openai_base_url":
                clean_ep, ips = await validate_eval_endpoint_url_async(
                    raw_ep, app_env=app_settings.app_env
                )
                merged_endpoints[key] = clean_ep
                prevalidated_endpoints[f"openai:{clean_ep}"] = (clean_ep, ips)
            elif key == "eval_dashscope_endpoint":
                clean_ep, ips = await _validate_eval_dashscope_endpoint_async(
                    raw_ep, app_env=app_settings.app_env
                )
                merged_endpoints[key] = clean_ep
                prevalidated_endpoints[f"dashscope:{clean_ep}"] = (clean_ep, ips)

        for cand_key in ("default_candidate_model", "candidate_model", "candidate_model_spec"):
            if cand_key in draft_overrides and draft_overrides[cand_key] is not None:
                raw_cm = draft_overrides[cand_key]
                if not isinstance(raw_cm, str):
                    raise ValueError("候选模型配置必须为字符串")
                if raw_cm.strip():
                    candidate_model = raw_cm.strip()
                break

        for judge_key in ("default_judge_model", "judge_model", "judge_model_spec"):
            if judge_key in draft_overrides and draft_overrides[judge_key] is not None:
                raw_jm = draft_overrides[judge_key]
                if not isinstance(raw_jm, str):
                    raise ValueError("裁判模型配置必须为字符串")
                if raw_jm.strip():
                    judge_model = raw_jm.strip()
                break

    # Pre-validate any remaining unvalidated custom endpoints that will be probed ONCE before
    # launching concurrent probes (fail fast on SSRF with zero redundant DNS lookups).
    cand_provider, _ = parse_eval_model_spec(candidate_model)
    judge_provider, _ = parse_eval_model_spec(judge_model)
    if (
        "openai" in (cand_provider, judge_provider)
        and merged_secrets.get("eval_openai_api_key")
        and merged_endpoints.get("eval_openai_base_url")
    ):
        ep = merged_endpoints["eval_openai_base_url"].strip()
        if f"openai:{ep}" not in prevalidated_endpoints:
            clean_ep, ips = await validate_eval_endpoint_url_async(
                ep, app_env=app_settings.app_env
            )
            merged_endpoints["eval_openai_base_url"] = clean_ep
            prevalidated_endpoints[f"openai:{clean_ep}"] = (clean_ep, ips)
    if (
        "dashscope" in (cand_provider, judge_provider)
        and merged_endpoints.get("eval_dashscope_endpoint")
    ):
        ep = merged_endpoints["eval_dashscope_endpoint"].strip()
        if f"dashscope:{ep}" not in prevalidated_endpoints:
            clean_ep, ips = await _validate_eval_dashscope_endpoint_async(
                ep, app_env=app_settings.app_env
            )
            merged_endpoints["eval_dashscope_endpoint"] = clean_ep
            prevalidated_endpoints[f"dashscope:{clean_ep}"] = (clean_ep, ips)

    cand_res, judge_res = await asyncio.gather(
        _probe_provider_model(
            candidate_model,
            secrets=merged_secrets,
            endpoints=merged_endpoints,
            app_settings=app_settings,
            prevalidated_endpoints=prevalidated_endpoints,
        ),
        _probe_provider_model(
            judge_model,
            secrets=merged_secrets,
            endpoints=merged_endpoints,
            app_settings=app_settings,
            prevalidated_endpoints=prevalidated_endpoints,
        ),
    )
    return {
        "candidate": cand_res,
        "judge": judge_res,
    }
