"""Who invites a person into one of the bridge's rooms.

The bridge's ghosts and its primary bot are users of the primary domain's
homeserver name. A person whose identities live on an additional domain
with its own bot (see ``bridge.domain_bots``: users of that domain's
``matrix_server_name``, and users of other homeservers whose grant names
that domain) is invited by that domain's bot instead, so the invite comes
from "their" bot. Everyone else is invited as before.

The domain bot is only a helper in these rooms: it joins (a plain join
through the backstage space when it can, else the room's ghost or primary
bot invites it), is raised to exactly the room's ``invite`` power level
when it has less, and invites. The room stays the primary bot's: it is
never recorded as the domain bot's room (``SynapseClient.note_bot_room``),
and the domain bot stays joined for next time.

Exceptions: ghost DM and Chat rooms keep the ghost as inviter (their
``is_direct`` invite must name the ghost), rooms made on another
homeserver keep today's inviter, and anything that goes wrong falls back to
today's inviter, so nobody loses access.

``invite_into_bridge_room`` is what call sites use. A room created with
people in ``create_room(invite=[...])`` uses ``creation_invites`` first:
whoever the domain bot should invite is left out of the creation and
invited through ``invite_into_bridge_room`` once the room exists.
"""

from __future__ import annotations

import logging
from typing import Any

from bridge.additional_domains import is_local_server
from bridge.domain_bots import identity_bot_for_user, primary_bot
from bridge.shadow_identity import resolve_third_party_tier
from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)

PowerState = tuple[dict[str, Any] | None, dict[str, Any], str]


def _server(mxid: str) -> str:
    return mxid.partition(":")[2].lower()


async def inviter_for(app: Any, default_inviter: str, invitee: str) -> str:
    """Who invites ``invitee`` where ``default_inviter`` (a ghost or the
    primary bot) would today. Raw server names are compared, never "is
    local": the same server name as ``default_inviter`` keeps it.
    Otherwise the bot of the domain ``invitee``'s identities live on, when
    there is one on another server name and ``invitee`` may use the bridge
    (a user of another homeserver needs a grant that isn't a ban)."""
    default_server = _server(default_inviter)
    invitee_server = _server(invitee)
    if not invitee_server or invitee_server == default_server:
        return default_inviter
    config = app.state.config
    bot = identity_bot_for_user(config, invitee)
    if bot is None or _server(bot) == default_server:
        return default_inviter
    if not is_local_server(config, invitee_server):
        if not getattr(config.bridge, "third_party_access", False):
            return default_inviter
        tier = await resolve_third_party_tier(app.state.repository, mxid=invitee, homeserver=invitee_server)
        if tier is None:
            return default_inviter
    return bot


def _power_from_state(state: list[dict[str, Any]]) -> tuple[PowerState, dict[str, str]]:
    """The room's power state in ``bridge.profile_sync``'s shape (power
    levels content or None, create content, create sender), and each
    member's membership."""
    power_levels: dict[str, Any] | None = None
    create: dict[str, Any] = {}
    creator = ""
    members: dict[str, str] = {}
    for event in state:
        kind, key = event.get("type"), event.get("state_key")
        if kind == "m.room.power_levels" and key == "":
            power_levels = event.get("content") or {}
        elif kind == "m.room.create" and key == "":
            create = event.get("content") or {}
            creator = event.get("sender") or ""
        elif kind == "m.room.member" and isinstance(key, str):
            members[key] = (event.get("content") or {}).get("membership") or ""
    return (power_levels, create, creator), members


def invite_level(power: PowerState) -> int:
    """The room's ``invite`` level; missing means 0, as in the spec."""
    if power[0] is None:
        return 0
    try:
        return int(power[0].get("invite", 0))
    except (TypeError, ValueError):
        return 0


def power_setter(
    power: PowerState, candidates: list[str], user_levels: dict[str, int], *, at_least: int = 0,
) -> str | None:
    """The first of ``candidates`` allowed to send a power levels event
    that sets each of ``user_levels``: may set power levels, has more than
    each user's current level, at least each new one, and at least
    ``at_least`` (the old and new value of any other key it changes)."""
    from bridge.profile_sync import level_of, may_set

    for candidate in dict.fromkeys(candidates):
        if not may_set(power, candidate, "m.room.power_levels"):
            continue
        own = level_of(power, candidate)
        if own < at_least:
            continue
        if all(own > level_of(power, user) and own >= level for user, level in user_levels.items()):
            return candidate
    return None


