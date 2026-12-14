"""Sends the bridge bot's own notices (new follower, mention, repost, like,
...) to a Matrix user via a private 1:1 room with the bot, rather than into
their linked Profile Room.

A Profile Room is knock-joinable and, per its own purpose (it's the room a
local user actually posts their fediverse timeline from), can have other
Matrix users invited into it by its owner. Dropping a "so-and-so mentioned
you" or "X liked your post" notice there means every co-occupant sees a feed
of who's interacting with the owner -- a privacy leak with no fediverse-side
equivalent, since those interactions are genuinely between the owner and the
remote account, not something addressed to the room's whole membership. A DM
with the bot has no such audience.

One DM room per Matrix user, named "Fediverse Notifications" and created
lazily the first time they'd otherwise receive a notification (or, via
``welcome_new_user``, right when they first link/create a profile, so it's
there waiting rather than appearing as a surprise invite later), and reused
after (looked up by ``matrix_user_id`` via ``ActorRepository.get_bot_dm_room``)
rather than a fresh room every time.

Every notification sent into this room -- new follower, mention, repost,
like/reaction -- is an ordinary ``m.text`` message, never ``m.notice``
(which most clients render more quietly, and which Matrix's default push
rules suppress from notifying at all before any other rule gets a say).
Notifications about someone's interaction (``notify_user(kind=...)``) are
sent only while the recipient's preference for that kind is on
(``notify_follows``, ``notify_likes``, ...; ``;set`` or the widget's
Settings > Notifications, all on by default), and tag the recipient in
``m.mentions`` unless they turned off ``notification_mentions``: only
highlighted events reach clients' Notifications panel. That makes a room
set to "Mentions & Keywords" ping for them too; a muted room stays muted,
since a per-room mute is an override rule that wins over the server's
mention rule. System notices (outage recovery, the welcome, command
outcomes) are never tagged.
"""

from __future__ import annotations

import html
import logging
from typing import Any

from fastapi import Request

from bridge.custom_emoji import formatted_name_html
from bridge.domain_bots import bot_for_user
from bridge.identity_settings import NOTIFICATION_KEYS, get_effective_setting
from bridge.room_widget import add_bridge_widget
from bridge.spaces import NOTIFICATIONS_ROOM_SPACE_ORDER, add_room_to_space
from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)

NOTIFICATIONS_ROOM_NAME = "Fediverse Notifications"


async def notification_actor_html(
    request: Request, *, mxid: str, handle: str, display_name: str | None = None
) -> str:
    """Builds the user-pill HTML fragment at the start of every
    notification that names who/what triggered it (new follower, repost,
    reaction, ...) -- shared so all of them look the same.

    A real Matrix user pill (an ``<a href="https://matrix.to/#/{mxid}">``,
    same convention ``bridge.activitypub.sanitize`` already uses for a
    mention inside post content), carrying ``display_name`` (falling back
    to ``handle``) as its inner text -- the project-wide convention for
    every user pill this bridge emits, set by the user (2026-07-03): an
    empty anchor contributes nothing to anything extracting the message's
    TEXT content, which is how Element Web builds desktop-notification
    text, so names silently vanished from notifications (reported live
    via dunst; same incident as ``bridge.note_mirroring.
    actor_html_with_avatar``'s identical change). Confirmed rendering
    correctly on both Element Web and current Element X -- an older
    Element X build's pill-plus-inner-text double-render no longer
    reproduces. Never emit an empty pill anchor. ``handle`` stays as the
    ``title`` attribute (shown on hover) either way. A name with custom
    emoji shows them as images (see ``formatted_name_html``).
    """
    pill_href = html.escape(f"https://matrix.to/#/{mxid}", quote=True)
    pill_title = html.escape(handle, quote=True)
    # Stripped as a ghost's own displayname is (resolve_actor_display_name).
    name = (display_name or "").strip()
    pill_text = (
        await formatted_name_html(
            request.app.state.synapse, mxid, name,
            enabled=request.app.state.config.bridge.use_msc4589_formatted_displayname,
        ) if name else html.escape(handle)
    )
    return f'<a href="{pill_href}" title="{pill_title}">{pill_text}</a>'

_WELCOME_EXPLANATION = (
    "I'll message you here whenever something happens on the fediverse that involves you: new "
    "followers, mentions, likes, and reposts. Stay in this room to keep receiving them."
)
_WELCOME_BODY = f"Fediverse Notifications\n{_WELCOME_EXPLANATION}"
_WELCOME_FORMATTED_BODY = (
    f"<p><strong>Fediverse Notifications</strong></p><p>{html.escape(_WELCOME_EXPLANATION)}</p>"
)


