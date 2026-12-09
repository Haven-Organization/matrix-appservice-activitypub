"""The ``invite`` power level of Profile Rooms and Remote User Rooms
(``bridge.profile_room_invite_level``, ``bridge.ghost_room_invite_level``).

New rooms get it at creation (``creation_power_override``). Existing rooms
are brought in line lazily: when a person (not a ghost, and not ours or
another bridge's bot) has a membership change in a Profile Room or Remote
User Room the bridge created, its live ``invite`` level is compared with
the setting and set when it differs (``maybe_resync_invite_level``). The
bridge's own bots, the room's ghost and a domain bot already in the room
are kept at or above the new level in the same power levels event, so they
can still invite; every other level (the owner's 99 included) stays as it
is. DM and Chat rooms are never touched.

Each room is checked at most once per ``RESYNC_COOLDOWN_SECONDS`` (kept in
memory, a successful check counts too), at most ``RESYNC_CONCURRENCY`` at
a time, in the background so membership handling isn't delayed. Failures
are logged, never raised.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from bridge.domain_bots import is_own_bot, own_bots, primary_bot
from bridge.inviting import _power_from_state, invite_level, power_setter
from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)

RESYNC_COOLDOWN_SECONDS = 6 * 3600
RESYNC_CONCURRENCY = 2

_last_check: dict[str, float] = {}
_semaphore: asyncio.Semaphore | None = None
_tasks: set[asyncio.Task] = set()


def creation_power_override(level: int, override: dict[str, Any] | None = None) -> dict[str, Any]:
    """``override`` (a ``create_room`` ``power_level_content_override``)
    with its ``invite`` level set to ``level``."""
    return {**(override or {}), "invite": int(level)}


def _is_person(mxid: str, config: Any) -> bool:
    from bridge.commands import is_foreign_bridge_user

    return bool(mxid) and not (
        is_own_bot(mxid, config)
        or mxid.startswith(f"@{config.appservice.user_prefix}")
        or is_foreign_bridge_user(mxid, config)
    )


async def _room_kind(app: Any, room_id: str) -> tuple[int, str | None, str] | None:
    """``(wanted level, the room's ghost or None, the room's creator we
    expect)`` for a Profile Room or Remote User Room, else None."""
    repository = app.state.repository
    config = app.state.config
    remote_room = await repository.get_remote_actor_room_by_room_id(room_id)
    if remote_room is not None:
        return config.bridge.ghost_room_invite_level, remote_room.ghost_user_id, remote_room.ghost_user_id
    if await repository.get_local_actor_by_room_id(room_id) is not None:
        return config.bridge.profile_room_invite_level, None, primary_bot(config)
    return None


async def maybe_resync_invite_level(app: Any, event: dict) -> None:
    """On a person's ``m.room.member`` event, start a background check of
    that room's invite level (see the module docstring). Never raises."""
    try:
        if event.get("type") != "m.room.member":
            return
        room_id = event.get("room_id") or ""
        config = app.state.config
        if not room_id or not _is_person(event.get("state_key") or "", config):
            return
        last = _last_check.get(room_id)
        if last is not None and time.monotonic() - last < RESYNC_COOLDOWN_SECONDS:
            return
        kind = await _room_kind(app, room_id)
        if kind is None:
            return
        _last_check[room_id] = time.monotonic()
        task = asyncio.create_task(_resync_limited(app, room_id, *kind))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    except Exception:
        logger.warning("Could not schedule an invite level check for %s", event.get("room_id"), exc_info=True)


async def _resync_limited(app: Any, room_id: str, level: int, ghost: str | None, creator: str) -> None:
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(RESYNC_CONCURRENCY)
    async with _semaphore:
        try:
            await resync_invite_level(app, room_id, level=level, ghost=ghost, creator=creator)
        except Exception:
            logger.warning("Invite level check of %s failed", room_id, exc_info=True)


async def resync_invite_level(app: Any, room_id: str, *, level: int, ghost: str | None, creator: str) -> bool:
    """Set ``room_id``'s ``invite`` level to ``level`` when it differs,
    keeping the bridge's bots and ``ghost`` that are joined there at or
    above it. Only in a room ``creator`` (the ghost, or the primary bot)
    made. True when a power levels event was sent."""
    from bridge.profile_sync import _creators, level_of

    synapse = app.state.synapse
    config = app.state.config
    primary = primary_bot(config)
    reader = ghost or primary
    try:
        power, members = _power_from_state(await synapse.get_full_room_state(room_id, as_user_id=reader))
    except SynapseError:
        logger.info("Could not read the power levels of %s", room_id, exc_info=True)
        return False
    if power[2] != creator or power[0] is None:
        return False  # not a room the bridge made, or one without power levels
    if invite_level(power) == level:
        return False
    creators = _creators(power)
    keep = [user for user in [primary, *own_bots(config), *([ghost] if ghost else [])]
            if members.get(user) == "join" and user not in creators]
    raise_to = {user: level for user in dict.fromkeys(keep) if level_of(power, user) < level}
    setter = power_setter(
        power, [primary, *([ghost] if ghost else [])], raise_to, at_least=max(level, invite_level(power)),
    )
    if setter is None:
        logger.info("Nobody of ours may set the invite level of %s", room_id)
        return False
    power_levels = power[0]
    content = {**power_levels, "invite": level}
    if raise_to:
        content["users"] = {**(power_levels.get("users") or {}), **raise_to}
    try:
        await synapse.send_state_event(room_id, "m.room.power_levels", "", content, as_user_id=setter)
    except SynapseError:
        logger.info("Could not set the invite level of %s", room_id, exc_info=True)
        return False
    logger.info("Set the invite level of %s to %s", room_id, level)
    return True
