from __future__ import annotations

import asyncio
import ssl
from http.cookies import SimpleCookie
from typing import TYPE_CHECKING
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
from aiohttp import ClientConnectorCertificateError
from aiohttp import ServerConnectionError
from multidict import CIMultiDict
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response
from yarl import URL

from pysignalr.client import SignalRClient
from pysignalr.exceptions import AuthorizationError
from pysignalr.exceptions import ConnectionError as SignalRConnectionError
from pysignalr.exceptions import NegotiationFailure
from pysignalr.exceptions import ServerError
from pysignalr.messages import HandshakeResponseMessage
from pysignalr.messages import InvocationMessage
from pysignalr.messages import PingMessage
from pysignalr.messages import StreamInvocationMessage
from pysignalr.protocol.json import JSONProtocol
from pysignalr.protocol.messagepack import MessagepackProtocol
from pysignalr.transport.abstract import ConnectionState
from pysignalr.transport.websocket import BaseWebsocketTransport
from pysignalr.transport.websocket import WebsocketTransport

if TYPE_CHECKING:
    from pysignalr.protocol.abstract import Protocol


def _response_mock(
    status: int = 200,
    json_data: dict[str, Any] | None = None,
    cookies: dict[str, str] | None = None,
    url: str = 'http://localhost/hub/negotiate',
) -> MagicMock:
    response = MagicMock()
    response.status = status
    response.json = AsyncMock(return_value=json_data if json_data is not None else {'connectionId': 'test-id'})
    response.headers = CIMultiDict(('Set-Cookie', c.OutputString()) for c in SimpleCookie(cookies or {}).values())
    response.url = URL(url)
    response.__aenter__ = AsyncMock(return_value=response)
    response.__aexit__ = AsyncMock(return_value=False)
    return response


def _session_mock(response: MagicMock) -> MagicMock:
    session = MagicMock()
    session.post = MagicMock(return_value=response)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    return session


async def _negotiate(client: SignalRClient) -> tuple[str, CIMultiDict[str]]:
    transport = client._transport
    headers = await transport._prepare_headers()
    url = await transport._negotiate(headers)
    return url, headers.for_url(url)


class TestNegotiate:
    @pytest.mark.parametrize('custom_ssl', [True, False])
    async def test_ssl_connector(self, custom_ssl: bool) -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT) if custom_ssl else None
        client = SignalRClient('http://localhost/hub', ssl=context)
        with (
            patch('pysignalr.transport.websocket.TCPConnector') as connector,
            patch(
                'pysignalr.transport.websocket.ClientSession', return_value=_session_mock(_response_mock())
            ) as session,
        ):
            url, _ = await _negotiate(client)
        assert url == 'ws://localhost/hub?id=test-id'
        if custom_ssl:
            connector.assert_called_once_with(ssl=context)
        else:
            connector.assert_not_called()
        assert session.call_args.kwargs['connector'] is (connector.return_value if custom_ssl else None)

    @pytest.mark.parametrize('data', [{'error': 'denied'}, {'negotiateVersion': 1, 'connectionId': 'public'}])
    async def test_missing_connection_identifier(self, data: dict[str, Any]) -> None:
        session = _session_mock(_response_mock(json_data=data))
        with patch('pysignalr.transport.websocket.ClientSession', return_value=session), pytest.raises(ServerError):
            await _negotiate(SignalRClient('http://localhost/hub'))

    @pytest.mark.parametrize('headers', [{}, {'Cookie': 'session=abc'}])
    async def test_negotiated_cookies(self, headers: dict[str, str]) -> None:
        headers = headers.copy()
        client = SignalRClient('http://localhost/hub', headers=headers)
        session = _session_mock(_response_mock(cookies={'node': 'a;b'}))
        with patch('pysignalr.transport.websocket.ClientSession', return_value=session):
            for _ in range(2):
                _, result = await _negotiate(client)
                cookies = SimpleCookie(result['Cookie'])
                assert cookies['node'].value == 'a;b'
                if headers:
                    assert cookies['session'].value == 'abc'
        assert session.post.call_args.kwargs['headers']['Cookie'] == result['Cookie']
        # Changing the caller cookie must leave the sticky cookie in place.
        headers['Cookie'] = 'session=refreshed'
        refreshed = (await client._transport._prepare_headers()).for_url('ws://localhost/hub')
        assert {k: c.value for k, c in SimpleCookie(refreshed['Cookie']).items()} == {
            'node': 'a;b',
            'session': 'refreshed',
        }


