"""Core application configuration with pluggable storage & multi-provider model routing."""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_ENV_FILE = Path(__file__).resolve().parents[3] / ".env"

_INSECURE_JWT_SECRETS: frozenset[str] = frozenset(
    {
        "lumen-dev-secret-change-in-production-32bytes",
        "change-this-secret-in-production-at-least-32-chars",
    }
)


class LocalPorts(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ROOT_ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    lumen_postgres_port: int = Field(5432, ge=1, le=65535)
    lumen_redis_port: int = Field(6379, ge=1, le=65535)
    lumen_api_port: int = Field(8000, ge=1, le=65535)
    lumen_web_port: int = Field(5173, ge=1, le=65535)

    @field_validator("lumen_postgres_port", "lumen_redis_port", "lumen_api_port", "lumen_web_port", mode="before")
    @classmethod
    def _decimal_port(cls, value):
        if isinstance(value, str) and not re.fullmatch(r"[1-9][0-9]{0,4}", value):
            raise ValueError("Use a decimal port without leading zeros.")
        return value

    def listeners(self) -> tuple[int, ...]:
        return self.lumen_postgres_port, self.lumen_redis_port, self.lumen_api_port, self.lumen_web_port

    @property
    def local_ready_url(self) -> str:
        return f"http://127.0.0.1:{self.lumen_api_port}/api/v1/ready"


class Settings(LocalPorts):
    # --- App ---
    app_name: str = "Lumen"
    app_env: Literal["development", "dev", "test", "local", "staging", "production"] = "development"
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])
    # Comma-separated trusted reverse proxy IPs/CIDRs (in addition to loopback 127.0.0.1, ::1)
    trusted_proxy_ips: str = ""

    # --- Auth (JWT) ---
    jwt_secret_key: str = "lumen-dev-secret-change-in-production-32bytes"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60 * 24 * 7
    bootstrap_admin_password: str = "admin"

    # --- Infrastructure ---
    database_url: str = "postgresql+asyncpg://lumen:lumen_dev_password@localhost:5432/lumen"
    redis_url: str = "redis://localhost:6379/0"
    arq_job_timeout_seconds: int = 2100
    timeline_max_concurrent_jobs: int = 2

    # --- Pluggable Object Storage ---
    storage_provider: Literal["local", "tos", "s3", "oss"] = "local"
    storage_local_root: str = "./data/storage"
    storage_public_base_url: str = "http://localhost:8000/static/storage"
    # Set True only when TOS/S3/OSS objects are private-read and require presigned GET /
    # server-side relay for external AI providers
    storage_private_bucket: bool = False

    # Volcengine TOS
    tos_access_key: str = ""
    tos_secret_key: str = ""
    tos_endpoint: str = "tos-cn-beijing.volces.com"
    tos_region: str = "cn-beijing"
    tos_bucket: str = ""
    tos_cdn_domain: str = ""

    # S3 / Cloudflare R2 / MinIO
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_endpoint_url: str = ""
    s3_region: str = "auto"
    s3_bucket: str = ""
    s3_cdn_domain: str = ""

    # Aliyun OSS
    oss_access_key_id: str = ""
    oss_access_key_secret: str = ""
    oss_endpoint: str = ""
    oss_bucket: str = ""
    oss_cdn_domain: str = ""

    # --- Multi-Provider Model Routing ("<provider>:<model_id>") ---
    default_agent_model: str = "deepseek:deepseek-flash"
    default_llm_model: str = "volcengine:doubao-seed-2-1-pro-260915"
    default_vlm_model: str = "volcengine:doubao-seed-2-1-pro-260915"
    default_audio_understanding_model: str = "volcengine:doubao-seed-2-1-lite-260915"
    default_image_model: str = "volcengine:doubao-seedream-5-5-261028"
    default_video_model: str = "volcengine:doubao-seedance-2-5-260628"
    default_audio_model: str = "volcengine:seed-audio-1.0"

    # Official DeepSeek API (Responses protocol — Agent base LLM)
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_stream_idle_timeout_sec: float = 300.0

    # --- Tier A Agent Context Compaction ---
    agent_precompact_tokens: int = 120_000
    agent_hard_compact_tokens: int = 160_000
    agent_keep_recent_tokens: int = 32_000

    # Volcengine Ark (arkruntime)
    volcengine_ark_api_key: str = ""
    volcengine_ark_base_url: str = "https://ark.cn-beijing.volces.com/api/v3"

    # Volcengine Doubao Voice (OpenSpeech: seed-audio-1.0, ICL 2.0 & SAUC 2.0 WebSocket ASR)
    volcengine_speech_api_key: str = ""
    volcengine_asr_resource_id: str = "volc.seedasr.sauc.duration"
    volcengine_speech_app_id: str = ""
    volcengine_speech_access_token: str = ""
    volcengine_icl_speaker_id: str = ""

    # Alibaba Cloud Bailian / DashScope (HappyWan video generation — workspace-specific endpoint)
    dashscope_api_key: str = ""
    dashscope_base_url: str = ""

    # MiniMax Open Platform (domestic direct endpoint)
    minimax_api_key: str = ""
    minimax_base_url: str = "https://api.minimaxi.com"

    # Kuaishou Kling Open Platform (domestic direct endpoint: single API Key or AK+SK HS256 JWT)
    kling_api_key: str = ""
    kling_access_key: str = ""
    kling_secret_key: str = ""
    kling_base_url: str = "https://api-beijing.klingai.com"

    # OpenAI / OpenAI-compatible external vendor
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"

    # --- Remote HTTP MCP Connectors (personal BYOK; HTTPS mandatory in staging/production) ---
    mcp_allow_insecure_http_in_dev: bool = False

    # --- Agent Evals & Spec Governance (dedicated eval credentials — isolated from user BYOK) ---
    eval_deepseek_api_key: str = ""
    eval_volcengine_ark_api_key: str = ""
    eval_volcengine_speech_api_key: str = ""
    eval_dashscope_api_key: str = ""
    eval_minimax_api_key: str = ""
    eval_kling_api_key: str = ""
    eval_kling_access_key: str = ""
    eval_kling_secret_key: str = ""
    eval_openai_api_key: str = ""
    eval_openai_base_url: str = ""
    eval_dashscope_endpoint: str = ""
    eval_default_candidate_model: str = "deepseek:deepseek-flash"
    eval_default_judge_model: str = "deepseek:deepseek-v4-pro"
    eval_default_concurrency: int = 4
    eval_max_cost_cny_per_run: float = 20.0
    eval_max_total_tokens_per_run: int = 2_000_000
    eval_trial_timeout_sec: int = 180
    eval_judge_timeout_sec: int = 60
    git_commit_sha: str = ""
    lumen_instance_id: str = ""

    @model_validator(mode="after")
    def _local_targets(self) -> Settings:
        # Existing installations keep their explicit DSNs and public media URLs.
        if self.app_env in {"development", "dev", "local"}:
            supplied = self.model_fields_set
            if "lumen_postgres_port" in supplied and "database_url" not in supplied:
                self.database_url = self.database_url.replace("localhost:5432", f"127.0.0.1:{self.lumen_postgres_port}")
            if "lumen_redis_port" in supplied and "redis_url" not in supplied:
                self.redis_url = f"redis://127.0.0.1:{self.lumen_redis_port}/0"
            if {"lumen_web_port", "lumen_api_port"} & supplied:
                origin = f"http://127.0.0.1:{self.lumen_web_port}"
                if "cors_origins" not in supplied:
                    self.cors_origins = [origin, f"http://localhost:{self.lumen_web_port}"]
                if "storage_public_base_url" not in supplied:
                    host = "127.0.0.1" if "lumen_web_port" in supplied else "localhost"
                    self.storage_public_base_url = f"http://{host}:{self.lumen_web_port}/static/storage"
        return self

    @model_validator(mode="after")
    def _validate_jwt_secret_in_non_dev(self) -> Settings:
        if self.app_env not in ("development", "dev", "test", "local"):
            secret = (self.jwt_secret_key or "").strip()
            if secret in _INSECURE_JWT_SECRETS:
                raise ValueError(
                    "jwt_secret_key must be changed from the default/template secret in non-dev environments"
                )
            if len(secret) < 32:
                raise ValueError("jwt_secret_key must be at least 32 characters in non-dev environments")
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
