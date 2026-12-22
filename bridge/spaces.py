"""Per-Matrix-user "Fediverse" space (``m.space``) that organizes every room
this bridge manages for them: their own linked Profile Room (current AND any
past one -- see ``bridge.repository.ActorRepository.get_profile_room_owner``)
plus every Remote User Room they're a member of.

One space per Matrix user, created lazily the first time they end up in any
bridge-managed room (their own Profile Room, or a Remote User Room they
join/follow into). The bridge bot is always co-admin of it (alongside the
user) so it can re-invite them if they ever get shut out of it the same way
a room can lock someone out (see ``bridge.commands``'s ``rejoin``).

Room membership within the space is kept in sync reactively, from
``bridge.membership``: joining a bridge-managed room adds it as a space
child; leaving a Remote User Room (voluntarily, or via the ``unfollow``
command's kick, which is the same event) removes it again. A Profile Room
-- current or past -- is never removed, even if its owner leaves it; see
``remove_room_from_space``.
"""

from __future__ import annotations

import logging

from fastapi import Request

from bridge.domain_bots import bot_for_user
from bridge.inviting import creation_invites, invite_after_creation, invite_into_bridge_room
from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)

SPACE_NAME = "Fediverse"
_SPACE_ROOM_TYPE = "m.space"

# m.space.child's own `order` key (MSC1772/room-summary): a room WITH an
# order sorts lexicographically before every room WITHOUT one, is how every
# client actually implements this (confirmed against Element's own
# behavior) -- these two short, deliberately-adjacent strings just need to
# keep a user's Profile Room and Notifications room pinned above their
# unordered Remote User/DM/Chat rooms, in that relative order to each
# other. Never used for anything else, so there's no need for a wider
# allocation between them.
PROFILE_ROOM_SPACE_ORDER = "0"
NOTIFICATIONS_ROOM_SPACE_ORDER = "1"


def _bot_mxid(config) -> str:
    return f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"


async def ensure_user_space(request: Request, *, matrix_user_id: str) -> str | None:
    """Get-or-create ``matrix_user_id``'s personal Fediverse space, with the
    bot as full admin and the user one level below (99, not 100 -- see
    ``_handle_create_profile``'s identical reasoning) so the bot can help
    re-invite later, and still kick them back out if it ever needs to.
    Returns the space's room ID, or None if creation failed -- best-effort,
    same as the rest of the bridge's room bookkeeping."""
    repository = request.app.state.repository
    existing = await repository.get_user_space(matrix_user_id)
    if existing is not None:
        return existing

    config = request.app.state.config
    # Owned by the bot of the user's own domain when it has one
    # (bridge.domain_bots), recorded as its room once made.
    bot_mxid = bot_for_user(config, matrix_user_id)
    # A person a domain bot invites (bridge.inviting) is invited once the space exists.
    invite_now, invite_later = await creation_invites(request.app, bot_mxid, [matrix_user_id])
    try:
        space_room_id = await request.app.state.synapse.create_room(
            as_user_id=bot_mxid,
            name=SPACE_NAME,
            invite=invite_now,
            avatar_mxc=config.appservice.bot_avatar_mxc,
            room_type=_SPACE_ROOM_TYPE,
            # bot_mxid (the creator, as_user_id above) deliberately omitted
            # -- room v12 gives creators implicit, immutable "infinite"
            # power level and REJECTS m.room.power_levels outright if the
            # creator appears in its own `users` (see
            # SynapseClient.create_room's docstring). Every earlier room
            # version already defaults a room's creator to 100 on its own.
            power_level_content_override={"users": {matrix_user_id: 99}},
        )
    except SynapseError:
        logger.warning("Could not create Fediverse space for %s", matrix_user_id, exc_info=True)
        return None

    request.app.state.synapse.note_bot_room(space_room_id, bot_mxid)  # no-op for the primary bot
    await repository.register_user_space(matrix_user_id, space_room_id)
    await invite_after_creation(request.app, space_room_id, invite_later, bot_mxid)
    return space_room_id


