"""Phase 2 unit tests for WoL packets, ARP discovery, DB leases, and idle poweroff."""

import asyncio
import json
import socket
from datetime import timedelta
from typing import Self
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from llm_proxy.config import Settings
from llm_proxy.models import MacDiscoveryError, NodeBootTimeoutError
from llm_proxy.wol import (
    PowerManager,
    build_magic_packet,
    normalize_mac,
    parse_arp_table,
    send_magic_packet,
)
from tests.conftest import FakeDatabase, make_node, utcnow

SAMPLE_LAN_ARP = """IP address       HW type     Flags       HW address            Mask     Device
192.168.1.1     0x1         0x2         02:00:00:00:00:01     *        eth0
192.168.1.150   0x1         0x2         AA:BB:CC:DD:EE:FF     *        eth0
198.51.100.10   0x1         0x0         00:00:00:00:00:00     *        eth0
192.168.1.200   0x1         0x0         02:00:00:00:00:02     *        eth1
10.0.0.10       0x1         0x2         02:00:00:00:00:03     *        eth1
"""


@pytest.mark.parametrize(
    ("raw_mac", "expected"),
    [
        ("aa:bb:cc:dd:ee:ff", "aa:bb:cc:dd:ee:ff"),
        ("AA-BB-CC-DD-EE-FF", "aa:bb:cc:dd:ee:ff"),
        ("AABBCCDDEEFF", "aa:bb:cc:dd:ee:ff"),
    ],
)
def test_normalize_mac_accepts_standard_formats(raw_mac: str, expected: str) -> None:
    """MAC addresses in colon, hyphen, or bare hex normalize to lowercase colon form."""
    assert normalize_mac(raw_mac) == expected


@pytest.mark.parametrize(
    "bad_mac",
    [
        "",
        "aa:bb:cc:dd:ee",
        "gg:hh:ii:jj:kk:ll",
        "00:00:00:00:00:00",
        "ff:ff:ff:ff:ff:ff",
    ],
)
def test_normalize_mac_rejects_invalid_and_sentinel_addresses(bad_mac: str) -> None:
    """Malformed, zero, and broadcast MAC addresses are rejected."""
    with pytest.raises(ValueError):
        normalize_mac(bad_mac)


def test_build_magic_packet_exact_102_bytes() -> None:
    """WoL magic packet is 6 0xFF bytes followed by the 6-byte MAC repeated 16 times."""
    packet = build_magic_packet("AA-BB-CC-DD-EE-FF")
    assert len(packet) == 102
    assert packet == b"\xff" * 6 + bytes.fromhex("aabbccddeeff") * 16

    for bad_mac in ("invalid", "00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"):
        with pytest.raises(ValueError):
            build_magic_packet(bad_mac)


def test_parse_arp_table_filters_incomplete_and_zero_mac_entries() -> None:
    """/proc/net/arp parser extracts complete MACs and ignores zero/incomplete entries."""
    mapping = parse_arp_table(SAMPLE_LAN_ARP)
    assert mapping["192.168.1.1"] == "02:00:00:00:00:01"
    assert mapping["192.168.1.150"] == "aa:bb:cc:dd:ee:ff"
    assert "198.51.100.10" not in mapping
    assert "192.168.1.200" not in mapping


def test_send_magic_packet_uses_udp_broadcast(monkeypatch: pytest.MonkeyPatch) -> None:
    """send_magic_packet configures SO_BROADCAST, sends 102 bytes, and closes socket."""
    recorded: dict[str, object] = {"closed": False, "setsockopt": [], "sent": []}

    class FakeSocket:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            self.close()

        def setsockopt(self, level: int, optname: int, value: int) -> None:
            recorded["setsockopt"].append((level, optname, value))  # type: ignore[union-attr]

        def sendto(self, data: bytes, addr: tuple[str, int]) -> int:
            recorded["sent"].append((data, addr))  # type: ignore[union-attr]
            return len(data)

        def close(self) -> None:
            recorded["closed"] = True

    monkeypatch.setattr(socket, "socket", lambda *a, **kw: FakeSocket())

    send_magic_packet("aa:bb:cc:dd:ee:ff", broadcast_ip="192.168.1.255", wol_port=9)

    assert (socket.SOL_SOCKET, socket.SO_BROADCAST, 1) in recorded["setsockopt"]  # type: ignore[operator]
    assert len(recorded["sent"]) == 1  # type: ignore[arg-type]
    payload, target = recorded["sent"][0]  # type: ignore[index]
    assert len(payload) == 102
    assert target == ("192.168.1.255", 9)
    assert recorded["closed"] is True

    with pytest.raises(ValueError):
        send_magic_packet("aa:bb:cc:dd:ee:ff", broadcast_ip="not-an-ip", wol_port=9)


