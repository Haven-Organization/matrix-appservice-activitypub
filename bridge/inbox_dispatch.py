"""Dispatch logic for verified incoming ActivityPub activities.

Called from ``POST /inbox/{username}`` (or the shared inbox) once the HTTP
signature has been verified. ``username`` is whichever local actor the
activity was addressed to -- an individual user's own linked Profile Room
actor (which receives Follows, Likes, Announces, Undos and Deletes targeting
that user's own posts). Following a fediverse account is done under the
follower's own actor, not some shared bridge identity, so a ``Create`` from
an account someone here follows is mirrored as long as *any* local actor
still follows it (``ActorRepository.is_anyone_following``) -- not tied to
which specific inbox a given delivery happened to arrive at, since more than
one person can independently follow the same account and its server may
send a separate delivery per follower; only the first is actually mirrored
(deduped via the existing federated-event record), the rest are no-ops. A
new Follow (once accepted) posts a notice in the Profile Room and invites a
ghost for the follower into it, so the room's member list doubles as a
human-readable follower list -- the ghost's own join happens via the same
invite-auto-accept path used everywhere else (``bridge.membership``), not
here, so it isn't duplicated. Retried/duplicate Follows are deduped against
the existing follower list first, so this doesn't repeat on every resend.
``Update`` activities (a followed actor changing their name/avatar)
keep the Remote User Room's name and avatar, and the ghost's own Matrix
profile, in sync. A mirrored ``Create``'s attachments are downloaded and
re-uploaded to Synapse, then sent as their own proper Matrix media events
(``m.image``/``m.video``/``m.audio``/``m.file``), not just left as a link
in the text. A ``Create`` that's a reply to anything we already track (a
local user's own post or a followed account's post) is mirrored as a real
Matrix thread reply instead, from a ghost for the replier -- who we may not
follow or have any room for at all. If its ``inReplyTo`` isn't anything we
track directly, ``_resolve_ancestor_chain`` fetches ancestors one at a time
until it either reaches something we do track or gives up: this is what
lets a reply from an account nobody here follows still get bridged (a
followed account's later post replying to it is what triggers the fetch)
and what keeps a followed account's own multi-post threads correctly
threaded to each other even when a third party replied in between. Same as
``Like``/``EmojiReact`` reactions, mirrored as ``m.reaction``. Both directions of that are
undoable: an inbound ``Undo`` looks the reaction up by its own activity id
(via ``ActorRepository``'s reaction map) and redacts exactly that reaction,
never the post itself. ``Announce`` (a repost) is its own thing, not
a reaction: it's mirrored into the reposter's own Remote User Room as a
freshly-formatted repost message (fetching the reposted post and its
original author if we don't already have either), with the original
poster's avatar/name/handle in the HTML body, since that's what a repost
conventionally shows -- unlike a Like/EmojiReact, the reposted post may not
be anything we otherwise track at all, e.g. from an account nobody here
follows or has ever seen mentioned before. The reposted post is ALSO
actually imported (``bridge.note_mirroring.import_note`` -- the same shared
logic ``bridge.commands``'s ``import`` command uses), into a Remote User
Room for its own original author rather than the reposter, so it's
independently navigable/reply-able and not just a one-off summary card; the
repost message links to it with a matrix.to URL.
"""

from __future__ import annotations

import html
import logging
import re
import time
import uuid
from dataclasses import dataclass
from urllib.parse import urlsplit

from fastapi import Request

from bridge import domains
from bridge.activitypub.delivery import DeliveryError, deliver_activity
from bridge.activitypub.models import Activity, as2_list
from bridge.activitypub.remote_actor import (
    RemoteActorFetchError,
    extract_attachments,
    extract_banner_url,
    extract_icon_url,
    fetch_actor,
    resolve_actor_inbox,
)
from bridge.activitypub.sanitize import strip_to_matrix_message
from bridge.activitypub.urls import actor_url, main_key_id, username_from_actor_url
from bridge.matrix_links import matrix_to_link, room_pill_html
from bridge.custom_emoji import (
    emoji_img_html,
    inline_custom_emoji,
    resolve_custom_emoji_image,
    room_name_content,
)
from bridge.media import fetch_and_upload_media, filename_with_extension, unresolvable_encrypted_attachment_mxc
from bridge.ghosts import ghost_mxid, set_ghost_profile
from bridge.notifications import notification_actor_html, notify_user
from bridge.note_mirroring import (
    EXTERNAL_HANDLE_FIELD,
    POLL_END_EVENT_TYPE,
    SOCIAL_BODY_FIELD,
    SOCIAL_FORMATTED_BODY_FIELD,
    SOCIAL_REL_TYPE_REPLY,
    SOCIAL_REL_TYPE_REPOST,
    SOCIAL_RELATES_TO_FIELD,
    activity_lock,
    actor_html_with_avatar,
    ensure_remote_actor_room,
    event_external_handle_content,
    extract_poll_tallies,
    find_poll_thread_children,
    import_note,
    import_question,
    import_video,
    is_silenced,
    maybe_send_poll_end,
    merge_quote_preview_attachment,
    mirror_chat_message,
    mirror_direct_message,
    mirrored_post_event_type,
    mark_wordless_attachment,
    strip_social_body_for_post_event_type,
    note_is_direct_message,
    note_mentions_local_actor,
    notify_mentioned_locals,
    resolve_actor_matrix_identity,
    resolve_event_ts,
    resolve_mention_pills,
    social_relates_to,
    thread_reply_relates_to,
    upsert_poll_tally_reply,
)
from bridge.note_mirroring import attach_media_to_content as _attach_media_to_content
from bridge.note_mirroring import extract_quote_uri as _extract_quote_uri
from bridge.note_mirroring import resolve_and_invite_ghost as _resolve_and_invite_ghost
from bridge.note_mirroring import set_ghost_room_banner as _set_ghost_room_banner
from bridge.note_mirroring import source_post_url as _source_post_url
from bridge.note_mirroring import strip_quote_tail as _strip_quote_tail
from bridge.note_mirroring import strip_quote_tail_html as _strip_quote_tail_html
from bridge.repository import (
    ActorRecord,
    FederatedEvent,
    GhostProfile,
    PeerTubeChannelRecord,
    PendingGuildFollow,
    PollVoteRecord,
    ReactionRecord,
    RemoteActorRoom,
)
from bridge.channel_bridge import ensure_channel_room, maybe_handle_channel_message
from bridge.group_bridge import maybe_handle_group_announce, maybe_handle_owned_group_create
from bridge.lemmy_bridge import (
    maybe_handle_community_announce,
    maybe_handle_community_actor_update,
    maybe_handle_community_mod_list_change,
    maybe_handle_owned_community_create,
)
from bridge.peertube import record_video_view
from bridge.spaces import ensure_guild_space
from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)

# Actor types we treat an `Update` activity's object as a profile change for,
# as opposed to e.g. an edited Note (Mastodon also sends `Update{object: Note}`
# for post edits, which this bridge doesn't otherwise support mirroring).
_ACTOR_TYPES = {"Person", "Service", "Application", "Group", "Organization"}


async def handle_activity(request: Request, username: str, activity: Activity) -> None:
    handler = _HANDLERS.get(activity.type)
    if handler is None:
        logger.info("No handler for activity type %s (from %s)", activity.type, activity.actor)
        return
    # Serializes concurrent processing of the exact same activity -- a
    # sender's own redelivery (retried after a slow/timed-out response, or
    # just resent) can arrive as a second, genuinely concurrent inbox POST
    # before the first finishes. `_handle_announce` already had its own
    # narrower version of this (see activity_lock's docstring); this covers
    # every activity type uniformly, at the single shared dispatch point,
    # since none of the others had any protection at all -- confirmed live
    # 2026-09-23 via a real crash: two concurrent Create deliveries for the
    # same post both passed the "not tracked yet" check, each imported it
    # as a separate Matrix event, and the second's federated_events insert
    # died on federated_events' own primary-ap-object uniqueness
    # constraint (asyncpg UniqueViolationError). Keyed on the ACTIVITY's
    # own id (not its object's), which is what a genuine redelivery always
    # repeats exactly -- narrower than activity_lock's other callers, which
    # key on the underlying POST because they're guarding a different
    # race (two DIFFERENT activities about the same post). Skipped
    # entirely for the rare malformed activity with no id at all -- same
    # "nothing to key a lock on" carve-out as those callers.
    if not activity.id:
        await handler(request, username, activity)
        return
    async with activity_lock(activity.id):
        await handler(request, username, activity)


async def _handle_follow(request: Request, username: str, activity: Activity) -> None:
    """A remote actor wants to follow one of our local actors -- an
    ordinary Profile Room actor, a PeerTube channel, or a hosted Lemmy
    community (see ``PeerTubeChannelRecord``'s/``LemmyCommunityRecord``'s
    own docstrings for why all three share one global username namespace,
    which is what makes this single lookup-and-branch correct)."""
    repository = request.app.state.repository
    record = await repository.get_local_actor(username)
    if record is None:
        channel = await repository.get_peertube_channel(username)
        if channel is not None:
            await _handle_channel_follow(request, username=username, channel=channel, activity=activity)
            return
        community = await repository.get_lemmy_community(username)
        if community is not None:
            await _handle_community_follow_owned(request, username=username, community=community, activity=activity)
            return
        group = await repository.get_group(username)
        if group is not None:
            await _handle_group_follow_owned(request, username=username, group=group, activity=activity)
        return

    if await repository.is_blocked(username, activity.actor):
        # ";block"'s own "decline any follow requests from that person" --
        # a real Reject, not silence, so their own client shows the follow
        # as rejected rather than stuck pending forever. Never recorded as
        # a follower, never invited/announced.
        await _reject_blocked_follow(request, username=username, record=record, activity=activity)
        return

    already_following = activity.actor in await repository.list_followers(username)
    await repository.add_follower(username, activity.actor)

    config = request.app.state.config
    base = config.bridge.public_base_url
    accept = Activity(
        id=f"{actor_url(base, username)}/accepts/{uuid.uuid4().hex}",
        type="Accept",
        actor=actor_url(base, username),
        object=activity.to_dict(),
    )
    try:
        inbox = await _resolve_inbox(request, activity.actor)
        await deliver_activity(
            request.app.state.http_client,
            inbox_url=inbox,
            activity=accept.to_dict(),
            key_id=main_key_id(base, username),
            private_key_pem=record.private_key_pem,
        )
    except DeliveryError:
        logger.warning("Failed to deliver Accept to %s", activity.actor, exc_info=True)

    # Only announce genuinely new followers -- a retried/duplicate Follow
    # (some implementations resend if they never saw our Accept) shouldn't
    # spam the room or re-invite a ghost that's already sitting in it.
    if not already_following and record.room_id:
        await _announce_new_follower(request, record, activity.actor)


async def _is_hosted_group_or_community(request: Request, username: str) -> bool:
    repository = request.app.state.repository
    return bool(username) and (
        await repository.get_group(username) is not None
        or await repository.get_lemmy_community(username) is not None
    )


async def _handle_join(request: Request, username: str, activity: Activity) -> None:
    """FEP-5219's ``Join`` to a hosted Group or community: the same as a
    ``Follow`` there (anyone may follow; who may post is the room's posting
    level, see ``bridge.group_permissions``), and its ``Undo`` the same as
    unfollowing. A ``Join`` to anything else is ignored."""
    if await _is_hosted_group_or_community(request, username):
        await _handle_follow(request, username, activity)


async def _reject_blocked_follow(
    request: Request, *, username: str, record: ActorRecord, activity: Activity
) -> None:
    """Sends a signed ``Reject`` in place of ``_handle_follow``'s normal
    ``Accept`` -- see ``bridge.commands``'s ``block`` command for the full
    policy this is one piece of ("decline any follow requests from that
    person"). A real Reject rather than silence so their own client shows
    the follow as rejected instead of stuck pending forever; never records
    them as a follower, never invites a ghost, never announces anything."""
    config = request.app.state.config
    base = config.bridge.public_base_url
    reject = Activity(
        id=f"{actor_url(base, username)}/rejects/{uuid.uuid4().hex}",
        type="Reject",
        actor=actor_url(base, username),
        object=activity.to_dict(),
    )
    try:
        inbox = await _resolve_inbox(request, activity.actor)
        await deliver_activity(
            request.app.state.http_client,
            inbox_url=inbox,
            activity=reject.to_dict(),
            key_id=main_key_id(base, username),
            private_key_pem=record.private_key_pem,
        )
    except DeliveryError:
        logger.warning("Failed to deliver Reject to %s", activity.actor, exc_info=True)


async def _announce_new_follower(request: Request, record: ActorRecord, follower_actor_id: str) -> None:
    """Invite a ghost for the new follower into the Profile Room -- its
    member list then doubles as a human-readable follower list -- and notify
    the owner via DM (not the Profile Room itself, which other Matrix users
    may have been invited into; see ``bridge.notifications``). Best-effort
    throughout: a failure here shouldn't affect the Follow/Accept handshake,
    which has already happened by the time this runs.

    The ghost is invited regardless of ``;mute`` -- muting only ever
    suppresses notifications/auto-invites TOWARD the muting user (see
    ``is_silenced``), never who gets invited into a room they already own --
    but the "so-and-so is now following you" DM below is skipped if the
    owner has muted (or blocked, though a blocked follower's Follow was
    already rejected above ``_handle_follow`` and never reaches here at
    all) this follower."""
    resolved = await _resolve_and_invite_ghost(request, follower_actor_id, record.room_id)
    if resolved is None:
        return
    mxid, actor_doc = resolved

    if await is_silenced(request.app.state.repository, record.username, follower_actor_id):
        return

    domain = urlsplit(follower_actor_id).hostname or ""
    remote_username = actor_doc.get("preferredUsername") or follower_actor_id.rstrip("/").rsplit("/", 1)[-1]
    handle = f"@{remote_username}@{domain}"
    actor_html = await notification_actor_html(
        request, mxid=mxid, handle=handle, display_name=actor_doc.get("name") or remote_username
    )

    await notify_user(
        request,
        matrix_user_id=record.matrix_user_id,
        # m.text, not m.notice -- every notification sent into the
        # Fediverse Notifications room is a regular message (see
        # bridge.notifications' module docstring), both for a consistent
        # look and because m.notice is invisible to a room's own "All
        # messages" notification setting (Matrix's default push rules
        # unconditionally suppress it before that setting is even
        # consulted). "on the fediverse" is deliberately left off here --
        # redundant once it's already sitting in a room named "Fediverse
        # Notifications".
        content={
            "msgtype": "m.text",
            "body": f"\U0001F464 {handle} is now following you.",
            "format": "org.matrix.custom.html",
            "formatted_body": f"<p>\U0001F464 {actor_html} is now following you.</p>",
        },
        kind="notify_follows",
    )


async def _handle_channel_follow(
    request: Request, *, username: str, channel: PeerTubeChannelRecord, activity: Activity
) -> None:
    """Same Follow/Accept handshake as ``_handle_follow`` above, for a
    PeerTube channel actor instead of a Profile actor. A channel has no
    block list of its own yet (nothing in the agreed design calls for one),
    so unlike a Profile every Follow is accepted unconditionally; add one
    later if a real need for it shows up."""
    repository = request.app.state.repository
    already_following = activity.actor in await repository.list_followers(username)
    await repository.add_follower(username, activity.actor)

    config = request.app.state.config
    base = config.bridge.public_base_url
    accept = Activity(
        id=f"{actor_url(base, username)}/accepts/{uuid.uuid4().hex}",
        type="Accept",
        actor=actor_url(base, username),
        object=activity.to_dict(),
    )
    try:
        inbox = await _resolve_inbox(request, activity.actor)
        await deliver_activity(
            request.app.state.http_client,
            inbox_url=inbox,
            activity=accept.to_dict(),
            key_id=main_key_id(base, username),
            private_key_pem=channel.private_key_pem,
        )
    except DeliveryError:
        logger.warning("Failed to deliver Accept to %s", activity.actor, exc_info=True)

    if not already_following:
        await _announce_new_channel_follower(request, channel, activity.actor)


async def _announce_new_channel_follower(
    request: Request, channel: PeerTubeChannelRecord, follower_actor_id: str
) -> None:
    """Same ghost-invite-plus-owner-DM pattern as ``_announce_new_follower``,
    for a channel follow. The notification DM goes to the channel's OWNER
    profile (``channel.owner_username``), since a channel has no
    ``matrix_user_id`` of its own to notify; see ``PeerTubeChannelRecord``'s
    docstring on why a channel's owner is a username, not a Matrix user id
    directly."""
    resolved = await _resolve_and_invite_ghost(request, follower_actor_id, channel.room_id)
    if resolved is None:
        return
    mxid, actor_doc = resolved

    repository = request.app.state.repository
    owner = await repository.get_local_actor(channel.owner_username)
    if owner is None:
        return
    if await is_silenced(repository, channel.owner_username, follower_actor_id):
        return

    domain = urlsplit(follower_actor_id).hostname or ""
    remote_username = actor_doc.get("preferredUsername") or follower_actor_id.rstrip("/").rsplit("/", 1)[-1]
    handle = f"@{remote_username}@{domain}"
    actor_html = await notification_actor_html(
        request, mxid=mxid, handle=handle, display_name=actor_doc.get("name") or remote_username
    )

    await notify_user(
        request,
        matrix_user_id=owner.matrix_user_id,
        content={
            "msgtype": "m.text",
            "body": f"\U0001F464 {handle} is now following your channel {channel.username}.",
            "format": "org.matrix.custom.html",
            "formatted_body": (
                f"<p>\U0001F464 {actor_html} is now following your channel "
                f"{html.escape(channel.username)}.</p>"
            ),
        },
        kind="notify_follows",
    )


async def _handle_community_follow_owned(
    request: Request, *, username: str, community, activity: Activity
) -> None:
    """Same Follow/Accept handshake as ``_handle_channel_follow`` above, for
    one of OUR OWN hosted Lemmy communities instead. No block list of its
    own either, for the same reason -- every Follow is accepted
    unconditionally."""
    repository = request.app.state.repository
    already_following = activity.actor in await repository.list_followers(username)
    await repository.add_follower(username, activity.actor)

    config = request.app.state.config
    base = config.bridge.public_base_url
    accept = Activity(
        id=f"{actor_url(base, username)}/accepts/{uuid.uuid4().hex}",
        type="Accept",
        actor=actor_url(base, username),
        object=activity.to_dict(),
    )
    try:
        inbox = await _resolve_inbox(request, activity.actor)
        await deliver_activity(
            request.app.state.http_client,
            inbox_url=inbox,
            activity=accept.to_dict(),
            key_id=main_key_id(base, username),
            private_key_pem=community.private_key_pem,
        )
    except DeliveryError:
        logger.warning("Failed to deliver Accept to %s", activity.actor, exc_info=True)

    if not already_following:
        await _announce_new_community_follower_owned(request, community, activity.actor)


async def _announce_new_community_follower_owned(request: Request, community, follower_actor_id: str) -> None:
    """Same ghost-invite-plus-owner-DM pattern as
    ``_announce_new_channel_follower``, for a hosted community follow. The
    notification DM goes to the community's CREATOR (``community.
    owner_username`` -- see ``LemmyCommunityRecord``'s own docstring on why
    that names the creator/first moderator only, not a single all-powerful
    owner)."""
    resolved = await _resolve_and_invite_ghost(request, follower_actor_id, community.room_id)
    if resolved is None:
        return
    mxid, actor_doc = resolved

    repository = request.app.state.repository
    owner = await repository.get_local_actor(community.owner_username)
    if owner is None:
        return
    if await is_silenced(repository, community.owner_username, follower_actor_id):
        return

    domain = urlsplit(follower_actor_id).hostname or ""
    remote_username = actor_doc.get("preferredUsername") or follower_actor_id.rstrip("/").rsplit("/", 1)[-1]
    handle = f"@{remote_username}@{domain}"
    actor_html = await notification_actor_html(
        request, mxid=mxid, handle=handle, display_name=actor_doc.get("name") or remote_username
    )

    await notify_user(
        request,
        matrix_user_id=owner.matrix_user_id,
        content={
            "msgtype": "m.text",
            "body": f"\U0001F464 {handle} is now following your community {community.username}.",
            "format": "org.matrix.custom.html",
            "formatted_body": (
                f"<p>\U0001F464 {actor_html} is now following your community "
                f"{html.escape(community.username)}.</p>"
            ),
        },
        kind="notify_follows",
    )


async def _handle_group_follow_owned(request: Request, *, username: str, group, activity: Activity) -> None:
    """Same Follow/Accept handshake as ``_handle_community_follow_owned``,
    for one of OUR OWN hosted FEP-1b12 Groups instead."""
    repository = request.app.state.repository
    already_following = activity.actor in await repository.list_followers(username)
    await repository.add_follower(username, activity.actor)

    config = request.app.state.config
    base = config.bridge.public_base_url
    accept = Activity(
        id=f"{actor_url(base, username)}/accepts/{uuid.uuid4().hex}",
        type="Accept",
        actor=actor_url(base, username),
        object=activity.to_dict(),
    )
    try:
        inbox = await _resolve_inbox(request, activity.actor)
        await deliver_activity(
            request.app.state.http_client,
            inbox_url=inbox,
            activity=accept.to_dict(),
            key_id=main_key_id(base, username),
            private_key_pem=group.private_key_pem,
        )
    except DeliveryError:
        logger.warning("Failed to deliver Accept to %s", activity.actor, exc_info=True)

    if not already_following:
        await _announce_new_group_follower_owned(request, group, activity.actor)


async def _announce_new_group_follower_owned(request: Request, group, follower_actor_id: str) -> None:
    """Same ghost-invite-plus-owner-DM pattern as
    ``_announce_new_community_follower_owned``, for a hosted Group follow."""
    resolved = await _resolve_and_invite_ghost(request, follower_actor_id, group.room_id)
    if resolved is None:
        return
    mxid, actor_doc = resolved

    repository = request.app.state.repository
    owner = await repository.get_local_actor(group.owner_username)
    if owner is None:
        return
    if await is_silenced(repository, group.owner_username, follower_actor_id):
        return

    domain = urlsplit(follower_actor_id).hostname or ""
    remote_username = actor_doc.get("preferredUsername") or follower_actor_id.rstrip("/").rsplit("/", 1)[-1]
    handle = f"@{remote_username}@{domain}"
    actor_html = await notification_actor_html(
        request, mxid=mxid, handle=handle, display_name=actor_doc.get("name") or remote_username
    )

    await notify_user(
        request,
        matrix_user_id=owner.matrix_user_id,
        content={
            "msgtype": "m.text",
            "body": f"\U0001F464 {handle} is now following your group {group.username}.",
            "format": "org.matrix.custom.html",
            "formatted_body": (
                f"<p>\U0001F464 {actor_html} is now following your group "
                f"{html.escape(group.username)}.</p>"
            ),
        },
        kind="notify_follows",
    )


