"""Keeps the bridge's outbound HTTP off its own network.

Most URLs the bridge fetches were picked by someone else: actors, inboxes,
media, the instances browsed in the widget. Without care, any of them could
point at the homeserver's admin API, a database or a router. So the client
used for all of them checks where it connects:

- only public addresses a hostname resolves to are used, and it is refused
  if it has none (some real instances publish a stray private one too),
- the connection goes to an address that was checked, so DNS can't answer
  differently the second time (TLS still verifies the hostname),
- redirects make connections of their own, so each hop is checked.

A refused connection fails like an unreachable host. This bridge's own
domain is exempt, since it may well resolve to a private address inside its
own network. ``federation.allow_private_addresses`` turns the check off.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from collections.abc import AsyncIterator, Iterable
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx

logger = logging.getLogger(__name__)

# How long to wait for one address before also trying the next one.
_ATTEMPT_DELAY = 0.25
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def is_public(address: str) -> bool:
    """Whether ``address`` is on the public internet. An IPv6 address that
    carries an IPv4 one is judged by that."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        else:
            ip = ip.ipv4_mapped or ip.sixtofour or ip
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


async def _resolve(host: str, port: int) -> list[str]:
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise httpcore.ConnectError(f"Could not resolve {host}") from exc
    return list(dict.fromkeys(info[4][0] for info in infos))


def _interleaved(addresses: list[str]) -> list[str]:
    """The resolver's order, but alternating families after the first, so
    one broken family doesn't hold up the other."""
    first = [a for a in addresses if (":" in a) == (":" in addresses[0])]
    other = [a for a in addresses if (":" in a) != (":" in addresses[0])]
    out: list[str] = []
    while first or other:
        out += first[:1] + other[:1]
        first, other = first[1:], other[1:]
    return out


class PublicOnlyBackend(httpcore.AsyncNetworkBackend):
    """Opens connections to public addresses, and to ``exempt`` (lowercase
    host, port) pairs, only."""

    def __init__(self, exempt: Iterable[tuple[str, int]] = (), inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._exempt = frozenset(exempt)
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        try:
            async with asyncio.timeout(timeout):
                addresses = await _resolve(host, port)
                if not addresses:
                    raise httpcore.ConnectError(f"Could not resolve {host}")
                if (host.rstrip(".").lower(), port) not in self._exempt:
                    addresses = [a for a in addresses if is_public(a)]
                if not addresses:
                    logger.warning("Refused to connect to %s:%d, which has no public address", host, port)
                    raise httpcore.ConnectError(f"{host} has no public address")
                return await self._connect_first(
                    _interleaved(addresses), port, timeout=timeout, local_address=local_address, socket_options=socket_options
                )
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout(f"Timed out connecting to {host}") from exc

    async def _connect_first(self, addresses: list[str], port: int, **kwargs: Any) -> httpcore.AsyncNetworkStream:
        """The first of ``addresses`` to answer, each tried shortly after
        the one before it, or straight away once every earlier one failed."""
        waiting = list(addresses)
        running: set[asyncio.Task[httpcore.AsyncNetworkStream]] = set()
        winner: httpcore.AsyncNetworkStream | None = None
        error: Exception | None = None
        try:
            while waiting or running:
                if waiting:
                    running.add(asyncio.create_task(self._inner.connect_tcp(waiting.pop(0), port, **kwargs)))
                done, running = await asyncio.wait(
                    running, timeout=_ATTEMPT_DELAY if waiting else None, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    if (failure := task.exception()) is not None:
                        error = failure if isinstance(failure, Exception) else error
                    elif winner is None:
                        winner = task.result()
                    else:
                        await task.result().aclose()
                if winner is not None:
                    return winner
            raise error or httpcore.ConnectError("Could not connect")
        finally:
            for task in running:
                task.add_done_callback(_close_unused)
                task.cancel()

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Iterable[Any] | None = None
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("Unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def _close_unused(task: asyncio.Task[httpcore.AsyncNetworkStream]) -> None:
    if not task.cancelled() and task.exception() is None:
        asyncio.ensure_future(task.result().aclose())


def own_hosts(config: Any) -> set[tuple[str, int]]:
    """The addresses this bridge is itself reached at."""
    hosts = {(config.bridge.domain.lower(), 443)}
    for base in (config.bridge.public_base_url, *(d.public_base_url for d in config.bridge.additional_domains)):
        parts = urlsplit(base)
        if parts.hostname:
            hosts.add((parts.hostname.lower(), parts.port or (80 if parts.scheme == "http" else 443)))
    hosts.update((d.domain, 443) for d in config.bridge.additional_domains)
    return hosts


_MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
_DOCUMENT_TYPES = ("text/", "application/json", "application/ld+json", "application/activity+json", "application/jrd+json",
                   "application/xml", "application/xhtml+xml")


class OutboundClient(httpx.AsyncClient):
    """Stops reading a response that is too big: a document (JSON, a web
    page) past 10 MB, or anything else past ``max_media_bytes``. It then
    fails like a connection lost halfway."""

    def __init__(self, *, max_media_bytes: int, **kwargs: Any) -> None:
        super().__init__(event_hooks={"response": [self._cap_size]}, **kwargs)
        self.max_media_bytes = max_media_bytes

    async def _cap_size(self, response: httpx.Response) -> None:
        kind = response.headers.get("content-type", "").strip().lower()
        most = _MAX_DOCUMENT_BYTES if kind.startswith(_DOCUMENT_TYPES) else self.max_media_bytes

        def too_big() -> httpx.ReadError:
            return httpx.ReadError(f"Response larger than {most} bytes", request=response.request)

        declared = response.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > most and response.request.method != "HEAD":
            raise too_big()
        read = response.aiter_bytes

        async def capped(chunk_size: int | None = None) -> AsyncIterator[bytes]:
            # Counted once decompressed, so a small response can't unpack
            # into a huge one.
            size = 0
            async for chunk in read(chunk_size):
                size += len(chunk)
                if size > most:
                    raise too_big()
                yield chunk

        response.aiter_bytes = capped  # what reading the whole body uses


def outbound_client(config: Any) -> OutboundClient:
    """The client for every URL that isn't the homeserver's.

    A proxy from the environment (``HTTPS_PROXY`` and so on) is still used,
    and then it is the proxy that has to keep requests off the network."""
    # Several real-world implementations (Pleroma/Akkoma notably) 302 a
    # post's human-facing permalink (e.g. /notice/<id>) to its actual AP
    # object URL (e.g. /objects/<uuid>) rather than content-negotiating
    # in place the way Mastodon does. Without follow_redirects, that
    # response body is a tiny HTML redirect stub, not the post, which
    # every JSON-parsing caller (fetch_actor and everything built on it:
    # actor/Note fetches, webfinger, media, delivery) would otherwise
    # choke on.
    client = OutboundClient(
        timeout=config.federation.request_timeout, follow_redirects=True,
        max_media_bytes=config.federation.max_media_mb * 1024 * 1024,
    )
    if not config.federation.allow_private_addresses:
        # httpx has no public way to set this, and giving it a transport
        # of our own would make it ignore the environment's proxies.
        pool = client._transport._pool
        if not hasattr(pool, "_network_backend"):
            raise RuntimeError("This version of httpx can't be kept off private addresses")
        pool._network_backend = PublicOnlyBackend(own_hosts(config))
    return client
