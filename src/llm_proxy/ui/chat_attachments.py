"""Bounded chat attachment validation, extraction, and multimodal message helpers."""

from __future__ import annotations

import base64
import posixpath
import re
from typing import Any

from fastapi import UploadFile

from llm_proxy.models import InstanceRecord

MAX_CHAT_ATTACHMENTS = 5
MAX_CHAT_IMAGE_BYTES = 5 * 1024 * 1024
MAX_CHAT_TEXT_FILE_BYTES = 2 * 1024 * 1024
MAX_CHAT_TOTAL_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_EXTRACTED_TEXT_CHARS = 32_000

_ALLOWED_IMAGE_MIMES = frozenset(
    {"image/png", "image/jpeg", "image/webp", "image/gif"}
)
_EXT_TO_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_ALLOWED_TEXT_EXTS = frozenset(
    {
        ".txt",
        ".md",
        ".markdown",
        ".py",
        ".js",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".jsx",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".conf",
        ".csv",
        ".tsv",
        ".html",
        ".htm",
        ".css",
        ".scss",
        ".sql",
        ".sh",
        ".bash",
        ".zsh",
        ".rs",
        ".go",
        ".java",
        ".c",
        ".cpp",
        ".cc",
        ".h",
        ".hpp",
        ".xml",
        ".svg",
        ".log",
        ".diff",
        ".patch",
        ".env.example",
    }
)
_ALLOWED_TEXT_BASENAMES = frozenset(
    {"Dockerfile", "Makefile", "README", "LICENSE", ".gitignore", ".dockerignore"}
)
_UNSAFE_NAME_RE = re.compile(r"[\x00-\x1f\x7f<>:\"/\\|?*]+")


class AttachmentValidationError(ValueError):
    """Raised when an uploaded chat attachment violates size or type bounds."""


def sanitize_attachment_name(raw_name: str | None, *, fallback: str = "file") -> str:
    """Return a single-segment, printable attachment filename."""
    base = posixpath.basename((raw_name or "").replace("\\", "/")).strip()
    cleaned = _UNSAFE_NAME_RE.sub("_", base).strip(". ")
    if not cleaned:
        cleaned = fallback
    return cleaned[:120]


