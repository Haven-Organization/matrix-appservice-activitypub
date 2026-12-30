"""Auto-accepts invites extended to AppService-controlled users, and reacts
to a human leaving (or being kicked from) a Remote User Room by unfollowing.

Without the invite-accept half, the bot/ghosts are invited into rooms but
never join them -- and Synapse only pushes AppService transactions for rooms
where at least one of our namespace's users is actually a member, so tagging
the bot to link a profile, outbox history reads, and everything else would
silently never receive events for a room the user thinks they've connected.

Also warns when the bot specifically is invited into an already-encrypted
room: the bridge can't decrypt ``m.room.encrypted`` events (no Olm/Megolm
support), so tagging the bot there would otherwise just silently go
unanswered -- e.g. Element creates DMs encrypted by default, which is
exactly the room shape most users will instinctively use to talk to the bot.

A ghost invited into a room it has no existing tracked relationship with at
all (not its own Remote User Room, not a Profile Room it's being invited
into for reply-mirroring, not an existing DM/chat) is treated as a fresh
Matrix-native DM started directly with it -- one of the two ways to start
an ActivityPub "Chat" (see ``bridge.chat_bridge``), the other being
``bridge.commands``'s ``chat`` command. Only actually joins (and registers
the room as a chat) if the inviter has a linked profile; otherwise there'd
be no signing identity to ever chat back with, so it's left ignored rather
than joining a room that could never actually be used.

A Remote User Room can be shared by several local users following the same
account, but each follows under their *own* linked actor (not some shared
bridge identity) -- so leaving/being kicked sends a signed ``Undo(Follow)``
and drops the following relationship for that specific user only, leaving
anyone else still in the room untouched. The same path handles both a
voluntary leave and ``bridge.commands``'s ``unfollow`` command, which just
kicks the sender and lets this react to the resulting membership event,
rather than duplicating the Undo logic.

Following another LOCAL user (``bridge.commands._follow_local_actor``) is
the same relationship, minus the HTTP round-trip -- so leaving (or being
kicked from) their Profile Room, as a follower rather than its owner, drops
that following relationship the same way, just without an ``Undo`` to send
anywhere.

Also keeps each human's personal "Fediverse" space (``bridge.spaces``) in
sync with which bridge-managed rooms they're actually in: joining one (their
own linked Profile Room -- current or a past one they've since moved on
from, per ``get_profile_room_owner`` -- their Notifications room, a Remote
User Room, or a ghost DM room) adds it as a space child; leaving a Remote
User Room removes it again (a Profile Room, current or past, never gets
removed even if they leave it -- see ``maybe_handle_leave``). A Profile
Room and Notifications room are both given an explicit ``m.space.child``
``order`` (``bridge.spaces.PROFILE_ROOM_SPACE_ORDER``/
``NOTIFICATIONS_ROOM_SPACE_ORDER``) so they consistently sort above every
other, unordered child in a client that honors ``order`` (Element does).

Every fediverse-bridged room the bot creates uses the knock join rule (see
``bridge.note_mirroring.KNOCK_JOIN_RULE``) rather than invite-only,
specifically so someone locked out of one has a way back in without needing
an admin (``rejoin`` still exists for that too). ``maybe_handle_knock`` is
the other half of that: auto-accepting a knock using the exact same
self-service rules as ``rejoin`` -- their own Profile Room (current or
past) or any Remote User Room, since a knock is inherently the knocker
acting for themselves, never on someone else's behalf, so there's no
admin-override case to mirror here. Like ``rejoin``, accepting a knock
deliberately does NOT also follow the account on the fediverse -- getting
into a room (by any door: knocking, ``rejoin``, or just clicking a
matrix.to link into a Remote User Room someone else's repost mirrored into)
should never have the side effect of following someone; only the explicit
``follow`` command does that.

``maybe_handle_join`` also sends two kinds of one-off orientation notices,
on top of its space-membership bookkeeping: joining a Remote User Room
without (yet) following that account -- exactly the situation the previous
paragraph's "no side-effect following" design permits -- gets a reminder
that ``follow`` is still a separate, explicit step; joining your own
CURRENT linked Profile Room (not a past one) gets a short welcome
explaining what the room does and pointing at your Fediverse space.
"""

from __future__ import annotations

import asyncio
import html
import logging

from fastapi import Request

from bridge.activitypub.urls import actor_url
from bridge.commands import (
    _COMMAND_PREFIX,
    _RUNNING_BACKFILLS,
    _RUNNING_GUILD_AUTO_JOINS,
    _run_auto_backfill,
    _run_community_auto_backfill,
    _run_group_auto_backfill,
    handle_guild_auto_join,
    is_foreign_bridge_user,
)
from bridge.domain_bots import domain_bot_for_user, identity_bot_for_user, is_domain_bot, is_own_bot, primary_bot, primary_is_joined
from bridge.identity_resolution import resolve_acting_identity
from bridge.inviting import invite_into_bridge_room
from bridge.matrix_links import matrix_to_room_link
from bridge.shadow_identity import homeserver_of, is_local_homeserver, is_matrix_only, resolve_third_party_tier
from bridge.note_mirroring import (
    resolve_actor_matrix_identity,
    resolve_old_ghost_room_owner,
    resolve_old_remote_actor_room,
    unfollow_remote_actor,
    warn_if_encrypted,
)
from bridge.notifications import notification_actor_html
from bridge.repository import RemoteActorRoom
from bridge.social_chat import as_chat
from bridge.spaces import (
    NOTIFICATIONS_ROOM_SPACE_ORDER,
    PROFILE_ROOM_SPACE_ORDER,
    add_channel_room_to_guild_space,
    add_room_to_space,
    remove_channel_room_from_guild_space,
    remove_room_from_space,
)
from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)


