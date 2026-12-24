"""HTTP credentials shared by negotiation and the WebSocket upgrade."""

from __future__ import annotations

import re
from base64 import b64encode
from http.cookies import CookieError
from http.cookies import SimpleCookie
from typing import TYPE_CHECKING

from aiohttp import CookieJar
from yarl import URL

from pysignalr.utils import replace_scheme

if TYPE_CHECKING:
    from collections import defaultdict
    from collections.abc import Iterable

    from multidict import CIMultiDict


def origin(url: str) -> str:
    # String conversion normalizes explicit default ports in yarl.
    return str(URL(replace_scheme(url, ws=False)).origin())


def split_credentials(url: str) -> tuple[str, str | None]:
    """Move URL credentials to an Authorization value, so that redirects treat them like any other credentials."""
    parsed = URL(url)
    if parsed.user is None and parsed.password is None:
        return url, None
    credentials = b64encode(f'{parsed.user or ""}:{parsed.password or ""}'.encode()).decode()
    return str(parsed.with_user(None)), f'Basic {credentials}'


def _is_tls_upgrade(source: str, destination: str) -> bool:
    old, new = URL(source), URL(destination)
    return (
        old.raw_host == new.raw_host
        and (old.scheme, old.port) == ('http', 80)
        and (new.scheme, new.port) == ('https', 443)
    )


# Split on semicolons outside quoted values, retaining the original wire encoding.
_COOKIE_PART = re.compile(r'(?:[^";]|"(?:[^"\\]|\\.)*")+')
_COOKIE_SCOPE = {'path', 'domain', 'secure', 'expires', 'max-age'}


def _caller_cookies(header: str) -> dict[str, str]:
    # Cookie contains only name/value pairs. Even names like "version" are cookies.
    cookies = {}
    for part in _COOKIE_PART.findall(header):
        name, separator, value = part.partition('=')
        if separator and name.strip():
            cookies[name.strip()] = value.strip()
    return cookies


class OriginCookies:
    """One origin per jar, since HTTP cookies normally ignore ports."""

    def __init__(self) -> None:
        # Origin isolation also applies to IP addresses.
        self.values = CookieJar(unsafe=True)
        self.overrides = CookieJar(unsafe=True)
        self.previous: dict[str, str] = {}

    def refresh(self, caller: dict[str, str]) -> None:
        changed = {name for name, _ in self.previous.items() ^ caller.items()}
        if changed:
            self.values.clear(lambda cookie: cookie.key in changed)
            self.overrides.clear(lambda cookie: cookie.key in changed)
        self.previous = caller.copy()

    def update(self, url: URL, fields: Iterable[str], caller: dict[str, str]) -> None:
        # Handle fields separately so that distinct paths can have the same cookie name.
        for field in fields:
            parts = _COOKIE_PART.findall(field)
            if not parts:
                continue
            # SimpleCookie treats extension attributes such as Priority as extra cookies.
            attributes = [part for part in parts[1:] if part.partition('=')[0].strip().lower() in _COOKIE_SCOPE]
            try:
                cookie = SimpleCookie(';'.join([parts[0], *attributes]))
            except CookieError:
                continue
            if len(cookie) != 1:
                continue
            self.values.update_cookies(cookie, url)
            # An expired server cookie mustn't bring a stale caller credential back.
            name, value = next(iter(cookie.items()))
            if name in caller:
                value = value.copy()
                value.set(name, '', '')
                value['expires'] = value['max-age'] = ''
                self.overrides.update_cookies({name: value}, url)


class RequestHeaders:
    """Credential scope for one negotiation and all of its WebSocket redirects."""

    def __init__(self, hub: str, headers: CIMultiDict[str], jars: defaultdict[str, OriginCookies]) -> None:
        self.headers = headers
        self.jars = jars
        self.caller = _caller_cookies(headers.pop('Cookie', ''))
        self.jars[origin(hub)].refresh(self.caller)
        self.left: set[str] = set()
        self.returned: OriginCookies | None = None

    def redirect(self, source: str, target: str, authorization: str | None, token: str | None = None) -> None:
        previous, destination = origin(source), origin(target)
        if previous != destination:
            if _is_tls_upgrade(previous, destination):
                self.jars[destination].refresh(self.caller)
            else:
                self.headers.clear()
                self.caller.clear()
            self.left.add(previous)
            # Only cookies received after returning to an origin may be sent there on this attempt.
            self.returned = OriginCookies() if destination in self.left else None
        if token:
            self.headers['Authorization'] = f'Bearer {token}'
        elif authorization:
            self.headers.setdefault('Authorization', authorization)

    def store(self, url: URL, fields: list[str]) -> None:
        if not fields:
            return
        key = str(url.origin())
        self.jars[key].update(url, fields, self.caller)
        if self.returned:
            self.returned.update(url, fields, self.caller)

    def for_url(self, url: str) -> CIMultiDict[str]:
        destination = URL(replace_scheme(url, ws=False))
        jar = self.returned or self.jars.get(str(destination.origin()))
        headers = self.headers.copy()
        cookies = dict(self.caller)
        if jar:
            for name in jar.overrides.filter_cookies(destination):
                cookies.pop(name, None)
            cookies.update((name, c.coded_value) for name, c in jar.values.filter_cookies(destination).items())
        if cookies:
            headers['Cookie'] = '; '.join(f'{name}={value}' for name, value in cookies.items())
        return headers
