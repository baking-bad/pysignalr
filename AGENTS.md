# pysignalr

Async SignalR client built on `websockets` and `aiohttp`.

## Commands

```bash
make install      # Install dependencies from uv.lock (--locked)
make lint         # Ruff automatic fixes + mypy (strict)
make format       # Format Python sources
make check        # Read-only Ruff lint/format checks + mypy (strict)
make test-unit    # Unit tests without Docker
make test         # pytest with coverage
make test-websockets COVERAGE=1  # Compatibility tests with optional coverage
make all          # format + lint + test
make build        # Build package distributions
make publish      # Publish built distributions to PyPI

# Single test
pytest --asyncio-mode=auto -s -v tests/test_pysignalr/test_pysignalr.py::test_name
```

## Architecture

**Client**: `SignalRClient` (`src/pysignalr/client.py`) — user-facing API wrapping transport + message routing.

**Transport** (`src/pysignalr/transport/`):

- `WebsocketTransport` — full lifecycle: HTTP negotiation (aiohttp), WS handshake, reconnect with exponential backoff, keepalive pings, message dispatch. Supports standard and Azure SignalR negotiation.
- `BaseWebsocketTransport` — simplified subclass, no handshake/keepalive.

**Protocol** (`src/pysignalr/protocol/`):

- `JSONProtocol` (default) - standard library `json`, record separator `\x1e`.
- `MessagePackProtocol` — msgpack, varint-prefixed length frames.

**Messages** (`src/pysignalr/messages.py`): Dataclass hierarchy rooted at `Message`. Subclasses register via `__init_subclass__(type_=...)`. `dump()` → camelCase dict.

**Flow**: raw bytes → `Protocol.decode()` → `Message` → `WebsocketTransport._callback` → `SignalRClient._on_message()` → handler callbacks.

**Streaming**: server→client (`client.stream()`), client→server (`client.client_stream()` context manager), client results (callback return value → `CompletionMessage`).

**Backoff** (`src/pysignalr/transport/websocket.py`): `run()` shares a bounded retry count across negotiation, upgrade and handshake failures. A completed handshake resets the count and delay. Delays grow up to `BACKOFF_MAX`.

## Tests

- `test_client.py` — unit tests for `_on_message()` routing, `send()`, `stream()`, `client_stream()`, error routing (AsyncMock, no network)
- `test_transport.py` — unit tests for transport (SSL, negotiate, backoff, state machine, keepalive, handshake, `_open`)
- `test_backoff.py` — unit tests for backoff logic
- `test_auth.py` — loopback server tests for credentials, redirects and reconnects (no Docker)
- `test_messagepack.py` — MessagePack encode/decode + varint helpers + `CompletionMessage` roundtrips
- `test_json_protocol.py` — JSON protocol encode/decode + handshake + all message types
- `test_messages.py` — `Message.dump()` idempotency, camelCase conversion, `streamIds`/`invocationId` handling
- `test_utils.py` — URL helpers
- `test_pysignalr.py` — integration tests (Docker, AspNetAuthExample container, auto-skipped without Docker)

Hub methods available: `SendMessage`, `AddToGroup`, `SendMessageToGroup`, `GetCurrentTime` on `weatherHub`.

## Gotchas

**Docker IP lookup**: On Docker Desktop/rootless, `container.attrs['NetworkSettings']['IPAddress']` is empty. Fall back to `NetworkSettings['Networks'][<first_network>]['IPAddress']`.

**Patching `asyncio.sleep`**: Patch the module-local reference (`pysignalr.transport.websocket.asyncio.sleep`), not the global.

**Stopping retry loops in tests**: Raise `asyncio.CancelledError` (a `BaseException`) from a mock — not caught by `except Exception`, cleanly terminates the loop.

CI runs on pull requests, pushes to master (both subject to path filters) and tags, or manually. Integration jobs share a cached ASP.NET image via `PYSIGNALR_TEST_IMAGE`; local full test runs build the image automatically. Required CI covers Python 3.11–3.15: compatibility jobs test 3.11 and 3.15, and unit jobs cover intermediate versions. ARM Linux and macOS use Python 3.15; macOS is skipped on pull requests.
