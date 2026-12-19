"""Phase 1 unit tests for schema DDL, Database repository, and NodeSelector."""

from datetime import UTC, datetime, timedelta
from typing import Any, Self
from uuid import uuid4

import pytest

from llm_proxy.db import SCHEMA_SQL, Database, NodeSelector, normalize_node_name
from llm_proxy.models import (
    NodeNotFoundError,
    NodeUpsertRequest,
    NoNodesConfiguredError,
)
from tests.conftest import FakeDatabase, make_node


class FakeAsyncCursor:
    """Fake psycopg async cursor recording executed SQL and yielding scripted rows/rowcounts."""

    def __init__(
        self,
        script: list[list[tuple[Any, ...]] | int | None] | None = None,
    ) -> None:
        self.executed: list[tuple[str, Any]] = []
        self._script = list(script or [])
        self._current_rows: list[tuple[Any, ...]] = []
        self.rowcount: int = 0

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def execute(self, query: str, params: Any = None) -> None:
        self.executed.append((query, params))
        if self._script:
            entry = self._script.pop(0)
            if isinstance(entry, int):
                self._current_rows = []
                self.rowcount = entry
            elif entry is not None:
                self._current_rows = list(entry)
                self.rowcount = len(self._current_rows)
            else:
                self._current_rows = []
                self.rowcount = 0
        else:
            self._current_rows = []
            self.rowcount = 0

    async def fetchone(self) -> tuple[Any, ...] | None:
        return self._current_rows[0] if self._current_rows else None

    async def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._current_rows)


class FakeAsyncConnection:
    """Fake psycopg async connection exposing cursor() and transaction()."""

    def __init__(self, cursor: FakeAsyncCursor) -> None:
        self._cursor = cursor

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    def cursor(self, *args: object, **kwargs: object) -> FakeAsyncCursor:
        return self._cursor

    async def execute(self, query: str, params: Any = None) -> FakeAsyncCursor:
        await self._cursor.execute(query, params)
        return self._cursor

    async def commit(self) -> None:
        return None


class FakeAsyncPool:
    """Fake psycopg_pool.AsyncConnectionPool."""

    def __init__(self, cursor: FakeAsyncCursor) -> None:
        self.cursor_obj = cursor
        self.opened = False
        self.closed = False

    async def open(self) -> None:
        self.opened = True

    async def close(self) -> None:
        self.closed = True

    def connection(self) -> FakeAsyncConnection:
        return FakeAsyncConnection(self.cursor_obj)


def test_schema_sql_contains_expected_tables_and_columns() -> None:
    """Schema SQL creates llm_nodes, llm_node_leases, and llm_requests idempotently."""
    sql = SCHEMA_SQL.lower()
    assert "create table if not exists llm_nodes" in sql
    assert "create table if not exists llm_node_leases" in sql
    assert "create table if not exists llm_requests" in sql
    assert "last_activity_at" in sql
    assert "job_id" in sql

    uninitialized_db = Database("postgresql://user:pass@127.0.0.1:5432/db")
    with pytest.raises(RuntimeError, match="not initialized"):
        uninitialized_db._require_pool()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("gpu-1", "gpu-1"),
        ("  GPU-Main_1  ", "gpu-main_1"),
        ("Node01", "node01"),
    ],
)
def test_normalize_node_name_accepts_valid_slugs(raw: str, expected: str) -> None:
    """Valid node names are trimmed and lowercased."""
    assert normalize_node_name(raw) == expected


@pytest.mark.parametrize(
    "bad_name",
    ["", "   ", "gpu 1", "gpu/1", "../etc", "gpu;drop", "gpu.1"],
)
def test_normalize_node_name_rejects_invalid_names(bad_name: str) -> None:
    """Empty, whitespace, or unsafe characters are rejected."""
    with pytest.raises(ValueError):
        normalize_node_name(bad_name)


