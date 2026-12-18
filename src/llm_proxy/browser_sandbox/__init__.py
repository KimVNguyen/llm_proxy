"""Stealth Camoufox browser sandbox sidecar package (Epic 4B)."""

from llm_proxy.browser_sandbox.client import BrowserSandboxClient
from llm_proxy.browser_sandbox.security import (
    build_multimodal_user_message,
    detect_captcha_challenge,
    sanitize_extracted_text,
    validate_browser_url,
)

__all__ = [
    "BrowserSandboxClient",
    "build_multimodal_user_message",
    "detect_captcha_challenge",
    "sanitize_extracted_text",
    "validate_browser_url",
]
