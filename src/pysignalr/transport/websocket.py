from __future__ import annotations

import asyncio
import inspect
import logging
import ssl
from collections import defaultdict
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import urljoin
from urllib.parse import urlsplit

from aiohttp import ClientConnectionError
from aiohttp import ClientPayloadError
from aiohttp import ClientResponseError
from aiohttp import ClientSession
from aiohttp import ClientTimeout
from aiohttp import ContentTypeError
from aiohttp import DummyCookieJar
from aiohttp import TCPConnector
from multidict import CIMultiDict
from websockets.asyncio.client import ClientConnection
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed
from websockets.exceptions import InvalidHandshake
from websockets.exceptions import InvalidStatus
from websockets.protocol import State
from yarl import URL

from pysignalr import BACKOFF_MAX
from pysignalr import exceptions
from pysignalr.messages import CompletionMessage
from pysignalr.messages import Message
from pysignalr.messages import PingMessage
from pysignalr.transport._auth import OriginCookies
from pysignalr.transport._auth import RequestHeaders
from pysignalr.transport._auth import origin
from pysignalr.transport._auth import split_credentials
from pysignalr.transport.abstract import ConnectionState
from pysignalr.transport.abstract import Transport
from pysignalr.utils import get_connection_url
from pysignalr.utils import get_negotiate_url
from pysignalr.utils import replace_scheme

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from collections.abc import Callable
    from collections.abc import Iterable
    from collections.abc import MutableMapping
    from typing import Any
    from typing import TypedDict

    from pysignalr.protocol.abstract import Protocol

    class _ConnectOptions(TypedDict, total=False):
        ssl: ssl.SSLContext


# NOTE: Defaults from websockets library (`connect` function)
DEFAULT_MAX_SIZE = 2**20  # 1 MB
DEFAULT_PING_INTERVAL = 20
DEFAULT_CONNECTION_TIMEOUT = 10

# NOTE: Default from SignalR documentation (`HubOptions.KeepAliveInterval`)
DEFAULT_SIGNALR_PING_INTERVAL = 15

# NOTE: Arbitrary defaults for retry logic
DEFAULT_RETRY_SLEEP = 1
DEFAULT_RETRY_MULTIPLIER = 1.1
DEFAULT_RETRY_COUNT = 10
MAX_NEGOTIATE_REDIRECTS = 100
_logger = logging.getLogger('pysignalr.transport')


class _WebsocketLogger(logging.LoggerAdapter[logging.Logger]):
    """Keep websockets' wire traces, including request URLs and headers, out of application logs."""

    def isEnabledFor(self, level: int) -> bool:
        return level > logging.DEBUG and super().isEnabledFor(level)

    def process(self, msg: Any, kwargs: MutableMapping[str, Any]) -> tuple[Any, MutableMapping[str, Any]]:
        # The default implementation would drop the `websocket` attribute that websockets adds to records.
        return msg, kwargs


class _Connect(connect):
    """Apply the negotiation credential rules to redirects handled by websockets."""

    def __init__(self, uri: str, headers: RequestHeaders, **kwargs: Any) -> None:
        self.headers = headers
        # Use the same IDNA and path encoding as aiohttp.
        uri = str(URL(uri))
        super().__init__(uri, additional_headers=headers.for_url(uri), **kwargs)

    def process_redirect(self, exc: Exception) -> Exception | str:
        if isinstance(exc, InvalidStatus) and 'Location' in exc.response.headers:
            location = replace_scheme(exc.response.headers['Location'], ws=True)
            del exc.response.headers['Location']
            exc.response.headers['Location'] = location
        result = super().process_redirect(exc)
        if isinstance(result, str) and isinstance(exc, InvalidStatus):
            self.headers.store(URL(replace_scheme(self.uri, ws=False)), exc.response.headers.get_all('Set-Cookie'))
            result, authorization = split_credentials(str(URL(result)))
            self.headers.redirect(self.uri, result, authorization)
            self.additional_headers = self.headers.for_url(result) or None
        return result


