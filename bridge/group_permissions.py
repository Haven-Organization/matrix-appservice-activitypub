"""FEP-5219 (Groups and permissions) for the Groups and communities this
bridge hosts (``;create group``/``;create community``).

The room's power levels are the whole permission list, as everywhere
else in the bridge; this module only publishes them:

- ``canView``/``canCreate`` on the actor. Anyone may follow and read
  (``canView`` "none"). ``canCreate`` is "member" when the room has a
  posting choice that leaves new members below it (``bridge.social_posting``,
  Haven's "Trusted"), which the FEP calls a semi-private group, and "none"
  when anyone may post.
- ``affiliations``: an ordered collection of ``Relationship`` items, from
  the levels set for people in the room: 100 is admin, 50 moderator, the
  posting level member. A ghost is listed as the Fediverse account it
  stands for, a Matrix user as the identity they post there as; anyone
  without one, and the bridge's own accounts, are left out.
- ``participants`` (semi-private only): the accounts that may post, which
  the FEP requires of a semi-private group.
- When a change in the power levels changes any of that, the Group or
  community sends its usual ``Update`` to its followers (other servers,
  Mitra for one, read ``affiliations`` again on an Update), and an
  ``Announce{Grant}`` or ``Announce{Revoke}`` per changed account to the
  followers whose software publishes FEP-5219 (``FEP_5219_SOFTWARE``).
  Every other server ignores or refuses those, so they aren't sent there.

Nothing here is stored: everything is read from the room when asked.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from bridge.activitypub.models import AS_PUBLIC, Activity
from bridge.activitypub.urls import actor_url, affiliations_url, followers_url, main_key_id, participants_url
from bridge.social_posting import required_level, room_levels

logger = logging.getLogger(__name__)

ADMIN_LEVEL = 100
MODERATOR_LEVEL = 50
# Most privilege first, as the FEP orders the collection.
_RANK = {"admin": 0, "moderator": 1, "member": 2}
# NodeInfo software names sent Grant/Revoke: the software that publishes
# FEP-5219 affiliations. Mitra (whose author wrote the FEP) doesn't act on
# them yet and drops them; nothing else is sent them at all.
FEP_5219_SOFTWARE = frozenset({"mitra"})


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def is_semi_private(levels: dict) -> bool:
    """Whether new members are below the posting level: only members post."""
    required = required_level(levels)
    return required is not None and (_int(levels.get("users_default")) or 0) < required


def access(levels: dict) -> tuple[str, str]:
    """``(canView, canCreate)`` for a room with these power levels."""
    return ("none", "member" if is_semi_private(levels) else "none")


def affiliation_for(level: Any, levels: dict) -> str | None:
    level = _int(level)
    if level is None:
        return None
    if level >= ADMIN_LEVEL:
        return "admin"
    if level >= MODERATOR_LEVEL:
        return "moderator"
    required = required_level(levels)
    if required is not None and level >= required:
        return "member"
    return None


def user_affiliations(levels: dict) -> dict[str, str]:
    """Matrix ID to affiliation, for everyone the power levels name."""
    out = {}
    for mxid, level in (levels.get("users") or {}).items():
        affiliation = affiliation_for(level, levels)
        if affiliation is not None:
            out[mxid] = affiliation
    return out


def permissions_changed(old: dict, new: dict) -> bool:
    return access(old) != access(new) or user_affiliations(old) != user_affiliations(new)


async def subject_actor_id(request: Any, mxid: str, room_id: str) -> str | None:
    """The Fediverse account ``mxid`` stands for in ``room_id``: a ghost's
    remote account, or the identity a Matrix user posts there as."""
    from bridge.commands import is_foreign_bridge_user
    from bridge.domain_bots import is_own_bot
    from bridge.identity_resolution import resolve_acting_identity

    state = request.app.state
    if is_own_bot(mxid, state.config) or is_foreign_bridge_user(mxid, state.config):
        return None
    ghost = await state.repository.get_ghost_profile_by_mxid(mxid)
    if ghost is not None:
        return ghost.actor_id
    identity = await resolve_acting_identity(request, sender=mxid, room_id=room_id)
    if identity is None:
        return None
    return actor_url(state.config.bridge.public_base_url, identity.username)


async def _levels(request: Any, room_id: str) -> dict:
    from bridge.domain_bots import primary_bot

    state = request.app.state
    return await room_levels(state.synapse, room_id, primary_bot(state.config))


async def actor_fields(request: Any, username: str, room_id: str) -> dict[str, Any]:
    """The FEP-5219 fields of a hosted Group's or community's ``Actor``."""
    base = request.app.state.config.bridge.public_base_url
    levels = await _levels(request, room_id)
    can_view, can_create = access(levels)
    return {
        "affiliations_url": affiliations_url(base, username),
        "participants_url": participants_url(base, username) if is_semi_private(levels) else None,
        "can_view": can_view,
        "can_create": can_create,
    }


def relationship(base: str, username: str, subject: str, affiliation: str) -> dict[str, Any]:
    group = actor_url(base, username)
    digest = hashlib.sha256(f"{affiliation} {subject}".encode()).hexdigest()[:24]
    return {
        "id": f"{affiliations_url(base, username)}#{digest}",
        "type": "Relationship",
        "attributedTo": group,
        "subject": subject,
        "object": group,
        "relationship": affiliation,
        "to": AS_PUBLIC,
    }


async def affiliations(request: Any, username: str, room_id: str) -> list[dict[str, Any]]:
    """The ``Relationship`` items of the ``affiliations`` collection."""
    base = request.app.state.config.bridge.public_base_url
    levels = await _levels(request, room_id)
    users = levels.get("users") or {}
    rows: list[tuple[int, int, str, str]] = []
    seen: set[str] = set()
    for mxid, affiliation in user_affiliations(levels).items():
        subject = await subject_actor_id(request, mxid, room_id)
        if subject is None or subject in seen:
            continue
        seen.add(subject)
        rows.append((_RANK[affiliation], -(_int(users.get(mxid)) or 0), subject, affiliation))
    rows.sort()
    return [relationship(base, username, subject, affiliation) for _, _, subject, affiliation in rows]


async def participants(request: Any, username: str, room_id: str) -> list[str]:
    """Who may post in a semi-private Group or community (empty otherwise)."""
    if not is_semi_private(await _levels(request, room_id)):
        return []
    return [item["subject"] for item in await affiliations(request, username, room_id)]


def collection(collection_id: str, owner: str, items: list[Any]) -> dict[str, Any]:
    """A one-page collection with its items inline, as Mitra serves its own."""
    return {
        "@context": "https://www.w3.org/ns/activitystreams",
        "id": collection_id,
        "type": "OrderedCollection",
        "attributedTo": owner,
        "totalItems": len(items),
        "orderedItems": items,
    }


async def announce_changes(
    request: Any, *, username: str, room_id: str, old: dict, new: dict, private_key_pem: str,
) -> None:
    """Send an ``Announce{Grant}``/``Announce{Revoke}`` per account whose
    affiliation changed between power levels ``old`` and ``new``, to the
    followers whose software reads them."""
    from urllib.parse import urlsplit

    from bridge.activitypub.nodeinfo import remote_software_name
    from bridge.group_announce import deliver_announce

    state = request.app.state
    base = state.config.bridge.public_base_url
    group = actor_url(base, username)
    before, after = user_affiliations(old), user_affiliations(new)
    activities = []
    for mxid in sorted(set(before) | set(after)):
        if before.get(mxid) == after.get(mxid):
            continue
        subject = await subject_actor_id(request, mxid, room_id)
        if subject is None:
            continue
        if before.get(mxid) is not None:
            activities.append({
                "id": f"{group}/revokes/{uuid.uuid4().hex}", "type": "Revoke", "actor": group,
                "relationship": before[mxid], "target": subject, "to": followers_url(base, username),
            })
        if after.get(mxid) is not None:
            activities.append({
                "id": f"{group}/grants/{uuid.uuid4().hex}", "type": "Grant", "actor": group,
                "relationship": after[mxid], "target": subject,
                "result": relationship(base, username, subject, after[mxid]),
                "to": followers_url(base, username),
            })
    if not activities:
        return
    followers = []
    for follower in await state.repository.list_followers(username):
        host = urlsplit(follower).hostname
        software = await remote_software_name(request, host) if host else None
        if (software or "").lower() in FEP_5219_SOFTWARE:
            followers.append(follower)
    if not followers:
        return
    published = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for inner in activities:
        announce = Activity(
            id=f"{group}/announces/{uuid.uuid4().hex}", type="Announce", actor=group, object=inner,
            published=published, to=[AS_PUBLIC], cc=[followers_url(base, username)],
        )
        await deliver_announce(
            request, announce=announce, followers=followers,
            key_id=main_key_id(base, username), private_key_pem=private_key_pem,
            what=f"{inner['type']} of {username}",
        )
