"""Database DDL schema, column lists, identifier normalization, and row mappers."""

import re
from typing import Any

from llm_proxy.models import (
    ChatConversation,
    ChatMessage,
    InstanceRecord,
    McpServerRecord,
    NodeLease,
    NodeRecord,
    NotebookChunkRecord,
    NotebookNoteRecord,
    NotebookRecord,
    NotebookSourceRecord,
    RequestRecord,
    normalize_instance_model_catalog,
    sanitize_model_name,
)

_NODE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

_NODE_COLUMNS = """
    node_name, host, mac_address, broadcast_ip, wol_port,
    llm_base_url, health_path, max_active, max_queued, idle_seconds,
    last_activity_at, updated_at
""".strip()

_INSTANCE_COLUMNS = """
    instance_name, node_name, model_name, models, model_context_lengths, llm_base_url,
    health_path, max_active, max_queued, enabled, (api_key_encrypted <> '') AS has_api_key,
    updated_at, model_modalities
""".strip()

_REQUEST_COLUMNS = """
    id, node_name, instance_name, path, model, stream, status,
    request_json, response_json, assembled_text, error, job_id,
    created_at, completed_at
""".strip()

_CHAT_CONV_COLUMNS = """
    id, title, model, system_prompt, temperature, summary, summary_through_message_id,
    notebook_id, workspace_id, created_at, updated_at
""".strip()

_CHAT_MSG_COLUMNS = """
    id, conversation_id, role, content, reasoning, status, model, node_name, created_at, segments, metrics_text
""".strip()

_MCP_SERVER_COLUMNS = """
    server_name, transport, base_url, command, args, env_keys,
    enabled, allowed_tools, cached_tools, last_synced_at,
    (api_key_encrypted <> '') AS has_api_key, updated_at
""".strip()

_NOTEBOOK_SOURCE_COLUMNS = """
    s.id, s.notebook_id, s.title, s.source_type, s.content, s.enabled,
    (SELECT COUNT(*) FROM llm_notebook_chunks c WHERE c.source_id = s.id) AS chunk_count,
    s.content_sha256, s.token_count, s.chunking_mode, s.indexing_status,
    s.origin_conversation_id, s.created_at
""".strip()

_NOTEBOOK_CHUNK_COLUMNS = """
    id, notebook_id, source_id, chunk_index, title, content,
    context_summary, heading_path, token_count, start_char, end_char,
    embedding::text
""".strip()

_NOTEBOOK_NOTE_COLUMNS = """
    id, notebook_id, title, content, note_type, created_at
""".strip()