async def _set_space_child(
    request: Request, *, space_room_id: str, child_room_id: str, add: bool, order: str | None = None
) -> bool:
    """Shared body for adding/removing ``child_room_id`` as a space child of
    ``space_room_id`` -- used by both the per-user Fediverse space
    (``add_room_to_space``/``remove_room_from_space``) and the per-guild
    Space (``add_channel_room_to_guild_space``/
    ``remove_channel_room_from_guild_space``), so the ``m.space.child``/
    ``m.space.parent`` state-event mechanics only exist in one place.

    Per the spec, an ``m.space.child`` event with no ``via`` key means "not
    actually a child" -- so removal is just overwriting it with empty
    content, not a special "delete" operation. ``order`` (see
    ``PROFILE_ROOM_SPACE_ORDER``/``NOTIFICATIONS_ROOM_SPACE_ORDER``) is
    ignored when ``add`` is False -- a removed child has no ordering left
    to carry.

    Returns whether the ``m.space.child`` write itself succeeded --
    confirmed live 2026-08-27: this used to be silently best-effort with no
    way for a caller like ``;refresh guild`` to tell a real member "this
    room didn't actually end up in the space" apart from it just quietly
    not showing up, discoverable (if at all) only by turning logging up
    from this project's ERROR-level production default. The
    ``m.space.parent`` follow-up below stays best-effort/unreported either
    way -- it's cosmetic breadcrumb metadata, not what makes a room
    actually show up as a space child."""
    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    synapse = request.app.state.synapse
    via = [config.synapse.server_name]
    if add:
        content = {"via": via}
        if order is not None:
            content["order"] = order
    else:
        content = {}
    try:
        await synapse.send_state_event(space_room_id, "m.space.child", child_room_id, content, as_user_id=bot_mxid)
    except SynapseError:
        logger.info(
            "Could not %s %s %s space %s", "add" if add else "remove", child_room_id,
            "to" if add else "from", space_room_id, exc_info=True,
        )
        return False

    if not add:
        return True
    # Not required for the space to show its children (that's the
    # m.space.child above) -- this is the child room's own "which space is
    # this canonically part of" pointer, which some clients use for
    # breadcrumbs/context. Best-effort and independent of the child event
    # above succeeding or not: worth attempting even if, say, the bot
    # somehow lacks power in the child room but not the space.
    try:
        await synapse.send_state_event(
            child_room_id, "m.space.parent", space_room_id, {"via": via, "canonical": True}, as_user_id=bot_mxid
        )
    except SynapseError:
        logger.info("Could not set m.space.parent on %s", child_room_id, exc_info=True)
    return True


async def add_room_to_space(
    request: Request, *, matrix_user_id: str, child_room_id: str, order: str | None = None
) -> None:
    """Add ``child_room_id`` as a child of ``matrix_user_id``'s Fediverse
    space, creating the space first if this is their first bridge-managed
    room. Idempotent -- safe to call again for a room already listed (also
    the mechanism for CHANGING an already-set ``order`` later, though
    nothing currently does). Best-effort throughout. ``order`` -- see
    ``PROFILE_ROOM_SPACE_ORDER``/``NOTIFICATIONS_ROOM_SPACE_ORDER`` -- pins
    a Profile Room or Notifications room above every other, unordered
    child; omit it for anything else."""
    space_room_id = await ensure_user_space(request, matrix_user_id=matrix_user_id)
    if space_room_id is None:
        return
    await _set_space_child(request, space_room_id=space_room_id, child_room_id=child_room_id, add=True, order=order)


async def remove_room_from_space(request: Request, *, matrix_user_id: str, child_room_id: str) -> None:
    """Remove ``child_room_id`` from ``matrix_user_id``'s Fediverse space --
    UNLESS it's ``matrix_user_id``'s own linked Profile Room, current or
    past, which always stays (per ``get_profile_room_owner``, so this holds
    even for an old room they've since moved on from via `replace room`).
    A no-op if they have no space at all yet. Best-effort.
    """
    repository = request.app.state.repository
    if await repository.get_profile_room_owner(child_room_id) == matrix_user_id:
        return

    space_room_id = await repository.get_user_space(matrix_user_id)
    if space_room_id is None:
        return
    await _set_space_child(request, space_room_id=space_room_id, child_room_id=child_room_id, add=False)