async def maybe_accept_invite(request: Request, event: dict) -> bool:
    """Returns True if this event was a membership invite to one of our users (handled)."""
    if event.get("type") != "m.room.member":
        return False
    content = event.get("content") or {}
    if content.get("membership") != "invite":
        return False

    invited_user = event.get("state_key", "")
    room_id = event.get("room_id", "")
    if not invited_user or not room_id:
        return False

    config = request.app.state.config
    bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    if is_domain_bot(invited_user, config):
        await _accept_domain_bot_invite(request, event, domain_bot=invited_user)
        return True
    is_ghost = invited_user.startswith(f"@{config.appservice.user_prefix}")
    is_ours = invited_user == bot_mxid or is_ghost
    if not is_ours:
        return False

    if is_ghost:
        # A ghost invited into a room we don't already have SOME tracked
        # relationship with (its own Remote User Room, a local user's
        # Profile Room it's being invited into for reply-mirroring, an
        # existing DM, an existing chat, a PeerTube channel or Shoot guild
        # channel room it's being invited into to display a comment/
        # reaction/message) is a prospective NEW ActivityPub "Chat" (see
        # bridge.chat_bridge) -- a plain Matrix-native DM invite sent
        # directly to a ghost's own mxid is one of the two ways to start
        # one (the other being the `chat` bot command, which registers the
        # room itself before ever inviting the ghost, so it's already
        # "known" by the time this invite arrives and skips this branch
        # entirely). Gated on the inviter actually being a genuine local
        # bridge user with a linked profile -- otherwise there'd be no
        # signing identity to ever send a chat message back with, so
        # silently joining would just leave the ghost sitting in a room it
        # can never actually be used from.
        #
        # Confirmed live 2026-07-25: a PeerTube channel room wasn't covered
        # by any of these checks, so the bot auto-inviting a commenter's/
        # reactor's ghost into a channel room (for perfectly ordinary
        # comment/reaction display) got misread as "starting a brand new
        # chat", registering the CHANNEL ROOM ITSELF as a ghost chat room
        # with the BOT (the actual inviter in that flow) as the "chat
        # partner." That single bad row then made every message sent in
        # the channel room, including the video upload that ";publish"
        # needed, get ALSO federated out as a bogus outbound ChatMessage,
        # whose own FederatedEvent recording collided with the video's own
        # under the same Matrix event id, causing a persistent false
        # "already published" for a video that was never actually published
        # at all.
        #
        # Same class of bug recurred live 2026-10-19/20 for a hosted Lemmy
        # community room (added well after the incident above, and missed
        # here): inviting a new follower's ghost into the community room
        # (bridge.inbox_dispatch._announce_new_community_follower_owned,
        # purely to display who follows it / let it be pilled -- the same
        # reason a commenter's ghost is invited into a channel room) got
        # misread the same way, registering the WHOLE community room as a
        # 1:1 ghost chat with that one follower. Every post made in the
        # room after that -- a real, public community post with many other
        # followers -- went out ONLY as a private ChatMessage to that single
        # follower instead, confirmed live against a real poa.st account.
        repository = request.app.state.repository
        already_known = (
            await repository.get_remote_actor_room_by_room_id(room_id) is not None
            or await repository.get_local_actor_by_room_id(room_id) is not None
            or await repository.is_ghost_dm_room(room_id)
            or await repository.is_ghost_chat_room(room_id)
            or await repository.get_peertube_channel_by_room_id(room_id) is not None
            or await repository.get_channel_room_by_room_id(room_id) is not None
            or await repository.get_lemmy_community_room_by_room_id(room_id) is not None
            or await repository.get_lemmy_community_by_room_id(room_id) is not None
            # Same bug class, same reasoning, for a Group room (mirrored or
            # owned) -- a new follower's ghost is invited into it for the
            # exact same "let it be pilled" reason.
            or await repository.get_group_room_by_room_id(room_id) is not None
            or await repository.get_group_by_room_id(room_id) is not None
        )
        if not already_known:
            inviter = event.get("sender", "")
            actor_record = await resolve_acting_identity(request, sender=inviter, room_id=room_id)
            # A matrix-only inviter's identity from an earlier tier is
            # unused: no new Chat under it.
            if actor_record is None or await is_matrix_only(config, repository, inviter):
                logger.info(
                    "Ignoring invite for ghost %s into %s from %s -- no linked profile",
                    invited_user, room_id, inviter,
                )
                return True  # handled -- deliberately not joining
            ghost_profile = await repository.get_ghost_profile_by_mxid(invited_user)
            if ghost_profile is not None:
                await repository.register_ghost_chat_room(
                    ghost_profile.actor_id, inviter, room_id, local_username=actor_record.username
                )

    try:
        await request.app.state.synapse.join_room(room_id, as_user_id=invited_user)
    except SynapseError:
        logger.warning("Failed to accept invite for %s into %s", invited_user, room_id, exc_info=True)
        return True

    if invited_user == bot_mxid:
        # With bot encryption on (bridge.e2ee), an encrypted room works fine for the bot.
        is_encrypted = getattr(request.app.state, "e2ee", None) is None and await warn_if_encrypted(
            request, room_id, bot_mxid
        )
        inviter = event.get("sender", "")
        if not is_encrypted and _is_fresh_dm_invite(
            config, content, invited_user=bot_mxid, inviter=inviter,
            granted_full=await _third_party_tier(request, inviter) == "full",
        ):
            await _welcome_dm_invite(request, room_id=room_id, inviter=inviter)
    return True


async def _third_party_tier(request: Request, mxid: str) -> str | None:
    """The tier (``"full"``/``"shadow"``/``"matrix-only"``) a user of ANOTHER homeserver may
    use the bridge with right now, from their mxid or homeserver grant
    (never a room grant, same as the command gate), or None: no grant, a
    ban, third-party access off, or a local user (who needs no grant)."""
    config = request.app.state.config
    server = homeserver_of(mxid)
    if not server or is_local_homeserver(config, server):
        return None
    if not getattr(config.bridge, "third_party_access", False):
        return None
    return await resolve_third_party_tier(request.app.state.repository, mxid=mxid, homeserver=server)