SCHEMA_SQL: str = """
CREATE TABLE IF NOT EXISTS llm_nodes (
    node_name TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    mac_address TEXT NOT NULL,
    broadcast_ip TEXT NOT NULL DEFAULT '192.168.1.255',
    wol_port INTEGER NOT NULL DEFAULT 9,
    llm_base_url TEXT NOT NULL,
    health_path TEXT NOT NULL DEFAULT '/health',
    max_active INTEGER NOT NULL DEFAULT 1,
    max_queued INTEGER NOT NULL DEFAULT 8,
    idle_seconds INTEGER NOT NULL DEFAULT 900,
    last_activity_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS llm_node_leases (
    lease_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    node_name TEXT NOT NULL REFERENCES llm_nodes(node_name) ON DELETE CASCADE,
    owner TEXT NOT NULL,
    request_id BIGINT,
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_llm_node_leases_node_expires
    ON llm_node_leases (node_name, expires_at);

DELETE FROM llm_node_leases a
USING llm_node_leases b
WHERE a.owner = 'ui-chat'
  AND b.owner = 'ui-chat'
  AND a.node_name = b.node_name
  AND (a.expires_at < b.expires_at OR (a.expires_at = b.expires_at AND a.lease_id < b.lease_id));

CREATE UNIQUE INDEX IF NOT EXISTS idx_llm_node_leases_ui_chat
    ON llm_node_leases (node_name, owner)
    WHERE owner = 'ui-chat';

CREATE TABLE IF NOT EXISTS llm_requests (
    id BIGSERIAL PRIMARY KEY,
    node_name TEXT NOT NULL,
    instance_name TEXT NOT NULL DEFAULT '',
    path TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    stream BOOLEAN NOT NULL DEFAULT FALSE,
    status TEXT NOT NULL,
    request_json JSONB NOT NULL,
    response_json JSONB,
    assembled_text TEXT,
    error TEXT,
    job_id BIGINT UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ
);

ALTER TABLE llm_requests
    ADD COLUMN IF NOT EXISTS instance_name TEXT NOT NULL DEFAULT '';

CREATE INDEX IF NOT EXISTS idx_llm_requests_node_created
    ON llm_requests (node_name, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_llm_requests_status
    ON llm_requests (status);

CREATE TABLE IF NOT EXISTS llm_instances (
    instance_name TEXT PRIMARY KEY,
    node_name TEXT NOT NULL REFERENCES llm_nodes(node_name) ON DELETE CASCADE,
    model_name TEXT NOT NULL DEFAULT '',
    models JSONB NOT NULL DEFAULT '[]'::jsonb,
    model_context_lengths JSONB NOT NULL DEFAULT '{}'::jsonb,
    model_upstream_ids JSONB NOT NULL DEFAULT '{}'::jsonb,
    model_modalities JSONB NOT NULL DEFAULT '{}'::jsonb,
    llm_base_url TEXT NOT NULL,
    health_path TEXT NOT NULL DEFAULT '/health',
    max_active INTEGER NOT NULL DEFAULT 1,
    max_queued INTEGER NOT NULL DEFAULT 8,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    api_key_encrypted TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE llm_instances
    ADD COLUMN IF NOT EXISTS models JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE llm_instances
    ADD COLUMN IF NOT EXISTS model_context_lengths JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE llm_instances
    ADD COLUMN IF NOT EXISTS model_upstream_ids JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE llm_instances
    ADD COLUMN IF NOT EXISTS model_modalities JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE llm_instances
    ADD COLUMN IF NOT EXISTS api_key_encrypted TEXT NOT NULL DEFAULT '';

CREATE INDEX IF NOT EXISTS idx_llm_instances_node_name
    ON llm_instances (node_name);

INSERT INTO llm_instances (
    instance_name, node_name, model_name, llm_base_url,
    health_path, max_active, max_queued
)
SELECT
    n.node_name || '-default', n.node_name, '', n.llm_base_url,
    n.health_path, n.max_active, n.max_queued
FROM llm_nodes n
WHERE n.llm_base_url <> ''
  AND NOT EXISTS (
      SELECT 1 FROM llm_instances i WHERE i.node_name = n.node_name
  )
ON CONFLICT (instance_name) DO NOTHING;

CREATE TABLE IF NOT EXISTS llm_chat_conversations (
    id BIGSERIAL PRIMARY KEY,
    title TEXT NOT NULL DEFAULT 'New Chat',
    model TEXT NOT NULL DEFAULT '',
    system_prompt TEXT NOT NULL DEFAULT '',
    temperature DOUBLE PRECISION NOT NULL DEFAULT 0.7,
    summary TEXT NOT NULL DEFAULT '',
    summary_through_message_id BIGINT NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE llm_chat_conversations
    ADD COLUMN IF NOT EXISTS summary TEXT NOT NULL DEFAULT '';
ALTER TABLE llm_chat_conversations
    ADD COLUMN IF NOT EXISTS summary_through_message_id BIGINT NOT NULL DEFAULT 0;
ALTER TABLE llm_chat_conversations
    ADD COLUMN IF NOT EXISTS notebook_id BIGINT;
ALTER TABLE llm_chat_conversations
    ADD COLUMN IF NOT EXISTS workspace_id BIGINT;
CREATE INDEX IF NOT EXISTS ix_llm_chat_conversations_workspace_id
    ON llm_chat_conversations (workspace_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS llm_chat_messages (
    id BIGSERIAL PRIMARY KEY,
    conversation_id BIGINT NOT NULL REFERENCES llm_chat_conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    reasoning TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'completed',
    model TEXT NOT NULL DEFAULT '',
    node_name TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE llm_chat_messages
    ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'completed';
ALTER TABLE llm_chat_messages
    ADD COLUMN IF NOT EXISTS segments JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE llm_chat_messages
    ADD COLUMN IF NOT EXISTS metrics_text TEXT NOT NULL DEFAULT '';

CREATE INDEX IF NOT EXISTS idx_llm_chat_messages_conv_id
    ON llm_chat_messages (conversation_id, id ASC);

CREATE TABLE IF NOT EXISTS llm_audit_log (
    id BIGSERIAL PRIMARY KEY,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_llm_audit_log_created_at
    ON llm_audit_log (created_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS llm_mcp_servers (
    server_name TEXT PRIMARY KEY,
    transport TEXT NOT NULL DEFAULT 'streamable_http',
    base_url TEXT NOT NULL DEFAULT '',
    command TEXT NOT NULL DEFAULT '',
    args JSONB NOT NULL DEFAULT '[]'::jsonb,
    env_keys JSONB NOT NULL DEFAULT '[]'::jsonb,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    allowed_tools JSONB NOT NULL DEFAULT '[]'::jsonb,
    cached_tools JSONB NOT NULL DEFAULT '[]'::jsonb,
    last_synced_at TIMESTAMPTZ,
    api_key_encrypted TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS llm_notebooks (
    id BIGSERIAL PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS llm_notebook_sources (
    id BIGSERIAL PRIMARY KEY,
    notebook_id BIGINT NOT NULL REFERENCES llm_notebooks(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    source_type TEXT NOT NULL DEFAULT 'text',
    content TEXT NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    content_sha256 TEXT NOT NULL DEFAULT '',
    token_count INTEGER NOT NULL DEFAULT 0,
    chunking_mode TEXT NOT NULL DEFAULT 'structural',
    indexing_status TEXT NOT NULL DEFAULT 'ready_fast',
    origin_conversation_id BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE llm_notebook_sources
    ADD COLUMN IF NOT EXISTS content_sha256 TEXT NOT NULL DEFAULT '';
ALTER TABLE llm_notebook_sources
    ADD COLUMN IF NOT EXISTS token_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE llm_notebook_sources
    ADD COLUMN IF NOT EXISTS chunking_mode TEXT NOT NULL DEFAULT 'structural';
ALTER TABLE llm_notebook_sources
    ADD COLUMN IF NOT EXISTS indexing_status TEXT NOT NULL DEFAULT 'ready_fast';
ALTER TABLE llm_notebook_sources
    ADD COLUMN IF NOT EXISTS origin_conversation_id BIGINT;

CREATE INDEX IF NOT EXISTS idx_llm_notebook_sources_sha
    ON llm_notebook_sources (notebook_id, content_sha256);

CREATE TABLE IF NOT EXISTS llm_notebook_chunks (
    id BIGSERIAL PRIMARY KEY,
    notebook_id BIGINT NOT NULL REFERENCES llm_notebooks(id) ON DELETE CASCADE,
    source_id BIGINT NOT NULL REFERENCES llm_notebook_sources(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    context_summary TEXT NOT NULL DEFAULT '',
    heading_path TEXT NOT NULL DEFAULT '',
    token_count INTEGER NOT NULL DEFAULT 0,
    start_char INTEGER NOT NULL DEFAULT 0,
    end_char INTEGER NOT NULL DEFAULT 0,
    search_tsv tsvector GENERATED ALWAYS AS (
        to_tsvector('english', coalesce(title, '') || ' ' || coalesce(content, ''))
    ) STORED,
    embedding vector
);

ALTER TABLE llm_notebook_chunks
    ADD COLUMN IF NOT EXISTS context_summary TEXT NOT NULL DEFAULT '';
ALTER TABLE llm_notebook_chunks
    ADD COLUMN IF NOT EXISTS heading_path TEXT NOT NULL DEFAULT '';
ALTER TABLE llm_notebook_chunks
    ADD COLUMN IF NOT EXISTS token_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE llm_notebook_chunks
    ADD COLUMN IF NOT EXISTS start_char INTEGER NOT NULL DEFAULT 0;
ALTER TABLE llm_notebook_chunks
    ADD COLUMN IF NOT EXISTS end_char INTEGER NOT NULL DEFAULT 0;

CREATE INDEX IF NOT EXISTS idx_llm_notebook_chunks_tsv
    ON llm_notebook_chunks USING GIN (search_tsv);

CREATE INDEX IF NOT EXISTS idx_llm_notebook_chunks_ctx_tsv
    ON llm_notebook_chunks USING GIN (to_tsvector('english', coalesce(context_summary, '')));

CREATE INDEX IF NOT EXISTS idx_llm_notebook_chunks_nb_src
    ON llm_notebook_chunks (notebook_id, source_id, chunk_index ASC);

CREATE TABLE IF NOT EXISTS llm_notebook_notes (
    id BIGSERIAL PRIMARY KEY,
    notebook_id BIGINT NOT NULL REFERENCES llm_notebooks(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    note_type TEXT NOT NULL DEFAULT 'note',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_llm_notebook_notes_nb_id
    ON llm_notebook_notes (notebook_id, id DESC);

CREATE TABLE IF NOT EXISTS llm_workspaces (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    root_path TEXT NOT NULL,
    trust_preset TEXT NOT NULL DEFAULT 'balanced',
    linked_notebook_id BIGINT REFERENCES llm_notebooks(id) ON DELETE SET NULL,
    command_whitelist JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE llm_workspaces
    ADD COLUMN IF NOT EXISTS command_whitelist JSONB NOT NULL DEFAULT '[]'::jsonb;

CREATE TABLE IF NOT EXISTS llm_agent_runs (
    id BIGSERIAL PRIMARY KEY,
    workspace_id BIGINT NOT NULL REFERENCES llm_workspaces(id) ON DELETE CASCADE,
    conversation_id BIGINT NOT NULL REFERENCES llm_chat_conversations(id) ON DELETE CASCADE,
    mode TEXT NOT NULL DEFAULT 'build',
    status TEXT NOT NULL DEFAULT 'running',
    plan_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    checkpoint_ref TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_llm_agent_runs_ws_created
    ON llm_agent_runs (workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS llm_agent_approvals (
    id BIGSERIAL PRIMARY KEY,
    run_id BIGINT NOT NULL REFERENCES llm_agent_runs(id) ON DELETE CASCADE,
    tool_name TEXT NOT NULL,
    args_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    risk_level TEXT NOT NULL DEFAULT 'caution',
    status TEXT NOT NULL DEFAULT 'pending',
    scope TEXT NOT NULL DEFAULT 'once',
    pattern TEXT NOT NULL DEFAULT '',
    feedback TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    resolved_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_llm_agent_approvals_run_status
    ON llm_agent_approvals (run_id, status);

CREATE TABLE IF NOT EXISTS llm_workspace_chunks (
    id BIGSERIAL PRIMARY KEY,
    workspace_id BIGINT NOT NULL REFERENCES llm_workspaces(id) ON DELETE CASCADE,
    file_path TEXT NOT NULL,
    chunk_index INTEGER NOT NULL DEFAULT 0,
    symbol_name TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    content_sha256 TEXT NOT NULL DEFAULT '',
    start_line INTEGER NOT NULL DEFAULT 1,
    end_line INTEGER NOT NULL DEFAULT 1,
    search_tsv TSVECTOR GENERATED ALWAYS AS (
        to_tsvector('english', coalesce(file_path, '') || ' ' || coalesce(symbol_name, '') || ' ' || coalesce(content, ''))
    ) STORED,
    embedding vector,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_llm_workspace_chunks_ws_path
    ON llm_workspace_chunks (workspace_id, file_path);

CREATE INDEX IF NOT EXISTS idx_llm_workspace_chunks_tsv
    ON llm_workspace_chunks USING GIN (search_tsv);
""".strip()


