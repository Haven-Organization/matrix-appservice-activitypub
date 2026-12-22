"""Profile sync: a Profile Room's name, avatar and banner follow its owner's
global Matrix profile (``;sync profile``, the widget's "Sync name, avatar
and banner" checkbox).

What is synced is the room's own state (``m.room.name``, ``m.room.avatar``
and the MSC4221 banner, ``PROFILE_BANNER_STATE_TYPE``), set by the bot. The
bridge's existing handlers for those (``bridge.profile_posts``) then
publish the change to the fediverse like any other change of the room.

Stored per identity in the existing ``identity_settings`` table under the
reserved key ``SYNC_KEY`` (not in ``bridge.identity_settings``' registry,
so ``;set`` never shows it), as JSON: the Profile Room it was turned on
for, whether it is on, the global values last applied, and values the
widget asked for that could not be set yet (``wanted``, retried by
``sync_room(..., pending=True)``). Relinking the identity to another room
turns it off, since ``room_id`` no longer matches.

Two triggers: the owner's own ``m.room.member`` update in the Profile Room
(a change of their name or avatar; could be a per-room nickname, so the
global profile is read and compared with what was last applied) and a poll
every ``bridge.profile_sync_interval_minutes``, which also catches banner
changes (they never reach rooms as member events).

Several bridges may sync the same shared Profile Room. None sends a state
event equal to the room's current state, read right before each send, and
each waits its own fixed delay after noticing a change (``SYNC_DELAY_SECONDS``:
activitypub 0 s, atproto 15 s, nostr 30 s), so the first one sets the room
and the others find nothing left to do. Each records the global values as
applied either way.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from bridge.custom_emoji import FORMATTED_DISPLAYNAME_FIELD, room_name_content
from bridge.domain_bots import primary_bot
from bridge.note_mirroring import PROFILE_BANNER_STATE_TYPE
from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)

SYNC_KEY = "profile_sync"
# This bridge's place in the stagger between bridges sharing a Profile Room:
# activitypub 0 s, atproto 15 s, nostr 30 s.
SYNC_DELAY_SECONDS = 0
# The global banner: an MSC4133 profile field holding a bare mxc:// string (MSC4427).
BANNER_PROFILE_FIELD = "chat.commet.profile_banner"
SYNCED_FIELDS = ("display_name", "avatar_mxc", "banner_mxc")
# How often the poll loop wakes to see whether a sweep is due.
_TICK_SECONDS = 60

# field -> (state event type, content key)
_STATE = {
    "display_name": ("m.room.name", "name"),
    "avatar_mxc": ("m.room.avatar", "url"),
    "banner_mxc": (PROFILE_BANNER_STATE_TYPE, "url"),
    "topic": ("m.room.topic", "topic"),
}
EVENT_TYPES = {name: event_type for name, (event_type, _key) in _STATE.items()}


def _mxc(value: Any) -> str | None:
    if isinstance(value, str) and value.startswith("mxc://") and len(value) <= 512:
        return value
    return None


def bot_of(app: Any, room_id: str = "") -> str:
    """The bot that acts in ``room_id``: a domain bot in its own rooms
    (``bridge.domain_bots``), else the primary bot. Its power is what
    counts there, since the homeserver client acts as it."""
    found = app.state.synapse.bot_of_room(room_id) if room_id else None
    return found or primary_bot(app.state.config)


# The global profile


async def read_global_profile(synapse: Any, mxid: str) -> dict[str, Any] | None:
    """``mxid``'s global profile through the homeserver's client API (no
    admin API): display name, avatar and banner, or None if it can't be
    read. ``formatted`` is the MSC4589 formatted display name, if any."""
    try:
        profile = await synapse.get_profile(mxid)
    except SynapseError:
        return None
    if not isinstance(profile, dict):
        return None
    name = profile.get("displayname")
    formatted = profile.get(FORMATTED_DISPLAYNAME_FIELD)
    return {
        "display_name": name.strip() if isinstance(name, str) and name.strip() else None,
        "avatar_mxc": _mxc(profile.get("avatar_url")),
        "banner_mxc": _mxc(profile.get(BANNER_PROFILE_FIELD)),
        "formatted": formatted.get("formatted_body") if isinstance(formatted, dict) else None,
    }


# Stored state


async def load_state(repository: Any, username: str) -> dict[str, Any]:
    raw = (await repository.get_identity_settings(username)).get(SYNC_KEY)
    state: dict[str, Any] = {}
    if raw:
        try:
            loaded = json.loads(raw)
        except ValueError:
            loaded = None
        if isinstance(loaded, dict):
            state = loaded
    return {
        "room_id": state.get("room_id") if isinstance(state.get("room_id"), str) else "",
        "on": state.get("on") is True,
        "applied": state.get("applied") if isinstance(state.get("applied"), dict) else {},
        "wanted": state.get("wanted") if isinstance(state.get("wanted"), dict) else {},
    }


async def save_state(repository: Any, username: str, state: dict[str, Any]) -> None:
    if not state.get("on") and not state.get("wanted"):
        await repository.clear_identity_setting(username, SYNC_KEY)
        return
    await repository.set_identity_setting(username, SYNC_KEY, json.dumps({
        "room_id": state.get("room_id") or "", "on": bool(state.get("on")),
        "applied": state.get("applied") or {}, "wanted": state.get("wanted") or {},
    }))


def is_on(state: dict[str, Any], record: Any) -> bool:
    return bool(state.get("on")) and bool(record.room_id) and state.get("room_id") == record.room_id


# Setting room state


@dataclass
class ApplyResult:
    sent: list[str] = field(default_factory=list)  # fields whose state was sent
    done: set[str] = field(default_factory=set)  # sent, or already as wanted
    needs_power: list[str] = field(default_factory=list)  # event types the bot may not set
    failed: list[str] = field(default_factory=list)
    not_allowed: list[str] = field(default_factory=list)  # fields the room's owner may not set themselves

    def merge(self, other: "ApplyResult") -> None:
        self.sent += [f for f in other.sent if f not in self.sent]
        self.done |= other.done
        self.needs_power += [t for t in other.needs_power if t not in self.needs_power]
        self.failed += [f for f in other.failed if f not in self.failed]
        self.not_allowed += [f for f in other.not_allowed if f not in self.not_allowed]


async def read_room_value(synapse: Any, room_id: str, name: str, bot: str) -> str | None:
    """The room's current value of ``name`` (one of ``_STATE``), None when
    unset. Raises SynapseError when it can't be read."""
    event_type, key = _STATE[name]
    try:
        content = await synapse.get_room_state(room_id, event_type, as_user_id=bot)
    except SynapseError as exc:
        if exc.status_code == 404 or exc.errcode == "M_NOT_FOUND":
            return None
        raise
    value = (content or {}).get(key)
    if name == "topic":
        return value if isinstance(value, str) else None
    return value if isinstance(value, str) and value else None