async def _accept_domain_bot_invite(request: Request, event: dict, *, domain_bot: str) -> None:
    """An additional domain's own bot (see ``bridge.domain_bots``) invited
    somewhere. It joins for its own domain's users only and declines anyone
    else. Its users: that domain's homeserver users, and users of other
    homeservers whose identities live on that domain (their grant names it)
    and whose grant still lets them use the bridge. Where the primary bot
    isn't also in the room, the room becomes the domain bot's (everything
    the bridge does there as the bot, it does as this one), and a fresh DM
    gets the same welcome the primary bot gives.

    An invite from the bridge itself (the primary bot, another of its bots,
    or one of its ghosts) is ``bridge.inviting`` bringing the domain bot in
    to invite its users: joined silently, never recorded as its room and
    never welcomed. A room it is already joined to is never left."""
    config = request.app.state.config
    synapse = request.app.state.synapse
    room_id = event.get("room_id", "")
    inviter = event.get("sender", "")
    if _is_bridge_sender(config, inviter):
        try:
            await synapse.join_room(room_id, as_user_id=domain_bot)
        except SynapseError:
            logger.info("Could not join %s into %s on the bridge's invite", domain_bot, room_id, exc_info=True)
        return
    # Its homeserver's users need no grant; anyone else's way here is their
    # grant's domain, so that grant must still let them in (not banned).
    tier: str | None = None
    is_ours = domain_bot_for_user(config, inviter) == domain_bot
    if not is_ours and identity_bot_for_user(config, inviter) == domain_bot:
        tier = await _third_party_tier(request, inviter)
        is_ours = tier is not None
    if not is_ours:
        if await _is_joined(synapse, room_id, domain_bot):
            return  # already joined (the bridge brought it in): never leave
        logger.info("Declining invite for %s into %s from %s, not one of its users", domain_bot, room_id, inviter)
        try:
            await synapse.leave_room(room_id, as_user_id=domain_bot)
        except SynapseError:
            logger.warning("Failed to decline invite for %s into %s", domain_bot, room_id, exc_info=True)
        return

    shared = await primary_is_joined(synapse, room_id, primary_bot(config))
    if not shared:
        synapse.note_bot_room(room_id, domain_bot)
    try:
        await synapse.join_room(room_id, as_user_id=domain_bot)
    except SynapseError:
        logger.warning("Failed to accept invite for %s into %s", domain_bot, room_id, exc_info=True)
        if not shared:
            synapse.forget_bot_room(room_id)
        return
    if shared:
        return  # the primary bot answers there, as before
    is_encrypted = await warn_if_encrypted(request, room_id, domain_bot)
    content = event.get("content") or {}
    if not is_encrypted and _is_fresh_dm_invite(
        config, content, invited_user=domain_bot, inviter=inviter, server_name=domain_bot.partition(":")[2],
        granted_full=tier == "full",
    ):
        await _welcome_dm_invite(request, room_id=room_id, inviter=inviter)


def _is_bridge_sender(config, mxid: str) -> bool:
    """The primary bot, another of this bridge's bots, or one of its ghosts."""
    return is_own_bot(mxid, config) or (
        mxid.startswith(f"@{config.appservice.user_prefix}") and mxid.endswith(f":{config.synapse.server_name}")
    )


async def _is_joined(synapse, room_id: str, user: str) -> bool:
    try:
        member = await synapse.get_room_state(room_id, "m.room.member", user, as_user_id=user)
    except SynapseError:
        return False
    return (member or {}).get("membership") == "join"


def _is_fresh_dm_invite(
    config, content: dict, *, invited_user: str, inviter: str, server_name: str | None = None,
    granted_full: bool = False,
) -> bool:
    """Whether this invite for ``invited_user`` looks like a real Matrix
    user on this homeserver starting a fresh 1:1 DM directly with them --
    as opposed to a room the bridge's OWN code created and invited them
    into itself (a Profile Room/Remote User Room, whose ``invite=[...,
    bot_mxid]`` also generates a genuine invite event for the bot, sent by
    a ghost or local actor, both of which are equally homeserver-local
    mxids and so wouldn't otherwise be told apart from a real human's).
    ``is_direct`` -- set on the invite's own membership content by every
    mainstream client (Element included) when a room is created as a DM --
    already rules out the bridge's own room-creation calls, which never set
    it; checking the inviter isn't one of our own ghosts/the bot itself
    (who could in principle send an invite with is_direct set, e.g. via a
    client acting AS a ghost, which never legitimately happens) is on top
    of that as a belt-and-suspenders check."""
    if content.get("is_direct") is not True:
        return False
    if ":" not in inviter:
        return False
    if (
        inviter == invited_user
        or is_own_bot(inviter, config)
        or inviter.startswith(f"@{config.appservice.user_prefix}")
        or is_foreign_bridge_user(inviter, config)
    ):
        # Not just our own ghosts/bot -- a SIBLING bridge's own ghost
        # sending an is_direct invite (e.g. acting as a ghost via some
        # client) would otherwise pass the same-homeserver check below and
        # be mistaken for a genuine human starting a Matrix-native DM.
        return False
    inviter_server = inviter.split(":", 1)[1]
    # A domain bot's DM is for its own server name's users (already checked
    # by its caller); the primary bot's for users of any local server name.
    # A user of another homeserver with a full grant (``granted_full``,
    # worked out by the caller) is welcomed by either, like a local user:
    # the welcome points at ";create profile", which a shadow grant can't
    # run, so shadow-tier users get none.
    if granted_full:
        return True
    return inviter_server == server_name if server_name else is_local_homeserver(config, inviter_server)


