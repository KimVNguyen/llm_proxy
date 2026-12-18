"""Connect-time upstream address policy (SSRF guard) and guarded httpx client factory."""

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable, Iterable

import httpcore
import httpx

from llm_proxy.config import Settings

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
Resolver = Callable[[str, int], Awaitable[list[str]]]


class UpstreamAddressBlockedError(httpcore.ConnectError):
    """Raised when an upstream hostname resolves to a disallowed address."""


class UpstreamAddressPolicy:
    """Allow/deny policy applied to every resolved upstream IP address."""

    def __init__(
        self,
        allowed_networks: Iterable[IPNetwork] = (),
        *,
        allow_loopback: bool = False,
    ) -> None:
        self.allowed_networks = list(allowed_networks)
        self.allow_loopback = allow_loopback

    @classmethod
    def from_settings(cls, settings: Settings) -> "UpstreamAddressPolicy":
        """Build an UpstreamAddressPolicy from application Settings."""
        return cls(
            settings.parsed_upstream_allowed_cidrs(),
            allow_loopback=settings.allow_loopback_upstreams,
        )

    def check(self, raw_ip: str) -> IPAddress:
        """Return the parsed IP or raise UpstreamAddressBlockedError when not allowed."""
        try:
            ip: IPAddress = ipaddress.ip_address(raw_ip.split("%", 1)[0])
        except ValueError as exc:
            raise UpstreamAddressBlockedError(
                f"Unparseable upstream address {raw_ip!r}"
            ) from exc
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if ip.is_loopback:
            if self.allow_loopback:
                return ip
            raise UpstreamAddressBlockedError(
                f"Upstream address {ip} is loopback (blocked)"
            )
        if ip.is_unspecified or ip.is_multicast or ip.is_link_local or ip.is_reserved:
            raise UpstreamAddressBlockedError(
                f"Upstream address {ip} is link-local/unspecified/multicast/reserved (blocked)"
            )
        if self.allowed_networks and not any(
            ip in net for net in self.allowed_networks
        ):
            raise UpstreamAddressBlockedError(
                f"Upstream address {ip} is outside UPSTREAM_ALLOWED_CIDRS (blocked)"
            )
        return ip


async def _system_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    seen: list[str] = []
    for info in infos:
        addr = str(info[4][0])
        if addr not in seen:
            seen.append(addr)
    return seen


async def resolve_and_check(
    policy: UpstreamAddressPolicy,
    host: str,
    port: int,
    *,
    resolver: Resolver | None = None,
) -> list[str]:
    """Resolve host and verify EVERY returned address satisfies the policy."""
    try:
        ipaddress.ip_address(host)
        addresses = [host]
    except ValueError:
        addresses = await (resolver or _system_resolver)(host, port)
    if not addresses:
        raise UpstreamAddressBlockedError(f"Could not resolve upstream host {host!r}")
    return [str(policy.check(addr)) for addr in addresses]


class GuardedBackend(httpcore.AnyIOBackend):
    """Network backend that resolves, validates, and pins the connect address."""

    def __init__(
        self, policy: UpstreamAddressPolicy, *, resolver: Resolver | None = None
    ) -> None:
        super().__init__()
        self._policy = policy
        self._resolver = resolver

    async def connect_tcp(  # type: ignore[override]
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable | None = None,
    ) -> httpcore.AsyncNetworkStream:
        """Resolve host and connect only to policy-approved IP addresses."""
        addresses = await resolve_and_check(
            self._policy, host, port, resolver=self._resolver
        )
        last_exc: Exception | None = None
        for address in addresses:
            try:
                return await super().connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except httpcore.ConnectError as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc


class GuardedTransport(httpx.AsyncHTTPTransport):
    """httpx transport that only connects to addresses allowed by the policy."""

    def __init__(
        self,
        policy: UpstreamAddressPolicy,
        *,
        resolver: Resolver | None = None,
        limits: httpx.Limits | None = None,
    ) -> None:
        resolved_limits = limits or httpx.Limits(
            max_connections=100, max_keepalive_connections=20
        )
        super().__init__(limits=resolved_limits)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            max_connections=resolved_limits.max_connections,
            max_keepalive_connections=resolved_limits.max_keepalive_connections,
            keepalive_expiry=resolved_limits.keepalive_expiry,
            http1=True,
            http2=False,
            network_backend=GuardedBackend(policy, resolver=resolver),
        )


def build_upstream_client(
    settings: Settings,
    *,
    timeout: httpx.Timeout,
) -> httpx.AsyncClient:
    """Create the shared outbound httpx client with connect-time SSRF protection."""
    policy = UpstreamAddressPolicy.from_settings(settings)
    return httpx.AsyncClient(transport=GuardedTransport(policy), timeout=timeout)
