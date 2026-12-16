"""
API integration tests for embed widget endpoints.

Tests real HTTP API behavior for embed widget functionality.

Run: uv run pytest tests/integration/api/test_embed.py -q
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import time
from pathlib import Path

import pytest
from unittest.mock import MagicMock, AsyncMock, Mock
from types import SimpleNamespace

from tests.factories import FakeApp


pytestmark = pytest.mark.integration
SESSION_ID = '31c0f2e9-b115-4ee6-8f15-3e624d6456b1'
TURNSTILE_SECRET = 'test-secret'
TURNSTILE_SITE_KEY = 'test-site-key'


def _mint_session_token(secret: str = TURNSTILE_SECRET, timestamp: float | None = None) -> str:
    ts_str = str(time.time() if timestamp is None else timestamp)
    mac = hmac.new(secret.encode(), ts_str.encode(), hashlib.sha256).hexdigest()
    return f'{ts_str}.{mac}'


VALID_SESSION_TOKEN = _mint_session_token()


def _mock_turnstile_siteverify(monkeypatch, result: dict) -> list:
    import langbot.pkg.api.http.controller.groups.pipelines.embed as embed

    calls = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, data=None, **kwargs):
            calls.append((url, data))
            return object()

    async def parse_json_response(response):
        return result

    monkeypatch.setattr(embed.httpx, 'AsyncClient', FakeAsyncClient)
    monkeypatch.setattr(embed.httpclient, 'parse_json_response', parse_json_response)
    return calls


@pytest.fixture(scope='module')
def mock_circular_import_chain():
    """Break circular import chain for API controller."""
    from tests.utils.import_isolation import isolated_sys_modules, MockLifecycleControlScope

    class FakeMinimalApplication:
        pass

    mock_app = MagicMock()
    mock_app.Application = FakeMinimalApplication

    mock_entities = MagicMock()
    mock_entities.LifecycleControlScope = MockLifecycleControlScope

    clear = [
        'langbot.pkg.api.http.controller.group',
        'langbot.pkg.api.http.controller.groups',
        'langbot.pkg.api.http.controller.groups.pipelines',
        'langbot.pkg.api.http.controller.groups.pipelines.embed',
        'langbot.pkg.api.http.controller.main',
    ]

    with isolated_sys_modules(
        mocks={
            'langbot.pkg.core.app': mock_app,
            'langbot.pkg.core.entities': mock_entities,
        },
        clear=clear,
    ):
        import langbot.pkg.api.http.controller.groups.pipelines.embed as _embed  # noqa: E402, F401

        yield


@pytest.fixture(scope='module')
def fake_embed_app():
    """Create FakeApp with embed widget services (module scope)."""
    app = FakeApp()

    app.instance_config.data.update(
        {
            'api': {'port': 5300},
            'system': {'allow_modify_login_info': True, 'limitation': {}},
        }
    )

    # Create mock web_page_bot with valid UUID format
    mock_bot_entity = Mock()
    mock_bot_entity.uuid = 'a1b2c3d4-5678-90ab-cdef-123456789abc'
    mock_bot_entity.adapter = 'web_page_bot'
    mock_bot_entity.enable = True
    mock_bot_entity.use_pipeline_uuid = 'test-pipeline-uuid'
    mock_bot_entity.name = 'Test Web Bot'
    mock_bot_entity.adapter_config = {
        'turnstile_secret_key': TURNSTILE_SECRET,
        'turnstile_site_key': TURNSTILE_SITE_KEY,
        'language': 'en_US',
        'bubble_icon': 'logo',
    }

    mock_runtime_bot = Mock()
    mock_runtime_bot.bot_entity = mock_bot_entity
    mock_runtime_bot.get_pipeline_target_for_event_type = Mock(return_value='test-pipeline-uuid')
    mock_runtime_bot.execution_context = SimpleNamespace(
        instance_uuid='instance-test',
        workspace_uuid='workspace-test',
        placement_generation=1,
    )

    # Platform manager with bots
    app.platform_mgr = Mock()
    app.platform_mgr.bots = [mock_runtime_bot]
    app.platform_mgr.resolve_public_bot = AsyncMock(
        side_effect=lambda route_key: mock_runtime_bot if route_key == mock_bot_entity.uuid else None
    )

    # WebSocket proxy bot with adapter
    mock_websocket_adapter = Mock()
    mock_websocket_adapter.get_websocket_messages = Mock(return_value=[{'id': 'msg-1', 'content': 'test message'}])
    mock_websocket_adapter.reset_session = Mock()
    mock_websocket_adapter.handle_websocket_message = AsyncMock()

    mock_ws_proxy_bot = Mock()
    mock_ws_proxy_bot.adapter = mock_websocket_adapter
    app.platform_mgr.websocket_proxy_bot = mock_ws_proxy_bot
    app.platform_mgr.get_websocket_proxy_bot = AsyncMock(return_value=mock_ws_proxy_bot)
    app.workspace_service = SimpleNamespace(
        get_execution_binding=AsyncMock(
            return_value=SimpleNamespace(
                instance_uuid='instance-test',
                workspace_uuid='workspace-test',
                placement_generation=1,
            )
        )
    )

    # Monitoring service for feedback
    app.monitoring_service = Mock()
    app.monitoring_service.record_feedback = AsyncMock()

    return app


@pytest.fixture(scope='module')
async def quart_test_client(fake_embed_app, http_controller_cls, mock_circular_import_chain):
    """Create a Quart test client with only the embed router group registered."""
    import langbot.pkg.api.http.controller.groups.pipelines.embed as embed

    controller = http_controller_cls(fake_embed_app)
    embed_group = embed.EmbedRouterGroup(fake_embed_app, controller.quart_app)
    await embed_group.initialize()

    client = controller.quart_app.test_client()
    yield client


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestEmbedWidgetEndpoint:
    """Tests for widget.js endpoint."""

    @pytest.mark.asyncio
    async def test_get_widget_js_success(self, quart_test_client, fake_embed_app):
        """GET /api/v1/embed/{bot_uuid}/widget.js returns JS."""
        response = await quart_test_client.get('/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/widget.js')

        assert response.status_code == 200
        assert 'javascript' in response.content_type
        fake_embed_app.platform_mgr.resolve_public_bot.assert_any_await('a1b2c3d4-5678-90ab-cdef-123456789abc')

        body = await response.get_data(as_text=True)
        assert 'a1b2c3d4-5678-90ab-cdef-123456789abc' in body
        assert 'baseUrl: "http://localhost"' in body
        assert f'turnstileSiteKey: "{TURNSTILE_SITE_KEY}"' in body
        assert 'turnstileConfigured: "true"' in body
        assert '__LANGBOT_' not in body

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('key', 'value'),
        [
            ('turnstile_secret_key', ''),
            ('turnstile_secret_key', '   '),
            ('turnstile_site_key', ''),
            ('turnstile_site_key', '   '),
        ],
    )
    async def test_widget_js_reports_unconfigured_turnstile(
        self, quart_test_client, fake_embed_app, monkeypatch, key, value
    ):
        config = fake_embed_app.platform_mgr.resolve_public_bot.side_effect(
            'a1b2c3d4-5678-90ab-cdef-123456789abc'
        ).bot_entity.adapter_config
        monkeypatch.setitem(config, key, value)
        response = await quart_test_client.get('/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/widget.js')

        assert response.status_code == 200
        body = await response.get_data(as_text=True)
        assert 'turnstileConfigured: "false"' in body
        assert '__LANGBOT_' not in body

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('query', 'expected_base'),
        [('', 'https://public.example/bot'), ('?preview=wizard', 'http://localhost')],
    )
    async def test_widget_preview_uses_current_backend(
        self, quart_test_client, fake_embed_app, monkeypatch, query, expected_base
    ):
        monkeypatch.setitem(fake_embed_app.instance_config.data['api'], 'webhook_prefix', 'https://public.example/bot')
        response = await quart_test_client.get('/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/widget.js' + query)
        assert response.status_code == 200
        body = await response.get_data(as_text=True)
        assert f'baseUrl: "{expected_base}"' in body
        assert f'logoUrl: "{expected_base}"' in body

    def test_widget_template_cache_reloads_after_file_change(self, monkeypatch, tmp_path):
        """Development edits to widget.js take effect without restarting the backend."""
        import langbot.pkg.api.http.controller.groups.pipelines.embed as embed

        template_path = tmp_path / 'widget.js'
        template_path.write_text('first version', encoding='utf-8')
        monkeypatch.setattr(embed.paths, 'get_resource_path', lambda _: str(template_path))
        embed._widget_template_cache = None
        embed._widget_template_cache_mtime_ns = None

        assert embed._get_widget_template() == 'first version'

        previous_mtime_ns = template_path.stat().st_mtime_ns
        template_path.write_text('second version', encoding='utf-8')
        os.utime(template_path, ns=(previous_mtime_ns + 1_000_000, previous_mtime_ns + 1_000_000))

        assert embed._get_widget_template() == 'second version'

    @pytest.mark.asyncio
    async def test_get_widget_js_invalid_uuid(self, quart_test_client):
        """GET widget.js with invalid UUID returns 400."""
        response = await quart_test_client.get('/api/v1/embed/invalid-uuid/widget.js')

        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_get_widget_js_bot_not_found(self, quart_test_client):
        """GET widget.js for non-existent bot returns 404."""
        response = await quart_test_client.get('/api/v1/embed/00000000-0000-0000-0000-000000000000/widget.js')

        assert response.status_code == 404


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestEmbedLogoEndpoint:
    """Tests for logo endpoint."""

    @pytest.mark.asyncio
    async def test_get_logo_success(self, quart_test_client):
        """GET /api/v1/embed/logo returns image."""
        response = await quart_test_client.get('/api/v1/embed/logo')

        assert response.status_code == 200
        assert 'image/webp' in response.content_type

        body = await response.get_data()
        assert body == (Path(__file__).parents[3] / 'src/langbot/templates/embed/logo.webp').read_bytes()
        assert body[:4] == b'RIFF' and body[8:12] == b'WEBP'


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestEmbedTurnstileVerifyEndpoint:
    """Tests for Turnstile verification endpoint."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('site_key', 'secret'),
        [
            (TURNSTILE_SITE_KEY, ''),
            (TURNSTILE_SITE_KEY, '   '),
            ('', TURNSTILE_SECRET),
            ('   ', TURNSTILE_SECRET),
        ],
    )
    async def test_turnstile_verify_requires_both_keys(
        self, quart_test_client, fake_embed_app, monkeypatch, site_key, secret
    ):
        """POST turnstile verify never issues a token with either key missing."""
        config = fake_embed_app.platform_mgr.resolve_public_bot.side_effect(
            'a1b2c3d4-5678-90ab-cdef-123456789abc'
        ).bot_entity.adapter_config
        monkeypatch.setitem(config, 'turnstile_site_key', site_key)
        monkeypatch.setitem(config, 'turnstile_secret_key', secret)
        response = await quart_test_client.post(
            '/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/turnstile/verify', json={'token': 'test-token'}
        )

        assert response.status_code == 503
        data = await response.get_json()
        assert data['code'] == 'embed_auth_not_configured'
        assert 'data' not in data
        assert 'Turnstile' in data['msg']
        assert 'Turnstile Secret Key' in data['msg']

    @pytest.mark.asyncio
    async def test_turnstile_verify_with_secret_returns_signed_token(self, quart_test_client, monkeypatch):
        """Configured Turnstile verifies the challenge and signs a session token."""
        calls = _mock_turnstile_siteverify(monkeypatch, {'success': True})
        response = await quart_test_client.post(
            '/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/turnstile/verify', json={'token': 'challenge-token'}
        )

        assert response.status_code == 200
        data = await response.get_json()
        token = data['data']['token']
        assert not token.endswith('.dummy')
        ts_str, mac = token.rsplit('.', 1)
        expected_mac = hmac.new(TURNSTILE_SECRET.encode(), ts_str.encode(), hashlib.sha256).hexdigest()
        assert hmac.compare_digest(mac, expected_mac)
        assert calls == [
            (
                'https://challenges.cloudflare.com/turnstile/v0/siteverify',
                {'secret': TURNSTILE_SECRET, 'response': 'challenge-token'},
            )
        ]

        messages = await quart_test_client.get(
            f'/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/messages/person?session_id={SESSION_ID}',
            headers={'Authorization': f'Bearer {token}'},
        )
        assert messages.status_code == 200

    @pytest.mark.asyncio
    async def test_turnstile_verify_rejects_failed_challenge(self, quart_test_client, monkeypatch):
        """A failed Cloudflare challenge does not mint a session token."""
        _mock_turnstile_siteverify(monkeypatch, {'success': False})
        response = await quart_test_client.post(
            '/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/turnstile/verify', json={'token': 'bad-challenge'}
        )

        assert response.status_code == 403
        assert 'data' not in await response.get_json()

    @pytest.mark.asyncio
    async def test_session_token_validation_requires_both_turnstile_keys(self, fake_embed_app, monkeypatch):
        """Signed tokens only authenticate while both Turnstile keys are configured."""
        import langbot.pkg.api.http.controller.groups.pipelines.embed as embed

        router = embed.EmbedRouterGroup(fake_embed_app, None)
        runtime_bot = fake_embed_app.platform_mgr.resolve_public_bot.side_effect('a1b2c3d4-5678-90ab-cdef-123456789abc')
        assert router._verify_session_token_value(VALID_SESSION_TOKEN, runtime_bot) is True
        with monkeypatch.context() as patch:
            patch.setitem(runtime_bot.bot_entity.adapter_config, 'turnstile_site_key', '')
            assert router._verify_session_token_value(VALID_SESSION_TOKEN, runtime_bot) is False
        with monkeypatch.context() as patch:
            patch.setitem(runtime_bot.bot_entity.adapter_config, 'turnstile_secret_key', '')
            assert router._verify_session_token_value(VALID_SESSION_TOKEN, runtime_bot) is False

    @pytest.mark.asyncio
    async def test_session_token_validation_allows_small_future_clock_skew(self, fake_embed_app):
        import langbot.pkg.api.http.controller.groups.pipelines.embed as embed

        router = embed.EmbedRouterGroup(fake_embed_app, None)
        runtime_bot = fake_embed_app.platform_mgr.resolve_public_bot.side_effect('a1b2c3d4-5678-90ab-cdef-123456789abc')
        assert router._verify_session_token_value(_mint_session_token(timestamp=time.time() + 60), runtime_bot) is True

    @pytest.mark.asyncio
    async def test_turnstile_verify_invalid_uuid(self, quart_test_client):
        """POST turnstile verify with invalid UUID returns 400."""
        response = await quart_test_client.post(
            '/api/v1/embed/invalid-uuid/turnstile/verify', json={'token': 'test-token'}
        )

        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_turnstile_verify_missing_token(self, quart_test_client):
        """POST turnstile verify without token returns 400."""
        response = await quart_test_client.post(
            '/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/turnstile/verify', json={}
        )

        assert response.status_code == 400


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestEmbedMessagesEndpoint:
    """Tests for messages endpoint."""

    @pytest.mark.asyncio
    async def test_get_messages_person_success(self, quart_test_client, fake_embed_app):
        """GET messages/person returns messages."""
        response = await quart_test_client.get(
            f'/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/messages/person?session_id={SESSION_ID}',
            headers={'Authorization': f'Bearer {VALID_SESSION_TOKEN}'},
        )

        assert response.status_code == 200
        data = await response.get_json()
        assert data['code'] == 0
        assert 'messages' in data['data']
        proxy_bot = fake_embed_app.platform_mgr.get_websocket_proxy_bot.return_value
        proxy_bot.adapter.get_websocket_messages.assert_called_with('test-pipeline-uuid', 'person', SESSION_ID)

    @pytest.mark.asyncio
    async def test_get_messages_group_success(self, quart_test_client, fake_embed_app):
        """GET messages/group returns messages."""
        response = await quart_test_client.get(
            f'/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/messages/group?session_id={SESSION_ID}',
            headers={'Authorization': f'Bearer {VALID_SESSION_TOKEN}'},
        )

        assert response.status_code == 200

        data = await response.get_json()
        assert data['code'] == 0
        assert data['data']['messages'] == [{'id': 'msg-1', 'content': 'test message'}]
        adapter = fake_embed_app.platform_mgr.get_websocket_proxy_bot.return_value.adapter
        adapter.get_websocket_messages.assert_called_with('test-pipeline-uuid', 'group', SESSION_ID)

    @pytest.mark.asyncio
    async def test_get_messages_requires_session_id(self, quart_test_client):
        """GET messages without a client session identifier returns 400."""
        response = await quart_test_client.get(
            '/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/messages/person',
            headers={'Authorization': f'Bearer {VALID_SESSION_TOKEN}'},
        )

        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_get_messages_invalid_session_type(self, quart_test_client):
        """GET messages with invalid session_type returns 400."""
        response = await quart_test_client.get(
            f'/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/messages/invalid?session_id={SESSION_ID}',
            headers={'Authorization': f'Bearer {VALID_SESSION_TOKEN}'},
        )

        assert response.status_code == 400

        assert (await response.get_json())['msg'] == 'session_type must be person or group'

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'token',
        [
            '1234567890.dummy',
            _mint_session_token(timestamp=time.time() - 86401),
            _mint_session_token(secret='wrong-secret'),
            _mint_session_token(timestamp=float('nan')),
            _mint_session_token(timestamp=float('inf')),
            _mint_session_token(timestamp=time.time() + 3600),
        ],
    )
    async def test_get_messages_rejects_invalid_or_expired_tokens(self, quart_test_client, fake_embed_app, token):
        fake_embed_app.platform_mgr.get_websocket_proxy_bot.reset_mock()
        response = await quart_test_client.get(
            f'/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/messages/person?session_id={SESSION_ID}',
            headers={'Authorization': f'Bearer {token}'},
        )

        assert response.status_code == 403
        fake_embed_app.platform_mgr.get_websocket_proxy_bot.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize('missing_key', ['turnstile_secret_key', 'turnstile_site_key'])
    @pytest.mark.parametrize(
        'auth_header', [None, 'Bearer ', 'Bearer 1234567890.dummy', f'Bearer {VALID_SESSION_TOKEN}']
    )
    async def test_get_messages_with_partial_turnstile_config_fails_closed(
        self, quart_test_client, fake_embed_app, monkeypatch, missing_key, auth_header
    ):
        config = fake_embed_app.platform_mgr.resolve_public_bot.side_effect(
            'a1b2c3d4-5678-90ab-cdef-123456789abc'
        ).bot_entity.adapter_config
        monkeypatch.setitem(config, missing_key, '')
        fake_embed_app.platform_mgr.get_websocket_proxy_bot.reset_mock()
        headers = {'Authorization': auth_header} if auth_header is not None else {}
        response = await quart_test_client.get(
            f'/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/messages/person?session_id={SESSION_ID}',
            headers=headers,
        )

        assert response.status_code == 503
        data = await response.get_json()
        assert data['code'] == 'embed_auth_not_configured'
        assert 'Turnstile Secret Key' in data['msg']
        fake_embed_app.platform_mgr.get_websocket_proxy_bot.assert_not_awaited()


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestEmbedResetEndpoint:
    """Tests for session reset endpoint."""

    @pytest.mark.asyncio
    async def test_reset_session_person_success(self, quart_test_client, fake_embed_app):
        """POST reset/person resets session."""
        response = await quart_test_client.post(
            f'/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/reset/person?session_id={SESSION_ID}',
            headers={'Authorization': f'Bearer {VALID_SESSION_TOKEN}'},
        )

        assert response.status_code == 200
        data = await response.get_json()
        assert data['code'] == 0
        proxy_bot = fake_embed_app.platform_mgr.get_websocket_proxy_bot.return_value
        proxy_bot.adapter.reset_session.assert_called_with('test-pipeline-uuid', 'person', SESSION_ID)

    @pytest.mark.asyncio
    async def test_reset_session_requires_session_id(self, quart_test_client):
        """POST reset without a client session identifier returns 400."""
        response = await quart_test_client.post(
            '/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/reset/person',
            headers={'Authorization': f'Bearer {VALID_SESSION_TOKEN}'},
        )

        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_reset_session_invalid_uuid(self, quart_test_client):
        """POST reset with invalid UUID returns 400."""
        response = await quart_test_client.post(
            '/api/v1/embed/invalid-uuid/reset/person', headers={'Authorization': f'Bearer {VALID_SESSION_TOKEN}'}
        )

        assert response.status_code == 400

    @pytest.mark.asyncio
    @pytest.mark.parametrize('missing_key', ['turnstile_secret_key', 'turnstile_site_key'])
    async def test_reset_session_with_partial_turnstile_config_fails_closed(
        self, quart_test_client, fake_embed_app, monkeypatch, missing_key
    ):
        config = fake_embed_app.platform_mgr.resolve_public_bot.side_effect(
            'a1b2c3d4-5678-90ab-cdef-123456789abc'
        ).bot_entity.adapter_config
        monkeypatch.setitem(config, missing_key, '')
        adapter = fake_embed_app.platform_mgr.get_websocket_proxy_bot.return_value.adapter
        adapter.reset_session.reset_mock()
        response = await quart_test_client.post(
            f'/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/reset/person?session_id={SESSION_ID}',
            headers={'Authorization': f'Bearer {VALID_SESSION_TOKEN}'},
        )

        assert response.status_code == 503
        assert (await response.get_json())['code'] == 'embed_auth_not_configured'
        adapter.reset_session.assert_not_called()


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestEmbedFeedbackEndpoint:
    """Tests for feedback submission endpoint."""

    @pytest.mark.asyncio
    async def test_submit_feedback_like(self, quart_test_client, fake_embed_app, monkeypatch):
        """POST feedback with type=1 (like) succeeds."""
        import langbot.pkg.api.http.controller.groups.pipelines.embed as embed

        monkeypatch.setattr(embed.uuid, 'uuid4', lambda: SimpleNamespace(hex='123456789abcdef0123456789abcdef0'))
        fake_embed_app.monitoring_service.record_feedback.reset_mock()
        response = await quart_test_client.post(
            '/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/feedback',
            headers={'Authorization': f'Bearer {VALID_SESSION_TOKEN}'},
            json={'message_id': 'msg-123', 'feedback_type': 1},
        )

        assert response.status_code == 200
        data = await response.get_json()
        assert data['code'] == 0
        assert 'feedback_id' in data['data']

        data = await response.get_json()
        assert data['code'] == 0
        assert data['data']['feedback_id'] == 'embed_123456789abc'
        called = fake_embed_app.monitoring_service.record_feedback
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == 'workspace-test'
        assert called.await_args.kwargs == {
            'feedback_id': 'embed_123456789abc',
            'feedback_type': 1,
            'bot_id': 'a1b2c3d4-5678-90ab-cdef-123456789abc',
            'bot_name': 'Test Web Bot',
            'pipeline_id': 'test-pipeline-uuid',
            'message_id': 'msg-123',
            'platform': 'web_page_bot',
        }

    @pytest.mark.asyncio
    async def test_submit_feedback_dislike(self, quart_test_client, fake_embed_app, monkeypatch):
        """POST feedback with type=2 (dislike) succeeds."""
        import langbot.pkg.api.http.controller.groups.pipelines.embed as embed

        monkeypatch.setattr(embed.uuid, 'uuid4', lambda: SimpleNamespace(hex='123456789abcdef0123456789abcdef0'))
        fake_embed_app.monitoring_service.record_feedback.reset_mock()
        response = await quart_test_client.post(
            '/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/feedback',
            headers={'Authorization': f'Bearer {VALID_SESSION_TOKEN}'},
            json={'message_id': 'msg-123', 'feedback_type': 2},
        )

        assert response.status_code == 200

        data = await response.get_json()
        assert data['code'] == 0
        assert data['data']['feedback_id'] == 'embed_123456789abc'
        called = fake_embed_app.monitoring_service.record_feedback
        assert called.await_count == 1
        assert called.await_args.args[0].workspace_uuid == 'workspace-test'
        assert called.await_args.kwargs == {
            'feedback_id': 'embed_123456789abc',
            'feedback_type': 2,
            'bot_id': 'a1b2c3d4-5678-90ab-cdef-123456789abc',
            'bot_name': 'Test Web Bot',
            'pipeline_id': 'test-pipeline-uuid',
            'message_id': 'msg-123',
            'platform': 'web_page_bot',
        }

    @pytest.mark.asyncio
    async def test_submit_feedback_invalid_type(self, quart_test_client):
        """POST feedback with invalid type returns 400."""
        response = await quart_test_client.post(
            '/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/feedback',
            headers={'Authorization': f'Bearer {VALID_SESSION_TOKEN}'},
            json={'message_id': 'msg-123', 'feedback_type': 99},
        )

        assert response.status_code == 400

    @pytest.mark.asyncio
    @pytest.mark.parametrize('missing_key', ['turnstile_secret_key', 'turnstile_site_key'])
    async def test_submit_feedback_with_partial_turnstile_config_fails_closed(
        self, quart_test_client, fake_embed_app, monkeypatch, missing_key
    ):
        config = fake_embed_app.platform_mgr.resolve_public_bot.side_effect(
            'a1b2c3d4-5678-90ab-cdef-123456789abc'
        ).bot_entity.adapter_config
        monkeypatch.setitem(config, missing_key, '')
        fake_embed_app.monitoring_service.record_feedback.reset_mock()
        response = await quart_test_client.post(
            '/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/feedback',
            headers={'Authorization': f'Bearer {VALID_SESSION_TOKEN}'},
            json={'message_id': 'msg-123', 'feedback_type': 1},
        )

        assert response.status_code == 503
        assert (await response.get_json())['code'] == 'embed_auth_not_configured'
        fake_embed_app.monitoring_service.record_feedback.assert_not_awaited()


