import asyncio
import logging
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from pysignalr.client import SignalRClient
from pysignalr.exceptions import AuthorizationError
from pysignalr.exceptions import NegotiationFailure
from pysignalr.exceptions import ServerError


class Opened(Exception):
    """Stop the test client once the expected handshake succeeds."""


@pytest.mark.parametrize('rejected', [True, False])
async def test_upgrade_logs_omit_credentials(caplog: pytest.LogCaptureFixture, rejected: bool) -> None:
    async def negotiate(request: web.Request) -> web.Response:
        return web.json_response({'connectionToken': 'private-id', 'negotiateVersion': 1})

    async def upgrade(request: web.Request) -> web.WebSocketResponse:
        assert request.headers['Authorization'] == 'Bearer private-token'
        assert request.headers['Cookie'] == 'session=private-cookie'
        assert request.query['id'] == 'private-id'
        if rejected:
            raise web.HTTPForbidden(headers={'Set-Cookie': 'session=private-response'})
        return await _close_after_handshake(request)

    app = web.Application()
    app.router.add_post('/hub/negotiate', negotiate)
    app.router.add_get('/hub', upgrade)
    async with TestServer(app) as server:
        client = SignalRClient(
            str(server.make_url('/hub?key=private-query')),
            headers={'Cookie': 'session=private-cookie', 'X-Api-Key': 'private-key'},
            access_token_factory=lambda: 'private-token',
        )
        client.on_open(AsyncMock(side_effect=Opened))
        with (
            caplog.at_level(logging.DEBUG, logger='pysignalr.transport'),
            pytest.raises(AuthorizationError if rejected else Opened),
        ):
            await asyncio.wait_for(client.run(), timeout=5)
    logs = [record.getMessage() for record in caplog.records if record.name.startswith('pysignalr.transport')]
    assert any('State change' in message for message in logs)
    assert all('private-' not in message for message in logs)


async def _close_after_handshake(
    request: web.Request, ws: web.WebSocketResponse | None = None
) -> web.WebSocketResponse:
    if ws is None:
        ws = web.WebSocketResponse()
    await ws.prepare(request)
    await ws.receive_str()
    await ws.send_str('{}\x1e')
    await ws.close()
    return ws


@pytest.mark.parametrize('redirect', [None, 'url', 'token'])
@pytest.mark.parametrize('async_factory', [False, True])
async def test_authenticated_reconnect(redirect: str | None, async_factory: bool) -> None:
    requests: list[tuple[str, str | None]] = []
    attempt = 0

    async def handle(request: web.Request) -> web.StreamResponse:
        nonlocal attempt
        auth = request.headers.get('Authorization')
        requests.append((request.path_qs, auth))
        if request.path == '/hub/negotiate':
            attempt += 1
            if auth != f'Bearer user-{attempt}':
                raise web.HTTPUnauthorized
            if redirect:
                data = {'url': f'{request.url.origin()}/service?empty=&x=1&x=2'}
                if redirect == 'token':
                    data['accessToken'] = f'service-{attempt}'
                return web.json_response(data)

        expected = 'service' if redirect == 'token' else 'user'
        if auth != f'Bearer {expected}-{attempt}':
            raise web.HTTPUnauthorized
        if request.method == 'POST':
            if redirect:
                return web.json_response(
                    {'negotiateVersion': 1, 'connectionId': 'public', 'connectionToken': f'private-{attempt}'}
                )
            return web.json_response({'connectionId': f'legacy-{attempt}'})

        return await _close_after_handshake(request)

    app = web.Application()
    app.router.add_route('*', '/{path:.*}', handle)
    async with TestServer(app) as server:
        tokens = iter(['user-1', 'user-2'])

        async def get_token() -> str:
            return next(tokens)

        client = SignalRClient(
            str(server.make_url('/hub?tag=test' if redirect else '/hub?tag=test&negotiateVersion=0')),
            retry_sleep=0,
            access_token_factory=get_token if async_factory else lambda: next(tokens),
        )
        client.on_open(AsyncMock(side_effect=[None, Opened]))
        with pytest.raises(Opened):
            await asyncio.wait_for(client.run(), timeout=5)

    expected_requests = []
    for i in (1, 2):
        user = f'Bearer user-{i}'
        expected_requests.append((f'/hub/negotiate?tag=test&negotiateVersion={1 if redirect else 0}', user))
        if redirect:
            auth = f'Bearer service-{i}' if redirect == 'token' else user
            expected_requests.append(('/service/negotiate?empty=&x=1&x=2&negotiateVersion=1', auth))
            expected_requests.append((f'/service?empty=&x=1&x=2&id=private-{i}', auth))
        else:
            expected_requests.append((f'/hub?tag=test&negotiateVersion=0&id=legacy-{i}', user))
    assert requests == expected_requests