async def _welcome_dm_invite(request: Request, *, room_id: str, inviter: str) -> None:
    """First message the bot sends into a fresh Matrix-native DM someone on
    this homeserver starts with it directly -- introduces itself and what
    to do next, since otherwise joining leaves the room looking silent
    until they already know to tag it with a command."""
    config = request.app.state.config
    bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    repository = request.app.state.repository
    actor_record = await repository.get_local_actor_by_matrix_id(inviter)

    intro = (
        "Hi, I'm the fediverse bridge! I connect this homeserver to the fediverse (Mastodon, "
        "Pleroma, Akkoma, Misskey, and more), so you can post, follow, and interact with fediverse "
        "accounts right from Matrix."
    )
    if actor_record is None:
        next_steps = (
            f'You don\'t have a fediverse profile yet -- use "{_COMMAND_PREFIX}create profile" to set one up '
            "and get started."
        )
        next_steps_html = (
            f"<p>You don't have a fediverse profile yet -- use <code>{html.escape(_COMMAND_PREFIX)}create "
            "profile</code> to set one up and get started.</p>"
        )
    elif not actor_record.room_id:
        # A previously `unlink profile`d identity -- the actor record (and
        # so its fediverse identity/followers/following/keys) is still
        # very much alive, just with no Matrix room currently attached to
        # it (matrix_to_room_link on an empty room_id would otherwise
        # produce a broken matrix.to link here).
        next_steps = (
            "You already have a fediverse profile, but don't have a Matrix room linked to it -- use "
            f'"{_COMMAND_PREFIX}create profile" to make a new one (this reuses your existing fediverse '
            "identity, followers and all -- it won't create a second one)."
        )
        next_steps_html = (
            "<p>You already have a fediverse profile, but don't have a Matrix room linked to it -- use "
            f"<code>{html.escape(_COMMAND_PREFIX)}create profile</code> to make a new one (this reuses your "
            "existing fediverse identity, followers and all -- it won't create a second one).</p>"
        )
    else:
        profile_link = matrix_to_room_link(actor_record.room_id)
        next_steps = (
            "You already have a fediverse profile. Here's what you can do next:\n"
            f"- Post in your profile room ({profile_link}) to publish to the fediverse.\n"
            f'- Use "{_COMMAND_PREFIX}follow @user@instance.org" to follow people.\n'
            f'- Use "{_COMMAND_PREFIX}import <url>" to pull in a post to interact with without following.\n'
            f'- Use "{_COMMAND_PREFIX}help" for more.'
        )
        # "profile room" has to sit OUTSIDE the <a> -- a matrix.to room link
        # like this renders as a pill in most clients (Element included),
        # which overrides whatever text is inside the tag with the target
        # room's own name, same as bridge.membership._welcome_to_profile_room's
        # identical "Fediverse space" link -- unlike that one, there's no
        # single fixed name to put inside that would always match (a
        # profile room's name is whatever the user chose), so it's kept
        # parenthetical instead, matching the plain-text body above.
        profile_pill_html = f'<a href="{html.escape(profile_link, quote=True)}">link</a>'
        next_steps_html = (
            "<p>You already have a fediverse profile. Here's what you can do next:</p><ul>"
            f"<li>Post in your profile room ({profile_pill_html}) to publish to the fediverse.</li>"
            f"<li>Use <code>{html.escape(_COMMAND_PREFIX)}follow @user@instance.org</code> to follow people.</li>"
            f"<li>Use <code>{html.escape(_COMMAND_PREFIX)}import &lt;url&gt;</code> to pull in a post to "
            "interact with without following.</li>"
            f"<li>Use <code>{html.escape(_COMMAND_PREFIX)}help</code> for more.</li>"
            "</ul>"
        )

    body = f"{intro}\n\n{next_steps}"
    formatted_body = f"<p>{html.escape(intro)}</p>{next_steps_html}"
    try:
        await request.app.state.synapse.send_message_event(
            room_id,
            {"msgtype": "m.text", "body": body, "format": "org.matrix.custom.html", "formatted_body": formatted_body},
            as_user_id=bot_mxid,
        )
    except SynapseError:
        logger.info("Could not send DM-invite welcome to %s", room_id, exc_info=True)


async def _resolve_ghost_room_inviter(request: Request, room_id: str, *, knocker: str) -> str | None:
    """The DM/Chat-room counterpart of ``resolve_old_remote_actor_room`` --
    returns the ghost mxid that should do the inviting if ``room_id`` is (or
    once was) a ghost DM or Chat room whose intended local user is
    ``knocker``, else None. Tries the current DB reverse-lookup first (fast
    path for a still-current room), falling back to
    ``resolve_old_ghost_room_owner``'s state-based recovery for an old,
    already-replaced one."""
    repository = request.app.state.repository
    actor_id = await repository.get_ghost_dm_room_actor_id(room_id)
    matrix_user_id = await repository.get_ghost_dm_room_matrix_user_id(room_id) if actor_id else None
    if actor_id is None:
        actor_id = await repository.get_ghost_chat_room_actor_id(room_id)
        matrix_user_id = await repository.get_ghost_chat_room_matrix_user_id(room_id) if actor_id else None
    if actor_id is None:
        resolved = await resolve_old_ghost_room_owner(request, room_id)
        if resolved is None:
            return None
        actor_id, matrix_user_id = resolved
    if matrix_user_id != knocker:
        return None  # this ghost room was intended for someone else
    ghost_profile = await repository.get_ghost_profile(actor_id)
    if ghost_profile is None or not ghost_profile.mxid:
        return None
    return ghost_profile.mxid