def normalize_node_name(name: str) -> str:
    """Normalize and validate a managed GPU node or instance identifier."""
    normalized = name.strip().lower()
    if not _NODE_NAME_RE.fullmatch(normalized):
        raise ValueError(
            "Invalid node name; expected 1-64 characters matching [a-z0-9][a-z0-9_-]*"
        )
    return normalized


def _row_to_node(row: tuple[Any, ...]) -> NodeRecord:
    return NodeRecord(
        node_name=row[0],
        host=row[1],
        mac_address=row[2],
        broadcast_ip=row[3],
        wol_port=row[4],
        llm_base_url=row[5],
        health_path=row[6],
        max_active=row[7],
        max_queued=row[8],
        idle_seconds=row[9],
        last_activity_at=row[10],
        updated_at=row[11],
    )


def _row_to_instance(row: tuple[Any, ...]) -> InstanceRecord:
    raw_models = row[3] if isinstance(row[3], list) else []
    raw_ctx = row[4] if isinstance(row[4], dict) else {}
    clean_models, ctx_map, _ = normalize_instance_model_catalog(
        [str(m) for m in raw_models],
        raw_ctx,
    )
    raw_modalities = (
        row[12] if len(row) > 12 and isinstance(row[12], dict) else {}
    )
    clean_modalities: dict[str, list[str]] = {}
    for k, v in raw_modalities.items():
        if isinstance(v, list):
            clean_key = sanitize_model_name(str(k))
            if clean_key:
                clean_modalities[clean_key] = [
                    str(m).strip().lower() for m in v if str(m).strip()
                ]
    return InstanceRecord(
        instance_name=row[0],
        node_name=row[1],
        model_name=sanitize_model_name(str(row[2] or "")),
        models=clean_models,
        model_context_lengths=ctx_map,
        model_modalities=clean_modalities,
        llm_base_url=row[5],
        health_path=row[6],
        max_active=row[7],
        max_queued=row[8],
        enabled=row[9],
        has_api_key=bool(row[10]),
        updated_at=row[11],
    )