def _make_transport(**kwargs: Any) -> WebsocketTransport:
    defaults: dict[str, Any] = {
        'url': 'http://localhost/hub',
        'protocol': MagicMock(),
        'callback': AsyncMock(),
    }
    defaults.update(kwargs)
    return WebsocketTransport(**defaults)


class TestOnCloseCallback:
    def test_on_close_registers_callback(self) -> None:
        transport = _make_transport()
        cb = AsyncMock()
        transport.on_close(cb)
        assert transport._close_callback is cb


class TestOnErrorCallback:
    def test_on_error_registers_callback(self) -> None:
        transport = _make_transport()
        cb = AsyncMock()
        transport.on_error(cb)
        assert transport._error_callback is cb


class TestSetState:
    async def test_connecting_from_non_disconnected_raises(self) -> None:
        transport = _make_transport()
        # Get to connected state
        await transport._set_state(ConnectionState.connecting)
        await transport._set_state(ConnectionState.connected)
        # Now trying to connect from connected should raise
        with pytest.raises(RuntimeError, match='Cannot connect while not disconnected'):
            await transport._set_state(ConnectionState.connecting)

    async def test_connected_from_disconnected_raises(self) -> None:
        transport = _make_transport()
        # State starts as disconnected; going directly to connected is invalid
        with pytest.raises(RuntimeError, match='Cannot connect while not connecting or reconnecting'):
            await transport._set_state(ConnectionState.connected)

    async def test_reconnecting_calls_close_callback(self) -> None:
        transport = _make_transport()
        cb = AsyncMock()
        transport.on_close(cb)
        # Get to connecting → connected first
        await transport._set_state(ConnectionState.connecting)
        await transport._set_state(ConnectionState.connected)
        await transport._set_state(ConnectionState.reconnecting)
        cb.assert_called_once()

    async def test_disconnected_calls_close_callback(self) -> None:
        transport = _make_transport()
        cb = AsyncMock()
        transport.on_close(cb)
        await transport._set_state(ConnectionState.connecting)
        await transport._set_state(ConnectionState.connected)
        await transport._set_state(ConnectionState.disconnected)
        cb.assert_called_once()

    async def test_same_state_is_noop(self) -> None:
        transport = _make_transport()
        await transport._set_state(ConnectionState.disconnected)
        # No error, no state change

    async def test_invalid_state_raises_not_implemented(self) -> None:
        transport = _make_transport()
        with pytest.raises(NotImplementedError):
            await transport._set_state(MagicMock())


class TestGetConnection:
    async def test_timeout_raises_runtime_error(self) -> None:
        transport = _make_transport(connection_timeout=0.01)
        with pytest.raises(RuntimeError, match='never run'):
            await transport._get_connection()

    async def test_closed_ws_raises_runtime_error(self) -> None:
        transport = _make_transport()
        transport._connected.set()
        transport._ws = None
        with pytest.raises(RuntimeError, match='closed'):
            await transport._get_connection()

    async def test_ws_not_open_raises_runtime_error(self) -> None:
        from websockets.protocol import State

        transport = _make_transport()
        transport._connected.set()
        mock_ws = MagicMock()
        mock_ws.state = State.CLOSED
        transport._ws = mock_ws
        with pytest.raises(RuntimeError, match='closed'):
            await transport._get_connection()