async def maybe_handle_knock(request: Request, event: dict) -> bool:
    """Returns True if this event was a human user knocking on a room the
    bridge manages (handled -- see module docstring). Accepted by inviting
    them, using the same self-service rules as the ``rejoin`` command: their
    own linked Profile Room (current or past), any Remote User Room
    (including a REPLACED one, current or past -- see
    ``resolve_old_remote_actor_room``), or their own ghost DM/Chat room with
    a given fediverse account (current or past -- see
    ``_resolve_ghost_room_inviter``/``resolve_old_ghost_room_owner``; a
    knock from anyone other than that room's intended local user is left
    untouched, since a DM/Chat room isn't a shared space like the other two
    kinds). Anything else is left untouched (no admin override here; a
    knock is always the knocker acting for themselves). A knocker from
    another homeserver is only auto-accepted if ``bridge.accept_federated_knocks``
    is on (everyone) or they/their homeserver have their own ``;allow``
    grant (mxid or homeserver tier, not a room grant -- see the inline
    comment below). Deliberately does NOT also establish an AP Follow -- see
    ``rejoin``'s identical reasoning,
    following only ever happens via the explicit ``follow`` command now."""
    if event.get("type") != "m.room.member":
        return False
    content = event.get("content") or {}
    if content.get("membership") != "knock":
        return False

    room_id = event.get("room_id", "")
    knocker = event.get("state_key", "")
    if not room_id or not knocker:
        return False

    config = request.app.state.config
    bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    if (
        is_own_bot(knocker, config)
        or knocker.startswith(f"@{config.appservice.user_prefix}")
        or is_foreign_bridge_user(knocker, config)
    ):
        return False  # our own bot/ghosts -- or a sibling bridge's own ghost -- never knock

    repository = request.app.state.repository
    knocker_server = knocker.partition(":")[2]
    if not is_local_homeserver(config, knocker_server) and not config.bridge.accept_federated_knocks:
        # A knocker from ANOTHER homeserver: mirrored posts are public
        # fediverse content, but who gets auto-admitted into this server's
        # rooms is this server's call -- so federated knocks are ignored
        # (not rejected; someone already inside can still invite them
        # manually) unless bridge.accept_federated_knocks opts in wholesale,
        # or this specific knocker (or their whole homeserver) has their own
        # ;allow grant -- room_id="" so a room-scoped grant never counts,
        # matching the command-dispatch gate's own reasoning: a room grant
        # covers passive content FROM that room, not an action (like this)
        # that hands them membership they could use anywhere.
        # Any tier counts, matrix-only included: it is room access.
        tier = await resolve_third_party_tier(repository, mxid=knocker, homeserver=knocker_server, room_id="")
        if tier is None:
            return False

    remote_room = await resolve_old_remote_actor_room(request, room_id)
    direct = False
    if remote_room is not None:
        as_user_id = remote_room.ghost_user_id
    elif await repository.get_profile_room_owner(room_id) == knocker:
        as_user_id = bot_mxid
    else:
        as_user_id = await _resolve_ghost_room_inviter(request, room_id, knocker=knocker)
        if as_user_id is None:
            return False  # not a room the bridge manages for this specific knocker
        direct = True  # a DM/Chat room: its ghost always invites

    try:
        if direct:
            await request.app.state.synapse.invite_user(room_id, knocker, as_user_id=as_user_id)
        else:
            await invite_into_bridge_room(request.app, room_id, knocker, as_user_id)
    except SynapseError:
        logger.warning("Could not invite knocking user %s into %s", knocker, room_id, exc_info=True)
    return True


async def accept_pending_knocks_for_allow_grant(
    request: Request, *, mxid: str = "", homeserver: str = ""
) -> int:
    """Called right after a fresh ``;allow mxid``/``;allow homeserver``
    grant is recorded, to retroactively accept any knock on a Remote User
    Room (a ghost's own fediverse-actor room) that arrived BEFORE the
    grant existed. ``maybe_handle_knock``'s federated-knock gate silently
    ignores a knock it can't yet vouch for -- unlike a fresh knock, that
    ignored one never re-fires on its own once the grant shows up, so
    without this it would sit stuck forever even though the exact same
    knock arriving a moment later would have been auto-accepted.

    Pass exactly one of ``mxid`` (right after an ``mxid`` grant) or
    ``homeserver`` (right after a ``homeserver`` grant, which can unblock
    several different pending knockers on that domain at once). Returns
    how many knocks were accepted."""
    config = request.app.state.config
    synapse = request.app.state.synapse
    bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    accepted = 0
    for room_id in await request.app.state.repository.list_all_remote_actor_room_ids():
        try:
            state_events = await synapse.get_full_room_state(room_id, as_user_id=bot_mxid)
        except SynapseError:
            continue
        for member_event in state_events:
            if member_event.get("type") != "m.room.member":
                continue
            if (member_event.get("content") or {}).get("membership") != "knock":
                continue
            knocker = member_event.get("state_key", "")
            if not knocker:
                continue
            if mxid and knocker != mxid:
                continue
            if homeserver and knocker.partition(":")[2] != homeserver:
                continue
            remote_room = await resolve_old_remote_actor_room(request, room_id)
            if remote_room is None:
                continue
            try:
                await invite_into_bridge_room(request.app, room_id, knocker, remote_room.ghost_user_id)
                accepted += 1
            except SynapseError:
                logger.warning(
                    "Could not retroactively accept pending knock from %s in %s", knocker, room_id, exc_info=True
                )
    return accepted