class WebsocketTransport(Transport):
    """
    WebsocketTransport is a class that manages WebSocket connections, handles sending and receiving messages,
    and manages connection states.

    Attributes:
        url (str): The URL of the WebSocket server.
        protocol (Protocol): The protocol used for message encoding/decoding.
        callback (Callable[[Message], Awaitable[None]]): The callback function to handle incoming messages.
        headers (dict[str, str] | None): HTTP headers for negotiation and WebSocket upgrade.
        skip_negotiation (bool): Whether to skip the negotiation step.
        ping_interval (int): The interval for sending ping messages to keep the connection alive.
        connection_timeout (int): The timeout for establishing a connection.
        max_size (int | None): The maximum size for incoming messages.
        access_token_factory (Callable[[], str | Awaitable[str]] | None): Returns a bearer token directly or asynchronously.
    """

    def __init__(
        self,
        url: str,
        protocol: Protocol,
        callback: Callable[[Message], Awaitable[None]],
        headers: dict[str, str] | None = None,
        skip_negotiation: bool = False,
        ping_interval: int = DEFAULT_PING_INTERVAL,
        signalr_ping_interval: int = DEFAULT_SIGNALR_PING_INTERVAL,
        connection_timeout: int = DEFAULT_CONNECTION_TIMEOUT,
        retry_sleep: float = DEFAULT_RETRY_SLEEP,
        retry_multiplier: float = DEFAULT_RETRY_MULTIPLIER,
        retry_count: int = DEFAULT_RETRY_COUNT,
        max_size: int | None = DEFAULT_MAX_SIZE,
        access_token_factory: Callable[[], str | Awaitable[str]] | None = None,
        ssl: ssl.SSLContext | None = None,
    ):
        """
        Initializes the WebSocket transport with the provided parameters.

        Args:
            url (str): The URL of the WebSocket server.
            protocol (Protocol): The protocol used for message encoding/decoding.
            callback (Callable[[Message], Awaitable[None]]): The callback function to handle incoming messages.
            headers (dict[str, str] | None): HTTP headers for negotiation and WebSocket upgrade.
            skip_negotiation (bool): Whether to skip the negotiation step.
            ping_interval (int): The interval for sending ping messages to keep the connection alive.
            signalr_ping_interval (int): The interval for sending SignalR ping messages.
            connection_timeout (int): The timeout for establishing a connection.
            max_size (int | None): The maximum size for incoming messages.
            access_token_factory (Callable[[], str | Awaitable[str]] | None): Returns a bearer token directly or asynchronously.
        """
        super().__init__()
        # Not copied, so that callers can update headers between connection attempts.
        self._initial_headers = headers if headers is not None else {}
        self._hub_url, self._url_authorization = split_credentials(url)
        self._protocol = protocol
        self._callback = callback
        self._jars: defaultdict[str, OriginCookies] = defaultdict(OriginCookies)
        self._skip_negotiation = skip_negotiation
        self._ping_interval = ping_interval
        self._signalr_ping_interval = signalr_ping_interval
        self._connection_timeout = connection_timeout
        self._max_size = max_size
        self._access_token_factory = access_token_factory
        self._retry_sleep = retry_sleep
        self._retry_multiplier = retry_multiplier
        self._retry_count = retry_count
        self._ssl = ssl

        self._state = ConnectionState.disconnected
        self._connected = asyncio.Event()
        self._ws: ClientConnection | None = None
        self._open_callback: Callable[[], Awaitable[None]] | None = None
        self._close_callback: Callable[[], Awaitable[None]] | None = None

    def on_open(self, callback: Callable[[], Awaitable[None]]) -> None:
        """
        Registers a callback function to be called when the connection is opened.

        Args:
            callback (Callable[[], Awaitable[None]]): The callback function.
        """
        self._open_callback = callback

    def on_close(self, callback: Callable[[], Awaitable[None]]) -> None:
        """
        Registers a callback function to be called when the connection is closed.

        Args:
            callback (Callable[[], Awaitable[None]]): The callback function.
        """
        self._close_callback = callback

    def on_error(self, callback: Callable[[CompletionMessage], Awaitable[None]]) -> None:
        """
        Registers a callback function to be called when an error occurs.

        Args:
            callback (Callable[[CompletionMessage], Awaitable[None]]): The callback function.
        """
        self._error_callback = callback

    async def run(self) -> None:
        """Retry failed connection attempts locally. Application exceptions propagate."""
        if self._state != ConnectionState.disconnected:
            raise RuntimeError('Cannot connect while not disconnected')

        remaining = self._retry_count
        delay = min(self._retry_sleep, BACKOFF_MAX)
        try:
            await self._set_state(ConnectionState.connecting)
            while True:
                headers = await self._prepare_headers()
                try:
                    conn, messages = await self._open(headers)
                except exceptions.NegotiationFailure as exc:
                    remaining -= 1
                    if remaining <= 0:
                        raise
                    # Exception text can contain credentials or a private URL.
                    _logger.warning(
                        'Connection failed, retrying in %.1f seconds: %s', delay, type(exc.__cause__).__name__
                    )
                else:
                    remaining = self._retry_count
                    delay = min(self._retry_sleep, BACKOFF_MAX)
                    try:
                        await self._serve(conn, messages)
                    finally:
                        self._ws = None
                        self._connected.clear()
                        await conn.close()

                await self._set_state(ConnectionState.reconnecting)
                await asyncio.sleep(delay)
                if remaining < self._retry_count:
                    delay = min(delay * self._retry_multiplier, BACKOFF_MAX)
        finally:
            await self._set_state(ConnectionState.disconnected)

    async def send(self, message: Message) -> None:
        """Send an encoded message over the current connection."""
        conn = await self._get_connection()
        await conn.send(self._protocol.encode(message))

    async def _open(self, headers: RequestHeaders) -> tuple[ClientConnection, Iterable[Message]]:
        try:
            if self._skip_negotiation:
                url = replace_scheme(self._hub_url, ws=True)
            else:
                url = await self._negotiate(headers)
            connector = self._connect(url, headers)
            conn = await connector
        except ssl.SSLCertVerificationError:
            raise
        except (exceptions.ConnectionError, InvalidStatus) as exc:
            status = exc.status if isinstance(exc, exceptions.ConnectionError) else exc.response.status_code
            if status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
                raise exceptions.AuthorizationError from exc
            if status != HTTPStatus.TOO_MANY_REQUESTS and not 500 <= status < 600:
                raise
            raise exceptions.NegotiationFailure from exc
        except (OSError, ClientConnectionError, ClientPayloadError, ClientResponseError, InvalidHandshake) as exc:
            raise exceptions.NegotiationFailure from exc

        try:
            if conn.response is not None:
                response_url = URL(replace_scheme(connector.uri, ws=False))
                headers.store(response_url, conn.response.headers.get_all('Set-Cookie'))
            return conn, await self._handshake(conn)
        except BaseException as exc:
            await conn.close()
            if isinstance(exc, ConnectionClosed):
                raise exceptions.NegotiationFailure from exc
            raise

    async def _serve(self, conn: ClientConnection, messages: Iterable[Message]) -> None:
        self._ws = conn
        await self._set_state(ConnectionState.connected)
        for message in messages:
            await self._on_message(message)
        keepalive = asyncio.create_task(self._keepalive(conn))
        process = asyncio.create_task(self._process(conn))
        try:
            done, _ = await asyncio.wait((process, keepalive), return_when=asyncio.FIRST_COMPLETED)
            if keepalive in done:
                keepalive.result()
            # A failed ping can precede delivery of the last buffered frames.
            await process
        finally:
            process.cancel()
            keepalive.cancel()
            await asyncio.gather(process, keepalive, return_exceptions=True)

    async def _prepare_headers(self) -> RequestHeaders:
        headers = CIMultiDict(self._initial_headers)
        token = self._access_token_factory() if self._access_token_factory is not None else None
        if inspect.isawaitable(token):
            token = await token
        if token:
            headers['Authorization'] = f'Bearer {token}'
        elif self._url_authorization:
            headers.setdefault('Authorization', self._url_authorization)
        return RequestHeaders(self._hub_url, headers, self._jars)

    def _connect(self, url: str, headers: RequestHeaders) -> connect:
        # websockets distinguishes an omitted ssl option from an explicit None.
        options: _ConnectOptions = {'ssl': self._ssl} if self._ssl is not None else {}
        return _Connect(
            url,
            headers,
            ping_interval=self._ping_interval,
            open_timeout=self._connection_timeout,
            close_timeout=self._connection_timeout,
            max_size=self._max_size,
            logger=_WebsocketLogger(_logger, {}),
            **options,
        )

    async def _set_state(self, state: ConnectionState) -> None:
        """
        Sets the connection state and triggers appropriate callbacks.

        Args:
            state (ConnectionState): The new connection state.
        """
        if state == self._state:
            return

        _logger.info('State change: %s -> %s', self._state.name, state.name)

        previous = self._state
        if state == ConnectionState.connecting:
            if previous != ConnectionState.disconnected:
                raise RuntimeError('Cannot connect while not disconnected')
        elif state == ConnectionState.connected:
            if previous not in (ConnectionState.connecting, ConnectionState.reconnecting):
                raise RuntimeError('Cannot connect while not connecting or reconnecting')
        elif state not in (ConnectionState.reconnecting, ConnectionState.disconnected):
            raise NotImplementedError

        # Callbacks may fail or be cancelled. Updating the state first pairs each open with exactly one close.
        self._state = state
        if state == ConnectionState.connected:
            self._connected.set()
            if self._open_callback:
                await self._open_callback()
        else:
            self._connected.clear()
            if self._close_callback and previous == ConnectionState.connected:
                await self._close_callback()

    async def _get_connection(self) -> ClientConnection:
        """
        Gets the active WebSocket connection, ensuring it is open.

        Returns:
            ClientConnection: The active WebSocket connection.

        Raises:
            RuntimeError: If the connection is closed or was never run.
        """
        try:
            await asyncio.wait_for(self._connected.wait(), self._connection_timeout)
        except TimeoutError as e:
            raise RuntimeError('The socket was never run') from e
        if not self._ws or self._ws.state != State.OPEN:
            raise RuntimeError('Connection is closed')
        return self._ws

    async def _process(self, conn: ClientConnection) -> None:
        """
        Processes incoming messages from the WebSocket connection.

        Args:
            conn (ClientConnection): The WebSocket connection.
        """
        while True:
            try:
                raw_message = await conn.recv()
            except ConnectionClosed:
                return
            await self._on_raw_message(raw_message)

    async def _keepalive(self, conn: ClientConnection) -> None:
        """
        Sends periodic ping messages to keep the connection alive.

        Args:
            conn (ClientConnection): The WebSocket connection.
        """
        while True:
            await asyncio.sleep(self._signalr_ping_interval)
            ping = self._protocol.encode(PingMessage())
            try:
                await conn.send(ping)
            except ConnectionClosed:
                return

    async def _handshake(self, conn: ClientConnection) -> Iterable[Message]:
        """
        Performs the WebSocket handshake with the server.

        Args:
            conn (ClientConnection): The WebSocket connection.
        """
        _logger.info('Sending handshake to server')
        our_handshake = self._protocol.handshake_message()
        await conn.send(self._protocol.encode(our_handshake))

        _logger.info('Awaiting handshake from server')
        raw_message = await conn.recv()
        handshake, messages = self._protocol.decode_handshake(raw_message)
        if handshake.error:
            raise ValueError(f'Handshake error: {handshake.error}')
        return messages

    async def _negotiate(self, headers: RequestHeaders) -> str:
        url = replace_scheme(self._hub_url, ws=False)
        request_url = get_negotiate_url(url)

        connector = TCPConnector(ssl=self._ssl) if self._ssl is not None else None
        async with ClientSession(
            timeout=ClientTimeout(total=self._connection_timeout),
            connector=connector,
            cookie_jar=DummyCookieJar(),
        ) as session:
            post = True
            for redirects in range(MAX_NEGOTIATE_REDIRECTS + 1):
                request = session.post if post else session.get
                async with request(
                    request_url, headers=headers.for_url(request_url), allow_redirects=False
                ) as response:
                    headers.store(response.url, response.headers.getall('Set-Cookie', []))
                    if response.status == HTTPStatus.OK:
                        try:
                            data = await response.json()
                        except (ContentTypeError, ValueError) as exc:
                            raise exceptions.NegotiationFailure from exc
                        if not isinstance(data, dict):
                            raise exceptions.NegotiationFailure from ValueError('Expected a negotiation object')
                        if not data.get('url'):
                            break
                        url = urljoin(str(response.url), replace_scheme(data['url'], ws=False))
                        url, authorization = split_credentials(url)
                        token = data.get('accessToken')
                        destination = get_negotiate_url(url)
                        post = True
                    elif response.status in (301, 302, 303, 307, 308) and response.headers.get('Location'):
                        destination = urljoin(request_url, response.headers['Location'])
                        destination, authorization = split_credentials(destination)
                        parts = urlsplit(destination)
                        path = parts.path.rstrip('/')
                        if path.endswith('/negotiate'):
                            url = parts._replace(path=path.removesuffix('/negotiate')).geturl()
                        token = None
                        post = post and response.status in (307, 308)
                    else:
                        raise exceptions.ConnectionError(response.status)

                if redirects == MAX_NEGOTIATE_REDIRECTS:
                    raise exceptions.ServerError('Negotiation redirect limit exceeded')
                headers.redirect(request_url, destination, authorization, token)
                request_url = destination

        connection_id = data.get('connectionToken')
        if not connection_id and not data.get('negotiateVersion'):
            connection_id = data.get('connectionId')
        if not connection_id:
            raise exceptions.ServerError(data.get('error') or 'Missing connection identifier')
        # A redirect to an arbitrary path (e.g. /login) may not identify a new hub.
        # Never send its private connection token back to a different origin.
        if origin(request_url) != origin(url):
            raise exceptions.ServerError('Cross-origin negotiation did not identify a hub URL')
        return get_connection_url(url, connection_id)

    async def _on_raw_message(self, raw_message: str | bytes) -> None:
        """
        Handles raw incoming messages, decoding them into protocol-specific messages.

        Args:
            raw_message (str | bytes): The raw incoming message.
        """
        for message in self._protocol.decode(raw_message):
            await self._on_message(message)

    async def _on_message(self, message: Message) -> None:
        """
        Handles decoded messages, passing them to the registered callback.

        Args:
            message (Message): The decoded message.
        """
        await self._callback(message)


class BaseWebsocketTransport(WebsocketTransport):
    """
    BaseWebsocketTransport is a subclass of WebsocketTransport that disables keepalive and handshake
    for simplified use cases.
    """

    async def _keepalive(self, conn: ClientConnection) -> None:
        """
        Disabled keepalive method.

        Args:
            conn (ClientConnection): The WebSocket connection.
        """
        return

    async def _handshake(self, conn: ClientConnection) -> Iterable[Message]:
        """
        Disabled handshake method.

        Args:
            conn (ClientConnection): The WebSocket connection.
        """
        return ()