async def room_power(synapse: Any, room_id: str, bot: str) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
    """The room's power levels content (None when the room has none), its
    create event content and the create event's sender. Raises
    SynapseError when they can't be read."""
    try:
        power_levels: dict[str, Any] | None = await synapse.get_room_state(room_id, "m.room.power_levels", as_user_id=bot)
    except SynapseError as exc:
        if exc.status_code != 404 and exc.errcode != "M_NOT_FOUND":
            raise
        power_levels = None
    create_event: Any = None
    for event in await synapse.get_full_room_state(room_id, as_user_id=bot):
        if event.get("type") == "m.room.create" and event.get("state_key", "") == "":
            create_event = event
            break
    create_event = create_event or {}
    return power_levels, create_event.get("content") or {}, create_event.get("sender") or ""


def _creators(power: tuple[dict[str, Any] | None, dict[str, Any], str]) -> set[str]:
    """Room v12+ creators, whose power is unlimited and never in ``users``."""
    _levels, create, creator = power
    try:
        v12 = int(str(create.get("room_version", "1"))) >= 12
    except ValueError:
        v12 = False
    if not v12:
        return set()
    return {creator, *(create.get("additional_creators") or [])} - {""}


def level_of(power: tuple[dict[str, Any] | None, dict[str, Any], str], user: str) -> float:
    power_levels, _create, creator = power
    if user in _creators(power):
        return float("inf")
    if power_levels is None:
        # No power levels event: the creator has 100, everyone else 0.
        return 100 if user == creator else 0
    try:
        return int((power_levels.get("users") or {}).get(user, power_levels.get("users_default", 0)))
    except (TypeError, ValueError):
        return 0