@pytest.mark.parametrize('status', [401, 403])
async def test_invalid_token_rejected_before_upgrade(status: int) -> None:
    requests = []

    async def reject(request: web.Request) -> web.Response:
        requests.append((request.path, request.headers.get('Authorization')))
        return web.Response(status=status)

    app = web.Application()
    app.router.add_route('*', '/{path:.*}', reject)
    async with TestServer(app) as server:
        client = SignalRClient(str(server.make_url('/hub')), access_token_factory=lambda: 'invalid')
        with pytest.raises(AuthorizationError):
            await asyncio.wait_for(client.run(), timeout=5)

    assert requests == [('/hub/negotiate', 'Bearer invalid')]


@pytest.mark.parametrize('leave,back', [('http', 'http'), ('service', 'ws'), ('ws', 'ws')])
async def test_redirect_chain_does_not_restore_credentials(leave: str, back: str) -> None:
    received: list[tuple[str, str | None, dict[str, str]]] = []

    async def origin(request: web.Request) -> web.StreamResponse:
        if request.path == '/hub/negotiate':
            if leave == 'http':
                response = web.Response(status=307, headers={'Location': str(service.make_url('/hub/negotiate'))})
            elif leave == 'service':
                response = web.json_response({'url': str(service.make_url('/hub')), 'accessToken': 'issued'})
            else:
                response = web.json_response({'connectionId': 'id'})
            response.set_cookie('session', 'secret')
            return response
        if request.path == '/hub':
            assert request.cookies['session'] == 'secret'
            raise web.HTTPTemporaryRedirect(str(service.make_url('/hub')))
        received.append((request.path, request.headers.get('Authorization'), dict(request.cookies)))
        if request.method == 'POST':
            response = web.json_response({'connectionId': 'id'})
            response.set_cookie('node', 'fresh')
            return response
        return await _close_after_handshake(request)

    async def other(request: web.Request) -> web.Response:
        assert 'Cookie' not in request.headers and 'X-Api-Key' not in request.headers
        expected = 'Bearer issued' if leave == 'service' else None
        assert request.headers.get('Authorization') == expected
        if request.method == 'POST' and back == 'ws':
            return web.json_response({'connectionId': 'id'})
        path = '/final/negotiate' if back == 'http' else '/final'
        raise web.HTTPTemporaryRedirect(str(server.make_url(path)))

    app, target = web.Application(), web.Application()
    app.router.add_route('*', '/{path:.*}', origin)
    target.router.add_route('*', '/{path:.*}', other)
    async with TestServer(app) as server, TestServer(target) as service:
        client = SignalRClient(
            str(server.make_url('/hub')), headers={'X-Api-Key': 'key', 'Authorization': 'Bearer user'}
        )
        client.on_open(AsyncMock(side_effect=Opened))
        with pytest.raises(Opened):
            await asyncio.wait_for(client.run(), timeout=5)

    if back == 'http':
        assert received == [('/final/negotiate', None, {}), ('/final', None, {'node': 'fresh'})]
    else:
        assert received == [('/final', None, {})]