def _parse_vector_text(raw: str | None) -> list[float] | None:
    if not raw:
        return None
    stripped = raw.strip().strip("[]")
    if not stripped:
        return None
    return [float(part) for part in stripped.split(",")]


def _row_to_notebook(row: tuple[Any, ...]) -> NotebookRecord:
    return NotebookRecord(
        id=int(row[0]),
        title=str(row[1]),
        description=str(row[2] or ""),
        source_count=int(row[3] or 0),
        note_count=int(row[4] or 0),
        created_at=row[5],
        updated_at=row[6],
    )


def _row_to_notebook_source(row: tuple[Any, ...]) -> NotebookSourceRecord:
    return NotebookSourceRecord(
        id=int(row[0]),
        notebook_id=int(row[1]),
        title=str(row[2]),
        source_type=row[3],
        content=str(row[4]),
        enabled=bool(row[5]),
        chunk_count=int(row[6] or 0),
        content_sha256=str(row[7] or ""),
        token_count=int(row[8] or 0),
        chunking_mode=row[9] or "structural",
        indexing_status=row[10] or "ready_fast",
        origin_conversation_id=int(row[11]) if row[11] is not None else None,
        created_at=row[12],
    )


def _row_to_notebook_chunk(row: tuple[Any, ...]) -> NotebookChunkRecord:
    return NotebookChunkRecord(
        id=int(row[0]),
        notebook_id=int(row[1]),
        source_id=int(row[2]),
        chunk_index=int(row[3] or 0),
        title=str(row[4]),
        content=str(row[5]),
        context_summary=str(row[6] or ""),
        heading_path=str(row[7] or ""),
        token_count=int(row[8] or 0),
        start_char=int(row[9] or 0),
        end_char=int(row[10] or 0),
        embedding=_parse_vector_text(row[11] if isinstance(row[11], str) else None),
    )