async def test_resolve_mac_for_host_override_hit_ping_warmup_and_failure(
    tmp_path,
    test_settings: Settings,
    fake_db: FakeDatabase,
) -> None:
    """MAC resolution handles explicit override, ARP cache hit, ping warm-up, and failure."""
    arp_file = tmp_path / "arp"
    arp_file.write_text(SAMPLE_LAN_ARP)

    ping_calls: list[str] = []

    async def fake_ping(host: str, timeout: int) -> bool:
        ping_calls.append(host)
        return True

    async def fake_dns(host: str) -> str:
        return host

    async with httpx.AsyncClient() as client:
        pm = PowerManager(
            fake_db,
            client,
            test_settings,
            ping_fn=fake_ping,
            dns_resolve_fn=fake_dns,
            arp_path=str(arp_file),
        )

        # Explicit override skips ARP and ping
        assert (
            await pm.resolve_mac_for_host(
                "192.168.1.250", mac_override="11-22-33-44-55-66"
            )
            == "11:22:33:44:55:66"
        )
        assert ping_calls == []

        # Direct ARP hit does not ping
        assert await pm.resolve_mac_for_host("192.168.1.150") == "aa:bb:cc:dd:ee:ff"
        assert ping_calls == []

        # ARP miss -> ping warm-up populates ARP -> succeeds
        async def warming_ping(host: str, timeout: int) -> bool:
            ping_calls.append(host)
            arp_file.write_text(
                SAMPLE_LAN_ARP
                + "192.168.1.175   0x1         0x2         de:ad:be:ef:00:01     *        eth0\n"
            )
            return True

        pm.ping_fn = warming_ping
        assert await pm.resolve_mac_for_host("192.168.1.175") == "de:ad:be:ef:00:01"
        assert ping_calls == ["192.168.1.175"]

        # Unresolved after ping warm-up raises MacDiscoveryError
        with pytest.raises(MacDiscoveryError):
            await pm.resolve_mac_for_host("192.168.1.222")


@respx.mock
async def test_check_llm_health_handles_ok_503_and_connect_error(
    test_settings: Settings,
    fake_db: FakeDatabase,
) -> None:
    """check_llm_health returns True only for 2xx and False on 503 or transport errors."""
    node = make_node()
    route = respx.get("http://192.168.1.150:8000/health").mock(
        side_effect=[
            httpx.Response(200, json={"status": "ok"}),
            httpx.Response(503),
            httpx.ConnectError("connection refused"),
        ]
    )

    async with httpx.AsyncClient() as client:
        pm = PowerManager(fake_db, client, test_settings)
        assert await pm.check_llm_health(node) is True
        assert await pm.check_llm_health(node) is False
        assert await pm.check_llm_health(node) is False
    assert route.call_count == 3


