"""Security regressions for SDK daemon hub startup gating."""

from __future__ import annotations

import pytest
import websockets
from langbot_plugin.api.agent_tools import coding_relay, daemon

STRONG_TOKEN = "K7mQ2vR9xT4pW8nC3yH6jL1sD5gB0zF2"
HUBS = (
    pytest.param(daemon.AgentRuntimeDaemonHub, id="agent-runtime-daemon-hub"),
    pytest.param(coding_relay.AgentRuntimeDaemonHub, id="coding-relay-hub"),
)


@pytest.fixture(autouse=True)
def _clear_daemon_environment(monkeypatch):
    for suffix in ("ENABLED", "HOST", "PORT", "TOKEN"):
        monkeypatch.delenv(f"LANGBOT_AGENT_RUNTIME_DAEMON_{suffix}", raising=False)


def _unexpected_serve(monkeypatch):
    async def unexpected(*args, **kwargs):
        raise AssertionError("unsafe daemon hub settings must not bind a listener")

    monkeypatch.setattr(websockets, "serve", unexpected)


@pytest.mark.parametrize("hub_cls", HUBS)
@pytest.mark.parametrize("token", ["", "   ", "\t\n", " secret-token ", "secret token"])
async def test_hub_start_rejects_empty_or_padded_token(monkeypatch, hub_cls, token):
    _unexpected_serve(monkeypatch)
    hub = hub_cls()
    with pytest.raises(daemon.AgentRuntimeDaemonError) as exc_info:
        await hub.start(host="127.0.0.1", port=0, token=token)
    assert exc_info.value.code == f"{hub.error_code_prefix}.daemon_config_invalid"
    assert "daemon-token" in exc_info.value.message
    assert not hub.is_running
    await hub.stop()


@pytest.mark.parametrize("hub_cls", HUBS)
@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.5", "example.com"])
@pytest.mark.parametrize(
    "token",
    ["", "   ", "secret-token", STRONG_TOKEN[:-1], "a" * 40, STRONG_TOKEN + " "],
)
async def test_hub_start_rejects_non_loopback_without_strong_token(
    monkeypatch, hub_cls, host, token
):
    _unexpected_serve(monkeypatch)
    hub = hub_cls()
    with pytest.raises(daemon.AgentRuntimeDaemonError) as exc_info:
        await hub.start(host=host, port=0, token=token)
    assert exc_info.value.code == f"{hub.error_code_prefix}.daemon_config_invalid"
    assert "daemon-token" in exc_info.value.message
    assert not hub.is_running
    await hub.stop()


@pytest.mark.parametrize("hub_cls", HUBS)
async def test_hub_start_accepts_strong_token_for_non_loopback(hub_cls):
    hub = hub_cls()
    try:
        await hub.start(host="0.0.0.0", port=0, token=STRONG_TOKEN)
        assert hub.is_running
        assert hub.token == STRONG_TOKEN
    finally:
        await hub.stop()


@pytest.mark.parametrize("hub_cls", HUBS)
@pytest.mark.parametrize("daemon_enabled", [False, None, "false"])
async def test_ensure_started_from_config_respects_disabled(
    monkeypatch, hub_cls, daemon_enabled
):
    _unexpected_serve(monkeypatch)
    hub = hub_cls()
    config = {
        "daemon-host": "127.0.0.1",
        "daemon-port": 0,
        "daemon-token": STRONG_TOKEN,
    }
    if daemon_enabled is not None:
        config["daemon-enabled"] = daemon_enabled
    await hub.ensure_started_from_config(config)
    assert not hub.is_running


@pytest.mark.parametrize("hub_cls", HUBS)
@pytest.mark.parametrize(
    ("overrides", "expected_error"),
    [
        ({"daemon-token": ""}, "daemon-token"),
        ({"daemon-token": "   "}, "daemon-token"),
        ({"daemon-token": " padded "}, "daemon-token"),
        (
            {"daemon-host": "0.0.0.0", "daemon-token": "secret-token"},
            "strong daemon-token",
        ),
        ({"daemon-host": "0.0.0.0", "daemon-token": ""}, "daemon-token"),
        ({"daemon-host": "   ", "daemon-token": STRONG_TOKEN}, "daemon-host"),
    ],
)
async def test_ensure_started_from_config_rejects_unsafe_hub_config(
    monkeypatch, hub_cls, overrides, expected_error
):
    _unexpected_serve(monkeypatch)
    hub = hub_cls()
    config = {
        "daemon-enabled": True,
        "daemon-host": "127.0.0.1",
        "daemon-port": 0,
        "daemon-token": STRONG_TOKEN,
        **overrides,
    }
    with pytest.raises(daemon.AgentRuntimeDaemonError) as exc_info:
        await hub.ensure_started_from_config(config)
    assert exc_info.value.code == f"{hub.error_code_prefix}.daemon_config_invalid"
    assert expected_error in exc_info.value.message
    assert not hub.is_running
    await hub.stop()


@pytest.mark.parametrize("hub_cls", HUBS)
async def test_ensure_started_from_config_starts_enabled_non_loopback_with_strong_token(
    hub_cls,
):
    hub = hub_cls()
    try:
        await hub.ensure_started_from_config(
            {
                "daemon-enabled": True,
                "daemon-host": "0.0.0.0",
                "daemon-port": 0,
                "daemon-token": STRONG_TOKEN,
            }
        )
        assert hub.is_running
    finally:
        await hub.stop()