@pytest.mark.parametrize('redirect', [True, False])
async def test_upgrade_cookie_renewal_and_deletion(redirect: bool) -> None:
    received: list[dict[str, str]] = []

    async def negotiate(request: web.Request) -> web.Response:
        response = web.json_response({'connectionId': 'id'})
        if not received:
            response.set_cookie('session', 'first', path='/hub')
        return response

    async def move(request: web.Request) -> web.Response:
        assert request.cookies['session'] == 'first'
        raise web.HTTPTemporaryRedirect(str(service.make_url('/hub')))

    async def upgrade(request: web.Request) -> web.WebSocketResponse:
        received.append(dict(request.cookies))
        ws = web.WebSocketResponse()
        if len(received) == 1:
            ws.set_cookie('session', 'renewed', path='/hub')
            ws.set_cookie('other', 'unused', path='/other')
        else:
            ws.del_cookie('session', path='/hub')
        return await _close_after_handshake(request, ws)

    app, target = web.Application(), web.Application()
    app.router.add_post('/hub/negotiate', negotiate)
    app.router.add_get('/hub', move if redirect else upgrade)
    target.router.add_get('/hub', upgrade)
    async with TestServer(app) as server, TestServer(target) as service:
        client = SignalRClient(str(server.make_url('/hub')), headers={'Cookie': 'session=old'}, retry_sleep=0)
        client.on_open(AsyncMock(side_effect=[None, None, Opened]))
        with pytest.raises(Opened):
            await asyncio.wait_for(client.run(), timeout=5)
    assert received == [{} if redirect else {'session': 'first'}, {'session': 'renewed'}, {}]


@pytest.mark.parametrize('host', ['localhost', '127.0.0.1'])
async def test_upgrade_redirect_filters_cookies_by_path(host: str) -> None:
    received = []

    async def negotiate(request: web.Request) -> web.Response:
        response = web.json_response({'connectionId': 'id'})
        response.set_cookie('original', 'private', path='/hub')
        response.set_cookie('destination', 'new', path='/other')
        response.del_cookie('scoped', path='/hub')
        response.set_cookie('tls_only', 'private', secure=True)
        return response

    async def upgrade(request: web.Request) -> web.WebSocketResponse:
        received.append((request.path, dict(request.cookies)))
        if request.path == '/hub':
            raise web.HTTPTemporaryRedirect('/other', headers={'Set-Cookie': 'node=updated; Path=/'})
        return await _close_after_handshake(request)

    app = web.Application()
    app.router.add_post('/hub/negotiate', negotiate)
    app.router.add_get('/hub', upgrade)
    app.router.add_get('/other', upgrade)
    async with TestServer(app, host=host) as server:
        client = SignalRClient(str(server.make_url('/hub')), headers={'Cookie': 'caller=static; scoped=original'})
        client.on_open(AsyncMock(side_effect=Opened))
        with pytest.raises(Opened):
            await asyncio.wait_for(client.run(), timeout=5)
    assert received == [
        ('/hub', {'caller': 'static', 'original': 'private'}),
        ('/other', {'caller': 'static', 'scoped': 'original', 'destination': 'new', 'node': 'updated'}),
    ]


@pytest.mark.parametrize('has_service_url', [True, False])
async def test_cross_origin_negotiation_requires_hub_url(has_service_url: bool) -> None:
    received = []

    async def login(request: web.Request) -> web.Response:
        assert 'Authorization' not in request.headers
        if has_service_url:
            return web.json_response({'url': 'service', 'accessToken': 'service-only'})
        return web.json_response({'connectionToken': 'private'})

    async def negotiate(request: web.Request) -> web.Response:
        received.append((request.url, request.headers.get('Authorization')))
        return web.json_response({'connectionToken': 'private'})

    target = web.Application()
    target.router.add_post('/auth/login', login)
    target.router.add_post('/auth/service/negotiate', negotiate)
    async with TestServer(target) as service:

        async def redirect(request: web.Request) -> web.Response:
            raise web.HTTPTemporaryRedirect(str(service.make_url('/auth/login')))

        app = web.Application()
        app.router.add_post('/hub/negotiate', redirect)
        app.router.add_post('/{path:.*}', negotiate)
        async with TestServer(app) as server:
            client = SignalRClient(str(server.make_url('/hub')), access_token_factory=lambda: 'caller')
            transport = client._transport
            if not has_service_url:
                with pytest.raises(ServerError, match='hub URL'):
                    await transport._negotiate(await transport._prepare_headers())
                return
            url = await transport._negotiate(await transport._prepare_headers())
        assert received == [(service.make_url('/auth/service/negotiate?negotiateVersion=1'), 'Bearer service-only')]
        assert url == str(service.make_url('/auth/service?id=private').with_scheme('ws'))