_PREVIEW_TEXT_LIMIT = 200
# Both are just size hints for whatever renders the notification --
# Synapse still holds the original full-size media; this doesn't request or
# generate an actual separate thumbnail asset, just tells the client not to
# blow it up to full size and swamp the room. A video needs more room to
# have usable-looking controls than a photo just needs to be glanceable at,
# hence the larger of the two.
_PREVIEW_IMAGE_SIZE = 96
_PREVIEW_VIDEO_MAX_DIMENSION = 240


def _scaled_dimensions(width: int | None, height: int | None, max_dimension: int) -> tuple[int, int]:
    """Scale ``(width, height)`` down to fit within ``max_dimension`` on
    its longer side, preserving aspect ratio. Falls back to a
    ``max_dimension`` square if the original dimensions are missing or
    non-positive (some implementations omit ``info.w``/``info.h``
    entirely)."""
    if not width or not height or width <= 0 or height <= 0:
        return max_dimension, max_dimension
    if width >= height:
        return max_dimension, round(height * max_dimension / width)
    return round(width * max_dimension / height), max_dimension


async def _fetch_post_preview(
    request: Request, target: FederatedEvent
) -> tuple[str, dict[str, object], dict[str, object] | None, dict[str, object] | None]:
    """Best-effort fetch of the Matrix event ``target`` mirrors, reduced to
    ``(truncated_text, full_content, image_or_None, video_or_None)`` for a
    compact notification preview (``truncated_text``) plus, separately,
    the event's complete, untouched ``content`` dict (``full_content``)
    for a caller that needs the real thing instead of a text-only
    preview -- e.g. ``m.social.relates_to.content`` (see
    ``_quoted_post_render``), which MSC4501 wants as a genuine full copy
    of whatever the reposted post's own event content actually was
    (``msgtype``, ``url``, ``info``, and all -- not just its ``body``,
    which is blank for an uncaptioned image/video and would otherwise
    make ``relates_to`` look broken for exactly the posts a snippet can't
    represent anyway). Needed because the notification itself is sent
    into a different room entirely (the bot's DM with the post's owner)
    than the one the actual post event lives in, so it can't just be
    quoted the way an ordinary same-room Matrix reply would be -- this
    fetches and condenses it by hand instead. Returns ``("", {}, None,
    None)`` if the event can't be fetched at all (e.g. it's since been
    redacted).

    ``image``/``video``, when present, are each ``{"mxc", "mimetype",
    "width", "height", "filename"}`` -- already scaled down to a small
    preview size (see ``_scaled_dimensions``) rather than the post's own
    real dimensions, so a follow-up ``m.image``/``m.video`` event built
    from either (see ``_notify_post_owner``) renders compact instead of
    full-size. Both are real attachments rather than an inline ``<img>``
    in the caption's HTML -- Element X doesn't render one at all, only
    ever showing the filename text next to nothing (observed live), and
    ``video`` was never an option in the first place, since ``<video>``
    isn't among the tags Matrix's own HTML sanitization rules allow
    inside a ``formatted_body`` on ANY client. Audio and file posts get no
    inline preview at all -- only their (already fetched, above)
    filename-as-body -- since there's nothing to shrink down and show at
    a glance the way an image or video frame is."""
    config = request.app.state.config
    synapse = request.app.state.synapse
    bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    try:
        event = await synapse.get_event(target.room_id, target.event_id, as_user_id=bot_mxid)
    except SynapseError:
        logger.info(
            "Could not fetch %s in %s for a notification preview", target.event_id, target.room_id, exc_info=True
        )
        return "", {}, None, None

    content = event.get("content") or {}
    # A plain GET of a single event returns its ORIGINAL content forever --
    # Matrix edits (m.replace) are separate events, never mutate the
    # original's own content server-side. Without this, a repost/quote
    # card built after a post was edited (e.g. bridge.lemmy_bridge's own
    # retroactive content fixes) kept showing stale pre-edit text/media
    # indefinitely (confirmed live 2026-10-19: a Lemmy post's image fix
    # never showed up in an already-built repost card, and a NEW repost
    # made after the fix still quoted the pre-fix body). Best-effort, same
    # as the rest of this function -- a failed relations lookup just means
    # no edit was found, falling back to the original content as before.
    try:
        edits = await synapse.get_relations(
            target.room_id, target.event_id, rel_type="m.replace", as_user_id=bot_mxid,
        )
    except SynapseError:
        edits = []
    latest_edit = max(edits, key=lambda e: e.get("origin_server_ts") or 0, default=None)
    if latest_edit is not None:
        new_content = (latest_edit.get("content") or {}).get("m.new_content")
        if isinstance(new_content, dict):
            content = new_content
    full_content = content
    raw_body = (content.get("body") or "").strip()
    event_filename = (content.get("filename") or "").strip()
    msgtype = content.get("msgtype")
    info = content.get("info") or {}

    # An attachment that was sent per-file AES-encrypted carries its file
    # under content["file"], not a plain content["url"] -- so without this
    # its preview was silently dropped (reported 2026-09-21: a "liked/
    # reposted your post" notification for a video sent encrypted and then
    # confirmed showed no video). The decrypted plaintext copy uploaded on
    # "confirm" is already cached against the encrypted mxc:// (see
    # bridge.media.decrypt_and_reupload_encrypted_attachment) -- reuse it
    # rather than uploading anything new, and never copy the encrypted
    # file's key into another event. No cached copy (never confirmed) just
    # means no preview, same as before.
    media_mxc = content.get("url")
    if not media_mxc:
        encrypted_mxc = unresolvable_encrypted_attachment_mxc(content)
        if encrypted_mxc:
            media_mxc = await request.app.state.repository.get_custom_emoji_mxc(encrypted_mxc)

    # An image/video's `body` is a genuine caption only when a separate
    # `filename` exists and differs from it (MSC2530); otherwise body IS
    # the filename -- not post text, so previewing it as such would
    # blockquote a filename. Confirmed live the other way around too
    # (2026-07-03): a CAPTIONED image's caption was being used as the
    # preview attachment's filename (no image extension -> Element renders
    # a file link instead of embedding) while the caption itself went
    # missing from the notification entirely. m.audio/m.file keep their
    # filename-as-body text: they get no media attachment preview below,
    # so that text is the only hint of what the post was.
    body = raw_body
    if msgtype in ("m.image", "m.video") and (not event_filename or raw_body == event_filename):
        body = ""
    if len(body) > _PREVIEW_TEXT_LIMIT:
        body = body[:_PREVIEW_TEXT_LIMIT].rstrip() + "…"

    image: dict[str, object] | None = None
    if msgtype == "m.image" and media_mxc:
        width, height = _scaled_dimensions(info.get("w"), info.get("h"), _PREVIEW_IMAGE_SIZE)
        image_mimetype = info.get("mimetype") or "image/jpeg"
        image = {
            "mxc": media_mxc,
            "mimetype": image_mimetype,
            "width": width,
            "height": height,
            # The mirrored event's own real filename, when it has one. The
            # body-derived fallback needs filename_with_extension (see its
            # docstring): alt-text bodies have no extension, and Element
            # and other clients need one to render inline rather than as
            # a bare file/filename link.
            "filename": event_filename or filename_with_extension(raw_body or "image", image_mimetype),
        }

    video: dict[str, object] | None = None
    if msgtype == "m.video" and media_mxc:
        width, height = _scaled_dimensions(info.get("w"), info.get("h"), _PREVIEW_VIDEO_MAX_DIMENSION)
        video_mimetype = info.get("mimetype") or "video/mp4"
        video = {
            "mxc": media_mxc,
            "mimetype": video_mimetype,
            "width": width,
            "height": height,
            "filename": event_filename or filename_with_extension(raw_body or "video", video_mimetype),
        }

    return body, full_content, image, video


def quote_block_html(preview_text: str, preview_full_content: dict) -> str:
    """The ``<blockquote>...</blockquote>`` HTML for a repost/reply/quote
    notice's human-readable tail (the plain, non-MSC4501 half every
    client renders -- see ``SOCIAL_FORMATTED_BODY_FIELD`` for the
    compliant-client half, which already does this correctly).

    Prefers the original post's own real ``formatted_body`` -- same
    SOCIAL_BODY_FIELD/SOCIAL_FORMATTED_BODY_FIELD-first fallback chain
    ``send_repost`` already uses for that compliant-client field, so a
    repost of a quote-post quotes the SAME text both places -- over a
    bare ``html.escape(preview_text)``, since the latter throws away any
    custom-emoji ``<img>`` the original's ``formatted_body`` already
    resolved (reported live: a reposted post's own custom emoji showed as
    a bare shortcode in this blockquote while the exact same text's
    MSC4501 copy rendered the image). Only safe while ``preview_text``
    is the UNTRUNCATED original body -- ``_fetch_post_preview`` appends
    "…" when it truncates, and hand-truncating real HTML isn't safe, so
    that case (and a post with no ``formatted_body`` at all) falls back
    to the plain-text behavior exactly as before."""
    if not preview_text:
        return ""
    if not preview_text.endswith("…"):
        if SOCIAL_BODY_FIELD in preview_full_content:
            formatted = preview_full_content.get(SOCIAL_FORMATTED_BODY_FIELD) or (
                html.escape(preview_full_content.get(SOCIAL_BODY_FIELD) or "") or None
            )
        else:
            formatted = preview_full_content.get("formatted_body")
        if formatted:
            return f"<blockquote>{formatted}</blockquote>"
    return f"<blockquote>{html.escape(preview_text)}</blockquote>"


def build_preview_media_content(
    *, plain_body: str, formatted_caption: str,
    preview_image: dict[str, object] | None, preview_video: dict[str, object] | None,
) -> dict:
    """Builds the actual event content for a notice that includes a small
    preview of some other post (a repost echo, or a "your post was
    liked" notification) -- shared by ``_notify_post_owner``,
    ``bridge.commands._handle_repost``'s and ``bridge.reaction_bridge.
    send_repost``'s own profile-room echoes, all three of which used to
    embed the preview image inline in the caption's HTML instead.

    Sends a real ``m.image``/``m.video`` attachment (reusing the previewed
    post's own ``mxc://``, scaled down -- see ``_fetch_post_preview``) with
    ``plain_body``/``formatted_caption`` as an MSC2530 caption when there's
    a preview image or video, rather than folding it into the caption's own
    HTML: Element X doesn't render an inline ``<img>`` in a message body at
    all (observed live -- see ``_fetch_post_preview``'s docstring), so
    that's the only rendering that reliably works everywhere. Falls back to
    a plain ``m.text`` when there's no media preview (just text, or nothing
    at all) -- nothing to attach, so there's no reason to be anything but
    the plainest event type."""
    preview_media = preview_video or preview_image
    if preview_media is None:
        return {
            "msgtype": "m.text",
            "body": plain_body,
            "format": "org.matrix.custom.html",
            "formatted_body": formatted_caption,
        }
    return {
        "msgtype": "m.video" if preview_video is not None else "m.image",
        "body": plain_body,
        "filename": preview_media["filename"],
        "format": "org.matrix.custom.html",
        "formatted_body": formatted_caption,
        "url": preview_media["mxc"],
        "info": {
            "mimetype": preview_media["mimetype"],
            "w": preview_media["width"],
            "h": preview_media["height"],
        },
    }


def _notification_kind(verb_phrase: str) -> str:
    """Which ``notify_*`` preference a post-owner notification falls under."""
    for start, kind in (
        ("reposted", "notify_reposts"), ("reacted", "notify_reactions"),
        ("disliked", "notify_dislikes"), ("replied", "notify_replies"),
    ):
        if verb_phrase.startswith(start):
            return kind
    return "notify_likes"


async def _notify_post_owner(
    request: Request, *, target: FederatedEvent, actor_id: str, actor_doc: dict, verb_phrase: str,
    reaction_emoji: str | None = None, reaction_emoji_mxc: str | None = None,
) -> None:
    """If ``target`` is a post authored by a local user's own linked
    identity (i.e. it's genuinely *their* post), notify them via DM (not
    their Profile Room -- see ``bridge.notifications``) when someone on the
    fediverse interacts with it, with "your post" itself an event pill
    (a matrix.to link straight back to it -- see ``matrix_to_link``) rather
    than a separate link line. A no-op for a post mirrored into a Remote
    User Room instead (someone else's post, which nobody here owns).
    Best-effort -- same reasoning as ``_announce_new_follower``.

    ``actor_id`` doesn't have to be a genuinely remote actor (added
    2026-11-27): ``bridge.reaction_bridge.send_repost``,
    ``bridge.commands._handle_repost``, and ``bridge.profile_posts.
    _maybe_handle_msc4501_quote_post`` all call this directly for a LOCAL
    reposter too, since reposting/quote-posting another local user's post
    never produces a real inbound AP activity to notify through at all
    (delivery loops back into our own inbox and is dropped -- see
    ``deliver_to_actor_or_followers``). Resolved as a local actor first,
    falling back to the ghost-construction path below only when it isn't
    one -- and a no-op, same as every other early return here, when the
    acting identity turns out to be the post's own owner (no self-notify).
    ``verb_phrase="replied to your post"`` (also added 2026-11-27, from
    ``_handle_create``'s live-reply branch -- never from
    ``_mirror_note_as_reply``'s OTHER callers, which cover ancestor-chain
    backfills, ``;import``, and mirrored Lemmy/group replies, where this
    would notify about a possibly months-old reply instead of news) gets
    its own leading emoji below, matching this bridge's own reply-header
    convention.

    ``reaction_emoji``/``reaction_emoji_mxc`` (only set by
    ``_handle_like_or_emoji_react``, for an actual reaction -- i.e.
    ``activity.content`` was present, not a plain heart-less ``Like``) show
    up TWICE: once as the notification's leading type emoji (in place of a
    generic one -- the literal unicode character, or the resolved
    custom-emoji image when ``_resolve_custom_emoji_image`` found one), and
    again inline within "with X" at the end of the sentence, same as
    before -- just without the shortcode repeated as separate text next to
    that second image, since Element X already surfaces it via the
    ``alt``/``title`` text. See the inline comments where they're used for
    why.

    Deliberately resolved via ``target.author_actor_id`` (stable across a
    ``replace room``) rather than ``target.room_id``: a replace re-points
    the actor's ``room_id`` at a freshly-created room, but the ORIGINAL
    post's Matrix event can't move with it -- it's still sitting in the old
    room, which is where ``target.room_id``/``event_id`` (and so the "your
    post" pill) still correctly point. Resolving the owner via
    ``target.room_id`` instead would silently find nobody the moment a post
    made before a replace gets liked/reposted after one, since no actor's
    ``room_id`` matches the old room anymore.

    Never ``m.notice`` (see ``_announce_new_follower``'s identical
    reasoning). Tags the owner in ``m.mentions`` unless their
    ``notification_mentions`` preference is off, so it reaches clients'
    Notifications panel (see ``bridge.notifications``' module docstring).

    Names the reactor/reposter via a user pill (see
    ``notification_actor_html`` -- Element renders its own avatar for one,
    so nothing separate is fetched/embedded for it here), and a compact
    preview of the post itself (see ``_fetch_post_preview``) -- truncated
    text, or a small image/video if the post itself was one, deliberately
    kept small (see ``_PREVIEW_IMAGE_SIZE``/``_PREVIEW_VIDEO_MAX_DIMENSION``)
    so a notification doesn't dominate the room the way embedding the post
    at full size would.

    An image or video preview is still ONE event, same as everything else
    here, but built differently to get there: the event ITSELF is
    ``m.image``/``m.video`` (reusing the exact same ``mxc://`` the original
    post's own media already lives at, no re-upload needed, just scaled
    down via a small ``info.w``/``info.h`` rather than the media's real
    dimensions) with a ``filename`` distinct from its
    ``body``/``formatted_body`` -- the caption convention (MSC2530, now
    part of the spec) essentially every mainstream client already renders
    as a normal rich caption ABOVE/BELOW the media, avatar and all, exactly
    like the ``m.text`` case's own formatting. This is the same convention
    ``bridge.note_mirroring.merge_attachment_into_content`` already relies
    on for an ordinary mirrored post with both text and an attachment --
    and, for an image specifically, NOT optional the way it might look:
    Element X doesn't render an inline ``<img>`` inside a message body's
    HTML at all (observed live -- it shows only the filename text next to
    nothing), so an image preview embedded that way is invisible on it
    regardless of blockquote styling; a real ``m.image`` attachment is the
    only rendering that works everywhere. ``video`` was never an option to
    inline in the first place, since ``<video>`` isn't among the tags
    Matrix's own HTML sanitization rules allow inside a ``formatted_body``
    on ANY client."""
    config = request.app.state.config
    repository = request.app.state.repository

    username = username_from_actor_url(config.bridge.public_base_url, target.author_actor_id or "")
    if username is None:
        return  # not a local actor's own post -- nothing to notify
    owner = await repository.get_local_actor(username)
    if owner is None or not owner.room_id:
        return  # no linked Profile Room -- e.g. the bridge's own service actor, never a real Matrix user to DM
    if await is_silenced(repository, owner.username, actor_id):
        return  # ;mute/;block -- no notification about this specific actor's interactions

    # The acting identity may be a LOCAL bridge user too -- reposting/
    # reacting to another local user's post never produces a real inbound
    # AP activity to notify through (see ``bridge.reaction_bridge.
    # send_repost``'s own direct call to this function for that case), so
    # ``actor_id`` isn't always a genuinely remote actor the way every
    # OTHER caller of this function (all inbound activity handlers) can
    # assume. Resolved the same local-vs-ghost distinction every other
    # actor-id lookup in this bridge makes (see
    # ``resolve_actor_matrix_identity``), rather than always ghost-
    # constructing an mxid that would be wrong for a local reactor.
    local_reactor_username = username_from_actor_url(config.bridge.public_base_url, actor_id)
    if local_reactor_username == owner.username:
        return  # reposted/reacted to their own post -- nothing to tell them
    if local_reactor_username is not None:
        reactor = await repository.get_local_actor(local_reactor_username)
        if reactor is None or not reactor.matrix_user_id:
            return
        handle = domains.handle(local_reactor_username)
        mxid = reactor.matrix_user_id
        display_name = reactor.display_name or local_reactor_username
    else:
        domain = urlsplit(actor_id).hostname or ""
        reactor_username = actor_doc.get("preferredUsername") or actor_id.rstrip("/").rsplit("/", 1)[-1]
        handle = f"@{reactor_username}@{domain}"
        mxid = ghost_mxid(config.appservice.user_prefix, reactor_username, domain, config.synapse.server_name)
        display_name = actor_doc.get("name") or reactor_username
    link = matrix_to_link(target.room_id, target.event_id)

    preview_text, preview_full_content, preview_image, preview_video = await _fetch_post_preview(request, target)
    preview_media = preview_video or preview_image

    # preview_text alongside preview_media means the post had BOTH media
    # and a real caption (_fetch_post_preview only returns caption-worthy
    # text for media posts) -- show both: the attachment previews the
    # media, the blockquote quotes the caption. For an uncaptioned
    # image/video, preview_text is already empty and the attachment alone
    # is the whole preview.
    # Every notification leads with an emoji identifying its type
    # (user-requested, 2026-07-04, to make types scannable at a glance):
    # \U0001F44D like, \U0001F501 repost -- and for an actual reaction (not a
    # plain heart-less Like), the reaction itself (its literal unicode
    # character, or its resolved custom-emoji image -- see type_emoji_html
    # below) rather than a generic reaction emoji, so the notification shows
    # what someone reacted with instead of making the reader open the
    # linked post to find out. Follows (\U0001F464) and mentions
    # (\U0001F514) get theirs at their own send sites, and a plain
    # heart-less Dislike gets \U0001F44E rather than falling through to the
    # generic \U0001F44D like default below it, so a dislike notification
    # reads distinctly from a like one at a glance. "replied to your post"
    # (added 2026-11-27, see the reply-mirroring call site) gets the same
    # ⤵️ this bridge's own reply headers use everywhere else.
    type_emoji = (
        "\U0001F501" if verb_phrase.startswith("reposted")
        else reaction_emoji if verb_phrase.startswith("reacted") and reaction_emoji
        else "\U0001F44E" if verb_phrase.startswith("disliked")
        else "⤵️" if verb_phrase.startswith("replied")
        else "\U0001F44D"
    )
    body = f"{type_emoji} {handle} {verb_phrase}"
    if preview_text:
        body += f"\n> {preview_text}"
    body += f"\n{link}"

    actor_html = await notification_actor_html(request, mxid=mxid, handle=handle, display_name=display_name)
    quote_html = quote_block_html(preview_text, preview_full_content)

    # "your post" is a literal substring of every verb_phrase this is ever
    # called with ("liked your post", "reacted to your post with X",
    # "reposted your post") -- turned into an event pill (a matrix.to link
    # straight to the post, Matrix's own convention for pilling a specific
    # event -- see matrix_to_link) in place of the separate link line this
    # used to end with, so following it back to the post is one click on
    # the sentence itself rather than a whole extra line below.
    post_pill_html = f'<a href="{html.escape(link, quote=True)}">your post</a>'
    verb_phrase_html = html.escape(verb_phrase).replace("your post", post_pill_html)

    # A custom-emoji reaction gets its image inlined right next to its own
    # shortcode text within "with X" -- but, unlike emoji_img_html's
    # default, WITHOUT repeating the shortcode as separate text there:
    # Element X already surfaces it via the <img>'s own alt/title text
    # (observed live), so spelling it out again would just be noise. mxc://
    # is used directly (not the public /media/ proxy -- that's only for the
    # anonymous-HTTP AP surface) since Matrix clients resolve it via their
    # own authenticated media API.
    if reaction_emoji_mxc and reaction_emoji:
        verb_phrase_html = verb_phrase_html.replace(
            html.escape(reaction_emoji), emoji_img_html(reaction_emoji, reaction_emoji_mxc, with_text=False)
        )

    # Every notification also LEADS with an emoji identifying its type (see
    # type_emoji above) -- for an actual reaction this is the same image/
    # character as the "with X" above, just repeated at the front so the
    # type is scannable without reading the sentence.
    type_emoji_html = (
        emoji_img_html(reaction_emoji, reaction_emoji_mxc, with_text=False)
        if reaction_emoji_mxc and reaction_emoji
        else html.escape(type_emoji)
    )

    formatted_caption = f"<p>{type_emoji_html} {actor_html} {verb_phrase_html}</p>{quote_html}"

    content = build_preview_media_content(
        plain_body=body, formatted_caption=formatted_caption,
        preview_image=preview_image, preview_video=preview_video,
    )
    await notify_user(
        request, matrix_user_id=owner.matrix_user_id, content=content, kind=_notification_kind(verb_phrase)
    )


