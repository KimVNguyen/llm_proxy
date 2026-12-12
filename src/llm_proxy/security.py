"""UI authentication, trusted reverse-proxy identity checks, and CSRF guards."""

import hmac
import ipaddress
import logging
from urllib.parse import urlparse

from fastapi import HTTPException, Request, status

from llm_proxy.config import Settings

logger = logging.getLogger(__name__)


def has_valid_bearer_api_key(request: Request, settings: Settings) -> bool:
    """Return True when the request includes a valid constant-time Bearer API key."""
    expected_key = settings.llm_proxy_api_key
    auth_header = request.headers.get("authorization", "")
    scheme, _, token = auth_header.partition(" ")
    return bool(
        expected_key
        and scheme.lower() == "bearer"
        and token
        and hmac.compare_digest(token, expected_key)
    )


def is_trusted_proxy_client(request: Request, settings: Settings) -> bool:
    """Return True when the direct TCP peer IP belongs to UI_TRUSTED_PROXIES."""
    client = request.client
    if client is None or not client.host:
        return False
    try:
        peer_ip = ipaddress.ip_address(client.host)
    except ValueError:
        return False
    return any(peer_ip in net for net in settings.parsed_trusted_proxies())


async def require_ui_auth(request: Request) -> None:
    """Enforce optional Bearer API key or trusted SSO proxy authentication on /ui/*."""
    settings: Settings = request.app.state.settings
    if not settings.ui_require_auth:
        return
    if has_valid_bearer_api_key(request, settings):
        return
    if is_trusted_proxy_client(request, settings):
        user = request.headers.get("x-auth-request-user", "").strip()
        email = request.headers.get("x-auth-request-email", "").strip()
        allowed = settings.parsed_allowed_users()
        if user or email:
            if (
                not allowed
                or (user and user.lower() in allowed)
                or (email and email.lower() in allowed)
            ):
                return
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User is not authorized for UI access",
            )
        if not allowed:
            # SSO is enforced by the trusted reverse proxy itself (e.g. Traefik forward-auth).
            return
    client_host = request.client.host if request.client else "unknown"
    logger.warning(
        "UI auth denied for client %s (trusted proxy=%s); "
        "add its address to UI_TRUSTED_PROXIES if it is your SSO proxy",
        client_host,
        is_trusted_proxy_client(request, settings),
    )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="UI authentication required",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def require_ui_csrf(request: Request) -> None:
    """Enforce Fetch Metadata, Origin/Referer, and non-simple header checks on UI mutations."""
    if request.method.upper() in {"GET", "HEAD", "OPTIONS"}:
        return
    settings: Settings = request.app.state.settings
    if has_valid_bearer_api_key(request, settings):
        return

    sec_fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in {"same-origin", "same-site", "none"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cross-site state-changing request rejected",
        )

    allowed_hosts: set[str] = set()
    host_hdr = request.headers.get("host", "").strip().lower()
    if host_hdr:
        allowed_hosts.add(host_hdr)
    if is_trusted_proxy_client(request, settings):
        xfh = request.headers.get("x-forwarded-host", "").split(",")[0].strip().lower()
        if xfh:
            allowed_hosts.add(xfh)

    origin = request.headers.get("origin", "").strip()
    if origin:
        if origin.lower() == "null" or not allowed_hosts:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid request Origin",
            )
        if urlparse(origin).netloc.lower() not in allowed_hosts:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-origin request rejected",
            )
    else:
        referer = request.headers.get("referer", "").strip()
        if referer and (
            not allowed_hosts or urlparse(referer).netloc.lower() not in allowed_hosts
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-site Referer rejected",
            )

    hx_req = request.headers.get("hx-request", "").strip().lower()
    x_req_with = request.headers.get("x-requested-with", "").strip().lower()
    if hx_req != "true" and x_req_with not in {"fetch", "xmlhttprequest"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Missing required HX-Request or X-Requested-With header",
        )


def actor_from_request(request: Request, settings: Settings | None = None) -> str:
    """Resolve an audit-log actor identifier from request auth or peer IP."""
    resolved_settings = settings or getattr(request.app.state, "settings", None)
    if resolved_settings is not None:
        if is_trusted_proxy_client(request, resolved_settings):
            user = request.headers.get("x-auth-request-user", "").strip()
            email = request.headers.get("x-auth-request-email", "").strip()
            if user or email:
                return user or email
        if has_valid_bearer_api_key(request, resolved_settings):
            return "api-key"
    if request.client is not None and request.client.host:
        return f"ip:{request.client.host}"
    return "local"