async def maybe_handle_join(request: Request, event: dict) -> bool:
    """Returns True if this event was a human user joining a room the bridge
    manages for them -- their own linked Profile Room (current or a past one
    they've since moved on from), their Notifications room, a Remote User
    Room, or a ghost DM room (``bridge.note_mirroring.mirror_direct_message``)
    -- handled by adding it to their personal Fediverse space (see
    ``bridge.spaces``), creating that space for them first if this is their
    first bridge-managed room, plus a one-off orientation notice for the
    Profile/Remote User/DM cases (see module docstring; a DM room's is
    specifically about how replying vs. not changes where a message goes --
    see ``_welcome_to_dm_room``). The Notifications room gets its own
    separate welcome the moment it's first created (``welcome_new_user``/
    ``ensure_bot_dm_invite``), not here, so this doesn't repeat it."""
    if event.get("type") != "m.room.member":
        return False
    content = event.get("content") or {}
    if content.get("membership") != "join":
        return False
    prev_content = (event.get("unsigned") or {}).get("prev_content") or {}
    if prev_content.get("membership") == "join":
        # An in-room profile update (avatar_url/displayname), not an actual
        # join -- Matrix reuses m.room.member's own "join" membership value
        # for both, since a per-room profile snapshot lives on the same
        # event. Without this check, changing your avatar in your own
        # Profile Room re-triggered the whole first-join flow (space
        # add, "Welcome to the fediverse!" notice, etc.) every time --
        # confirmed live 2026-08-16.
        return False

    room_id = event.get("room_id", "")
    joined_user = event.get("state_key", "")
    if not room_id or not joined_user:
        return False

    config = request.app.state.config
    if (
        is_own_bot(joined_user, config)
        or joined_user.startswith(f"@{config.appservice.user_prefix}")
        or is_foreign_bridge_user(joined_user, config)
    ):
        return False  # our own bot/ghosts -- or a sibling bridge's own ghost -- joining isn't meaningful here

    repository = request.app.state.repository
    remote_room = await resolve_old_remote_actor_room(request, room_id)
    is_profile_room = await repository.get_profile_room_owner(room_id) == joined_user
    dm_room_actor_id = await repository.get_ghost_dm_room_actor_id(room_id)
    channel_room = await repository.get_channel_room_by_room_id(room_id)
    community_room = await repository.get_lemmy_community_room_by_room_id(room_id)
    group_room = await repository.get_group_room_by_room_id(room_id)
    is_notification_room = joined_user in await repository.get_bot_dm_room_owners(room_id)
    # A guild's own Space -- distinct from a Channel room (below), which
    # already resolves its guild via channel_room.guild_actor_id. Neither
    # kind was in this gate at all before the guild-invite-code auto-join
    # feature (see below): joining a guild's Space specifically used to
    # just fall straight through this whole function as unhandled.
    guild_space_actor_id = await repository.get_guild_by_space_room_id(room_id)
    if (
        remote_room is None and not is_profile_room and dm_room_actor_id is None
        and channel_room is None and not is_notification_room and guild_space_actor_id is None
        and community_room is None and group_room is None
    ):
        return False  # not a room the bridge manages for this specific user

    # A Channel room (or a guild's own Space) belongs to its GUILD's own
    # Space tree, not the joining user's personal Fediverse space -- see
    # bridge.spaces.ensure_guild_space's docstring. The Space itself needs
    # no add_*_to_space call at all here: it's already the top of its own
    # tree, not a child of anything.
    if channel_room is not None:
        await add_channel_room_to_guild_space(
            request, guild_actor_id=channel_room.guild_actor_id, child_room_id=room_id
        )
    elif guild_space_actor_id is not None:
        pass
    elif is_profile_room:
        await add_room_to_space(
            request, matrix_user_id=joined_user, child_room_id=room_id, order=PROFILE_ROOM_SPACE_ORDER
        )
    elif is_notification_room:
        await add_room_to_space(
            request, matrix_user_id=joined_user, child_room_id=room_id, order=NOTIFICATIONS_ROOM_SPACE_ORDER
        )
    else:
        await add_room_to_space(request, matrix_user_id=joined_user, child_room_id=room_id)

    # Joining a guild's Space OR any one of its Channel rooms both count --
    # a user might land directly in a specific channel (e.g. following a
    # shared room link) without ever separately "joining the Space" as
    # its own event, per Matrix's restricted-join mechanics (see
    # bridge.channel_bridge.ensure_channel_room). Backgrounded, same
    # "don't block AS-transaction processing on a slow network round trip"
    # reasoning as the backfill trigger right below -- send_guild_join_follow
    # involves a real WebFinger lookup, actor fetch, and signed delivery.
    auto_join_guild_actor_id = (
        channel_room.guild_actor_id if channel_room is not None else guild_space_actor_id
    )
    # A matrix-only user is in the room, nothing more: no guild join under
    # an identity from an earlier tier, no "you aren't following" nudge.
    matrix_only = await is_matrix_only(request.app.state.config, repository, joined_user)
    if auto_join_guild_actor_id is not None and not matrix_only:
        task = asyncio.get_running_loop().create_task(
            handle_guild_auto_join(request, guild_actor_id=auto_join_guild_actor_id, matrix_user_id=joined_user)
        )
        _RUNNING_GUILD_AUTO_JOINS.add(task)
        task.add_done_callback(_RUNNING_GUILD_AUTO_JOINS.discard)

    if remote_room is not None:
        if not matrix_only:
            await _notify_if_not_following(request, room_id=room_id, joined_user=joined_user, remote_room=remote_room)
        if remote_room.pending_backfill:
            # Only ever True for the room's first-ever join, and only when
            # that room was created because nobody on the server had
            # followed this actor before (see
            # bridge.commands._establish_remote_follow) -- consumed here,
            # before starting the backfill itself, so a redelivered/
            # duplicate join event (or two people racing to join near-
            # simultaneously) can never trigger it twice.
            await repository.mark_backfill_pending_done(room_id)
            config = request.app.state.config
            task = asyncio.get_running_loop().create_task(
                _run_auto_backfill(
                    request, room_id=room_id, remote_room=remote_room,
                    count=config.bridge.backfill_default_count,
                )
            )
            _RUNNING_BACKFILLS.add(task)
            task.add_done_callback(_RUNNING_BACKFILLS.discard)
    elif community_room is not None:
        if community_room.pending_backfill:
            # Same one-time consume-before-starting reasoning as
            # remote_room.pending_backfill above.
            await repository.mark_lemmy_community_backfill_pending_done(room_id)
            config = request.app.state.config
            task = asyncio.get_running_loop().create_task(
                _run_community_auto_backfill(
                    request, room_id=room_id, community_room=community_room,
                    count=config.bridge.backfill_default_count,
                )
            )
            _RUNNING_BACKFILLS.add(task)
            task.add_done_callback(_RUNNING_BACKFILLS.discard)
    elif group_room is not None:
        if group_room.pending_backfill:
            # Same one-time consume-before-starting reasoning as
            # remote_room.pending_backfill above.
            await repository.mark_group_room_backfill_pending_done(room_id)
            config = request.app.state.config
            task = asyncio.get_running_loop().create_task(
                _run_group_auto_backfill(
                    request, room_id=room_id, group_room=group_room,
                    count=config.bridge.backfill_default_count,
                )
            )
            _RUNNING_BACKFILLS.add(task)
            task.add_done_callback(_RUNNING_BACKFILLS.discard)
    elif is_profile_room:
        actor_record = await repository.get_local_actor_by_matrix_id(joined_user)
        if actor_record is not None and actor_record.room_id == room_id:
            await _welcome_to_profile_room(request, room_id=room_id, joined_user=joined_user)
    elif dm_room_actor_id is not None:
        await _welcome_to_dm_room(request, room_id=room_id, remote_actor_id=dm_room_actor_id)
    return True