async def _handle_accept(request: Request, username: str, activity: Activity) -> None:
    """A remote actor accepted a Follow that one of our local actors sent
    them -- either an ordinary Follow (the generic path below, unchanged),
    or one of OUR OWN FEP-bebd guild-join Follows (see
    ``bridge.commands._handle_joinguild``), recognized by the accepted
    Follow's own id matching a ``pending_guild_follows`` row and routed to
    ``_handle_guild_accept`` instead."""
    repository = request.app.state.repository
    inner = activity.object
    follow_id = inner.get("id") if isinstance(inner, dict) else (inner if isinstance(inner, str) else None)
    pending = await repository.get_pending_guild_follow(follow_id) if follow_id else None
    if pending is not None:
        await _handle_guild_accept(request, pending)
        await repository.remove_pending_guild_follow(follow_id)
        return

    target_actor_id = inner.get("object") if isinstance(inner, dict) and inner.get("type") == "Follow" else None
    if isinstance(target_actor_id, dict):
        target_actor_id = target_actor_id.get("id")
    if not target_actor_id:
        target_actor_id = activity.actor  # fall back: trust the sender as the accepted actor
    await repository.add_following(username, target_actor_id)


async def _handle_guild_accept(request: Request, pending: PendingGuildFollow) -> None:
    """A Shoot guild Accepted our ``;joinguild`` join request -- records the
    membership, caches the guild's own (cheap, flat) ``channels`` collection
    so ``_handle_announce_locked`` can recognize a channel message via a
    table lookup instead of a live fetch per message (see that function's
    own disambiguation branch), creates/reuses the guild's Matrix Space,
    creates a Matrix room for each of its channels right away (so the Space
    shows the guild's whole layout on join, not just whichever channels
    happen to get a message first), and notifies the joining user.
    Deliberately does NOT walk the guild's own membership/Role structure at
    all -- confirmed live 2026-07-14: creating a channel's ROOM needs
    nothing beyond the cheap flat ``channels`` collection already cached
    above; only knowing who ELSE (which Shoot members) is in it would need
    that, and that's still resolved per-message as people actually speak
    (see ``bridge.channel_bridge.ensure_channel_room``'s own docstring)."""
    # Deferred import: bridge.commands already imports plenty from this
    # module at the top level (_handle_create, _mirror_note_as_reply, ...),
    # so importing _collect_recent_items from there at module level here
    # would be a circular import -- same reasoning bridge.reaction_bridge's
    # own deferred import of is_third_party_still_allowed already gives.
    from bridge.commands import _collect_recent_items

    repository = request.app.state.repository
    await repository.record_guild_membership(pending.username, pending.guild_actor_id)

    try:
        guild_doc = await fetch_actor(request, pending.guild_actor_id)
    except RemoteActorFetchError:
        guild_doc = {}
    guild_name = guild_doc.get("name") or guild_doc.get("preferredUsername") or pending.guild_actor_id
    channels_url = guild_doc.get("channels")

    channels: list[tuple[str, str]] = []
    if channels_url:
        items = await _collect_recent_items(request, channels_url, limit=200)
        channels = [
            (item["id"], item.get("name") or item.get("preferredUsername") or "")
            for item in items
            if isinstance(item, dict) and item.get("id")
        ]
        if channels:
            await repository.record_guild_channels(pending.guild_actor_id, channels)

    space_room_id = await ensure_guild_space(
        request, guild_actor_id=pending.guild_actor_id, guild_name=guild_name,
        invite_matrix_user_id=pending.matrix_user_id,
    )

    if space_room_id is not None:
        for channel_actor_id, _name in channels:
            await ensure_channel_room(request, channel_actor_id=channel_actor_id, guild_actor_id=pending.guild_actor_id)
        body = f"You've joined {guild_name} -- see {space_room_id} for its channels."
        formatted_body = f"You've joined {html.escape(guild_name)} -- see {room_pill_html(space_room_id)} for its channels."
    else:
        body = f"You've joined {guild_name}, but its Matrix Space couldn't be created."
        formatted_body = f"You've joined {html.escape(guild_name)}, but its Matrix Space couldn't be created."
    await notify_user(
        request, matrix_user_id=pending.matrix_user_id,
        content={
            "msgtype": "m.notice", "body": body,
            "format": "org.matrix.custom.html", "formatted_body": formatted_body,
        },
    )


async def _handle_reject(request: Request, username: str, activity: Activity) -> None:
    """A remote actor rejected a Follow -- today this ONLY matters for our
    own FEP-bebd guild-join Follows (an invalid/expired invite code), the
    same recognition ``_handle_accept`` uses. An ordinary (non-guild)
    Reject is a no-op, matching this bridge's behavior before this handler
    existed at all (there was no ``"Reject"`` entry in ``_HANDLERS``, so it
    was previously just logged-and-dropped as an unrecognized activity
    type)."""
    repository = request.app.state.repository
    inner = activity.object
    follow_id = inner.get("id") if isinstance(inner, dict) else (inner if isinstance(inner, str) else None)
    pending = await repository.get_pending_guild_follow(follow_id) if follow_id else None
    if pending is None:
        return
    await repository.remove_pending_guild_follow(follow_id)
    await notify_user(
        request, matrix_user_id=pending.matrix_user_id,
        content={"msgtype": "m.notice", "body": "Your guild invite code was rejected (invalid or expired)."},
    )


async def _handle_undo(request: Request, username: str, activity: Activity) -> None:
    repository = request.app.state.repository

    # Try the undone activity's own id against the reaction map first --
    # covers Like/EmojiReact regardless of whether the sender embedded the
    # full activity or just referenced it by id (in which case we have no
    # `type` to switch on at all, but don't need one: reactions are looked
    # up by id alone).
    inner_id = activity.object_id()
    if inner_id:
        reaction = await repository.get_reaction_by_activity_id(inner_id)
        if reaction is not None:
            # One of our own users' widget reactions has nothing in Matrix
            # to redact, and only its sender may undo it.
            if reaction.event_id is not None:
                await _redact_reaction(request, reaction)
            return
        # An Undo(Announce) references the Announce activity's own id -- if
        # we mirrored it as a repost message (_handle_announce), reuse the
        # same lookup+redact helper as Delete, since "remove our mirror of
        # this AP object" is exactly the same operation either way. That
        # same repost-card record also names the reposted post itself
        # (reposted_object_id), letting _undo_repost_reaction find and
        # retract _react_repost's own 🔁 reaction there too.
        card = await repository.get_federated_event_by_ap_object(inner_id)
        if card is not None:
            await _undo_repost_reaction(request, card.reposted_object_id, activity.actor)
            await _redact_for_ap_object(request, inner_id, reason="Undo Announce", actor_id=activity.actor)
            return
        # No repost card exists at all (the reposter isn't someone whose
        # reposts get mirrored into their own room) -- _react_repost may
        # still have reacted directly to a tracked reposted post regardless
        # (see _handle_announce), so fall back to whatever reposted-object
        # id the Undo's own embedded Announce names, if any.
        await _undo_repost_reaction(request, _embedded_announce_object_id(activity), activity.actor)

    inner = activity.object
    inner_type = inner.get("type") if isinstance(inner, dict) else None
    if inner_type == "Follow" or (inner_type == "Join" and await _is_hosted_group_or_community(request, username)):
        await repository.remove_follower(username, activity.actor)


async def _resolve_dm_recipient(request: Request, username: str, obj: dict, activity: Activity) -> ActorRecord | None:
    """The local actor a direct message is actually addressed to.

    ``username`` (whichever local actor's own per-actor inbox this arrived
    at, from ``POST /inbox/{username}``) is authoritative when present and
    resolves. But a ``Create`` delivered to the SHARED inbox instead never
    gets a ``username`` at all (``_resolve_shared_inbox_target`` only
    resolves one for Follow/Accept/Reject/Undo -- everything else normally
    routes purely off ``activity.actor``, which works for an ordinary
    public post but says nothing about who a DM is actually FOR) -- so as a
    fallback, scan the Note's own (and the wrapping Create's) ``to``/``cc``
    for a URL that resolves to one of our own local actors."""
    repository = request.app.state.repository
    if username:
        record = await repository.get_local_actor(username)
        if record is not None:
            return record

    base = request.app.state.config.bridge.public_base_url
    addressed = [*as2_list(obj.get("to")), *as2_list(obj.get("cc")), *(activity.to or []), *(activity.cc or [])]
    for target in addressed:
        if not isinstance(target, str):
            continue
        local_username = username_from_actor_url(base, target)
        if local_username is None:
            continue
        record = await repository.get_local_actor(local_username)
        if record is not None:
            return record
    return None


async def _maybe_import_quoted_note(
    request: Request, quoted_obj: dict, quoted_author_id: str | None
) -> FederatedEvent | None:
    """Decides whether ``_quoted_post_render`` should actually mirror an
    untracked quote-post's target into a Remote User Room (rather than just
    a read-only preview fetch), per
    ``bridge.config.BridgeSection.quote_import_policy``:
    ``"never"`` never imports (the original read-only behavior);
    ``"known"`` (default) only imports if ``quoted_author_id`` already has a
    Remote User Room for some other reason (followed, replied to,
    previously imported, ...) -- so this never provisions a brand-new
    room/ghost purely because someone quoted a stranger, since a quote is
    often adversarial ("quote-dunking") rather than genuine engagement;
    ``"always"`` imports unconditionally, matching how a reply's untracked
    root is already handled. Returns ``None`` on policy-declined, a missing
    author, or an import failure -- the caller falls back to its old
    read-only preview either way.

    If ``quoted_obj`` is ITSELF a reply to something else, this doesn't walk
    that chain the way ``_handle_create`` does for the outer quoting post --
    just a best-effort header (no live fetch beyond the one immediate-parent
    attempt; see ``_resolve_reply_header_context``), same reasoning as every
    other caller of ``import_note`` that mirrors a reply as a flat post:
    without it, a quoted post that's ALSO a reply would land with zero
    indication of that at all."""
    if quoted_author_id is None:
        return None
    policy = request.app.state.config.bridge.quote_import_policy
    if policy == "never":
        return None
    repository = request.app.state.repository
    if policy == "known" and await repository.get_remote_actor_room(quoted_author_id) is None:
        return None
    try:
        author_doc = await fetch_actor(request, quoted_author_id)
    except RemoteActorFetchError:
        author_doc = {}
    quoted_in_reply_to = quoted_obj.get("inReplyTo")
    reply_header = None
    if quoted_in_reply_to:
        context = await _resolve_reply_header_context(
            request, in_reply_to_ap=quoted_in_reply_to, obj=quoted_obj,
        )
        reply_header = _render_reply_header(context)
    imported = await import_note(
        request, note=quoted_obj, author_actor_id=quoted_author_id, author_doc=author_doc, reply_header=reply_header,
    )
    return imported.federated_event


@dataclass
class QuotedPostRender:
    """Result of ``_quoted_post_render``. ``quoted_ref`` is
    ``(room_id, event_id)`` for the quoted post's own Matrix mirror, if it
    has one -- used for ``m.social.relates_to``'s required ``room_id``/
    ``event_id`` fields, ``None`` when the quoted post was only ever
    fetched fresh over ActivityPub (so there's no Matrix event to point
    at, and ``m.social.relates_to`` can't be attached at all -- in that
    case ``full_content`` is also ``None``, for the same reason).
    ``full_content`` is the quoted post's own complete, untouched Matrix
    event ``content`` dict -- unlike the other fields here, which are all
    deliberately truncated/condensed for the quote-card rendering,
    MSC4501 wants a genuine full copy in ``m.social.relates_to.content``,
    not a preview snippet, and specifically the real event content
    (``msgtype``, ``url``, ``info``, etc.) rather than just extracted
    text, since a plain-text-only copy would be blank for an uncaptioned
    image/video post. ``quoted_sender``/``quoted_displayname`` are the
    quoted post's own author's mxid/display name (via
    ``resolve_actor_matrix_identity``) -- ``m.social.relates_to``'s
    mandatory ``sender``/RECOMMENDED ``displayname`` fields; ``quoted_sender``
    is ``None`` whenever ``quoted_author_id`` couldn't be resolved to a real
    mxid at all (an unimported quote target, or one whose author has no
    ghost/local-actor record for some other reason), same as ``quoted_ref``
    being ``None`` -- ``m.social.relates_to`` can't be attached without
    either."""

    plain_tail: str
    html_tail: str
    preview_image: dict[str, object] | None
    preview_video: dict[str, object] | None
    quoted_ref: tuple[str, str] | None
    full_content: dict[str, object] | None
    quoted_sender: str | None
    quoted_displayname: str | None


async def _quoted_post_render(
    request: Request, quote_uri: str, *, quoter_has_own_attachment: bool
) -> QuotedPostRender:
    """Renders a quote-post's "reposted Y's post" line plus a preview of
    the quoted post -- for appending after the quoter's own (already
    stripped of any "RT: <link>" fallback, see ``_strip_quote_tail``)
    caption text. Mirrors ``bridge.commands._handle_repost``'s identical
    outbound rendering, so a quote reads the same regardless of which side
    of the bridge made it. Deliberately doesn't name the quoter themselves
    in this line -- the mirrored event's own ``sender`` (a Matrix pill
    naming them the ordinary way) already does that; repeating it here
    would just be redundant, same reasoning as ``_build_repost_message``'s
    identical omission for a repost's header.

    ``preview_image``/``preview_video`` are ALSO returned separately for
    ``merge_quote_preview_attachment`` to turn into the event's own real
    Matrix attachment -- but only possible if the quoting post itself has
    none of its own (``quoter_has_own_attachment``, decided by the caller
    from the SAME ``obj`` this was reached from -- one Matrix event can
    only ever carry one real attachment, and the quoter's own wins). When
    it doesn't win -- ``quoter_has_own_attachment`` is True -- the quoted
    post's own image/video preview would otherwise vanish with nothing
    showing what was actually quoted, so THIS renders it as an inline
    ``<img>`` in ``html_tail``'s blockquote instead (with the filename
    printed right after it, for a client like Element X that doesn't
    render an inline image in a message body at all -- see
    ``_fetch_post_preview``'s docstring) rather than promoting it to a
    real attachment, since that slot's already taken.

    Prefers an already-tracked local Matrix copy of the quoted post (real
    preview text/image, a matrix.to link to it) over a fresh fetch. Whether
    an untracked quote target gets actually imported (rather than just
    read-only previewed) is gated on
    ``bridge.config.BridgeSection.quote_import_policy`` -- see that
    setting's own docstring for why this doesn't default to importing
    unconditionally the way a reply's untracked root already does (quote
    reposts are frequently adversarial "quote-dunking", not amplification).
    Either way this stays best-effort (a network hiccup just means a
    plainer rendering, never a dropped post).

    Always duplicates the full quoted content into ``relates_to.content``
    (never ``content_inline`` -- see ``bridge.note_mirroring.
    social_relates_to``'s own docstring): unlike a pure repost
    (``_build_repost_message``), a quote-post's outer content is the
    QUOTER's own caption, not a copy of the quoted post, so
    ``content_inline``'s "the outer content already IS the referenced
    post" premise never holds here."""
    repository = request.app.state.repository
    existing = await repository.get_federated_event_by_ap_object(quote_uri)
    preview_text = ""
    full_content: dict[str, object] | None = None
    preview_image: dict[str, object] | None = None
    preview_video: dict[str, object] | None = None
    quoted_author_id: str | None = None
    quoted_ref: tuple[str, str] | None = None
    via = [request.app.state.config.synapse.server_name]
    post_link = quote_uri
    if existing is not None:
        preview_text, full_content, preview_image, preview_video = await _fetch_post_preview(request, existing)
        quoted_author_id = existing.author_actor_id
        post_link = matrix_to_link(existing.room_id, existing.event_id, via=via)
        quoted_ref = (existing.room_id, existing.event_id)
    else:
        try:
            quoted_obj = await fetch_actor(request, quote_uri)
        except RemoteActorFetchError:
            quoted_obj = None
        if quoted_obj is not None and quoted_obj.get("type") == "Note":
            quoted_author_id = _note_author(quoted_obj)
            imported_event = await _maybe_import_quoted_note(request, quoted_obj, quoted_author_id)
            if imported_event is not None:
                preview_text, full_content, preview_image, preview_video = await _fetch_post_preview(
                    request, imported_event
                )
                post_link = matrix_to_link(imported_event.room_id, imported_event.event_id, via=via)
                quoted_ref = (imported_event.room_id, imported_event.event_id)
            else:
                # Not imported (policy said no, or the import itself
                # failed) -- no local mirror exists for this quoted post
                # (quoted_ref stays None below), so there's no real event
                # ``content`` to hand back either -- m.social.relates_to
                # won't be attached regardless, per its own required
                # room_id/event_id.
                preview_text, _ = strip_to_matrix_message(
                    quoted_obj.get("content") or "", media_type=quoted_obj.get("mediaType")
                )
                if len(preview_text) > _PREVIEW_TEXT_LIMIT:
                    preview_text = preview_text[:_PREVIEW_TEXT_LIMIT].rstrip() + "…"

    quoted_sender: str | None = None
    quoted_displayname: str | None = None
    if quoted_author_id:
        quoted_handle, quoted_author_html = await actor_html_with_avatar(request, quoted_author_id)
        _, quoted_displayname, quoted_sender = await resolve_actor_matrix_identity(request, quoted_author_id)
    else:
        quoted_handle, quoted_author_html = quote_uri, html.escape(quote_uri)

    preview_media = preview_video or preview_image
    # _fetch_post_preview already returns "" (never the filename) for an
    # uncaptioned media post's text, so bool(preview_text) alone covers the
    # tracked-event branch; the filename comparison stays as a second guard
    # for the OTHER branch above (a fresh remote fetch via
    # strip_to_matrix_message, which never went through that filtering).
    media_filename = str(preview_media.get("filename") or "attachment") if preview_media is not None else None
    has_real_caption = bool(preview_text) and (media_filename is None or preview_text != media_filename)
    # The media becomes the event's own attachment (via
    # merge_quote_preview_attachment) unless the quoter's own already took
    # that slot -- only then does it need an inline fallback rendering here
    # instead, so it isn't dropped with nothing to show for it.
    show_media_inline = preview_media is not None and quoter_has_own_attachment

    quote_block_parts = []
    if has_real_caption:
        quote_block_parts.append(html.escape(preview_text))
    if show_media_inline:
        img_html = f'<img src="{html.escape(str(preview_media["mxc"]), quote=True)}" width="{_PREVIEW_IMAGE_SIZE}">'
        quote_block_parts.append(f"{img_html}<br>{html.escape(media_filename)}")
    quoted_block_html = f"<blockquote>{'<br>'.join(quote_block_parts)}</blockquote>" if quote_block_parts else ""

    plain_tail = f"\U0001F501 reposted {quoted_handle}'s post:"
    if has_real_caption:
        plain_tail += f"\n> {preview_text}"
    if show_media_inline:
        plain_tail += f"\n> {media_filename}"
    plain_tail += f"\n{post_link}"

    post_pill_html = f'<a href="{html.escape(post_link, quote=True)}">post</a>'
    html_tail = f"<p>\U0001F501 reposted {quoted_author_html}'s {post_pill_html}:</p>{quoted_block_html}"
    return QuotedPostRender(
        plain_tail=plain_tail, html_tail=html_tail, preview_image=preview_image, preview_video=preview_video,
        quoted_ref=quoted_ref, full_content=full_content,
        quoted_sender=quoted_sender, quoted_displayname=quoted_displayname,
    )


async def _quote_import_kwargs(request: Request, obj: dict) -> dict:
    """Pre-computes every ``import_note`` ``quote_*`` kwarg for ``obj``, if
    ``obj`` itself has a ``quoteUri``/``quoteUrl``/``_misskey_quote`` --
    shared by every call site in this module that mirrors ``obj`` as a flat
    post via ``import_note`` rather than through ``_handle_create``'s own
    top-level case (which renders this same ``_quoted_post_render`` result
    inline instead, since it never calls ``import_note`` for its own
    post). Returns ``{}`` (no quote kwargs to add) when ``obj`` has no
    quote field at all -- every caller can unconditionally splat this into
    its own ``import_note`` call.

    Without this, a quote-post imported any way OTHER than through
    ``_handle_create``'s own top-level ``Create`` handling -- the mention-
    only carve-out, an ancestor-chain's untracked root, or an ``Announce``'s
    reposted-object import -- silently lost every visible trace of being a
    repost/quote of something else, mirroring as nothing but its own
    (often near-empty, just a mention tag) caption. Confirmed live
    2026-11-06 for the ancestor-chain-root case: a quote-post whose target
    wasn't already tracked got imported as a thread's untracked root with
    none of this wired in, showing up with only its bare ``@mention`` and
    nothing else.

    Deliberately NOT applied to ``_maybe_import_quoted_note``'s own
    ``import_note`` call (the quote TARGET's import, inside
    ``_quoted_post_render`` itself) -- that target recursively having its
    OWN ``quoteUri`` would mean calling back into ``_quoted_post_render``
    from here, with no depth limit against a pathological (or malicious)
    quote cycle. Same "doesn't walk further" scope boundary that
    function's own docstring already draws for a quote target that's
    ALSO a reply."""
    quote_uri = _extract_quote_uri(obj)
    if not quote_uri:
        return {}
    quote_render = await _quoted_post_render(
        request, quote_uri, quoter_has_own_attachment=bool(extract_attachments(obj))
    )
    quote_social_relates_to = None
    if (
        request.app.state.config.bridge.set_msc4501_relates_to
        and quote_render.quoted_ref is not None
        and quote_render.quoted_sender is not None
    ):
        quoted_room_id, quoted_event_id = quote_render.quoted_ref
        quote_social_relates_to = social_relates_to(
            SOCIAL_REL_TYPE_REPOST, event_id=quoted_event_id, room_id=quoted_room_id,
            sender=quote_render.quoted_sender, displayname=quote_render.quoted_displayname,
            via=[request.app.state.config.synapse.server_name], content=quote_render.full_content,
        )
    return {
        "quote_uri": quote_uri,
        "quote_tail": (quote_render.plain_tail, quote_render.html_tail),
        "quote_social_relates_to": quote_social_relates_to,
        "quote_preview_image": quote_render.preview_image,
        "quote_preview_video": quote_render.preview_video,
    }


