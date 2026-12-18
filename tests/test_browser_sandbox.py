"""Unit tests for Epic 4B: Browser sandbox SSRF/DNS-rebinding guard, CAPTCHA detection, sanitizer, and multimodal messages."""

from __future__ import annotations

import pytest

from llm_proxy.browser_sandbox.security import (
    build_multimodal_user_message,
    detect_captcha_challenge,
    sanitize_extracted_text,
    validate_browser_url,
)


@pytest.mark.parametrize(
    ("url", "expected_ok"),
    [
        ("https://docs.python.org/3/", True),
        ("http://127.0.0.1:8004/ui", False),
        ("http://169.254.169.254/latest/meta-data/", False),
        ("http://192.168.1.50:8080/v1/models", False),
        ("http://100.64.0.10:8080/", False),
        ("file:///etc/passwd", False),
        ("javascript:alert(1)", False),
    ],
)
def test_validate_browser_url_blocks_lan_metadata_and_bad_schemes(
    url: str, expected_ok: bool
) -> None:
    """S4B.2: Browser URL validator blocks SSRF to LAN/loopback/Tailscale/metadata and non-HTTP schemes."""
    ok, _reason = validate_browser_url(url, resolve_dns=False)
    assert ok is expected_ok


def test_validate_browser_url_allows_explicit_preview_origin() -> None:
    """S4B.7: Scoped dev-server preview origin can be explicitly allowlisted."""
    ok, _ = validate_browser_url(
        "http://127.0.0.1:3000/dashboard",
        resolve_dns=False,
        allowed_preview_origins=frozenset({"http://127.0.0.1:3000"}),
    )
    assert ok is True
    ok_other, _ = validate_browser_url(
        "http://127.0.0.1:8004/ui",
        resolve_dns=False,
        allowed_preview_origins=frozenset({"http://127.0.0.1:3000"}),
    )
    assert ok_other is False


def test_detect_captcha_challenge_flags_common_bot_gates() -> None:
    """S4B.3: CAPTCHA / Cloudflare Turnstile / reCAPTCHA pages are detected and reported as blocked_captcha."""
    assert detect_captcha_challenge(
        title="Just a moment...",
        html='<div class="cf-turnstile" data-sitekey="abc"></div>',
    ) is True
    assert detect_captcha_challenge(
        title="Verify you are human",
        html='<iframe src="https://www.google.com/recaptcha/api2/anchor"></iframe>',
    ) is True
    assert detect_captcha_challenge(
        title="FastAPI Documentation",
        html="<h1>FastAPI</h1><p>Modern Python web framework.</p>",
    ) is False


def test_sanitize_extracted_text_strips_zero_width_and_bidi_chars() -> None:
    """S6.1/S4B: Hidden zero-width and bidirectional override characters are stripped from extracted DOM text."""
    dirty = "Normal\u200b text\u202e hidden\ufeff ok"
    clean = sanitize_extracted_text(dirty)
    assert "\u200b" not in clean
    assert "\u202e" not in clean
    assert "\ufeff" not in clean
    assert "Normal text hidden ok" == clean


def test_build_multimodal_user_message_supports_vision_and_text_fallback() -> None:
    """S4B.8: Multimodal builder emits OpenAI image_url parts when vision is supported, else text-only."""
    msg_vision = build_multimodal_user_message(
        text="Describe this UI screenshot.",
        image_data_uris=["data:image/png;base64,AAAA"],
        supports_vision=True,
    )
    assert msg_vision["role"] == "user"
    assert isinstance(msg_vision["content"], list)
    assert msg_vision["content"][1]["type"] == "image_url"

    msg_text = build_multimodal_user_message(
        text="Describe this UI screenshot.",
        image_data_uris=["data:image/png;base64,AAAA"],
        supports_vision=False,
    )
    assert isinstance(msg_text["content"], str)
    assert "Describe this UI screenshot." in msg_text["content"]