def required_level(power: tuple[dict[str, Any] | None, dict[str, Any], str], event_type: str) -> int:
    power_levels = power[0]
    if power_levels is None:
        return 0
    try:
        return int((power_levels.get("events") or {}).get(event_type, power_levels.get("state_default", 50)))
    except (TypeError, ValueError):
        return 100


def may_set(power: tuple[dict[str, Any] | None, dict[str, Any], str], user: str, event_type: str) -> bool:
    """Whether ``user`` may send the state event ``event_type`` under the
    room's current power levels (room v12 creators always may)."""
    return level_of(power, user) >= required_level(power, event_type)


async def apply_fields(
    app: Any, room_id: str, wanted: dict[str, str | None], *, owner: str, formatted_name: str | None = None,
) -> ApplyResult:
    """Set the room's state to ``wanted`` (``display_name``, ``avatar_mxc``,
    ``banner_mxc``, ``topic``; None removes an avatar or banner), as the
    bot, for ``owner`` (the profile's Matrix user). A field ``owner`` may
    not set in the room themselves is skipped (logged at INFO): the bot
    never does for them what they couldn't do. Each field's current state
    is read right before its send, and a field already as wanted is never
    sent. Errors are collected, never raised: a 403 means the bot lacks
    power for that event type."""
    synapse = app.state.synapse
    config = app.state.config
    bot = bot_of(app, room_id)
    result = ApplyResult()
    names = [n for n, v in wanted.items() if n in _STATE and not (n in ("display_name", "topic") and v is None)]
    if not names:
        return result
    try:
        power = await room_power(synapse, room_id, bot)
    except SynapseError:
        logger.info("Could not read the power levels of %s, not setting its profile", room_id, exc_info=True)
        result.failed += names
        return result
    for name in names:
        value = wanted[name]
        event_type, key = _STATE[name]
        if not may_set(power, owner, event_type):
            logger.info("Not setting %s in %s: %s may not set it there", event_type, room_id, owner)
            result.not_allowed.append(name)
            continue
        try:
            current = await read_room_value(synapse, room_id, name, bot)
        except SynapseError:
            logger.info("Could not read %s in %s", event_type, room_id, exc_info=True)
            result.failed.append(name)
            continue
        if name == "topic":
            if (current or "") == value:
                result.done.add(name)
                continue
            content: dict[str, Any] = {"topic": value}
        elif current == (value or None):
            result.done.add(name)
            continue
        elif name == "display_name":
            formatted = formatted_name if getattr(config.bridge, "use_msc4589_formatted_displayname", False) else None
            content = room_name_content(str(value), formatted)
        else:
            content = {key: value} if value else {}
        try:
            await synapse.send_state_event(room_id, event_type, "", content, as_user_id=bot)
        except SynapseError as exc:
            if exc.status_code == 403:
                if event_type not in result.needs_power:
                    result.needs_power.append(event_type)
            else:
                logger.warning("Could not set %s in %s: %s", event_type, room_id, exc.errcode or exc.status_code)
                result.failed.append(name)
            continue
        result.sent.append(name)
        result.done.add(name)
    return result


# Syncing

_locks: dict[str, asyncio.Lock] = {}


async def sync_room(app: Any, username: str, *, force: bool = False, pending: bool = False) -> ApplyResult | None:
    """Bring ``username``'s Profile Room in line with its owner's global
    profile, if sync is on for it. Only the fields whose global value
    differs from the last applied one are considered (all three with
    ``force``), after ``SYNC_DELAY_SECONDS``; then only those that still
    differ from the room's current state are sent. ``pending`` also
    retries the stored ``wanted`` values. None when there was nothing to
    do at all."""
    repository = app.state.repository
    record = await repository.get_local_actor(username)
    if record is None or not record.room_id:
        return None
    lock = _locks.setdefault(record.room_id, asyncio.Lock())
    async with lock:
        state = await load_state(repository, username)
        result = ApplyResult()
        changed_state = False
        if pending and state["wanted"] and state.get("room_id") == record.room_id:
            wanted = dict(state["wanted"])
            done = await apply_fields(app, record.room_id, wanted, owner=record.matrix_user_id)
            result.merge(done)
            state["wanted"] = {k: v for k, v in wanted.items() if k not in done.done}
            changed_state = True
        if is_on(state, record):
            profile = await read_global_profile(app.state.synapse, record.matrix_user_id)
            if profile is not None:
                applied = state["applied"]
                changed = {
                    name: profile[name] for name in SYNCED_FIELDS
                    if force or name not in applied or applied[name] != profile[name]
                }
                if changed:
                    if SYNC_DELAY_SECONDS and not force:
                        await asyncio.sleep(SYNC_DELAY_SECONDS)
                    done = await apply_fields(
                        app, record.room_id, changed, owner=record.matrix_user_id, formatted_name=profile["formatted"],
                    )
                    result.merge(done)
                    for name, value in changed.items():
                        # No global display name: the room keeps its name.
                        if name in done.done or (name == "display_name" and value is None):
                            if applied.get(name, ...) != value:
                                applied[name] = value
                                changed_state = True
        if changed_state:
            await save_state(repository, username, state)
        if not changed_state and not (result.sent or result.needs_power or result.failed or result.not_allowed):
            return None
        return result


