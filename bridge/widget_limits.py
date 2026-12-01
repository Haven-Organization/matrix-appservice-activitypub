"""Keeps the widget from using too much of the host's bandwidth.

The same file in all three bridges. Browsing happens on the server: every
feed page, search and thread a widget shows is fetched by the bridge. So
each user may ask for only so many a minute (``limit``), and what everyone
sees the same is fetched once for all of them (``SharedCache``).
"""

from __future__ import annotations

import asyncio
import copy
import time
from collections.abc import Awaitable, Callable, Hashable
from typing import Any

from fastapi import HTTPException, Request

# Asking for these makes the bridge fetch something from elsewhere.
_BROWSING = "/widget/api/browse/"
_LIMITED = (
    "/widget/api/import", "/widget/api/import_follows", "/widget/api/import_follows_from",
    "/widget/api/follow", "/widget/api/backfill",
)
# Signing in to an instance, where every try may be a guess at a password.
_SIGN_IN = ("/widget/api/browse/login/start", "/widget/api/browse/login/password", "/widget/api/direct_login/start")
_SIGN_INS = 10
_SIGN_IN_SECONDS = 600.0


class RateLimiter:
    """Lets each key spend ``amount`` per ``seconds``, saved up to that much
    at once."""

    def __init__(self) -> None:
        self._left: dict[Hashable, tuple[float, float]] = {}  # key -> (left, as of)

    def spend(self, key: Hashable, cost: float, amount: float, seconds: float) -> bool:
        now = time.monotonic()
        left, at = self._left.get(key, (amount, now))
        left = min(amount, left + (now - at) * amount / seconds)
        if left < cost:
            self._left[key] = (left, now)
            return False
        self._left[key] = (left - cost, now)
        if len(self._left) > 10_000:
            # Anyone not seen for a while has their full amount again.
            self._left = {k: v for k, v in self._left.items() if now - v[1] < _SIGN_IN_SECONDS}
        return True


def _limiter(request: Request) -> RateLimiter:
    state = request.app.state
    if not hasattr(state, "widget_limiter"):
        state.widget_limiter = RateLimiter()
    return state.widget_limiter


def charge(request: Request, user: str, cost: float = 1) -> None:
    """Count ``cost`` requests against the user's minute; a 429 if they
    have none left. ``bridge.widget_requests_per_minute`` at 0 means no
    limit."""
    amount = request.app.state.config.bridge.widget_requests_per_minute
    # A single request never costs more than a whole minute's worth.
    if amount and not _limiter(request).spend(("browse", user), min(cost, amount), amount, 60.0):
        raise HTTPException(429, "You're browsing faster than this server allows. Try again in a minute.")


def limit(request: Request, user: str) -> None:
    """Called with the user of every widget request."""
    path = request.url.path
    if path in _SIGN_IN and not _limiter(request).spend(("sign-in", user), 1, _SIGN_INS, _SIGN_IN_SECONDS):
        raise HTTPException(429, "Too many sign-in attempts. Try again in a few minutes.")
    if path.startswith(_BROWSING) or path in _LIMITED:
        charge(request, user)


class SharedCache:
    """Answers kept for ``seconds``, and fetched once however many ask at
    the same time. Everyone gets a copy of their own."""

    def __init__(self, seconds: float, entries: int = 200) -> None:
        self._seconds = seconds
        self._entries = entries
        self._kept: dict[Hashable, tuple[float, Any]] = {}
        self._fetching: dict[Hashable, asyncio.Task[Any]] = {}

    async def get(
        self, key: Hashable, fetch: Callable[[], Awaitable[Any]], worth_keeping: Callable[[Any], bool] = bool
    ) -> Any:
        kept = self._kept.get(key)
        if kept is not None and time.monotonic() - kept[0] < self._seconds:
            return copy.deepcopy(kept[1])
        task = self._fetching.get(key)
        if task is None:
            task = self._fetching[key] = asyncio.ensure_future(self._fetch(key, fetch, worth_keeping))
        # Shielded: one viewer going away doesn't take it from the others.
        return copy.deepcopy(await asyncio.shield(task))

    async def _fetch(
        self, key: Hashable, fetch: Callable[[], Awaitable[Any]], worth_keeping: Callable[[Any], bool]
    ) -> Any:
        try:
            answer = await fetch()
            if worth_keeping(answer):
                self._kept.pop(key, None)
                self._kept[key] = (time.monotonic(), answer)
                while len(self._kept) > self._entries:
                    del self._kept[next(iter(self._kept))]
            return answer
        finally:
            self._fetching.pop(key, None)


def shared_cache(request: Request, name: str, seconds: float) -> SharedCache:
    """This app's cache called ``name``."""
    state = request.app.state
    if not hasattr(state, "widget_caches"):
        state.widget_caches = {}
    return state.widget_caches.setdefault(name, SharedCache(seconds))
