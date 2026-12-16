from __future__ import annotations

import hmac
import inspect
import json
from http import HTTPStatus
from urllib.parse import urlsplit
import websockets
from collections.abc import Awaitable, Mapping
from typing import Callable, Coroutine, Any
import logging

from langbot_plugin.runtime.io.connections import ws as ws_connection
from langbot_plugin.runtime.io.connection import Connection
from langbot_plugin.runtime.io.controller import Controller
from langbot_plugin.runtime.io.connection import MAX_MESSAGE_BYTES
from langbot_plugin.runtime.security import is_loopback_bind_host

logger = logging.getLogger(__name__)
protocol_logger = logging.getLogger(f"{__name__}.protocol")
protocol_logger.setLevel(logging.WARNING)


def _header_values(headers: Mapping[str, Any], name: str) -> list[str]:
    """Return every value for one HTTP header without silently dropping duplicates."""

    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        values = get_all(name) or []
        if isinstance(values, str):
            return [values]
        return [str(value) for value in values]
    value = headers.get(name)
    return [] if value is None else [str(value)]


def _is_loopback_origin(value: str) -> bool:
    """Accept only a serialized http(s) origin whose hostname is loopback."""

    try:
        parsed = urlsplit(value.strip())
        hostname = parsed.hostname
        parsed.port  # Accessing the property validates malformed/non-numeric ports.
    except ValueError:
        return False
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        return False
    return hostname is not None and is_loopback_bind_host(hostname)


def _is_loopback_host_header(value: str, *, port: int) -> bool:
    """Validate a Host header against the bound loopback listener port."""

    value = value.strip()
    if not value or any(character in value for character in "/\\?#@"):
        return False
    try:
        parsed = urlsplit("//" + value)
        hostname = parsed.hostname
        host_port = parsed.port
    except ValueError:
        return False
    if (
        hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or not is_loopback_bind_host(hostname)
    ):
        return False
    if host_port is None:
        # A missing port is the scheme default (http/ws 80, https/wss 443).
        return port in (80, 443)
    return host_port == port


def _loopback_request_headers_allowed(headers: Mapping[str, Any], *, port: int) -> bool:
    """Reject cross-site browser requests aimed at a loopback-only listener.

    DNS-rebinding pages send their own non-loopback hostname in Host.  A
    malicious page served from the internet also sends a non-loopback Origin.
    Non-browser clients do not send Origin and remain accepted when Host is
    loopback (or absent).
    """

    origins = _header_values(headers, "Origin")
    if len(origins) > 1:
        return False
    if origins and not _is_loopback_origin(origins[0]):
        return False
    hosts = _header_values(headers, "Host")
    if len(hosts) > 1:
        return False
    return not hosts or _is_loopback_host_header(hosts[0], port=port)


def process_http_request(
    connection,
    request,
    health_snapshot_provider: Callable[[], Mapping[str, Any]] | None = None,
):
    """Serve aggregate JSON health alongside the WebSocket endpoint."""

    if getattr(request, "path", None) == "/healthz":
        try:
            payload: Mapping[str, Any] = (
                health_snapshot_provider()
                if health_snapshot_provider is not None
                else {"live": True}
            )
            body = json.dumps(
                payload,
                separators=(",", ":"),
                sort_keys=True,
            )
        except Exception:
            logger.exception("Failed to build Plugin Runtime health snapshot")
            return connection.respond(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                '{"live":false}\n',
            )
        return connection.respond(HTTPStatus.OK, body + "\n")
    return None


class WebSocketServerController(Controller):
    """The controller for WebSocket server."""

    _new_connection_callback: Callable[[Connection], Coroutine[Any, Any, None]]

    def __init__(
        self,
        port: int,
        *,
        host: str = "0.0.0.0",
        expected_headers: dict[str, str] | None = None,
        request_authenticator: (
            Callable[[Mapping[str, str]], bool | Awaitable[bool]] | None
        ) = None,
        health_snapshot_provider: Callable[[], Mapping[str, Any]] | None = None,
    ):
        self.port = port
        self.host = host
        self.expected_headers = dict(expected_headers or {})
        self.request_authenticator = request_authenticator
        self.health_snapshot_provider = health_snapshot_provider
        # Browser-origin/DNS-rebinding guard for loopback-only listeners.
        # Non-loopback deployments (e.g. Docker with a strong token) keep
        # their existing behaviour; token checks below still apply here.
        self.protect_loopback_browser_requests = is_loopback_bind_host(host)

    async def run(
        self,
        new_connection_callback: Callable[[Connection], Coroutine[Any, Any, None]],
    ):
        self._new_connection_callback = new_connection_callback

        async def authenticate_request(connection, request):
            if (
                self.protect_loopback_browser_requests
                and not _loopback_request_headers_allowed(
                    request.headers, port=self.port
                )
            ):
                return connection.respond(HTTPStatus.FORBIDDEN, "Forbidden")
            health_response = process_http_request(
                connection,
                request,
                self.health_snapshot_provider,
            )
            if health_response is not None:
                return health_response
            for header, expected_value in self.expected_headers.items():
                supplied_value = request.headers.get(header, "")
                if not supplied_value or not hmac.compare_digest(
                    str(expected_value), str(supplied_value)
                ):
                    return connection.respond(HTTPStatus.UNAUTHORIZED, "Unauthorized")
            if self.request_authenticator is not None:
                authenticated = self.request_authenticator(request.headers)
                if inspect.isawaitable(authenticated):
                    authenticated = await authenticated
                if not authenticated:
                    return connection.respond(HTTPStatus.UNAUTHORIZED, "Unauthorized")
            return None

        server = await websockets.serve(
            self.handle_connection,
            self.host,
            self.port,
            compression=None,
            max_size=MAX_MESSAGE_BYTES,
            process_request=authenticate_request,
            logger=protocol_logger,
            **ws_connection.timing_options(client=False),
        )
        logger.info(f"WebSocket server started on {self.host}:{self.port}")
        try:
            await server.wait_closed()
        finally:
            server.close()
            await server.wait_closed()

    async def handle_connection(self, websocket: websockets.ServerConnection):
        logger.info(f"New connection from {websocket.remote_address}")
        connection = ws_connection.WebSocketConnection(websocket)
        request = getattr(websocket, "request", None)
        if request is not None:
            connection.request_headers = request.headers
        await self._new_connection_callback(connection)
