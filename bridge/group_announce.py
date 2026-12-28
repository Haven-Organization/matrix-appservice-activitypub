"""Delivering a Group's or community's Announce of a new post to its
followers, in the shape each follower's software understands.

Lemmy-style software (and FEP-1b12 Groups like Mitra) expects the Group to
announce the whole activity: ``Announce{Create{Page|Note}}``. Pleroma,
Akkoma and Mastodon accept only an Announce whose object is a post they
can fetch, and drop one that holds an activity without a word. Those followers get a plain boost of
the post instead (``Announce{<post id>}``), as Lemmy also sends its
Mastodon-style followers. An edit has no such plain form: they get the
author's own ``Update`` (``deliver_edit``). Any other activity goes out
wrapped to everyone.
"""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlsplit

from fastapi import Request

from bridge.activitypub.delivery import DeliveryError
from bridge.activitypub.models import Activity
from bridge.activitypub.nodeinfo import remote_software_name
from bridge.note_mirroring import deliver_to_actor_or_followers

logger = logging.getLogger(__name__)

# NodeInfo software names that take an announced activity.
ACTIVITY_ANNOUNCING_SOFTWARE = frozenset({
    "lemmy", "mbin", "kbin", "piefed", "sublinks", "mitra", "matrix-appservice-activitypub",
})


async def takes_announced_activities(request: Request, actor_id: str) -> bool:
    """Whether ``actor_id``'s server wants ``Announce{Create{...}}``.
    Unknown software is treated as Mastodon-style, the common case."""
    host = urlsplit(actor_id).hostname
    if not host:
        return False
    software = await remote_software_name(request, host)
    return (software or "").lower() in ACTIVITY_ANNOUNCING_SOFTWARE


def plain_boost(announce: dict) -> dict | None:
    """``announce`` as a boost of the post it carries, for Mastodon-style
    servers, or ``None`` when it doesn't carry a new post."""
    inner = announce.get("object")
    post = inner.get("object") if isinstance(inner, dict) and inner.get("type") == "Create" else None
    # A member's own Create, passed on as it came, may only name its post.
    post_id = post.get("id") if isinstance(post, dict) else post
    if not isinstance(post_id, str):
        return None
    return {**announce, "id": f"{announce['id']}/boost", "object": post_id}


async def deliver_announce(
    request: Request, *, announce: Activity, followers: list[str], key_id: str, private_key_pem: str,
    skip: str | None = None, what: str = "Announce",
) -> None:
    """Send ``announce`` to each follower (but ``skip``, who wrote the
    post), as a plain boost to servers that need one. All at once, so a
    server that's down (a connect timeout, both for its NodeInfo and its
    inbox) doesn't hold up the others; ``deliver_to_actor_or_followers``
    already bounds how many deliveries run together."""
    wrapped = announce.to_dict()
    plain = plain_boost(wrapped)

    async def send(recipient_actor_id: str) -> None:
        try:
            activity = wrapped
            if plain is not None and not await takes_announced_activities(request, recipient_actor_id):
                activity = plain
            await deliver_to_actor_or_followers(
                request, target_actor_id=recipient_actor_id, activity=activity,
                key_id=key_id, private_key_pem=private_key_pem,
            )
        except DeliveryError:
            logger.warning("Failed to deliver %s to %s", what, recipient_actor_id, exc_info=True)
        except Exception:
            logger.exception("Failed to deliver %s to %s", what, recipient_actor_id)

    await asyncio.gather(*(send(r) for r in dict.fromkeys(followers) if r != skip))


async def deliver_edit(
    request: Request, *, announce: Activity, followers: list[str], key_id: str, private_key_pem: str,
    author_key_id: str, author_private_key_pem: str, what: str = "edit",
) -> None:
    """Send ``announce`` (a Group's Announce of a local member's ``Update``)
    to the followers whose servers take announced activities, and the
    Update itself, signed by its author, to the others."""
    wrapping, others = [], []
    unique = list(dict.fromkeys(followers))
    takes = await asyncio.gather(*(takes_announced_activities(request, f) for f in unique), return_exceptions=True)
    for follower, wraps in zip(unique, takes):
        (wrapping if wraps is True else others).append(follower)
    update = announce.to_dict()["object"]

    async def send(recipient_actor_id: str, activity: dict, key: str, pem: str) -> None:
        try:
            await deliver_to_actor_or_followers(
                request, target_actor_id=recipient_actor_id, activity=activity, key_id=key, private_key_pem=pem,
            )
        except Exception:
            logger.exception("Failed to deliver %s to %s", what, recipient_actor_id)

    wrapped = announce.to_dict()
    await asyncio.gather(
        *(send(f, wrapped, key_id, private_key_pem) for f in wrapping),
        *(send(f, update, author_key_id, author_private_key_pem) for f in others),
    )