async def replace_user_space(request: Request, *, matrix_user_id: str) -> str:
    """Give ``matrix_user_id`` a fresh Fediverse space in place of the one
    they have: made the way ``ensure_user_space`` makes one, holding every
    room the old one held (in the same order), with the old one emptied and
    tombstoned to point at it. Returns the new space's room ID; raises
    ``SynapseError`` if it can't be made, and ``LookupError`` if they have
    no space yet."""
    repository = request.app.state.repository
    synapse = request.app.state.synapse
    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    old_space = await repository.get_user_space(matrix_user_id)
    if old_space is None:
        raise LookupError("no space yet")
    try:
        state = await synapse.get_full_room_state(old_space, as_user_id=bot_mxid)
    except SynapseError:
        logger.info("Could not read the old space %s", old_space, exc_info=True)
        state = []
    children = {
        e["state_key"]: e.get("content") or {}
        for e in state
        if e.get("type") == "m.space.child" and (e.get("content") or {}).get("via")
    }
    predecessor: dict[str, str] = {"room_id": old_space}
    try:
        last = (await synapse.get_room_messages(old_space, limit=1, direction="b", as_user_id=bot_mxid)).get("chunk") or []
        if last:
            predecessor["event_id"] = last[0]["event_id"]
    except SynapseError:
        pass
    # The new one is the user's own domain bot's, as in ensure_user_space.
    creator = bot_for_user(config, matrix_user_id)
    invite_now, invite_later = await creation_invites(request.app, creator, [matrix_user_id])
    new_space = await synapse.create_room(
        as_user_id=creator,
        name=SPACE_NAME,
        invite=invite_now,
        avatar_mxc=config.appservice.bot_avatar_mxc,
        room_type=_SPACE_ROOM_TYPE,
        predecessor=predecessor,
        # As ensure_user_space: the creator stays out of its own users.
        power_level_content_override={"users": {matrix_user_id: 99}},
    )
    synapse.note_bot_room(new_space, creator)
    await repository.register_user_space(matrix_user_id, new_space)
    await invite_after_creation(request.app, new_space, invite_later, creator)
    for child, content in children.items():
        await _set_space_child(request, space_room_id=new_space, child_room_id=child, add=True, order=content.get("order"))
        await _set_space_child(request, space_room_id=old_space, child_room_id=child, add=False)
    try:
        await synapse.send_state_event(
            old_space, "m.room.tombstone", "", {"body": "This space has been replaced.", "replacement_room": new_space},
            as_user_id=bot_mxid,
        )
    except SynapseError:
        logger.info("Could not tombstone the old space %s", old_space, exc_info=True)
    return new_space


async def ensure_guild_space(
    request: Request, *, guild_actor_id: str, guild_name: str, invite_matrix_user_id: str
) -> str | None:
    """Get-or-create the Matrix Space for a joined Shoot guild -- shared by
    every local member who's joined it (unlike ``ensure_user_space``, which
    is strictly per Matrix user), holding that guild's Channel rooms as
    children (see ``bridge.channel_bridge``). Invites
    ``invite_matrix_user_id`` (whichever local member is joining right now)
    at the ordinary default power level -- deliberately NOT
    ``ensure_user_space``'s 99 override (confirmed live 2026-08-17 as a
    real bug, not a deliberate choice: this space is shared by every local
    member who joins the same guild, unlike a per-user space, so whoever
    happened to join first was left able to kick/ban/redact/rename a space
    everyone else would eventually share too). The bot is the room's
    creator/admin throughout. A second local member later joining the SAME
    guild reuses the existing space and just gets invited into it -- always
    call this get-or-create, never only on first-ever creation. Returns the
    space's room ID, or None if creation failed -- best-effort, same as the
    rest of the bridge's room bookkeeping."""
    repository = request.app.state.repository
    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    existing = await repository.get_guild_space(guild_actor_id)
    if existing is not None:
        try:
            await invite_into_bridge_room(request.app, existing, invite_matrix_user_id, bot_mxid)
        except SynapseError as exc:
            if exc.errcode != "M_FORBIDDEN":
                logger.warning(
                    "Could not invite %s to guild space %s", invite_matrix_user_id, existing, exc_info=True
                )
        return existing

    invite_now, invite_later = await creation_invites(request.app, bot_mxid, [invite_matrix_user_id])
    try:
        space_room_id = await request.app.state.synapse.create_room(
            as_user_id=bot_mxid,
            name=guild_name,
            invite=invite_now,
            room_type=_SPACE_ROOM_TYPE,
        )
    except SynapseError:
        logger.warning("Could not create guild space for %s", guild_actor_id, exc_info=True)
        return None

    await repository.set_guild_space(guild_actor_id, space_room_id)
    await invite_after_creation(request.app, space_room_id, invite_later, bot_mxid)
    return space_room_id