def _bot_mxid(config) -> str:
    return f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"


def can_encrypt(config) -> bool:
    """Whether the bridge can read and send end-to-end encrypted messages
    (``bridge.encryption``, see ``bridge.e2ee``)."""
    return bool(getattr(getattr(config.bridge, "encryption", None), "enabled", False))


async def _discard_room(request: Request, room_id: str, *, matrix_user_id: str, bot_mxid: str) -> None:
    """Withdraw ``matrix_user_id``'s invite to a room the bot just made,
    then leave and forget it. Best-effort: each step is tried on its own."""
    synapse = request.app.state.synapse
    try:
        await synapse.kick_user(room_id, matrix_user_id, as_user_id=bot_mxid)
    except SynapseError:
        logger.debug("Could not withdraw the invite to %s", room_id, exc_info=True)
    try:
        await synapse.leave_room(room_id, as_user_id=bot_mxid)
        await synapse.forget_room(room_id, as_user_id=bot_mxid)
    except SynapseError:
        logger.info("Could not leave and forget %s", room_id, exc_info=True)


async def create_notifications_room(
    request: Request, *, matrix_user_id: str, bot_mxid: str, predecessor: dict[str, str] | None = None
) -> str:
    """Create ``matrix_user_id``'s Notifications room as ``bot_mxid``,
    inviting them. With ``bridge.notifications_room_as_dm`` it is a direct
    message (a DM invite, trusted_private_chat); otherwise an ordinary
    private room. A homeserver can force encryption on new DMs: if this DM
    came out encrypted and the bridge can't encrypt, it is discarded and an
    ordinary room made instead. Shared by ``ensure_bot_dm_room`` and
    ``;replace``. Raises ``SynapseError`` if no room could be made."""
    from bridge.note_mirroring import room_is_encrypted

    config = request.app.state.config
    synapse = request.app.state.synapse

    async def _create(as_dm: bool) -> str:
        return await synapse.create_room(
            as_user_id=bot_mxid,
            name=NOTIFICATIONS_ROOM_NAME,
            invite=[matrix_user_id],
            is_direct=as_dm,
            preset="trusted_private_chat" if as_dm else "private_chat",
            avatar_mxc=config.appservice.bot_avatar_mxc,
            predecessor=predecessor,
        )

    as_dm = config.bridge.notifications_room_as_dm
    room_id = await _create(as_dm)
    if as_dm and not can_encrypt(config) and await room_is_encrypted(request, room_id, bot_mxid):
        logger.info(
            "Notifications DM %s for %s came out encrypted; making an unencrypted room instead",
            room_id, matrix_user_id,
        )
        await _discard_room(request, room_id, matrix_user_id=matrix_user_id, bot_mxid=bot_mxid)
        room_id = await _create(False)
    return room_id


async def ensure_bot_dm_room(request: Request, *, matrix_user_id: str) -> str | None:
    """Get-or-create the bot's 1:1 DM room with ``matrix_user_id``, inviting
    them into it if this is the first time the bot has ever notified them.
    Added to their personal Fediverse space (``bridge.spaces``) pinned above
    every unordered room there (see ``NOTIFICATIONS_ROOM_SPACE_ORDER``) --
    same belt-and-suspenders reasoning as a Profile Room's own creation-time
    call, on top of ``bridge.membership.maybe_handle_join``'s reactive one
    for whenever ``matrix_user_id`` actually joins. Returns the room ID, or
    None if creation failed outright -- best-effort, same as the rest of
    the bridge's room bookkeeping."""
    repository = request.app.state.repository
    existing = await repository.get_bot_dm_room(matrix_user_id)
    if existing is not None:
        return existing

    config = request.app.state.config
    # Users whose identities live on an additional domain with its own bot
    # (its homeserver's users, and third parties whose grant names it) get
    # theirs from that bot.
    bot_mxid = bot_for_user(config, matrix_user_id)
    try:
        room_id = await create_notifications_room(request, matrix_user_id=matrix_user_id, bot_mxid=bot_mxid)
    except SynapseError:
        logger.warning("Could not create DM room with %s", matrix_user_id, exc_info=True)
        return None

    if bot_mxid != _bot_mxid(config):
        request.app.state.synapse.note_bot_room(room_id, bot_mxid)
    await repository.register_bot_dm_room(matrix_user_id, room_id)
    await add_bridge_widget(request, room_id=room_id, owner=matrix_user_id)
    await add_room_to_space(
        request, matrix_user_id=matrix_user_id, child_room_id=room_id, order=NOTIFICATIONS_ROOM_SPACE_ORDER
    )
    return room_id