async def _maybe_handle_poll_vote(request: Request, obj: dict, activity: Activity) -> bool:
    """Called from ``_handle_create`` for any inbound ``Note`` shaped like a
    poll vote (``name`` + ``inReplyTo`` both set -- see that call site's own
    comment on why this has to run before the DM check). Returns ``True``
    only once this is POSITIVELY confirmed to be a vote -- by checking the
    resolved ``inReplyTo`` target's own live Matrix event type is actually
    ``org.matrix.msc3381.poll.start`` -- so an ordinary post that happens to
    set AS2's ``name`` (a legitimate, if rare, "subject line" field some
    non-Mastodon software uses) isn't misrouted here and silently dropped.

    Mirrors the vote as the voter's own ghost casting an
    ``org.matrix.msc3381.poll.response`` -- same resolve-ghost/join/send
    shape as ``_handle_like_or_emoji_react``/``_react_repost``. No local vote
    tallying happens here at all: Matrix's own poll widget already tallies
    only the LATEST response per sender, so this function's entire job is
    idempotent per-AP-vote-activity delivery of one ghost event each --
    letting Matrix do the counting, per this feature's own "same rules we
    use now" design (reuse the existing idempotency-by-source-id pattern
    already established for ``federated_events``/``reactions``, invent no
    new tallying logic)."""
    repository = request.app.state.repository
    target = await repository.get_federated_event_by_ap_object(obj["inReplyTo"])
    if target is None:
        return False

    config = request.app.state.config
    bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    synapse = request.app.state.synapse
    try:
        poll_event = await synapse.get_event(target.room_id, target.event_id, as_user_id=bot_mxid)
    except SynapseError:
        return False
    if poll_event.get("type") != "org.matrix.msc3381.poll.start":
        return False  # The tracked target isn't a poll -- an ordinary reply; let it fall through.

    vote_ap_id = activity.id or obj.get("id")
    if vote_ap_id and await repository.get_poll_vote_by_activity_id(vote_ap_id) is not None:
        return True  # Redelivered transaction -- already mirrored this exact vote.

    poll_start = (poll_event.get("content") or {}).get("org.matrix.msc3381.poll.start") or {}
    answer_id = next(
        (a["id"] for a in poll_start.get("answers", []) if a.get("org.matrix.msc1767.text") == obj["name"]), None
    )
    if answer_id is None:
        logger.info("Vote for an unrecognized option on %s; dropping", target.ap_object_id)
        return True

    resolved = await _resolve_and_invite_ghost(request, activity.actor, target.room_id)
    if resolved is None:
        return True
    ghost_mxid_, _actor_doc = resolved
    try:
        await synapse.join_room(target.room_id, as_user_id=ghost_mxid_)
        event_id = await synapse.send_message_event(
            target.room_id,
            {
                "org.matrix.msc3381.poll.response": {"answers": [answer_id]},
                "m.relates_to": {"rel_type": "m.reference", "event_id": target.event_id},
            },
            event_type="org.matrix.msc3381.poll.response",
            as_user_id=ghost_mxid_,
        )
    except SynapseError:
        logger.warning("Failed to mirror a poll vote from %s", activity.actor, exc_info=True)
        return True

    if vote_ap_id:
        await repository.record_poll_vote(
            PollVoteRecord(
                vote_activity_id=vote_ap_id,
                question_ap_object_id=target.ap_object_id,
                room_id=target.room_id,
                voter_actor_id=activity.actor,
                matrix_event_id=event_id,
            )
        )
    return True


# Minimum time between two live (non-closing) tally-reply refreshes for the
# SAME poll -- an in-process debounce, not persisted (losing it across a
# restart just means one extra refresh is allowed through right after,
# which is harmless). This is the actual spam guard: a remote instance
# (malicious or just buggy) could in principle re-send Update{Question}
# arbitrarily often while a poll stays open, and without this, EVERY one
# would cost a full get_relations fetch plus a Matrix edit/send. The check
# below runs before any Synapse call at all, so anything arriving inside
# the cooldown window costs nothing but a dict lookup. The final "closed"
# Update always bypasses this (see _handle_question_update) since it's a
# one-time terminal event, not something a burst of votes could trigger
# repeatedly -- it has its OWN separate spam guard (maybe_send_poll_end's
# own idempotency check), since a malicious server could otherwise still
# re-send a "closed" Update forever. This cooldown is specific to INBOUND,
# remote-triggered refreshes -- the user-triggered paths (a local vote, or
# ";refresh poll") go through refresh_poll_tallies instead, which doesn't
# need it (see that function's own docstring for why)."""
_TALLY_REFRESH_COOLDOWN_SECONDS = 60.0
_last_tally_refresh_at: dict[str, float] = {}


async def _handle_question_update(request: Request, obj: dict) -> None:
    """Mirrors a remote poll's own author updating it: a live tally
    refresh (Mastodon periodically re-sends the Question with updated vote
    counts while it's still open) gets reflected as an edited thread reply
    under the poll (see ``bridge.note_mirroring.upsert_poll_tally_reply``);
    the terminal ``closed`` update ADDITIONALLY sends a real
    ``org.matrix.msc3381.poll.end`` event (see
    ``bridge.note_mirroring.maybe_send_poll_end``).

    Live refreshes are debounced in-process per poll (see
    ``_TALLY_REFRESH_COOLDOWN_SECONDS``, checked before any Synapse call at
    all) -- the actual spam guard, since this is entirely remote-triggered
    and this bridge doesn't get to decide how often a hostile or just
    buggy remote instance re-sends these. A ``closed`` update's own spam
    guard lives in ``maybe_send_poll_end`` instead (idempotent, no new DB
    state)."""
    ap_object_id = obj.get("id")
    if not ap_object_id:
        return
    repository = request.app.state.repository
    target = await repository.get_federated_event_by_ap_object(ap_object_id)
    if target is None:
        return
    remote_room = await repository.get_remote_actor_room_by_room_id(target.room_id)
    if remote_room is None:
        return

    if not obj.get("closed"):
        now = time.monotonic()
        if now - _last_tally_refresh_at.get(ap_object_id, 0.0) < _TALLY_REFRESH_COOLDOWN_SECONDS:
            return
        _last_tally_refresh_at[ap_object_id] = now
        tallies = extract_poll_tallies(obj)
        if tallies is None:
            return
        thread_children = await find_poll_thread_children(request, target)
        await upsert_poll_tally_reply(
            request, target=target, tallies=tallies, thread_children=thread_children,
        )
        return

    # Terminal "closed" update.
    _last_tally_refresh_at.pop(ap_object_id, None)
    thread_children = await find_poll_thread_children(request, target)
    if any(e.get("type") == POLL_END_EVENT_TYPE for e in thread_children):
        return  # already processed this poll's close -- a redelivered/repeated Update

    tallies = extract_poll_tallies(obj)
    if tallies is not None:
        await upsert_poll_tally_reply(
            request, target=target, tallies=tallies, thread_children=thread_children,
        )
    await maybe_send_poll_end(
        request, target=target, ghost_user_id=remote_room.ghost_user_id, thread_children=thread_children,
    )


async def _resolve_video_remote_room(request: Request, video: dict):
    """Fall back to a ``Video`` object's own ``attributedTo`` entries
    (owner ``Person`` + channel ``Group``, real PeerTube convention) to
    find a Remote User Room, for whichever of the two actors this bridge
    actually has one for -- see the call site's own comment for why the
    primary ``activity.actor`` lookup can legitimately miss even for a
    genuinely relevant video."""
    repository = request.app.state.repository
    attributed = video.get("attributedTo")
    if isinstance(attributed, dict):
        attributed = [attributed]
    if not isinstance(attributed, list):
        return None
    for entry in attributed:
        if isinstance(entry, dict):
            actor_id = entry.get("id")
        elif isinstance(entry, str):
            actor_id = entry
        else:
            continue
        if not isinstance(actor_id, str):
            continue
        room = await repository.get_remote_actor_room(actor_id)
        if room is not None:
            return room
    return None


async def _handle_create(request: Request, username: str, activity: Activity, *, force: bool = False) -> None:
    """Mirror an inbound ``Create(Note)`` into the author's Remote User
    Room -- but only if someone here actually follows them, UNLESS the
    post mentions a local user (``note_mentions_local_actor``), in which
    case it's imported anyway (just this one post, not their ongoing
    stream) purely so that mention can be surfaced -- see
    ``bridge.note_mirroring.import_note``/``notify_mentioned_locals``.
    Without that exception, a total stranger mentioning a local user would
    otherwise be silently dropped before mention-handling ever ran.

    ``force`` (only ever passed by ``bridge.commands``' ``;backfill``, for
    a post it fetched directly from a Remote User Room's own actor's
    outbox/replies, never from a live inbox delivery) skips the
    "does anyone actually follow them" relevance gate entirely -- same
    reasoning ``import`` already carves out for a single post: running the
    command against an already-existing Remote User Room is itself the
    relevance signal, the same way linking to a post is. Never bypasses
    dedup (``federated_events``) or the requirement that a Remote User Room
    already exist for this actor -- it still won't provision one.

    A Note addressed as a private/direct message (``note_is_direct_message``)
    is diverted before any of that: straight into a dedicated 1:1 DM room
    with ``username`` (see ``mirror_direct_message``), never the shared
    Remote User Room and never ``username``'s own Profile Room -- even
    though a DM is routinely structured as an AP reply to a public post (the
    common way to start one on Mastodon), which would otherwise land it in
    whichever room mirrors that parent, visible to anyone else who's been
    invited into it. This has to run before the reply-chain check below,
    since that's exactly the path that would otherwise catch it.

    ``activity.object`` is resolved via ``_resolve_object`` (fetching it if
    it's only a bare IRI, same as ``_handle_announce_locked`` already does
    for an Announce's own object) rather than requiring an already-embedded
    dict -- GoToSocial's own outbox represents a Create's object as a bare
    IRI (confirmed live 2026-10-10 against a real account), and its live
    inbox deliveries use the identical shape: every Create from a followed
    GoToSocial account was silently dropped right here, with no log trace
    at any level, since the dict-only check simply treated a bare-string
    object as "nothing to mirror" and returned. ``;backfill``/``;import``
    already resolved this correctly for their own outbox-fetched items
    (``bridge.commands._note_from_item``) -- this was the one remaining
    path still requiring an embedded object, which is why backfilling a
    GoToSocial account's past posts worked while its new ones, delivered
    live, never arrived at all."""
    repository = request.app.state.repository
    obj = await _resolve_object(request, activity.object)
    if obj is None:
        return

    if obj.get("type") == "ChatMessage":
        # Pleroma/Akkoma's "Chats" -- a distinct instant-messaging concept
        # from a Note-based direct message (see bridge.chat_bridge and
        # Actor.accepts_chat_messages) -- diverted before the Note-only
        # check below, into its own dedicated room type
        # (mirror_chat_message/ActorRepository.get_ghost_chat_room), never
        # the same room a Note-based DM with the same person would use.
        actor_record = await _resolve_dm_recipient(request, username, obj, activity)
        if actor_record is None:
            logger.info("Could not resolve a local recipient for a chat message from %s", activity.actor)
            return
        await mirror_chat_message(
            request, chat_message=obj, author_actor_id=activity.actor,
            recipient_matrix_user_id=actor_record.matrix_user_id, recipient_username=actor_record.username,
        )
        return

    if obj.get("type") == "Question":
        # A poll -- mirrored as a real Matrix poll (see import_question),
        # not text. Same relevance gate as an ordinary Note below, just
        # applied here since a Question never reaches that check (it isn't
        # "Note", so it would otherwise just be silently dropped at the
        # gate right below this branch).
        if not force and not await repository.is_anyone_following(activity.actor):
            logger.info("Dropping Question from an actor nobody here follows: %s", activity.actor)
            return
        try:
            author_doc = await fetch_actor(request, activity.actor)
        except RemoteActorFetchError:
            author_doc = {}
        await import_question(request, question=obj, author_actor_id=activity.actor, author_doc=author_doc)
        return

    if obj.get("type") == "Video":
        # A followed PeerTube channel's or account's own video upload --
        # mirrored as a post the same way a followed account's ordinary
        # Note is (see import_video), not silently dropped the way any
        # other non-Note object here still is. Same relevance gating as
        # an ordinary top-level Note below: is_anyone_following, AND a
        # real Remote User Room already resolved (both checked there too,
        # just inlined here since Video never reaches that shared code --
        # see project_peertube_channel_following_scoping). Real PeerTube
        # sends this Create to the ACCOUNT's own followers, distinct from
        # the Announce a CHANNEL's followers get instead -- see the
        # Announce-side handling in _handle_announce_locked below for the
        # other half of the same choreography.
        if not force and not await repository.is_anyone_following(activity.actor):
            logger.info("Dropping Video Create from an actor nobody here follows: %s", activity.actor)
            return
        remote_room = await repository.get_remote_actor_room(activity.actor)
        if remote_room is None:
            # activity.actor is the OWNER here (see this Create's own
            # comment above), but ";backfill" run from inside a followed
            # CHANNEL's own Remote User Room (force=True) fetches that
            # channel's outbox, which carries these exact Create(Video)
            # entries -- authored by the owner, not the channel, so the
            # owner's own room genuinely may not exist even though the
            # channel's does. Fall back to the video's own attributedTo
            # (owner Person + channel Group, real PeerTube convention) so
            # a video lands in whichever of the two was actually followed.
            remote_room = await _resolve_video_remote_room(request, obj)
        if remote_room is None:
            logger.info("No Remote User Room mapped for %s; dropping Video Create", activity.actor)
            return
        await import_video(request, video=obj, author_actor_id=activity.actor, remote_room=remote_room)
        return

    # A poll vote is wire-identical to a DM in shape (privately addressed to
    # just one recipient -- the poll's author) EXCEPT it also carries `name`
    # (the chosen option's exact text) and `inReplyTo` (the Question's own
    # id) -- checked, and positively confirmed by resolving the target and
    # checking ITS live Matrix event type is actually a poll (not just any
    # tracked post -- some non-Mastodon software sets `name` as an ordinary
    # "subject line" on unrelated posts), before the DM check below, since
    # it WOULD otherwise be misclassified as a DM. Accepts either "Note" or
    # "Answer" as the object type -- Mastodon doesn't care/sends "Note";
    # Pleroma/Akkoma REQUIRE "Answer" to count a vote at all on their own
    # end (confirmed in their side_effects.ex), and their own voters send
    # it that way too, so both must be recognized here.
    if obj.get("type") in ("Note", "Answer") and obj.get("name") and obj.get("inReplyTo"):
        if await _maybe_handle_poll_vote(request, obj, activity):
            return
        # Not actually a vote (target isn't tracked, or isn't a poll) --
        # fall through to ordinary Note handling below.

    if obj.get("type") != "Note":
        return

    if note_is_direct_message(obj, extra_to=activity.to, extra_cc=activity.cc):
        actor_record = await _resolve_dm_recipient(request, username, obj, activity)
        if actor_record is None:
            logger.info("Could not resolve a local recipient for a direct message from %s", activity.actor)
            return
        # Best-effort header for the common "started a DM by replying to a
        # public post" case -- mirror_direct_message itself only applies
        # this if it DOESN'T end up threading within the DM room (see its
        # own docstring); resolving it here either way is cheap insurance
        # against a DM landing with zero indication of what it replied to.
        dm_in_reply_to = obj.get("inReplyTo")
        dm_reply_header = None
        if dm_in_reply_to:
            dm_context = await _resolve_reply_header_context(request, in_reply_to_ap=dm_in_reply_to, obj=obj)
            dm_reply_header = _render_reply_header(dm_context)
        await mirror_direct_message(
            request, note=obj, author_actor_id=activity.actor, recipient_matrix_user_id=actor_record.matrix_user_id,
            recipient_username=actor_record.username, reply_header=dm_reply_header,
        )
        return

    # Set only when a reply couldn't actually be threaded (its ancestor
    # chain turned out unusable, or resolved fine but we declined to import
    # it) -- (parent_handle, parent_author_html, external_link) for the
    # "⤵️ Reply to" header the ordinary top-level path below adds in that
    # case, via _resolve_reply_header_context further down. The first two
    # elements are None only when even that can't name an author at all --
    # rendered as a nameless "in reply to this post" instead.
    unresolved_reply_context: tuple[str | None, str | None, str] | None = None

    in_reply_to_ap = obj.get("inReplyTo")
    if in_reply_to_ap:
        chain = await _resolve_ancestor_chain(request, in_reply_to_ap)
        if chain is not None:
            # A reply to something we already track (possibly several
            # never-seen ancestors up the chain, backfilled here first, e.g.
            # a third-party reply nobody here follows that a followed
            # account later replied to in turn) -- goes into that post's own
            # room as a threaded reply, regardless of whether we (or anyone)
            # follow the replier: replies routinely come from accounts
            # nobody here follows at all.
            parent, missing_ancestors = chain
            imported_root = False
            if parent is None and not force and not await repository.is_anyone_following(activity.actor):
                # Nobody follows the replier AND the conversation is
                # untracked: nothing about this Create is relevant here,
                # and the inbox has no sender auth -- taking the import
                # path below anyway would let any server provision
                # ghosts/Remote User Rooms on this bridge at will just by
                # POSTing reply-shaped Creates. Skip it and fall through
                # to the ordinary relevance gate below (which drops the
                # post, or imports just this one post if it mentions a
                # local user). A TRACKED-parent chain deliberately does
                # not require the replier be followed -- a third-party
                # reply into a conversation we already mirror is relevant
                # because the conversation is.
                pass
            else:
                # Either a tracked ancestor was already found, or the chain
                # reached the conversation's true root untracked --
                # _backfill_ancestor_chain imports/mirrors whatever's
                # missing either way (user-requested, 2026-07-04: a reply
                # into a wholly untracked conversation used to land as a
                # STANDALONE post, silently severed from it -- see that
                # helper's own docstring).
                parent, imported_root = await _backfill_ancestor_chain(request, parent, missing_ancestors)
            if parent is not None:
                reply_event = await _mirror_note_as_reply(request, obj, parent, activity.actor)
                if reply_event is not None:
                    # Only for a genuinely fresh reply reaching this point
                    # live -- not _backfill_ancestor_chain's own backfilled
                    # ancestors, nor an ancestor-chain/;import/Lemmy/group
                    # replay of _mirror_note_as_reply's OTHER call sites,
                    # where notifying about a possibly months-old reply
                    # would be noise rather than news. _notify_post_owner
                    # already no-ops for anything but a genuinely local
                    # target, so this is safe to call unconditionally.
                    try:
                        replier_actor_doc = await fetch_actor(request, activity.actor)
                    except RemoteActorFetchError:
                        replier_actor_doc = {}
                    await _notify_post_owner(
                        request, target=parent, actor_id=activity.actor, actor_doc=replier_actor_doc,
                        verb_phrase="replied to your post",
                    )
                    if imported_root:
                        # The reply's author previously had this post show up
                        # in their OWN room (as the severed standalone), so
                        # keep that room's timeline complete with an
                        # annotated copy pointing back at the thread it
                        # actually lives in. Unconditional: predates and is
                        # independent of reply_cross_post_mode below.
                        await _echo_reply_in_own_room(
                            request, note=obj, reply_event=reply_event, parent=parent, author_actor_id=activity.actor
                        )
                    else:
                        # A reply into a conversation already tracked here
                        # one way or another: optionally ALSO echo it into
                        # the replier's own room (user-requested, 2026-10-12;
                        # see bridge.config.BridgeSection.reply_cross_post_mode).
                        cross_post_mode = request.app.state.config.bridge.reply_cross_post_mode
                        if cross_post_mode != "off":
                            await _echo_reply_in_own_room(
                                request, note=obj, reply_event=reply_event, parent=parent,
                                author_actor_id=activity.actor, create_room_if_missing=cross_post_mode == "always",
                            )
                return

        # No real thread to build -- either the chain itself is unusable (a
        # broken/inaccessible ancestor somewhere up it, or one deeper than
        # max_depth), or it resolved just fine but we deliberately declined
        # to import it (nobody follows the replier and the conversation was
        # untracked -- see the "pass" branch above). Still worth a header
        # pointing at whichever immediate parent we can identify, rather
        # than mirroring this as a context-free standalone post: confirmed
        # live 2026-07-15 that a reply whose direct parent was perfectly
        # fine mirrored with no header at all, purely because a MUCH older
        # ancestor several hops further up the same thread (on a third,
        # unrelated instance) turned out to be a genuine 404 for everyone,
        # not just us -- nothing about that should erase the fact that THIS
        # post visibly replies to a real, perfectly fine, still-reachable
        # post one hop up. known_parent_note reuses the chain walk's own
        # already-fetched copy of that immediate parent when we have one
        # (the declined-import case) instead of a second, redundant fetch
        # of the exact same URL -- confirmed live 2026-09-30: a reply into
        # an untracked, unfollowed-replier conversation lost its header
        # entirely, apparently to a transient failure on that avoidable
        # second fetch, with nothing in the logs to show it (see
        # project_reply_ordering_race).
        known_parent_note = missing_ancestors[-1] if (chain is not None and missing_ancestors) else None
        unresolved_reply_context = await _resolve_reply_header_context(
            request, in_reply_to_ap=in_reply_to_ap, obj=obj, known_parent_note=known_parent_note,
        )

    # Extracted early (not just where it's used for rendering, below) since
    # a quote of a post we already track is itself a relevance signal --
    # see the "followed" branch right after this.
    quote_uri = _extract_quote_uri(obj)
    quoted_target = await repository.get_federated_event_by_ap_object(quote_uri) if quote_uri else None

    followed = force or await repository.is_anyone_following(activity.actor)
    if not followed and quoted_target is None:
        if not note_mentions_local_actor(request, obj):
            logger.info("Dropping Create from an actor nobody here follows: %s", activity.actor)
            return
        # Nobody follows this account, but this post mentions a local
        # user -- import just this one post (same as the `import` command;
        # creates/reuses a Remote User Room for the author on demand) so
        # the mention can still be surfaced, without starting to mirror
        # their entire ongoing post stream the way actually following them
        # would. import_note does its own dedup (redelivery-safe) and runs
        # notify_mentioned_locals itself. Reuses unresolved_reply_context
        # (already resolved above, if this post is ALSO a reply we
        # couldn't thread) as import_note's own reply_header -- import_note
        # never walks inReplyTo itself, so without this, a reply that only
        # reaches us via this mention carve-out would mirror with zero
        # indication it's a reply at all (confirmed missing 2026-10-01).
        try:
            author_doc = await fetch_actor(request, activity.actor)
        except RemoteActorFetchError:
            author_doc = {}
        reply_header = _render_reply_header(unresolved_reply_context) if unresolved_reply_context is not None else None
        await import_note(
            request, note=obj, author_actor_id=activity.actor, author_doc=author_doc, reply_header=reply_header,
            **await _quote_import_kwargs(request, obj),
        )
        return

    if followed:
        remote_room = await repository.get_remote_actor_room(activity.actor)
        if remote_room is None:
            logger.info("No Remote User Room mapped for %s; dropping Create", activity.actor)
            return
    else:
        # Not followed, but quotes a post we already track -- just as
        # relevant regardless of follow status, same reasoning as
        # _handle_announce's own reposted_target carve-out ("anyone on the
        # fediverse can repost a public post, not just people the poster
        # follows back"). Misskey in particular sends a plain renote (no
        # comment at all) this way -- a quoting Create, never an Announce --
        # so without this carve-out one from an account nobody here follows
        # was silently dropped with zero acknowledgment on the original
        # post at all (confirmed live 2026-07-10). Provisions a Remote User
        # Room for the quoter on demand, same as the mention carve-out
        # above -- just without diverting into import_note's simpler,
        # non-quote-rendering pipeline, so it still gets a real "reposted
        # Y's post" card below instead of just its own (often blank, for a
        # commentless renote) content.
        try:
            author_doc = await fetch_actor(request, activity.actor)
        except RemoteActorFetchError:
            author_doc = {}
        remote_room, _ = await ensure_remote_actor_room(
            request, author_actor_id=activity.actor, author_doc=author_doc, inviter=None,
        )
        if remote_room is None:
            return

    ap_object_id = obj.get("id")
    if ap_object_id and await repository.get_federated_event_by_ap_object(ap_object_id) is not None:
        # Already mirrored -- following is tracked per local actor now, so if
        # more than one person here independently follows the same account,
        # its server may deliver the same post once per follower (once per
        # inbox/shared-inbox recipient); only the first delivery should
        # actually create anything.
        return

    if quoted_target is not None:
        # A quote-post targeting something we already track is functionally
        # a repost, even though the wire shape is an ordinary Create rather
        # than an Announce -- give it the exact same "notify + 🔁 react on
        # the original" treatment _handle_announce gives a real Announce
        # repost (see its own identical reposted_target handling), so the
        # post's owner finds out regardless of which shape their reposter's
        # software happens to use. Placed AFTER the redelivery dedup check
        # right above (not up in the relevance gate, where quoted_target is
        # first computed) specifically so a redelivered/re-processed copy
        # of the SAME quote note can't double-notify -- confirmed live
        # 2026-07-10: a quote-post from an unfollowed Misskey account
        # created its author's Remote User Room and repost card exactly as
        # intended, but produced no notification at all, since nothing
        # here previously called _notify_post_owner for a quote.
        try:
            quoter_actor_doc = await fetch_actor(request, activity.actor)
        except RemoteActorFetchError:
            quoter_actor_doc = {}
        await _notify_post_owner(
            request, target=quoted_target, actor_id=activity.actor, actor_doc=quoter_actor_doc,
            verb_phrase="reposted your post",
        )
        await _react_repost(request, quoted_target, activity.actor)

    mentions = await resolve_mention_pills(request, room_id=remote_room.room_id, note=obj)
    plain, safe_html = strip_to_matrix_message(
        obj.get("content") or "", mention_pills=mentions.pills, media_type=obj.get("mediaType"),
    )
    if safe_html:
        safe_html = await inline_custom_emoji(
            request.app.state.http_client, request.app.state.synapse, repository,
            safe_html, obj.get("tag") or [], subject_id=ap_object_id,
        )

    # Computed up front (rather than where it's actually attached, below)
    # since _quoted_post_render needs to know whether the quoting post has
    # an attachment of its own BEFORE it decides how to render the quoted
    # post's -- see its docstring.
    attachments = extract_attachments(obj)

    # quote_uri itself was already extracted above, for the relevance gate.
    quote_plain_tail = quote_html_tail = ""
    quote_preview_image: dict[str, object] | None = None
    quote_preview_video: dict[str, object] | None = None
    quote_render: QuotedPostRender | None = None
    if quote_uri:
        # A genuine quote-post (Akkoma/Pleroma/Fedibird/Misskey-family --
        # see Note.quote_uri's own docstring) -- some of those append a
        # plain-text "RT: <link>"-shaped fallback to their OWN content for
        # receivers that don't understand the quote fields, which is
        # exactly what we'd otherwise just mirror verbatim. Strip that tail
        # and render our own explicit "reposted Y's post" line plus a
        # preview instead, same convention as our own outbound ;repost (see
        # bridge.commands._handle_repost).
        plain = _strip_quote_tail(plain, quote_uri)
        if safe_html:
            safe_html = _strip_quote_tail_html(safe_html, quote_uri)
        quote_render = await _quoted_post_render(
            request, quote_uri, quoter_has_own_attachment=bool(attachments)
        )
        quote_plain_tail = quote_render.plain_tail
        quote_html_tail = quote_render.html_tail
        quote_preview_image = quote_render.preview_image
        quote_preview_video = quote_render.preview_video

    message_content: dict = {"msgtype": "m.text", "body": plain}
    if quote_plain_tail:
        message_content["body"] += f"\n\n{quote_plain_tail}"
    if (safe_html and safe_html != plain) or quote_html_tail:
        message_content["format"] = "org.matrix.custom.html"
        message_content["formatted_body"] = (safe_html or html.escape(plain)) + quote_html_tail
    if unresolved_reply_context is not None:
        # Wraps whatever body/formatted_body already got built above (quote
        # tail included, if this was ALSO a quote-post) -- applied last so
        # it never has to know about or reorder around that logic, same
        # "prepend a header, everything else stays exactly as it would
        # otherwise be" shape as _echo_reply_in_own_room's own header,
        # just with an EXTERNAL link (no Matrix event exists for this
        # parent -- that's the whole reason this branch runs at all)
        # instead of a matrix.to one.
        header_plain, header_html = _render_reply_header(unresolved_reply_context)
        message_content["body"] = f"{header_plain}\n\n{message_content['body']}".strip()
        message_content["format"] = "org.matrix.custom.html"
        existing_html = message_content.get("formatted_body") or (html.escape(plain) if plain else "")
        message_content["formatted_body"] = header_html + existing_html
    if (
        request.app.state.config.bridge.set_msc4501_relates_to
        and quote_render is not None
        and quote_render.quoted_ref is not None
        and quote_render.quoted_sender is not None
    ):
        quoted_room_id, quoted_event_id = quote_render.quoted_ref
        message_content[SOCIAL_RELATES_TO_FIELD] = social_relates_to(
            SOCIAL_REL_TYPE_REPOST,
            event_id=quoted_event_id,
            room_id=quoted_room_id,
            sender=quote_render.quoted_sender,
            displayname=quote_render.quoted_displayname,
            via=[request.app.state.config.synapse.server_name],
            content=quote_render.full_content,
        )
        # A compliant client's replacement for body/formatted_body: just the
        # quoter's OWN added commentary, not the "🔁 reposted X's post: ..."
        # tail appended above (already fully captured on the far end via
        # m.social.relates_to itself) -- see SOCIAL_BODY_FIELD's own
        # docstring. Left out for a quote with no words at all; one with
        # media of its own gets an empty one later
        # (mark_wordless_attachment), so the media isn't captioned with
        # this fallback.
        if plain:
            message_content[SOCIAL_BODY_FIELD] = plain
            if "formatted_body" in message_content:
                message_content[SOCIAL_FORMATTED_BODY_FIELD] = safe_html or html.escape(plain)
    if mentions.mentioned_locals:
        # A pill alone (the <a href="matrix.to/..."> in formatted_body,
        # above) only makes the mention a clickable link -- an intentional
        # mention (MSC3952) is what actually highlights/notifies the
        # tagged user's client, and nothing sets that unless we do.
        message_content["m.mentions"] = {"user_ids": [a.matrix_user_id for a in mentions.mentioned_locals]}
    source_url = _source_post_url(obj)
    if source_url:
        message_content["external_url"] = source_url
    handle_content = await event_external_handle_content(request, activity.actor)
    if handle_content:
        message_content[EXTERNAL_HANDLE_FIELD] = handle_content

    # Only the first attachment (if any) is embedded as real Matrix media --
    # see attach_media_to_content's docstring for why the rest are appended
    # as plain links instead of split into their own separate events: an
    # ActivityPub post always maps to exactly one Matrix event.
    message_content, _ = await _attach_media_to_content(request, message_content, attachments)
    # Only takes effect if the quoting post above had no attachment of its
    # own to keep -- see merge_quote_preview_attachment's docstring.
    message_content = merge_quote_preview_attachment(
        message_content, preview_image=quote_preview_image, preview_video=quote_preview_video
    )

    federation_config = request.app.state.config.federation
    create_event_type = mirrored_post_event_type(request.app.state.config)
    mark_wordless_attachment(message_content, has_own_attachment=bool(attachments))
    strip_social_body_for_post_event_type(message_content, create_event_type)
    try:
        event_id = await request.app.state.synapse.send_message_event(
            remote_room.room_id, message_content, as_user_id=remote_room.ghost_user_id,
            event_type=create_event_type,
            ts=resolve_event_ts(
                obj, max_clock_skew=federation_config.max_clock_skew,
                max_backdate_days=federation_config.max_backdate_days,
            ),
        )
    except SynapseError:
        logger.warning("Failed to mirror post from %s", activity.actor, exc_info=True)
        return

    if ap_object_id:
        await repository.record_federated_event(
            FederatedEvent(
                event_id=event_id,
                room_id=remote_room.room_id,
                ap_object_id=ap_object_id,
                author_actor_id=activity.actor,
            )
        )

    await notify_mentioned_locals(
        request,
        mentioned=mentions.mentioned_locals,
        room_id=remote_room.room_id,
        event_id=event_id,
        author_actor_id=activity.actor,
    )


