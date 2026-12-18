"""Phase 0 unit tests for runtime configuration loading and validation."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from llm_proxy.config import Settings, load_settings


def test_load_settings_defaults(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Default configuration targets default LAN broadcast and port 8004."""
    monkeypatch.chdir(tmp_path)
    for var in (
        "DATABASE_URL",
        "LLM_PROXY_API_KEY",
        "LLM_PROXY_HOST",
        "LLM_PROXY_PORT",
        "BOOT_TIMEOUT_SECONDS",
        "DEFAULT_BROADCAST_IP",
        "IDLE_CHECK_INTERVAL_SECONDS",
        "LEASE_TTL_SECONDS",
        "LEASE_HEARTBEAT_SECONDS",
        "WORKER_CONCURRENCY",
        "STREAM_CAPTURE_MAX_BYTES",
        "UI_MOUNT_PATH",
    ):
        monkeypatch.delenv(var, raising=False)

    settings = load_settings()

    assert isinstance(settings, Settings)
    assert settings.llm_proxy_port == 8004
    assert settings.default_broadcast_ip == "192.168.1.255"
    assert settings.boot_timeout_seconds == 120
    assert settings.idle_check_interval_seconds == 15
    assert settings.lease_ttl_seconds == 60
    assert settings.lease_heartbeat_seconds == 20
    assert settings.stream_capture_max_bytes == 2 * 1024 * 1024
    assert settings.ui_mount_path == "/ui"


def test_load_settings_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Environment variables override default settings."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@127.0.0.1:5433/llm_proxy")
    monkeypatch.setenv("LLM_PROXY_API_KEY", "super-secret")
    monkeypatch.setenv("LLM_PROXY_HOST", "127.0.0.1")
    monkeypatch.setenv("LLM_PROXY_PORT", "8099")
    monkeypatch.setenv("BOOT_TIMEOUT_SECONDS", "180")
    monkeypatch.setenv("DEFAULT_BROADCAST_IP", "192.168.1.255")
    monkeypatch.setenv("IDLE_CHECK_INTERVAL_SECONDS", "30")
    monkeypatch.setenv("LEASE_TTL_SECONDS", "90")
    monkeypatch.setenv("LEASE_HEARTBEAT_SECONDS", "25")
    monkeypatch.setenv("WORKER_CONCURRENCY", "2")
    monkeypatch.setenv("UI_MOUNT_PATH", "/admin")

    settings = load_settings()

    assert settings.database_url == "postgresql://u:p@127.0.0.1:5433/llm_proxy"
    assert settings.llm_proxy_api_key == "super-secret"
    assert settings.llm_proxy_host == "127.0.0.1"
    assert settings.llm_proxy_port == 8099
    assert settings.boot_timeout_seconds == 180
    assert settings.default_broadcast_ip == "192.168.1.255"
    assert settings.idle_check_interval_seconds == 30
    assert settings.lease_ttl_seconds == 90
    assert settings.lease_heartbeat_seconds == 25
    assert settings.worker_concurrency == 2
    assert settings.ui_mount_path == "/admin"


@pytest.mark.parametrize(
    ("env_overrides", "reason"),
    [
        (
            {"LEASE_TTL_SECONDS": "20", "LEASE_HEARTBEAT_SECONDS": "20"},
            "heartbeat == ttl",
        ),
        (
            {"LEASE_TTL_SECONDS": "15", "LEASE_HEARTBEAT_SECONDS": "30"},
            "heartbeat > ttl",
        ),
        ({"LLM_PROXY_PORT": "0"}, "non-positive port"),
        ({"LLM_PROXY_PORT": "-1"}, "negative port"),
        ({"BOOT_TIMEOUT_SECONDS": "0"}, "non-positive boot timeout"),
        ({"IDLE_CHECK_INTERVAL_SECONDS": "0"}, "non-positive idle interval"),
        ({"WORKER_CONCURRENCY": "0"}, "non-positive concurrency"),
    ],
)
def test_load_settings_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    env_overrides: dict[str, str],
    reason: str,
) -> None:
    """Invalid timing, port, or concurrency configuration fails validation."""
    monkeypatch.chdir(tmp_path)
    for key, val in env_overrides.items():
        monkeypatch.setenv(key, val)

    with pytest.raises((ValueError, ValidationError), match="."):
        load_settings()