async def _welcome_to_dm_room(request: Request, *, room_id: str, remote_actor_id: str) -> None:
    """First-join orientation for a ghost DM room
    (``bridge.note_mirroring.mirror_direct_message``) -- explains the one
    thing about it that isn't obvious from the room itself: a message sent
    at the room's own root (not a reply to anything already in it) starts
    a brand new, separate DM with the other party, rather than continuing
    whatever's already there (see ``bridge.reply_bridge``'s identical
    reasoning for why -- there's no thread list here the way a real client
    has, so a root-level message has to mean something on its own). Reply
    directly to a message already in the room instead to keep sending in
    that same conversation thread."""
    config = request.app.state.config
    bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    repository = request.app.state.repository
    profile = await repository.get_ghost_profile(remote_actor_id)
    handle = (profile.handle if profile else None) or remote_actor_id
    actor_html = (
        await notification_actor_html(request, mxid=profile.mxid, handle=handle, display_name=profile.display_name)
        if profile and profile.mxid else html.escape(handle)
    )

    body = (
        f"This is your direct-message room with {handle} over the fediverse.\n\n"
        "A couple of things to know:\n"
        "- A message you send here that isn't a reply starts a brand new DM thread with them.\n"
        "- To continue an existing conversation instead, reply directly to one of its messages."
    )
    formatted_body = (
        f"<p>This is your direct-message room with {actor_html} over the "
        "fediverse.</p><p>A couple of things to know:</p><ul>"
        "<li>A message you send here that isn't a reply starts a brand new DM thread "
        "with them.</li>"
        "<li>To continue an existing conversation instead, reply directly to one of its messages.</li>"
        "</ul>"
    )
    try:
        await request.app.state.synapse.send_message_event(
            room_id,
            {
                "msgtype": "m.text", "body": body, "format": "org.matrix.custom.html",
                "formatted_body": formatted_body,
            },
            as_user_id=bot_mxid,
        )
    except SynapseError:
        logger.info("Could not send DM room welcome to %s", room_id, exc_info=True)


async def _notify_if_not_following(
    request: Request, *, room_id: str, joined_user: str, remote_room: RemoteActorRoom
) -> None:
    """Remind ``joined_user`` that being in this Remote User Room doesn't by
    itself mean they're following its account -- neither knocking,
    ``rejoin``, nor just landing here via a matrix.to link (e.g. from a
    reposted post someone else's room mirrored) establishes an AP Follow
    anymore (see ``bridge.commands._ensure_following``'s docstring), so
    without this they could easily assume they're following someone they
    never actually asked to. A no-op if they already are (whether from
    before, or because this join followed a `follow` command that already
    ran in the same breath). Best-effort, like every other notice here."""
    repository = request.app.state.repository
    actor_record = await repository.get_local_actor_by_matrix_id(joined_user)
    if actor_record is not None and await repository.is_following(actor_record.username, remote_room.actor_id):
        return

    config = request.app.state.config
    bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    # Not derived from remote_room.actor_id's own URL -- see
    # bridge.commands._handle_list_following's identical fix/reasoning.
    actual_handle, _display_name, _mxid = await resolve_actor_matrix_identity(request, remote_room.actor_id)
    handle = remote_room.display_name or actual_handle
    synapse = request.app.state.synapse

    # Tag the joiner by name at the front -- a Remote User Room is shared,
    # so without this, whichever of several local users happens to read
    # this notice has no way to tell it's actually addressed to them and
    # not whoever else is also in the room.
    try:
        joined_profile = await synapse.get_profile(joined_user)
    except SynapseError:
        joined_profile = {}
    joined_pill = await notification_actor_html(
        request, mxid=joined_user, handle=joined_user, display_name=joined_profile.get("displayname"),
    )
    plain_body = (
        f"{joined_user}: You're not currently following {handle} -- use \"{_COMMAND_PREFIX}follow\" "
        "here to follow them. Until you do, their new posts "
        "may not show up in this room."
    )
    formatted_body = (
        f"{joined_pill}: You're not currently following <strong>{html.escape(handle)}</strong> -- use "
        f'"{html.escape(_COMMAND_PREFIX)}follow" here to follow them. Until you do, their new posts '
        "may not show up in this room."
    )
    try:
        await synapse.send_message_event(
            room_id,
            {
                "msgtype": "m.notice",
                "body": plain_body,
                "format": "org.matrix.custom.html",
                "formatted_body": formatted_body,
            },
            as_user_id=bot_mxid,
        )
    except SynapseError:
        logger.info("Could not send not-following notice to %s", room_id, exc_info=True)


