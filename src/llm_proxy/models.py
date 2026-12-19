"""Domain models, exception hierarchy, and shared normalization helpers."""

import hashlib
import ipaddress
import logging
import re
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import unquote, urlparse
from uuid import UUID

from pydantic import BaseModel, Field, ValidationError, field_validator

_HEX_MAC_RE = re.compile(r"^[0-9a-f]{12}$")
_HOSTNAME_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
logger = logging.getLogger(__name__)
_MODEL_FILE_EXTS = (
    ".gguf",
    ".ggml",
    ".safetensors",
    ".bin",
    ".pt",
    ".pth",
    ".onnx",
    ".mlx",
)


def normalize_mac(mac: str) -> str:
    """Validate and normalize a MAC address to lowercase colon-separated hex."""
    cleaned = mac.strip().lower().replace(":", "").replace("-", "")
    if not _HEX_MAC_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid MAC address: {mac!r}")
    if cleaned in {"000000000000", "ffffffffffff"}:
        raise ValueError(f"Sentinel MAC address is not allowed: {mac!r}")
    return ":".join(cleaned[i : i + 2] for i in range(0, 12, 2))


def compute_seconds_until_idle(
    active_leases: int,
    last_activity_at: datetime,
    idle_seconds: int,
    now: datetime | None = None,
) -> float | None:
    """Return remaining seconds before idle shutdown, or None if leases are active."""
    if active_leases > 0:
        return None
    resolved_now = now if now is not None else datetime.now(UTC)
    elapsed = (resolved_now - last_activity_at).total_seconds()
    return max(0.0, float(idle_seconds) - elapsed)


def is_filesystem_model_path(raw: str) -> bool:
    """Return True when a model identifier looks like a local filesystem path."""
    text = str(raw or "").strip()
    if not text:
        return False
    if text.startswith(("/", "~/", "./", "../")):
        return True
    if _WINDOWS_DRIVE_RE.match(text) or "\\" in text:
        return True
    return "/" in text and text.lower().endswith(_MODEL_FILE_EXTS)


