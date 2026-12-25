from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import call
from unittest.mock import patch

import pytest
import websockets.asyncio.client
from websockets.exceptions import ConnectionClosedError
from websockets.exceptions import InvalidHandshake
from websockets.protocol import State

from pysignalr import BACKOFF_MAX
from pysignalr.exceptions import NegotiationFailure
from pysignalr.transport.websocket import WebsocketTransport


def test_websockets_iterator_unchanged() -> None:
    assert websockets.asyncio.client.connect.__aiter__.__module__ == 'websockets.asyncio.client'


@pytest.mark.parametrize('failure', [TimeoutError(), ConnectionRefusedError(), InvalidHandshake()])
async def test_upgrade_failure_has_bounded_backoff(failure: Exception) -> None:
    transport = WebsocketTransport(
        url='ws://localhost/hub',
        protocol=MagicMock(),
        callback=AsyncMock(),
        skip_negotiation=True,
        retry_count=4,
        retry_sleep=20,
        retry_multiplier=2,
    )
    with (
        patch('pysignalr.transport.websocket._Connect', new_callable=AsyncMock, side_effect=failure) as connect,
        patch('pysignalr.transport.websocket.asyncio.sleep', new_callable=AsyncMock) as sleep,
        pytest.raises(NegotiationFailure),
    ):
        await transport.run()
    assert connect.await_count == 4
    assert sleep.await_args_list == [call(20), call(40), call(BACKOFF_MAX)]


async def test_disconnect_before_hub_handshake_uses_retry_budget() -> None:
    transport = WebsocketTransport(
        'ws://localhost/hub', MagicMock(), AsyncMock(), skip_negotiation=True, retry_count=2, retry_sleep=0
    )
    conn = AsyncMock()
    conn.response = None
    conn.recv.side_effect = ConnectionClosedError(None, None)
    with (
        patch('pysignalr.transport.websocket._Connect', new_callable=AsyncMock, return_value=conn) as connect,
        pytest.raises(NegotiationFailure),
    ):
        await asyncio.wait_for(transport.run(), 2)
    assert connect.await_count == conn.close.await_count == 2


@pytest.mark.parametrize('error', [KeyError('token'), OSError(), NegotiationFailure()])
@pytest.mark.parametrize('skip', [False, True])
@pytest.mark.parametrize('async_factory', [False, True])
async def test_token_factory_errors_propagate(error: Exception, skip: bool, async_factory: bool) -> None:
    factory = AsyncMock(side_effect=error) if async_factory else MagicMock(side_effect=error)
    transport = WebsocketTransport(
        'ws://localhost/hub',
        MagicMock(),
        AsyncMock(),
        skip_negotiation=skip,
        access_token_factory=factory,
        retry_sleep=0,
    )
    with pytest.raises(type(error)) as caught:
        await transport.run()
    assert caught.value is error
    factory.assert_called_once_with()


@pytest.mark.parametrize('event', ['on_open', 'handshake_message', 'message'])
async def test_callback_failure_does_not_retry(event: str) -> None:
    handler = AsyncMock(side_effect=NegotiationFailure())
    transport = WebsocketTransport('ws://localhost/hub', MagicMock(), handler, retry_sleep=0)
    conn = AsyncMock()
    if event == 'on_open':
        transport.on_open(handler)
    elif event == 'message':
        conn.recv.return_value = 'frame'
        transport._protocol.decode.return_value = [MagicMock()]  # type: ignore[attr-defined]
    messages = [MagicMock()] if event == 'handshake_message' else []
    with patch.object(transport, '_open', return_value=(conn, messages)) as connect, pytest.raises(NegotiationFailure):
        await asyncio.wait_for(transport.run(), 2)
    connect.assert_awaited_once()
    handler.assert_awaited_once()
    conn.close.assert_awaited_once()


async def test_keepalive_close_drains_buffered_messages() -> None:
    """A failed ping mustn't interrupt the current handler or discard the next frame."""
    started = asyncio.Event()
    ping_failed = asyncio.Event()
    delivered = []
    conn = AsyncMock()
    conn.recv.side_effect = ['first', 'second', ConnectionClosedError(None, None)]

    async def send_ping(data: str) -> None:
        await started.wait()
        ping_failed.set()
        raise ConnectionClosedError(None, None)

    async def handle(frame: str) -> None:
        started.set()
        await ping_failed.wait()
        # Keep the callback active while the supervisor observes the failed ping.
        await asyncio.sleep(0.01)
        delivered.append(frame)

    protocol = MagicMock()
    protocol.decode.side_effect = lambda frame: [frame]
    conn.send.side_effect = send_ping
    transport = WebsocketTransport(
        'ws://localhost/hub', protocol, AsyncMock(side_effect=handle), signalr_ping_interval=0, retry_sleep=0
    )
    with (
        patch.object(transport, '_open', side_effect=[(conn, []), asyncio.CancelledError]),
        pytest.raises(asyncio.CancelledError),
    ):
        await asyncio.wait_for(transport.run(), 2)
    assert delivered == ['first', 'second']
    conn.send.assert_awaited_once()
    conn.close.assert_awaited_once()


async def test_other_socket_closed_in_handler_propagates_after_disconnect() -> None:
    error = ConnectionClosedError(None, None)
    handler = AsyncMock(side_effect=error)
    transport = WebsocketTransport('ws://localhost/hub', MagicMock(), handler, retry_sleep=0)
    conn = AsyncMock()
    conn.state = State.CLOSED
    conn.recv.return_value = 'frame'
    transport._protocol.decode.return_value = [MagicMock()]  # type: ignore[attr-defined]
    with (
        patch.object(transport, '_open', side_effect=[(conn, []), AssertionError('unexpected reconnect')]),
        pytest.raises(ConnectionClosedError) as caught,
    ):
        await asyncio.wait_for(transport.run(), 2)
    assert caught.value is error
    conn.close.assert_awaited_once()


async def test_cancel_pending_token_factory() -> None:
    started = asyncio.Event()
    token = asyncio.get_running_loop().create_future()

    def factory() -> asyncio.Future[str]:
        started.set()
        return token

    transport = WebsocketTransport('ws://localhost/hub', MagicMock(), AsyncMock(), access_token_factory=factory)
    with patch.object(transport, '_open') as open_connection:
        task = asyncio.create_task(transport.run())
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert token.cancelled()
        open_connection.assert_not_called()