def test_env_example_documents_all_settings_fields() -> None:
    """MAINT-10: Every Settings field is documented in .env.example."""
    from pathlib import Path

    from llm_proxy.config import Settings

    env_example = Path(__file__).resolve().parents[1] / ".env.example"
    if not env_example.exists():  # pragma: no cover
        pytest.skip(".env.example not mounted in container")
    keys = {
        line.split("=", 1)[0].strip()
        for line in env_example.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.strip().startswith("#")
    }
    missing = [
        field.upper() for field in Settings.model_fields if field.upper() not in keys
    ]
    assert missing == []


def test_security_warnings_flag_defaults_and_missing_secrets() -> None:
    """SEC-12: Settings.security_warnings() reports weak defaults and empty secrets."""
    from llm_proxy.config import Settings

    default_settings = Settings(
        _env_file=None,
        database_url="postgresql://llm_proxy:llm_proxy_dev@127.0.0.1:5432/llm_proxy",
        llm_proxy_api_key="",
        llm_proxy_encryption_key="",
    )
    warnings = default_settings.security_warnings()
    assert any("llm_proxy_dev" in w for w in warnings)
    assert any("LLM_PROXY_API_KEY" in w for w in warnings)
    assert any("LLM_PROXY_ENCRYPTION_KEY" in w for w in warnings)


def test_settings_rejects_change_me_placeholders() -> None:
    """PUB-6: Placeholder 'change-me*' secrets are rejected at settings validation."""
    from llm_proxy.config import Settings

    with pytest.raises(ValidationError, match="change-me"):
        Settings(_env_file=None, llm_proxy_api_key="change-me")

    with pytest.raises(ValidationError, match="change-me"):
        Settings(
            _env_file=None,
            llm_proxy_encryption_key="change-me-to-a-separate-random-secret",
        )


def test_strata_and_agent_settings_defaults_and_bounds() -> None:
    """S1.1: Strata timeout, KV-prefix preservation, compaction model, and agent round settings validate cleanly."""
    from llm_proxy.config import Settings

    s = Settings(_env_file=None)
    assert s.upstream_read_timeout_seconds == 600.0
    assert s.agent_max_tool_rounds == 50
    assert s.agent_preserve_kv_prefix is False
    assert s.agent_compaction_model == ""
    assert s.agent_approval_idle_timeout_seconds == 300

    with pytest.raises(ValidationError):
        Settings(_env_file=None, upstream_read_timeout_seconds=0.0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, agent_max_tool_rounds=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, agent_approval_idle_timeout_seconds=0)


def test_sandbox_and_policy_settings_defaults() -> None:
    """S2.1: Sandbox, browser-sandbox, and trust-preset settings have secure defaults."""
    from llm_proxy.config import Settings

    s = Settings(_env_file=None)
    assert s.sandbox_url == ""
    assert s.sandbox_auth_secret == ""
    assert s.browser_sandbox_url == ""
    assert s.browser_sandbox_auth_secret == ""
    assert s.agent_workspace_trust_preset == "balanced"
    assert s.agent_require_read_approval is True

    with pytest.raises(ValidationError):
        Settings(_env_file=None, agent_workspace_trust_preset="yolo")  # type: ignore[arg-type]


def test_settings_env_parity_across_env_example_and_compose() -> None:
    """S0.2: Every Settings field is documented in .env.example and wired in docker-compose.yml."""
    from pathlib import Path

    from llm_proxy.config import Settings

    repo_root = Path(__file__).resolve().parent.parent
    env_example = (repo_root / ".env.example").read_text(encoding="utf-8")
    compose_txt = (repo_root / "docker-compose.yml").read_text(encoding="utf-8")

    field_env_names = sorted(name.upper() for name in Settings.model_fields)
    missing_env = [name for name in field_env_names if name not in env_example]
    missing_compose = [name for name in field_env_names if name not in compose_txt]

    assert missing_env == [], f"Missing from .env.example: {missing_env}"
    assert missing_compose == [], f"Missing from docker-compose.yml: {missing_compose}"
    assert "x-common-env:" in compose_txt
