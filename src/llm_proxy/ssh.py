"""Hardened SSH, TCP port-22, and ICMP ping helpers for managed GPU nodes."""

import asyncio
import contextlib
import logging

from llm_proxy.config import Settings
from llm_proxy.models import NodeRecord, validate_host_input

logger = logging.getLogger(__name__)


async def terminate_subprocess(proc: asyncio.subprocess.Process) -> None:
    """Terminate a timed-out child subprocess and reap its pipes."""
    if proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError, OSError):
        proc.kill()
    with contextlib.suppress(OSError, TimeoutError):
        await asyncio.wait_for(proc.communicate(), timeout=2.0)


def build_ssh_args(
    settings: Settings,
    host: str,
    *,
    connect_timeout: int,
    remote_command: str,
) -> list[str]:
    """Build hardened non-interactive SSH arguments with key and host-key pinning."""
    clean_host = validate_host_input(host)
    args = [
        "-o",
        f"ConnectTimeout={connect_timeout}",
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        (
            "StrictHostKeyChecking=yes"
            if settings.ssh_strict_host_key_checking
            else "StrictHostKeyChecking=accept-new"
        ),
    ]
    if settings.ssh_config_file.strip():
        args.extend(["-F", settings.ssh_config_file.strip()])
    if settings.ssh_identity_file.strip():
        args.extend(["-i", settings.ssh_identity_file.strip()])
    if settings.ssh_known_hosts_file.strip():
        args.extend(
            ["-o", f"UserKnownHostsFile={settings.ssh_known_hosts_file.strip()}"]
        )
    args.extend(["--", clean_host, remote_command])
    return args


async def check_ssh_port(
    host: str,
    port: int = 22,
    timeout_seconds: float = 1.0,
) -> bool:
    """Return True if TCP port 22 accepts connections without authenticating."""
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout_seconds,
        )
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        return True
    except (OSError, TimeoutError):
        return False


async def ping_host(host: str, timeout_seconds: int = 2) -> bool:
    """Return True if the host responds to an ICMP ping."""
    clean_host = validate_host_input(host)
    proc = await asyncio.create_subprocess_exec(
        "ping",
        "-c",
        "1",
        "-W",
        str(timeout_seconds),
        "--",
        clean_host,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await asyncio.wait_for(
            proc.communicate(),
            timeout=max(float(timeout_seconds) + 2.0, 4.0),
        )
    except TimeoutError:
        await terminate_subprocess(proc)
        return False
    return proc.returncode == 0


async def poweroff_node_ssh(settings: Settings, node: NodeRecord) -> None:
    """Power off a managed GPU node via passwordless SSH."""
    ssh_args = build_ssh_args(
        settings,
        node.host,
        connect_timeout=10,
        remote_command="sudo -n systemctl poweroff || systemctl poweroff",
    )
    proc = await asyncio.create_subprocess_exec(
        "ssh",
        *ssh_args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15.0)
    except TimeoutError as exc:
        await terminate_subprocess(proc)
        raise RuntimeError(f"SSH poweroff timed out for {node.host}") from exc
    if proc.returncode != 0:
        err_msg = stderr.decode(errors="replace").strip()
        raise RuntimeError(
            f"SSH poweroff failed for {node.host} (exit {proc.returncode}): {err_msg}"
        )


async def has_active_ssh_sessions(settings: Settings, host: str) -> bool:
    """Return True if another established SSH (:22) connection exists (fail-safe True)."""
    remote_check = (
        "command -v ss >/dev/null 2>&1 || exit 2; "
        "test \"$(ss -Htn state established '( sport = :22 )' 2>/dev/null | wc -l)\" -gt 1"
    )
    ssh_args = build_ssh_args(
        settings,
        host,
        connect_timeout=5,
        remote_command=remote_check,
    )
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            "ssh",
            *ssh_args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.communicate(), timeout=8.0)
        if proc.returncode == 2:
            logger.warning(
                "Remote host %s lacks 'ss' binary; failing safe against SSH idle shutdown",
                host,
            )
            return True
        if proc.returncode == 0:
            return True
        return proc.returncode != 1
    except (OSError, TimeoutError):
        if proc is not None:
            await terminate_subprocess(proc)
        return True