@respx.mock
async def test_ensure_node_awake_already_up_wake_wait_timeout_and_coalescing(
    test_settings: Settings,
    fake_db: FakeDatabase,
) -> None:
    """ensure_node_awake skips WoL if healthy, wakes & polls, times out, and coalesces."""
    node = make_node()
    now_clock = 0.0
    wol_calls: list[tuple[str, str, int]] = []
    sleep_calls: list[float] = []

    def clock() -> float:
        return now_clock

    async def fake_sleep(seconds: float) -> None:
        nonlocal now_clock
        sleep_calls.append(seconds)
        now_clock += seconds

    def fake_send_wol(mac: str, bcast: str, port: int) -> None:
        wol_calls.append((mac, bcast, port))

    settings = test_settings.model_copy(update={"boot_timeout_seconds": 6})

    async with httpx.AsyncClient() as client:
        pm = PowerManager(
            fake_db,
            client,
            settings,
            send_wol_fn=fake_send_wol,
            sleep_fn=fake_sleep,
            clock_fn=clock,
        )

        # Case 1: Already healthy -> 0 WoL packets
        respx.get("http://192.168.1.150:8000/health").mock(
            return_value=httpx.Response(200)
        )
        await pm.ensure_node_awake(node)
        assert wol_calls == []

        # Case 2: Down initially, healthy on 3rd health check -> 1 WoL packet
        respx.routes.clear()
        respx.get("http://192.168.1.150:8000/health").mock(
            side_effect=[
                httpx.ConnectError("down"),  # initial check
                httpx.ConnectError("booting"),  # poll 1
                httpx.Response(200),  # poll 2
            ]
        )
        await pm.ensure_node_awake(node)
        assert len(wol_calls) == 1
        assert sleep_calls == [2.0, 2.0] or len(sleep_calls) >= 1

        # Case 3: Concurrent wake calls coalesce into a single WoL packet
        wol_calls.clear()
        now_clock = 0.0
        respx.routes.clear()
        respx.get("http://192.168.1.150:8000/health").mock(
            side_effect=[
                httpx.ConnectError("down"),
                httpx.ConnectError("booting"),
                httpx.Response(200),
            ]
        )
        await asyncio.gather(pm.ensure_node_awake(node), pm.ensure_node_awake(node))
        assert len(wol_calls) == 1

        # Case 4: Never healthy before timeout -> NodeBootTimeoutError
        now_clock = 0.0
        respx.routes.clear()
        respx.get("http://192.168.1.150:8000/health").mock(
            side_effect=httpx.ConnectError("still off")
        )
        with pytest.raises(NodeBootTimeoutError):
            await pm.ensure_node_awake(node)


@respx.mock
async def test_ensure_node_awake_checks_ssh_port_before_health_and_retries_wol(
    test_settings: Settings,
    fake_db: FakeDatabase,
) -> None:
    """ensure_node_awake skips health checks while SSH port 22 is closed and retries WoL every 5s."""
    node = make_node()
    now_clock = 0.0
    wol_calls: list[tuple[str, str, int]] = []
    ssh_checks = 0
    health_calls = 0

    def clock() -> float:
        return now_clock

    async def fake_sleep(seconds: float) -> None:
        nonlocal now_clock
        now_clock += seconds

    def fake_send_wol(mac: str, bcast: str, port: int) -> None:
        wol_calls.append((mac, bcast, port))

    async def fake_ssh_port(host: str, port: int, timeout_seconds: float) -> bool:
        nonlocal ssh_checks
        ssh_checks += 1
        return ssh_checks >= 5  # open on 4th poll (t=8s)

    def health_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal health_calls
        health_calls += 1
        return httpx.Response(200)

    settings = test_settings.model_copy(update={"boot_timeout_seconds": 12})
    respx.get("http://192.168.1.150:8000/health").mock(side_effect=health_handler)

    async with httpx.AsyncClient() as client:
        pm = PowerManager(
            fake_db,
            client,
            settings,
            ssh_port_fn=fake_ssh_port,
            send_wol_fn=fake_send_wol,
            sleep_fn=fake_sleep,
            clock_fn=clock,
        )
        await pm.ensure_node_awake(node)

    assert ssh_checks == 5
    assert health_calls == 1
    assert len(wol_calls) == 2  # initial at t=0s and retry at t=6s (>=5s)


async def test_hold_lease_acquires_heartbeats_and_releases_on_exit_and_error(
    test_settings: Settings,
    fake_db: FakeDatabase,
) -> None:
    """hold_lease creates a DB lease, renews via heartbeat, and releases on exit/error."""
    settings = test_settings.model_copy(
        update={"lease_ttl_seconds": 3, "lease_heartbeat_seconds": 1}
    )
    refresh_spy = AsyncMock(wraps=fake_db.refresh_lease)
    fake_db.refresh_lease = refresh_spy  # type: ignore[method-assign]

    async def fast_sleep(_seconds: float) -> None:
        await asyncio.sleep(0.01)

    async with httpx.AsyncClient() as client:
        pm = PowerManager(fake_db, client, settings, sleep_fn=fast_sleep)

        async with pm.hold_lease("gpu-1", owner="proxy", request_id=7) as lease:
            assert lease.node_name == "gpu-1"
            assert await fake_db.count_active_leases("gpu-1") == 1
            await asyncio.sleep(0.05)

        assert refresh_spy.await_count >= 1
        assert await fake_db.count_active_leases("gpu-1") == 0

        with pytest.raises(RuntimeError, match="boom"):
            async with pm.hold_lease("gpu-1", owner="worker", request_id=8):
                assert await fake_db.count_active_leases("gpu-1") == 1
                raise RuntimeError("boom")

        assert await fake_db.count_active_leases("gpu-1") == 0


