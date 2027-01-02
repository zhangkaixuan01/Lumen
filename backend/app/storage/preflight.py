"""Validate only the selected storage backend. No network operations or bucket enumeration."""

from __future__ import annotations

import importlib
import re
from urllib.parse import urlsplit

from app.core.config import Settings
from app.core.installation import InstallationError
from app.storage.base import normalize_cdn_domain

# (module, install extra, required setting suffixes)
DRIVERS = {
    "tos": ("tos", "volcengine", ("access_key", "secret_key", "region", "bucket", "endpoint")),
    "s3": ("aioboto3", "s3", ("access_key", "secret_key", "region", "bucket")),
    "oss": ("oss2", "oss", ("access_key_id", "access_key_secret", "bucket", "endpoint")),
}


def valid_url(raw: str, *, scheme_optional: bool = False, path_allowed: bool = False) -> bool:
    if not raw or any(c.isspace() for c in raw) or "\\" in raw:
        return False
    try:
        u = urlsplit("https://" + raw if scheme_optional and "://" not in raw else raw)
        return bool(
            u.scheme in {"http", "https"}
            and u.hostname
            and u.port != 0
            and u.username is None
            and not u.query
            and not u.fragment
            and (path_allowed or not u.path.strip("/"))
        )
    except ValueError:
        return False


def storage_issues(settings: Settings) -> list[str]:
    driver = settings.storage_provider
    if driver == "local":
        return [] if valid_url(settings.storage_public_base_url, path_allowed=True) else ["STORAGE_PUBLIC_BASE_URL"]
    module, extra, required = DRIVERS[driver]
    issues = []
    for key in required:
        name = f"{driver}_{key}"
        value = getattr(settings, name)
        if (
            not value.strip()
            or value != value.strip()
            or (key in {"bucket", "region"} and not re.fullmatch(r"[\w.-]+", value))
        ):
            issues.append(name.upper())
    endpoint = f"{driver}_endpoint" if driver != "s3" else "s3_endpoint_url"
    raw = getattr(settings, endpoint)
    if raw and not valid_url(raw, scheme_optional=driver != "s3", path_allowed=driver == "s3"):
        issues.append(endpoint.upper())
    cdn = f"{driver}_cdn_domain"
    raw = getattr(settings, cdn)
    if raw and not valid_url(normalize_cdn_domain(raw), path_allowed=True):
        issues.append(cdn.upper())
    try:
        importlib.import_module(module)
    except Exception:
        issues.append(f"uv sync --locked --extra dev --extra {extra}")
    return list(dict.fromkeys(issues))


def require_cloud_storage(settings: Settings) -> None:
    if settings.storage_provider != "local" and (issues := storage_issues(settings)):
        raise InstallationError("Check storage configuration and SDK: " + ", ".join(issues))
