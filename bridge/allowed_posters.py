"""Allowed posters: other Matrix users a Profile Room's owner lets post as
that room's fediverse identity (the ``;posters`` command).

Normally only the identity's owner (``ActorRecord.matrix_user_id``) has
their messages in its Profile Room published as that identity; anyone
else posting there is a guest (see ``bridge.profile_posts``). An allowed
poster's posts, replies, polls, media and reactions in that one room go
out exactly as the owner's would, as the room's identity and never as
their own. Outside that room nothing changes for them.

Stored per identity in the existing ``identity_settings`` table, under the
reserved key ``POSTERS_KEY`` (a JSON list of MXIDs). It is deliberately not
in ``bridge.identity_settings``' registry, so ``;set`` never shows or
changes it. It goes away with the identity's other settings when the
identity is deleted, and ``;unlink profile`` clears it too.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from starlette.requests import Request

    from bridge.repository import ActorRecord, ActorRepository

POSTERS_KEY = "allowed_posters"


async def list_posters(repository: "ActorRepository", username: str) -> list[str]:
    raw = (await repository.get_identity_settings(username)).get(POSTERS_KEY)
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except ValueError:
        return []
    return [mxid for mxid in value if isinstance(mxid, str)] if isinstance(value, list) else []


async def _store(repository: "ActorRepository", username: str, posters: list[str]) -> None:
    if posters:
        await repository.set_identity_setting(username, POSTERS_KEY, json.dumps(posters))
    else:
        await repository.clear_identity_setting(username, POSTERS_KEY)


async def add_poster(repository: "ActorRepository", username: str, mxid: str) -> bool:
    """False if ``mxid`` was already allowed."""
    posters = await list_posters(repository, username)
    if mxid in posters:
        return False
    await _store(repository, username, [*posters, mxid])
    return True


async def remove_poster(repository: "ActorRepository", username: str, mxid: str) -> bool:
    """False if ``mxid`` wasn't allowed."""
    posters = await list_posters(repository, username)
    if mxid not in posters:
        return False
    await _store(repository, username, [p for p in posters if p != mxid])
    return True


async def clear_posters(repository: "ActorRepository", username: str) -> None:
    await repository.clear_identity_setting(username, POSTERS_KEY)


class PosterIdentity(NamedTuple):
    record: "ActorRecord"  # the room's identity, which the poster acts as
    parked: bool  # the identity is parked right now: nothing they post leaves Matrix


async def _banned(repository, mxid: str) -> bool:
    """Whether a bridge admin banned ``mxid`` (an mxid rule at tier
    "banned"): an owner's permission doesn't override that."""
    return any(r.rule_type == "mxid" and r.value == mxid and r.tier == "banned"
               for r in await repository.list_third_party_allows())


async def poster_identity(request: "Request", *, sender: str, room_id: str) -> PosterIdentity | None:
    """The identity ``sender`` posts as in ``room_id`` when it's a Profile
    Room whose owner allowed them, else None (the owner themselves included:
    their own existing paths already cover them). ``parked`` follows the
    identity's effective state, so a parked third-party identity's posters
    are parked too."""
    if not sender or not room_id:
        return None
    repository = request.app.state.repository
    record = await repository.get_local_actor_by_room_id(room_id)
    if record is None or record.matrix_user_id == sender:
        return None
    if sender not in await list_posters(repository, record.username) or await _banned(repository, sender):
        return None
    from bridge.shadow_identity import effective_identity_tier

    parked = record.is_third_party and await effective_identity_tier(request, record) == "shadow"
    return PosterIdentity(record, parked)


async def ensure_posting_actor(request: "Request", *, sender: str, room_id: str):
    """``bridge.shadow_identity.ensure_shadow_actor``, except that an
    allowed poster in a Profile Room resolves to the room's identity.
    Returns None for a parked poster: the caller drops the action, nothing
    federates."""
    from bridge.shadow_identity import ShadowResolution, ensure_shadow_actor

    poster = await poster_identity(request, sender=sender, room_id=room_id)
    if poster is None:
        return await ensure_shadow_actor(request, sender=sender, room_id=room_id)
    if poster.parked:
        return None
    return ShadowResolution(poster.record, False)