async def test_poweroff_node_invokes_ssh_without_shell(
    monkeypatch: pytest.MonkeyPatch,
    test_settings: Settings,
    fake_db: FakeDatabase,
) -> None:
    """poweroff_node calls ssh via create_subprocess_exec with BatchMode and ConnectTimeout."""
    exec_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    class FakeProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return (b"", b"")

    async def fake_exec(*args: object, **kwargs: object) -> FakeProc:
        exec_calls.append((args, kwargs))
        return FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    async with httpx.AsyncClient() as client:
        pm = PowerManager(fake_db, client, test_settings)
        await pm.poweroff_node(make_node("gpu-1", host="192.168.1.150"))

    assert len(exec_calls) == 1
    cmd = exec_calls[0][0]
    assert cmd[0] == "ssh"
    assert "ConnectTimeout=10" in cmd
    assert "BatchMode=yes" in cmd
    assert "--" in cmd
    assert "192.168.1.150" in cmd
    assert any("systemctl poweroff" in str(arg) for arg in cmd)


async def test_check_and_poweroff_idle_nodes_respects_leases_timers_and_ping(
    test_settings: Settings,
) -> None:
    """Idle shutdown prunes expired leases, skips active/fresh/offline nodes, shuts down idle ones."""
    now = utcnow()
    node_leased = make_node(
        "gpu-leased",
        host="192.168.1.151",
        last_activity_at=now - timedelta(seconds=2000),
        idle_seconds=900,
    )
    node_fresh = make_node(
        "gpu-fresh",
        host="192.168.1.152",
        last_activity_at=now - timedelta(seconds=60),
        idle_seconds=900,
    )
    node_offline = make_node(
        "gpu-offline",
        host="192.168.1.153",
        last_activity_at=now - timedelta(seconds=2000),
        idle_seconds=900,
    )
    node_ready = make_node(
        "gpu-ready",
        host="192.168.1.154",
        last_activity_at=now - timedelta(seconds=2000),
        idle_seconds=900,
    )

    db = FakeDatabase(
        initial_nodes=[node_leased, node_fresh, node_offline, node_ready],
        now_fn=lambda: now,
    )
    await db.acquire_lease("gpu-leased", owner="worker", ttl_seconds=60)
    # Also add an expired lease on gpu-ready that must be pruned before candidate check
    await db.acquire_lease("gpu-ready", owner="proxy", ttl_seconds=-10)

    poweroff_calls: list[str] = []

    async def fake_ping(host: str, timeout: int) -> bool:
        return host != "192.168.1.153"

    async def fake_ssh(host: str) -> None:
        poweroff_calls.append(host)

    async with httpx.AsyncClient() as client:
        pm = PowerManager(
            db,
            client,
            test_settings,
            ping_fn=fake_ping,
            ssh_poweroff_fn=fake_ssh,
        )
        powered_off = await pm.check_and_poweroff_idle_nodes()

    assert powered_off == ["gpu-ready"]
    assert poweroff_calls == ["192.168.1.154"]
    assert await db.count_active_leases("gpu-ready") == 0


async def test_idle_shutdown_skips_nodes_with_active_ssh_sessions_and_wake_touches_activity(
    test_settings: Settings,
) -> None:
    """Idle shutdown skips hosts with active SSH sessions; Wake works with empty llm_base_url."""
    now = utcnow()
    stale = now - timedelta(seconds=2000)
    node = make_node(
        "gpu-node-1",
        host="192.168.1.155",
        llm_base_url="",
        last_activity_at=stale,
        idle_seconds=900,
    )
    later = now + timedelta(seconds=10)
    db = FakeDatabase(initial_nodes=[node], now_fn=lambda: later)
    poweroff_calls: list[str] = []

    async def fake_ping(host: str, timeout: int) -> bool:
        return True

    async def fake_poweroff(host: str) -> None:
        poweroff_calls.append(host)

    async def fake_active_ssh(host: str) -> bool:
        return True

    async def fake_ssh_port(host: str, port: int, timeout: float) -> bool:
        return True

    async with httpx.AsyncClient() as client:
        pm = PowerManager(
            db,
            client,
            test_settings,
            ping_fn=fake_ping,
            ssh_port_fn=fake_ssh_port,
            ssh_active_sessions_fn=fake_active_ssh,
            ssh_poweroff_fn=fake_poweroff,
        )
        assert await pm.check_and_poweroff_idle_nodes() == []
        assert poweroff_calls == []
        touched = await db.get_node("gpu-node-1")
        assert touched is not None
        assert touched.last_activity_at == later

        await pm.ensure_node_awake(node)

    updated = await db.get_node("gpu-node-1")
    assert updated is not None
    assert updated.last_activity_at == later