async def test_database_migrations_and_node_crud() -> None:
    """Database runs migrations and performs node CRUD against the async pool."""
    now = datetime.now(UTC)
    node_row = (
        "gpu-1",
        "192.168.1.150",
        "aa:bb:cc:dd:ee:ff",
        "192.168.1.255",
        9,
        "http://192.168.1.150:8000",
        "/health",
        1,
        8,
        900,
        now,
        now,
    )
    cursor = FakeAsyncCursor(
        script=[
            None,  # run_migrations
            [node_row],  # upsert_node
            [node_row],  # get_node
            [node_row],  # list_nodes
            [(1,)],  # delete_node (or rowcount/returning)
        ]
    )
    pool = FakeAsyncPool(cursor)
    db = Database(pool=pool)

    await db.run_migrations()
    assert any("llm_nodes" in sql.lower() for sql, _ in cursor.executed)

    upserted = await db.upsert_node(
        "GPU-1",
        NodeUpsertRequest(
            host="192.168.1.150",
            mac_address="AA:BB:CC:DD:EE:FF",
            llm_base_url="http://192.168.1.150:8000",
        ),
        mac_address="aa:bb:cc:dd:ee:ff",
    )
    assert upserted.node_name == "gpu-1"
    assert upserted.mac_address == "aa:bb:cc:dd:ee:ff"

    fetched = await db.get_node("gpu-1")
    assert fetched is not None
    assert fetched.host == "192.168.1.150"

    listed = await db.list_nodes()
    assert [n.node_name for n in listed] == ["gpu-1"]

    deleted = await db.delete_node("gpu-1")
    assert deleted is True


async def test_database_lease_lifecycle_and_idle_candidates() -> None:
    """Database creates, refreshes, releases, prunes leases, and filters idle nodes."""
    now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)
    lease_id = uuid4()
    old_activity = now - timedelta(seconds=1000)
    node_row = (
        "gpu-1",
        "192.168.1.150",
        "aa:bb:cc:dd:ee:ff",
        "192.168.1.255",
        9,
        "http://192.168.1.150:8000",
        "/health",
        1,
        8,
        900,
        old_activity,
        old_activity,
    )
    cursor = FakeAsyncCursor(
        script=[
            [
                (lease_id, "gpu-1", "proxy", 42, now + timedelta(seconds=60))
            ],  # acquire_lease
            [(lease_id,)],  # refresh_lease
            [(1,)],  # count_active_leases
            [("gpu-1",)],  # release_lease
            [(2,)],  # prune_expired_leases
            [node_row],  # get_idle_candidates
        ]
    )
    db = Database(pool=FakeAsyncPool(cursor))

    lease = await db.acquire_lease(
        "gpu-1", owner="proxy", ttl_seconds=60, request_id=42
    )
    assert lease.node_name == "gpu-1"
    assert lease.owner == "proxy"
    assert lease.request_id == 42

    refreshed = await db.refresh_lease(lease.lease_id, ttl_seconds=60)
    assert refreshed is True

    active_count = await db.count_active_leases("gpu-1")
    assert active_count == 1

    await db.release_lease(lease.lease_id)
    pruned = await db.prune_expired_leases()
    assert isinstance(pruned, int)

    candidates = await db.get_idle_candidates()
    assert [c.node_name for c in candidates] == ["gpu-1"]
    assert any("llm_node_leases" in sql.lower() for sql, _ in cursor.executed)


