"""Users of other homeservers in the widget (``bridge.widget_other_homeservers``).

The same file in all three bridges. Their own homeserver says who they are,
so they can be told apart, and no more than that: one without a grant here
(an outsider) loads everything from its source, and this server does next
to nothing for them (``check``).
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
import time
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import httpx
from fastapi import HTTPException, Request

from bridge.widget_limits import RateLimiter

# All an outsider's session is good for. Nothing is added to this without a
# look at what it costs or tells.
_OPEN = frozenset((
    "/widget/api/context", "/widget/api/ping", "/widget/api/direct_login/start", "/widget/api/direct_login/code",
    "/widget/api/my_avatar", "/widget/api/prefs",
))
# Per minute, for all outsiders and for those of one homeserver: making up
# users costs a homeserver nothing.
_REQUESTS, _REQUESTS_PER_SERVER = 1200, 240
_SIGN_INS, _SIGN_INS_PER_SERVER = 60, 20
_INSTANCE_SIGN_INS, _INSTANCE_SIGN_INS_PER_SERVER = 30, 10
# Each is a download from their homeserver, through this one's.
_AVATARS, _AVATARS_PER_SERVER = 120, 30
# The list each keeps here (``bridge.widget_prefs``), read and written.
_PREFS, _PREFS_PER_SERVER = 240, 30
_AT_ONCE = 8
MAX_SESSIONS = 5000

_TIMEOUT = 10.0
_MAX_BYTES = 64 * 1024
_KEEP, _KEEP_FAILURE = 3600.0, 300.0
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_SERVER = re.compile(rf"((?:{_LABEL}\.)+(?=[a-z0-9-]*[a-z]){_LABEL})(?::([0-9]{{1,5}}))?")


class _State:
    def __init__(self) -> None:
        self.limiter = RateLimiter()
        self.at_once = asyncio.Semaphore(_AT_ONCE)
        self.found: dict[str, tuple[float, tuple[str, int, str]]] = {}


def _state(request: Request) -> _State:
    state = request.app.state
    if not hasattr(state, "widget_outsiders"):
        state.widget_outsiders = _State()
    return state.widget_outsiders


def _spend(request: Request, what: str, server: str, amount: int, per_server: int) -> None:
    limiter = _state(request).limiter
    # Its own share first, so one homeserver can't use up everyone's.
    if not limiter.spend((what, server), 1, per_server, 60.0) or not limiter.spend((what,), 1, amount, 60.0):
        raise HTTPException(429, "Too many requests from other homeservers right now. Try again in a minute.")


def check(request: Request, user: str) -> None:
    """Called with every request of an outsider's session. More than once
    for the same one counts once."""
    if getattr(request.state, "outsider_checked", False):
        return
    if not request.app.state.config.bridge.widget_other_homeservers:
        raise HTTPException(403, "This widget is no longer open to users of other homeservers.")
    path, server = request.url.path, user.split(":", 1)[-1]
    if path not in _OPEN:
        raise HTTPException(403, "This isn't available to users of other homeservers.")
    _spend(request, "request", server, _REQUESTS, _REQUESTS_PER_SERVER)
    if path == "/widget/api/direct_login/start":
        _spend(request, "instance sign-in", server, _INSTANCE_SIGN_INS, _INSTANCE_SIGN_INS_PER_SERVER)
    if path == "/widget/api/my_avatar":
        _spend(request, "avatar", server, _AVATARS, _AVATARS_PER_SERVER)
    if path == "/widget/api/prefs":
        _spend(request, "prefs", server, _PREFS, _PREFS_PER_SERVER)
    request.state.outsider_checked = True


# -- who they are --------------------------------------------------------------


def _is_public(address: str) -> bool:
    try:
        ip: Any = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        else:
            ip = ip.ipv4_mapped or ip.sixtofour or ip
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


async def _addresses(host: str, port: int) -> list[str]:
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    return [a for a in dict.fromkeys(str(info[4][0]) for info in infos) if _is_public(a)][:2]


def _split(name: str) -> tuple[str, int | None] | None:
    """A server name's hostname and port. Bare IP addresses aren't taken."""
    match = _SERVER.fullmatch(name) if len(name) <= 230 else None
    if match is None:
        return None
    port = int(match[2]) if match[2] else None
    return None if port is not None and not 0 < port < 65536 else (match[1], port)


async def _get(host: str, port: int, target: str, host_header: str) -> tuple[int, str, bytes] | None:
    """GET over TLS from a public address of ``host``, connecting to the
    very address that was checked. Returns status, Location and body."""
    for address in await _addresses(host, port):
        netloc = f"[{address}]" if ":" in address else address
        # A client of its own: the address alone says nothing of whose
        # certificate an open connection was checked for.
        async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False, trust_env=False) as client:
            try:
                async with client.stream(
                    "GET", f"https://{netloc}:{port}{target}",
                    headers={"Host": host_header, "Accept": "application/json", "Accept-Encoding": "identity"},
                    extensions={"sni_hostname": host},
                ) as response:
                    body = b""
                    async for chunk in response.aiter_raw():
                        body += chunk
                        if len(body) > _MAX_BYTES:
                            return None
                    return response.status_code, response.headers.get("location", ""), body
            except (httpx.HTTPError, httpx.InvalidURL):
                continue
    return None


def _json(answer: tuple[int, str, bytes] | None) -> dict[str, Any]:
    try:
        value = json.loads(answer[2]) if answer is not None and answer[0] == 200 else None
    except ValueError:
        value = None
    return value if isinstance(value, dict) else {}


async def _delegated(host: str) -> str | None:
    """What ``.well-known/matrix/server`` says, if it says anything."""
    url = f"https://{host}/.well-known/matrix/server"
    for _ in range(4):
        parts = urlsplit(url)
        try:
            port = parts.port or 443
        except ValueError:
            return None
        if parts.scheme != "https" or _split(parts.hostname or "") is None or parts.username is not None:
            return None
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        hostname = str(parts.hostname)
        answer = await _get(hostname, port, target, hostname if port == 443 else f"{hostname}:{port}")
        if answer is None:
            return None
        if answer[0] in (301, 302, 303, 307, 308) and answer[1]:
            url = urljoin(url, answer[1])
            continue
        server = _json(answer).get("m.server")
        return server.lower() if isinstance(server, str) else None
    return None


async def _find(server: str) -> tuple[str, int, str]:
    """Where a homeserver's federation API is, and its Host header, by the
    spec's server discovery, less SRV records (which need a DNS library)."""
    host, port = _split(server) or (server, 8448)
    if port is not None:
        return host, port, server
    if (delegated := await _delegated(host)) is not None and (split := _split(delegated)) is not None:
        return split[0], split[1] or 8448, delegated
    return host, 8448, host