async def test_negotiation_timeout() -> None:
    release = asyncio.Event()

    async def stall(request: web.Request) -> web.Response:
        await release.wait()
        return web.Response()

    app = web.Application()
    app.router.add_post('/hub/negotiate', stall)
    async with TestServer(app) as server:
        client = SignalRClient(str(server.make_url('/hub')), connection_timeout=1, retry_count=1)
        try:
            with pytest.raises(NegotiationFailure):
                await asyncio.wait_for(client.run(), timeout=3)
        finally:
            release.set()


@pytest.mark.parametrize('status', [429, 500, 502, 503, 504, 200])
async def test_repeated_negotiation_failure_after_success(status: int, caplog: pytest.LogCaptureFixture) -> None:
    attempts = 0

    async def negotiate(request: web.Request) -> web.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            return web.json_response({'connectionId': 'id'})
        return web.Response(status=status, text='maintenance')

    app = web.Application()
    app.router.add_post('/hub/negotiate', negotiate)
    app.router.add_get('/hub', _close_after_handshake)
    async with TestServer(app) as server:
        client = SignalRClient(str(server.make_url('/hub?key=private-query')), retry_sleep=0, retry_count=2)
        with pytest.raises(NegotiationFailure):
            await asyncio.wait_for(client.run(), timeout=5)
    assert attempts == 4
    warnings = [
        r.getMessage() for r in caplog.records if r.name == 'pysignalr.transport' and r.levelno == logging.WARNING
    ]
    assert warnings and all('private-query' not in warning for warning in warnings)


async def test_caller_cookie_names_are_not_attributes() -> None:
    received = []

    async def handle(request: web.Request) -> web.StreamResponse:
        received.append(request.headers.get('Cookie'))
        if request.method == 'POST':
            return web.json_response({'connectionId': 'id'})
        return await _close_after_handshake(request)

    app = web.Application()
    app.router.add_route('*', '/{path:.*}', handle)
    cookie = 'version=2; session=abc==; path="/a;b"'
    async with TestServer(app) as server:
        client = SignalRClient(str(server.make_url('/hub')), headers={'Cookie': cookie})
        client.on_open(AsyncMock(side_effect=Opened))
        with pytest.raises(Opened):
            await asyncio.wait_for(client.run(), timeout=5)
    assert received == [cookie, cookie]


async def test_cookie_extensions_on_negotiation_and_upgrade() -> None:
    received = []

    async def negotiate(request: web.Request) -> web.Response:
        received.append(request.headers.get('Cookie'))
        response = web.json_response({'connectionId': 'id'})
        if len(received) == 1:
            response.headers.add('Set-Cookie', 'session=one; Priority=High; Path=/hub; HttpOnly')
        return response

    async def upgrade(request: web.Request) -> web.WebSocketResponse:
        received.append(request.headers.get('Cookie'))
        ws = web.WebSocketResponse()
        if len(received) == 2:
            ws.headers.add('Set-Cookie', 'session=two; Path=/hub; Priority=High')
        else:
            ws.headers.add('Set-Cookie', 'session=; Path=/hub; Priority=High; Max-Age=0')
        return await _close_after_handshake(request, ws)

    app = web.Application()
    app.router.add_post('/hub/negotiate', negotiate)
    app.router.add_get('/hub', upgrade)
    async with TestServer(app) as server:
        client = SignalRClient(str(server.make_url('/hub')), headers={'Cookie': 'session=old'}, retry_sleep=0)
        client.on_open(AsyncMock(side_effect=[None, None, Opened]))
        with pytest.raises(Opened):
            await asyncio.wait_for(client.run(), timeout=5)
    assert received == ['session=old', 'session=one', 'session=two', 'session=two', None, None]