async def test_database_request_logging_and_filtering() -> None:
    """Database creates, transitions, links job IDs, and queries llm_requests rows."""
    now = datetime.now(UTC)
    req_row = (
        10,
        "gpu-1",
        "",
        "/v1/chat/completions",
        "qwen-32b",
        False,
        "queued",
        {"model": "qwen-32b", "messages": [{"role": "user", "content": "hi"}]},
        None,
        None,
        None,
        None,
        now,
        None,
    )
    completed_row = (
        10,
        "gpu-1",
        "",
        "/v1/chat/completions",
        "qwen-32b",
        False,
        "completed",
        {"model": "qwen-32b", "messages": [{"role": "user", "content": "hi"}]},
        {"id": "cmpl-1", "choices": [{"message": {"content": "hello"}}]},
        None,
        None,
        555,
        now,
        now,
    )
    cursor = FakeAsyncCursor(
        script=[
            [req_row],  # create_request
            None,  # mark_request_running
            [(10,)],  # claim_queued_request (True)
            [],  # claim_queued_request (False)
            None,  # set_request_job_id
            None,  # complete_request
            [completed_row],  # get_request
            [completed_row],  # get_request_by_job_id
            [completed_row],  # list_requests
        ]
    )
    db = Database(pool=FakeAsyncPool(cursor))

    created = await db.create_request(
        node_name="gpu-1",
        path="/v1/chat/completions",
        model="qwen-32b",
        stream=False,
        status="queued",
        request_json={
            "model": "qwen-32b",
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    assert created.id == 10
    assert created.status == "queued"

    await db.mark_request_running(10)
    assert await db.claim_queued_request(10) is True
    assert await db.claim_queued_request(10) is False
    await db.set_request_job_id(10, 555)
    await db.complete_request(
        10,
        status="completed",
        response_json={"id": "cmpl-1", "choices": [{"message": {"content": "hello"}}]},
    )

    by_id = await db.get_request(10)
    assert by_id is not None and by_id.status == "completed"

    by_job = await db.get_request_by_job_id(555)
    assert by_job is not None and by_job.job_id == 555

    listed = await db.list_requests(
        node_name="gpu-1", status="completed", limit=10, offset=0
    )
    assert len(listed) == 1
    assert listed[0].id == 10


async def test_node_selector_single_explicit_empty_and_round_robin() -> None:
    """NodeSelector handles 0 nodes, explicit lookup, single node, and round-robin."""
    empty_db = FakeDatabase(initial_nodes=[])
    empty_selector = NodeSelector(empty_db)
    with pytest.raises(NoNodesConfiguredError):
        await empty_selector.select_node()

    node1 = make_node("gpu-1", host="192.168.1.150")
    single_db = FakeDatabase(initial_nodes=[node1])
    single_selector = NodeSelector(single_db)

    assert (await single_selector.select_node()).node_name == "gpu-1"
    assert (await single_selector.select_node("GPU-1")).node_name == "gpu-1"

    with pytest.raises(NodeNotFoundError):
        await single_selector.select_node("missing-node")

    node2 = make_node("gpu-2", host="192.168.1.151", mac_address="11:22:33:44:55:66")
    multi_db = FakeDatabase(initial_nodes=[node1, node2])
    multi_selector = NodeSelector(multi_db)

    picks = [
        (await multi_selector.select_node()).node_name,
        (await multi_selector.select_node()).node_name,
        (await multi_selector.select_node()).node_name,
    ]
    assert picks == ["gpu-1", "gpu-2", "gpu-1"]


async def _connect_pg_for_integration() -> tuple[Database, str]:
    """Open a real Postgres Database connection for integration tests or skip if unreachable."""
    import os
    import uuid

    import psycopg
    from cryptography.fernet import Fernet
    from psycopg import Error as PsycopgError

    from llm_proxy.crypto import SecretBox

    dsn = os.environ.get("TEST_DATABASE_URL", "").strip() or os.environ.get(
        "DATABASE_URL",
        "postgresql://llm_proxy:llm_proxy_dev@127.0.0.1:5435/llm_proxy",
    )
    try:
        async with await psycopg.AsyncConnection.connect(
            dsn, connect_timeout=2
        ) as conn:
            await conn.execute("SELECT 1")
    except (
        OSError,
        RuntimeError,
        PsycopgError,
    ) as exc:  # pragma: no cover - skipped only when Postgres is absent
        pytest.skip(f"Postgres unavailable for integration test: {exc}")

    box = SecretBox(Fernet.generate_key().decode("ascii"))
    db = Database(dsn, secret_box=box)
    await db.open()
    await db.run_migrations()
    return db, uuid.uuid4().hex[:10]


async def test_postgres_integration_leases_slots_batch_prune_rotate_and_chat_recovery() -> (
    None
):
    """Real-Postgres integration test for leases, slots, batch filter, pruning, key rotation, and chat recovery."""
    import asyncio

    from llm_proxy.models import InstanceUpsertRequest, NodeUpsertRequest

    db, tag = await _connect_pg_for_integration()
    node_name = f"it-pg-node-{tag}"
    inst_name = f"it-pg-inst-{tag}"
    conv_id: int | None = None
    req_ids: list[int] = []

    try:
        await db.upsert_node(
            node_name,
            NodeUpsertRequest(
                host="192.168.1.250",
                mac_address="aa:bb:cc:dd:ee:01",
                llm_base_url="http://192.168.1.250:8000",
                max_active=1,
            ),
            "aa:bb:cc:dd:ee:01",
        )
        await db.upsert_instance(
            inst_name,
            InstanceUpsertRequest(
                node_name=node_name,
                model_name="qwen-32b",
                llm_base_url="http://192.168.1.250:8001",
                api_key="pg-secret-v1",
                max_active=1,
            ),
        )

        # 1. renew_or_acquire_lease
        l1 = await db.renew_or_acquire_lease(
            node_name=node_name, owner="ui-chat", ttl_seconds=60
        )
        l2 = await db.renew_or_acquire_lease(
            node_name=node_name, owner="ui-chat", ttl_seconds=300
        )
        assert l2.lease_id == l1.lease_id
        assert l2.expires_at >= l1.expires_at

        # 2. hold_execution_slot serializes concurrent holders cleanly
        order: list[str] = []

        async def _slot_worker(label: str, delay: float) -> None:
            async with db.hold_execution_slot(f"instance:{inst_name}", max_active=1):
                order.append(f"{label}-enter")
                await asyncio.sleep(delay)
                order.append(f"{label}-exit")

        await asyncio.gather(_slot_worker("a", 0.05), _slot_worker("b", 0.01))
        assert order in (
            ["a-enter", "a-exit", "b-enter", "b-exit"],
            ["b-enter", "b-exit", "a-enter", "a-exit"],
        )

        # 3. list_requests(batch_only=True) and prune_old_requests
        proxy_req = await db.create_request(
            node_name=node_name,
            instance_name=inst_name,
            path="/v1/chat/completions",
            model="qwen-32b",
            stream=False,
            status="completed",
            request_json={"model": "qwen-32b"},
        )
        batch_req = await db.create_request(
            node_name=node_name,
            instance_name=inst_name,
            path="/v1/chat/completions",
            model="qwen-32b",
            stream=False,
            status="queued",
            request_json={"model": "qwen-32b"},
        )
        req_ids.extend([proxy_req.id, batch_req.id])
        await db.set_request_job_id(batch_req.id, 999000 + batch_req.id)

        batch_rows = await db.list_requests(
            node_name=node_name, batch_only=True, limit=20
        )
        assert [r.id for r in batch_rows] == [batch_req.id]

        # Backdate proxy_req and verify prune_old_requests removes only old rows
        async with db._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE llm_requests SET created_at = NOW() - INTERVAL '10 days' WHERE id = %s",
                    (proxy_req.id,),
                )
            await conn.commit()
        pruned = await db.prune_old_requests(7)
        assert pruned >= 1
        assert await db.get_request(proxy_req.id) is None
        assert await db.get_request(batch_req.id) is not None

        # 4. rotate_instance_api_keys
        rotated = await db.rotate_instance_api_keys()
        assert rotated >= 1
        assert await db.get_instance_api_key(inst_name) == "pg-secret-v1"

        # 5. mark_stale_streaming_messages_stopped
        conv = await db.create_conversation(title=f"IT Chat {tag}", model="qwen-32b")
        conv_id = conv.id
        streaming_msg = await db.add_chat_message(
            conv.id, role="assistant", content="partial", status="streaming"
        )
        done_msg = await db.add_chat_message(
            conv.id, role="assistant", content="done", status="completed"
        )
        marked = await db.mark_stale_streaming_messages_stopped()
        assert marked >= 1
        s_after = await db.get_chat_message(streaming_msg.id)
        d_after = await db.get_chat_message(done_msg.id)
        assert s_after is not None and s_after.status == "stopped"
        assert d_after is not None and d_after.status == "completed"
    finally:
        async with db._require_pool().connection() as conn:
            async with conn.cursor() as cur:
                if conv_id is not None:
                    await cur.execute(
                        "DELETE FROM llm_chat_conversations WHERE id = %s", (conv_id,)
                    )
                if req_ids:
                    await cur.execute(
                        "DELETE FROM llm_requests WHERE id = ANY(%s)", (req_ids,)
                    )
                await cur.execute(
                    "DELETE FROM llm_node_leases WHERE node_name = %s", (node_name,)
                )
                await cur.execute(
                    "DELETE FROM llm_instances WHERE instance_name = %s", (inst_name,)
                )
                await cur.execute(
                    "DELETE FROM llm_nodes WHERE node_name = %s", (node_name,)
                )
            await conn.commit()
        await db.close()


async def test_mcp_and_notebooks_repository_sql_paths() -> None:
    """McpRepositoryMixin and NotebooksRepositoryMixin issue expected parameterized SQL."""
    from llm_proxy.models import (
        McpServerUpsertRequest,
        NotebookUpsertRequest,
    )

    now = datetime(2026, 12, 12, tzinfo=UTC)
    assert "CREATE TABLE IF NOT EXISTS llm_mcp_servers" in SCHEMA_SQL
    assert "CREATE EXTENSION IF NOT EXISTS vector" in SCHEMA_SQL
    assert "CREATE TABLE IF NOT EXISTS llm_notebooks" in SCHEMA_SQL
    assert "CREATE TABLE IF NOT EXISTS llm_notebook_sources" in SCHEMA_SQL
    assert "CREATE TABLE IF NOT EXISTS llm_notebook_chunks" in SCHEMA_SQL
    assert "CREATE TABLE IF NOT EXISTS llm_notebook_notes" in SCHEMA_SQL

    mcp_row = (
        "infravision",
        "streamable_http",
        "http://192.168.1.50:8080/mcp",
        "",
        [],
        [],
        True,
        ["get_metrics"],
        [],
        None,
        False,
        now,
    )
    nb_row = (1, "Story Lore", "World", 0, 0, now, now)
    cursor = FakeAsyncCursor(script=[[mcp_row], [(1,)], [nb_row], []])
    db = Database("postgresql://user:pass@localhost/db", pool=FakeAsyncPool(cursor))

    saved_mcp = await db.upsert_mcp_server(
        "infravision",
        McpServerUpsertRequest(
            transport="streamable_http",
            base_url="http://192.168.1.50:8080/mcp",
            allowed_tools=["get_metrics"],
        ),
    )
    assert saved_mcp.server_name == "infravision"
    assert "INSERT INTO llm_mcp_servers" in cursor.executed[0][0]

    saved_nb = await db.create_notebook(
        NotebookUpsertRequest(title="Story Lore", description="World"),
    )
    assert saved_nb.id == 1
    assert "INSERT INTO llm_notebooks" in cursor.executed[1][0]

    hits = await db.search_notebook_chunks_lexical(1, "aldervale")
    assert hits == []
    assert "websearch_to_tsquery" in cursor.executed[3][0]


async def test_database_instance_and_mcp_crud_sql_paths() -> None:
    """Database instance and MCP repository methods issue parameterized SQL for full CRUD."""
    from llm_proxy.models import InstanceUpsertRequest

    now = datetime(2026, 12, 14, tzinfo=UTC)
    node_row = (
        "gpu-1",
        "192.168.1.150",
        "aa:bb:cc:dd:ee:ff",
        "192.168.1.255",
        9,
        "http://192.168.1.150:8000",
        "/health",
        1,
        8,
        900,
        now,
        now,
    )
    inst_row = (
        "vllm-main",
        "gpu-1",
        "qwen-32b",
        ["qwen-32b"],
        {"qwen-32b": 32768},
        "http://192.168.1.150:8000",
        "/health",
        1,
        8,
        True,
        True,
        now,
    )
    mcp_row = (
        "infravision",
        "streamable_http",
        "http://192.168.1.50:8080/mcp",
        "",
        [],
        [],
        True,
        ["get_metrics"],
        [],
        None,
        False,
        now,
    )
    cursor = FakeAsyncCursor(
        script=[
            [node_row],  # upsert_instance -> get_node
            [inst_row],  # upsert_instance -> INSERT ... RETURNING
            [inst_row],  # get_instance (found)
            [],  # get_instance (None)
            [inst_row],  # list_instances()
            [inst_row],  # list_instances(node_name)
            1,  # delete_instance (True)
            0,  # delete_instance (False)
            [mcp_row],  # get_mcp_server (found)
            [],  # get_mcp_server (None)
            [mcp_row],  # list_mcp_servers()
            1,  # delete_mcp_server (True)
            0,  # delete_mcp_server (False)
        ]
    )
    db = Database("postgresql://user:pass@localhost/db", pool=FakeAsyncPool(cursor))

    saved_inst = await db.upsert_instance(
        "vllm-main",
        InstanceUpsertRequest(
            node_name="gpu-1",
            model_name="qwen-32b",
            llm_base_url="http://192.168.1.150:8000",
            api_key="secret",
        ),
    )
    assert saved_inst.instance_name == "vllm-main"
    assert (await db.get_instance("vllm-main")) is not None
    assert (await db.get_instance("missing")) is None
    assert [i.instance_name for i in await db.list_instances()] == ["vllm-main"]
    assert [i.instance_name for i in await db.list_instances(node_name="gpu-1")] == [
        "vllm-main"
    ]
    assert await db.delete_instance("vllm-main") is True
    assert await db.delete_instance("vllm-main") is False

    assert (await db.get_mcp_server("infravision")) is not None
    assert (await db.get_mcp_server("missing")) is None
    assert [m.server_name for m in await db.list_mcp_servers()] == ["infravision"]
    assert await db.delete_mcp_server("infravision") is True
    assert await db.delete_mcp_server("infravision") is False

    sqls = [sql for sql, _ in cursor.executed]
    assert any("INSERT INTO llm_instances" in s for s in sqls)
    assert any("WHERE node_name = %s ORDER BY instance_name" in s for s in sqls)
    assert any("DELETE FROM llm_instances" in s for s in sqls)
    assert any("FROM llm_mcp_servers ORDER BY server_name" in s for s in sqls)
    assert any("DELETE FROM llm_mcp_servers" in s for s in sqls)

    # Single-query dispatch meta fetches decrypted key and mapped upstream model ID together
    meta_cursor = FakeAsyncCursor(
        script=[[("enc-tok", {"qwen-32b": "/models/Qwen32B.gguf"})]]
    )
    meta_db = Database(
        "postgresql://user:pass@localhost/db", pool=FakeAsyncPool(meta_cursor)
    )
    meta_db.secret_box.decrypt = lambda ct: f"dec:{ct}"  # type: ignore[method-assign]
    tok, up_model = await meta_db.get_instance_dispatch_meta("vllm-main", "qwen-32b")
    assert tok == "dec:enc-tok"
    assert up_model == "/models/Qwen32B.gguf"
    assert len(meta_cursor.executed) == 1


async def test_database_notebooks_sources_notes_crud_sql_paths() -> None:
    """Database notebook, source, and note repository methods cover full CRUD SQL paths."""
    from llm_proxy.models import (
        NotebookNoteCreateRequest,
        NotebookSourceCreateRequest,
        NotebookUpsertRequest,
    )

    now = datetime(2026, 12, 14, tzinfo=UTC)
    nb_row = (4, "Lorebook NB", "World", 1, 0, now, now)
    nb_updated_row = (4, "Lorebook v2", "Updated", 1, 0, now, now)
    src_row = (
        3,
        4,
        "Lorebook",
        "markdown",
        "Line 1.",
        True,
        1,
        "sha1",
        2,
        "structural",
        "ready_fast",
        None,
        now,
    )
    src_disabled_row = (
        3,
        4,
        "Lorebook",
        "markdown",
        "Line 1.",
        False,
        1,
        "sha1",
        2,
        "structural",
        "ready_fast",
        None,
        now,
    )
    src_edited_row = (
        3,
        4,
        "Lorebook v2",
        "markdown",
        "Updated line.",
        False,
        1,
        "sha2",
        4,
        "structural",
        "ready_fast",
        None,
        now,
    )
    note_row = (5, 4, "Takeaway", "Remember rule.", "note", now)

    cursor = FakeAsyncCursor(
        script=[
            [nb_row],  # get_notebook (found)
            [],  # get_notebook (None)
            [nb_row],  # list_notebooks
            1,  # update_notebook (found) -> UPDATE
            [nb_updated_row],  # update_notebook -> get_notebook
            0,  # update_notebook (None)
            0,  # delete_notebook (True) -> detach chats
            1,  # delete_notebook (True) -> DELETE
            0,  # delete_notebook (False) -> detach chats
            0,  # delete_notebook (False) -> DELETE
            [(1,)],  # add_notebook_source -> SELECT 1 FROM llm_notebooks
            [],  # add_notebook_source -> dedup check
            [(3,)],  # add_notebook_source -> INSERT source RETURNING id
            None,  # add_notebook_source -> INSERT chunk
            None,  # add_notebook_source -> UPDATE llm_notebooks
            [src_row],  # add_notebook_source -> get_notebook_source
            [src_row],  # get_notebook_source (found)
            [],  # get_notebook_source (None)
            [src_row],  # list_notebook_sources
            1,  # set_notebook_source_enabled -> UPDATE
            [src_disabled_row],  # set_notebook_source_enabled -> get_notebook_source
            [src_row],  # update_notebook_source (text change) -> get_notebook_source
            1,  # update_notebook_source -> UPDATE source
            1,  # update_notebook_source -> DELETE chunks
            None,  # update_notebook_source -> INSERT chunk
            1,  # update_notebook_source -> UPDATE llm_notebooks
            [src_edited_row],  # update_notebook_source -> get_notebook_source
            [
                src_edited_row
            ],  # update_notebook_source (enabled-only) -> get_notebook_source
            1,  # update_notebook_source -> UPDATE enabled
            1,  # update_notebook_source -> UPDATE llm_notebooks
            [src_row],  # update_notebook_source -> get_notebook_source
            1,  # delete_notebook_source (True)
            0,  # delete_notebook_source (False)
            [(1,)],  # add_notebook_note -> SELECT 1 FROM llm_notebooks
            [note_row],  # add_notebook_note -> INSERT note RETURNING
            [note_row],  # list_notebook_notes
            1,  # delete_notebook_note (True)
            0,  # delete_notebook_note (False)
        ]
    )
    db = Database("postgresql://user:pass@localhost/db", pool=FakeAsyncPool(cursor))

    assert (await db.get_notebook(4)) is not None
    assert (await db.get_notebook(999)) is None
    assert [n.id for n in await db.list_notebooks()] == [4]
    upd_nb = await db.update_notebook(
        4, NotebookUpsertRequest(title="Lorebook v2", description="Updated")
    )
    assert upd_nb is not None and upd_nb.title == "Lorebook v2"
    assert await db.update_notebook(999, NotebookUpsertRequest(title="Nope")) is None
    assert await db.delete_notebook(4) is True
    assert await db.delete_notebook(999) is False

    created_src = await db.add_notebook_source(
        4,
        NotebookSourceCreateRequest(
            title="Lorebook", content="Line 1.", source_type="markdown"
        ),
    )
    assert created_src.id == 3
    assert (await db.get_notebook_source(4, 3)) is not None
    assert (await db.get_notebook_source(4, 999)) is None
    assert [s.id for s in await db.list_notebook_sources(4)] == [3]

    toggled = await db.set_notebook_source_enabled(4, 3, False)
    assert toggled is not None and toggled.enabled is False

    edited_src = await db.update_notebook_source(
        4, 3, title="Lorebook v2", content="Updated line."
    )
    assert edited_src is not None and edited_src.title == "Lorebook v2"

    re_enabled = await db.update_notebook_source(4, 3, enabled=True)
    assert re_enabled is not None and re_enabled.enabled is True

    assert await db.delete_notebook_source(4, 3) is True
    assert await db.delete_notebook_source(4, 3) is False

    created_note = await db.add_notebook_note(
        4, NotebookNoteCreateRequest(title="Takeaway", content="Remember rule.")
    )
    assert created_note.id == 5
    assert [nt.id for nt in await db.list_notebook_notes(4)] == [5]
    assert await db.delete_notebook_note(4, 5) is True
    assert await db.delete_notebook_note(4, 5) is False

    sqls = [sql for sql, _ in cursor.executed]
    assert any("UPDATE llm_notebooks" in s for s in sqls)
    assert any(
        "UPDATE llm_chat_conversations SET notebook_id = NULL" in s for s in sqls
    )
    assert any("DELETE FROM llm_notebooks" in s for s in sqls)
    assert any("UPDATE llm_notebook_sources" in s for s in sqls)
    assert any("DELETE FROM llm_notebook_sources" in s for s in sqls)
    assert any("INSERT INTO llm_notebook_notes" in s for s in sqls)
    assert any("DELETE FROM llm_notebook_notes" in s for s in sqls)

    emb_cursor = FakeAsyncCursor(script=[None])
    emb_db = Database(
        "postgresql://user:pass@localhost/db", pool=FakeAsyncPool(emb_cursor)
    )
    await emb_db.set_notebook_chunk_embeddings_batch(
        [(11, [0.1, 0.2]), (12, [0.3, 0.4])]
    )
    assert len(emb_cursor.executed) == 1
    assert "FROM (VALUES" in emb_cursor.executed[0][0]


async def test_database_chat_conversations_and_messages_crud_sql_paths() -> None:
    """Database chat conversation and message repository methods cover full CRUD SQL paths."""
    now = datetime(2026, 12, 14, tzinfo=UTC)
    conv_row = (10, "Lore Chat", "qwen-32b", "", 0.7, "", 0, None, None, now, now)
    conv_updated_row = (
        10,
        "Renamed Chat",
        "qwen-32b",
        "",
        0.5,
        "sum",
        2,
        None,
        None,
        now,
        now,
    )
    conv_nb_row = (10, "Renamed Chat", "qwen-32b", "", 0.5, "sum", 2, 4, None, now, now)
    msg_row = (20, 10, "user", "Hello", "", "completed", "qwen-32b", "", now)
    msg_updated_row = (
        20,
        10,
        "user",
        "Edited",
        "reason",
        "completed",
        "qwen-32b",
        "gpu-1",
        now,
    )

    cursor = FakeAsyncCursor(
        script=[
            [conv_row],  # create_conversation
            [conv_row],  # get_conversation (found)
            [],  # get_conversation (None)
            [conv_row],  # list_conversations(query, notebook_id)
            [conv_row],  # list_conversations(standalone_only=True)
            [conv_updated_row],  # update_conversation
            [(1,)],  # set_conversation_notebook -> SELECT 1 FROM llm_notebooks
            [conv_nb_row],  # set_conversation_notebook -> UPDATE RETURNING
            1,  # delete_conversation (True)
            0,  # delete_conversation (False)
            [msg_row],  # add_chat_message -> INSERT RETURNING
            1,  # add_chat_message -> UPDATE conversation updated_at
            [msg_row],  # get_chat_message (found)
            [],  # get_chat_message (None)
            [msg_row],  # list_chat_messages
            [msg_updated_row],  # update_chat_message
            1,  # delete_chat_message (True)
            0,  # delete_chat_message (False)
            2,  # delete_chat_messages_from (inclusive=True)
            1,  # delete_chat_messages_from (inclusive=False)
        ]
    )
    db = Database("postgresql://user:pass@localhost/db", pool=FakeAsyncPool(cursor))

    conv = await db.create_conversation(title="Lore Chat", model="qwen-32b")
    assert conv.id == 10
    assert (await db.get_conversation(10)) is not None
    assert (await db.get_conversation(999)) is None
    assert len(await db.list_conversations(query="lore", notebook_id=4)) == 1
    assert len(await db.list_conversations(standalone_only=True)) == 1
    upd_conv = await db.update_conversation(
        10,
        title="Renamed Chat",
        temperature=0.5,
        summary="sum",
        summary_through_message_id=2,
    )
    assert upd_conv is not None and upd_conv.title == "Renamed Chat"
    nb_conv = await db.set_conversation_notebook(10, 4)
    assert nb_conv is not None and nb_conv.notebook_id == 4
    assert await db.delete_conversation(10) is True
    assert await db.delete_conversation(10) is False

    msg = await db.add_chat_message(10, role="user", content="Hello", model="qwen-32b")
    assert msg.id == 20
    assert (await db.get_chat_message(20)) is not None
    assert (await db.get_chat_message(999)) is None
    assert [m.id for m in await db.list_chat_messages(10)] == [20]
    upd_msg = await db.update_chat_message(
        20, content="Edited", reasoning="reason", status="completed", node_name="gpu-1"
    )
    assert upd_msg is not None and upd_msg.content == "Edited"
    assert await db.delete_chat_message(20) is True
    assert await db.delete_chat_message(20) is False
    assert await db.delete_chat_messages_from(10, 20, inclusive=True) == 2
    assert await db.delete_chat_messages_from(10, 20, inclusive=False) == 1

    sqls = [sql for sql, _ in cursor.executed]
    assert any("INSERT INTO llm_chat_conversations" in s for s in sqls)
    assert any("DELETE FROM llm_chat_conversations" in s for s in sqls)
    assert any("UPDATE llm_chat_messages" in s for s in sqls)
    assert any("DELETE FROM llm_chat_messages WHERE id = %s" in s for s in sqls)
    assert any(
        "DELETE FROM llm_chat_messages WHERE conversation_id = %s AND id >= %s" in s
        for s in sqls
    )
    assert any(
        "DELETE FROM llm_chat_messages WHERE conversation_id = %s AND id > %s" in s
        for s in sqls
    )


async def test_database_chat_message_segments_schema_and_sql_persistence() -> None:
    """SCHEMA_SQL includes segments JSONB and Database serializes/parses 10-col segment rows."""
    assert "segments jsonb" in SCHEMA_SQL.lower()
    now = datetime(2026, 12, 14, tzinfo=UTC)
    segs = [
        {"type": "thinking", "text": "T1"},
        {"type": "content", "text": "C1"},
    ]
    msg_row_10col = (
        20,
        10,
        "assistant",
        "C1",
        "T1",
        "completed",
        "qwen-32b",
        "gpu-1",
        now,
        segs,
    )
    cursor = FakeAsyncCursor(script=[[msg_row_10col]])
    db = Database("postgresql://user:pass@localhost/db", pool=FakeAsyncPool(cursor))

    updated = await db.update_chat_message(
        20, content="C1", reasoning="T1", segments=segs
    )
    assert updated is not None
    assert updated.segments == segs
    sql, params = cursor.executed[0]
    assert "segments = %s" in sql
    assert len(params) == 4