class TestHandshake:
    async def test_handshake_error_raises(self) -> None:
        transport = _make_transport()
        transport._protocol.decode_handshake.return_value = (  # type: ignore[attr-defined]
            HandshakeResponseMessage(error='bad protocol'),
            [],
        )
        transport._protocol.handshake_message.return_value = MagicMock()  # type: ignore[attr-defined]
        transport._protocol.encode.return_value = b'handshake'  # type: ignore[attr-defined]

        conn = AsyncMock()
        conn.recv = AsyncMock(return_value=b'response')

        with pytest.raises(ValueError, match='Handshake error'):
            await transport._handshake(conn)

    async def test_handshake_trailing_messages(self) -> None:
        transport = _make_transport()
        trailing_msg = PingMessage()
        transport._protocol.decode_handshake.return_value = (  # type: ignore[attr-defined]
            HandshakeResponseMessage(error=None),
            [trailing_msg],
        )
        transport._protocol.handshake_message.return_value = MagicMock()  # type: ignore[attr-defined]
        transport._protocol.encode.return_value = b'handshake'  # type: ignore[attr-defined]

        conn = AsyncMock()
        conn.recv = AsyncMock(return_value=b'response')

        assert list(await transport._handshake(conn)) == [trailing_msg]


class TestOpen:
    async def test_concurrent_run_and_cancellation(self) -> None:
        transport = _make_transport()
        opened = asyncio.Event()
        closed = AsyncMock()
        transport.on_open(AsyncMock(side_effect=opened.set))
        transport.on_close(closed)
        conn = AsyncMock()
        conn.recv.side_effect = asyncio.Event().wait
        with patch.object(transport, '_open', return_value=(conn, [])):
            task = asyncio.create_task(transport.run())
            try:
                await asyncio.wait_for(opened.wait(), timeout=2)
                with pytest.raises(RuntimeError, match='not disconnected'):
                    await transport.run()
                assert transport._connected.is_set()
                closed.assert_not_awaited()
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        conn.close.assert_awaited_once()
        closed.assert_awaited_once()
        assert transport._state == ConnectionState.disconnected

    async def test_server_connection_error_raises_negotiation_failure(self) -> None:
        """ServerConnectionError during negotiate in _open raises NegotiationFailure."""
        transport = _make_transport()

        with (
            patch.object(transport, '_negotiate', side_effect=ServerConnectionError()),
            pytest.raises(NegotiationFailure),
        ):
            await transport._open(await transport._prepare_headers())

    async def test_upgrade_with_ssl(self) -> None:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        transport = _make_transport(skip_negotiation=True, ssl=ctx)
        with (
            patch(
                'pysignalr.transport.websocket._Connect', new_callable=AsyncMock, side_effect=TimeoutError
            ) as connect,
            pytest.raises(NegotiationFailure),
        ):
            await transport._open(await transport._prepare_headers())
        assert connect.call_args.kwargs['ssl'] is ctx


class TestKeepalive:
    async def test_keepalive_sends_ping(self) -> None:
        transport = _make_transport(signalr_ping_interval=0)
        transport._protocol.encode.return_value = b'ping'  # type: ignore[attr-defined]

        conn = AsyncMock()
        call_count = 0

        async def fake_sleep(seconds: float) -> None:
            nonlocal call_count
            call_count += 1
            if call_count > 1:
                raise asyncio.CancelledError

        with (
            patch('pysignalr.transport.websocket.asyncio.sleep', side_effect=fake_sleep),
            pytest.raises(asyncio.CancelledError),
        ):
            await transport._keepalive(conn)

        conn.send.assert_called_with(b'ping')


class TestBaseWebsocketTransport:
    async def test_keepalive_noop(self) -> None:
        transport = BaseWebsocketTransport(
            url='http://localhost/hub',
            protocol=MagicMock(),
            callback=AsyncMock(),
        )
        await transport._keepalive(AsyncMock())

    async def test_handshake_noop(self) -> None:
        transport = BaseWebsocketTransport(
            url='http://localhost/hub',
            protocol=MagicMock(),
            callback=AsyncMock(),
        )
        await transport._handshake(AsyncMock())