def sanitize_model_name(raw: str) -> str:
    """Strip directory prefixes and .gguf/.ggml extensions from filesystem model IDs."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if is_filesystem_model_path(text):
        segments = [seg for seg in re.split(r"[/\\]+", text) if seg]
        if segments:
            text = segments[-1].strip()
    lowered = text.lower()
    for ext in (".gguf", ".ggml"):
        if lowered.endswith(ext) and len(text) > len(ext):
            text = text[: -len(ext)]
            break
    return text


_URL_RE = re.compile(r"https?://[^\s'\"`<>()\[\]{}]+[^\s'\"`,.;:)\]}<>]")
_IPV4_PORT_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?\b")
_UNIX_PATH_RE = re.compile(r"(?<![:/\w])(?:/|~/|\./|\.\./)[^\s'\"`,;:)\]}]+")
_WIN_PATH_RE = re.compile(r"\b[A-Za-z]:\\[^\s'\"`,;:)\]}]+")


def sanitize_error_text(raw: str) -> str:
    """Scrub upstream URLs, IPs, and filesystem paths from error strings."""
    text = str(raw or "")
    if not text:
        return ""

    text = _URL_RE.sub("<upstream-url>", text)
    text = _IPV4_PORT_RE.sub("<redacted-ip>", text)

    def _basename(match: re.Match[str]) -> str:
        path_str = match.group(0)
        parts = [p for p in re.split(r"[/\\]+", path_str) if p]
        return parts[-1] if parts else path_str

    text = _WIN_PATH_RE.sub(_basename, text)
    return _UNIX_PATH_RE.sub(_basename, text)


def public_error_message(
    exc: Exception,
    *,
    fallback: str = "An unexpected error occurred",
) -> str:
    """Return a safe, client-facing error message without internal hosts or paths."""
    if isinstance(exc, SecretDecryptionError):
        return "Stored upstream credentials could not be decrypted."
    if isinstance(exc, (LLMProxyError, ValueError, ValidationError)):
        return sanitize_error_text(str(exc))
    mro_names = {cls.__name__ for cls in type(exc).__mro__}
    if "TimeoutException" in mro_names:
        return "Upstream request timed out"
    if "HTTPError" in mro_names:
        return "Upstream service unavailable"
    return fallback


def normalize_instance_model_catalog(
    models: list[str],
    model_context_lengths: dict[str, int] | None = None,
    model_upstream_ids: dict[str, str] | None = None,
) -> tuple[list[str], dict[str, int], dict[str, str]]:
    """Sanitize model lists, context-length maps, and private upstream ID mappings."""
    cleaned: list[str] = []
    upstream_clean: dict[str, str] = {}
    seen: set[str] = set()
    raw_to_clean: dict[str, str] = {}
    for raw_m in models:
        raw_str = str(raw_m).strip()
        clean_m = sanitize_model_name(raw_str)
        if not clean_m:
            continue
        existing_raw = upstream_clean.get(clean_m)
        if clean_m in seen and existing_raw != raw_str:
            suffix = hashlib.sha1(raw_str.encode("utf-8")).hexdigest()[:4]
            disambiguated = f"{clean_m}~{suffix}"
            logger.warning(
                "Sanitized model name collision for %r -> %r; using %r",
                raw_str,
                clean_m,
                disambiguated,
            )
            clean_m = disambiguated
        if clean_m not in seen:
            seen.add(clean_m)
            cleaned.append(clean_m)
        raw_to_clean[raw_str] = clean_m
        if clean_m != raw_str and clean_m not in upstream_clean:
            upstream_clean[clean_m] = raw_str

    for k, v in (model_upstream_ids or {}).items():
        raw_k = str(k).strip()
        clean_k = raw_to_clean.get(raw_k) or sanitize_model_name(raw_k)
        raw_v = str(v).strip()
        if clean_k and raw_v and clean_k != raw_v:
            upstream_clean[clean_k] = raw_v

    ctx_clean: dict[str, int] = {}
    for k, v in (model_context_lengths or {}).items():
        raw_k = str(k).strip()
        clean_k = raw_to_clean.get(raw_k) or sanitize_model_name(raw_k)
        if clean_k and not isinstance(v, bool) and isinstance(v, int) and v > 0:
            ctx_clean[clean_k] = v

    return cleaned, ctx_clean, upstream_clean


def _has_control_or_whitespace(text: str) -> bool:
    return any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in text)


def validate_host_input(raw_host: str) -> str:
    """Validate a hostname or IPv4 address for safe use in ping, WoL, and SSH."""
    cleaned = str(raw_host or "").strip()
    if not cleaned or len(cleaned) > 253 or cleaned.startswith("-"):
        raise ValueError(f"Invalid host name or IPv4 address: {raw_host!r}")
    if _has_control_or_whitespace(cleaned) or any(ch in cleaned for ch in "@/\\:"):
        raise ValueError(f"Invalid characters in host: {raw_host!r}")
    try:
        ipaddress.IPv4Address(cleaned)
        return cleaned
    except ValueError:
        pass
    if not _HOSTNAME_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid host name or IPv4 address: {raw_host!r}")
    return cleaned


def validate_broadcast_ip(raw_ip: str) -> str:
    """Validate a WoL IPv4 broadcast address."""
    cleaned = str(raw_ip or "").strip()
    try:
        addr = ipaddress.IPv4Address(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"broadcast_ip must be a valid IPv4 address: {raw_ip!r}"
        ) from exc
    return str(addr)


def validate_health_path(raw_path: str) -> str:
    """Validate an upstream HTTP health check path without traversal or redirects."""
    cleaned = str(raw_path or "").strip() or "/health"
    if not cleaned.startswith("/"):
        raise ValueError("health_path must start with '/'")
    for variant in (cleaned, unquote(cleaned), unquote(unquote(cleaned))):
        if _has_control_or_whitespace(variant):
            raise ValueError(
                "health_path cannot contain whitespace or control characters"
            )
        if (
            variant.startswith("//")
            or "//" in variant
            or "\\" in variant
            or "@" in variant
            or ".." in variant
        ):
            raise ValueError("health_path contains invalid path sequences")
    return cleaned


def validate_proxy_subpath(raw_path: str, *, require_v1_prefix: bool = False) -> str:
    """Validate an OpenAI proxy or batch path against traversal and authority escapes."""
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        raise ValueError("Proxy path cannot be empty")
    for variant in (cleaned, unquote(cleaned), unquote(unquote(cleaned))):
        if _has_control_or_whitespace(variant):
            raise ValueError(
                "Proxy path cannot contain whitespace or control characters"
            )
        if (
            "\\" in variant
            or "@" in variant
            or "//" in variant
            or "://" in variant
            or ".." in variant
        ):
            raise ValueError(
                "Proxy path contains invalid traversal or authority sequences"
            )
        for seg in variant.split("/"):
            if seg in {".", ".."}:
                raise ValueError("Proxy path cannot contain '.' or '..' segments")
    if require_v1_prefix:
        normalized = cleaned.split("?", 1)[0]
        if not normalized.startswith("/v1/") or len(normalized) <= 4:
            raise ValueError("path must start with /v1/ followed by an endpoint path")
        return cleaned
    trimmed = cleaned.lstrip("/")
    if not trimmed:
        raise ValueError("Proxy subpath after /v1/ cannot be empty")
    return trimmed


def validate_http_url(
    raw_url: str,
    *,
    allow_empty: bool = False,
    allow_loopback: bool = False,
) -> None:
    """Ensure a configured base URL uses http(s), valid host/port, and non-SSRF targets."""
    cleaned = str(raw_url or "").strip()
    if allow_empty and not cleaned:
        return
    if _has_control_or_whitespace(cleaned):
        raise ValueError(
            "llm_base_url must not contain whitespace or control characters"
        )
    parsed = urlparse(cleaned)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or not parsed.hostname
    ):
        raise ValueError("llm_base_url must be a valid http(s) URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("llm_base_url must not include embedded credentials")
    if parsed.port is not None and not 1 <= parsed.port <= 65535:
        raise ValueError("llm_base_url port must be between 1 and 65535")

    hostname = parsed.hostname.lower().rstrip(".")
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        if not _HOSTNAME_RE.fullmatch(hostname):
            raise ValueError("llm_base_url has an invalid host name") from None
        if not allow_loopback and (
            hostname == "localhost" or hostname.endswith(".localhost")
        ):
            raise ValueError("Loopback llm_base_url hosts are disabled")
        return

    if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        raise ValueError(
            "Link-local, unspecified, or multicast llm_base_url IPs are not allowed"
        )
    if ip.is_loopback and not allow_loopback:
        raise ValueError("Loopback llm_base_url IPs are disabled")


def validate_node_upsert_request(
    payload: "NodeUpsertRequest",
    *,
    allow_loopback: bool = False,
) -> None:
    """Validate GPU node configuration bounds, host/broadcast safety, and URL format."""
    validate_host_input(payload.host)
    validate_broadcast_ip(payload.broadcast_ip)
    validate_health_path(payload.health_path)
    validate_http_url(
        payload.llm_base_url,
        allow_empty=True,
        allow_loopback=allow_loopback,
    )
    if payload.max_active < 1:
        raise ValueError("max_active must be >= 1")
    if payload.max_queued < 0:
        raise ValueError("max_queued must be >= 0")
    if payload.idle_seconds < 1:
        raise ValueError("idle_seconds must be >= 1")
    if not 1 <= payload.wol_port <= 65535:
        raise ValueError("wol_port must be between 1 and 65535")


def validate_instance_upsert_request(
    payload: "InstanceUpsertRequest",
    *,
    allow_loopback: bool = False,
) -> None:
    """Validate LLM server instance configuration bounds, health_path, and URL format."""
    validate_http_url(
        payload.llm_base_url,
        allow_empty=False,
        allow_loopback=allow_loopback,
    )
    validate_health_path(payload.health_path)
    if payload.max_active < 1:
        raise ValueError("max_active must be >= 1")
    if payload.max_queued < 0:
        raise ValueError("max_queued must be >= 0")


class LLMProxyError(Exception):
    """Base exception for llm-proxy domain errors."""


class NodeNotFoundError(LLMProxyError):
    """Raised when a requested GPU node does not exist."""


class InstanceNotFoundError(LLMProxyError):
    """Raised when a requested LLM instance does not exist."""


class ModelNotFoundError(LLMProxyError):
    """Raised when a requested model is not served by any enabled instance."""


class McpServerNotFoundError(LLMProxyError):
    """Raised when a requested MCP server does not exist."""


class NotebookNotFoundError(LLMProxyError):
    """Raised when a requested Notebook does not exist."""


class NotebookSourceNotFoundError(LLMProxyError):
    """Raised when a requested Notebook source does not exist."""


class NotebookNoteNotFoundError(LLMProxyError):
    """Raised when a requested Notebook note does not exist."""


class ConversationNotFoundError(LLMProxyError):
    """Raised when a requested chat conversation does not exist."""


class NoNodesConfiguredError(LLMProxyError):
    """Raised when no GPU nodes are registered."""


class MacDiscoveryError(LLMProxyError):
    """Raised when a node's MAC address cannot be resolved via ARP."""