def _detect_image_mime(raw: bytes, content_type: str, ext: str) -> str | None:
    """Identify supported image MIME type via magic bytes (or SVG excluded)."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct in _ALLOWED_IMAGE_MIMES or ext in _EXT_TO_IMAGE_MIME:
        raise AttachmentValidationError(
            "Image file header does not match a supported format (PNG, JPEG, WebP, GIF)."
        )
    return None


async def parse_uploaded_attachments(
    files: list[UploadFile] | None,
) -> list[dict[str, Any]]:
    """Validate and convert uploaded chat files into serializable attachment segments."""
    if not files:
        return []
    non_empty = [f for f in files if f is not None and (f.filename or f.size)]
    if not non_empty:
        return []
    if len(non_empty) > MAX_CHAT_ATTACHMENTS:
        raise AttachmentValidationError(
            f"Too many attachments (maximum {MAX_CHAT_ATTACHMENTS} per message)."
        )

    segments: list[dict[str, Any]] = []
    total_bytes = 0
    for idx, upload in enumerate(non_empty, start=1):
        name = sanitize_attachment_name(upload.filename, fallback=f"attachment-{idx}")
        ext = posixpath.splitext(name.lower())[1]
        raw = await upload.read(MAX_CHAT_IMAGE_BYTES + 1)
        if not raw:
            raise AttachmentValidationError(f"Uploaded file '{name}' is empty.")
        total_bytes += len(raw)
        if total_bytes > MAX_CHAT_TOTAL_UPLOAD_BYTES:
            raise AttachmentValidationError(
                f"Total upload size exceeds {MAX_CHAT_TOTAL_UPLOAD_BYTES // (1024 * 1024)} MB."
            )

        img_mime = _detect_image_mime(raw, upload.content_type or "", ext)
        if img_mime is not None:
            if len(raw) > MAX_CHAT_IMAGE_BYTES:
                raise AttachmentValidationError(
                    f"Image '{name}' exceeds {MAX_CHAT_IMAGE_BYTES // (1024 * 1024)} MB limit."
                )
            b64 = base64.b64encode(raw).decode("ascii")
            segments.append(
                {
                    "type": "attachment",
                    "kind": "image",
                    "name": name,
                    "mime": img_mime,
                    "size": len(raw),
                    "data_url": f"data:{img_mime};base64,{b64}",
                }
            )
            continue

        if len(raw) > MAX_CHAT_TEXT_FILE_BYTES:
            raise AttachmentValidationError(
                f"File '{name}' exceeds {MAX_CHAT_TEXT_FILE_BYTES // (1024 * 1024)} MB text limit."
            )
        if b"\x00" in raw:
            raise AttachmentValidationError(
                f"Binary file '{name}' is not supported. Upload images (PNG/JPEG/WebP/GIF) or text/code files."
            )
        ct = (upload.content_type or "").split(";", 1)[0].strip().lower()
        is_known_text = (
            ext in _ALLOWED_TEXT_EXTS
            or name in _ALLOWED_TEXT_BASENAMES
            or ct.startswith("text/")
            or ct in {"application/json", "application/xml", "application/yaml"}
        )
        try:
            decoded = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            if not is_known_text:
                raise AttachmentValidationError(
                    f"File '{name}' is not valid UTF-8 text or a supported image."
                ) from exc
            decoded = raw.decode("utf-8", errors="replace")

        if len(decoded) > MAX_EXTRACTED_TEXT_CHARS:
            decoded = (
                decoded[:MAX_EXTRACTED_TEXT_CHARS]
                + f"\n... [truncated after {MAX_EXTRACTED_TEXT_CHARS} chars]"
            )
        segments.append(
            {
                "type": "attachment",
                "kind": "file",
                "name": name,
                "mime": ct or "text/plain",
                "size": len(raw),
                "text": decoded,
            }
        )
    return segments


def model_supports_vision(instance: InstanceRecord | None, model_id: str) -> bool:
    """Return True if the selected model supports image inputs (or modalities are unknown)."""
    if instance is None or not getattr(instance, "model_modalities", None):
        return True
    modalities_map = instance.model_modalities
    target_key = model_id.strip()
    if not target_key and getattr(instance, "models", None):
        target_key = str(instance.models[0])
    mods = modalities_map.get(target_key)
    if not mods:
        return True
    return any(str(m).strip().lower() in {"image", "vision"} for m in mods)


def build_user_openai_content(
    content: str,
    segments: list[dict[str, Any]] | None,
    *,
    supports_vision: bool = True,
) -> str | list[dict[str, Any]]:
    """Build OpenAI user message content (plain string or multimodal parts) from text and attachments."""
    if not segments:
        return content
    attachments = [
        seg for seg in segments if isinstance(seg, dict) and seg.get("type") == "attachment"
    ]
    if not attachments:
        return content

    text_parts: list[str] = [content] if content.strip() else []
    image_urls: list[str] = []

    for att in attachments:
        kind = att.get("kind")
        name = str(att.get("name") or "attachment")
        if kind == "file":
            body = str(att.get("text") or "")
            text_parts.append(f"[Attached file: {name}]\n```\n{body}\n```")
        elif kind == "image":
            data_url = str(att.get("data_url") or "")
            if supports_vision and data_url.startswith("data:image/"):
                image_urls.append(data_url)
            elif not supports_vision:
                text_parts.append(
                    f"[Attached image '{name}' omitted because the selected model does not support vision]"
                )

    combined_text = "\n\n".join(text_parts).strip()
    if not image_urls:
        return combined_text

    parts: list[dict[str, Any]] = []
    if combined_text:
        parts.append({"type": "text", "text": combined_text})
    for url in image_urls:
        parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts
