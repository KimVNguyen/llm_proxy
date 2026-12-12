"""Shared pytest fixtures and in-memory fakes for llm-proxy unit tests."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from llm_proxy.config import Settings
from llm_proxy.models import (
    AuditLogEntry,
    ChatConversation,
    ChatMessage,
    InstanceRecord,
    InstanceUpsertRequest,
    MacDiscoveryError,
    McpServerNotFoundError,
    McpServerRecord,
    McpServerUpsertRequest,
    MemoryCollectionNotFoundError,
    MemoryCollectionRecord,
    MemoryCollectionUpsertRequest,
    MemoryEntryRecord,
    MemoryEntryUpsertRequest,
    NodeLease,
    NodeNotFoundError,
    NodeRecord,
    NodeUpsertRequest,
    RequestRecord,
    normalize_instance_model_catalog,
    sanitize_model_name,
)

TEST_API_KEY = "test-secret-key"


def utcnow() -> datetime:
    """Return current timezone-aware UTC datetime."""
    return datetime.now(UTC)


def make_node(
    node_name: str = "gpu-1",
    *,
    host: str = "192.168.1.150",
    mac_address: str = "aa:bb:cc:dd:ee:ff",
    broadcast_ip: str = "192.168.1.255",
    wol_port: int = 9,
    llm_base_url: str = "http://192.168.1.150:8000",
    health_path: str = "/health",
    max_active: int = 1,
    max_queued: int = 2,
    idle_seconds: int = 900,
    last_activity_at: datetime | None = None,
    updated_at: datetime | None = None,
) -> NodeRecord:
    """Construct a NodeRecord fixture."""
    now = utcnow()
    return NodeRecord(
        node_name=node_name.strip().lower(),
        host=host,
        mac_address=mac_address,
        broadcast_ip=broadcast_ip,
        wol_port=wol_port,
        llm_base_url=llm_base_url,
        health_path=health_path,
        max_active=max_active,
        max_queued=max_queued,
        idle_seconds=idle_seconds,
        last_activity_at=last_activity_at or now,
        updated_at=updated_at or now,
    )


def make_instance(
    instance_name: str = "gpu-1-default",
    *,
    node_name: str = "gpu-1",
    model_name: str = "",
    llm_base_url: str = "http://192.168.1.150:8000",
    health_path: str = "/health",
    max_active: int = 1,
    max_queued: int = 2,
    enabled: bool = True,
    updated_at: datetime | None = None,
) -> InstanceRecord:
    """Construct an InstanceRecord fixture."""
    return InstanceRecord(
        instance_name=instance_name.strip().lower(),
        node_name=node_name.strip().lower(),
        model_name=model_name,
        llm_base_url=llm_base_url,
        health_path=health_path,
        max_active=max_active,
        max_queued=max_queued,
        enabled=enabled,
        updated_at=updated_at or utcnow(),
    )


class FakeDatabase:
    """In-memory async fake implementing the Database repository contract."""

    def __init__(
        self,
        *,
        initial_nodes: list[NodeRecord] | None = None,
        initial_instances: list[InstanceRecord] | None = None,
        now_fn: Callable[[], datetime] = utcnow,
    ) -> None:
        self.now_fn = now_fn
        self.nodes: dict[str, NodeRecord] = {}
        for node in initial_nodes or []:
            self.nodes[node.node_name] = node
        self.instances: dict[str, InstanceRecord] = {}
        self.instance_api_keys: dict[str, str] = {}
        self.instance_upstream_models: dict[str, dict[str, str]] = {}
        self.mcp_servers: dict[str, McpServerRecord] = {}
        self.mcp_server_api_keys: dict[str, str] = {}
        self.memory_collections: dict[str, MemoryCollectionRecord] = {}
        self.memory_entries: dict[str, list[MemoryEntryRecord]] = {}
        self._next_memory_entry_id = 1
        for inst in initial_instances or []:
            self.instances[inst.instance_name] = inst
        self.leases: dict[UUID, NodeLease] = {}
        self.requests: dict[int, RequestRecord] = {}
        self._next_request_id = 1
        self.conversations: dict[int, ChatConversation] = {}
        self.chat_messages: dict[int, list[ChatMessage]] = {}
        self._next_conv_id = 1
        self._next_msg_id = 1
        self.healthy = True
        self.migrated = False
        self.opened = False
        self.closed = False

    async def open(self) -> None:
        self.opened = True

    async def close(self) -> None:
        self.closed = True

    async def check_health(self) -> bool:
        return self.healthy

    async def run_migrations(self) -> None:
        self.migrated = True

    async def upsert_node(
        self,
        node_name: str,
        payload: NodeUpsertRequest,
        mac_address: str,
    ) -> NodeRecord:
        normalized = node_name.strip().lower()
        existing = self.nodes.get(normalized)
        now = self.now_fn()
        record = NodeRecord(
            node_name=normalized,
            host=payload.host,
            mac_address=mac_address.lower(),
            broadcast_ip=payload.broadcast_ip,
            wol_port=payload.wol_port,
            llm_base_url=payload.llm_base_url,
            health_path=payload.health_path,
            max_active=payload.max_active,
            max_queued=payload.max_queued,
            idle_seconds=payload.idle_seconds,
            last_activity_at=existing.last_activity_at if existing else now,
            updated_at=now,
        )
        self.nodes[normalized] = record
        return record

    async def get_node(self, node_name: str) -> NodeRecord | None:
        return self.nodes.get(node_name.strip().lower())

    async def list_nodes(self) -> list[NodeRecord]:
        return [self.nodes[k] for k in sorted(self.nodes)]

    async def delete_node(self, node_name: str) -> bool:
        normalized = node_name.strip().lower()
        removed = self.nodes.pop(normalized, None) is not None
        if removed:
            for lid in [
                key for key, lease in self.leases.items() if lease.node_name == normalized
            ]:
                del self.leases[lid]
            for iid in [
                key for key, inst in self.instances.items() if inst.node_name == normalized
            ]:
                del self.instances[iid]
        return removed

    async def upsert_instance(
        self,
        instance_name: str,
        payload: InstanceUpsertRequest,
    ) -> InstanceRecord:
        normalized_instance = instance_name.strip().lower()
        normalized_node = payload.node_name.strip().lower()
        if normalized_node not in self.nodes:
            raise NodeNotFoundError(f"Unknown node: {normalized_node}")
        if payload.api_key is not None:
            cleaned_key = payload.api_key.strip()
            if cleaned_key:
                self.instance_api_keys[normalized_instance] = cleaned_key
            else:
                self.instance_api_keys.pop(normalized_instance, None)
        record = InstanceRecord(
            instance_name=normalized_instance,
            node_name=normalized_node,
            model_name=sanitize_model_name(payload.model_name),
            llm_base_url=payload.llm_base_url.strip().rstrip("/"),
            health_path=payload.health_path.strip() or "/health",
            max_active=payload.max_active,
            max_queued=payload.max_queued,
            enabled=payload.enabled,
            has_api_key=bool(self.instance_api_keys.get(normalized_instance)),
            updated_at=self.now_fn(),
        )
        self.instances[normalized_instance] = record
        return record

    async def get_instance(self, instance_name: str) -> InstanceRecord | None:
        return self.instances.get(instance_name.strip().lower())

    async def list_instances(self, node_name: str | None = None) -> list[InstanceRecord]:
        items = [self.instances[k] for k in sorted(self.instances)]
        if node_name is not None:
            normalized = node_name.strip().lower()
            items = [i for i in items if i.node_name == normalized]
        return items

    async def delete_instance(self, instance_name: str) -> bool:
        normalized = instance_name.strip().lower()
        self.instance_api_keys.pop(normalized, None)
        self.instance_upstream_models.pop(normalized, None)
        return self.instances.pop(normalized, None) is not None

    async def get_instance_api_key(self, instance_name: str) -> str:
        return self.instance_api_keys.get(instance_name.strip().lower(), "")

    async def set_instance_models(
        self,
        instance_name: str,
        models: list[str],
        model_context_lengths: dict[str, int] | None = None,
        model_upstream_ids: dict[str, str] | None = None,
    ) -> None:
        normalized = instance_name.strip().lower()
        existing = self.instances.get(normalized)
        if existing is not None:
            cleaned, ctx_clean, upstream_clean = normalize_instance_model_catalog(
                models,
                model_context_lengths,
                model_upstream_ids,
            )
            self.instance_upstream_models[normalized] = upstream_clean
            self.instances[normalized] = existing.model_copy(
                update={
                    "models": cleaned,
                    "model_context_lengths": ctx_clean,
                    "updated_at": self.now_fn(),
                }
            )

    async def get_instance_upstream_model_id(
        self,
        instance_name: str,
        model_name: str,
    ) -> str:
        clean = sanitize_model_name(model_name)
        mapped = self.instance_upstream_models.get(instance_name.strip().lower(), {}).get(clean)
        return mapped or clean or model_name

    async def create_conversation(
        self,
        *,
        title: str = "New Chat",
        model: str = "",
        system_prompt: str = "",
        temperature: float = 0.7,
    ) -> ChatConversation:
        now = self.now_fn()
        conv_id = self._next_conv_id
        self._next_conv_id += 1
        conv = ChatConversation(
            id=conv_id,
            title=title.strip() or "New Chat",
            model=sanitize_model_name(model),
            system_prompt=system_prompt,
            temperature=temperature,
            created_at=now,
            updated_at=now,
        )
        self.conversations[conv_id] = conv
        self.chat_messages[conv_id] = []
        return conv

    async def list_conversations(
        self,
        limit: int = 50,
        offset: int = 0,
        query: str | None = None,
    ) -> list[ChatConversation]:
        items = sorted(
            self.conversations.values(),
            key=lambda c: (c.updated_at, c.id),
            reverse=True,
        )
        q = (query or "").strip().lower()
        if q:
            items = [c for c in items if q in c.title.lower()]
        return items[offset : offset + limit]

    async def get_conversation(self, conversation_id: int) -> ChatConversation | None:
        return self.conversations.get(conversation_id)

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
    ) -> ChatConversation | None:
        existing = self.conversations.get(conversation_id)
        if existing is None:
            return None
        updates: dict[str, Any] = {"updated_at": self.now_fn()}
        if title is not None:
            updates["title"] = title.strip() or "New Chat"
        if model is not None:
            updates["model"] = sanitize_model_name(model)
        if system_prompt is not None:
            updates["system_prompt"] = system_prompt
        if temperature is not None:
            updates["temperature"] = float(temperature)
        if summary is not None:
            updates["summary"] = summary
        if summary_through_message_id is not None:
            updates["summary_through_message_id"] = int(summary_through_message_id)
        updated = existing.model_copy(update=updates)
        self.conversations[conversation_id] = updated
        return updated

    async def delete_conversation(self, conversation_id: int) -> bool:
        self.chat_messages.pop(conversation_id, None)
        return self.conversations.pop(conversation_id, None) is not None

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
    ) -> ChatMessage:
        now = self.now_fn()
        msg_id = self._next_msg_id
        self._next_msg_id += 1
        msg = ChatMessage(
            id=msg_id,
            conversation_id=conversation_id,
            role=role,  # type: ignore[arg-type]
            content=content,
            reasoning=reasoning,
            status=status,
            model=sanitize_model_name(model),
            node_name=node_name,
            created_at=now,
        )
        self.chat_messages.setdefault(conversation_id, []).append(msg)
        if conversation_id in self.conversations:
            self.conversations[conversation_id] = self.conversations[conversation_id].model_copy(
                update={"updated_at": now}
            )
        return msg

    async def get_chat_message(self, message_id: int) -> ChatMessage | None:
        for msgs in self.chat_messages.values():
            for msg in msgs:
                if msg.id == message_id:
                    return msg
        return None

    async def update_chat_message(
        self,
        message_id: int,
        *,
        content: str | None = None,
        reasoning: str | None = None,
        status: str | None = None,
        model: str | None = None,
        node_name: str | None = None,
    ) -> ChatMessage | None:
        for conv_id, msgs in self.chat_messages.items():
            for idx, msg in enumerate(msgs):
                if msg.id == message_id:
                    updates: dict[str, Any] = {}
                    if content is not None:
                        updates["content"] = content
                    if reasoning is not None:
                        updates["reasoning"] = reasoning
                    if status is not None:
                        updates["status"] = status
                    if model is not None:
                        updates["model"] = model
                    if node_name is not None:
                        updates["node_name"] = node_name
                    updated = msg.model_copy(update=updates)
                    msgs[idx] = updated
                    if conv_id in self.conversations:
                        self.conversations[conv_id] = self.conversations[conv_id].model_copy(
                            update={"updated_at": self.now_fn()}
                        )
                    return updated
        return None

    async def list_chat_messages(self, conversation_id: int) -> list[ChatMessage]:
        return list(self.chat_messages.get(conversation_id, []))

    async def delete_chat_message(self, message_id: int) -> bool:
        for conv_id, msgs in self.chat_messages.items():
            for idx, msg in enumerate(msgs):
                if msg.id == message_id:
                    msgs.pop(idx)
                    if conv_id in self.conversations:
                        self.conversations[conv_id] = self.conversations[conv_id].model_copy(
                            update={"updated_at": self.now_fn()}
                        )
                    return True
        return False

    async def delete_chat_messages_from(
        self,
        conversation_id: int,
        from_message_id: int,
        *,
        inclusive: bool = True,
    ) -> int:
        msgs = self.chat_messages.get(conversation_id, [])
        before = len(msgs)
        kept = [
            m
            for m in msgs
            if (m.id < from_message_id if inclusive else m.id <= from_message_id)
        ]
        self.chat_messages[conversation_id] = kept
        return before - len(kept)

    async def mark_stale_streaming_messages_stopped(self) -> int:
        count = 0
        for msgs in self.chat_messages.values():
            for idx, msg in enumerate(msgs):
                if msg.status == "streaming":
                    msgs[idx] = msg.model_copy(update={"status": "stopped"})
                    count += 1
        return count

    async def acquire_lease(
        self,
        node_name: str,
        owner: str,
        ttl_seconds: int,
        request_id: int | None = None,
    ) -> NodeLease:
        normalized = node_name.strip().lower()
        if normalized not in self.nodes:
            raise NodeNotFoundError(normalized)
        lease = NodeLease(
            lease_id=uuid4(),
            node_name=normalized,
            owner=owner,
            request_id=request_id,
            expires_at=self.now_fn() + timedelta(seconds=ttl_seconds),
        )
        self.leases[lease.lease_id] = lease
        return lease

    async def renew_or_acquire_lease(
        self,
        node_name: str,
        owner: str,
        ttl_seconds: int,
        request_id: int | None = None,
    ) -> NodeLease:
        now = self.now_fn()
        normalized = node_name.strip().lower()
        matching = [
            lease
            for lease in self.leases.values()
            if lease.node_name == normalized and lease.owner == owner and lease.expires_at > now
        ]
        if matching:
            latest = max(matching, key=lambda item: item.expires_at)
            updated = latest.model_copy(
                update={
                    "expires_at": now + timedelta(seconds=ttl_seconds),
                    "request_id": request_id if request_id is not None else latest.request_id,
                }
            )
            self.leases[latest.lease_id] = updated
            return updated
        return await self.acquire_lease(normalized, owner, ttl_seconds, request_id=request_id)

    async def refresh_lease(self, lease_id: UUID, ttl_seconds: int) -> bool:
        lease = self.leases.get(lease_id)
        if lease is None:
            return False
        self.leases[lease_id] = lease.model_copy(
            update={"expires_at": self.now_fn() + timedelta(seconds=ttl_seconds)}
        )
        return True

    async def release_lease(self, lease_id: UUID) -> None:
        lease = self.leases.pop(lease_id, None)
        if lease is not None:
            await self.touch_node_activity(lease.node_name)

    async def prune_expired_leases(self) -> int:
        now = self.now_fn()
        expired = [lid for lid, lease in self.leases.items() if lease.expires_at <= now]
        for lid in expired:
            del self.leases[lid]
        return len(expired)

    async def count_active_leases(self, node_name: str) -> int:
        now = self.now_fn()
        normalized = node_name.strip().lower()
        return sum(
            1
            for lease in self.leases.values()
            if lease.node_name == normalized and lease.expires_at > now
        )

    async def get_lease(self, lease_id: UUID) -> NodeLease | None:
        now = self.now_fn()
        lease = self.leases.get(lease_id)
        if lease is None or lease.expires_at <= now:
            return None
        return lease

    async def list_active_leases(self, node_name: str | None = None) -> list[NodeLease]:
        now = self.now_fn()
        items = [lease for lease in self.leases.values() if lease.expires_at > now]
        if node_name is not None:
            normalized = node_name.strip().lower()
            items = [lease for lease in items if lease.node_name == normalized]
        return sorted(items, key=lambda lease: lease.expires_at)

    async def touch_node_activity(self, node_name: str) -> None:
        normalized = node_name.strip().lower()
        node = self.nodes.get(normalized)
        if node is not None:
            self.nodes[normalized] = node.model_copy(
                update={"last_activity_at": self.now_fn()}
            )

    async def get_idle_candidates(self) -> list[NodeRecord]:
        now = self.now_fn()
        candidates: list[NodeRecord] = []
        for node in await self.list_nodes():
            if await self.count_active_leases(node.node_name) > 0:
                continue
            if (now - node.last_activity_at).total_seconds() >= node.idle_seconds:
                candidates.append(node)
        return candidates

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
    ) -> RequestRecord:
        req_id = self._next_request_id
        self._next_request_id += 1
        record = RequestRecord(
            id=req_id,
            node_name=node_name.strip().lower(),
            instance_name=instance_name.strip().lower(),
            path=path,
            model=sanitize_model_name(model),
            stream=stream,
            status=status,
            request_json=request_json,
            job_id=job_id,
            created_at=self.now_fn(),
        )
        self.requests[req_id] = record
        return record

    async def mark_request_running(self, request_id: int) -> None:
        record = self.requests[request_id]
        self.requests[request_id] = record.model_copy(update={"status": "running"})

    async def complete_request(
        self,
        request_id: int,
        *,
        status: str,
        response_json: dict[str, Any] | None = None,
        assembled_text: str | None = None,
        error: str | None = None,
    ) -> None:
        record = self.requests[request_id]
        self.requests[request_id] = record.model_copy(
            update={
                "status": status,
                "response_json": response_json,
                "assembled_text": assembled_text,
                "error": error,
                "completed_at": self.now_fn(),
            }
        )

    async def set_request_job_id(self, request_id: int, job_id: int) -> None:
        record = self.requests[request_id]
        self.requests[request_id] = record.model_copy(update={"job_id": job_id})

    async def get_request(self, request_id: int) -> RequestRecord | None:
        return self.requests.get(request_id)

    async def get_request_by_job_id(self, job_id: int) -> RequestRecord | None:
        for req in self.requests.values():
            if req.job_id == job_id:
                return req
        return None

    async def list_requests(
        self,
        *,
        node_name: str | None = None,
        status: str | None = None,
        batch_only: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> list[RequestRecord]:
        items = sorted(self.requests.values(), key=lambda r: r.id, reverse=True)
        if node_name is not None:
            normalized = node_name.strip().lower()
            items = [r for r in items if r.node_name == normalized]
        if status is not None:
            items = [r for r in items if r.status == status]
        if batch_only:
            items = [r for r in items if r.job_id is not None]
        return items[offset : offset + limit]

    async def prune_old_requests(
        self,
        retention_days: int = 30,
        max_rows: int = 5000,
    ) -> int:
        days = max(1, int(retention_days))
        cap = max(1, int(max_rows))
        cutoff = self.now_fn() - timedelta(days=days)
        ordered = sorted(self.requests.values(), key=lambda r: r.id, reverse=True)
        keep_ids = {req.id for req in ordered[:cap]}
        to_delete = [
            req.id
            for req in ordered
            if req.status not in {"queued", "waking", "running"}
            and (req.created_at < cutoff or req.id not in keep_ids)
        ]
        for req_id in to_delete:
            del self.requests[req_id]
        return len(to_delete)

    @asynccontextmanager
    async def hold_execution_slot(
        self,
        slot_key: str,
        max_active: int,
    ) -> AsyncIterator[None]:
        slots = max(1, int(max_active))
        if not hasattr(self, "_exec_slots"):
            self._exec_slots: dict[str, int] = {}
        while self._exec_slots.get(slot_key, 0) >= slots:
            await asyncio.sleep(0.01)
        self._exec_slots[slot_key] = self._exec_slots.get(slot_key, 0) + 1
        try:
            yield
        finally:
            remaining = self._exec_slots.get(slot_key, 1) - 1
            if remaining <= 0:
                self._exec_slots.pop(slot_key, None)
            else:
                self._exec_slots[slot_key] = remaining

    async def get_node_metrics(self) -> dict[str, dict[str, Any]]:
        metrics: dict[str, dict[str, Any]] = {}
        for req in self.requests.values():
            if req.node_name is None:
                continue
            entry = metrics.setdefault(
                req.node_name,
                {
                    "total_requests": 0,
                    "active_requests": 0,
                    "failed_requests": 0,
                    "last_request_at": None,
                },
            )
            entry["total_requests"] += 1
            if req.status in ("queued", "waking", "running"):
                entry["active_requests"] += 1
            if req.status == "failed":
                entry["failed_requests"] += 1
            last = entry["last_request_at"]
            if last is None or req.created_at > last:
                entry["last_request_at"] = req.created_at
        return metrics

    async def record_audit_event(
        self,
        *,
        actor: str,
        action: str,
        target: str = "",
        detail: str = "",
    ) -> AuditLogEntry:
        audit_list = getattr(self, "audit_events", None)
        if audit_list is None:
            audit_list = []
            self.audit_events = audit_list
        entry = AuditLogEntry(
            id=len(audit_list) + 1,
            actor=actor or "anonymous",
            action=action,
            target=target,
            detail=detail,
            created_at=self.now_fn(),
        )
        audit_list.append(entry)
        return entry

    async def list_audit_events(self, *, limit: int = 100) -> list[AuditLogEntry]:
        audit_list: list[AuditLogEntry] = getattr(self, "audit_events", [])
        return list(reversed(audit_list[-max(1, limit) :]))

    async def upsert_mcp_server(
        self,
        server_name: str,
        payload: McpServerUpsertRequest,
    ) -> McpServerRecord:
        existing = self.mcp_servers.get(server_name)
        if payload.api_key is None:
            api_key = self.mcp_server_api_keys.get(server_name, "")
        else:
            api_key = payload.api_key.strip()
        self.mcp_server_api_keys[server_name] = api_key
        record = McpServerRecord(
            server_name=server_name,
            transport=payload.transport,
            base_url=payload.base_url.strip().rstrip("/") if payload.base_url else "",
            command=payload.command.strip() if payload.command else "",
            args=[str(a) for a in payload.args],
            env_keys=[str(k).strip() for k in payload.env_keys if str(k).strip()],
            enabled=payload.enabled,
            allowed_tools=[str(t).strip() for t in payload.allowed_tools if str(t).strip()],
            cached_tools=existing.cached_tools if existing else [],
            last_synced_at=existing.last_synced_at if existing else None,
            has_api_key=bool(api_key),
            updated_at=self.now_fn(),
        )
        self.mcp_servers[server_name] = record
        return record

    async def get_mcp_server(self, server_name: str) -> McpServerRecord | None:
        return self.mcp_servers.get(server_name)

    async def list_mcp_servers(self) -> list[McpServerRecord]:
        return [self.mcp_servers[name] for name in sorted(self.mcp_servers)]

    async def delete_mcp_server(self, server_name: str) -> bool:
        self.mcp_server_api_keys.pop(server_name, None)
        return self.mcp_servers.pop(server_name, None) is not None

    async def get_mcp_server_api_key(self, server_name: str) -> str:
        return self.mcp_server_api_keys.get(server_name, "")

    async def set_mcp_server_tools(
        self,
        server_name: str,
        tools: list[dict[str, Any]],
    ) -> McpServerRecord:
        existing = self.mcp_servers.get(server_name)
        if existing is None:
            raise McpServerNotFoundError(f"Unknown MCP server: {server_name}")
        clean_tools = [t for t in tools if isinstance(t, dict) and t.get("name")]
        updated = existing.model_copy(
            update={
                "cached_tools": clean_tools,
                "last_synced_at": self.now_fn(),
                "updated_at": self.now_fn(),
            }
        )
        self.mcp_servers[server_name] = updated
        return updated

    async def upsert_memory_collection(
        self,
        collection_name: str,
        payload: MemoryCollectionUpsertRequest,
    ) -> MemoryCollectionRecord:
        existing_entries = self.memory_entries.get(collection_name, [])
        record = MemoryCollectionRecord(
            collection_name=collection_name,
            title=payload.title,
            description=payload.description.strip(),
            enabled=payload.enabled,
            entry_count=len(existing_entries),
            updated_at=self.now_fn(),
        )
        self.memory_collections[collection_name] = record
        self.memory_entries.setdefault(collection_name, [])
        return record

    async def get_memory_collection(
        self,
        collection_name: str,
    ) -> MemoryCollectionRecord | None:
        col = self.memory_collections.get(collection_name)
        if col is None:
            return None
        return col.model_copy(
            update={"entry_count": len(self.memory_entries.get(collection_name, []))}
        )

    async def list_memory_collections(self) -> list[MemoryCollectionRecord]:
        return [
            self.memory_collections[name].model_copy(
                update={"entry_count": len(self.memory_entries.get(name, []))}
            )
            for name in sorted(self.memory_collections)
        ]

    async def delete_memory_collection(self, collection_name: str) -> bool:
        self.memory_entries.pop(collection_name, None)
        return self.memory_collections.pop(collection_name, None) is not None

    async def upsert_memory_entry(
        self,
        collection_name: str,
        payload: MemoryEntryUpsertRequest,
        *,
        entry_id: int | None = None,
    ) -> MemoryEntryRecord:
        if collection_name not in self.memory_collections:
            raise MemoryCollectionNotFoundError(f"Unknown memory collection: {collection_name}")
        entries = self.memory_entries.setdefault(collection_name, [])
        clean_keywords = [k.strip().lower() for k in payload.keywords if k.strip()]
        if entry_id is not None:
            for idx, existing in enumerate(entries):
                if existing.id == entry_id:
                    updated = existing.model_copy(
                        update={
                            "title": payload.title,
                            "content": payload.content,
                            "keywords": clean_keywords,
                            "always_include": payload.always_include,
                            "priority": payload.priority,
                            "updated_at": self.now_fn(),
                        }
                    )
                    entries[idx] = updated
                    return updated
            raise MemoryCollectionNotFoundError(
                f"Unknown memory entry {entry_id} in {collection_name}"
            )
        new_id = self._next_memory_entry_id
        self._next_memory_entry_id += 1
        created = MemoryEntryRecord(
            id=new_id,
            collection_name=collection_name,
            title=payload.title,
            content=payload.content,
            keywords=clean_keywords,
            always_include=payload.always_include,
            priority=payload.priority,
            embedding=None,
            updated_at=self.now_fn(),
        )
        entries.append(created)
        return created

    async def list_memory_entries(self, collection_name: str) -> list[MemoryEntryRecord]:
        entries = list(self.memory_entries.get(collection_name, []))
        return sorted(entries, key=lambda e: (not e.always_include, -e.priority, e.id))

    async def delete_memory_entry(self, collection_name: str, entry_id: int) -> bool:
        entries = self.memory_entries.get(collection_name, [])
        remaining = [e for e in entries if e.id != entry_id]
        if len(remaining) == len(entries):
            return False
        self.memory_entries[collection_name] = remaining
        return True

    async def set_memory_entry_embedding(
        self,
        entry_id: int,
        embedding: list[float],
    ) -> None:
        for entries in self.memory_entries.values():
            for idx, entry in enumerate(entries):
                if entry.id == entry_id:
                    entries[idx] = entry.model_copy(update={"embedding": list(embedding)})
                    return

    async def search_memory_entries_lexical(
        self,
        collection_names: list[str],
        query: str,
        *,
        limit: int = 20,
    ) -> list[tuple[MemoryEntryRecord, float]]:
        tokens = {
            tok.strip(".,!?;:\"'()[]{}").lower()
            for tok in query.split()
            if len(tok.strip(".,!?;:\"'()[]{}")) >= 2
        }
        if not tokens:
            return []
        scored: list[tuple[MemoryEntryRecord, float]] = []
        for name in collection_names:
            col = self.memory_collections.get(name)
            if col is None or not col.enabled:
                continue
            for entry in self.memory_entries.get(name, []):
                haystack = f"{entry.title} {entry.content}".lower()
                hits = sum(1 for t in tokens if t in haystack)
                if hits > 0:
                    scored.append((entry, float(hits) / len(tokens)))
        scored.sort(key=lambda item: (-item[1], -item[0].priority, item[0].id))
        return scored[: max(1, limit)]


class FakePowerManager:
    """Configurable async fake for PowerManager."""

    def __init__(
        self,
        db: FakeDatabase,
        *,
        healthy: bool = True,
        online: bool = True,
        wake_error: Exception | None = None,
        resolved_mac: str | None = "aa:bb:cc:dd:ee:ff",
        mac_error: Exception | None = None,
    ) -> None:
        self.db = db
        self.healthy = healthy
        self.online = online
        self.wake_error = wake_error
        self.resolved_mac = resolved_mac
        self.mac_error = mac_error
        self.wake_calls: list[str] = []
        self.poweroff_calls: list[str] = []
        self.resolve_calls: list[tuple[str, str | None]] = []
        self.lease_events: list[tuple[str, str, int | None]] = []

    async def resolve_mac_for_host(
        self,
        host: str,
        mac_override: str | None = None,
    ) -> str:
        self.resolve_calls.append((host, mac_override))
        if mac_override is not None:
            return mac_override.lower()
        if self.mac_error is not None:
            raise self.mac_error
        if self.resolved_mac is None:
            raise MacDiscoveryError(f"No ARP entry for {host}")
        return self.resolved_mac

    async def check_llm_health(self, node: NodeRecord) -> bool:
        return self.healthy

    async def check_instance_health(self, instance: InstanceRecord) -> bool:
        return self.healthy

    async def sync_instance_models(
        self,
        *,
        instance_name: str | None = None,
    ) -> dict[str, list[str]]:
        instances = (
            [i for i in [await self.db.get_instance(instance_name)] if i is not None]
            if instance_name is not None
            else [i for i in await self.db.list_instances() if i.enabled]
        )
        synced: dict[str, list[str]] = {}
        for inst in instances:
            if inst.model_name:
                models = [inst.model_name]
                await self.db.set_instance_models(inst.instance_name, models)
                synced[inst.instance_name] = models
        return synced

    async def ensure_node_awake(
        self,
        node: NodeRecord,
        *,
        instance: InstanceRecord | None = None,
    ) -> None:
        self.wake_calls.append(node.node_name)
        if self.wake_error is not None:
            raise self.wake_error
        self.online = True
        self.healthy = True

    @asynccontextmanager
    async def hold_lease(
        self,
        node_name: str,
        owner: str,
        request_id: int | None = None,
    ) -> AsyncIterator[NodeLease]:
        lease = await self.db.acquire_lease(
            node_name=node_name,
            owner=owner,
            ttl_seconds=60,
            request_id=request_id,
        )
        self.lease_events.append(("acquire", node_name, request_id))
        try:
            yield lease
        finally:
            await self.db.release_lease(lease.lease_id)
            self.lease_events.append(("release", node_name, request_id))

    async def ping_host(self, host: str, timeout_seconds: int = 2) -> bool:
        return self.online

    async def check_ssh_port(
        self,
        host: str,
        port: int = 22,
        timeout_seconds: float = 1.0,
    ) -> bool:
        return self.online

    async def poweroff_node(self, node: NodeRecord) -> None:
        self.poweroff_calls.append(node.node_name)
        self.online = False
        self.healthy = False

    async def check_and_poweroff_idle_nodes(self) -> list[str]:
        candidates = await self.db.get_idle_candidates()
        powered_off: list[str] = []
        for node in candidates:
            if await self.ping_host(node.host):
                await self.poweroff_node(node)
                powered_off.append(node.node_name)
        return powered_off


class FakeBatchEnqueue:
    """Async callable fake simulating Procrastinate task enqueue."""

    def __init__(self, start_job_id: int = 101) -> None:
        self._next_job_id = start_job_id
        self.calls: list[dict[str, Any]] = []

    async def __call__(
        self,
        request_id: int,
        node_name: str,
        path: str,
        payload: dict[str, Any],
    ) -> int:
        job_id = self._next_job_id
        self._next_job_id += 1
        self.calls.append(
            {
                "job_id": job_id,
                "request_id": request_id,
                "node_name": node_name,
                "path": path,
                "payload": payload,
            }
        )
        return job_id


@pytest.fixture
def api_key() -> str:
    return TEST_API_KEY


@pytest.fixture
def auth_headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


@pytest.fixture
def test_settings(api_key: str) -> Settings:
    return Settings(
        database_url="postgresql://llm_proxy:llm_proxy_dev@127.0.0.1:5432/llm_proxy",
        llm_proxy_api_key=api_key,
        llm_proxy_host="0.0.0.0",
        llm_proxy_port=8004,
        boot_timeout_seconds=10,
        default_broadcast_ip="192.168.1.255",
        idle_check_interval_seconds=15,
        lease_ttl_seconds=60,
        lease_heartbeat_seconds=20,
        worker_concurrency=1,
        stream_capture_max_bytes=2 * 1024 * 1024,
        ui_mount_path="/ui",
        ui_require_auth=False,
        ui_trusted_proxies="",
        ui_allowed_users="",
    )


@pytest.fixture
def sample_node() -> NodeRecord:
    return make_node()


@pytest.fixture
def fake_db(sample_node: NodeRecord) -> FakeDatabase:
    return FakeDatabase(initial_nodes=[sample_node])


@pytest.fixture
def fake_power_manager(fake_db: FakeDatabase) -> FakePowerManager:
    return FakePowerManager(fake_db)


@pytest.fixture
def fake_batch_enqueue() -> FakeBatchEnqueue:
    return FakeBatchEnqueue()