class NodeBootTimeoutError(LLMProxyError):
    """Raised when a woken GPU node fails to become healthy before timeout."""


class QueueFullError(LLMProxyError):
    """Raised when a node's bounded waiting queue is at capacity."""


class ActiveLeaseError(LLMProxyError):
    """Raised when an operation cannot proceed while active leases exist."""


class SecretDecryptionError(LLMProxyError):
    """Raised when an encrypted stored secret cannot be decrypted."""


class NodeUpsertRequest(BaseModel):
    """Payload for creating or updating a managed GPU node."""

    host: str
    mac_address: str | None = None
    broadcast_ip: str = "192.168.1.255"
    wol_port: int = 9
    llm_base_url: str = ""
    health_path: str = "/health"
    max_active: int = 1
    max_queued: int = 8
    idle_seconds: int = 900


class InstanceUpsertRequest(BaseModel):
    """Payload for creating or updating an LLM server instance on a GPU node."""

    node_name: str
    model_name: str = ""
    llm_base_url: str
    health_path: str = "/health"
    max_active: int = 1
    max_queued: int = 8
    enabled: bool = True
    api_key: str | None = None


class InstanceRecord(BaseModel):
    """Persisted LLM server instance associated with a single GPU node."""

    instance_name: str
    node_name: str
    model_name: str = ""
    models: list[str] = Field(default_factory=list)
    model_context_lengths: dict[str, int] = Field(default_factory=dict)
    model_modalities: dict[str, list[str]] = Field(default_factory=dict)
    llm_base_url: str
    health_path: str = "/health"
    max_active: int = 1
    max_queued: int = 8
    enabled: bool = True
    has_api_key: bool = False
    updated_at: datetime

    def supports_vision(self, model_name: str) -> bool:
        """Return True if the sanitized model advertises image input modality."""
        clean = sanitize_model_name(model_name)
        modalities = self.model_modalities.get(clean) or self.model_modalities.get(
            model_name, []
        )
        return any(m.strip().lower() == "image" for m in modalities)