async def _resolve_ancestor_chain(
    request: Request, in_reply_to_id: str, *, max_depth: int = 25
) -> tuple[FederatedEvent | None, list[dict]] | None:
    """Walk *up* an AP reply chain starting from ``in_reply_to_id``, fetching
    any ancestor Note we don't already track, until reaching one we do --
    or the conversation's true root.

    This is what lets a third-party reply from an account nobody here
    follows still get bridged: if a followed account's later post replies
    to (or itself gets replied to by, once *that* reply's own later replies
    arrive) something we've never seen, fetching it on demand discovers who
    actually wrote it and what it was replying to, all the way back to a
    post we already mirror.

    Three outcomes:

    ``(nearest_tracked_ancestor, missing_notes)`` -- the chain reached a
    post we already mirror; ``missing_notes`` is the previously-unknown
    ancestors in oldest-first order (so a caller can mirror them in
    sequence, each becoming the parent of the next).

    ``(None, chain_notes)`` -- the chain reached the conversation's TRUE
    ROOT (a fetched Note with no ``inReplyTo`` of its own) without touching
    anything we track. ``chain_notes[0]`` is that root; the caller can
    import it to create an anchor (see ``_handle_create``'s reply branch)
    rather than dropping the whole chain on the floor the way this
    function itself used to.

    ``None`` -- the chain is unusable: an inaccessible/deleted/non-Note
    ancestor, or deeper than ``max_depth``. Nothing to thread against and
    nothing importable either.

    ``max_depth`` only matters on a genuinely cold walk -- once ANYTHING in
    a conversation is tracked (including a post that itself only fell
    through to a bare, unthreaded mirror because IT hit this same ceiling
    first -- see ``_handle_create``'s reply branch), a later reply into the
    same conversation resolves in one cheap DB lookup regardless of how
    deep the full chain actually is, since the walk stops there rather
    than continuing to the true root. Raised from 10 to 25 on 2026-07-08
    after a real 13-hop multi-actor conversation (no deleted/inaccessible
    ancestor, just a long thread) exceeded the old ceiling on its first,
    coldest reply and permanently missed being threaded -- nothing
    retroactively re-threads a post already mirrored bare once a later
    reply's own walk backfills the rest of the conversation around it.
    Each extra hop of headroom costs one more live AP fetch in the worst
    case (a chain that's actually unusable -- deleted/inaccessible/beyond
    even this), so this is a tradeoff, not a fix for arbitrarily long
    conversations; a still-deeper one can still exceed it."""
    repository = request.app.state.repository
    missing: list[dict] = []
    current_id = in_reply_to_id
    for _ in range(max_depth):
        parent = await repository.get_federated_event_by_ap_object(current_id)
        if parent is not None:
            return parent, list(reversed(missing))

        note = await _resolve_object(request, current_id)
        if note is None or note.get("type") != "Note":
            return None  # inaccessible, deleted, or not actually a Note

        missing.append(note)
        next_id = note.get("inReplyTo")
        if not next_id:
            return None, list(reversed(missing))  # untracked root -- importable anchor candidate
        current_id = next_id
    return None  # gave up -- chain deeper than we're willing to fetch


async def _backfill_ancestor_chain(
    request: Request, parent: FederatedEvent | None, missing_ancestors: list[dict]
) -> tuple[FederatedEvent | None, bool]:
    """Given one outcome of ``_resolve_ancestor_chain`` -- an already-tracked
    ``parent`` if the chain reached one, or ``None`` if it reached the
    conversation's untracked TRUE ROOT instead (with ``missing_ancestors``
    the previously-unknown notes either way, oldest-first) -- actually
    mirror whatever's missing and return the ``(parent, imported_root)`` a
    caller's own reply should thread onto.

    If ``parent`` came in ``None``, imports ``missing_ancestors[0]`` (the
    root) as a fresh post -- creating a Remote User Room/ghost for its
    author on demand, exactly like the ``import`` command does for a single
    post -- unconditionally: no "does anyone follow this account" gate,
    since a caller only reaches this at all once it's already decided the
    chain is worth walking (``_handle_create`` checks that itself first;
    ``bridge.commands``' ``import`` command doesn't need to, since running
    it IS the relevance signal, same reasoning as that command's own
    single-post case). Every remaining ancestor is then threaded onto that
    in turn, each becoming the parent of the next.

    ``imported_root`` is ``True`` only when the untracked-root import above
    actually ran (vs. an already-tracked ancestor being found) -- used by
    ``_handle_create`` to decide whether an echo-in-own-room is needed
    afterward.

    Returns ``(None, False)`` if the root's author can't be determined or
    the import itself fails outright. If a LATER ancestor can't be
    attributed to anyone, or fails to mirror, backfilling stops there but
    whatever ancestor WAS reached is still returned as ``parent`` -- a
    partial backfill beats none."""
    imported_root = False
    if parent is None:
        root_note = missing_ancestors[0]
        root_author = _note_author(root_note)
        if root_author is None:
            return None, False
        try:
            root_author_doc = await fetch_actor(request, root_author)
        except RemoteActorFetchError:
            root_author_doc = {}
        imported = await import_note(
            request, note=root_note, author_actor_id=root_author, author_doc=root_author_doc,
            **await _quote_import_kwargs(request, root_note),
        )
        parent = imported.federated_event
        if parent is None:
            return None, False
        imported_root = True
        missing_ancestors = missing_ancestors[1:]
    for ancestor_note in missing_ancestors:
        ancestor_author = _note_author(ancestor_note)
        if ancestor_author is None:
            break  # can't attribute it to anyone -- stop backfilling, but still thread onto whichever parent we reached
        mirrored = await _mirror_note_as_reply(request, ancestor_note, parent, ancestor_author)
        if mirrored is None:
            break  # couldn't mirror this ancestor -- attach directly to whichever parent we did reach
        parent = mirrored
    return parent, imported_root


async def _mirror_note_as_reply(
    request: Request, note: dict, parent: FederatedEvent, author_actor_id: str
) -> FederatedEvent | None:
    """Mirror ``note`` into ``parent``'s room as a threaded reply from a
    ghost representing ``author_actor_id`` -- who we may not otherwise
    follow or have any existing room for at all. Returns the FederatedEvent
    recorded for it (so a caller backfilling a whole missing ancestor chain
    can use it as the next parent), or None if mirroring failed outright.

    Dedups against an existing record for this exact note the same way
    ``import_note`` does (checked first, before doing any of the
    ghost/room/send work below) -- none of this function's three call sites
    (a fresh reply, an ancestor-chain backfill, or ``bridge.commands``'
    ``import``) otherwise guarantee ``note`` hasn't already been mirrored by
    an earlier pass, e.g. a redelivered transaction, or reaching the same
    note via two different paths (an ancestor backfilled here, then later
    also arriving as its own top-level Create). Without this, a second
    ``record_federated_event`` for the same ``ap_object_id`` would collide
    with the first's now-primary row."""
    repository = request.app.state.repository
    synapse = request.app.state.synapse

    ap_object_id = note.get("id")
    if ap_object_id:
        existing = await repository.get_federated_event_by_ap_object(ap_object_id)
        if existing is not None:
            return existing

    resolved = await _resolve_and_invite_ghost(request, author_actor_id, parent.room_id)
    if resolved is None:
        logger.info("Could not resolve a ghost for reply from %s; dropping", author_actor_id)
        return None
    ghost_mxid_, _actor_doc = resolved

    # Unlike a follower announcement, we're about to post as this ghost right
    # now -- can't wait on the usual invite-then-async-auto-accept path (see
    # _resolve_and_invite_ghost), so force the join synchronously here.
    try:
        await synapse.join_room(parent.room_id, as_user_id=ghost_mxid_)
    except SynapseError:
        logger.info("Could not join reply ghost %s into %s", ghost_mxid_, parent.room_id, exc_info=True)
        return None

    mentions = await resolve_mention_pills(request, room_id=parent.room_id, note=note)
    plain, safe_html = strip_to_matrix_message(
        note.get("content") or "", mention_pills=mentions.pills, media_type=note.get("mediaType"),
    )
    if safe_html:
        safe_html = await inline_custom_emoji(
            request.app.state.http_client, request.app.state.synapse, repository,
            safe_html, note.get("tag") or [], subject_id=ap_object_id,
        )
    message_content: dict = {
        "msgtype": "m.text",
        "body": plain,
        "m.relates_to": thread_reply_relates_to(
            event_id=parent.event_id, thread_root_event_id=parent.thread_root_event_id
        ),
    }
    if safe_html and safe_html != plain:
        message_content["format"] = "org.matrix.custom.html"
        message_content["formatted_body"] = safe_html
    if mentions.mentioned_locals:
        # See _handle_create's identical reasoning: the pill alone doesn't
        # notify/highlight the tagged user, an intentional mention does.
        message_content["m.mentions"] = {"user_ids": [a.matrix_user_id for a in mentions.mentioned_locals]}
    source_url = _source_post_url(note)
    if source_url:
        message_content["external_url"] = source_url
    handle_content = await event_external_handle_content(request, author_actor_id)
    if handle_content:
        message_content[EXTERNAL_HANDLE_FIELD] = handle_content

    # See _handle_create's identical reasoning: only the first attachment is
    # embedded, the rest are appended as plain links -- an ActivityPub post
    # always maps to exactly one Matrix event.
    attachments = extract_attachments(note)
    message_content, _ = await _attach_media_to_content(request, message_content, attachments)

    federation_config = request.app.state.config.federation
    try:
        event_id = await synapse.send_message_event(
            parent.room_id, message_content, as_user_id=ghost_mxid_,
            event_type=mirrored_post_event_type(request.app.state.config),
            ts=resolve_event_ts(
                note, max_clock_skew=federation_config.max_clock_skew,
                max_backdate_days=federation_config.max_backdate_days,
            ),
        )
    except SynapseError:
        logger.warning("Failed to mirror reply from %s into %s", author_actor_id, parent.room_id, exc_info=True)
        return None

    new_federated_event = None
    if ap_object_id:
        new_federated_event = FederatedEvent(
            event_id=event_id,
            room_id=parent.room_id,
            ap_object_id=ap_object_id,
            author_actor_id=author_actor_id,
            thread_root_event_id=parent.thread_root_event_id or parent.event_id,
        )
        await repository.record_federated_event(new_federated_event)

    await notify_mentioned_locals(
        request,
        mentioned=mentions.mentioned_locals,
        room_id=parent.room_id,
        event_id=event_id,
        author_actor_id=author_actor_id,
    )

    return new_federated_event