async def set_sync(app: Any, record: Any, on: bool) -> ApplyResult | None:
    """Turn sync on or off for ``record``'s Profile Room. Turning it on
    applies the global profile right away."""
    repository = app.state.repository
    state = await load_state(repository, record.username)
    if state.get("room_id") != record.room_id:
        state = {"room_id": record.room_id, "on": False, "applied": {}, "wanted": {}}
    state["on"] = on
    if not on:
        state["applied"] = {}
    await save_state(repository, record.username, state)
    if on:
        return await sync_room(app, record.username, force=True)
    return None


# Triggers

_tasks: set[asyncio.Task] = set()


def _spawn(coro: Any) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _sync_logged(app: Any, username: str) -> None:
    try:
        await sync_room(app, username)
    except Exception:
        logger.warning("Profile sync failed for %s", username, exc_info=True)


async def maybe_sync_on_member_event(request: Any, event: dict) -> bool:
    """Never claims the event. The owner of a Profile Room with sync on
    changed their name or avatar there: sync it in the background (the
    global profile decides; a per-room nickname alone changes nothing).
    True when a sync was started."""
    if event.get("type") != "m.room.member":
        return False
    user = event.get("state_key") or ""
    room_id = event.get("room_id") or ""
    if not user or user != event.get("sender") or not room_id:
        return False
    content = event.get("content") or {}
    prev = (event.get("unsigned") or {}).get("prev_content") or event.get("prev_content") or {}
    if content.get("membership") != "join" or prev.get("membership") != "join":
        return False
    if content.get("displayname") == prev.get("displayname") and content.get("avatar_url") == prev.get("avatar_url"):
        return False
    repository = request.app.state.repository
    record = await repository.get_local_actor_by_room_id(room_id)
    if record is None or record.matrix_user_id != user:
        return False
    if not is_on(await load_state(repository, record.username), record):
        return False
    _spawn(_sync_logged(request.app, record.username))
    return True


async def sweep(app: Any) -> None:
    """One poll over every Profile Room with sync on."""
    repository = app.state.repository
    for record in await repository.list_all_local_actors():
        if not record.room_id:
            continue
        try:
            if is_on(await load_state(repository, record.username), record):
                await sync_room(app, record.username)
        except Exception:
            logger.warning("Profile sync failed for %s", record.username, exc_info=True)


async def profile_sync_loop(app: Any) -> None:
    """Runs until cancelled at shutdown. Reads the interval at each tick,
    so a settings change applies without a restart."""
    last = time.monotonic()
    while True:
        await asyncio.sleep(_TICK_SECONDS)
        minutes = int(getattr(app.state.config.bridge, "profile_sync_interval_minutes", 0) or 0)
        if minutes <= 0:
            last = time.monotonic()
            continue
        if time.monotonic() - last < minutes * 60:
            continue
        last = time.monotonic()
        try:
            await sweep(app)
        except Exception:
            logger.warning("Profile sync sweep failed", exc_info=True)


# Sibling bridges grant each other power

# How long new_profile waits for a sibling bridge's bot to raise this bot's
# power level, and how often it looks.
SIBLING_GRANT_WAIT_SECONDS = 30.0
SIBLING_GRANT_POLL_SECONDS = 2.0
# Of the bridges sharing a Profile Room, only the leader (see _grant_leader)
# raises a joining sibling bot at once. Any other waits this long, then
# raises it only if it still lacks the power. Well inside the joining
# bridge's own SIBLING_GRANT_WAIT_SECONDS.
SIBLING_GRANT_FALLBACK_SECONDS = 10.0
# One delayed fallback per (room, joining bot).
_fallbacks: dict[tuple[str, str], asyncio.Task] = {}
PROFILE_EVENT_TYPES = tuple(EVENT_TYPES[name] for name in ("display_name", "avatar_mxc", "banner_mxc", "topic"))