# A Shoot guild invite code, stored on the guild's own Space so a Matrix
# user joining it (or one of its Channel rooms -- both resolve back to the
# same Space, see bridge.membership.maybe_handle_join) can be joined to
# the guild over ActivityPub automatically, without running ;joinguild
# themselves. Set via ";refresh guild invite CODE@domain"
# (bridge.commands), admin-gated: this drives a real federated side
# effect (a signed Follow) for every future joiner, not just cosmetic
# room state, so it shouldn't be settable by just anyone in the room.
GUILD_INVITE_CODE_STATE_TYPE = "software.haven.activitypub.guild.invite_code"


async def set_guild_invite_code(request: Request, *, space_room_id: str, code: str, domain: str) -> None:
    """Store ``code``/``domain`` on ``space_room_id`` as its
    ``GUILD_INVITE_CODE_STATE_TYPE`` -- see that constant's own docstring.
    Best-effort, same as the rest of this bridge's room bookkeeping."""
    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    try:
        await request.app.state.synapse.send_state_event(
            space_room_id, GUILD_INVITE_CODE_STATE_TYPE, "", {"code": code, "domain": domain}, as_user_id=bot_mxid,
        )
    except SynapseError:
        logger.warning("Could not set guild invite code on %s", space_room_id, exc_info=True)


async def get_guild_invite_code(request: Request, space_room_id: str) -> tuple[str, str] | None:
    """The ``(code, domain)`` currently stored on ``space_room_id`` via
    ``set_guild_invite_code``, or None if nothing's ever been set --
    Synapse reports that as a plain 404, indistinguishable from (and
    treated the same as) any other lookup failure here."""
    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    try:
        content = await request.app.state.synapse.get_room_state(
            space_room_id, GUILD_INVITE_CODE_STATE_TYPE, as_user_id=bot_mxid,
        )
    except SynapseError:
        return None
    code, domain = content.get("code"), content.get("domain")
    if not code or not domain:
        return None
    return code, domain


async def add_channel_room_to_guild_space(request: Request, *, guild_actor_id: str, child_room_id: str) -> bool:
    """The per-guild counterpart of ``add_room_to_space`` -- adds
    ``child_room_id`` (a Channel room, see ``bridge.channel_bridge``) as a
    child of ``guild_actor_id``'s Matrix Space. A no-op (returns ``False``)
    if that guild has no Space yet (shouldn't happen -- ``_handle_guild_accept``
    creates it before any Channel room can exist). Returns whether the room
    actually ended up wired into the Space -- see ``_set_space_child``'s own
    docstring for why this is reported rather than silently swallowed."""
    repository = request.app.state.repository
    space_room_id = await repository.get_guild_space(guild_actor_id)
    if space_room_id is None:
        return False
    return await _set_space_child(request, space_room_id=space_room_id, child_room_id=child_room_id, add=True)


async def remove_channel_room_from_guild_space(request: Request, *, guild_actor_id: str, child_room_id: str) -> None:
    """The per-guild counterpart of ``remove_room_from_space``."""
    repository = request.app.state.repository
    space_room_id = await repository.get_guild_space(guild_actor_id)
    if space_room_id is None:
        return
    await _set_space_child(request, space_room_id=space_room_id, child_room_id=child_room_id, add=False)
