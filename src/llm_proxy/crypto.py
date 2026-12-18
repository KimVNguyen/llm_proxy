"""Symmetric encryption helper for storing per-instance upstream API keys at rest."""

import base64
import hashlib
import logging
from collections.abc import Sequence

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from llm_proxy.config import Settings
from llm_proxy.models import SecretDecryptionError

logger = logging.getLogger(__name__)


def _derive_legacy_fernet_key(secret: str) -> bytes:
    """Derive legacy unsalted SHA-256 Fernet key for backwards-compatible decryption."""
    digest = hashlib.sha256(
        b"llm-proxy-instance-key:" + secret.encode("utf-8")
    ).digest()
    return base64.urlsafe_b64encode(digest)


def derive_fernet_key(secret: str) -> bytes:
    """Derive a URL-safe 32-byte Fernet key from an arbitrary secret via HKDF-SHA256."""
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"llm-proxy-fernet-v2",
        info=b"llm-proxy-instance-api-key",
    )
    return base64.urlsafe_b64encode(hkdf.derive(secret.encode("utf-8")))


class SecretBox:
    """Fernet wrapper with HKDF key derivation and multi-key rotation support."""

    def __init__(
        self,
        secret: str,
        *,
        fallback_secrets: Sequence[str] = (),
    ) -> None:
        raw_secrets = [secret, *fallback_secrets]
        keys: list[bytes] = []
        seen: set[bytes] = set()
        for raw in raw_secrets:
            cleaned = str(raw or "").strip()
            if not cleaned:
                continue
            for derived in (
                derive_fernet_key(cleaned),
                _derive_legacy_fernet_key(cleaned),
            ):
                if derived not in seen:
                    seen.add(derived)
                    keys.append(derived)

        if not keys:
            logger.warning(
                "Neither LLM_PROXY_ENCRYPTION_KEY nor LLM_PROXY_API_KEY is set; "
                "using ephemeral process key for instance API key encryption"
            )
            self._fernet = MultiFernet([Fernet(Fernet.generate_key())])
        else:
            self._fernet = MultiFernet([Fernet(k) for k in keys])

    def encrypt(self, plaintext: str) -> str:
        """Encrypt a non-empty secret string; returns empty string for empty input."""
        cleaned = plaintext.strip()
        if not cleaned:
            return ""
        return self._fernet.encrypt(cleaned.encode("utf-8")).decode("ascii")

    def decrypt(self, ciphertext: str) -> str:
        """Decrypt a stored Fernet token; raises SecretDecryptionError on invalid token."""
        if not ciphertext:
            return ""
        try:
            return self._fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            logger.error(
                "Failed to decrypt stored instance API key (key mismatch or corrupt)"
            )
            raise SecretDecryptionError(
                "Failed to decrypt stored instance API key (key mismatch or corrupt)"
            ) from exc

    def rotate(self, ciphertext: str) -> str:
        """Re-encrypt a valid Fernet token under the primary HKDF encryption key."""
        if not ciphertext:
            return ""
        try:
            return self._fernet.rotate(ciphertext.encode("ascii")).decode("ascii")
        except InvalidToken as exc:
            logger.error(
                "Failed to rotate stored instance API key (key mismatch or corrupt)"
            )
            raise SecretDecryptionError(
                "Failed to rotate stored instance API key (key mismatch or corrupt)"
            ) from exc


def create_secret_box(settings: Settings) -> SecretBox:
    """Create a SecretBox preferring dedicated LLM_PROXY_ENCRYPTION_KEY with API key fallback."""
    enc_key = settings.llm_proxy_encryption_key.strip()
    api_key = settings.llm_proxy_api_key.strip()
    if enc_key:
        fallbacks = (api_key,) if (api_key and api_key != enc_key) else ()
        return SecretBox(enc_key, fallback_secrets=fallbacks)
    if api_key:
        logger.warning(
            "LLM_PROXY_ENCRYPTION_KEY is not set; falling back to LLM_PROXY_API_KEY "
            "(configure a dedicated LLM_PROXY_ENCRYPTION_KEY to decouple key rotation)"
        )
        return SecretBox(api_key)
    return SecretBox("")