def _siblings(app: Any) -> tuple[str, ...]:
    return tuple(getattr(app.state.config.appservice, "other_bot_users", None) or ())


async def _inviter_of(synapse: Any, event: dict, bot: str) -> str | None:
    """Who sent the invite a join replaces, when the join replaces one."""
    unsigned = event.get("unsigned") or {}
    prev = unsigned.get("prev_content") or event.get("prev_content") or {}
    if prev.get("membership") != "invite":
        return None
    if isinstance(unsigned.get("prev_sender"), str):
        return unsigned["prev_sender"]
    replaces = unsigned.get("replaces_state") or event.get("replaces_state")
    if not isinstance(replaces, str):
        return None
    try:
        invite = await synapse.get_event(event.get("room_id", ""), replaces, as_user_id=bot)
    except SynapseError:
        return None
    if ((invite or {}).get("content") or {}).get("membership") != "invite":
        return None
    return invite.get("sender")


def _grant_target(power: tuple[dict[str, Any] | None, dict[str, Any], str], granter: str, joiner: str, owner: str) -> int | None:
    """The level ``granter`` would raise ``joiner`` to: what the profile's
    state events require, but never above ``granter``'s or ``owner``'s own
    level. None when ``joiner`` has enough already or ``granter`` can't
    raise it."""
    if power[0] is None:
        return None  # no power levels: anyone may set the profile
    needed = max(required_level(power, event_type) for event_type in PROFILE_EVENT_TYPES)
    current = level_of(power, joiner)
    if current >= needed:
        return None
    own = level_of(power, granter)
    if own < required_level(power, "m.room.power_levels") or own <= current:
        return None
    target = min(needed, own, level_of(power, owner))
    return int(target) if target > current else None


def _grant_leader(power: tuple[dict[str, Any] | None, dict[str, Any], str], bots: list[str], joiner: str, owner: str) -> str | None:
    """Which of ``bots`` (this bridge's bot and the sibling bots in the room)
    raises ``joiner``: of those able to, room v12+ creators first, then the
    highest power level, then the lowest MXID. Every bridge works this out
    the same way, so only one sends."""
    creators = _creators(power)
    able = [bot for bot in dict.fromkeys(bots) if bot != joiner and _grant_target(power, bot, joiner, owner) is not None]
    able.sort(key=lambda bot: (bot not in creators, -level_of(power, bot), bot))
    return able[0] if able else None


async def _joined(synapse: Any, room_id: str, bot: str) -> set[str]:
    return {
        event.get("state_key") for event in await synapse.get_full_room_state(room_id, as_user_id=bot)
        if event.get("type") == "m.room.member" and (event.get("content") or {}).get("membership") == "join"
    }


async def _send_grant(app: Any, room_id: str, joiner: str, owner: str) -> bool:
    """Raise ``joiner`` by the room's power levels as they are right now.
    True when a power levels event was sent."""
    synapse = app.state.synapse
    bot = bot_of(app, room_id)
    try:
        power = await room_power(synapse, room_id, bot)
    except SynapseError:
        logger.info("Could not read the power levels of %s", room_id, exc_info=True)
        return False
    target = _grant_target(power, bot, joiner, owner)
    if target is None:
        return False
    power_levels = power[0] or {}
    users = dict(power_levels.get("users") or {})
    users[joiner] = target
    try:
        await synapse.send_state_event(room_id, "m.room.power_levels", "", {**power_levels, "users": users}, as_user_id=bot)
    except SynapseError:
        logger.info("Could not raise %s in %s", joiner, room_id, exc_info=True)
        return False
    logger.info("Raised %s to %s in the Profile Room %s", joiner, target, room_id)
    return True


async def _grant_fallback(app: Any, room_id: str, joiner: str, owner: str) -> None:
    """When the leader didn't raise ``joiner`` in time, do it."""
    await asyncio.sleep(SIBLING_GRANT_FALLBACK_SECONDS)
    try:
        if joiner in await _joined(app.state.synapse, room_id, bot_of(app, room_id)):
            await _send_grant(app, room_id, joiner, owner)
    except SynapseError:
        logger.info("Could not read the members of %s", room_id, exc_info=True)