@pytest.mark.usefixtures('mock_circular_import_chain')
class TestEmbedWebSocketEndpoint:
    """The public socket authenticates before resolving shared runtime state."""

    @pytest.mark.asyncio
    async def test_authenticates_before_connecting(self, quart_test_client, fake_embed_app, monkeypatch):
        import langbot.pkg.api.http.controller.groups.pipelines.embed as embed

        authenticated = False
        original_authenticate = embed.EmbedRouterGroup._authenticate_websocket
        original_add = embed.ws_connection_manager.add_connection
        proxy = fake_embed_app.platform_mgr.get_websocket_proxy_bot

        async def authenticate(router, runtime_bot):
            nonlocal authenticated
            token = await original_authenticate(router, runtime_bot)
            authenticated = True
            return token

        async def get_proxy(*_args, **_kwargs):
            assert authenticated, 'Runtime lookup must follow successful authentication'
            return proxy.return_value

        async def add_connection(*args, **kwargs):
            assert authenticated, 'Connection registration must follow successful authentication'
            return await original_add(*args, **kwargs)

        monkeypatch.setattr(embed.EmbedRouterGroup, '_authenticate_websocket', authenticate)
        monkeypatch.setattr(proxy, 'side_effect', get_proxy)
        monkeypatch.setattr(embed.ws_connection_manager, 'add_connection', add_connection)
        async with quart_test_client.websocket(
            f'/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/ws/connect'
            f'?session_type=person&session_id={SESSION_ID}',
            headers={'Origin': 'http://localhost'},
        ) as websocket:
            await websocket.send(json.dumps({'type': 'authenticate', 'token': VALID_SESSION_TOKEN}))
            connected = json.loads(await websocket.receive())
            assert connected['type'] == 'connected'
            assert connected['bot_uuid'] == 'a1b2c3d4-5678-90ab-cdef-123456789abc'
            await websocket.send(json.dumps({'type': 'disconnect'}))

        fake_embed_app.workspace_service.get_execution_binding.assert_awaited_with(
            'workspace-test',
            expected_generation=1,
        )

    @pytest.mark.asyncio
    async def test_rejects_non_auth_first_frame_before_runtime_lookup(self, quart_test_client, fake_embed_app):
        fake_embed_app.platform_mgr.get_websocket_proxy_bot.reset_mock()

        async with quart_test_client.websocket(
            f'/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/ws/connect'
            f'?session_type=person&session_id={SESSION_ID}',
            headers={'Origin': 'http://localhost'},
        ) as websocket:
            await websocket.send(json.dumps({'type': 'message', 'message': []}))
            response = json.loads(await websocket.receive())
            assert response == {'type': 'error', 'code': 'embed_auth_required', 'message': 'Unauthorized'}

        fake_embed_app.platform_mgr.get_websocket_proxy_bot.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rejects_invalid_turnstile_session_before_runtime_lookup(self, quart_test_client, fake_embed_app):
        fake_embed_app.platform_mgr.get_websocket_proxy_bot.reset_mock()

        async with quart_test_client.websocket(
            f'/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/ws/connect'
            f'?session_type=person&session_id={SESSION_ID}',
            headers={'Origin': 'http://localhost'},
        ) as websocket:
            await websocket.send(json.dumps({'type': 'authenticate', 'token': 'invalid'}))
            response = json.loads(await websocket.receive())
            assert response == {'type': 'error', 'code': 'embed_auth_required', 'message': 'Unauthorized'}

        fake_embed_app.platform_mgr.get_websocket_proxy_bot.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize('missing_key', ['turnstile_secret_key', 'turnstile_site_key'])
    async def test_rejects_websocket_with_partial_turnstile_config(
        self, quart_test_client, fake_embed_app, monkeypatch, missing_key
    ):
        config = fake_embed_app.platform_mgr.resolve_public_bot.side_effect(
            'a1b2c3d4-5678-90ab-cdef-123456789abc'
        ).bot_entity.adapter_config
        monkeypatch.setitem(config, missing_key, '')
        fake_embed_app.platform_mgr.get_websocket_proxy_bot.reset_mock()

        async with quart_test_client.websocket(
            f'/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/ws/connect'
            f'?session_type=person&session_id={SESSION_ID}',
            headers={'Origin': 'http://localhost'},
        ) as websocket:
            response = json.loads(await websocket.receive())
            assert response['type'] == 'error'
            assert response['code'] == 'embed_auth_not_configured'
            assert 'Turnstile' in response['message']

        fake_embed_app.platform_mgr.get_websocket_proxy_bot.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rejects_message_when_bot_is_disabled_after_connect(self, quart_test_client, fake_embed_app):
        runtime_bot = fake_embed_app.platform_mgr.resolve_public_bot.side_effect('a1b2c3d4-5678-90ab-cdef-123456789abc')
        adapter = fake_embed_app.platform_mgr.get_websocket_proxy_bot.return_value.adapter
        adapter.handle_websocket_message.reset_mock()

        async with quart_test_client.websocket(
            f'/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/ws/connect'
            f'?session_type=person&session_id={SESSION_ID}',
            headers={'Origin': 'http://localhost'},
        ) as websocket:
            await websocket.send(json.dumps({'type': 'authenticate', 'token': VALID_SESSION_TOKEN}))
            assert json.loads(await websocket.receive())['type'] == 'connected'
            runtime_bot.bot_entity.enable = False
            try:
                await websocket.send(json.dumps({'type': 'message', 'message': [{'type': 'text', 'text': 'hi'}]}))
                response = json.loads(await websocket.receive())
                assert response == {'type': 'error', 'message': 'Bot is unavailable'}
            finally:
                runtime_bot.bot_entity.enable = True

        adapter.handle_websocket_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_processes_message_while_keys_and_token_are_valid(self, quart_test_client, fake_embed_app):
        adapter = fake_embed_app.platform_mgr.get_websocket_proxy_bot.return_value.adapter
        adapter.handle_websocket_message.reset_mock()

        async with quart_test_client.websocket(
            f'/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/ws/connect'
            f'?session_type=person&session_id={SESSION_ID}',
            headers={'Origin': 'http://localhost'},
        ) as websocket:
            await websocket.send(json.dumps({'type': 'authenticate', 'token': VALID_SESSION_TOKEN}))
            assert json.loads(await websocket.receive())['type'] == 'connected'
            import langbot.pkg.api.http.controller.groups.pipelines.embed as embed

            connection = next(
                connection
                for connection in embed.ws_connection_manager.connections.values()
                if connection.session_id == SESSION_ID and connection.session_type == 'person'
            )
            assert VALID_SESSION_TOKEN not in repr(connection)
            await websocket.send(json.dumps({'type': 'message', 'message': [{'type': 'text', 'text': 'hi'}]}))
            for _ in range(100):
                if adapter.handle_websocket_message.await_count:
                    break
                await asyncio.sleep(0.01)
            adapter.handle_websocket_message.assert_awaited_once()
            await websocket.send(json.dumps({'type': 'disconnect'}))

    @pytest.mark.asyncio
    async def test_rejects_message_when_turnstile_keys_cleared_after_connect(
        self, quart_test_client, fake_embed_app, monkeypatch
    ):
        runtime_bot = fake_embed_app.platform_mgr.resolve_public_bot.side_effect('a1b2c3d4-5678-90ab-cdef-123456789abc')
        config = runtime_bot.bot_entity.adapter_config
        adapter = fake_embed_app.platform_mgr.get_websocket_proxy_bot.return_value.adapter
        adapter.handle_websocket_message.reset_mock()

        async with quart_test_client.websocket(
            f'/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/ws/connect'
            f'?session_type=person&session_id={SESSION_ID}',
            headers={'Origin': 'http://localhost'},
        ) as websocket:
            await websocket.send(json.dumps({'type': 'authenticate', 'token': VALID_SESSION_TOKEN}))
            assert json.loads(await websocket.receive())['type'] == 'connected'
            with monkeypatch.context() as patch:
                patch.setitem(config, 'turnstile_secret_key', '')
                await websocket.send(json.dumps({'type': 'message', 'message': [{'type': 'text', 'text': 'hi'}]}))
                response = json.loads(await websocket.receive())
            assert response['type'] == 'error'
            assert response['code'] == 'embed_auth_not_configured'
            assert 'Turnstile' in response['message']

        adapter.handle_websocket_message.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('key', 'rotated_value'),
        [
            ('turnstile_site_key', 'rotated-site-key'),
            ('turnstile_secret_key', 'rotated-secret'),
        ],
    )
    async def test_rejects_message_after_turnstile_key_rotation(
        self, quart_test_client, fake_embed_app, monkeypatch, key, rotated_value
    ):
        runtime_bot = fake_embed_app.platform_mgr.resolve_public_bot.side_effect('a1b2c3d4-5678-90ab-cdef-123456789abc')
        config = runtime_bot.bot_entity.adapter_config
        adapter = fake_embed_app.platform_mgr.get_websocket_proxy_bot.return_value.adapter
        adapter.handle_websocket_message.reset_mock()

        async with quart_test_client.websocket(
            f'/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/ws/connect'
            f'?session_type=person&session_id={SESSION_ID}',
            headers={'Origin': 'http://localhost'},
        ) as websocket:
            await websocket.send(json.dumps({'type': 'authenticate', 'token': VALID_SESSION_TOKEN}))
            assert json.loads(await websocket.receive())['type'] == 'connected'
            with monkeypatch.context() as patch:
                patch.setitem(config, key, rotated_value)
                await websocket.send(json.dumps({'type': 'message', 'message': [{'type': 'text', 'text': 'hi'}]}))
                response = json.loads(await websocket.receive())
            assert response['type'] == 'error'
            assert response['code'] == 'embed_session_expired'
            assert 'session expired' in response['message'].lower()

        adapter.handle_websocket_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rejects_message_when_connection_token_expires(self, quart_test_client, fake_embed_app):
        import langbot.pkg.api.http.controller.groups.pipelines.embed as embed

        adapter = fake_embed_app.platform_mgr.get_websocket_proxy_bot.return_value.adapter
        adapter.handle_websocket_message.reset_mock()

        async with quart_test_client.websocket(
            f'/api/v1/embed/a1b2c3d4-5678-90ab-cdef-123456789abc/ws/connect'
            f'?session_type=person&session_id={SESSION_ID}',
            headers={'Origin': 'http://localhost'},
        ) as websocket:
            await websocket.send(json.dumps({'type': 'authenticate', 'token': VALID_SESSION_TOKEN}))
            assert json.loads(await websocket.receive())['type'] == 'connected'
            connection = next(
                connection
                for connection in embed.ws_connection_manager.connections.values()
                if connection.session_id == SESSION_ID and connection.session_type == 'person'
            )
            connection.metadata['embed_session_token'] = _mint_session_token(timestamp=time.time() - 86401)
            await websocket.send(json.dumps({'type': 'message', 'message': [{'type': 'text', 'text': 'hi'}]}))
            response = json.loads(await websocket.receive())
            assert response['type'] == 'error'
            assert response['code'] == 'embed_session_expired'
            assert 'session expired' in response['message'].lower()

        adapter.handle_websocket_message.assert_not_awaited()
