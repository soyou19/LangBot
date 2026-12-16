from __future__ import annotations

import types

import pytest
from components.runner import default as runner_module
from components.runner.default import DefaultRunner
from langbot_plugin.api.agent_tools.coding_relay import AgentRuntimeDaemonError
from pkg import session_management
from pkg.acp_client import AcpError
from pkg.session_management import run_daemon_control

STRONG_TOKEN = "K7mQ2vR9xT4pW8nC3yH6jL1sD5gB0zF2"


@pytest.fixture(autouse=True)
def _clear_daemon_environment(monkeypatch):
    for key in (
        "LANGBOT_ACP_DAEMON_ENABLED",
        "LANGBOT_ACP_DAEMON_HOST",
        "LANGBOT_ACP_DAEMON_PORT",
        "LANGBOT_ACP_DAEMON_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)


def _plugin_config(**overrides):
    config = {
        "daemon-enabled": True,
        "daemon-host": "127.0.0.1",
        "daemon-port": 8766,
        "daemon-token": "secret-token",
    }
    config.update(overrides)
    return config


def _runner(plugin_config: dict) -> DefaultRunner:
    runner = DefaultRunner()
    runner.get_plugin_config = lambda: plugin_config
    return runner


def _daemon_ctx(**overrides):
    config = {
        "provider": "codex",
        "location": "daemon",
        "daemon-id": "alice-laptop",
        "workspace": "/tmp/project",
    }
    config.update(overrides)
    return types.SimpleNamespace(config=config)


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "::1", "localhost", "[::1]"])
def test_validate_config_accepts_authenticated_loopback_daemon(host):
    plugin_config = _plugin_config(**{"daemon-host": host})

    config = _runner(plugin_config)._validate_config(_daemon_ctx())

    assert config["location"] == "daemon"
    assert config["daemon_hub"] == {
        "enabled": True,
        "host": host,
        "port": 8766,
        "token": "secret-token",
    }


@pytest.mark.parametrize("enabled", [False, "false", None])
def test_validate_config_requires_daemon_enabled(enabled):
    runner = _runner(_plugin_config(**{"daemon-enabled": enabled}))

    with pytest.raises(AcpError) as exc_info:
        runner._validate_config(_daemon_ctx())

    assert exc_info.value.code == "acp.daemon_config_invalid"
    assert "daemon-enabled" in exc_info.value.message


def test_validate_config_defaults_daemon_disabled_when_flag_is_absent():
    plugin_config = _plugin_config()
    del plugin_config["daemon-enabled"]

    with pytest.raises(AcpError) as exc_info:
        _runner(plugin_config)._validate_config(_daemon_ctx())

    assert exc_info.value.code == "acp.daemon_config_invalid"
    assert "daemon-enabled" in exc_info.value.message


@pytest.mark.parametrize("token", ["", "   ", None])
def test_validate_config_requires_nonempty_daemon_token(token):
    runner = _runner(_plugin_config(**{"daemon-token": token}))

    with pytest.raises(AcpError) as exc_info:
        runner._validate_config(_daemon_ctx())

    assert exc_info.value.code == "acp.daemon_config_invalid"
    assert "daemon-token" in exc_info.value.message


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.5", "example.com"])
def test_validate_config_accepts_non_loopback_daemon_with_strong_token(host):
    runner = _runner(_plugin_config(**{"daemon-host": host, "daemon-token": STRONG_TOKEN}))

    config = runner._validate_config(_daemon_ctx())

    assert config["location"] == "daemon"
    assert config["daemon_hub"]["host"] == host
    assert config["daemon_hub"]["token"] == STRONG_TOKEN


@pytest.mark.parametrize("token", ["secret-token", STRONG_TOKEN[:-1], "a" * 40, STRONG_TOKEN + " "])
def test_validate_config_rejects_weak_token_for_non_loopback_daemon(token):
    runner = _runner(_plugin_config(**{"daemon-host": "0.0.0.0", "daemon-token": token}))

    with pytest.raises(AcpError) as exc_info:
        runner._validate_config(_daemon_ctx())

    assert exc_info.value.code == "acp.daemon_config_invalid"
    assert "strong daemon-token" in exc_info.value.message
    assert "0.0.0.0" in exc_info.value.message


def test_validate_config_rejects_empty_host_even_with_strong_token():
    runner = _runner(_plugin_config(**{"daemon-host": "   ", "daemon-token": STRONG_TOKEN}))

    with pytest.raises(AcpError) as exc_info:
        runner._validate_config(_daemon_ctx())

    assert exc_info.value.code == "acp.daemon_config_invalid"
    assert "non-empty daemon-host" in exc_info.value.message


def _daemon_runtime_config(daemon_hub: dict) -> dict:
    return {
        "streaming": False,
        "daemon_hub": daemon_hub,
        "daemon_id": "daemon-1",
        "daemon_connect_timeout": 1,
        "mcp_bridge_enabled": False,
        "timeout": 5,
    }


async def _collect_daemon(runner: DefaultRunner, config: dict) -> list:
    return [result async for result in runner._run_daemon(types.SimpleNamespace(run_id="run-1"), config, "hello", "")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hub_config", "expected_error"),
    [
        (
            {"enabled": False, "host": "127.0.0.1", "port": 0, "token": "secret-token"},
            "daemon-enabled",
        ),
        (
            {"enabled": True, "host": "127.0.0.1", "port": 0, "token": "  "},
            "daemon-token",
        ),
        (
            {"enabled": True, "host": "0.0.0.0", "port": 0, "token": "secret-token"},
            "strong daemon-token",
        ),
    ],
)
async def test_run_daemon_rejects_unsafe_hub_before_starting_listener(monkeypatch, hub_config, expected_error):
    def unexpected_hub(*_args, **_kwargs):
        raise AssertionError("unsafe daemon config must be rejected before resolving the hub")

    monkeypatch.setattr(runner_module, "get_agent_runtime_daemon_hub", unexpected_hub)
    runner = DefaultRunner()

    with pytest.raises(AgentRuntimeDaemonError) as exc_info:
        await _collect_daemon(runner, _daemon_runtime_config(hub_config))

    assert exc_info.value.code == "acp.daemon_config_invalid"
    assert expected_error in exc_info.value.message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "expected_error"),
    [
        ({"daemon-enabled": False}, "daemon-enabled"),
        ({"daemon-token": ""}, "daemon-token"),
        ({"daemon-host": "0.0.0.0"}, "strong daemon-token"),
    ],
)
async def test_session_control_rejects_unsafe_hub_before_starting_listener(monkeypatch, overrides, expected_error):
    def unexpected_hub(*_args, **_kwargs):
        raise AssertionError("unsafe daemon config must be rejected before resolving the hub")

    monkeypatch.setattr(session_management, "get_agent_runtime_daemon_hub", unexpected_hub)
    plugin = types.SimpleNamespace(get_config=lambda: _plugin_config(**overrides))
    control = {"location": "daemon", "daemon_id": "daemon-1"}

    with pytest.raises(RuntimeError) as exc_info:
        await run_daemon_control(plugin, control, "session.list")

    assert expected_error in str(exc_info.value)