def _row_to_notebook_note(row: tuple[Any, ...]) -> NotebookNoteRecord:
    return NotebookNoteRecord(
        id=int(row[0]),
        notebook_id=int(row[1]),
        title=str(row[2]),
        content=str(row[3]),
        note_type=row[4],
        created_at=row[5],
    )


def _row_to_lease(row: tuple[Any, ...]) -> NodeLease:
    return NodeLease(
        lease_id=row[0],
        node_name=row[1],
        owner=row[2],
        request_id=row[3],
        expires_at=row[4],
    )


def _row_to_request(row: tuple[Any, ...]) -> RequestRecord:
    return RequestRecord(
        id=row[0],
        node_name=row[1],
        instance_name=str(row[2] or ""),
        path=row[3],
        model=row[4],
        stream=row[5],
        status=row[6],
        request_json=row[7],
        response_json=row[8],
        assembled_text=row[9],
        error=row[10],
        job_id=row[11],
        created_at=row[12],
        completed_at=row[13],
    )


def _row_to_chat_conversation(row: tuple[Any, ...]) -> ChatConversation:
    return ChatConversation(
        id=row[0],
        title=row[1],
        model=row[2],
        system_prompt=row[3],
        temperature=float(row[4]),
        summary=str(row[5] or ""),
        summary_through_message_id=int(row[6] or 0),
        notebook_id=int(row[7]) if row[7] is not None else None,
        workspace_id=int(row[8]) if row[8] is not None else None,
        created_at=row[9],
        updated_at=row[10],
    )