async def _echo_reply_in_own_room(
    request: Request, *, note: dict, reply_event: FederatedEvent, parent: FederatedEvent, author_actor_id: str,
    create_room_if_missing: bool = False,
) -> None:
    """Post an annotated copy of a just-threaded reply into the REPLIER's
    own Remote User Room: a "⤵️ Reply to <author>'s post" header
    (the word "post" being a matrix.to event pill to the specific post
    actually being replied to, i.e. ``parent``) above the reply's own
    content.

    Two callers, two different reasons:

    - ``_handle_create``'s import-the-untracked-root path calls this
      UNCONDITIONALLY (user-requested, 2026-07-04): before that path
      existed, such a reply landed in the replier's own room as a
      standalone post, so anyone watching that room as the account's
      timeline SAW it there. Threading it into the (freshly imported)
      conversation room alone would silently remove it from the timeline
      it used to appear in. This keeps the replier's room complete while
      pointing at where the thread actually lives. Not gated on
      ``bridge.config.BridgeSection.reply_cross_post_mode`` below, since
      that's a separate, newer, additional case.
    - ``_handle_create``'s already-tracked-parent path calls this
      depending on ``reply_cross_post_mode`` (user-requested,
      2026-10-12): a reply into a conversation this bridge already knew
      about never used to get an echo at all, since it never appeared in
      the replier's own room before either. "followed"/"always" opt into
      echoing it there too; "off" (and the setting's own default before
      this existed) keeps the original behavior.

    ``create_room_if_missing``, only ever passed by the second caller,
    for ``reply_cross_post_mode: "always"``, provisions a Remote User
    Room/ghost for the replier on demand if they don't already have one,
    the same on-demand path ``import_note`` itself uses for an untracked
    author. Left ``False`` (the default) for both the unconditional
    import-the-root path and ``reply_cross_post_mode: "followed"``: in
    both of those, no echo happens at all for a replier with no existing
    room (checked by ``get_remote_actor_room`` returning ``None`` below).

    Skips entirely if ``parent.room_id`` already IS the replier's own
    Remote User Room, e.g. the replier replying to their own earlier
    post, or to some third party's post that happens to already be
    mirrored into their room (Remote User Rooms routinely hold posts by
    OTHER authors too, via ``_backfill_ancestor_chain``'s own third-party
    ancestor mirroring). ``_mirror_note_as_reply`` just threaded the reply
    directly into that same room, so it's already visible there, and an
    echo would just duplicate it.

    Best-effort: any failure just means no echo; the canonical threaded
    copy already exists. Recorded as a NON-primary ``FederatedEvent`` for
    the same AP object (the partial-unique index only constrains primary
    rows -- verified live), so a Matrix reaction or reply to the echo
    resolves to the same underlying post as one on the threaded copy.

    Also carries ``m.social.relates_to`` (``rel_type``
    ``SOCIAL_REL_TYPE_REPLY``, gated on
    ``bridge.config.BridgeSection.set_msc4501_relates_to`` same as a
    repost/quote-post's own repost relation) pointing at ``parent`` -- the
    specific post this reply is actually replying to, matching the "Reply
    to <author>'s post" header text above -- so an MSC4501-aware client
    can recognize this echo as a cross-posted reply rather than an
    ordinary top-level post, without needing to resolve ``parent_link``
    into the OTHER room this event isn't even in.
    """
    repository = request.app.state.repository
    remote_room = await repository.get_remote_actor_room(author_actor_id)
    if remote_room is None:
        if not create_room_if_missing:
            return  # replier isn't followed here, so there's no room of theirs to keep complete
        try:
            author_doc = await fetch_actor(request, author_actor_id)
        except RemoteActorFetchError:
            author_doc = {}
        # No inviter: nobody here follows this actor (that's why they had
        # no room yet), so there's nobody specific to pull in. Same
        # reasoning as _handle_announce_locked's own no-inviter import.
        remote_room, _ = await ensure_remote_actor_room(
            request, author_actor_id=author_actor_id, author_doc=author_doc, inviter=None,
        )
        if remote_room is None:
            return
    if parent.room_id == remote_room.room_id:
        return  # the threaded reply above already landed here, so echoing would duplicate it
    profile = await repository.get_ghost_profile(author_actor_id)
    if profile is None or not profile.mxid:
        return

    parent_link = matrix_to_link(
        parent.room_id, parent.event_id, via=[request.app.state.config.synapse.server_name]
    )
    parent_handle, parent_author_html = await actor_html_with_avatar(request, parent.author_actor_id)

    reply_relates_to: dict | None = None
    if request.app.state.config.bridge.set_msc4501_relates_to:
        config = request.app.state.config
        bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
        _, parent_displayname, parent_sender = await resolve_actor_matrix_identity(
            request, parent.author_actor_id
        )
        if parent_sender is not None:
            try:
                parent_event = await request.app.state.synapse.get_event(
                    parent.room_id, parent.event_id, as_user_id=bot_mxid
                )
                reply_relates_to = social_relates_to(
                    SOCIAL_REL_TYPE_REPLY,
                    event_id=parent.event_id,
                    room_id=parent.room_id,
                    sender=parent_sender,
                    displayname=parent_displayname,
                    via=[config.synapse.server_name],
                    content=parent_event.get("content") or {},
                )
            except SynapseError:
                logger.info(
                    "Could not fetch parent event %s in %s for relates_to", parent.event_id, parent.room_id,
                    exc_info=True,
                )

    mentions = await resolve_mention_pills(request, room_id=remote_room.room_id, note=note)
    plain, safe_html = strip_to_matrix_message(
        note.get("content") or "", mention_pills=mentions.pills, media_type=note.get("mediaType"),
    )
    if safe_html:
        safe_html = await inline_custom_emoji(
            request.app.state.http_client, request.app.state.synapse, repository,
            safe_html, note.get("tag") or [], subject_id=note.get("id"),
        )

    plain_body = f"⤵️ Reply to {parent_handle}'s post:\n\n{plain}".strip()
    plain_body += f"\n\n{parent_link}"
    header_html = (
        f"<p>⤵️ Reply to {parent_author_html}'s "
        f'<a href="{html.escape(parent_link, quote=True)}">post</a>:</p>'
    )
    content_html = safe_html or (f"<p>{html.escape(plain)}</p>" if plain else "")
    message_content: dict = {
        "msgtype": "m.text",
        "body": plain_body,
        "format": "org.matrix.custom.html",
        "formatted_body": header_html + content_html,
    }
    if reply_relates_to is not None:
        message_content[SOCIAL_RELATES_TO_FIELD] = reply_relates_to
        # A compliant client's replacement for body/formatted_body: the
        # reply's own real text alone, without the "⤵️ Reply to X's post:"
        # header or the trailing parent_link -- see SOCIAL_BODY_FIELD's own
        # docstring. A reply that's only an image gets an empty one once
        # its media is attached (mark_wordless_attachment).
        if plain:
            message_content[SOCIAL_BODY_FIELD] = plain
            if content_html:
                message_content[SOCIAL_FORMATTED_BODY_FIELD] = content_html
    source_url = _source_post_url(note)
    if source_url:
        message_content["external_url"] = source_url
    handle_content = await event_external_handle_content(request, author_actor_id)
    if handle_content:
        message_content[EXTERNAL_HANDLE_FIELD] = handle_content
    attachments = extract_attachments(note)
    # reply_event is the threaded copy _mirror_note_as_reply just built from
    # this SAME note -- if it embedded an attachment, its own mxc:// is read
    # back here (one cheap GET) and reused instead of fetching+re-uploading
    # the identical file fresh for this second, echo copy. Confirmed live
    # 2026-09-03: without this, every echoed reply with media got its own
    # distinct mxc:// for byte-identical content, same bug class as the
    # repost dedup fix (see _import_note_locked).
    echo_mxc: str | None = None
    echo_width: int | None = None
    echo_height: int | None = None
    echo_media_type: str | None = None
    if attachments:
        config = request.app.state.config
        bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
        try:
            reply_event_content = await request.app.state.synapse.get_event(
                reply_event.room_id, reply_event.event_id, as_user_id=bot_mxid
            )
        except SynapseError:
            logger.info(
                "Could not fetch %s in %s to reuse its attachment for the echo copy",
                reply_event.event_id, reply_event.room_id, exc_info=True,
            )
        else:
            existing_content = reply_event_content.get("content") or {}
            url = existing_content.get("url")
            if isinstance(url, str) and url.startswith("mxc://"):
                echo_mxc = url
                info = existing_content.get("info") or {}
                echo_width = info.get("w")
                echo_height = info.get("h")
                echo_media_type = info.get("mimetype")
    message_content, _ = await _attach_media_to_content(
        request, message_content, attachments, mxc_uri=echo_mxc, width=echo_width, height=echo_height,
        media_type=echo_media_type,
    )

    federation_config = request.app.state.config.federation
    echo_event_type = mirrored_post_event_type(request.app.state.config)
    mark_wordless_attachment(message_content, has_own_attachment=bool(attachments))
    strip_social_body_for_post_event_type(message_content, echo_event_type)
    try:
        event_id = await request.app.state.synapse.send_message_event(
            remote_room.room_id, message_content, as_user_id=profile.mxid,
            event_type=echo_event_type,
            ts=resolve_event_ts(
                note, max_clock_skew=federation_config.max_clock_skew,
                max_backdate_days=federation_config.max_backdate_days,
            ),
        )
    except SynapseError:
        logger.warning(
            "Failed to echo reply from %s into their own room %s", author_actor_id, remote_room.room_id, exc_info=True
        )
        return

    ap_object_id = note.get("id")
    if ap_object_id:
        await repository.record_federated_event(
            FederatedEvent(
                event_id=event_id,
                room_id=remote_room.room_id,
                ap_object_id=ap_object_id,
                author_actor_id=author_actor_id,
            ),
            is_primary=False,
        )


_DEFAULT_LIKE_EMOJI = "👍"
_DEFAULT_DISLIKE_EMOJI = "👎"

# MSC4027 (custom images in reactions) -- see _handle_like_or_emoji_react's
# own reasoning. Element's stable field name; bridge.reaction_bridge (the
# outbound direction) also recognizes the older unstable
# "com.beeper.reaction.shortcode" on the way IN from a Matrix client, but
# this bridge only ever WRITES the stable name.
_MSC4027_SHORTCODE_FIELD = "shortcode"

# The reaction key _react_repost sends for an inbound Announce, and
# _redact_repost_reaction looks for on undo -- MSC4501's own repost
# emoji (see _build_repost_message/_quoted_post_render's identical choice),
# reused here as a real m.reaction so a repost count can be computed
# via ordinary reaction-aggregation, per the MSC's "Repost counts"
# recommendation.
_REPOST_REACTION_KEY = "\U0001F501"


async def _handle_view(request: Request, username: str, activity: Activity) -> None:
    """An inbound AP ``View``: a remote (typically PeerTube) instance
    reporting a view on one of our published videos. See
    ``bridge.peertube.record_video_view`` for the durable ``{"count": N}``
    state event this increments and its own dedup (one counted view per
    sending actor per video, matching the agreed design's dedup intent for
    this specific signal; see that function's own docstring for why an
    inbound View activity's own actor id is the right key, distinct from
    the request-IP key a public watch-page hit uses instead)."""
    target_id = activity.object_id()
    if not target_id or not activity.actor:
        return
    repository = request.app.state.repository
    target = await repository.get_federated_event_by_ap_object(target_id)
    if target is None:
        return
    channel = await repository.get_peertube_channel_by_room_id(target.room_id)
    if channel is None:
        return  # not actually one of our videos; an ordinary post has no View concept
    local_video_id = target_id.rsplit("/", 1)[-1]
    await record_video_view(
        request.app.state.synapse, room_id=target.room_id, local_video_id=local_video_id, dedup_key=activity.actor,
    )


async def _handle_like_or_emoji_react(request: Request, username: str, activity: Activity) -> None:
    """Mirror an inbound Like/Dislike/EmojiReact as an ``m.reaction`` on
    whatever Matrix event the target post/video mirrors -- regardless of
    who reacted or whether we (or anyone) follow them, since reactions
    routinely come from accounts nobody here follows, same as replies.
    ``Dislike`` is real, distinct AS2 vocabulary PeerTube uses for a video's
    thumbs-down (see ``bridge.reaction_bridge``'s outbound side); everything
    below treats it exactly like a Like, just defaulting to 👎 instead of 👍
    when it carries no explicit ``content`` emoji of its own.

    Announce/reposts are handled separately (see ``_handle_announce``): a
    repost isn't really a reaction to one specific message the way a Like is,
    it's its own repost, and the reposted post may not be anything we
    otherwise track at all.
    """
    target_id = activity.object_id()
    if not target_id:
        return
    repository = request.app.state.repository
    target = await repository.get_federated_event_by_ap_object(target_id)
    if target is None:
        return  # We never mirrored the target object; nothing to react to.

    resolved = await _resolve_and_invite_ghost(request, activity.actor, target.room_id)
    if resolved is None:
        return
    ghost_mxid_, actor_doc = resolved

    synapse = request.app.state.synapse
    try:
        await synapse.join_room(target.room_id, as_user_id=ghost_mxid_)
    except SynapseError:
        logger.info("Could not join reactor ghost %s into %s", ghost_mxid_, target.room_id, exc_info=True)
        return

    # A standard Mastodon `Like` never has `content` (just a fixed heart);
    # Pleroma/Misskey/Akkoma's richer reactions put the actual emoji -- a
    # literal unicode character, or a custom-emoji shortcode like
    # ":blobcat:" -- there, and using it as-is for the reaction key satisfies
    # both cases without needing to tell them apart.
    default_emoji = _DEFAULT_DISLIKE_EMOJI if activity.type == "Dislike" else _DEFAULT_LIKE_EMOJI
    key = activity.content or default_emoji
    custom_emoji_mxc = await resolve_custom_emoji_image(
        request.app.state.http_client, request.app.state.synapse, repository, activity.tag, key
    )

    # MSC4027 (custom images in reactions): mirror as a real m.reaction
    # image, not just plain shortcode text -- only when the operator has
    # opted in (bridge.msc4027_custom_reactions, off by default) AND the
    # emoji actually resolved to an image. m.relates_to.key becomes the
    # image's own mxc:// (what an MSC4027-aware client actually renders),
    # with the original shortcode text moved to a top-level "shortcode"
    # field for alt text -- exactly the shape Element's own current
    # implementation sends/expects (confirmed against its source, not just
    # the MSC text). Deliberately off by default: unlike every other
    # MSC4501/4503 field this bridge sets, this REPLACES the one field
    # every client (MSC4027-aware or not) already renders, so a client that
    # doesn't understand it would show the literal mxc://... string as the
    # reaction instead of the shortcode text it showed before -- a real
    # regression, not just an ignored extra field, until the operator knows
    # their users' clients support it.
    reaction_content: dict = {"m.relates_to": {"rel_type": "m.annotation", "event_id": target.event_id, "key": key}}
    if custom_emoji_mxc and request.app.state.config.bridge.msc4027_custom_reactions:
        reaction_content["m.relates_to"]["key"] = custom_emoji_mxc
        reaction_content[_MSC4027_SHORTCODE_FIELD] = key

    try:
        event_id = await synapse.send_message_event(
            target.room_id,
            reaction_content,
            event_type="m.reaction",
            as_user_id=ghost_mxid_,
        )
    except SynapseError:
        logger.warning("Failed to mirror %s as a reaction", activity.type, exc_info=True)
        return

    if activity.id:
        await repository.record_reaction(
            ReactionRecord(
                activity_id=activity.id,
                room_id=target.room_id,
                event_id=event_id,
                target_ap_object_id=target_id,
                reactor_ghost_mxid=ghost_mxid_,
                custom_emoji_mxc=custom_emoji_mxc,
            )
        )

    if activity.content:
        verb_phrase = f"reacted to your post with {key}"
    elif activity.type == "Dislike":
        verb_phrase = "disliked your post"
    else:
        verb_phrase = "liked your post"
    await _notify_post_owner(
        request, target=target, actor_id=activity.actor, actor_doc=actor_doc, verb_phrase=verb_phrase,
        reaction_emoji=key if activity.content else None, reaction_emoji_mxc=custom_emoji_mxc,
    )


async def _react_repost(request: Request, target: FederatedEvent, reposter_actor_id: str) -> None:
    """Mirrors an inbound repost as an ordinary 🔁 ``m.reaction`` on
    ``target`` (the reposted post's own Matrix mirror) -- MSC4501's
    RECOMMENDED (not mandatory) "Repost counts" mechanism, letting
    any client compute a repost count via the same
    reaction-aggregation it already needs for likes. Reuses the exact same
    reactor-ghost-provisioning path ``_handle_like_or_emoji_react`` does,
    including its refusal to fake-react on behalf of a LOCAL actor's own
    repost (see ``resolve_and_invite_ghost``'s docstring) -- this simply
    drops the reaction rather than erroring in that case, same as that
    function.

    Called for EVERY tracked reposted post (see ``_handle_announce``'s own
    ``reposted_target is not None`` gate: a local user's own post, or any
    remote post we already mirror), regardless of whether the reposter
    itself is someone we follow/mirror -- unlike the repost card
    (``_build_repost_message``), which only exists for a followed reposter.

    Deliberately NOT recorded via ``ReactionRecord``: undoing it
    (``_redact_repost_reaction``) crawls ``target``'s own live reactions
    instead of tracked bookkeeping -- recording this under the Announce's
    own activity id would collide with ``_handle_undo``'s existing
    Like/EmojiReact-vs-repost-card lookup chain (whichever matches first
    wins and returns), silently breaking retraction of the OTHER thing
    (the repost card itself, for a followed reposter)."""
    resolved = await _resolve_and_invite_ghost(request, reposter_actor_id, target.room_id)
    if resolved is None:
        return
    ghost_mxid_, _ = resolved
    synapse = request.app.state.synapse
    try:
        await synapse.join_room(target.room_id, as_user_id=ghost_mxid_)
        await synapse.send_message_event(
            target.room_id,
            {"m.relates_to": {"rel_type": "m.annotation", "event_id": target.event_id, "key": _REPOST_REACTION_KEY}},
            event_type="m.reaction",
            as_user_id=ghost_mxid_,
        )
    except SynapseError:
        logger.info(
            "Could not mirror repost reaction from %s onto %s in %s",
            reposter_actor_id, target.event_id, target.room_id, exc_info=True,
        )


async def _handle_announce(request: Request, username: str, activity: Activity) -> None:
    """A followed account reposted someone else's post -- mirror it
    into their own Remote User Room as a nicely-formatted repost (not just a
    bare reaction), fetching the reposted post and/or its original author if
    we don't already have either, since the reposter is who we follow but the
    original poster usually isn't.

    Separately -- and regardless of whether the reposter is themselves
    followed/mirrored at all -- if the reposted post is one we ALREADY track
    (a local user's own post, in their Profile Room, or any remote post we
    already mirror) before this Announce even arrives, notify its owner
    (local posts only -- see ``_notify_post_owner``) and mirror the repost
    as a real 🔁 reaction on it right away (see ``_react_repost``). Anyone on
    the fediverse can repost a public post, not just people the poster
    follows back, so neither of those can be gated on ``remote_room``
    existing.

    If it ISN'T already tracked (the common case for a followed reposter --
    the whole point of following someone is seeing posts from accounts we
    otherwise know nothing about), the 🔁 reaction still happens, just
    later in this same function, once the reposted post actually gets
    mirrored for the first time below (see the ``reposted_target is None``
    check right after that import) -- not at the top, since there's
    nothing to react to yet at that point.

    Concurrent calls for the SAME Announce (e.g. a redelivered transaction)
    used to be serialized here directly, via this exact same ``activity.id``
    -- otherwise both would pass the "already handled?" dedup check below
    before either had recorded it, each re-upload their own copy of the
    reposted attachment under its own fresh ``mxc://``, and both send a
    duplicate repost card (confirmed live 2026-07-10). ``handle_activity``
    (the shared dispatch point every activity type goes through) now takes
    a lock on that same ``activity.id`` itself before calling any handler
    at all, which already fully covers this -- a SECOND lock acquisition
    here, on the identical key, would just be this same call deadlocking
    against its own already-held lock (``asyncio.Lock`` isn't reentrant).
    Confirmed live 2026-09-25: every inbound Announce (a repost of a
    tracked post) hung forever with no exception, no notification, and no
    trace in the logs at any level -- silently swallowed by exactly that
    deadlock, from the moment the 2026-09-23 ack-fast/lock-at-dispatch
    change (commit 79b5e06) shipped."""
    return await _handle_announce_locked(request, username, activity)


