"""Structural typing protocols for repository and power-management services."""

from contextlib import AbstractAsyncContextManager
from typing import Any, Protocol
from uuid import UUID

from llm_proxy.models import (
    AuditLogEntry,
    ChatConversation,
    ChatMessage,
    InstanceRecord,
    InstanceUpsertRequest,
    McpServerRecord,
    McpServerUpsertRequest,
    NodeLease,
    NodeRecord,
    NodeUpsertRequest,
    NotebookChunkingMode,
    NotebookChunkInput,
    NotebookChunkRecord,
    NotebookIndexingStatus,
    NotebookNoteCreateRequest,
    NotebookNoteRecord,
    NotebookRecord,
    NotebookSourceCreateRequest,
    NotebookSourceRecord,
    NotebookUpsertRequest,
    QueueJobRecord,
    QueueSummary,
    RequestRecord,
)


class DatabaseProtocol(Protocol):
    """Async repository interface implemented by Database and FakeDatabase."""

    async def check_health(self) -> bool: ...
    async def list_nodes(self) -> list[NodeRecord]: ...
    async def get_node(self, node_name: str) -> NodeRecord | None: ...
    async def upsert_node(
        self,
        node_name: str,
        payload: NodeUpsertRequest,
        mac_address: str,
    ) -> NodeRecord: ...
    async def delete_node(self, node_name: str) -> bool: ...

    async def list_instances(
        self, node_name: str | None = None
    ) -> list[InstanceRecord]: ...
    async def get_instance(self, instance_name: str) -> InstanceRecord | None: ...
    async def upsert_instance(
        self,
        instance_name: str,
        payload: InstanceUpsertRequest,
    ) -> InstanceRecord: ...
    async def delete_instance(self, instance_name: str) -> bool: ...
    async def set_instance_models(
        self,
        instance_name: str,
        models: list[str],
        model_context_lengths: dict[str, int] | None = None,
        model_upstream_ids: dict[str, str] | None = None,
        model_modalities: dict[str, list[str]] | None = None,
    ) -> None: ...
    async def get_instance_api_key(self, instance_name: str) -> str: ...
    async def get_instance_upstream_model_id(
        self,
        instance_name: str,
        model_name: str,
    ) -> str: ...

    async def list_mcp_servers(self) -> list[McpServerRecord]: ...
    async def get_mcp_server(self, server_name: str) -> McpServerRecord | None: ...
    async def upsert_mcp_server(
        self,
        server_name: str,
        payload: McpServerUpsertRequest,
    ) -> McpServerRecord: ...
    async def delete_mcp_server(self, server_name: str) -> bool: ...
    async def get_mcp_server_api_key(self, server_name: str) -> str: ...
    async def set_mcp_server_tools(
        self,
        server_name: str,
        tools: list[dict[str, Any]],
    ) -> McpServerRecord: ...

    async def create_notebook(
        self, payload: NotebookUpsertRequest
    ) -> NotebookRecord: ...
    async def update_notebook(
        self,
        notebook_id: int,
        payload: NotebookUpsertRequest,
    ) -> NotebookRecord | None: ...
    async def get_notebook(self, notebook_id: int) -> NotebookRecord | None: ...
    async def list_notebooks(self) -> list[NotebookRecord]: ...
    async def delete_notebook(self, notebook_id: int) -> bool: ...
    async def add_notebook_source(
        self,
        notebook_id: int,
        payload: NotebookSourceCreateRequest,
    ) -> NotebookSourceRecord: ...
    async def get_notebook_source(
        self,
        notebook_id: int,
        source_id: int,
    ) -> NotebookSourceRecord | None: ...
    async def list_notebook_sources(
        self, notebook_id: int
    ) -> list[NotebookSourceRecord]: ...
    async def set_notebook_source_enabled(
        self,
        notebook_id: int,
        source_id: int,
        enabled: bool,
    ) -> NotebookSourceRecord | None: ...
    async def update_notebook_source(
        self,
        notebook_id: int,
        source_id: int,
        *,
        title: str | None = None,
        content: str | None = None,
        enabled: bool | None = None,
    ) -> NotebookSourceRecord | None: ...
    async def set_notebook_source_indexing_status(
        self,
        notebook_id: int,
        source_id: int,
        indexing_status: NotebookIndexingStatus,
    ) -> NotebookSourceRecord | None: ...
    async def list_failed_notebook_sources(
        self, *, limit: int = 20
    ) -> list[tuple[int, int]]: ...
    async def delete_notebook_source(
        self, notebook_id: int, source_id: int
    ) -> bool: ...
    async def replace_notebook_chunks(
        self,
        notebook_id: int,
        source_id: int,
        chunks: list[NotebookChunkInput],
        *,
        chunking_mode: NotebookChunkingMode,
        indexing_status: NotebookIndexingStatus,
    ) -> list[NotebookChunkRecord]: ...
    async def list_notebook_chunks(
        self,
        notebook_id: int,
        *,
        source_id: int | None = None,
    ) -> list[NotebookChunkRecord]: ...
    async def set_notebook_chunk_embedding(
        self, chunk_id: int, embedding: list[float]
    ) -> None: ...
    async def search_notebook_chunks_lexical(
        self,
        notebook_id: int,
        query: str,
        *,
        limit: int = 20,
    ) -> list[tuple[NotebookChunkRecord, float]]: ...
    async def search_notebook_chunks_vector(
        self,
        notebook_id: int,
        query_embedding: list[float],
        *,
        limit: int = 30,
    ) -> list[tuple[NotebookChunkRecord, float]]: ...
    async def add_notebook_note(
        self,
        notebook_id: int,
        payload: NotebookNoteCreateRequest,
    ) -> NotebookNoteRecord: ...
    async def get_notebook_note(
        self, notebook_id: int, note_id: int
    ) -> NotebookNoteRecord | None: ...
    async def update_notebook_note(
        self,
        notebook_id: int,
        note_id: int,
        *,
        title: str | None = None,
        content: str | None = None,
    ) -> NotebookNoteRecord | None: ...
    async def list_notebook_notes(
        self, notebook_id: int
    ) -> list[NotebookNoteRecord]: ...
    async def delete_notebook_note(self, notebook_id: int, note_id: int) -> bool: ...

    async def acquire_lease(
        self,
        node_name: str,
        owner: str,
        ttl_seconds: int,
        request_id: int | None = None,
    ) -> NodeLease: ...
    async def renew_or_acquire_lease(
        self,
        node_name: str,
        owner: str,
        ttl_seconds: int,
        request_id: int | None = None,
    ) -> NodeLease: ...
    async def refresh_lease(self, lease_id: UUID, ttl_seconds: int) -> bool: ...
    async def release_lease(self, lease_id: UUID) -> None: ...
    async def prune_expired_leases(self) -> int: ...
    async def count_active_leases(self, node_name: str) -> int: ...
    async def get_lease(self, lease_id: UUID) -> NodeLease | None: ...
    async def list_active_leases(
        self, node_name: str | None = None
    ) -> list[NodeLease]: ...
    async def touch_node_activity(self, node_name: str) -> None: ...
    async def get_idle_candidates(self) -> list[NodeRecord]: ...

    async def create_request(
        self,
        *,
        node_name: str,
        instance_name: str = "",
        path: str,
        model: str,
        stream: bool,
        status: str,
        request_json: dict[str, Any],
        job_id: int | None = None,
    ) -> RequestRecord: ...
    async def mark_request_running(self, request_id: int) -> None: ...
    async def complete_request(
        self,
        request_id: int,
        *,
        status: str,
        response_json: dict[str, Any] | None = None,
        assembled_text: str | None = None,
        error: str | None = None,
    ) -> None: ...
    async def set_request_job_id(self, request_id: int, job_id: int) -> None: ...
    async def get_request(self, request_id: int) -> RequestRecord | None: ...
    async def get_request_by_job_id(self, job_id: int) -> RequestRecord | None: ...
    async def list_requests(
        self,
        *,
        node_name: str | None = None,
        status: str | None = None,
        batch_only: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> list[RequestRecord]: ...
    async def get_node_metrics(self) -> dict[str, dict[str, Any]]: ...

    async def create_conversation(
        self,
        *,
        title: str = "New Chat",
        model: str = "",
        system_prompt: str = "",
        temperature: float = 0.7,
        notebook_id: int | None = None,
    ) -> ChatConversation: ...
    async def list_conversations(
        self,
        limit: int = 50,
        offset: int = 0,
        query: str | None = None,
        notebook_id: int | None = None,
        standalone_only: bool = False,
    ) -> list[ChatConversation]: ...
    async def get_conversation(
        self, conversation_id: int
    ) -> ChatConversation | None: ...
    async def update_conversation(
        self,
        conversation_id: int,
        *,
        title: str | None = None,
        model: str | None = None,
        system_prompt: str | None = None,
        temperature: float | None = None,
        summary: str | None = None,
        summary_through_message_id: int | None = None,
    ) -> ChatConversation | None: ...
    async def set_conversation_notebook(
        self,
        conversation_id: int,
        notebook_id: int | None,
    ) -> ChatConversation | None: ...
    async def delete_conversation(self, conversation_id: int) -> bool: ...
    async def add_chat_message(
        self,
        conversation_id: int,
        *,
        role: str,
        content: str,
        reasoning: str = "",
        status: str = "completed",
        model: str = "",
        node_name: str = "",
        segments: list[dict[str, str]] | None = None,
    ) -> ChatMessage: ...
    async def get_chat_message(self, message_id: int) -> ChatMessage | None: ...
    async def update_chat_message(
        self,
        message_id: int,
        *,
        content: str | None = None,
        reasoning: str | None = None,
        status: str | None = None,
        model: str | None = None,
        node_name: str | None = None,
        segments: list[dict[str, str]] | None = None,
        metrics_text: str | None = None,
    ) -> ChatMessage | None: ...
    async def list_chat_messages(self, conversation_id: int) -> list[ChatMessage]: ...
    async def delete_chat_message(self, message_id: int) -> bool: ...
    async def delete_chat_messages_from(
        self,
        conversation_id: int,
        from_message_id: int,
        *,
        inclusive: bool = True,
    ) -> int: ...
    async def record_audit_event(
        self,
        *,
        actor: str,
        action: str,
        target: str = "",
        detail: str = "",
    ) -> AuditLogEntry: ...
    async def list_audit_events(self, *, limit: int = 100) -> list[AuditLogEntry]: ...
    async def list_queue_summary(self) -> list[QueueSummary]: ...
    async def list_queue_jobs(
        self,
        *,
        queue_name: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[QueueJobRecord]: ...
    async def cancel_queue_job(self, job_id: int) -> str | None: ...
    async def retry_queue_job(self, job_id: int) -> bool: ...


class PowerManagerProtocol(Protocol):
    """Power-management interface implemented by PowerManager and FakePowerManager."""

    async def resolve_mac_for_host(
        self,
        host: str,
        mac_override: str | None = None,
    ) -> str: ...
    async def ping_host(self, host: str, timeout_seconds: int = 2) -> bool: ...
    async def check_llm_health(self, node: NodeRecord) -> bool: ...
    async def check_instance_health(self, instance: InstanceRecord) -> bool: ...
    async def sync_instance_models(
        self,
        *,
        instance_name: str | None = None,
    ) -> dict[str, list[str]]: ...
    async def ensure_node_awake(
        self,
        node: NodeRecord,
        *,
        instance: InstanceRecord | None = None,
    ) -> None: ...
    def hold_lease(
        self,
        node_name: str,
        owner: str,
        request_id: int | None = None,
    ) -> AbstractAsyncContextManager[NodeLease]: ...
    async def poweroff_node(self, node: NodeRecord) -> None: ...
    async def check_and_poweroff_idle_nodes(self) -> list[str]: ...
