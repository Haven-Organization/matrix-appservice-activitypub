"""Outbound ActivityPub delivery: sign and POST an activity to a remote inbox."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx

from bridge.activitypub.signatures import sign_request

if TYPE_CHECKING:
    from bridge.activitypub.delivery_queue import DeliveryQueue

logger = logging.getLogger(__name__)

# The server itself is unavailable, whatever it is sent.
_DOWN_STATUSES = frozenset({429, 502, 503, 504})
# May pass on its own. 401 is what a server answers when it couldn't fetch
# the sender's key, as right after an outage on this side.
_RETRY_STATUSES = frozenset({401, 408, 425})

# Keeps what couldn't be delivered and tries again. Set while the bridge
# runs (bridge.server); without one, a failed delivery is only reported.
queue: DeliveryQueue | None = None


class DeliveryError(Exception):
    """Raised when delivering a signed activity to a remote inbox fails.
    ``temporary``: worth trying again later. ``down``: the whole server is
    out of reach, not just refusing this activity."""

    def __init__(self, message: str, *, temporary: bool = False, down: bool = False) -> None:
        super().__init__(message)
        self.temporary = temporary or down
        self.down = down


class UnresolvedInbox(str):
    """In place of an inbox URL: the ID of an actor whose inbox couldn't be
    looked up because its server is out of reach just now."""


def host_of(url: str) -> str:
    return urlsplit(url).netloc.lower()


async def post_activity(
    http_client: httpx.AsyncClient, *, inbox_url: str, activity: dict, key_id: str, private_key_pem: str
) -> None:
    """One attempt. Raises ``DeliveryError`` unless the server took it."""
    if isinstance(inbox_url, UnresolvedInbox):
        raise DeliveryError(f"Could not look up the inbox of {inbox_url}", down=True)
    body = json.dumps(activity).encode("utf-8")
    headers = sign_request(
        method="POST", url=inbox_url, body=body, key_id=key_id, private_key_pem=private_key_pem
    )
    headers["Content-Type"] = "application/activity+json"

    try:
        response = await http_client.post(inbox_url, content=body, headers=headers)
    except httpx.HTTPError as exc:
        raise DeliveryError(
            f"Delivery to {inbox_url} failed: {exc}", down=isinstance(exc, httpx.TransportError)
        ) from exc

    status = response.status_code
    if status >= 300:
        raise DeliveryError(
            f"Delivery to {inbox_url} failed: HTTP {status} {response.text[:200]}",
            temporary=status >= 500 or status in _RETRY_STATUSES, down=status in _DOWN_STATUSES,
        )


async def deliver_activity(
    http_client: httpx.AsyncClient,
    *,
    inbox_url: str,
    activity: dict,
    key_id: str,
    private_key_pem: str,
    retry: bool = True,
) -> bool:
    """Sign ``activity`` as ``key_id`` and POST it to ``inbox_url``.

    Returns True once delivered, or False if the server can't take it now
    and it was kept to try again later (see ``DeliveryQueue``). Raises
    ``DeliveryError`` if it was refused. ``retry=False`` is for what someone
    is waiting on: it raises on any failure and keeps nothing.
    """
    parcel = {"activity": activity, "key_id": key_id, "private_key_pem": private_key_pem}
    if queue is None:
        await post_activity(http_client, inbox_url=inbox_url, **parcel)
        return True
    if activity.get("type") == "Follow":
        await queue.forget_unfollow(host_of(inbox_url), activity)
    if retry and await queue.must_wait(host_of(inbox_url), activity):
        await queue.add(inbox_url, **parcel)
        return False
    try:
        await post_activity(http_client, inbox_url=inbox_url, **parcel)
    except DeliveryError as exc:
        if not retry or not exc.temporary:
            raise
        logger.info("Trying again later: %s", exc)
        await queue.add(inbox_url, **parcel, failed_down=exc.down)
        return False
    queue.succeeded(host_of(inbox_url))
    return True
