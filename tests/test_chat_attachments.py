"""Unit tests for chat clipboard image paste and file upload attachments."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from fastapi import UploadFile
from fastapi.testclient import TestClient

from llm_proxy.config import Settings
from llm_proxy.models import InstanceRecord
from llm_proxy.server import create_app
from llm_proxy.ui.chat_attachments import (
    MAX_CHAT_ATTACHMENTS,
    AttachmentValidationError,
    build_user_openai_content,
    model_supports_vision,
    parse_uploaded_attachments,
)
from tests.conftest import FakeDatabase, FakePowerManager

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _make_upload(filename: str, data: bytes, content_type: str = "") -> UploadFile:
    headers = {"content-type": content_type} if content_type else None
    return UploadFile(file=io.BytesIO(data), filename=filename, headers=headers)


async def test_parse_uploaded_attachments_image_and_text() -> None:
    """Valid PNG and UTF-8 text files produce bounded attachment segments."""
    segs = await parse_uploaded_attachments(
        [
            _make_upload("clip.png", _TINY_PNG, "image/png"),
            _make_upload("notes.py", b"print('ok')\n", "text/x-python"),
        ]
    )
    assert len(segs) == 2
    assert segs[0]["kind"] == "image"
    assert segs[0]["mime"] == "image/png"
    assert segs[0]["data_url"].startswith("data:image/png;base64,")
    assert segs[1]["kind"] == "file"
    assert segs[1]["name"] == "notes.py"
    assert "print('ok')" in segs[1]["text"]


async def test_parse_uploaded_attachments_rejects_spoofed_binary_and_excess() -> None:
    """Spoofed image headers, null-byte binaries, and >5 files raise AttachmentValidationError."""
    with pytest.raises(AttachmentValidationError, match="header"):
        await parse_uploaded_attachments(
            [_make_upload("fake.png", b"not-a-png", "image/png")]
        )

    with pytest.raises(AttachmentValidationError, match="Binary file"):
        await parse_uploaded_attachments(
            [_make_upload("bin.dat", b"\x00\x01\x02\x03", "application/octet-stream")]
        )

    too_many = [
        _make_upload(f"f{i}.txt", b"hello", "text/plain")
        for i in range(MAX_CHAT_ATTACHMENTS + 1)
    ]
    with pytest.raises(AttachmentValidationError, match="Too many attachments"):
        await parse_uploaded_attachments(too_many)


def test_build_user_openai_content_respects_vision_modality() -> None:
    """Multimodal image_url parts are emitted for vision models and omitted for text-only."""
    segs = [
        {
            "type": "attachment",
            "kind": "image",
            "name": "shot.png",
            "mime": "image/png",
            "size": len(_TINY_PNG),
            "data_url": "data:image/png;base64,AAAA",
        },
        {
            "type": "attachment",
            "kind": "file",
            "name": "app.py",
            "mime": "text/plain",
            "size": 10,
            "text": "x = 1",
        },
    ]
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    vision_inst = InstanceRecord(
        id=1,
        instance_name="inst-vl",
        node_id=1,
        node_name="gpu1",
        llm_base_url="http://127.0.0.1:8000/v1",
        models=["vl-model"],
        model_modalities={"vl-model": ["text", "image"]},
        updated_at=now,
    )
    text_inst = InstanceRecord(
        id=2,
        instance_name="inst-txt",
        node_id=1,
        node_name="gpu1",
        llm_base_url="http://127.0.0.1:8001/v1",
        models=["txt-model"],
        model_modalities={"txt-model": ["text"]},
        updated_at=now,
    )

    assert model_supports_vision(vision_inst, "vl-model") is True
    assert model_supports_vision(text_inst, "txt-model") is False

    multimodal = build_user_openai_content(
        "Check this", segs, supports_vision=True
    )
    assert isinstance(multimodal, list)
    assert multimodal[0]["type"] == "text"
    assert "[Attached file: app.py]" in multimodal[0]["text"]
    assert multimodal[1] == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,AAAA"},
    }

    text_only = build_user_openai_content(
        "Check this", segs, supports_vision=False
    )
    assert isinstance(text_only, str)
    assert "[Attached file: app.py]" in text_only
    assert "does not support vision" in text_only


async def test_chat_composer_and_multipart_upload_flow(tmp_path: Path) -> None:
    """Chat & IDE composers render attachment controls and /ui/chat/send persists uploads."""
    db = FakeDatabase()
    settings = Settings(
        _env_file=None, ui_require_auth=False, agent_workspace_root=str(tmp_path)
    )
    app = create_app(
        settings=settings,
        db=db,
        power_manager=FakePowerManager(db),
        mount_ui_app=True,
    )
    client = TestClient(app)
    csrf = {"Origin": "http://testserver", "X-Requested-With": "fetch"}

    chat_html = client.get("/ui/partials/chat").text
    assert 'id="chat-file-input"' in chat_html
    assert 'id="chat-attach-btn"' in chat_html
    assert 'id="chat-attachments-preview"' in chat_html

    ws_html = client.get("/ui/partials/workspace").text
    assert 'id="chat-file-input"' in ws_html
    assert 'id="chat-attach-btn"' in ws_html
    assert 'id="chat-attachments-preview"' in ws_html

    resp = client.post(
        "/ui/chat/send",
        data={"message": "", "temperature": "0.7"},
        files=[("files", ("screenshot.png", _TINY_PNG, "image/png"))],
        headers=csrf,
    )
    assert resp.status_code == 200

    convs = await db.list_conversations()
    assert len(convs) == 1
    msgs = await db.list_chat_messages(convs[0].id)
    user_msgs = [m for m in msgs if m.role == "user"]
    assert len(user_msgs) == 1
    assert user_msgs[0].segments
    assert user_msgs[0].segments[0]["kind"] == "image"

    page = client.get(f"/ui/?tab=chat&conversation_id={convs[0].id}")
    assert page.status_code == 200
    assert 'class="chat-user-image"' in page.text
    assert "screenshot.png" in page.text