class NodeRecord(BaseModel):
    """Persisted GPU node configuration and activity state."""

    node_name: str
    host: str
    mac_address: str
    broadcast_ip: str
    wol_port: int
    llm_base_url: str
    health_path: str
    max_active: int
    max_queued: int
    idle_seconds: int
    last_activity_at: datetime
    updated_at: datetime


class NodeStatusResponse(BaseModel):
    """Live status and lease telemetry for a managed GPU node."""

    node_name: str
    online: bool
    llm_healthy: bool
    active_leases: int
    last_activity_at: datetime
    idle_seconds: int
    seconds_until_idle_shutdown: float | None = None


class NodeLease(BaseModel):
    """Database-backed activity lease preventing premature idle shutdown."""

    lease_id: UUID
    node_name: str
    owner: str
    request_id: int | None = None
    expires_at: datetime


class RequestRecord(BaseModel):
    """Logged real-time or batch LLM request and response."""

    id: int
    node_name: str
    instance_name: str = ""
    path: str
    model: str = ""
    stream: bool = False
    status: str
    request_json: dict[str, Any] = Field(default_factory=dict)
    response_json: dict[str, Any] | None = None
    assembled_text: str | None = None
    error: str | None = None
    job_id: int | None = None
    created_at: datetime
    completed_at: datetime | None = None


class BatchJobCreateRequest(BaseModel):
    """Request body for enqueuing a durable Procrastinate batch LLM job."""

    node: str | None = None
    path: str = "/v1/chat/completions"
    payload: dict[str, Any]


class BatchJobCreateResponse(BaseModel):
    """Response returned when a batch LLM job is enqueued."""

    job_id: int
    request_id: int
    node: str
    status: Literal["queued"]


class BatchJobStatusResponse(BaseModel):
    """Polling response for a batch LLM job."""

    job_id: int
    request_id: int
    node: str
    path: str
    status: Literal["queued", "running", "completed", "failed"]
    response_json: dict[str, Any] | None = None
    error: str | None = None
    created_at: datetime
    completed_at: datetime | None = None


class SessionCreateRequest(BaseModel):
    """Request body for starting an interactive session lease."""

    owner: str = Field(min_length=1, max_length=64)
    node: str | None = None
    ttl_seconds: int = Field(default=300, ge=10, le=86400)


class SessionHeartbeatRequest(BaseModel):
    """Optional payload for renewing an active session lease."""

    ttl_seconds: int = Field(default=300, ge=10, le=86400)


class SessionResponse(BaseModel):
    """Active session lease metadata."""

    session_id: UUID
    node_name: str
    owner: str
    expires_at: datetime


class ChatConversation(BaseModel):
    """Persisted multi-turn chat conversation metadata and harness settings."""

    id: int
    title: str = "New Chat"
    model: str = ""
    system_prompt: str = ""
    temperature: float = 0.7
    summary: str = ""
    summary_through_message_id: int = 0
    notebook_id: int | None = None
    workspace_id: int | None = None
    created_at: datetime
    updated_at: datetime


class ChatMessage(BaseModel):
    """Persisted single turn inside a chat conversation."""

    id: int
    conversation_id: int
    role: Literal["system", "user", "assistant"]
    content: str
    reasoning: str = ""
    status: str = "completed"
    model: str = ""
    node_name: str = ""
    created_at: datetime
    segments: list[dict[str, str]] = Field(default_factory=list)
    metrics_text: str = ""


def format_conversation_markdown(
    conv: ChatConversation,
    messages: list[ChatMessage],
    *,
    include_reasoning: bool = True,
) -> str:
    """Render a conversation and its messages as structured Markdown."""
    lines = [f"# {conv.title}", ""]
    if conv.model:
        lines.append(f"- **Model:** `{conv.model}`")
    lines.append(f"- **Temperature:** {conv.temperature}")
    if conv.system_prompt.strip():
        lines.extend(["", "## System Prompt", "", conv.system_prompt.strip()])
    for msg in messages:
        role_label = "User" if msg.role == "user" else "Assistant"
        meta = f" ({msg.model})" if msg.model and msg.role == "assistant" else ""
        lines.extend(["", f"## {role_label}{meta}", ""])
        if include_reasoning and msg.reasoning.strip():
            lines.extend(
                [
                    "<details>",
                    "<summary>Reasoning</summary>",
                    "",
                    msg.reasoning.strip(),
                    "",
                    "</details>",
                    "",
                ]
            )
        lines.append(msg.content)
    return "\n".join(lines) + "\n"


class AuditLogEntry(BaseModel):
    """Persisted security audit trail entry for administrative/power actions."""

    id: int
    actor: str
    action: str
    target: str = ""
    detail: str = ""
    created_at: datetime


McpTransport = Literal["streamable_http", "sse", "stdio"]

_STDIO_COMMAND_RE = re.compile(r"^[a-zA-Z0-9._/@:+-]+$")
_STDIO_ARG_FORBIDDEN_RE = re.compile(r"[;&|`$><\r\n\x00]")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FORBIDDEN_STDIO_ENV_EXACT = frozenset({"DATABASE_URL", "HOME", "PYTHONPATH"})
_FORBIDDEN_STDIO_ENV_PREFIXES = ("LLM_PROXY_", "POSTGRES_", "SSH_", "AWS_", "LD_")