def _schedule_fallback(app: Any, room_id: str, joiner: str, owner: str) -> None:
    key = (room_id, joiner)
    running = _fallbacks.get(key)
    if running is not None and not running.done():
        return
    task = asyncio.create_task(_grant_fallback(app, room_id, joiner, owner))
    _fallbacks[key] = task

    def done(finished: asyncio.Task) -> None:
        if _fallbacks.get(key) is finished:
            del _fallbacks[key]
        if not finished.cancelled() and finished.exception() is not None:
            logger.warning("Sibling grant fallback failed in %s", room_id, exc_info=finished.exception())

    task.add_done_callback(done)


async def maybe_grant_sibling_power(request: Any, event: dict) -> bool:
    """Never claims the event. A sibling bridge's bot (``appservice.other_bot_users``,
    nothing else) joined one of this bridge's Profile Rooms after its owner
    invited it: raise its power level so it may set the room's profile,
    to the highest level the profile's state events require, but never
    above this bot's own level or the owner's, and never lowering it.
    When several bridges share the room only the leader (``_grant_leader``)
    does it at once; the others check again after
    ``SIBLING_GRANT_FALLBACK_SECONDS`` in the background. True when a power
    levels event was sent."""
    if event.get("type") != "m.room.member" or (event.get("content") or {}).get("membership") != "join":
        return False
    app = request.app
    sibling = event.get("state_key") or ""
    room_id = event.get("room_id") or ""
    if not room_id or sibling not in _siblings(app) or event.get("sender") != sibling:
        return False
    record = await app.state.repository.get_local_actor_by_room_id(room_id)
    if record is None:
        return False  # only rooms this bridge runs as a Profile Room
    synapse = app.state.synapse
    bot = bot_of(app, room_id)
    owner = record.matrix_user_id
    if await _inviter_of(synapse, event, bot) != owner:
        logger.info("Not raising %s in %s: its owner didn't invite it", sibling, room_id)
        return False
    try:
        power = await room_power(synapse, room_id, bot)
        joined = await _joined(synapse, room_id, bot)
    except SynapseError:
        logger.info("Could not read the power levels of %s", room_id, exc_info=True)
        return False
    if _grant_target(power, bot, sibling, owner) is None:
        return False
    leader = _grant_leader(power, [bot, *(s for s in _siblings(app) if s in joined)], sibling, owner)
    if leader != bot:
        logger.info("Leaving raising %s in %s to %s", sibling, room_id, leader)
        _schedule_fallback(app, room_id, sibling, owner)
        return False
    # Read again right before sending: another bridge may have just done it.
    return await _send_grant(app, room_id, sibling, owner)


async def wait_for_sibling_grant(app: Any, room_id: str, fields: list[str]) -> bool:
    """When this bot may not set ``fields`` in ``room_id`` but a sibling
    bridge's bot there may grant it the power, wait (up to
    ``SIBLING_GRANT_WAIT_SECONDS``) for that grant. True when the bot may
    set them now."""
    event_types = [EVENT_TYPES[name] for name in fields if name in EVENT_TYPES]
    if not event_types:
        return True
    synapse = app.state.synapse
    bot = bot_of(app, room_id)
    try:
        power = await room_power(synapse, room_id, bot)
        state = await synapse.get_full_room_state(room_id, as_user_id=bot)
    except SynapseError:
        return False
    needed = max(required_level(power, event_type) for event_type in event_types)
    if level_of(power, bot) >= needed:
        return True
    joined = {
        event.get("state_key") for event in state
        if event.get("type") == "m.room.member" and (event.get("content") or {}).get("membership") == "join"
    }
    grant_level = max(needed, required_level(power, "m.room.power_levels"))
    if not any(s in joined and level_of(power, s) >= grant_level for s in _siblings(app)):
        return False
    deadline = time.monotonic() + SIBLING_GRANT_WAIT_SECONDS
    while time.monotonic() < deadline:
        await asyncio.sleep(SIBLING_GRANT_POLL_SECONDS)
        try:
            power = await room_power(synapse, room_id, bot)
        except SynapseError:
            continue
        if level_of(power, bot) >= needed:
            return True
    logger.info("No sibling bridge raised my power in %s in time", room_id)
    return False
