"""Browser sandbox SSRF/DNS-rebinding validator, CAPTCHA detector, DOM sanitizer, and vision helper (Epic 4B)."""

from __future__ import annotations

import ipaddress
import re
import socket
from typing import Any
from urllib.parse import urlparse

_BLOCKED_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),  # Tailscale / CGNAT
    ipaddress.ip_network("169.254.0.0/16"),  # Cloud metadata / link-local
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)

_CAPTCHA_MARKERS: tuple[re.Pattern[str], ...] = (
    re.compile(r"cf-turnstile|challenges\.cloudflare\.com|just a moment\.\.\.", re.IGNORECASE),
    re.compile(r"g-recaptcha|google\.com/recaptcha", re.IGNORECASE),
    re.compile(r"h-captcha|hcaptcha\.com", re.IGNORECASE),
    re.compile(r"verify you are human|are you a robot|captcha-delivery", re.IGNORECASE),
)

_HIDDEN_UNICODE_RE = re.compile(
    r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]"
)


def _is_blocked_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    return any(addr in net for net in _BLOCKED_NETS)


def validate_browser_url(
    url: str,
    *,
    resolve_dns: bool = True,
    allowed_preview_origins: frozenset[str] = frozenset(),
) -> tuple[bool, str]:
    """Validate an external URL against SSRF, non-HTTP schemes, and private/LAN IPs."""
    cleaned = url.strip()
    if not cleaned:
        return False, "URL must not be empty"
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"}:
        return False, f"Blocked scheme: {parsed.scheme or 'missing'}"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "Missing hostname"

    origin = f"{parsed.scheme}://{parsed.netloc}".lower()
    if origin in {o.lower().rstrip("/") for o in allowed_preview_origins}:
        return True, "ok (scoped preview)"

    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        return False, f"Blocked local hostname: {host}"

    try:
        ipaddress.ip_address(host)
        if _is_blocked_ip(host):
            return False, f"Blocked private/LAN IP: {host}"
        return True, "ok"
    except ValueError:
        pass

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
        except OSError as exc:
            return False, f"DNS resolution failed: {exc}"
        for info in infos:
            ip_str = str(info[4][0])
            if _is_blocked_ip(ip_str):
                return False, f"DNS resolved to blocked private/LAN IP: {ip_str}"

    return True, "ok"


def detect_captcha_challenge(*, title: str, html: str) -> bool:
    """Return True if the loaded page presents a CAPTCHA or anti-bot verification gate."""
    combined = f"{title}\n{html[:20000]}"
    return any(rx.search(combined) for rx in _CAPTCHA_MARKERS)


def sanitize_extracted_text(text: str, *, max_chars: int = 32_000) -> str:
    """Strip zero-width, bidi-override, and BOM characters from extracted browser text."""
    if not text:
        return ""
    cleaned = _HIDDEN_UNICODE_RE.sub("", text)
    return cleaned[:max_chars]


def build_multimodal_user_message(
    *,
    text: str,
    image_data_uris: list[str] | None = None,
    supports_vision: bool = False,
) -> dict[str, Any]:
    """Construct an OpenAI user message with ``image_url`` parts when the model supports vision."""
    uris = [u.strip() for u in (image_data_uris or []) if u.strip().startswith("data:image/")]
    if supports_vision and uris:
        parts: list[dict[str, Any]] = [{"type": "text", "text": text}]
        for uri in uris[:4]:
            parts.append({"type": "image_url", "image_url": {"url": uri}})
        return {"role": "user", "content": parts}
    return {"role": "user", "content": text}