@respx.mock
async def test_sync_instance_models_pulls_v1_models_and_preserves_sleeping(
    test_settings: Settings,
) -> None:
    """sync_instance_models fetches /v1/models for reachable instances and keeps stale data on failure."""
    from tests.conftest import make_instance

    node = make_node("gpu-1")
    inst_up = make_instance(
        "vllm-1",
        node_name="gpu-1",
        llm_base_url="http://192.168.1.150:8000",
    )
    inst_sleep = make_instance(
        "vllm-2",
        node_name="gpu-1",
        llm_base_url="http://192.168.1.150:8001",
    )
    db = FakeDatabase(initial_nodes=[node], initial_instances=[inst_up, inst_sleep])
    await db.set_instance_models("vllm-2", ["cached-model"])

    respx.get("http://192.168.1.150:8000/v1/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {"id": "qwen-32b", "max_model_len": 32768},
                    {"id": "llama-3", "context_length": 8192},
                ],
            },
        )
    )
    respx.get("http://192.168.1.150:8001/v1/models").mock(
        side_effect=httpx.ConnectError("sleeping")
    )

    async with httpx.AsyncClient() as client:
        pm = PowerManager(db, client, test_settings)
        synced = await pm.sync_instance_models()

    assert synced == {"vllm-1": ["qwen-32b", "llama-3"]}
    saved_up = await db.get_instance("vllm-1")
    saved_sleep = await db.get_instance("vllm-2")
    assert saved_up is not None and saved_up.models == ["qwen-32b", "llama-3"]
    assert saved_up.model_context_lengths == {"qwen-32b": 32768, "llama-3": 8192}
    assert saved_sleep is not None and saved_sleep.models == ["cached-model"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "/home/user/.cache/huggingface/hub/models--mradermacher--gemma-4/snapshots/abc/gemma-4-Q4_K_M.gguf",
            "gemma-4-Q4_K_M",
        ),
        (r"C:\models\llama3\Meta-Llama.GGUF", "Meta-Llama"),
        ("./weights/qwen2.5-coder.ggml", "qwen2.5-coder"),
        ("Qwen/Qwen2.5-32B-Instruct", "Qwen/Qwen2.5-32B-Instruct"),
        ("qwen3.8-flash-next-iq3_s", "qwen3.8-flash-next-iq3_s"),
    ],
)
def test_sanitize_model_name_handles_paths_and_repo_ids(
    raw: str, expected: str
) -> None:
    """Filesystem paths are reduced to clean model names while repo/plain names stay intact."""
    from llm_proxy.models import sanitize_model_name

    assert sanitize_model_name(raw) == expected


@respx.mock
async def test_sync_instance_models_strips_filesystem_path_and_preserves_upstream_id(
    test_settings: Settings,
) -> None:
    """Synced model lists store only clean names while preserving private upstream lookup."""
    from tests.conftest import make_instance

    raw_path = (
        "/home/user/.cache/huggingface/hub/models--org--gemma/snapshots/1234/"
        "gemma-4-E4B.Q4_K_M.gguf"
    )
    node = make_node("gpu-node-1")
    inst = make_instance(
        "llama", node_name="gpu-node-1", llm_base_url="http://192.168.1.155:8080"
    )
    db = FakeDatabase(initial_nodes=[node], initial_instances=[inst])

    respx.get("http://192.168.1.155:8080/v1/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "object": "list",
                "data": [{"id": raw_path, "meta": {"n_ctx_train": 131072}}],
            },
        )
    )

    async with httpx.AsyncClient() as client:
        pm = PowerManager(db, client, test_settings)
        synced = await pm.sync_instance_models()

    assert synced == {"llama": ["gemma-4-E4B.Q4_K_M"]}
    saved = await db.get_instance("llama")
    assert saved is not None
    assert saved.models == ["gemma-4-E4B.Q4_K_M"]
    assert saved.model_context_lengths == {"gemma-4-E4B.Q4_K_M": 131072}
    assert "/home/user" not in saved.model_dump_json()
    assert (
        await db.get_instance_upstream_model_id("llama", "gemma-4-E4B.Q4_K_M")
        == raw_path
    )