def _row_to_chat_message(row: tuple[Any, ...]) -> ChatMessage:
    raw_segments = row[9] if len(row) > 9 and isinstance(row[9], list) else []
    segments = [
        {"type": str(seg.get("type", "")), "text": str(seg.get("text", ""))}
        for seg in raw_segments
        if isinstance(seg, dict)
    ]
    return ChatMessage(
        id=row[0],
        conversation_id=row[1],
        role=row[2],
        content=row[3],
        reasoning=row[4],
        status=str(row[5] or "completed"),
        model=row[6],
        node_name=row[7],
        created_at=row[8],
        segments=segments,
        metrics_text=str(row[10] or "") if len(row) > 10 else "",
    )


def _row_to_mcp_server(row: tuple[Any, ...]) -> McpServerRecord:
    return McpServerRecord(
        server_name=row[0],
        transport=row[1],
        base_url=str(row[2] or ""),
        command=str(row[3] or ""),
        args=[str(x) for x in row[4]] if isinstance(row[4], list) else [],
        env_keys=[str(x) for x in row[5]] if isinstance(row[5], list) else [],
        enabled=bool(row[6]),
        allowed_tools=[str(x) for x in row[7]] if isinstance(row[7], list) else [],
        cached_tools=[t for t in row[8] if isinstance(t, dict)]
        if isinstance(row[8], list)
        else [],
        last_synced_at=row[9],
        has_api_key=bool(row[10]),
        updated_at=row[11],
    )


def _parse_vector_text(raw: str | None) -> list[float] | None:
    if not raw:
        return None
    stripped = raw.strip().strip("[]")
    if not stripped:
        return None
    return [float(part) for part in stripped.split(",")]


def _row_to_notebook(row: tuple[Any, ...]) -> NotebookRecord:
    return NotebookRecord(
        id=int(row[0]),
        title=str(row[1]),
        description=str(row[2] or ""),
        source_count=int(row[3] or 0),
        note_count=int(row[4] or 0),
        created_at=row[5],
        updated_at=row[6],
    )


def _row_to_notebook_source(row: tuple[Any, ...]) -> NotebookSourceRecord:
    return NotebookSourceRecord(
        id=int(row[0]),
        notebook_id=int(row[1]),
        title=str(row[2]),
        source_type=row[3],
        content=str(row[4]),
        enabled=bool(row[5]),
        chunk_count=int(row[6] or 0),
        content_sha256=str(row[7] or ""),
        token_count=int(row[8] or 0),
        chunking_mode=row[9] or "structural",
        indexing_status=row[10] or "ready_fast",
        origin_conversation_id=int(row[11]) if row[11] is not None else None,
        created_at=row[12],
    )


def _row_to_notebook_chunk(row: tuple[Any, ...]) -> NotebookChunkRecord:
    return NotebookChunkRecord(
        id=int(row[0]),
        notebook_id=int(row[1]),
        source_id=int(row[2]),
        chunk_index=int(row[3] or 0),
        title=str(row[4]),
        content=str(row[5]),
        context_summary=str(row[6] or ""),
        heading_path=str(row[7] or ""),
        token_count=int(row[8] or 0),
        start_char=int(row[9] or 0),
        end_char=int(row[10] or 0),
        embedding=_parse_vector_text(row[11] if isinstance(row[11], str) else None),
    )


def _row_to_notebook_note(row: tuple[Any, ...]) -> NotebookNoteRecord:
    return NotebookNoteRecord(
        id=int(row[0]),
        notebook_id=int(row[1]),
        title=str(row[2]),
        content=str(row[3]),
        note_type=row[4],
        created_at=row[5],
    )