@pytest.mark.parametrize('protocol', [JSONProtocol(), MessagepackProtocol()])
async def test_transport_headers_stay_out_of_hub_frames(protocol: Protocol) -> None:
    headers = {'Cookie': 'session=private', 'authorization': 'Basic original', 'X-Custom': 'custom'}
    original = headers.copy()
    client = SignalRClient(
        'http://localhost/hub', headers=headers, protocol=protocol, access_token_factory=lambda: 'token'
    )
    response = _response_mock(cookies={'AWSALB': 'sticky'})
    with patch('pysignalr.transport.websocket.ClientSession', return_value=_session_mock(response)):
        _, result = await _negotiate(client)

    assert headers == original
    assert result['Cookie'] == 'session=private; AWSALB=sticky'
    assert result.getall('Authorization') == ['Bearer token']
    conn = AsyncMock()
    with patch.object(client._transport, '_get_connection', return_value=conn):
        await client.send('Send', [])
        await client.stream('Stream', [])

    assert conn.send.await_count == 2
    for call in conn.send.await_args_list:
        (message,) = protocol.decode(call.args[0])
        assert isinstance(message, (InvocationMessage, StreamInvocationMessage))
        assert not message.headers
    assert headers == original


async def test_redirect_limit() -> None:
    client = SignalRClient('http://localhost/hub')
    session = _session_mock(_response_mock(json_data={'url': 'http://localhost/hub'}))
    with (
        patch('pysignalr.transport.websocket.ClientSession', return_value=session),
        patch('pysignalr.transport.websocket.MAX_NEGOTIATE_REDIRECTS', 2),
        pytest.raises(ServerError, match='redirect limit'),
    ):
        await _negotiate(client)
    assert session.post.call_count == 3


@pytest.mark.parametrize('token', [None, 'service'])
async def test_service_redirect_only_forwards_issued_token(token: str | None) -> None:
    client = SignalRClient(
        'https://localhost/hub',
        headers={'Cookie': 'private=value', 'X-Api-Key': 'secret'},
        access_token_factory=lambda: 'user',
    )
    redirect = _response_mock(json_data={'url': 'https://service.example/hub', 'accessToken': token})
    session = _session_mock(redirect)
    session.post.side_effect = [redirect, _response_mock()]
    with patch('pysignalr.transport.websocket.ClientSession', return_value=session):
        url, result = await _negotiate(client)
    assert url == 'wss://service.example/hub?id=test-id'
    assert session.post.call_args_list[0].kwargs['headers']['Authorization'] == 'Bearer user'
    expected = {'Authorization': 'Bearer service'} if token else {}
    assert session.post.call_args_list[1].kwargs['headers'] == result == expected


REDIRECTS = [
    ('https://example.org:443', 'https://example.org', True),
    ('http://example.org', 'https://example.org', True),
    ('http://example.org', 'https://example.org:8443', False),
    ('http://example.org:8080', 'https://example.org', False),
    ('http://example.org', 'https://other.example', False),
    ('https://example.org', 'http://example.org', False),
]


@pytest.mark.parametrize('source,target,kept', REDIRECTS)
@pytest.mark.parametrize('credentials', ['header', 'url'])
async def test_negotiation_redirect_credentials(source: str, target: str, kept: bool, credentials: str) -> None:
    # Base64 of `user:p@ss`.
    expected = 'Basic dXNlcjpwQHNz'
    if credentials == 'url':
        client = SignalRClient(source.replace('://', '://user:p%40ss@') + '/hub')
    else:
        client = SignalRClient(f'{source}/hub', headers={'Authorization': expected})
    redirect = _response_mock(status=307)
    redirect.headers['Location'] = f'{target}/hub/negotiate'
    session = _session_mock(_response_mock())
    session.post.side_effect = [redirect, _response_mock()]
    with patch('pysignalr.transport.websocket.ClientSession', return_value=session):
        _, result = await _negotiate(client)
    first, second = session.post.call_args_list
    assert str(URL(first.args[0])) == f'{URL(source)}/hub/negotiate?negotiateVersion=1'
    assert first.kwargs['headers']['Authorization'] == expected
    assert second.kwargs['headers'].get('Authorization') == (expected if kept else None)
    assert result.get('Authorization') == (expected if kept else None)