async def _handle_announce_locked(request: Request, username: str, activity: Activity) -> None:
    """``_handle_announce``'s actual body, run while holding that Announce's
    own ``activity_lock`` -- see ``_handle_announce``'s own docstring for
    why."""
    repository = request.app.state.repository

    announce_id = activity.id
    if announce_id and await repository.get_federated_event_by_ap_object(announce_id) is not None:
        return  # already handled (e.g. a redelivered transaction) -- covers the notification below too

    # A Shoot guild-Channel's own fan-out of an ordinary channel message is
    # ALSO an Announce (activity.actor is the Channel itself) -- same
    # activity type as an ordinary repost, but not one at all. Must be
    # recognized and diverted here, before any of the repost-specific
    # logic below runs, or a channel message gets misread as "the Channel
    # reposted something" -- see channel_bridge.maybe_handle_channel_message's
    # own docstring.
    if await maybe_handle_channel_message(request, activity):
        return

    # A mirrored Lemmy community's own fan-out of a post/comment is ALSO an
    # Announce (activity.actor is the community itself) -- same divert-
    # before-repost-logic reasoning as the Shoot channel-message check
    # above, see bridge.lemmy_bridge.maybe_handle_community_announce's own
    # docstring.
    if await maybe_handle_community_announce(request, activity):
        return

    # Same divert-before-repost-logic reasoning, for a mirrored FEP-1b12
    # Group's own fan-out -- see maybe_handle_group_announce's own
    # docstring.
    if await maybe_handle_group_announce(request, activity):
        return

    reposted_id = activity.object_id()
    reposted_target = await repository.get_federated_event_by_ap_object(reposted_id) if reposted_id else None
    if reposted_target is not None:
        try:
            reposter_actor_doc = await fetch_actor(request, activity.actor)
        except RemoteActorFetchError:
            reposter_actor_doc = {}
        await _notify_post_owner(
            request, target=reposted_target, actor_id=activity.actor, actor_doc=reposter_actor_doc,
            verb_phrase="reposted your post",
        )
        await _react_repost(request, reposted_target, activity.actor)

    remote_room = await repository.get_remote_actor_room(activity.actor)
    if remote_room is None:
        return  # we don't mirror this reposter at all

    obj = await _resolve_object(request, activity.object)
    if obj is None:
        logger.info("Could not resolve announced object from %s; dropping repost", activity.actor)
        return

    if obj.get("type") == "Video":
        # A followed CHANNEL's own fan-out of one of its videos (see
        # project_peertube_channel_following_scoping) -- distinct from an
        # ordinary repost of someone else's Note below: a channel's own
        # Announce always wraps a video it's associated with, never
        # actually reposting someone else's unrelated post the way a
        # Person's Announce does. Real PeerTube sends this to the
        # CHANNEL's own followers, distinct from the Create an ACCOUNT's
        # followers get instead -- see the Create-side handling in
        # _handle_create above for the other half of the same
        # choreography. remote_room here is already the channel's own
        # Remote User Room (activity.actor, resolved above).
        await import_video(request, video=obj, author_actor_id=activity.actor, remote_room=remote_room)
        return

    if obj.get("type") != "Note":
        logger.info("Could not resolve announced object from %s; dropping repost", activity.actor)
        return

    original_author_id = _note_author(obj)
    original_actor_doc: dict = {}
    if isinstance(original_author_id, str):
        try:
            original_actor_doc = await fetch_actor(request, original_author_id)
        except RemoteActorFetchError:
            original_actor_doc = {}

    # Actually import the reposted post itself (same as the `import` command
    # would, into a Remote User Room for its ORIGINAL author, not the
    # reposter) -- not just the summary card below -- so it's independently
    # navigable/reply-able/reactable, and dedupes against it being imported
    # again later some other way. Deliberately NO `inviter`: nobody is
    # invited into the original author's room just for following the
    # reposter -- only a genuine mention of a local user invites them into
    # a profile they don't follow (see notify_mentioned_locals). The repost
    # card below still links straight to the imported post, and the room is
    # knockable, so anyone interested can still join it (reported
    # 2026-09-20: a boost was pulling followers into rooms for accounts they
    # don't follow). Its first attachment is reused below for the repost
    # summary card rather than re-uploaded, since it's the exact same file.
    imported_link: str | None = None
    imported_ref: tuple[str, str] | None = None
    imported_attachment_mxc: str | None = None
    imported_attachment_width: int | None = None
    imported_attachment_height: int | None = None
    imported_attachment_media_type: str | None = None
    if isinstance(original_author_id, str):
        # Reposting a reply is completely ordinary fediverse behavior --
        # without this, the reposted post's own import (right above) would
        # land with zero indication it's a reply at all, same gap as every
        # other import_note caller that skips walking inReplyTo (see
        # import_note's own docstring). Best-effort header only, no actual
        # chain walk/threading here -- this import already isn't the
        # reply's own canonical home (its ORIGINAL author's room, not
        # whoever it was replying to), so there's no parent room to thread
        # onto even if the chain resolved.
        obj_in_reply_to = obj.get("inReplyTo")
        reply_header = None
        if obj_in_reply_to:
            context = await _resolve_reply_header_context(request, in_reply_to_ap=obj_in_reply_to, obj=obj)
            reply_header = _render_reply_header(context)
        imported = await import_note(
            request, note=obj, author_actor_id=original_author_id, author_doc=original_actor_doc,
            reply_header=reply_header, **await _quote_import_kwargs(request, obj),
        )
        imported_attachment_mxc = imported.first_attachment_mxc
        imported_attachment_width = imported.first_attachment_width
        imported_attachment_height = imported.first_attachment_height
        imported_attachment_media_type = imported.first_attachment_media_type
        if imported.federated_event is not None:
            imported_link = matrix_to_link(
                imported.federated_event.room_id, imported.federated_event.event_id,
                via=[request.app.state.config.synapse.server_name],
            )
            imported_ref = (imported.federated_event.room_id, imported.federated_event.event_id)
            if reposted_target is None:
                # Wasn't already tracked at the top of this function (the
                # `_react_repost` call there never ran) -- this is the FIRST
                # time we've mirrored it, via this exact Announce, so react
                # now instead. If it WAS already tracked, import_note's own
                # dedup just returned that same existing record without
                # sending anything new, and _react_repost already ran once,
                # above -- reacting again here would be a duplicate.
                await _react_repost(request, imported.federated_event, activity.actor)

    message_content = await _build_repost_message(
        request, remote_room, obj, original_author_id, original_actor_doc, imported_link, imported_ref,
    )
    # The actual SENDER of this event is the reposter (remote_room's own
    # ghost), not original_author_id (whose content is only quoted/embedded
    # here) -- MSC4503 defines this field as the sender's handle, same
    # distinction external_url doesn't need to make since IT deliberately
    # points at the reposted post's own permalink instead.
    handle_content = await event_external_handle_content(request, activity.actor)
    if handle_content:
        message_content[EXTERNAL_HANDLE_FIELD] = handle_content

    # See _handle_create's identical reasoning: only the reposted post's
    # first attachment is embedded, the rest are appended as plain links --
    # an ActivityPub post always maps to exactly one Matrix event, reposted
    # or not.
    attachments = extract_attachments(obj)
    # _build_repost_message already reduced body to nothing but imported_link
    # when it attached m.social.relates_to (see its own docstring, MSC4501's
    # own requirement) -- attach_media_to_content's "Other Attachments:"
    # appendix is exactly the kind of extra body text that requirement rules
    # out, so restore the bare permalink afterward when that's the case.
    # formatted_body is untouched either way -- only body is spec-constrained.
    is_bare_msc4501_body = SOCIAL_RELATES_TO_FIELD in message_content
    message_content, _ = await _attach_media_to_content(
        request, message_content, attachments, mxc_uri=imported_attachment_mxc,
        width=imported_attachment_width, height=imported_attachment_height,
        media_type=imported_attachment_media_type,
    )
    if is_bare_msc4501_body and imported_link:
        message_content["body"] = imported_link

    synapse = request.app.state.synapse
    federation_config = request.app.state.config.federation
    repost_event_type = mirrored_post_event_type(request.app.state.config)
    strip_social_body_for_post_event_type(message_content, repost_event_type)
    try:
        event_id = await synapse.send_message_event(
            remote_room.room_id, message_content, as_user_id=remote_room.ghost_user_id,
            event_type=repost_event_type,
            # The Announce's OWN published time (when the repost happened),
            # not the reposted post's -- this message represents "X reposted
            # this", so that's the moment it belongs at in the timeline,
            # not whenever the original (possibly much older) post was
            # first made.
            ts=resolve_event_ts(
                {"published": activity.published}, max_clock_skew=federation_config.max_clock_skew,
                max_backdate_days=federation_config.max_backdate_days,
            ),
        )
    except SynapseError:
        logger.warning("Failed to mirror repost from %s", activity.actor, exc_info=True)
        return

    if announce_id:
        await repository.record_federated_event(
            FederatedEvent(
                event_id=event_id,
                room_id=remote_room.room_id,
                ap_object_id=announce_id,
                author_actor_id=activity.actor,
                reposted_object_id=obj.get("id"),
                reposted_author_actor_id=original_author_id,
            )
        )


async def _resolve_object(request: Request, obj_field) -> dict | None:
    """Resolve an Activity's ``object`` field to a dict, fetching it if it's
    only a bare IRI reference -- some implementations embed the reposted Note
    directly, others just reference it by id."""
    if isinstance(obj_field, dict):
        return obj_field
    if isinstance(obj_field, str):
        try:
            # fetch_actor is a generic AP-Accept-header GET despite the name
            # -- reused here to fetch a Note, not an actor.
            return await fetch_actor(request, obj_field)
        except RemoteActorFetchError:
            return None
    return None


async def _resolve_reply_header_context(
    request: Request, *, in_reply_to_ap: str, obj: dict, known_parent_note: dict | None = None,
) -> tuple[str | None, str | None, str]:
    """Best-effort ``(parent_handle, parent_author_html, external_link)`` for
    the "⤵️ Reply to ..." header a reply gets when it couldn't actually be
    threaded (see ``_handle_create``'s own reasoning for when this runs).
    The first two elements are ``None`` -- rendered as a nameless "in reply
    to this post" by the caller -- only in the rare case nothing below can
    name an author at all; a reply is never mirrored with zero indication
    it's a reply, even then (user-requested, 2026-09-30: a transient failure
    resolving the parent used to drop the header entirely, with nothing
    pointing back at the thread it actually belongs to).

    ``known_parent_note`` -- the Note ``in_reply_to_ap`` itself refers to,
    if a caller already has it on hand from its own ancestor-chain walk
    (``_resolve_ancestor_chain``'s own ``missing_ancestors[-1]``) -- avoids
    a second, redundant fetch of the exact same URL, and the extra point of
    failure that is, when the chain was perfectly resolvable but just not
    imported (e.g. nobody here follows the replier -- see
    ``_handle_create``'s "nobody follows the replier" branch).

    Falls back, in order: a fresh fetch of the immediate parent if
    ``known_parent_note`` wasn't given or wasn't usable; this post's own
    Mention tags (matched by host against ``in_reply_to_ap``), which need no
    network at all -- real fediverse convention (Mastodon/Pleroma/Misskey
    alike; see ``collect_reply_participants``'s identical reasoning) is that
    a reply's own ``tag`` array names its parent's author; and finally, a
    nameless link if even that comes up empty."""
    immediate_parent_note = known_parent_note
    if immediate_parent_note is None:
        try:
            immediate_parent_note = await _resolve_object(request, in_reply_to_ap)
        except Exception:
            immediate_parent_note = None

    if immediate_parent_note is not None and immediate_parent_note.get("type") == "Note":
        immediate_parent_author_id = _note_author(immediate_parent_note)
        if isinstance(immediate_parent_author_id, str):
            parent_handle, parent_author_html = await actor_html_with_avatar(request, immediate_parent_author_id)
            external_link = _source_post_url(immediate_parent_note) or in_reply_to_ap
            return parent_handle, parent_author_html, external_link

    # The immediate parent itself is unreachable too (confirmed live
    # 2026-08-05: a genuine 404, not just some older ancestor further up) --
    # no object to read attributedTo from. actor_html_with_avatar needs no
    # live fetch either way -- a real ghost pill if one's on file, else a
    # plain @user@domain derived straight from the href -- so this is
    # reliable regardless of whatever made the fetch above fail.
    in_reply_to_host = urlsplit(in_reply_to_ap).hostname
    for tag in obj.get("tag") or []:
        if not isinstance(tag, dict) or tag.get("type") != "Mention":
            continue
        href = tag.get("href")
        if isinstance(href, str) and urlsplit(href).hostname == in_reply_to_host:
            parent_handle, parent_author_html = await actor_html_with_avatar(request, href)
            return parent_handle, parent_author_html, in_reply_to_ap

    # Truly nothing to name the parent's author with -- still mark this as
    # a reply, with a working link, rather than silently mirroring it with
    # no context at all.
    return None, None, in_reply_to_ap


def _render_reply_header(context: tuple[str | None, str | None, str]) -> tuple[str, str]:
    """``(header_plain, header_html)`` for ``_resolve_reply_header_context``'s
    own result -- prepended to whatever body/formatted_body a caller already
    built, same "prepend a header, everything else stays exactly as it would
    otherwise be" shape as ``_echo_reply_in_own_room``'s own header, just
    with an EXTERNAL link (no Matrix event exists for this parent -- that's
    the whole reason this helper is needed at all) instead of a matrix.to
    one. Shared by every caller that mirrors a reply it couldn't actually
    thread -- see ``_resolve_reply_header_context``'s own docstring for when
    that is."""
    parent_handle, parent_author_html, external_link = context
    if parent_handle is not None:
        return (
            f"⤵️ Reply to {parent_handle}'s post:",
            f'<p>⤵️ Reply to {parent_author_html}\'s <a href="{html.escape(external_link, quote=True)}">post</a>:</p>',
        )
    # Couldn't name an author at all -- still mark this as a reply, with a
    # working link, rather than mirroring it with zero context.
    return (
        "⤵️ Reply to this post:",
        f'<p>⤵️ Reply to <a href="{html.escape(external_link, quote=True)}">this post</a>:</p>',
    )


def _note_author(note: dict) -> str | None:
    """Extract a Note's ``attributedTo`` as a bare actor IRI, handling the
    shapes seen in the wild: a plain string, an embedded actor object, or a
    list of either (some implementations allow multiple attributions --
    we just use the first)."""
    author = note.get("attributedTo")
    if isinstance(author, list):
        author = author[0] if author else None
    if isinstance(author, dict):
        author = author.get("id")
    return author if isinstance(author, str) else None


async def _build_repost_message(
    request: Request,
    remote_room: RemoteActorRoom,
    obj: dict,
    original_author_id: str | None,
    original_actor_doc: dict,
    imported_link: str | None = None,
    imported_ref: tuple[str, str] | None = None,
) -> dict:
    """Build the Matrix message content for a mirrored repost: an HTML body
    showing "\U0001F501 {reposter} reposted {original author}'s post:" above
    the (sanitized) post content, plus a plaintext fallback for clients
    that ignore HTML -- the same attribution-line convention (pills where
    possible, see ``actor_html_with_avatar``) every other repost
    rendering in this bridge uses, so one looks the same as another
    regardless of whether it's local, remote, an Announce, or a
    ``;repost``. ``imported_link``, if given, is a matrix.to link to
    wherever the reposted post itself was mirrored to (see
    ``_handle_announce``'s use of ``bridge.note_mirroring.import_note``) --
    same as ``_quoted_post_render``/``_notify_post_owner``, that link is
    the word "post" itself (an event pill), not a separate "Full post:"
    line -- one looks the same as another everywhere in this bridge.

    ``imported_ref`` is that same reposted post's own ``(room_id,
    event_id)``, used (when ``bridge.set_msc4501_relates_to`` is on) to set
    ``m.social.relates_to`` (``rel_type`` ``SOCIAL_REL_TYPE_REPOST``).
    Since this function's own ``content_html`` below already renders the
    reposted post's real content (not a truncated preview -- unlike, say,
    ``send_repost``'s summary card), it qualifies for the MSC's
    ``content_inline`` shorthand (``bridge.config.BridgeSection.
    use_msc4501_content_inline``, on by default): asserting the outer
    event's own content already IS a full copy of the reposted post, rather
    than fetching and duplicating that same content a second time into
    ``relates_to.content``. Turning that setting off restores the original
    behavior instead -- fetching the reposted event's own real ``content``
    dict (``msgtype``, ``url``, ``info``, etc., not just extracted text,
    since a plain-text copy would be blank for an uncaptioned image/video
    repost) and duplicating it into ``relates_to.content`` explicitly.
    Per MSC4501, a caption-less repost's plain ``body`` MUST be reduced to
    nothing but a matrix.to permalink to the reposted event whenever
    ``m.social.relates_to`` is actually attached (``use_relates_to`` below)
    -- ``formatted_body`` (and, for a non-MSC4501-aware client reading only
    plain text, the fact that ``m.social.relates_to`` even exists) is where
    the real rendering lives. ``bridge.reaction_bridge.send_repost``'s own
    "you reposted" notice card follows the exact same bare-``body`` rule now
    too (added 2026-10-02, once ``SOCIAL_BODY_FIELD``/
    ``SOCIAL_FORMATTED_BODY_FIELD`` made it safe -- see that function's own
    docstring for why it predates this one not having ``relates_to`` at all).
    A 2026-07-11 change here briefly made ``body`` always carry full content
    even with ``m.social.relates_to`` set, on the theory that a bare-link
    ``body`` "looked empty" -- reverted 2026-07-12 per explicit correction:
    that's the spec-compliant shape, not a bug -- don't reintroduce it."""
    original_sender: str | None = None
    original_displayname: str | None = None
    if original_author_id:
        original_handle, original_author_html = await actor_html_with_avatar(request, original_author_id)
        _, original_displayname, original_sender = await resolve_actor_matrix_identity(request, original_author_id)
    else:
        # No real actor id to resolve a pill for at all -- fall back to
        # whatever the fetched actor document itself offered. No mxid
        # exists to attribute a relates_to ``sender`` to either, hence
        # original_sender staying None -- guarded below.
        original_handle = original_actor_doc.get("name") or original_actor_doc.get("preferredUsername") or "someone"
        original_author_html = html.escape(original_handle)

    # Not using notify_mentioned_locals's mentioned_locals here -- this
    # content is the repost SUMMARY card, a secondary rendering of the same
    # Note that import_note (called by _handle_announce for this exact
    # note) already mirrors as its own canonical copy and already runs
    # notify_mentioned_locals against; doing it again here would just be a
    # second, redundant notification for the same mention.
    mentions = await resolve_mention_pills(request, room_id=remote_room.room_id, note=obj)
    plain, safe_html = strip_to_matrix_message(
        obj.get("content") or "", mention_pills=mentions.pills, media_type=obj.get("mediaType"),
    )
    if safe_html:
        safe_html = await inline_custom_emoji(
            request.app.state.http_client, request.app.state.synapse, request.app.state.repository,
            safe_html, obj.get("tag") or [], subject_id=obj.get("id"),
        )

    # "> " on every line (plaintext's own equivalent of the HTML
    # <blockquote> below) and a real <blockquote> wrapper -- without
    # either, the reposted post's own words render visually IDENTICAL to
    # the reposter's own, reading as if the reposter said it themselves
    # (confirmed live 2026-07-15). Every OTHER "here's a copy of someone
    # else's post" card in this bridge (send_repost's notice,
    # ;repost's echo, _quoted_post_render's quote-post preview) already
    # does this -- this function and _echo_reply_in_own_room's header
    # were the only two that didn't, and unlike this one,
    # _echo_reply_in_own_room's own content_html is the REPLIER's own
    # words, not a quote of someone else's, so blockquoting IT would be
    # wrong -- deliberately left alone.
    quoted_plain = "\n".join(f"> {line}" for line in plain.split("\n")) if plain else ""
    plain_body = f"\U0001F501 reposted {original_handle}'s post:\n\n{quoted_plain}".strip()
    if imported_link:
        plain_body += f"\n\n{imported_link}"

    post_pill_html = f'<a href="{html.escape(imported_link, quote=True)}">post</a>' if imported_link else "post"
    header_html = f"<p>\U0001F501 reposted {original_author_html}'s {post_pill_html}:</p>"
    inner_html = safe_html or (f"<p>{html.escape(plain)}</p>" if plain else "")
    content_html = f"<blockquote>{inner_html}</blockquote>" if inner_html else ""

    config = request.app.state.config
    content_inline = config.bridge.use_msc4501_content_inline
    reposted_content: dict[str, object] | None = None
    if config.bridge.set_msc4501_relates_to and imported_ref is not None and not content_inline:
        # Only needed for the relates_to.content duplication path -- when
        # content_inline is on, the outer content_html above already IS the
        # reposted post's content, so there's nothing else to fetch.
        bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
        try:
            reposted_event = await request.app.state.synapse.get_event(*imported_ref, as_user_id=bot_mxid)
            reposted_content = reposted_event.get("content") or {}
        except SynapseError:
            logger.info("Could not fetch reposted event %s in %s for relates_to", *imported_ref, exc_info=True)

    use_relates_to = (
        config.bridge.set_msc4501_relates_to
        and imported_ref is not None
        and bool(imported_link)
        and original_sender is not None
        and (content_inline or reposted_content is not None)
    )
    message_content = {
        "msgtype": "m.text",
        # Per MSC4501, a repost's plain body MUST be nothing but a matrix.to
        # permalink to the reposted event when m.social.relates_to is set --
        # see this function's own docstring. formatted_body (below) keeps
        # the full rich card regardless; only an MSC4501-aware client parses
        # body at all.
        "body": imported_link if use_relates_to else plain_body,
        "format": "org.matrix.custom.html",
        "formatted_body": header_html + content_html,
    }
    if use_relates_to:
        quoted_room_id, quoted_event_id = imported_ref
        message_content[SOCIAL_RELATES_TO_FIELD] = social_relates_to(
            SOCIAL_REL_TYPE_REPOST,
            event_id=quoted_event_id, room_id=quoted_room_id,
            sender=original_sender, displayname=original_displayname,
            via=[request.app.state.config.synapse.server_name],
            content_inline=content_inline, content=None if content_inline else reposted_content,
        )
        # A compliant client's replacement for body/formatted_body: the
        # reposted post's own content alone, without the "🔁 reposted X's
        # post:" header above it -- see SOCIAL_BODY_FIELD's own docstring.
        # inner_html specifically, NOT content_html -- a compliant client
        # renders its OWN quote/repost styling around this, so it must be
        # the bare content, not pre-wrapped in the <blockquote> content_html
        # now carries for the plain (non-MSC4501-aware) formatted_body above.
        # Omitted for a caption-less repost of a text-free (media-only)
        # post -- confirmed live 2026-07-13: Haven already recognizes an
        # empty repost by body alone being a bare matrix.to/matrix: link
        # (per MSC4501's own convention -- see this function's docstring),
        # so an empty social.body/formatted_body would be pure noise, not a
        # disambiguation a compliant client actually needs.
        #
        # 2026-10-02 correction: this field is the REPOSTED post's own real
        # content, not the reposting message's own added commentary -- a
        # genuine Announce never has any of the latter, so it was briefly
        # (wrongly) set blank here on the theory that a non-blank copy
        # duplicated relates_to.content for a compliant client. The actual
        # cause of that duplication (confirmed against a real MSC4501
        # client, and the official MSC4501 example) was ``send_repost``
        # using ``content=`` instead of ``content_inline=True`` for ITS OWN
        # relates_to -- not this function, which already used
        # content_inline by default and was correct all along.
        if plain:
            message_content[SOCIAL_BODY_FIELD] = plain
            if inner_html:
                message_content[SOCIAL_FORMATTED_BODY_FIELD] = inner_html
    source_url = _source_post_url(obj)
    if source_url:
        message_content["external_url"] = source_url
    return message_content