async def test_ping_host_timeout_kills_stalled_subprocess(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ping_host bounds subprocess communication and kills timed-out processes."""
    import llm_proxy.wol as wol_mod

    class _HangingProc:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.killed = False

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    proc = _HangingProc()

    async def _fake_exec(*_args: object, **_kwargs: object) -> _HangingProc:
        return proc

    async def _fast_wait_for(coro: object, timeout: float) -> object:
        if asyncio.iscoroutine(coro):
            coro.close()
        raise TimeoutError()

    monkeypatch.setattr(wol_mod.asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr(wol_mod.asyncio, "wait_for", _fast_wait_for)

    db = FakeDatabase()
    async with httpx.AsyncClient() as client:
        pm = PowerManager(db, client, test_settings)
        ok = await pm.ping_host("192.168.1.150", timeout_seconds=1)

    assert ok is False
    assert proc.killed is True


async def test_has_active_ssh_sessions_handles_missing_ss(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing 'ss' binary on remote host returns exit 2 and fails safe as True."""
    import llm_proxy.wol as wol_mod

    captured_cmd: list[str] = []

    class _ExitTwoProc:
        returncode: int = 2

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_exec(*args: object, **_kwargs: object) -> _ExitTwoProc:
        captured_cmd.extend(str(a) for a in args)
        return _ExitTwoProc()

    monkeypatch.setattr(wol_mod.asyncio, "create_subprocess_exec", _fake_exec)

    db = FakeDatabase()
    async with httpx.AsyncClient() as client:
        pm = PowerManager(db, client, test_settings)
        active = await pm.has_active_ssh_sessions("192.168.1.150")

    assert active is True
    assert any("command -v ss" in part and "exit 2" in part for part in captured_cmd)


async def test_check_and_poweroff_idle_nodes_isolates_per_node_errors(
    test_settings: Settings,
) -> None:
    """Failure checking or powering off one idle node does not abort remaining nodes."""
    old = utcnow() - timedelta(seconds=1200)
    node_a = make_node("gpu-a", host="192.168.1.150", idle_seconds=900).model_copy(
        update={"last_activity_at": old}
    )
    node_b = make_node("gpu-b", host="192.168.1.151", idle_seconds=900).model_copy(
        update={"last_activity_at": old}
    )
    db = FakeDatabase(initial_nodes=[node_a, node_b])
    poweroff_calls: list[str] = []

    async def _ping(host: str, _timeout: int) -> bool:
        return True

    async def _ssh(host: str) -> bool:
        return False

    async def _poweroff(host: str) -> None:
        if host == "192.168.1.150":
            raise RuntimeError("SSH unreachable")
        poweroff_calls.append(host)

    async with httpx.AsyncClient() as client:
        pm = PowerManager(
            db,
            client,
            test_settings,
            ping_fn=_ping,
            ssh_active_sessions_fn=_ssh,
            ssh_poweroff_fn=_poweroff,
        )
        powered_off = await pm.check_and_poweroff_idle_nodes()

    assert powered_off == ["gpu-b"]
    assert poweroff_calls == ["192.168.1.151"]


async def test_ping_host_and_ssh_commands_use_hardened_flags(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ping_host passes '--' before validated host, and SSH pins key/config/known_hosts."""
    import llm_proxy.wol as wol_mod

    recorded_cmds: list[list[str]] = []

    class _OkProc:
        returncode: int = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_exec(*args: object, **_kwargs: object) -> _OkProc:
        recorded_cmds.append([str(a) for a in args])
        return _OkProc()

    monkeypatch.setattr(wol_mod.asyncio, "create_subprocess_exec", _fake_exec)

    sec_settings = test_settings.model_copy(
        update={
            "ssh_identity_file": "/run/ssh/identity",
            "ssh_known_hosts_file": "/run/ssh/known_hosts",
            "ssh_config_file": "/run/ssh/config",
            "ssh_strict_host_key_checking": True,
        }
    )
    node = make_node("gpu-node-1", host="gpu-node-1")
    db = FakeDatabase(initial_nodes=[node])
    async with httpx.AsyncClient() as client:
        pm = PowerManager(db, client, sec_settings)

        with pytest.raises(ValueError):
            await pm.ping_host("-evil")
        assert recorded_cmds == []

        assert await pm.ping_host("gpu-node-1") is True
        await pm.poweroff_node(node)
        assert await pm.has_active_ssh_sessions("gpu-node-1") is True

    ping_cmd, poweroff_cmd, ssh_check_cmd = recorded_cmds
    assert ping_cmd[-2:] == ["--", "gpu-node-1"]
    for ssh_cmd in (poweroff_cmd, ssh_check_cmd):
        assert ssh_cmd[0] == "ssh"
        joined = " ".join(ssh_cmd)
        assert "IdentitiesOnly=yes" in joined
        assert "StrictHostKeyChecking=yes" in joined
        assert "-F /run/ssh/config" in joined
        assert "-i /run/ssh/identity" in joined
        assert "UserKnownHostsFile=/run/ssh/known_hosts" in joined
        assert "-- gpu-node-1 " in joined


async def test_idle_poweroff_rechecks_leases_after_ssh_probe_and_heartbeat_recovers(
    test_settings: Settings,
) -> None:
    """EDGE-14 & EDGE-15: poweroff skips if lease acquired mid-probe; heartbeat survives errors & reacquires."""
    old = utcnow() - timedelta(seconds=1200)
    node = make_node("gpu-1", host="192.168.1.150", idle_seconds=900).model_copy(
        update={"last_activity_at": old}
    )
    db = FakeDatabase(initial_nodes=[node])
    poweroff_calls: list[str] = []

    async def _ping(_host: str, _timeout: int) -> bool:
        return True

    async def _ssh_race(_host: str) -> bool:
        await db.acquire_lease("gpu-1", owner="late-request", ttl_seconds=60)
        return False

    async def _poweroff(host: str) -> None:
        poweroff_calls.append(host)

    fast_settings = test_settings.model_copy(update={"lease_heartbeat_seconds": 1})
    async with httpx.AsyncClient() as client:
        pm = PowerManager(
            db,
            client,
            fast_settings,
            ping_fn=_ping,
            ssh_active_sessions_fn=_ssh_race,
            ssh_poweroff_fn=_poweroff,
        )
        powered_off = await pm.check_and_poweroff_idle_nodes()

    assert powered_off == []
    assert poweroff_calls == []

    # Heartbeat test: first refresh raises, second refresh returns False -> reacquires new lease.
    db2 = FakeDatabase(initial_nodes=[node])
    orig_refresh = db2.refresh_lease
    refresh_calls = 0

    async def _flaky_refresh(lease_id, ttl_seconds: int) -> bool:
        nonlocal refresh_calls
        refresh_calls += 1
        if refresh_calls == 1:
            raise RuntimeError("transient db error")
        if refresh_calls == 2:
            db2.leases.clear()
            return False
        return await orig_refresh(lease_id, ttl_seconds)

    db2.refresh_lease = _flaky_refresh  # type: ignore[method-assign]
    ticks = 0

    async def _fake_sleep(_s: float) -> None:
        nonlocal ticks
        ticks += 1
        await asyncio.sleep(0.01)

    async with httpx.AsyncClient() as client:
        pm2 = PowerManager(db2, client, fast_settings, sleep_fn=_fake_sleep)
        async with pm2.hold_lease("gpu-1", owner="stream") as initial_lease:
            while refresh_calls < 3:
                await asyncio.sleep(0.01)
            active = await db2.list_active_leases("gpu-1")
            assert len(active) == 1
            assert active[0].lease_id != initial_lease.lease_id


async def test_status_cache_skips_ping_when_ssh_open_and_tracks_freshness() -> None:
    """StatusSnapshotCache skips ICMP ping on open SSH and only trusts probed timestamps."""
    from llm_proxy.health import check_node_or_instances_health
    from llm_proxy.ui.status_cache import StatusSnapshotCache
    from tests.conftest import make_instance

    node = make_node("gpu-1", host="192.168.1.150")
    cache = StatusSnapshotCache()

    ping_calls: list[str] = []
    ssh_open_val = True

    class _FakePM:
        async def ping_host(self, host: str, timeout_seconds: int = 2) -> bool:
            ping_calls.append(host)
            return True

        async def check_ssh_port(
            self, host: str, port: int = 22, timeout_seconds: float = 1.0
        ) -> bool:
            return ssh_open_val

        async def check_llm_health(self, _node) -> bool:
            return True

        async def check_instance_health(self, _inst) -> bool:
            return True

    pm = _FakePM()
    online, healthy = await cache.refresh_node(
        node,
        pm,
        ping_only_if_ssh_closed=True,  # type: ignore[arg-type]
    )
    assert (online, healthy) == (True, True)
    assert ping_calls == []
    assert cache.is_fresh_healthy("gpu-1", max_age_seconds=10.0) is True
    assert cache.is_fresh_healthy("gpu-1", max_age_seconds=0.0) is False

    # Manual cache.set() must not satisfy freshness for dispatch skipping
    cache.set("gpu-manual", True, True)
    assert cache.is_fresh_healthy("gpu-manual", max_age_seconds=10.0) is False

    ssh_open_val = False
    online2, healthy2 = await cache.refresh_node(
        node,
        pm,
        ping_only_if_ssh_closed=True,  # type: ignore[arg-type]
    )
    assert (online2, healthy2) == (True, False)
    assert ping_calls == ["192.168.1.150"]
    assert cache.is_fresh_healthy("gpu-1", max_age_seconds=10.0) is False

    cache.invalidate("gpu-1")
    assert cache.get("gpu-1") is None

    # Concurrent child instance health probing
    inst1 = make_instance("i1", node_name="gpu-1", enabled=True)
    inst2 = make_instance("i2", node_name="gpu-1", enabled=True)
    db = FakeDatabase(
        initial_nodes=[make_node("gpu-1", llm_base_url="")],
        initial_instances=[inst1, inst2],
    )
    started: list[str] = []
    gate = asyncio.Event()

    class _ConcurrentPM:
        async def check_llm_health(self, _node) -> bool:
            return False

        async def check_instance_health(self, inst) -> bool:
            started.append(inst.instance_name)
            if len(started) == 2:
                gate.set()
            await asyncio.wait_for(gate.wait(), timeout=1.0)
            return inst.instance_name == "i2"

    assert (
        await check_node_or_instances_health(
            db,
            _ConcurrentPM(),
            make_node("gpu-1", llm_base_url=""),  # type: ignore[arg-type]
        )
        is True
    )
    assert sorted(started) == ["i1", "i2"]


@respx.mock
async def test_fetch_instance_model_metadata_aborts_show_on_404_and_parallelizes_200() -> (
    None
):
    """/api/show stops after first 404 on non-Ollama upstreams and parallelizes remaining on 200."""
    from llm_proxy.model_sync import fetch_instance_model_metadata
    from tests.conftest import make_instance

    db = FakeDatabase()
    inst_llama = make_instance(
        "llama-box",
        node_name="gpu-1",
        model_name="m1",
        llm_base_url="http://192.168.1.151:8080",
    )
    respx.get("http://192.168.1.151:8080/v1/models").mock(
        return_value=httpx.Response(
            200,
            json={"data": [{"id": "m1"}, {"id": "m2"}, {"id": "m3"}]},
        )
    )
    respx.get("http://192.168.1.151:8080/props").mock(return_value=httpx.Response(404))
    show_llama = respx.post("http://192.168.1.151:8080/api/show").mock(
        return_value=httpx.Response(404)
    )

    inst_ollama = make_instance(
        "ollama-box",
        node_name="gpu-1",
        model_name="o1",
        llm_base_url="http://192.168.1.152:11434",
    )
    respx.get("http://192.168.1.152:11434/v1/models").mock(
        return_value=httpx.Response(
            200,
            json={"data": [{"id": "o1"}, {"id": "o2"}, {"id": "o3"}]},
        )
    )
    respx.get("http://192.168.1.152:11434/props").mock(return_value=httpx.Response(404))

    def ollama_show(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sizes = {"o1": 8192, "o2": 16384, "o3": 32768}
        return httpx.Response(
            200,
            json={"model_info": {"llama.context_length": sizes[body["name"]]}},
        )

    show_ollama = respx.post("http://192.168.1.152:11434/api/show").mock(
        side_effect=ollama_show
    )

    async with httpx.AsyncClient() as client:
        res1 = await fetch_instance_model_metadata(db, client, inst_llama)
        res2 = await fetch_instance_model_metadata(db, client, inst_ollama)

    assert res1 is not None and res1[1] == {}
    assert show_llama.call_count == 1
    assert res2 is not None and res2[1] == {"o1": 8192, "o2": 16384, "o3": 32768}
    assert show_ollama.call_count == 3