async def _ask(state: _State, server: str, token: str) -> str | None:
    now = time.monotonic()
    kept = state.found.get(server)
    if kept is not None and kept[0] > now:
        place = kept[1]
    else:
        place = await _find(server)
        state.found.pop(server, None)
        state.found[server] = (now + (_KEEP if place[:2] != (server, 8448) else _KEEP_FAILURE), place)
        while len(state.found) > 1000:
            del state.found[next(iter(state.found))]
    host, port, host_header = place
    target = "/_matrix/federation/v1/openid/userinfo?access_token=" + quote(token, safe="")
    sub = _json(await _get(host, port, target, host_header)).get("sub")
    return sub if isinstance(sub, str) else None


async def verify(request: Request, server: Any, token: Any) -> str:
    """The user of another homeserver that ``token`` is for, as their
    homeserver says. It may only speak for its own users."""
    if not isinstance(server, str) or _split(server) is None or not isinstance(token, str) or not 0 < len(token) <= 1000:
        raise HTTPException(403, "Could not verify who you are with your homeserver.")
    _spend(request, "sign-in", server, _SIGN_INS, _SIGN_INS_PER_SERVER)
    state = _state(request)
    if state.at_once.locked():
        raise HTTPException(429, "Too many requests from other homeservers right now. Try again in a minute.")
    async with state.at_once:
        try:
            async with asyncio.timeout(2 * _TIMEOUT):
                user = await _ask(state, server, token)
        except TimeoutError:
            user = None
    if user is None:
        raise HTTPException(403, f"Could not verify who you are with {server}.")
    localpart, _, domain = user.removeprefix("@").partition(":")
    if not user.startswith("@") or domain != server or not localpart or len(user) > 255 or not user.isprintable():
        raise HTTPException(403, f"Could not verify who you are with {server}.")
    return user