async def _welcome_to_profile_room(request: Request, *, room_id: str, joined_user: str) -> None:
    """Welcome message for joining your own CURRENT linked Profile Room
    (never a past one -- rejoining an old, already-replaced room isn't a
    "welcome to the fediverse" moment).

    Sent as an ordinary ``m.text`` message, not ``m.notice`` -- someone's
    first message in their brand new fediverse room should stand out, not
    get muted into whatever quieter styling (or, per
    ``.m.rule.suppress_notices``, no notification at all) a client gives
    notices. A bold header plus a real HTML bulleted list, for the same
    "make it stand out and easy to scan" reason, with a plain-text
    ``-``-prefixed fallback for clients that ignore ``formatted_body``."""
    config = request.app.state.config
    bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    repository = request.app.state.repository
    space_room_id = await repository.get_user_space(joined_user)

    from bridge.notifications import NOTIFICATIONS_ROOM_NAME
    from bridge.profile_welcome import Welcome, welcome_content

    content = welcome_content(Welcome(
        place="the fediverse", network="Fediverse", browse="other fediverse instances", prefix=_COMMAND_PREFIX,
        follow_example="@user@example.org", import_example="<post link>",
        notified="new followers, mentions, likes and reposts", notifications_name=NOTIFICATIONS_ROOM_NAME,
        banner_command=True, space_name="Fediverse", space_link=matrix_to_room_link(space_room_id) if space_room_id else "",
    ))
    try:
        await request.app.state.synapse.send_message_event(room_id, as_chat(content), as_user_id=bot_mxid)
    except SynapseError:
        logger.info("Could not send welcome notice to %s", room_id, exc_info=True)


async def maybe_handle_leave(request: Request, event: dict) -> bool:
    """Returns True if this event was a human user leaving/being kicked from a
    Remote User Room, or from another local user's Profile Room they merely
    followed (not their own) -- handled either way (see module docstring for
    the unfollow logic this triggers)."""
    if event.get("type") != "m.room.member":
        return False
    content = event.get("content") or {}
    if content.get("membership") != "leave":
        return False

    room_id = event.get("room_id", "")
    left_user = event.get("state_key", "")
    if not room_id or not left_user:
        return False

    config = request.app.state.config
    if (
        is_own_bot(left_user, config)
        or left_user.startswith(f"@{config.appservice.user_prefix}")
        or is_foreign_bridge_user(left_user, config)
    ):
        return False  # our own bot/ghosts -- or a sibling bridge's own ghost -- leaving isn't meaningful here

    repository = request.app.state.repository
    remote_room = await repository.get_remote_actor_room_by_room_id(room_id)
    if remote_room is None:
        # A Channel room has no per-room follow relationship to undo the
        # way a Remote User Room does -- just remove it from its guild's
        # Space and stop, rather than falling into the unfollow logic below
        # (which only makes sense for a Remote User Room).
        channel_room = await repository.get_channel_room_by_room_id(room_id)
        if channel_room is not None:
            await remove_channel_room_from_guild_space(
                request, guild_actor_id=channel_room.guild_actor_id, child_room_id=room_id
            )
            return True

        # A Profile Room has no per-room follow relationship to undo
        # either -- UNLESS left_user isn't its owner, but a local-to-local
        # follower instead (see bridge.commands._follow_local_actor, which
        # records this exact relationship entirely in-process, with no
        # HTTP Follow/Undo round-trip to ever react to -- this leave IS
        # the only signal there is that it ended). Confirmed live
        # 2026-07-29: without this, that `following` row survived forever
        # and made a repeat ";follow" a permanent dead end (see
        # _follow_local_actor's own re-invite fix for the other half of
        # that same bug). get_profile_room_owner survives a `replace
        # room`, so this also correctly unfollows on leaving an OLD,
        # since-replaced Profile Room they still followed. The owner
        # leaving their OWN (current or past) Profile Room is a separate,
        # unrelated case this doesn't touch -- profile_owner_mxid ==
        # left_user guards against exactly that.
        profile_owner_mxid = await repository.get_profile_room_owner(room_id)
        if profile_owner_mxid is not None and profile_owner_mxid != left_user:
            left_actor_record = await repository.get_local_actor_by_matrix_id(left_user)
            owner_record = await repository.get_local_actor_by_matrix_id(profile_owner_mxid)
            if left_actor_record is not None and owner_record is not None:
                base = config.bridge.public_base_url
                owner_actor_id = actor_url(base, owner_record.username)
                if await repository.is_following(left_actor_record.username, owner_actor_id):
                    await repository.remove_following(left_actor_record.username, owner_actor_id)
                    await repository.remove_follower(
                        owner_record.username, actor_url(base, left_actor_record.username)
                    )
            return True
        return False  # not a Remote User Room, Channel room, or someone else's Profile Room

    # Space removal happens for ANY human leaving a Remote User Room,
    # independent of whether they even had a linked profile/were
    # independently following -- it's about room membership, not follow
    # status. remove_room_from_space has its own (belt-and-suspenders) guard
    # against ever removing a Profile Room, but this path can't reach one
    # anyway since we've already returned False above for anything that
    # isn't a Remote User Room.
    await remove_room_from_space(request, matrix_user_id=left_user, child_room_id=room_id)

    actor_record = await repository.get_local_actor_by_matrix_id(left_user)
    if actor_record is None:
        return True  # no linked profile of their own -- never an independent follower
    if await is_matrix_only(config, repository, left_user):
        return True  # an identity from an earlier tier stays as it is: no Undo goes out

    if await repository.is_following(actor_record.username, remote_room.actor_id):
        await unfollow_remote_actor(request, actor_record, remote_room)
    return True
