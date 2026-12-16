"""Security regression coverage for Codex and Claude Code daemon hub gating."""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STRONG_TOKEN = "K7mQ2vR9xT4pW8nC3yH6jL1sD5gB0zF2"


@pytest.fixture(autouse=True)
def _clear_daemon_environment(monkeypatch):
    for prefix in ("LANGBOT_CODEX_DAEMON", "LANGBOT_CLAUDE_CODE_DAEMON"):
        for suffix in ("ENABLED", "HOST", "PORT", "TOKEN"):
            monkeypatch.delenv(f"{prefix}_{suffix}", raising=False)


@pytest.fixture(params=["codex-agent", "claude-code-agent"])
def plugin(request):
    for name in list(sys.modules):
        if name == "pkg" or name.startswith("pkg."):
            del sys.modules[name]
    plugin_root = ROOT / request.param
    sys.path.insert(0, str(plugin_root))
    try:
        native = importlib.import_module("pkg.native_cli")
    finally:
        sys.path.remove(str(plugin_root))
    try:
        yield types.SimpleNamespace(
            name=request.param,
            native=native,
            runner_cls=(native.NativeCodexRunner if request.param == "codex-agent" else native.NativeClaudeCodeRunner),
            error_cls=native.NativeCliError,
            error_code=(
                "codex.daemon_config_invalid" if request.param == "codex-agent" else "claude_code.daemon_config_invalid"
            ),
        )
    finally:
        for name in list(sys.modules):
            if name == "pkg" or name.startswith("pkg."):
                del sys.modules[name]


def _runner(plugin, plugin_config):
    runner = object.__new__(plugin.runner_cls)
    runner.get_plugin_config = lambda: plugin_config
    return runner


def _daemon_ctx(**overrides):
    config = {
        "location": "daemon",
        "daemon-id": "alice-laptop",
        "workspace": "/tmp/project",
    }
    config.update(overrides)
    return types.SimpleNamespace(config=config)


def _hub_config(**overrides):
    config = {
        "daemon-enabled": True,
        "daemon-host": "127.0.0.1",
        "daemon-port": 18766,
        "daemon-token": "secret-token",
    }
    config.update(overrides)
    return config


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "::1", "localhost", "[::1]"])
def test_validate_config_accepts_authenticated_loopback_daemon(plugin, host):
    config = _runner(plugin, _hub_config(**{"daemon-host": host}))._validate_config(_daemon_ctx())
    assert config["location"] == "daemon"
    assert config["daemon_hub"] == {
        "enabled": True,
        "host": host,
        "port": 18766,
        "token": "secret-token",
    }


@pytest.mark.parametrize("enabled", [False, "false", None])
def test_validate_config_requires_daemon_enabled(plugin, enabled):
    runner = _runner(plugin, _hub_config(**{"daemon-enabled": enabled}))
    with pytest.raises(plugin.error_cls) as exc_info:
        runner._validate_config(_daemon_ctx())
    assert exc_info.value.code == plugin.error_code
    assert "daemon-enabled" in exc_info.value.message


def test_validate_config_defaults_daemon_disabled_when_flag_is_absent(plugin):
    plugin_config = _hub_config()
    del plugin_config["daemon-enabled"]
    with pytest.raises(plugin.error_cls) as exc_info:
        _runner(plugin, plugin_config)._validate_config(_daemon_ctx())
    assert exc_info.value.code == plugin.error_code
    assert "daemon-enabled" in exc_info.value.message


@pytest.mark.parametrize("token", ["", "   ", None, "\ttoken\n", " secret-token "])
def test_validate_config_requires_clean_nonempty_daemon_token(plugin, token):
    runner = _runner(plugin, _hub_config(**{"daemon-token": token}))
    with pytest.raises(plugin.error_cls) as exc_info:
        runner._validate_config(_daemon_ctx())
    assert exc_info.value.code == plugin.error_code
    assert "daemon-token" in exc_info.value.message


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.5", "example.com"])
def test_validate_config_accepts_non_loopback_daemon_with_strong_token(plugin, host):
    config = _runner(plugin, _hub_config(**{"daemon-host": host, "daemon-token": STRONG_TOKEN}))._validate_config(
        _daemon_ctx()
    )
    assert config["location"] == "daemon"
    assert config["daemon_hub"]["host"] == host
    assert config["daemon_hub"]["token"] == STRONG_TOKEN


@pytest.mark.parametrize("token", ["secret-token", STRONG_TOKEN[:-1], "a" * 40, STRONG_TOKEN + " "])
def test_validate_config_rejects_weak_token_for_non_loopback_daemon(plugin, token):
    runner = _runner(plugin, _hub_config(**{"daemon-host": "0.0.0.0", "daemon-token": token}))
    with pytest.raises(plugin.error_cls) as exc_info:
        runner._validate_config(_daemon_ctx())
    assert exc_info.value.code == plugin.error_code
    assert "daemon-token" in exc_info.value.message


def test_validate_config_rejects_empty_host_even_with_strong_token(plugin):
    runner = _runner(plugin, _hub_config(**{"daemon-host": "   ", "daemon-token": STRONG_TOKEN}))
    with pytest.raises(plugin.error_cls) as exc_info:
        runner._validate_config(_daemon_ctx())
    assert exc_info.value.code == plugin.error_code
    assert "daemon-host" in exc_info.value.message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hub_config", "expected_error"),
    [
        ({"enabled": False, "host": "127.0.0.1", "port": 0, "token": "secret-token"}, "daemon-enabled"),
        ({"enabled": True, "host": "127.0.0.1", "port": 0, "token": ""}, "daemon-token"),
        ({"enabled": True, "host": "127.0.0.1", "port": 0, "token": "   "}, "daemon-token"),
        ({"enabled": True, "host": "127.0.0.1", "port": 0, "token": " padded "}, "daemon-token"),
        ({"enabled": True, "host": "0.0.0.0", "port": 0, "token": "secret-token"}, "strong daemon-token"),
        ({"enabled": True, "host": "0.0.0.0", "port": 0, "token": ""}, "daemon-token"),
        ({"enabled": True, "host": "   ", "port": 0, "token": STRONG_TOKEN}, "daemon-host"),
    ],
)
async def test_run_daemon_rejects_unsafe_hub_before_starting_listener(plugin, monkeypatch, hub_config, expected_error):
    def unexpected_hub(*_args, **_kwargs):
        raise AssertionError("unsafe daemon config must be rejected before resolving the hub")

    monkeypatch.setattr(plugin.native, "get_agent_runtime_daemon_hub", unexpected_hub)
    runner = _runner(plugin, {})
    config = {
        "daemon_hub": hub_config,
        "daemon_id": "daemon-1",
        "daemon_connect_timeout": 1,
        "langbot_assets_enabled": False,
        "timeout": 5,
    }
    ctx = types.SimpleNamespace(run_id="run-1")
    args = (ctx, config, "hello", "") + (() if plugin.name == "codex-agent" else (False,))

    async def collect():
        return [event async for event in runner._run_daemon(*args)]

    with pytest.raises(plugin.error_cls) as exc_info:
        await collect()
    assert exc_info.value.code == plugin.error_code
    assert expected_error in exc_info.value.message