def is_forbidden_stdio_env_key(key: str) -> bool:
    """Return True if an environment variable name exposes proxy, DB, or loader internals."""
    upper = key.strip().upper()
    return upper in _FORBIDDEN_STDIO_ENV_EXACT or upper.startswith(
        _FORBIDDEN_STDIO_ENV_PREFIXES
    )


class McpServerUpsertRequest(BaseModel):
    """Payload for creating or updating a configured MCP tool server."""

    transport: McpTransport = "streamable_http"
    base_url: str = ""
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env_keys: list[str] = Field(default_factory=list)
    enabled: bool = True
    allowed_tools: list[str] = Field(default_factory=list)
    api_key: str | None = None


class McpServerRecord(BaseModel):
    """Persisted MCP server configuration and cached tool schemas."""

    server_name: str
    transport: McpTransport
    base_url: str = ""
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env_keys: list[str] = Field(default_factory=list)
    enabled: bool = True
    allowed_tools: list[str] = Field(default_factory=list)
    cached_tools: list[dict[str, Any]] = Field(default_factory=list)
    last_synced_at: datetime | None = None
    has_api_key: bool = False
    updated_at: datetime


def validate_mcp_server_upsert_request(
    payload: McpServerUpsertRequest,
    *,
    allow_loopback: bool = False,
) -> None:
    """Validate MCP server transport target, stdio command/args/env_keys, and tool names."""
    if payload.transport in {"streamable_http", "sse"}:
        validate_http_url(
            payload.base_url,
            allow_empty=False,
            allow_loopback=allow_loopback,
        )
    elif payload.transport == "stdio":
        command = payload.command.strip()
        if not command or not _STDIO_COMMAND_RE.fullmatch(command) or ".." in command:
            raise ValueError(
                "stdio command must be a single executable name or path without spaces or shell operators"
            )
        for arg in payload.args:
            if _STDIO_ARG_FORBIDDEN_RE.search(arg):
                raise ValueError(
                    "stdio args must not contain shell metacharacters or control characters"
                )
        for key in payload.env_keys:
            if not _ENV_KEY_RE.fullmatch(key):
                raise ValueError(
                    "env_keys entries must be valid environment variable names"
                )
            if is_forbidden_stdio_env_key(key):
                raise ValueError(
                    f"env_keys entry '{key}' is reserved and cannot be exposed"
                )
    for tool_name in payload.allowed_tools:
        if not tool_name.strip() or _has_control_or_whitespace(tool_name):
            raise ValueError(
                "allowed_tools entries must be non-empty without whitespace"
            )


NotebookSourceType = Literal["text", "markdown", "pdf"]
NotebookNoteType = Literal["note", "summary", "faq", "briefing"]
NotebookChunkingMode = Literal["structural", "llm_logical"]
NotebookIndexingStatus = Literal["ready_fast", "refining", "ready_smart", "failed"]


