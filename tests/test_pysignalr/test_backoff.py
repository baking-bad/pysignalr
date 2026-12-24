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
async def test_token_factory_errors_propagate(error: Exception, skip: bool) -> None:
    factory = MagicMock(side_effect=error)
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
