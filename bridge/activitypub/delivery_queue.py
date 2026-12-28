"""Activities a server couldn't take, kept in ``pending_deliveries`` and
tried again: after an internet outage on this side, or one on theirs.

- What to retry is kept per server. One that is out of reach is tried with
  its oldest activity only, and everything else for it waits behind that,
  so an edit or deletion never arrives before the post it is about.
- A server that is up but fails on one activity only holds back later ones
  about the same thing.
- When a delivery works again after this side seemed offline, every
  waiting server is tried straight away.
- Deleting a post also drops it from the queue, so it isn't sent out after
  it was deleted. The deletion is still sent: a server that timed out may
  have taken the post all the same.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from bridge.activitypub.delivery import DeliveryError, UnresolvedInbox, host_of, post_activity
from bridge.activitypub.remote_actor import resolve_actor_inbox
from bridge.repository import PendingDelivery

logger = logging.getLogger(__name__)

# Wait after a server's 1st, 2nd... failed round, then the last one repeated.
RETRY_DELAYS = (60, 300, 900, 3600, 3 * 3600, 6 * 3600)
# The longest wait while it seems to be this side that is offline.
OFFLINE_DELAY = 300
# How long an activity is kept.
KEEP_SECONDS = 3 * 24 * 3600
# Tries for an activity that a server which is up keeps failing on.
MAX_ATTEMPTS = 5
# A server out of reach isn't tried more often than this for new activities.
_MIN_INTERVAL = 60
_SERVERS_AT_ONCE = 8
_PAGE = 100


@dataclass
class _Server:
    next_at: float
    failures: int = 0
    down: bool = False
    last_try: float = 0.0
    running: bool = False
    # Something was added since the current round last looked.
    added: bool = False


def subjects(activity: Any) -> set[str]:
    """Every ID ``activity`` is about: its own and those of what it wraps."""
    if isinstance(activity, str):
        return {activity}
    if not isinstance(activity, dict):
        return set()
    found = subjects(activity.get("object"))
    if isinstance(activity.get("id"), str):
        found.add(activity["id"])
    return found


def _id_of(value: Any) -> Any:
    return value.get("id") if isinstance(value, dict) else value


def _undone_by(queued: dict, activity: dict) -> bool:
    """Whether ``activity`` (a Delete or Undo) makes sending ``queued``
    pointless."""
    target = _id_of(activity.get("object"))
    if not isinstance(target, str):
        return False
    kind = activity.get("type")
    if kind == "Undo":
        return queued.get("id") == target
    if kind != "Delete":
        return False
    if queued.get("type") == "Announce":
        inner = queued.get("object")
        if not isinstance(inner, dict):
            return inner == target
        queued = inner
    return queued.get("type") in ("Create", "Update") and _id_of(queued.get("object")) == target


class DeliveryQueue:
    def __init__(self, app: Any) -> None:
        self._app = app
        self._servers: dict[str, _Server] = {}
        self._wake = asyncio.Event()
        self._slots = asyncio.Semaphore(_SERVERS_AT_ONCE)
        self._rounds: set[asyncio.Task[None]] = set()
        # Servers that took something since the start, and those found out
        # of reach since the last delivery that worked.
        self._worked: set[str] = set()
        self._unreachable: set[str] = set()

    @property
    def _repository(self) -> Any:
        return self._app.state.repository

    async def load(self) -> None:
        """Pick up what was waiting before a restart, due at once."""
        for host in await self._repository.pending_delivery_hosts():
            self._servers[host] = _Server(next_at=time.time(), down=True)

    async def _rows(self, host: str) -> AsyncIterator[PendingDelivery]:
        after = 0
        while rows := await self._repository.list_pending_deliveries(host, after, _PAGE):
            for row in rows:
                yield row
            after = rows[-1].id

    async def must_wait(self, host: str, activity: dict) -> bool:
        """Whether ``activity`` has to queue behind what is already waiting."""
        server = self._servers.get(host)
        if server is None:
            return False
        if server.down:
            return True
        about = subjects(activity)
        async for row in self._rows(host):
            if about & subjects(json.loads(row.activity)):
                return True
        return False

    async def forget_unfollow(self, host: str, follow: dict) -> None:
        """Following again: an unfollow still waiting must not arrive later."""
        if host not in self._servers:
            return
        async for row in self._rows(host):
            undone = json.loads(row.activity)
            inner = undone.get("object")
            if (
                undone.get("type") == "Undo" and isinstance(inner, dict) and inner.get("type") == "Follow"
                and undone.get("actor") == follow.get("actor") and _id_of(inner.get("object")) == follow.get("object")
            ):
                await self._repository.delete_pending_delivery(row.id)

    async def add(
        self, target: str, *, activity: dict, key_id: str, private_key_pem: str, failed_down: bool | None = None
    ) -> None:
        """Keep ``activity`` for ``target`` (an inbox, or an
        ``UnresolvedInbox``). ``failed_down``: it was just tried, and
        whether the whole server was out of reach."""
        host = host_of(target)
        now = time.time()
        if host in self._servers and activity.get("type") in ("Delete", "Undo"):
            async for row in self._rows(host):
                if row.target == target and _undone_by(json.loads(row.activity), activity):
                    await self._repository.delete_pending_delivery(row.id)
        await self._repository.add_pending_delivery(PendingDelivery(
            id=0, host=host, target=str(target), unresolved=isinstance(target, UnresolvedInbox),
            activity=json.dumps(activity), key_id=key_id, private_key_pem=private_key_pem,
            created_at=now, attempts=0 if failed_down is None else 1,
        ))
        server = self._servers.get(host)
        if server is None:
            server = self._servers[host] = _Server(next_at=now + RETRY_DELAYS[0], failures=1, last_try=now)
        elif failed_down is None and server.down and now - server.last_try >= _MIN_INTERVAL:
            server.next_at = now  # something new to send: see if it's back
        server.added = True
        if failed_down:
            server.down = True
            self._unreachable.add(host)
        self._wake.set()

    def _offline(self) -> bool:
        """Whether this side seems to have no network: servers that worked
        before (any, if none has yet) are out of reach, and nothing has
        been delivered since."""
        return bool(self._unreachable & self._worked if self._worked else self._unreachable)

    def succeeded(self, host: str) -> None:
        if self._offline():
            now = time.time()
            for server in self._servers.values():
                if now - server.last_try >= _MIN_INTERVAL:
                    server.next_at = min(server.next_at, now)
            self._wake.set()
        self._unreachable.clear()
        self._worked.add(host)

    async def run(self) -> None:
        try:
            while True:
                self._wake.clear()
                now = time.time()
                for host, server in self._servers.items():
                    if not server.running and server.next_at <= now:
                        server.running = True
                        task = asyncio.create_task(self._round(host, server))
                        self._rounds.add(task)
                        task.add_done_callback(self._rounds.discard)
                waits = [s.next_at - now for s in self._servers.values() if not s.running]
                try:
                    await asyncio.wait_for(self._wake.wait(), max(0.05, min(waits)) if waits else None)
                except TimeoutError:
                    pass
        finally:
            for task in list(self._rounds):
                task.cancel()
            await asyncio.gather(*self._rounds, return_exceptions=True)

    async def _round(self, host: str, server: _Server) -> None:
        try:
            async with self._slots:
                server.last_try = time.time()
                await self._send_waiting(host, server)
            server.added = False
            left = await self._repository.list_pending_deliveries(host, 0, 1)
            if not left and not server.added:
                self._servers.pop(host, None)
                return
        except Exception:
            logger.exception("Retrying deliveries to %s failed", host)
        finally:
            server.running = False
            self._wake.set()
        server.failures += 1
        delay = RETRY_DELAYS[min(server.failures, len(RETRY_DELAYS)) - 1]
        if server.down and self._offline():
            delay = min(delay, OFFLINE_DELAY)
        server.next_at = time.time() + delay

    async def _send_waiting(self, host: str, server: _Server) -> None:
        held: set[str] = set()
        async for row in self._rows(host):
            if row.created_at < time.time() - KEEP_SECONDS:
                logger.warning("Giving up on delivering to %s", row.target)
                await self._repository.delete_pending_delivery(row.id)
                continue
            activity = json.loads(row.activity)
            about = subjects(activity)
            if about & held:
                held |= about
                continue
            try:
                await self._send(row, activity)
            except DeliveryError as exc:
                if exc.down:
                    server.down = True
                    self._unreachable.add(host)
                    return
                server.down = False
                if exc.temporary and row.attempts + 1 < MAX_ATTEMPTS:
                    await self._repository.set_pending_delivery_attempts(row.id, row.attempts + 1)
                    held |= about
                    continue
                logger.warning("Giving up: %s", exc)
            else:
                server.down = False
                server.failures = 0
                self.succeeded(host)
            await self._repository.delete_pending_delivery(row.id)

    async def _send(self, row: PendingDelivery, activity: dict) -> None:
        inbox: str | None = row.target
        if row.unresolved:
            inbox = await resolve_actor_inbox(SimpleNamespace(app=self._app), row.target)  # type: ignore[arg-type]
            if inbox is None:
                raise DeliveryError(f"No inbox known for {row.target}")
        await post_activity(
            self._app.state.http_client, inbox_url=inbox, activity=activity,
            key_id=row.key_id, private_key_pem=row.private_key_pem,
        )