async def _handle_update(request: Request, username: str, activity: Activity) -> None:
    """A followed remote actor changed their profile -- keep our mirror (the
    ghost user and the Remote User Room's name/avatar/banner) in sync. Also
    routes an edited poll (``Question``) or an edited already-mirrored post
    (``Note``, see ``_handle_note_update``) to their own handlers -- an
    ``Update`` covers all three cases, distinguished purely by the object's
    own type."""
    obj = activity.object
    if isinstance(obj, str):
        try:
            obj = await fetch_actor(request, obj)
        except RemoteActorFetchError:
            return
    if isinstance(obj, dict) and obj.get("type") == "Question":
        await _handle_question_update(request, obj)
        return
    if isinstance(obj, dict) and obj.get("type") == "Note":
        await _handle_note_update(request, obj)
        return

    if not isinstance(obj, dict) or obj.get("type") not in _ACTOR_TYPES:
        return  # not a profile update we care about

    if await maybe_handle_community_actor_update(request, obj):
        return

    repository = request.app.state.repository
    remote_room = await repository.get_remote_actor_room(activity.actor)
    if remote_room is None:
        return  # we don't mirror this actor

    new_name = (obj.get("name") or obj.get("preferredUsername") or remote_room.display_name).strip()
    new_icon_url = extract_icon_url(obj)
    new_banner_url = extract_banner_url(obj)
    name_changed = new_name != remote_room.display_name
    icon_changed = new_icon_url != remote_room.icon_url
    banner_changed = new_banner_url != remote_room.banner_url
    if not name_changed and not icon_changed and not banner_changed:
        return

    avatar_mxc = None
    if icon_changed and new_icon_url:
        avatar_mxc = await fetch_and_upload_media(
            request.app.state.http_client, request.app.state.synapse, new_icon_url
        )
    banner_mxc = None
    if banner_changed and new_banner_url:
        banner_mxc = await fetch_and_upload_media(
            request.app.state.http_client, request.app.state.synapse, new_banner_url
        )

    synapse = request.app.state.synapse
    config = request.app.state.config
    try:
        formatted_body = None
        if name_changed or avatar_mxc:
            formatted_body = await set_ghost_profile(
                request.app.state.http_client, synapse, repository, config,
                actor_id=remote_room.actor_id, mxid=remote_room.ghost_user_id,
                display_name=new_name if name_changed else None, avatar_mxc=avatar_mxc, tag=obj.get("tag") or [],
            )
        if name_changed:
            # After the formatted name is known, so the room's name and its
            # MSC4591 formatted name change in one event.
            await synapse.send_state_event(
                remote_room.room_id, "m.room.name", "", room_name_content(new_name, formatted_body),
                as_user_id=remote_room.ghost_user_id,
            )
        if avatar_mxc:
            await synapse.send_state_event(
                remote_room.room_id, "m.room.avatar", "", {"url": avatar_mxc}, as_user_id=remote_room.ghost_user_id
            )
    except SynapseError:
        logger.warning("Failed to sync profile changes for %s", activity.actor, exc_info=True)

    if banner_changed and banner_mxc:
        await _set_ghost_room_banner(
            request, room_id=remote_room.room_id, ghost_user_id=remote_room.ghost_user_id, banner_mxc=banner_mxc
        )

    await repository.register_remote_actor_room(
        RemoteActorRoom(
            actor_id=remote_room.actor_id,
            room_id=remote_room.room_id,
            ghost_user_id=remote_room.ghost_user_id,
            inbox_url=remote_room.inbox_url,
            display_name=new_name,
            icon_url=new_icon_url,
            banner_url=new_banner_url,
        )
    )
    # Keep _resolve_and_invite_ghost's separate sync-ghost-profile cache
    # (used for replies/reactions from this same actor, which don't always
    # go through a Remote User Room) in step with what was just applied here
    # -- otherwise its next call would see a stale icon_url and think this
    # change still needs (re-)applying, redundantly re-uploading/re-setting
    # something Update just already took care of.
    await repository.record_ghost_profile(
        GhostProfile(actor_id=remote_room.actor_id, display_name=new_name, icon_url=new_icon_url)
    )


async def _handle_note_update(request: Request, obj: dict) -> None:
    """A remote author edited an already-mirrored Note -- rebuilds its
    content from scratch (the same recipe ``import_note``'s own Create-path
    uses: mentions, custom emoji, attachments -- see
    ``note_mirroring._import_note_locked``) and re-sends it as a real
    Matrix edit (``m.replace``), same shape ``upsert_poll_tally_reply``
    already uses elsewhere in this codebase for its own edits (fallback
    ``"* ..."`` body/formatted_body for a non-edit-aware client, the real
    replacement entirely in ``m.new_content``). Keeps the mirrored event's
    own ``event_id``, unlike a redact+resend, which would orphan any reply
    already anchored to it.

    Confirmed live 2026-07-15: an inbound ``Update<Note>`` was previously
    silently dropped entirely -- ``_handle_update`` only ever recognized a
    profile Update, this is what handles the "someone edited their post"
    case that function used to explicitly exclude (its own docstring said
    so). A caption-less post edited to ADD an image was the live example
    that surfaced this gap -- the Create-time mirror had no attachment at
    all, and the follow-up Update was never applied."""
    ap_object_id = obj.get("id")
    if not ap_object_id:
        return
    repository = request.app.state.repository
    federated = await repository.get_federated_event_by_ap_object(ap_object_id)
    if federated is None:
        return  # not a post we mirror at all -- nothing to edit

    remote_room = await repository.get_remote_actor_room(federated.author_actor_id)
    if remote_room is None:
        # Shouldn't happen -- import_note always resolves/creates the
        # actual author's own Remote User Room before ever recording this
        # FederatedEvent -- but best-effort throughout, same as everywhere
        # else in this module.
        return

    synapse = request.app.state.synapse
    config = request.app.state.config

    mentions = await resolve_mention_pills(request, room_id=federated.room_id, note=obj)
    plain, safe_html = strip_to_matrix_message(
        obj.get("content") or "", mention_pills=mentions.pills, media_type=obj.get("mediaType"),
    )
    if safe_html:
        safe_html = await inline_custom_emoji(
            request.app.state.http_client, synapse, repository, safe_html, obj.get("tag") or [],
            subject_id=ap_object_id,
        )
    new_content: dict = {"msgtype": "m.text", "body": plain}
    if safe_html and safe_html != plain:
        new_content["format"] = "org.matrix.custom.html"
        new_content["formatted_body"] = safe_html
    if mentions.mentioned_locals:
        new_content["m.mentions"] = {"user_ids": [a.matrix_user_id for a in mentions.mentioned_locals]}
    src = _source_post_url(obj)
    if src:
        new_content["external_url"] = src
    handle_content = await event_external_handle_content(request, federated.author_actor_id)
    if handle_content:
        new_content[EXTERNAL_HANDLE_FIELD] = handle_content

    # Only the first attachment (if any) is embedded as real Matrix media --
    # same reasoning as _import_note_locked's identical comment: an
    # ActivityPub post always maps to exactly one Matrix event.
    attachments = extract_attachments(obj)
    new_content, _first_attachment_mxc = await _attach_media_to_content(request, new_content, attachments)

    # MSC2676: the top-level body/formatted_body is the "* ..." fallback a
    # client that doesn't understand edits at all just shows as a plain
    # new message -- the real replacement lives entirely in m.new_content,
    # which a compliant client renders in the original event's place
    # instead. Same shape upsert_poll_tally_reply already builds for its
    # own edits elsewhere in this codebase.
    edit_content = dict(new_content)
    edit_content["body"] = f"* {new_content.get('body', '')}"
    if "formatted_body" in new_content:
        edit_content["formatted_body"] = f"* {new_content['formatted_body']}"
    edit_content["m.new_content"] = new_content
    edit_content["m.relates_to"] = {"rel_type": "m.replace", "event_id": federated.event_id}

    try:
        await synapse.send_message_event(
            federated.room_id, edit_content, as_user_id=remote_room.ghost_user_id,
            event_type=mirrored_post_event_type(config),
        )
    except SynapseError:
        logger.warning("Failed to mirror edit of %s", ap_object_id, exc_info=True)


async def _handle_add(request: Request, username: str, activity: Activity) -> None:
    """A followed remote actor pinned one of their own posts, or a mirrored
    Lemmy community's moderator list changed -- see
    ``_handle_pin_or_mod_activity``'s own docstring for how these are told
    apart.

    ``Add`` is also legitimately used in AS2 for unrelated things (e.g.
    PeerTube's "add a video to a playlist") -- the ``target`` check below
    is what tells a genuine pin/mod-list change apart from those."""
    await _handle_pin_or_mod_activity(request, activity, add=True)


async def _handle_remove(request: Request, username: str, activity: Activity) -> None:
    """The inverse of ``_handle_add`` -- see its docstring."""
    await _handle_pin_or_mod_activity(request, activity, add=False)


async def _handle_pin_or_mod_activity(request: Request, activity: Activity, *, add: bool) -> None:
    target = activity.target_id()
    if not target:
        return
    target_lower = target.lower()
    if "moderators" in target_lower:
        await maybe_handle_community_mod_list_change(request, activity, added=add)
        return
    if not any(marker in target_lower for marker in ("featured", "pinned")):
        # Not a pinned-posts Add/Remove (or we can't tell) -- e.g. a
        # PeerTube playlist membership change. Nothing for this bridge to
        # do with it.
        return
    await _handle_pin_activity(request, activity, pin=add)


async def _handle_pin_activity(request: Request, activity: Activity, *, pin: bool) -> None:
    """A followed remote actor pinned/unpinned one of their own posts --
    mirror it into their Remote User Room's own ``m.room.pinned_events``,
    so Element shows the same pinned-post indicator a real fediverse
    client would (see ``bridge.pinned_posts`` for the OUTBOUND half of
    this feature). Called only once ``_handle_pin_or_mod_activity`` has
    already confirmed ``activity.target_id()`` looks like a genuine
    featured/pinned collection, not a moderators one."""
    object_id = activity.object_id()
    if not object_id:
        return

    repository = request.app.state.repository
    remote_room = await repository.get_remote_actor_room(activity.actor)
    if remote_room is None:
        return  # not someone we follow -- no Remote User Room to mirror this into

    federated = await repository.get_federated_event_by_ap_object(object_id)
    if federated is None or federated.author_actor_id != activity.actor or federated.room_id != remote_room.room_id:
        # Either we never mirrored this post at all (pinned something
        # posted before we followed them -- no auto-import for v1, same
        # kind of deliberate scoping as bridge.quote_import_policy's
        # gating of a similar "should we go fetch something we don't
        # have" decision), or the activity doesn't check out (pinning a
        # post that isn't even theirs) -- either way, nothing safe to do.
        return

    synapse = request.app.state.synapse
    try:
        state = await synapse.get_room_state(
            remote_room.room_id, "m.room.pinned_events", "", as_user_id=remote_room.ghost_user_id
        )
    except SynapseError:
        state = {}  # nothing pinned yet in this room -- Synapse 404s rather than an empty list
    current = state.get("pinned") or []

    if pin:
        if federated.event_id in current:
            return
        new_pinned = [*current, federated.event_id]
    else:
        if federated.event_id not in current:
            return
        new_pinned = [event_id for event_id in current if event_id != federated.event_id]

    try:
        await synapse.send_state_event(
            remote_room.room_id, "m.room.pinned_events", "", {"pinned": new_pinned},
            as_user_id=remote_room.ghost_user_id,
        )
    except SynapseError:
        logger.warning("Failed to update pinned_events in %s", remote_room.room_id, exc_info=True)


async def _handle_block(request: Request, username: str, activity: Activity) -> None:
    """A remote actor blocked one of our local users -- surface it as a
    \U0001F6AB notification (user-requested, 2026-07-04).

    Mastodon/Pleroma DELIVER the ``Block`` activity to the blocked user's
    server (unless the instance is configured for stealth blocks) -- most
    software just receives it silently, but some (Pleroma-family frontends
    notably) show a "blocked you" notification, and that's the behavior
    wanted here. FEDERATED blocks only: a local user blocking another
    local user never produces an inbound activity, and per the user's
    explicit scoping shouldn't notify even if one someday did.

    A block SEVERS the blocker's follow of the target (fediverse
    semantics: the blocking server drops its user's follow locally and
    does NOT send a separate Undo(Follow) for it) -- so the follower
    record is removed here exactly like an inbound ``Undo(Follow)`` would
    (record only, no ghost kick, matching ``_handle_undo``). Without
    this, an unblock-and-refollow found the STALE follower record and
    ``_handle_follow``'s redelivery dedup swallowed the "is now following
    you" notification -- confirmed live (2026-07-04, first block test).
    Otherwise no side effects: anything already mirrored here stays, and
    the blocker's name renders as a pill only if a ghost already exists
    for them; a block is exactly the wrong reason to go provision one.
    """
    repository = request.app.state.repository
    config = request.app.state.config
    base = config.bridge.public_base_url

    # Shared-inbox deliveries resolve the target from the activity itself
    # (`object` names the blocked actor); the per-user inbox already knows.
    target_username = username_from_actor_url(base, activity.object_id() or "") or username
    if not target_username:
        return
    record = await repository.get_local_actor(target_username)
    if record is None:
        # Might be a PeerTube channel, a hosted Lemmy community, or a
        # hosted Group instead (see PeerTubeChannelRecord's own docstring
        # on the shared username namespace) -- same sever-the-follow
        # behavior, just no "blocked you" DM: there's no single Matrix
        # user to notify without resolving the owner, a fairly minor edge
        # case not worth the extra lookup here. The Lemmy/Group branches
        # were missing entirely before this comment was added -- a block
        # against either kind silently left a stale follower record.
        if (
            await repository.get_peertube_channel(target_username) is not None
            or await repository.get_lemmy_community(target_username) is not None
            or await repository.get_group(target_username) is not None
        ):
            await repository.remove_follower(target_username, activity.actor)
        return

    # Sever their follow BEFORE the silenced check: the record must go
    # regardless of whether a notification is wanted.
    await repository.remove_follower(record.username, activity.actor)

    if await is_silenced(repository, record.username, activity.actor):
        return  # they muted/blocked this account themselves -- no note needed

    profile = await repository.get_ghost_profile(activity.actor)
    if profile is not None and profile.handle:
        handle = profile.handle
        blocker_html = (
            await notification_actor_html(request, mxid=profile.mxid, handle=handle, display_name=profile.display_name)
            if profile.mxid
            else f"<strong>{html.escape(handle)}</strong>"
        )
    else:
        domain = urlsplit(activity.actor).hostname or ""
        localpart = activity.actor.rstrip("/").rsplit("/", 1)[-1]
        handle = f"@{localpart}@{domain}" if domain else activity.actor
        blocker_html = f"<strong>{html.escape(handle)}</strong>"

    await notify_user(
        request,
        matrix_user_id=record.matrix_user_id,
        content={
            "msgtype": "m.text",
            "body": f"\U0001F6AB {handle} blocked you.",
            "format": "org.matrix.custom.html",
            "formatted_body": f"<p>\U0001F6AB {blocker_html} blocked you.</p>",
        },
        kind="notify_blocks",
    )


async def _handle_delete(request: Request, username: str, activity: Activity) -> None:
    await _redact_for_ap_object(request, activity.object_id(), reason="Delete", actor_id=activity.actor)


async def _redact_for_ap_object(request: Request, ap_object_id: str | None, *, reason: str, actor_id: str) -> None:
    if not ap_object_id:
        return
    repository = request.app.state.repository
    target = await repository.get_federated_event_by_ap_object(ap_object_id)
    if target is None:
        return
    if target.author_actor_id != actor_id:
        # Whoever sent this isn't who actually authored the thing they're
        # asking us to redact -- a forged/mistargeted Delete (or Undo of
        # someone else's Announce). Refusing here is also what keeps a
        # resent/replayed Delete from an unrelated actor from re-redacting
        # (and re-spamming a fresh redaction event for) the same post over
        # and over, since it never gets past this check to begin with.
        logger.warning(
            "Refusing to redact %s for %s: sender %s is not the author %s",
            target.event_id, reason, actor_id, target.author_actor_id,
        )
        return
    remote_room = await repository.get_remote_actor_room_by_room_id(target.room_id)
    as_user = remote_room.ghost_user_id if remote_room else None
    try:
        await _redact_as(request.app.state.synapse, target.room_id, target.event_id, reason, as_user)
    except SynapseError:
        logger.warning("Failed to redact %s for %s", target.event_id, reason, exc_info=True)


async def _redact_as(synapse, room_id: str, event_id: str, reason: str, ghost: str | None) -> None:
    """Redact as the ghost of whoever deleted or undid the thing, so the
    room shows them doing it; if the ghost can't (e.g. it has left the
    room), as the bot, which can redact anyone's events in rooms it made."""
    if ghost:
        try:
            await synapse.redact_event(room_id, event_id, reason=reason, as_user_id=ghost)
            return
        except SynapseError:
            logger.info("Could not redact %s in %s as %s", event_id, room_id, ghost, exc_info=True)
    await synapse.redact_event(room_id, event_id, reason=reason)


async def _redact_reaction(request: Request, reaction: ReactionRecord) -> None:
    """Redact just the reaction (never the post it's on) that an inbound Undo
    is retracting. Redacts as ``reactor_ghost_mxid`` specifically -- the same
    ghost that sent it -- rather than the room's "owning" ghost, since
    redacting your own event is always permitted regardless of power level,
    while redacting someone else's usually isn't."""
    repository = request.app.state.repository
    try:
        await _redact_as(request.app.state.synapse, reaction.room_id, reaction.event_id, "Undo", reaction.reactor_ghost_mxid)
    except SynapseError:
        logger.warning("Failed to redact reaction %s in %s", reaction.event_id, reaction.room_id, exc_info=True)
    await repository.remove_reaction(reaction.activity_id)


async def _redact_repost_reaction(request: Request, target: FederatedEvent, ghost_mxid: str) -> None:
    """Crawls ``target``'s own reactions for the 🔁 ``ghost_mxid`` previously
    sent (``_react_repost``) and redacts it, for an inbound ``Undo(Announce)``.

    A live lookup rather than tracked bookkeeping: ``SynapseClient.
    get_relations`` is a cheap indexed query keyed off ``target`` itself
    (see its own docstring -- this bridge already relies on it being cheap
    enough to call on every public post/profile page view), not a room
    timeline crawl. Recording this reaction via ``ReactionRecord`` instead
    would collide with ``_handle_undo``'s existing reaction-vs-repost-card
    lookup chain if both were keyed off the same Announce activity id
    (whichever matches first wins and returns, silently skipping
    retraction of the other one) -- see ``_react_repost``'s own docstring.

    Best-effort throughout: a network hiccup here just leaves a stale
    reaction behind, never a dropped Undo."""
    synapse = request.app.state.synapse
    config = request.app.state.config
    bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    try:
        relations = await synapse.get_relations(
            target.room_id, target.event_id, rel_type="m.annotation", event_type="m.reaction", as_user_id=bot_mxid,
        )
    except SynapseError:
        logger.info(
            "Could not read reactions on %s in %s to undo a repost", target.event_id, target.room_id, exc_info=True
        )
        return
    for reaction_event in relations:
        if reaction_event.get("sender") != ghost_mxid:
            continue
        key = ((reaction_event.get("content") or {}).get("m.relates_to") or {}).get("key")
        if key != _REPOST_REACTION_KEY:
            continue
        reaction_event_id = reaction_event.get("event_id")
        if not reaction_event_id:
            continue
        try:
            await _redact_as(synapse, target.room_id, reaction_event_id, "Undo Announce", ghost_mxid)
        except SynapseError:
            logger.info("Failed to redact repost reaction %s in %s", reaction_event_id, target.room_id, exc_info=True)


async def _undo_repost_reaction(request: Request, reposted_object_id: str | None, reposter_actor_id: str) -> None:
    """Resolves the reposted post's own Matrix mirror and the reposter's own
    ghost mxid, then hands off to ``_redact_repost_reaction`` -- shared by
    both ways ``_handle_undo`` can learn ``reposted_object_id`` (a tracked
    repost card's own ``reposted_object_id``, or ``_embedded_announce_object_id``
    parsing the Undo's own embedded Announce). No-ops (nothing to undo, or
    no ghost to attribute/authorize the redaction as) rather than erroring,
    same as every other best-effort path in this module."""
    if not reposted_object_id:
        return
    repository = request.app.state.repository
    target = await repository.get_federated_event_by_ap_object(reposted_object_id)
    if target is None:
        return
    _, _, ghost_mxid_ = await resolve_actor_matrix_identity(request, reposter_actor_id)
    if ghost_mxid_ is None:
        return
    await _redact_repost_reaction(request, target, ghost_mxid_)


def _embedded_announce_object_id(activity: Activity) -> str | None:
    """The reposted post's own id from an inbound ``Undo(Announce)`` that
    embeds the full original ``Announce`` (rather than referencing it by
    bare id alone) -- e.g. Mastodon does this. Only reached when there's no
    repost-card ``FederatedEvent`` to pull ``reposted_object_id`` from
    instead (see ``_handle_undo``), i.e. the reposter isn't someone whose
    reposts get mirrored into their own room -- our only other way to learn
    what was reposted, short of not handling this Undo's reaction cleanup at
    all. Returns ``None`` (silently skipped by ``_undo_repost_reaction``) if
    the sender only referenced the Announce by bare id, since there's
    nothing to parse in that case."""
    inner = activity.object
    if not isinstance(inner, dict):
        return None
    inner_object = inner.get("object")
    if isinstance(inner_object, str):
        return inner_object
    if isinstance(inner_object, dict):
        return inner_object.get("id")
    return None


async def _resolve_inbox(request: Request, actor_id: str) -> str:
    inbox = await resolve_actor_inbox(request, actor_id)
    if not inbox:
        raise DeliveryError(f"No inbox known for actor {actor_id}")
    return inbox


async def _handle_create_dispatch(request: Request, username: str, activity: Activity) -> None:
    """A ``Create`` arriving addressed directly to one of OUR OWN hosted
    Lemmy communities (never Announce-wrapped -- nobody else announces for
    us, see ``bridge.lemmy_bridge``'s own module docstring) is diverted
    here first, before ``_handle_create``'s own ordinary Note/Video/
    Question handling ever runs -- a ``Page`` (new post) or a reply whose
    ``inReplyTo`` resolves into one of our own community rooms is NOT
    something ``_handle_create`` knows how to handle (a Page isn't a Note
    at all, and a reply there needs this bridge to re-announce it
    afterward, which ``_handle_create``'s own generic reply-threading has
    no reason to know about)."""
    if await maybe_handle_owned_community_create(request, activity):
        return
    # Same diversion, for a Create addressed directly to one of OUR OWN
    # hosted Groups -- see maybe_handle_owned_group_create's own docstring.
    if await maybe_handle_owned_group_create(request, activity):
        return
    await _handle_create(request, username, activity)


_HANDLERS = {
    "Follow": _handle_follow,
    "Join": _handle_join,
    "Accept": _handle_accept,
    "Reject": _handle_reject,
    "Undo": _handle_undo,
    "Create": _handle_create_dispatch,
    "Update": _handle_update,
    "Like": _handle_like_or_emoji_react,
    "Dislike": _handle_like_or_emoji_react,
    "EmojiReact": _handle_like_or_emoji_react,
    "View": _handle_view,
    "Announce": _handle_announce,
    "Block": _handle_block,
    "Delete": _handle_delete,
    "Add": _handle_add,
    "Remove": _handle_remove,
}
