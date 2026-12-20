"""Who may post in a hosted Group or Lemmy community room, and what is
only chat there.

Haven gives a profile or group room two timelines, its posts and a chat,
and decides between them from the room's power levels: a key under
``events`` that is never sent as a real event
(``software.haven.social.root_post``) is the level needed to post at the
top level. Without it every member of a group posts. A message marked
``software.haven.social.chat`` is chat, and so is a top-level message from
someone below the level, a plain reply to a chat message, and a thread
reply whose root is chat.

This bridge applies the same rule to the rooms of the Groups and
communities it hosts (``;create group``/``;create community``):

- What a member sends that is chat never federates.
- A Fediverse account starts a new post there (by mentioning the Group or
  community) only if its ghost is at the posting level. ``;members add``
  brings the ghost in at that level, so the room's power levels are the
  list of who may post. Replies to posts already there keep coming in.
- Rooms made by ``;create group``/``;create community`` start with only
  trusted members posting (Haven's "Trusted", level 10, members at 1).
"""

from __future__ import annotations

import logging
from typing import Any

from bridge.msc4501_records import HAVEN_CHAT_FIELD
from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)

ROOT_POST_LEVEL_KEY = "software.haven.social.root_post"
USERS_DEFAULT = 1
TRUSTED_LEVEL = 10
# How deep a chain of replies is followed to find whether it's chat (as Haven).
_MAX_REPLY_DEPTH = 5


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def required_level(levels: dict) -> int | None:
    """The level needed to post at the top level, or None when the room
    has no posting choice (every member of a group posts)."""
    return _int((levels.get("events") or {}).get(ROOT_POST_LEVEL_KEY))


def user_level(levels: dict, mxid: str) -> int:
    level = _int((levels.get("users") or {}).get(mxid))
    if level is not None:
        return level
    return _int(levels.get("users_default")) or 0


def may_post(levels: dict, mxid: str) -> bool:
    required = required_level(levels)
    return required is None or user_level(levels, mxid) >= required


def with_trusted_posting(levels: dict) -> dict:
    """``levels`` with Haven's "Trusted" posting choice made: members start
    at ``USERS_DEFAULT`` and posting takes ``TRUSTED_LEVEL``."""
    return {
        **levels,
        "users_default": USERS_DEFAULT,
        "events": {**(levels.get("events") or {}), ROOT_POST_LEVEL_KEY: TRUSTED_LEVEL},
    }


def with_member(levels: dict, mxid: str, allow: bool) -> dict:
    """``levels`` changed so ``mxid`` can post (``allow``) or can't, as
    Haven's posting toggle does: a room without a posting choice gets
    "Trusted" first, and a member goes back to the default level wherever
    that does it."""
    if required_level(levels) is None:
        levels = with_trusted_posting(levels)
    users_default = _int(levels.get("users_default")) or 0
    required = required_level(levels) or 0
    if allow:
        level = None if required <= users_default else required
    else:
        level = None if users_default < required else max(0, required - 1)
    users = dict(levels.get("users") or {})
    if level is None:
        users.pop(mxid, None)
    else:
        users[mxid] = level
    return {**levels, "users": users}


async def is_hosted_social_room(repository: Any, room_id: str) -> bool:
    """Whether ``room_id`` is the room of a Group or community this bridge hosts."""
    if not room_id:
        return False
    return (
        await repository.get_group_by_room_id(room_id) is not None
        or await repository.get_lemmy_community_by_room_id(room_id) is not None
    )


async def room_levels(synapse: Any, room_id: str, bot: str) -> dict:
    try:
        return await synapse.get_room_state(room_id, "m.room.power_levels", as_user_id=bot) or {}
    except SynapseError:
        logger.info("Could not read the power levels of %s", room_id, exc_info=True)
        return {}


async def _is_chat(synapse: Any, room_id: str, event: dict, levels: dict, bot: str, depth: int) -> bool:
    content = event.get("content") or {}
    relation = content.get("m.relates_to") or {}
    if relation.get("rel_type") == "m.thread":
        root_id = relation.get("event_id")
        if not root_id or depth >= _MAX_REPLY_DEPTH:
            return False
        root = await _fetch(synapse, room_id, root_id, bot)
        return root is not None and await _is_chat(synapse, room_id, root, levels, bot, depth + 1)
    if relation.get("rel_type") == "m.replace":
        new_content = content.get("m.new_content") or {}
        if new_content.get(HAVEN_CHAT_FIELD) is True or content.get(HAVEN_CHAT_FIELD) is True:
            return True
    elif content.get(HAVEN_CHAT_FIELD) is True:
        return True
    sender = event.get("sender") or ""
    if not sender or not may_post(levels, sender):
        return True
    replied_to = (relation.get("m.in_reply_to") or {}).get("event_id")
    if replied_to and depth < _MAX_REPLY_DEPTH:
        original = await _fetch(synapse, room_id, replied_to, bot)
        if original is not None and await _is_chat(synapse, room_id, original, levels, bot, depth + 1):
            return True
    return False


async def _fetch(synapse: Any, room_id: str, event_id: str, bot: str) -> dict | None:
    try:
        return await synapse.get_event(room_id, event_id, as_user_id=bot)
    except SynapseError:
        return None


async def is_chat_in_hosted_room(request: Any, event: dict) -> bool:
    """Whether ``event``, a message in a hosted Group's or community's
    room, is only chat there (see the module docstring), so it never
    federates. False in every other room."""
    state = request.app.state
    room_id = event.get("room_id") or ""
    if not await is_hosted_social_room(state.repository, room_id):
        return False
    from bridge.domain_bots import primary_bot

    bot = primary_bot(state.config)
    levels = await room_levels(state.synapse, room_id, bot)
    return await _is_chat(state.synapse, room_id, event, levels, bot, 0)


async def actor_may_post(request: Any, room_id: str, actor_id: str) -> bool:
    """Whether the Fediverse account ``actor_id`` may start a new post in
    ``room_id``: its ghost is at the posting level, or the room has no
    posting choice. An account with no ghost yet is below any level."""
    from bridge.domain_bots import primary_bot

    state = request.app.state
    levels = await room_levels(state.synapse, room_id, primary_bot(state.config))
    if required_level(levels) is None:
        return True
    profile = await state.repository.get_ghost_profile(actor_id)
    return bool(profile and profile.mxid) and may_post(levels, profile.mxid)


async def start_trusted_posting(request: Any, room_id: str) -> None:
    """Give a new hosted Group's or community's room the "Trusted" posting
    choice. Best-effort: a room left without it lets every member post."""
    from bridge.domain_bots import primary_bot

    synapse = request.app.state.synapse
    bot = primary_bot(request.app.state.config)
    levels = await room_levels(synapse, room_id, bot)
    if not levels:
        return
    try:
        await synapse.send_state_event(room_id, "m.room.power_levels", "", with_trusted_posting(levels), as_user_id=bot)
    except SynapseError:
        logger.warning("Could not set who may post in %s", room_id, exc_info=True)
