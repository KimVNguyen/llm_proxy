"""Unit tests for Strata input_modalities & meta.n_ctx auto-sync (Story S0.4)."""

import httpx
import respx

from llm_proxy.model_sync import sync_instance_models
from llm_proxy.models import InstanceUpsertRequest, NodeUpsertRequest
from tests.conftest import FakeDatabase


@respx.mock
async def test_sync_instance_models_persists_input_modalities_and_vision_flag(
    fake_db: FakeDatabase,
) -> None:
    """S0.4: /v1/models architecture.input_modalities and meta.n_ctx sync onto InstanceRecord."""
    await fake_db.upsert_node(
        "amdmik",
        NodeUpsertRequest(
            host="192.168.1.50",
            mac_address="02:00:00:00:00:50",
            llm_base_url="http://192.168.1.50:8080",
        ),
        "02:00:00:00:00:50",
    )
    await fake_db.upsert_instance(
        "strata-main",
        InstanceUpsertRequest(
            node_name="amdmik",
            llm_base_url="http://192.168.1.50:8080",
            enabled=True,
        ),
    )

    respx.get("http://192.168.1.50:8080/v1/models").mock(
        return_value=httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {
                        "id": "qwen4-35b-a3b-gsq-rco-q4_k_s",
                        "context_length": 131072,
                        "meta": {"n_ctx": 131072},
                        "architecture": {
                            "input_modalities": ["text", "image"],
                            "output_modalities": ["text"],
                        },
                    },
                    {
                        "id": "gemma-4-e2b-it",
                        "meta": {"n_ctx": 8192},
                        "architecture": {"input_modalities": ["text"]},
                    },
                ],
            },
        )
    )

    async with httpx.AsyncClient() as client:
        synced = await sync_instance_models(fake_db, client, instance_name="strata-main")

    assert synced["strata-main"] == [
        "qwen4-35b-a3b-gsq-rco-q4_k_s",
        "gemma-4-e2b-it",
    ]
    inst = await fake_db.get_instance("strata-main")
    assert inst is not None
    assert inst.model_context_lengths["qwen4-35b-a3b-gsq-rco-q4_k_s"] == 131072
    assert inst.model_context_lengths["gemma-4-e2b-it"] == 8192
    assert inst.model_modalities["qwen4-35b-a3b-gsq-rco-q4_k_s"] == ["text", "image"]
    assert inst.model_modalities["gemma-4-e2b-it"] == ["text"]
    assert inst.supports_vision("qwen4-35b-a3b-gsq-rco-q4_k_s") is True
    assert inst.supports_vision("gemma-4-e2b-it") is False
    assert inst.supports_vision("unknown-model") is False