@pytest.mark.parametrize(
    'status,expected,attempts',
    [
        (400, InvalidStatus, 1),
        (401, AuthorizationError, 1),
        (403, AuthorizationError, 1),
        (429, NegotiationFailure, 2),
        (503, NegotiationFailure, 2),
    ],
)
async def test_upgrade_status(status: int, expected: type[Exception], attempts: int) -> None:
    transport = _make_transport(skip_negotiation=True, retry_count=2, retry_sleep=0)
    error = InvalidStatus(Response(status, 'rejected', Headers()))
    with (
        patch('pysignalr.transport.websocket._Connect', new_callable=AsyncMock, side_effect=error) as connect,
        pytest.raises(expected),
    ):
        await transport.run()
    assert connect.await_count == attempts


@pytest.mark.parametrize(
    'error', [ClientConnectorCertificateError(MagicMock(), ssl.SSLCertVerificationError()), SignalRConnectionError(400)]
)
async def test_fatal_negotiation_failure(error: Exception) -> None:
    transport = _make_transport(retry_sleep=0)
    with patch.object(transport, '_negotiate', side_effect=error) as negotiate, pytest.raises(type(error)):
        await transport.run()
    negotiate.assert_awaited_once()
    assert transport._state == ConnectionState.disconnected


@pytest.mark.parametrize('error', [ssl.SSLCertVerificationError(), asyncio.CancelledError()])
async def test_fatal_upgrade_failure(error: BaseException) -> None:
    transport = _make_transport(skip_negotiation=True, retry_sleep=0)
    with (
        patch('pysignalr.transport.websocket._Connect', new_callable=AsyncMock, side_effect=error) as connect,
        pytest.raises(type(error)),
    ):
        await transport.run()
    connect.assert_awaited_once()
    assert transport._state == ConnectionState.disconnected


@pytest.mark.parametrize('location,path', [('/moved/negotiate/', '/moved'), ('/login', '/hub')])
async def test_negotiation_redirect_path(location: str, path: str) -> None:
    client = SignalRClient('http://localhost/hub')
    redirect = _response_mock(status=308)
    redirect.headers['Location'] = location
    session = _session_mock(_response_mock())
    session.post.side_effect = [redirect, _response_mock()]
    with patch('pysignalr.transport.websocket.ClientSession', return_value=session):
        url, _ = await _negotiate(client)
    assert session.post.call_args.args == (f'http://localhost{location}',)
    assert url == f'ws://localhost{path}?id=test-id'


async def test_caller_cookie_changes_after_tls_redirect() -> None:
    caller = {'Cookie': 'session=initial'}
    client = SignalRClient('http://example.org/hub', headers=caller)
    source = 'http://example.org/hub/negotiate'
    target = 'https://example.org/hub/negotiate'
    upgrade = 'wss://example.org/hub'
    headers = await client._transport._prepare_headers()
    headers.redirect(source, target, None)
    headers.store(URL(target), ['session=renewed; Secure; Path=/hub', 'node=sticky; Secure; Path=/hub'])

    for value, expected in [
        ('session=initial', 'session=renewed; node=sticky'),
        ('session=changed', 'session=changed; node=sticky'),
        ('', 'node=sticky'),
    ]:
        caller['Cookie'] = value
        headers = await client._transport._prepare_headers()
        headers.redirect(source, target, None)
        assert headers.for_url(target)['Cookie'] == expected
        assert headers.for_url(upgrade)['Cookie'] == expected