async def ensure_bot_can_invite(app: Any, room_id: str, domain_bot: str, helper: str) -> bool:
    """Make ``domain_bot`` able to invite in ``room_id``, with ``helper``
    (a ghost or the primary bot already in the room with power) helping:
    joined (a plain join first, which works through the backstage space,
    else ``helper`` invites it and it joins right away), and at least at
    the room's ``invite`` level (raised to exactly that level, by whoever
    may). False on any failure, or when the room was made on another
    homeserver; the caller then invites as before."""
    from bridge.profile_sync import level_of

    synapse = app.state.synapse
    config = app.state.config
    try:
        power, members = _power_from_state(await synapse.get_full_room_state(room_id, as_user_id=helper))
    except SynapseError:
        logger.info("Could not read %s to let %s invite there", room_id, domain_bot, exc_info=True)
        return False
    if not power[2] or not is_local_server(config, _server(power[2])):
        return False  # a room made on another homeserver keeps today's inviter
    membership = members.get(domain_bot)
    if membership == "ban":
        return False
    if membership != "join":
        try:
            await synapse.join_room(room_id, as_user_id=domain_bot)
        except SynapseError:
            try:
                if membership != "invite":
                    await synapse.invite_user(room_id, domain_bot, as_user_id=helper)
                await synapse.join_room(room_id, as_user_id=domain_bot)
            except SynapseError:
                logger.info("Could not bring %s into %s", domain_bot, room_id, exc_info=True)
                return False
    needed = invite_level(power)
    if level_of(power, domain_bot) >= needed:
        return True
    setter = power_setter(power, [helper, primary_bot(config)], {domain_bot: needed})
    if setter is None:
        logger.info("Nobody of ours may raise %s to %s in %s", domain_bot, needed, room_id)
        return False
    power_levels = power[0] or {}
    users = dict(power_levels.get("users") or {})
    users[domain_bot] = needed
    try:
        await synapse.send_state_event(
            room_id, "m.room.power_levels", "", {**power_levels, "users": users}, as_user_id=setter,
        )
    except SynapseError:
        logger.info("Could not raise %s in %s", domain_bot, room_id, exc_info=True)
        return False
    return True


async def _is_direct_room(app: Any, room_id: str) -> bool:
    """A ghost DM or Chat room: its ghost always invites."""
    repository = app.state.repository
    return await repository.is_ghost_dm_room(room_id) or await repository.is_ghost_chat_room(room_id)


async def invite_into_bridge_room(app: Any, room_id: str, invitee: str, default_inviter: str) -> str:
    """Invite ``invitee`` (a person) into the bridge's room ``room_id``,
    where ``default_inviter`` invited before: as the bot of their
    identities' domain when ``inviter_for`` picks one and it can invite
    there, else as ``default_inviter``. Returns who invited. Raises
    ``SynapseError`` like ``SynapseClient.invite_user`` when the
    ``default_inviter`` invite fails."""
    synapse = app.state.synapse
    inviter = await inviter_for(app, default_inviter, invitee)
    if inviter != default_inviter and not await _is_direct_room(app, room_id):
        if await ensure_bot_can_invite(app, room_id, inviter, default_inviter):
            try:
                await synapse.invite_user(room_id, invitee, as_user_id=inviter)
                return inviter
            except SynapseError as exc:
                logger.info("%s could not invite %s into %s: %s", inviter, invitee, room_id, exc)
    await synapse.invite_user(room_id, invitee, as_user_id=default_inviter)
    return default_inviter


async def creation_invites(app: Any, creator: str, invitees: list[str]) -> tuple[list[str], list[str]]:
    """Split ``invitees`` of a room ``creator`` is about to create: those
    invited at creation as before, and the people a domain bot should
    invite (``inviter_for``), who are left out of the creation and invited
    through ``invite_into_bridge_room`` once it exists (``invite_after_creation``)."""
    now: list[str] = []
    later: list[str] = []
    for invitee in invitees:
        (later if await inviter_for(app, creator, invitee) != creator else now).append(invitee)
    return now, later


async def invite_after_creation(app: Any, room_id: str, invitees: list[str], creator: str) -> None:
    """Invite ``invitees`` (the second list of ``creation_invites``) into
    the newly created ``room_id``. Best-effort, logged, never raised."""
    for invitee in invitees:
        try:
            await invite_into_bridge_room(app, room_id, invitee, creator)
        except SynapseError:
            logger.warning("Could not invite %s into the new room %s", invitee, room_id, exc_info=True)