class NotebookUpsertRequest(BaseModel):
    """Payload for creating or updating a NotebookLM-style workspace."""

    title: str
    description: str = ""

    @field_validator("title")
    @classmethod
    def _validate_title(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Notebook title cannot be empty")
        return cleaned[:120]


class NotebookRecord(BaseModel):
    """Persisted Notebook workspace with source and note counts."""

    id: int
    title: str
    description: str = ""
    source_count: int = 0
    note_count: int = 0
    created_at: datetime
    updated_at: datetime


class NotebookSourceCreateRequest(BaseModel):
    """Payload for adding a text, Markdown, or PDF-extracted source to a Notebook."""

    title: str
    content: str
    source_type: NotebookSourceType = "text"
    enabled: bool = True
    origin_conversation_id: int | None = None

    @field_validator("title", "content")
    @classmethod
    def _validate_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Source title and content cannot be empty")
        return cleaned


class NotebookSourceToggleRequest(BaseModel):
    """Payload for toggling or modifying a source inside a Notebook."""

    enabled: bool | None = None
    title: str | None = None
    content: str | None = None

    @field_validator("title", "content")
    @classmethod
    def _validate_optional_non_empty(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Source title and content cannot be empty")
        return cleaned

    @field_validator("title")
    @classmethod
    def _cap_title(cls, value: str | None) -> str | None:
        return value[:120] if value is not None else None


class NotebookSourceRecord(BaseModel):
    """Persisted source document belonging to a Notebook."""

    id: int
    notebook_id: int
    title: str
    source_type: NotebookSourceType = "text"
    content: str
    enabled: bool = True
    chunk_count: int = 0
    content_sha256: str = ""
    token_count: int = 0
    chunking_mode: NotebookChunkingMode = "structural"
    indexing_status: NotebookIndexingStatus = "ready_fast"
    origin_conversation_id: int | None = None
    created_at: datetime


class NotebookChunkInput(BaseModel):
    """Input chunk payload used when replacing chunks for a Notebook source."""

    title: str
    content: str
    context_summary: str = ""
    heading_path: str = ""
    token_count: int = 0
    start_char: int = 0
    end_char: int = 0


class NotebookChunkRecord(BaseModel):
    """Indexed RAG chunk extracted from a Notebook source."""

    id: int
    notebook_id: int
    source_id: int
    chunk_index: int
    title: str
    content: str
    context_summary: str = ""
    heading_path: str = ""
    token_count: int = 0
    start_char: int = 0
    end_char: int = 0
    embedding: list[float] | None = None


class NotebookNoteCreateRequest(BaseModel):
    """Payload for saving or pinning a note or generated briefing in a Notebook."""

    title: str
    content: str
    note_type: NotebookNoteType = "note"

    @field_validator("title", "content")
    @classmethod
    def _validate_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Note title and content cannot be empty")
        return cleaned


class NotebookNoteRecord(BaseModel):
    """Persisted note or studio briefing saved inside a Notebook."""

    id: int
    notebook_id: int
    title: str
    content: str
    note_type: NotebookNoteType = "note"
    created_at: datetime


class QueueSummary(BaseModel):
    """Aggregate Procrastinate job counts and active worker status per queue."""

    queue_name: str
    todo: int = 0
    doing: int = 0
    succeeded: int = 0
    failed: int = 0
    cancelled: int = 0
    active_workers: int = 0
    latest_heartbeat: datetime | None = None


class QueueJobRecord(BaseModel):
    """Single Procrastinate background job enriched with optional target context."""

    id: int
    queue_name: str
    task_name: str
    status: str
    attempts: int
    args: dict[str, Any]
    target_label: str = ""
    scheduled_at: datetime | None = None
    abort_requested: bool = False
    last_event_at: datetime | None = None


class WorkspaceRecord(BaseModel):
    """Registered coding-agent workspace with trust preset, command whitelist, and optional linked Notebook."""

    id: int
    name: str
    root_path: str
    trust_preset: Literal["strict", "balanced", "autonomous"] = "balanced"
    linked_notebook_id: int | None = None
    command_whitelist: list[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class AgentRunRecord(BaseModel):
    """Persisted coding-agent run with mode, plan checklist, and checkpoint ref."""

    id: int
    workspace_id: int
    conversation_id: int
    mode: Literal["plan", "build", "ask"] = "build"
    status: Literal["running", "awaiting_approval", "completed", "failed", "stopped"] = (
        "running"
    )
    plan_json: list[dict[str, Any]] = Field(default_factory=list)
    checkpoint_ref: str = ""
    error: str = ""
    created_at: datetime
    updated_at: datetime


class AgentApprovalRecord(BaseModel):
    """Persisted tool approval request/decision for durability across server restarts."""

    id: int
    run_id: int
    tool_name: str
    args_json: dict[str, Any] = Field(default_factory=dict)
    risk_level: Literal["safe", "caution", "destructive"] = "caution"
    status: Literal["pending", "approved", "denied", "feedback", "expired"] = "pending"
    scope: str = "once"
    pattern: str = ""
    feedback: str = ""
    created_at: datetime
    resolved_at: datetime | None = None
