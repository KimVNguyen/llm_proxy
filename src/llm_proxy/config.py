"""Configuration contract and loader for llm-proxy."""

import ipaddress
import logging
from typing import Literal

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    """Runtime configuration for llm-proxy server and worker."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql://llm_proxy:llm_proxy_dev@127.0.0.1:5432/llm_proxy"
    llm_proxy_api_key: str = ""
    llm_proxy_encryption_key: str = ""
    llm_proxy_host: str = "0.0.0.0"
    llm_proxy_port: int = 8004
    boot_timeout_seconds: int = 120
    default_broadcast_ip: str = "192.168.1.255"
    idle_check_interval_seconds: int = 15
    lease_ttl_seconds: int = 60
    lease_heartbeat_seconds: int = 20
    worker_concurrency: int = 1
    stream_capture_max_bytes: int = 2 * 1024 * 1024
    request_log_retention_days: int = 30
    request_log_max_rows: int = 5000
    request_log_store_content: bool = True
    ui_mount_path: str = "/ui"
    ui_require_auth: bool = False
    ui_trusted_proxies: str = ""
    ui_allowed_users: str = ""
    allow_loopback_upstreams: bool = False
    ssh_identity_file: str = ""
    ssh_known_hosts_file: str = ""
    ssh_config_file: str = ""
    ssh_strict_host_key_checking: bool = True
    upstream_allowed_cidrs: str = (
        "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,fc00::/7"
    )
    max_request_body_bytes: int = 10 * 1024 * 1024
    max_ui_body_bytes: int = 10 * 1024 * 1024
    rate_limit_api_per_minute: int = 600
    rate_limit_ui_per_minute: int = 120
    mcp_allow_stdio: bool = False
    mcp_tool_timeout_seconds: float = 30.0
    mcp_max_tool_rounds: int = 5
    memory_embedding_model: str = ""
    memory_top_k: int = 5
    memory_max_chars: int = 8000
    notebook_smart_chunking_mode: Literal["auto", "manual", "off"] = "auto"
    notebook_chunking_model: str = ""
    notebook_smart_chunk_window_tokens: int = 4000
    notebook_full_context_max_tokens: int = 2000
    agent_workspace_root: str = ""
    agent_allow_terminal: bool = False
    agent_require_tool_approval: bool = True
    agent_command_guard_enabled: bool = True
    agent_command_guard_node: str = "bosgame"
    agent_command_guard_model: str = ""
    agent_command_timeout_seconds: float = 30.0
    upstream_read_timeout_seconds: float = 600.0
    agent_max_tool_rounds: int = 50
    agent_preserve_kv_prefix: bool = False
    agent_compaction_model: str = ""
    agent_approval_idle_timeout_seconds: int = 300
    sandbox_url: str = ""
    sandbox_auth_secret: str = ""
    browser_sandbox_url: str = ""
    browser_sandbox_auth_secret: str = ""
    agent_workspace_trust_preset: Literal["strict", "balanced", "autonomous"] = (
        "balanced"
    )
    agent_require_read_approval: bool = True
    web_search_provider: Literal["none", "duckduckgo", "searxng", "brave", "tavily"] = (
        "brave"
    )
    web_search_url: str = ""
    web_search_api_key: str = ""
    web_search_cache_ttl_seconds: int = 300
    web_search_cache_max_entries: int = 128

    @field_validator("llm_proxy_port")
    @classmethod
    def _validate_port(cls, value: int) -> int:
        if not 1 <= value <= 65535:
            raise ValueError("llm_proxy_port must be between 1 and 65535")
        return value

    @field_validator(
        "boot_timeout_seconds",
        "idle_check_interval_seconds",
        "lease_ttl_seconds",
        "lease_heartbeat_seconds",
        "worker_concurrency",
        "stream_capture_max_bytes",
        "request_log_retention_days",
        "request_log_max_rows",
        "max_request_body_bytes",
        "max_ui_body_bytes",
        "mcp_max_tool_rounds",
        "agent_max_tool_rounds",
        "agent_approval_idle_timeout_seconds",
        "memory_top_k",
        "memory_max_chars",
        "notebook_smart_chunk_window_tokens",
        "web_search_cache_ttl_seconds",
        "web_search_cache_max_entries",
    )
    @classmethod
    def _validate_positive_int(cls, value: int) -> int:
        if value < 1:
            raise ValueError("Timing, concurrency, and buffer settings must be >= 1")
        return value

    @field_validator(
        "mcp_tool_timeout_seconds",
        "agent_command_timeout_seconds",
        "upstream_read_timeout_seconds",
    )
    @classmethod
    def _validate_mcp_tool_timeout(cls, value: float) -> float:
        if value <= 0.0:
            raise ValueError("Tool timeout seconds must be > 0")
        return value

    @field_validator(
        "rate_limit_api_per_minute",
        "rate_limit_ui_per_minute",
        "notebook_full_context_max_tokens",
    )
    @classmethod
    def _validate_rate_limit(cls, value: int) -> int:
        if value < 0:
            raise ValueError("Rate limits must be >= 0 (0 disables limiting)")
        return value

    @field_validator("upstream_allowed_cidrs")
    @classmethod
    def _validate_upstream_cidrs(cls, value: str) -> str:
        for item in value.split(","):
            entry = item.strip()
            if entry:
                ipaddress.ip_network(entry, strict=False)
        return value

    def parsed_upstream_allowed_cidrs(
        self,
    ) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
        """Parse the comma-separated upstream address allowlist (empty = allow any public)."""
        return [
            ipaddress.ip_network(item.strip(), strict=False)
            for item in self.upstream_allowed_cidrs.split(",")
            if item.strip()
        ]

    @field_validator("ui_trusted_proxies")
    @classmethod
    def _validate_trusted_proxies(cls, value: str) -> str:
        for item in value.split(","):
            entry = item.strip()
            if entry:
                ipaddress.ip_network(entry, strict=False)
        return value

    def parsed_trusted_proxies(
        self,
    ) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
        """Parse comma-separated trusted reverse-proxy IPs/CIDRs."""
        networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        for item in self.ui_trusted_proxies.split(","):
            entry = item.strip()
            if entry:
                networks.append(ipaddress.ip_network(entry, strict=False))
        return networks

    def parsed_allowed_users(self) -> frozenset[str]:
        """Parse comma-separated lowercase allowed UI usernames/emails."""
        return frozenset(
            item.strip().lower()
            for item in self.ui_allowed_users.split(",")
            if item.strip()
        )

    @model_validator(mode="after")
    def _validate_lease_timing(self) -> "Settings":
        if self.lease_heartbeat_seconds >= self.lease_ttl_seconds:
            raise ValueError(
                "lease_heartbeat_seconds must be less than lease_ttl_seconds"
            )
        return self

    @model_validator(mode="after")
    def _validate_ui_auth_has_a_way_in(self) -> "Settings":
        if (
            self.ui_require_auth
            and not self.llm_proxy_api_key.strip()
            and not self.ui_trusted_proxies.strip()
        ):
            raise ValueError(
                "ui_require_auth=true needs LLM_PROXY_API_KEY and/or UI_TRUSTED_PROXIES "
                "so the UI remains reachable"
            )
        return self

    @model_validator(mode="after")
    def _reject_placeholder_secrets(self) -> "Settings":
        for field_val in (self.llm_proxy_api_key, self.llm_proxy_encryption_key):
            if field_val.strip().lower().startswith("change-me"):
                raise ValueError(
                    "Placeholder 'change-me*' secret is not allowed; generate a strong random value."
                )
        return self

    def security_warnings(self) -> list[str]:
        """Return non-fatal warnings for weak defaults or missing secrets."""
        warnings: list[str] = []
        if ":llm_proxy_dev@" in self.database_url:
            warnings.append(
                "DATABASE_URL uses the default development password (llm_proxy_dev)."
            )
        if not self.llm_proxy_api_key.strip():
            warnings.append(
                "LLM_PROXY_API_KEY is empty; /api and /v1 endpoints are disabled."
            )
        if not self.llm_proxy_encryption_key.strip():
            warnings.append(
                "LLM_PROXY_ENCRYPTION_KEY is empty; server and worker will not share "
                "persistent instance API-key encryption."
            )
        return warnings


def load_settings() -> Settings:
    """Load and validate application settings from environment variables."""
    settings = Settings()
    for warning in settings.security_warnings():
        logger.warning("Security configuration notice: %s", warning)
    return settings