async def ensure_bot_dm_invite(request: Request, *, matrix_user_id: str) -> str | None:
    """Get-or-create the bot's DM room with ``matrix_user_id`` (see
    ``ensure_bot_dm_room``) AND make sure they're actually (re-)invited
    into it -- unlike ``ensure_bot_dm_room`` alone, which only ever invites
    the very first time the room is created and is a silent no-op on every
    later call even if the user has since left (or was never actually
    joined at all). Needed for ``create profile``/``link profile``
    reattaching a previously ``unlink profile``d identity: that path skips
    ``welcome_new_user`` (which already handles the brand-new-identity
    case) since it'd otherwise repeat its whole intro text, but its own
    Profile Room welcome message unconditionally claims "I've also invited
    you to a Fediverse Notifications DM" regardless -- this is what makes
    that actually true even then. Swallows an "already in the room" error,
    same as every other best-effort re-invite in this bridge."""
    room_id = await ensure_bot_dm_room(request, matrix_user_id=matrix_user_id)
    if room_id is None:
        return None
    config = request.app.state.config
    try:
        await request.app.state.synapse.invite_user(room_id, matrix_user_id, as_user_id=_bot_mxid(config))
    except SynapseError as exc:
        if exc.errcode != "M_FORBIDDEN":
            logger.warning(
                "Could not invite %s to their notifications room %s", matrix_user_id, room_id, exc_info=True
            )
    return room_id


async def notification_preference(repository: Any, matrix_user_id: str, key: str) -> bool:
    """One of the user's notification preferences (``notification_mentions``
    or a ``notify_*`` kind), read from their main (active) identity, the one
    ``;set`` changes from the Notifications room and the widget changes.
    The default for a user without one. Also reads the main identity's
    other yes/no preferences (``auto_decrypt_media``)."""
    active = await repository.get_active_local_actor(matrix_user_id)
    if active is None:
        return key in NOTIFICATION_KEYS
    return bool(await get_effective_setting(repository, active.username, "profile", key))


async def notify_user(
    request: Request, *, matrix_user_id: str, content: dict[str, Any], kind: str | None = None
) -> str | None:
    """Send ``content`` (a full Matrix message-event content dict -- the
    caller builds body/formatted_body/etc. exactly as it would for any
    other ``m.room.message``) to ``matrix_user_id`` via the bot's DM room
    with them, creating/inviting into that room first if needed.
    ``kind`` (a ``notify_*`` preference key): this is about someone's
    interaction with the user, so it is dropped while they have that kind
    turned off, and tags them in ``m.mentions`` unless their
    ``notification_mentions`` preference is off (see the module docstring). Returns the sent event's ID, or None
    if the room couldn't be resolved or sending failed (best-effort, never
    meant to block whatever fediverse activity triggered the notification)."""
    repository = request.app.state.repository
    if kind is not None and not await notification_preference(repository, matrix_user_id, kind):
        return None
    room_id = await ensure_bot_dm_room(request, matrix_user_id=matrix_user_id)
    if room_id is None:
        return None

    config = request.app.state.config
    if kind is not None and await notification_preference(repository, matrix_user_id, "notification_mentions"):
        content = {**content, "m.mentions": {"user_ids": [matrix_user_id]}}
    try:
        return await request.app.state.synapse.send_message_event(room_id, content, as_user_id=_bot_mxid(config))
    except SynapseError:
        logger.warning("Could not notify %s in DM room %s", matrix_user_id, room_id, exc_info=True)
        return None


async def welcome_new_user(request: Request, *, matrix_user_id: str) -> None:
    """Invite ``matrix_user_id`` into their Fediverse Notifications DM room
    right away (rather than waiting for the first thing that would actually
    notify them) and explain what it's for -- called once, when they first
    link/create a fediverse profile. Sent as an ordinary ``m.text`` message
    with a bold header, not ``m.notice`` -- this is the first thing they see
    in a brand new room and should stand out, not get muted into whatever
    quieter styling (or no notification at all) a client gives notices.
    Best-effort, same as the rest of the bridge's room bookkeeping."""
    await notify_user(
        request,
        matrix_user_id=matrix_user_id,
        content={
            "msgtype": "m.text",
            "body": _WELCOME_BODY,
            "format": "org.matrix.custom.html",
            "formatted_body": _WELCOME_FORMATTED_BODY,
        },
    )
