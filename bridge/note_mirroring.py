"""Shared primitives for mirroring an ActivityStreams Note into a Matrix
Remote User Room, tagging/room-shaping the rooms the bridge creates, and
pushing a local actor's own identity changes out over ActivityPub.

Used by both ``bridge.commands`` (the ``import`` command, the various
room-creation flows, and the ``banner`` command) and ``bridge.inbox_dispatch``
(mirroring a followed account's own posts/replies, and -- via ``import_note``
-- importing whatever a followed account reposts), and by
``bridge.profile_posts`` (keeping a local actor's name/bio/avatar in sync
with their Profile Room's own Matrix state via ``push_profile_update``).
Lives here, in none of those, because ``commands`` and ``inbox_dispatch``
already depend on each other in one direction (``commands`` uses several of
``inbox_dispatch``'s reply-threading helpers) and ``profile_posts`` depends
on ``commands`` (for ``message_addresses_bot``) -- so anything needed by
more than one of them has to live somewhere none of them is, to avoid an
import cycle.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import Request

from bridge import domains
from bridge.activitypub.delivery import DeliveryError, deliver_activity
from bridge.activitypub.models import AS_PUBLIC, Activity, Actor, PublicKey, as2_list
from bridge.activitypub.remote_actor import (
    RemoteActorFetchError,
    extract_actor_url,
    extract_attachments,
    extract_banner_url,
    extract_icon_url,
    fetch_actor,
    resolve_actor_inbox,
)
from bridge.activitypub.sanitize import html_to_plain_text, mention_pill_key, plain_text_to_note_html, strip_to_matrix_message
from bridge.backstage_space import ensure_ghost_access, room_creation_join_kwargs
from bridge.custom_emoji import formatted_name_html, inline_custom_emoji, resolve_and_persist_emoji
from bridge.activitypub.urls import (
    actor_url,
    followers_url,
    following_url,
    inbox_url,
    main_key_id,
    outbox_url,
    shared_inbox_url,
    username_from_actor_url,
)
from bridge.ghosts import ensure_ghost_user, ghost_localpart, ghost_mxid, sync_ghost_profile
from bridge.matrix_links import matrix_to_link
from bridge.media import (
    build_ap_attachment,
    fetch_and_upload_media,
    fetch_and_upload_media_with_dimensions,
    filename_with_extension,
    matrix_msgtype_for_mimetype,
    media_caption,
    retargeted_filename,
    url_filename,
)
from bridge.notifications import notification_actor_html, notify_user
from bridge.peertube import resolve_media_type
from bridge.post_counts import refresh_counts
from bridge.repository import ActorRecord, ActorRepository, FederatedEvent, GhostProfile, RemoteActorRoom
from bridge.synapse_client import SynapseError
from bridge.video_thumbnails import cached_source_thumbnail, remember_source_thumbnail, video_info_fields
from bridge.domain_bots import bot_for_user, is_own_bot
from bridge.invite_levels import creation_power_override
from bridge.inviting import creation_invites, invite_after_creation, invite_into_bridge_room

logger = logging.getLogger(__name__)

# MSC4501 ("Rooms as Social Media Pages"), spiritual successor to the
# abandoned MSC3639:
# https://github.com/matrix-org/matrix-spec-proposals/pull/4501
# Set on every room the bridge itself creates to represent an ActivityPub
# profile -- a Remote User Room mirroring someone else's, or a local user's
# own via `create profile`. A room's type is immutable once created, so an
# already-existing room bound via `link profile` can never retroactively get
# this -- there's no way around that; it's Matrix's own constraint, not this
# bridge's choice.
SOCIAL_PROFILE_ROOM_TYPE = "org.matrix.msc4501.social.profile"

# MSC4501's "Group rooms" -- a shared social space with no single owner,
# set on a mirrored Lemmy community's own room (see bridge.lemmy_bridge).
SOCIAL_GROUP_ROOM_TYPE = "org.matrix.msc4501.social.group"

# MSC4501's other piece: a per-user profile field (via MSC4133 Extensible
# Profiles) pointing at which room is "the" official profile for that
# account, since a room merely being SOCIAL_PROFILE_ROOM_TYPE doesn't by
# itself mean it's the current one (see resolve_old_remote_actor_room for
# the same "room type alone isn't enough" problem on the read side). Set
# ONLY for ghosts (a Remote User Room mirroring someone else's fediverse
# account) -- never for a local user's own linked Profile Room, since a
# real Matrix account's own MSC4133 profile fields are that user's own to
# set, not this bridge's to puppet on their behalf, and per MSC4501 itself
# a local user may deliberately want a different room entirely as their
# general Matrix-wide social profile.
#
# Renamed from "...profile_room_id" (a bare room-id string) to
# "...profile_room" (2026-08-15): the MSC now specifies this as a BLOCK,
# {"room_id": ..., "via": [...]} -- see set_ghost_profile_room's own
# docstring for why `via` matters here specifically (a room ID alone isn't
# routable). Still under the unstable "org.matrix.msc4501." prefix -- see
# SOCIAL_PROFILE_USER_ID_STATE_TYPE's own comment on why this bridge keeps
# using that instead of the MSC's own eventual stable name until it's
# actually merged.
SOCIAL_PROFILE_ROOM_FIELD = "org.matrix.msc4501.social.profile_room"

# MSC4503 (External Protocol Handles) -- a ghost's actual ActivityPub
# handle (e.g. "@alice@mastodon.social"), which neither displayname (their
# free-text, non-unique AP display name) nor their bridge-generated MXID
# actually carries. Same field, same shape, used two ways -- see
# set_ghost_external_handle (an MSC4133 profile field, kept current) and
# event_external_handle_content (a point-in-time snapshot on each event,
# since a handle can change, e.g. Fediverse account migration, after a
# given event was already sent).
EXTERNAL_HANDLE_FIELD = "org.matrix.msc4503.external_handle"


# MSC4144 (unstable prefix, not yet accepted) per-message sender-profile
# override -- some bridges, including this one (see
# bridge.reaction_bridge._build_per_message_profile), stamp this on a
# message sent under a profile other than the room's own default. Used as
# a fallback attribution source below when EXTERNAL_HANDLE_FIELD isn't
# present on a referenced message's content.
PER_MESSAGE_PROFILE_FIELD = "com.beeper.per_message_profile"


def resolve_cross_bridge_handle(content: dict, *, fallback: str | None = None) -> str | None:
    """Best-available human-readable attribution for a message authored by
    a SIBLING bridge's own ghost (Bluesky/Nostr content mirrored in) --
    MSC4503 ``external_handle`` (the real fediverse-style handle both
    sibling bridges stamp on everything they mirror in, confirmed deployed
    by both, see EXTERNAL_HANDLE_FIELD's own docstring) first, then
    MSC4144's per-message profile displayname, then ``fallback``.

    Shared by ``bridge.reaction_bridge.send_cross_bridge_quote`` and
    ``bridge.profile_posts._maybe_handle_sibling_bridge_reply``/
    ``bridge.activitypub.routes._reconstruct_note_body`` so all three read
    attribution the same way rather than drifting into three slightly
    different heuristics."""
    handle_meta = content.get(EXTERNAL_HANDLE_FIELD) or {}
    per_message_profile = content.get(PER_MESSAGE_PROFILE_FIELD) or {}
    return handle_meta.get("handle") or per_message_profile.get("displayname") or fallback


def _external_handle_value(config, *, handle: str, profile_url: str | None = None) -> dict:
    """Builds an MSC4503 ``m.external_handle`` object. ``protocol.avatar_url``
    is the bridge bot's own configured avatar (``appservice.bot_avatar_mxc``,
    per the user's explicit choice 2026-07-10) -- omitted if the operator
    never set one, same as every other optional field here."""
    protocol: dict = {"id": "activitypub", "displayname": "Fediverse"}
    if config.appservice.bot_avatar_mxc:
        protocol["avatar_url"] = config.appservice.bot_avatar_mxc
    value: dict = {"handle": handle, "protocol": protocol}
    if profile_url:
        value["url"] = profile_url
    return value


async def set_ghost_external_handle(
    request: Request, *, mxid: str, handle: str, profile_url: str | None = None
) -> None:
    """Point ``mxid`` (a ghost) at ``handle`` as its MSC4503
    ``m.external_handle`` profile field -- same MSC4133 mechanism, same
    best-effort/off-by-default reasoning, as ``set_ghost_profile_room``
    right above (see ``bridge.config.BridgeSection.msc4503_external_handle``,
    "profile"/"both"). Call this every time a ghost's Remote User Room is
    registered or changes (a first follow, a mention-triggered import, or
    a ``;replace room``), same call sites as set_ghost_profile_room --
    a handle essentially never changes short of the account itself moving,
    which this bridge has no separate signal for anyway."""
    if request.app.state.config.bridge.msc4503_external_handle not in ("profile", "both"):
        return
    synapse = request.app.state.synapse
    config = request.app.state.config
    try:
        await synapse.set_profile_field(
            mxid, EXTERNAL_HANDLE_FIELD, _external_handle_value(config, handle=handle, profile_url=profile_url)
        )
    except SynapseError:
        logger.info("Could not set %s for %s", EXTERNAL_HANDLE_FIELD, mxid, exc_info=True)


async def clear_ghost_external_handle(request: Request, *, mxid: str) -> None:
    """Remove ``mxid``'s MSC4503 ``m.external_handle`` profile field, if
    set -- the inverse of ``set_ghost_external_handle``, used by
    ``;refresh`` to retract a stale field left over from before
    ``bridge.msc4503_external_handle`` was turned off (or set to
    "events" only), rather than leaving it stuck at whatever it was last
    set to forever. Best-effort, same as every other MSC4133 call here --
    a homeserver without MSC4133 support (or a field that was never set
    in the first place) just 404s/errors, silently."""
    synapse = request.app.state.synapse
    try:
        await synapse.delete_profile_field(mxid, EXTERNAL_HANDLE_FIELD)
    except SynapseError:
        logger.info("Could not clear %s for %s", EXTERNAL_HANDLE_FIELD, mxid, exc_info=True)


async def event_external_handle_content(request: Request, actor_id: str) -> dict | None:
    """The MSC4503 ``m.external_handle`` value to embed on a single mirrored
    event authored by ``actor_id``, or ``None`` if the feature is off or no
    handle is on record for them yet. Sourced from the already-cached
    ``GhostProfile.handle`` (no network fetch) -- deliberately without a
    ``url``, unlike the profile-field use above: that would need caching
    the actor's profile-page URL alongside the handle, a
    ``GhostProfile`` schema change this feature doesn't need badly enough
    to justify on its own. A per-event snapshot is exactly the point of
    this half of MSC4503 (see EXTERNAL_HANDLE_FIELD's own docstring) --
    called at every one of this bridge's existing content.external_url
    call sites, the closest existing precedent for "a link back to
    wherever this came from" on a mirrored event."""
    if request.app.state.config.bridge.msc4503_external_handle not in ("events", "both"):
        return None
    repository = request.app.state.repository
    ghost_profile = await repository.get_ghost_profile(actor_id)
    if ghost_profile is None or not ghost_profile.handle:
        return None
    return _external_handle_value(request.app.state.config, handle=ghost_profile.handle)


# The inverse of SOCIAL_PROFILE_ROOM_FIELD: a room-level state event
# (state_key "", content {"user_id": "@alice:example.org"}) asserting
# which Matrix user a Profile Room actually belongs to -- added to
# MSC4501 specifically for a case this bridge hits on every single
# Profile Room it creates: m.room.create's own "creator" is the bridge's
# bot, never the actual owner, so "creator" alone can never be trusted to
# answer "whose profile is this". Set ONLY on local Profile Rooms
# (bridge.commands._handle_create_profile/_handle_link_profile/
# _replace_profile_room) -- never Remote User Rooms, where the ghost
# already legitimately IS both the room's creator and the Matrix user it
# represents, so there's no creator/owner mismatch to resolve. Per the
# MSC, this event isn't one m.room.power_levels gives its own default
# override for, so it falls back to state_default (50, "Moderator") if
# nothing else is done -- meaning any Moderator, not just the room's
# actual owner, could otherwise reassign a profile out from under them.
# See SOCIAL_PROFILE_USER_ID_POWER_LEVEL below for the fix.
SOCIAL_PROFILE_USER_ID_STATE_TYPE = "org.matrix.msc4501.social.profile_user_id"

# The power level SOCIAL_PROFILE_USER_ID_STATE_TYPE should require to set,
# per the MSC's own explicit guidance -- keyed under the SAME unstable
# prefix actually being sent as the event type (not the future stable
# m.social.profile_user_id name the MSC's own JSON example shows): Matrix
# power-level enforcement matches on an event's literal type string, so a
# power_levels override keyed by the stable name would protect nothing
# while this bridge is still sending the unstable one, the same
# "don't use the future stable name early" reasoning as everywhere else
# in this file.
SOCIAL_PROFILE_USER_ID_POWER_LEVEL = 100

# Marks a mirrored event's content as relating to another event via some
# social-media-shaped relation -- MSC4501's own replacement for the earlier,
# repost-only ``social.repost_of`` field, generalized (same "rel_type"
# discriminator convention as Matrix's own ``m.relates_to``) to also cover
# SOCIAL_REL_TYPE_REPLY below. See bridge.inbox_dispatch's
# _handle_announce/_handle_create/_echo_reply_in_own_room, and
# bridge.config.BridgeSection.set_msc4501_relates_to (the toggle for
# whether this gets set at all; on by default). Shape per the MSC's own
# "Cross-room post references" section: {"rel_type": ..., "event_id": ...,
# "room_id": ..., "sender": "<referenced post's author's mxid>",
# "displayname": ... (optional), "content": {<the related event's own
# full, untouched Matrix content dict>}} -- the real event content
# (msgtype, url, info, etc.), not just its extracted text, since a
# plain-text-only copy would be blank for an uncaptioned image/video
# repost. ``sender`` is MANDATORY per the MSC (a viewer may not share a
# room with the referenced post's author at all, so there's no other way
# to attribute it) -- every call site skips setting this field entirely
# if the referenced author's mxid can't be resolved (see
# resolve_actor_matrix_identity), same as it already does when there's no
# local Matrix mirror to reference at all. Purely additive content on an
# ordinary m.room.message event -- unlike SOCIAL_POST_EVENT_TYPE below, a
# client with no idea what this is just ignores it.
SOCIAL_RELATES_TO_FIELD = "org.matrix.msc4501.social.relates_to"

# SOCIAL_RELATES_TO_FIELD's "rel_type" for a repost (Announce) or quote-post:
# the related event is the thing being reposted.
SOCIAL_REL_TYPE_REPOST = "org.matrix.msc4501.social.repost"

# SOCIAL_RELATES_TO_FIELD's "rel_type" for a followed account's reply
# echoed into their OWN Remote User Room (see _echo_reply_in_own_room) --
# the related event is the post being replied to. Distinct from the real
# Matrix thread relation (``rel_type: "m.thread"``, see
# thread_reply_relates_to below) that the CANONICAL threaded copy of the
# same reply carries in the conversation's own room: this one lives on a
# second, non-primary copy in a different room entirely, which isn't
# itself part of that Matrix thread.
SOCIAL_REL_TYPE_REPLY = "org.matrix.msc4501.social.reply"


def social_relates_to(
    rel_type: str,
    *,
    event_id: str,
    room_id: str,
    sender: str,
    content: dict | None = None,
    content_inline: bool = False,
    displayname: str | None = None,
    via: list[str] | None = None,
) -> dict:
    """Builds a ``SOCIAL_RELATES_TO_FIELD`` value -- shared by every mirrored
    event that relates to another one this way (a repost, a quote-post,
    or a cross-posted reply's echo). ``sender`` (the referenced post's own
    author's mxid) is mandatory per the MSC; callers are responsible for not
    calling this at all when it can't be resolved (see
    ``resolve_actor_matrix_identity``) -- there's no meaningful placeholder
    for a required field. ``displayname`` is the MSC's RECOMMENDED (not
    mandatory) snapshot of the referenced author's display name, included
    when the caller already has one on hand. ``via`` is the MSC's OTHER
    RECOMMENDED field, added 2026-08-15: the servers to try when resolving
    ``room_id`` (same convention as ``m.space.child``) -- every caller in
    this bridge references a room it created itself, so this is always
    ``[config.synapse.server_name]``; still a caller-supplied param rather
    than computed here, since this function stays a pure data builder with
    no ``request``/``config`` of its own.

    ``content_inline`` and ``content`` are mutually exclusive:
    ``content_inline=True`` takes precedence and omits ``content`` entirely,
    asserting the caller's own outer event ``content`` already IS a full
    copy of the referenced post rather than duplicating it a second time
    inside this block. Per the MSC's own text, this is ONLY valid for a
    genuine repost with no reposting-user commentary of its own
    (``SOCIAL_REL_TYPE_REPOST``'s pure-repost case -- see
    ``bridge.inbox_dispatch._build_repost_message``'s own docstring, the
    only caller that passes it) -- never a quote-post (whose outer content
    is the quoter's own caption, not a copy of the quoted post) and never
    ``SOCIAL_REL_TYPE_REPLY`` (whose outer content is always the replier's
    own text). A compliant reader has no way to separate genuine
    commentary from duplicated original text once ``content_inline`` is
    set, so callers with any commentary of their own MUST use ``content``
    instead."""
    value = {"rel_type": rel_type, "event_id": event_id, "room_id": room_id, "sender": sender}
    if displayname:
        value["displayname"] = displayname
    if via:
        value["via"] = via
    if content_inline:
        value["content_inline"] = True
    elif content is not None:
        value["content"] = content
    return value

# MSC4501's own fields for exactly what HAVEN_REMOVE_HEADER_FIELD (Haven's
# own bespoke, pre-standard convention -- retired 2026-07-13 now that the
# MSC itself covers this) used to signal: a mirrored event whose body/
# formatted_body starts with a bridge-generated attribution line -- "🔁 X
# reposted Y's post:" (_build_repost_message), "⤵️ Reply to X's post:"
# (_echo_reply_in_own_room), or a quote-post/captioned-repost's own tail
# (_quoted_post_render's inbound rendering, bridge.commands._handle_repost's
# outbound echo) -- ahead of/around the actual mirrored content. Per the
# MSC: "A compliant social client SHOULD render m.social.body/
# m.social.formatted_body in place of body/formatted_body when present. A
# non-compliant client... renders body/formatted_body exactly as it would
# for any other message, unaffected by these fields' presence" -- so,
# unlike the old boolean marker, these two carry the ACTUAL replacement
# content directly (just the reposter/replier's own real text and its HTML,
# with no bridge-generated header/quoted-content wrapper around it) rather
# than a flag telling a client how to edit body itself down to that same
# thing.
#
# Only ever set TOGETHER with SOCIAL_RELATES_TO_FIELD (never body/
# formatted_body's real content duplicated here with no relates_to signal
# to justify it), and only when there's something for them to actually
# carry -- omitted for a caption-less quote-post/reply whose own real text
# is empty, same as every other "don't add a field with nothing useful in
# it" convention already used everywhere else in this codebase. A
# briefly-tried alternative (always setting these to "" even when empty,
# so a compliant client never has to fall back to a presence check)
# was tried and reverted the same day, 2026-07-13: Haven already recognizes
# a caption-less repost by ``body`` alone being a bare matrix.to/matrix:
# permalink (see ``_build_repost_message``'s own docstring, MSC4501's own
# convention for that shape), so an empty ``social.body``/``formatted_body``
# added nothing a compliant client actually needed -- don't reintroduce it.
# Per the MSC's own "MUST only be set when body/formatted_body (and
# format) is also present" rule (trivially satisfied here -- every caller
# of these already has both) and its "MUST NOT be set on m.social.post
# events" rule (an ordinary top-level post has no bridge-generated header
# to strip in the first place, so no caller ever reaches for these there).
SOCIAL_BODY_FIELD = "org.matrix.msc4501.social.body"
SOCIAL_FORMATTED_BODY_FIELD = "org.matrix.msc4501.social.formatted_body"

# The event TYPE (not a content field) MSC4501 proposes in place of
# m.room.message for a "real" social-media-style post -- see
# bridge.config.BridgeSection.use_msc4501_post_event_type's own comment
# for why this is off by default and not just recommended-off but
# actually risky to turn on before MSC4501's own Phase 2: a client that
# has never heard of this event type won't render the event at all.
SOCIAL_POST_EVENT_TYPE = "org.matrix.msc4501.social.post"

# Bare boolean marker (not part of any spec -- a Haven-specific convention)
# on the bridge's own poll-tallies thread reply (see ``upsert_poll_tally_reply``
# below), so a
# later refresh can reliably find and edit THIS message again via
# SynapseClient.get_relations rather than creating a duplicate one --
# deliberately not stored in any DB table (this project's "read live state
# back out of Synapse instead" convention), since a thread can also contain
# genuine human replies this marker needs to be distinguishable from.
HAVEN_POLL_TALLY_REPLY_FIELD = "software.haven.poll.tally_reply"

POLL_END_EVENT_TYPE = "org.matrix.msc3381.poll.end"


def extract_poll_tallies(obj: dict) -> dict[str, int] | None:
    """Pulls current per-option vote counts out of a Question object's
    ``oneOf``/``anyOf``, per Mastodon's own actual wire shape (confirmed
    against ``ActivityPub::Parser::PollParser#cached_tallies`` in its
    source: each option is ``{"name": ..., "replies": {"totalItems": N}}``).
    Returns None if there's nothing usable (no options, or none with a
    name) rather than an empty dict, so callers can tell "nothing to show"
    apart from "all options have flatly zero votes"."""
    options = obj.get("oneOf") or obj.get("anyOf") or []
    tallies: dict[str, int] = {}
    for opt in options:
        if not isinstance(opt, dict):
            continue
        name = (opt.get("name") or "").strip()
        if not name:
            continue
        count = (opt.get("replies") or {}).get("totalItems")
        tallies[name] = count if isinstance(count, int) else 0
    return tallies or None


def render_poll_tallies(tallies: dict[str, int]) -> tuple[str, str]:
    """Builds the plain/HTML content for a poll's fediverse-tallies thread
    reply -- see this feature's own design/testing (numbers-and-percentage
    FIRST so a long option name just wraps away on its own instead of
    dragging the numeric columns out of alignment; a real ``<pre><code>``
    block for the HTML rendering, confirmed live to be the only tested
    approach that keeps the columns aligned regardless of label length)."""
    header = "\U0001F4CA Fediverse Tallies"
    total = sum(tallies.values()) or 1
    counts = list(tallies.values())
    count_width = max(len(str(c)) for c in counts)
    pct_strs = [f"{c / total * 100:.1f}" for c in counts]
    pct_width = max(len(s) for s in pct_strs)

    lines = []
    for i, ((label, count), pct_str) in enumerate(zip(tallies.items(), pct_strs), start=1):
        count_padded = str(count).rjust(count_width)
        pct_padded = pct_str.rjust(pct_width)
        lines.append(f"{i}. {count_padded} ({pct_padded}%)  {label}")
    plain = header + "\n" + "\n".join(lines)
    formatted = (
        f"<p><strong>{html.escape(header)}</strong></p>"
        "<pre><code>" + "\n".join(html.escape(line) for line in lines) + "</code></pre>"
    )
    return plain, formatted


async def find_poll_thread_children(request: Request, target: FederatedEvent) -> list[dict]:
    """One ``get_relations`` fetch of every reply in the poll's own thread,
    shared by the tally-reply lookup and the already-closed check -- a
    single round trip covers both rather than two."""
    try:
        return await request.app.state.synapse.get_relations(
            target.room_id, target.event_id, rel_type="m.thread"
        )
    except SynapseError:
        return []


async def upsert_poll_tally_reply(
    request: Request, *, target: FederatedEvent, tallies: dict[str, int],
    thread_children: list[dict],
) -> None:
    """Finds this poll's own fediverse-tallies reply (tagged with
    ``HAVEN_POLL_TALLY_REPLY_FIELD``, since a poll's thread can also
    contain genuine human replies this has to be distinguished from) among
    ``thread_children`` and edits it with the current numbers, or sends a
    fresh one -- which becomes the anchor every later update edits -- if
    none exists yet. No DB state at all; ``thread_children`` is read live
    from Synapse by the caller (shared with the already-closed check; pass
    ``[]`` for a poll that was JUST created, since it can't have a thread
    yet -- avoids a wasted fetch at import time).

    Sent as the bridge BOT, not the ghost -- unlike the poll itself and its
    eventual ``poll.end`` (both real mirrored copies of the remote account's
    own activity), this specific message is bridge-GENERATED informational
    content the remote account never actually said, same category as
    ``send_repost``'s own "you reposted" card (see its docstring for that
    distinction). The bot is always already a member of a Remote User Room
    with equal standing to the ghost (``additional_creators=[bot_mxid]`` at
    room-creation time -- see ``ensure_remote_actor_room``), so no extra
    join/invite step is needed here either."""
    synapse = request.app.state.synapse
    plain, formatted = render_poll_tallies(tallies)
    existing_id = next(
        (
            e.get("event_id") for e in thread_children
            if e.get("type") == "m.room.message" and (e.get("content") or {}).get(HAVEN_POLL_TALLY_REPLY_FIELD)
        ),
        None,
    )
    if existing_id is not None:
        new_content = {
            "msgtype": "m.text", "body": plain,
            "format": "org.matrix.custom.html", "formatted_body": formatted,
            HAVEN_POLL_TALLY_REPLY_FIELD: True,
        }
        content = {
            "msgtype": "m.text",
            "body": f"* {plain}",
            "format": "org.matrix.custom.html",
            "formatted_body": f"* {formatted}",
            "m.new_content": new_content,
            "m.relates_to": {"rel_type": "m.replace", "event_id": existing_id},
        }
    else:
        content = {
            "msgtype": "m.text", "body": plain,
            "format": "org.matrix.custom.html", "formatted_body": formatted,
            HAVEN_POLL_TALLY_REPLY_FIELD: True,
            "m.relates_to": thread_reply_relates_to(event_id=target.event_id, thread_root_event_id=None),
        }
    config = request.app.state.config
    bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    try:
        await synapse.send_message_event(target.room_id, content, as_user_id=bot_mxid)
    except SynapseError:
        logger.warning("Failed to update poll tally reply for %s", target.ap_object_id, exc_info=True)


async def maybe_send_poll_end(
    request: Request, *, target: FederatedEvent, ghost_user_id: str, thread_children: list[dict],
) -> bool:
    """Sends ``org.matrix.msc3381.poll.end`` for a poll confirmed closed --
    as the GHOST (not the bot), since this is the poll author's own real
    act, exactly like every other mirrored copy of their activity, not
    bridge-generated commentary (see ``bridge.reaction_bridge.send_repost``'s
    docstring for that distinction). The ghost is already guaranteed a room
    member (it created the room), so no extra join step is needed.

    Idempotent -- checked live (no new DB state) against whether a
    ``poll.end`` has already been posted in this thread, so calling this
    repeatedly (a redelivered/repeated Update, or a user re-running
    ``;refresh poll`` after it's already closed) costs one cheap read each
    time after the first, never a repeat write. Returns True once the poll
    is known-closed in Matrix, whether this call is what sent it or it was
    already there."""
    if any(e.get("type") == POLL_END_EVENT_TYPE for e in thread_children):
        return True
    try:
        await request.app.state.synapse.send_message_event(
            target.room_id,
            {
                POLL_END_EVENT_TYPE: {},
                "org.matrix.msc1767.text": "The poll has closed.",
                "m.relates_to": {"rel_type": "m.reference", "event_id": target.event_id},
            },
            event_type=POLL_END_EVENT_TYPE,
            as_user_id=ghost_user_id,
        )
        return True
    except SynapseError:
        logger.warning("Failed to mirror poll close for %s", target.ap_object_id, exc_info=True)
        return False


async def refresh_poll_tallies(request: Request, *, target: FederatedEvent) -> bool:
    """Actively re-fetches a mirrored poll's own live AP object, rather
    than only ever waiting for a push ``Update`` -- confirmed some remote
    implementations (Pleroma/Akkoma, verified directly against their
    source) never send one at all, live or at close, so relying solely on
    inbound delivery leaves a poll's tallies permanently stuck wherever
    they were at import time. Reflects whatever the live fetch finds:
    refreshed tallies via the same thread-reply upsert an inbound Update
    would trigger, and the poll's closed state via the same idempotent
    ``poll.end`` logic.

    Shared by a local vote on a mirrored poll
    (``bridge.poll_bridge.maybe_federate_poll_vote``, right after
    delivering the vote itself) and the ``;refresh poll`` command
    (``bridge.commands``) -- both are user-triggered, not remote-triggered,
    so neither needs the inbound Update handler's own spam-guard cooldown
    (see ``bridge.inbox_dispatch._TALLY_REFRESH_COOLDOWN_SECONDS`` --
    that one exists specifically because a hostile/buggy remote server can
    push as often as it likes; nothing here is remote-triggered the same
    way).

    Returns False if the poll's live object couldn't be fetched at all
    (network error, deleted, no longer a Question, or ``target`` isn't a
    tracked Remote User Room's poll) -- True otherwise, whether or not
    anything about it had actually changed."""
    repository = request.app.state.repository
    remote_room = await repository.get_remote_actor_room_by_room_id(target.room_id)
    if remote_room is None:
        return False
    try:
        question = await fetch_actor(request, target.ap_object_id)
    except RemoteActorFetchError:
        return False
    if question.get("type") != "Question":
        return False

    thread_children = await find_poll_thread_children(request, target)
    tallies = extract_poll_tallies(question)
    if tallies is not None:
        await upsert_poll_tally_reply(request, target=target, tallies=tallies, thread_children=thread_children)
    if question.get("closed"):
        await maybe_send_poll_end(
            request, target=target, ghost_user_id=remote_room.ghost_user_id, thread_children=thread_children,
        )
    return True


def mirrored_post_event_type(config) -> str:
    """The event type to use when mirroring a remote fediverse account's
    own posts, replies, and reposts into Matrix (never DMs/Chats, which
    aren't "posts") -- SOCIAL_POST_EVENT_TYPE if
    ``bridge.use_msc4501_post_event_type`` is on, otherwise the ordinary
    ``m.room.message`` every client already understands."""
    return SOCIAL_POST_EVENT_TYPE if config.bridge.use_msc4501_post_event_type else "m.room.message"


def strip_social_body_for_post_event_type(content: dict, event_type: str) -> None:
    """MSC4501: ``social.body``/``social.formatted_body`` MUST NOT be set on
    ``social.post``-typed events -- a dedicated post has no non-compliant
    room timeline to accommodate, so there's nothing for them to duplicate
    away from. Every caller that sets these fields also chooses its event
    type via ``mirrored_post_event_type`` independently of that, so this is
    called right before sending, once ``content`` is otherwise finished,
    to strip them back out for the one event type that must never carry
    them. A no-op (and safe to call unconditionally) when neither field is
    actually present."""
    if event_type == SOCIAL_POST_EVENT_TYPE:
        content.pop(SOCIAL_BODY_FIELD, None)
        content.pop(SOCIAL_FORMATTED_BODY_FIELD, None)


def mark_wordless_attachment(content: dict, *, has_own_attachment: bool) -> None:
    """A quote or cross-posted reply whose poster attached media but wrote
    nothing gets an empty ``social.body``, telling an MSC4501 client there
    is no caption: without it, the client falls back to ``body``, which on
    a media event reads as the caption and holds the "reposted X's post" or
    "Reply to" lines meant for other clients. ``social.formatted_body`` is
    left out, since both fields empty is how a plain repost reads. Only
    for the poster's own attachment (not a quoted post's preview media),
    and never on a ``content_inline`` copy of the original."""
    relation = content.get(SOCIAL_RELATES_TO_FIELD)
    if (
        has_own_attachment
        and isinstance(relation, dict)
        and not relation.get("content_inline")
        and SOCIAL_BODY_FIELD not in content
    ):
        content[SOCIAL_BODY_FIELD] = ""


# No stable Matrix state event exists yet for a room's "banner"/header image
# (distinct from m.room.avatar) as of 2026-07 -- MSC4221 ("Room Banners":
# https://github.com/matrix-org/matrix-spec-proposals/pull/4221) proposes
# m.room.banner for exactly this, but per that MSC's own "Unstable prefix"
# section, implementations should use page.codeberg.everypizza.room.banner
# until it's actually merged, not m.room.banner itself (the same
# "don't use the future stable name early" reasoning as SOCIAL_PROFILE_ROOM_TYPE
# above). Content shape mirrors m.room.avatar's own: {"url": "mxc://..."}.
# Used for both a local user's own Profile Room (bridge.commands._handle_banner)
# and a ghost's Remote User Room, kept in sync with the remote actor's own
# AP ``image`` field (see _handle_update in bridge.inbox_dispatch).
PROFILE_BANNER_STATE_TYPE = "page.codeberg.everypizza.room.banner"

# Explicit room version for the ``;replace`` family -- this server's own
# configured default room version is v11, not v12, so leaving
# SynapseClient.create_room's ``room_version`` unset here would create a v11
# room while still omitting the creator from ``power_level_content_override``
# (see e.g. _replace_profile_room), which v11 rejects (only v12 gives a
# creator implicit power, letting the override omit them safely).
REPLACE_ROOM_VERSION = "12"

# A Remote User Room's and a local Profile Room's own join_rule are each
# separately configurable (bridge.config.BridgeSection.ghost_room_join_rule /
# local_profile_room_join_rule) -- this constant is now just the fixed
# default for a ghost's DM/Chat room specifically (ensure_ghost_dm_room/
# ensure_ghost_chat_room and their `;replace room` equivalents), which stays
# knock-only unconditionally: it's how the intended local user lets
# themselves back into a private 1:1 room they already know the ID of (e.g.
# after a `;replace room`) without needing an admin -- see
# bridge.membership.maybe_handle_knock, which auto-accepts a knock using the
# same rules as the `rejoin` command. Not exposed as its own setting since a
# DM/Chat's privacy concern (letting the ONE intended person back in) is
# different from a profile room's (who can discover/follow it at all).
KNOCK_JOIN_RULE = "knock"


async def sync_remote_room_history_visibility(request: Request, *, room_id: str) -> None:
    """Sets (or actively un-sets) ``history_visibility: world_readable`` on
    a Remote User Room, per ``bridge.world_readable_remote_rooms`` -- called
    both right after a Remote User Room is created (every creation path:
    ``;follow``, ``;import``, an inbound mention/reply auto-import,
    ``;replace room``) and from ``;refresh`` run inside one
    (``bridge.commands._handle_refresh``), so a later config change
    converges already-existing rooms too, not just newly-created ones --
    same "actively converge to current config, don't just apply once and
    forget" pattern as that command's own MSC4503 ``m.external_handle``
    field. Independent of ``ghost_room_join_rule``: this only ever touches
    history_visibility, never join_rules. Best-effort, matching this
    module's own room-styling calls."""
    config = request.app.state.config
    synapse = request.app.state.synapse
    visibility = "world_readable" if config.bridge.world_readable_remote_rooms else "shared"
    # The bot is only invited into a room its ghost just made, and takes
    # the invite asynchronously: joining first (a no-op once it's in)
    # keeps this from failing, as it did for a few rooms, which then
    # stayed "shared" (see bridge.room_widget's identical join).
    try:
        await synapse.join_room(room_id, as_user_id=_bot_mxid(config))
    except SynapseError:
        logger.info("Bot could not join %s before setting its history_visibility", room_id, exc_info=True)
    try:
        await synapse.send_state_event(
            room_id, "m.room.history_visibility", "", {"history_visibility": visibility},
            as_user_id=_bot_mxid(config),
        )
    except SynapseError:
        logger.info("Could not set history_visibility=%s on %s", visibility, room_id, exc_info=True)


def _bot_mxid(config) -> str:
    return f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"


def source_post_url(note: dict) -> str | None:
    """The fediverse permalink for a mirrored post, so the mirrored Matrix
    event can carry a link back to it -- preferred over the Note's bare
    ``id`` (often an API endpoint rather than something a human can open).
    Handles the shapes seen in the wild: a bare URL string, a Link object,
    or a list of either (some implementations offer multiple
    representations -- we just use the first). Falls back to ``id`` if no
    usable ``url`` is present.

    Carried on the mirrored event as ``external_url`` -- not part of any
    current Matrix spec (there's no MSC for it), but an unprefixed field
    already used the same way by the wider mautrix bridge ecosystem
    (``mautrix.types.BaseMessageEventContent.external_url``), so reusing it
    keeps us consistent with bridges everyone already interops with instead
    of inventing a competing namespaced field.
    """
    url = note.get("url")
    if isinstance(url, list):
        url = url[0] if url else None
    if isinstance(url, dict):
        url = url.get("href") or url.get("url")
    if isinstance(url, str) and url:
        return url
    obj_id = note.get("id")
    return obj_id if isinstance(obj_id, str) else None


# ActivityPub predates nothing earlier than this by any real margin (the
# protocol itself dates to 2018, its OStatus-era predecessors to ~2010) --
# used purely as a sanity floor for a "published" timestamp so an obviously
# bogus value (a server's own clock defaulting to the Unix epoch, or some
# other clearly-wrong constant) doesn't get treated as real history. Not
# meant to be a precise cutoff, just implausibly early.
_EARLIEST_PLAUSIBLE_PUBLISHED = datetime(2000, 1, 1, tzinfo=timezone.utc)


def resolve_event_ts(note: dict, *, max_clock_skew: int, max_backdate_days: int = 730) -> int | None:
    """Parses a Note's own ``published`` field into Unix milliseconds, for
    ``SynapseClient.send_message_event``'s ``ts`` (timestamp massaging) --
    so a mirrored post's displayed time matches when it was actually
    posted on the fediverse, not when the bridge happened to process it
    (which is what plain "now" delivery, or a backfill running long after
    the fact, would otherwise show).

    Returns None (falls back to "now", exactly today's behavior prior to
    this) if ``published`` is missing, unparseable, or implausible --
    either more than ``max_clock_skew`` seconds in the future (the same
    tolerance already used for signature verification -- see
    ``bridge.config.FederationSection``), or before whichever is LATER of
    ``_EARLIEST_PLAUSIBLE_PUBLISHED`` or ``max_backdate_days`` ago.

    The ``max_backdate_days`` bound exists for a completely different
    reason than the other two (a malfunctioning/lying server) -- confirmed
    live against this project's own production Synapse that a custom
    ``ts`` older than its configured ``retention.default_policy.max_lifetime``
    is silently accepted (200 OK, a real event_id) but then never actually
    reachable again -- not via a later GET, not via ``/messages``, nothing.
    That's a silent post-drop, strictly worse than just showing "now" as
    this bridge always has, and there is no Client-Server API to discover
    a homeserver's own retention policy -- see
    ``bridge.config.FederationSection.max_backdate_days``, which the
    operator must set by hand to match (or stay safely below) their own
    server's policy, if it has one at all."""
    published = note.get("published")
    if not isinstance(published, str):
        return None
    try:
        parsed = datetime.fromisoformat(published.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    now = datetime.now(timezone.utc)
    earliest_allowed = max(_EARLIEST_PLAUSIBLE_PUBLISHED, now - timedelta(days=max_backdate_days))
    if parsed < earliest_allowed:
        return None
    if (parsed - now).total_seconds() > max_clock_skew:
        return None
    return int(parsed.timestamp() * 1000)


def thread_reply_relates_to(*, event_id: str, thread_root_event_id: str | None) -> dict:
    """``m.relates_to`` for a real Matrix thread reply to ``event_id``.

    A real thread (not just a rich-reply quote block) needs the relation's
    OWN ``event_id`` to point at the root of the whole chain, not the
    immediate parent -- so this inherits ``thread_root_event_id`` if
    ``event_id`` is itself already part of one (Matrix threads don't
    nest), otherwise starts a fresh thread rooted at ``event_id`` itself
    (matching what a client's own "reply in thread" action would do for a
    not-yet-threaded message).

    Shared by every bot-composed reply that needs to land in the right
    thread: ``bridge.inbox_dispatch._mirror_note_as_reply`` (an inbound AP
    reply) and the ``;repost``/reaction-repost confirmation notices
    (``bridge.commands``, ``bridge.reaction_bridge``) alike.
    """
    return {
        "rel_type": "m.thread",
        "event_id": thread_root_event_id or event_id,
        "is_falling_back": True,
        "m.in_reply_to": {"event_id": event_id},
    }


REPOST_CAPTION_MARKER = "\n\n\U0001F501 reposted "


def build_repost_note_content(caption: str, quote_uri: str, mention_links: dict[str, str] | None = None) -> str:
    """The AP ``content`` HTML for a ``;repost``-command Note: the user's
    own caption, then "RT: <link>" -- other implementations use this exact
    shape as their own fallback for a receiver that doesn't understand
    ``quoteUri`` at all, and ``bridge.inbox_dispatch._strip_quote_tail``/
    ``_strip_quote_tail_html`` strip exactly this same shape back out on
    the way in, so it's also what a receiver-facing reader should expect
    on the way out.

    Shared between ``bridge.commands._handle_repost`` (building it fresh,
    for the actual outbound ``Create``) and ``bridge.activitypub.routes``
    (reconstructing it for the outbox/a dereferenced Note -- see
    ``split_repost_caption`` below) so the two can never drift apart and
    quietly disagree about what a repost's AP content actually looks like."""
    return plain_text_to_note_html(caption, mention_links) + (
        f'<p>RT: <a href="{html.escape(quote_uri)}">{html.escape(quote_uri)}</a></p>'
    )


def build_sibling_reply_note_content(
    body: str, external_url: str, display_name: str | None, mention_links: dict[str, str] | None = None
) -> str:
    """The AP ``content`` HTML for a Profile-Room reply to a sibling
    bridge's ghost (Bluesky/Nostr content mirrored in by
    ``matrix-appservice-atproto``/``matrix-appservice-nostr`` -- see
    ``bridge.profile_posts._maybe_handle_sibling_bridge_reply``): a
    "⤵️ Reply to <display name>'s post:" line linking to
    ``external_url`` (the sibling bridge's own stamped permalink for the
    ghost's mirrored content), then the replier's own text. Same emoji/
    wording/colon as every other reply header in this bridge
    (``_echo_reply_in_own_room``, ``_render_reply_header``,
    ``bridge.reaction_bridge.send_cross_bridge_quote``'s own Matrix-side
    echo card for this exact interaction) -- confirmed drifted (↩️, no
    colon) until 2026-11-27.

    There's no real AP object to set ``inReplyTo``/``quoteUri`` to here --
    the replied-to post isn't ActivityPub content at all -- so, like
    ``build_repost_note_content``'s own "RT: <link>" fallback, this is
    plain embedded content any fediverse client can render, not a
    protocol-level relation. Shared between the live send and
    ``bridge.activitypub.routes``'s own reconstruction (see
    ``_reconstruct_note_body``) so a re-fetched/outbox copy never drifts
    from what was actually delivered."""
    who = display_name or external_url
    header = (
        f'<p>⤵️ Reply to <a href="{html.escape(external_url)}">{html.escape(who)}</a>\'s post:</p>'
    )
    return header + plain_text_to_note_html(body, mention_links)


def sibling_repost_caption(relation: dict, content: dict) -> str:
    """What the reposter wrote in a repost record of a sibling bridge's
    post (``relation``: its ``SOCIAL_RELATES_TO_FIELD``; ``content``: its
    latest content). Empty for a plain repost; a quote's own words
    otherwise, read the way ``bridge.msc4501_records.
    classify_msc4501_record`` reads every such record (a bridge card's
    words above its "🔁 reposted X's post:" lines included)."""
    from bridge.msc4501_records import RECORD_QUOTE, classify_msc4501_record

    record = classify_msc4501_record(content, relation)
    return record.caption if record.kind == RECORD_QUOTE else ""


def sibling_post_text(content: dict) -> str:
    """A sibling bridge's mirrored post's own words: ``SOCIAL_BODY_FIELD``
    (a reply's or quote's text without its header) when it has one, else
    its body, but not a bare filename."""
    said = content.get(SOCIAL_BODY_FIELD)
    if isinstance(said, str):
        return _without_quoted_link(said.strip(), content)
    if content.get("msgtype") in ("m.image", "m.video", "m.audio", "m.file"):
        return media_caption(content)
    return str(content.get("body") or "").strip()


_TRAILING_LINK_RE = re.compile(r'(?:\s|<br\s*/?>)*<a href="([^"]*)">([^<]*)</a>\s*$')


def _without_quoted_link(text: str, content: dict) -> str:
    """``text`` (a sibling post's ``social.body``) without a last line
    that is only its link to the post it quotes, which the quote already
    shows: older Nostr bridge copies kept a quote's own nostr: link as a
    trailing "post" link."""
    target = (content.get(SOCIAL_RELATES_TO_FIELD) or {}).get("event_id")
    formatted = content.get(SOCIAL_FORMATTED_BODY_FIELD)
    if not isinstance(target, str) or not target or not isinstance(formatted, str):
        return text
    match = _TRAILING_LINK_RE.search(formatted)
    if match is None or target not in html.unescape(match.group(1)):
        return text
    label = html.unescape(match.group(2))
    head = text[: -len(label)] if label and text.endswith(label) else None
    if head is None or (head and not head.endswith("\n")):
        return text
    return head.strip()


def build_sibling_repost_note_content(
    caption: str, external_url: str, display_name: str | None, original_text: str = "",
    mention_links: dict[str, str] | None = None,
) -> str:
    """The AP ``content`` HTML for a repost of a sibling bridge's ghost
    (Bluesky/Nostr content mirrored in by ``matrix-appservice-atproto``/
    ``matrix-appservice-nostr`` -- see
    ``bridge.profile_posts._maybe_handle_sibling_bridge_repost``): a
    the reposter's own caption, if any, a "🔁 reposted <display name>'s
    post:" line linking to ``external_url``, the original's text in a
    blockquote, then
    "RT: <link>" as the last line: the sibling bridges' layout. Same lowercase "reposted"
    + colon as every other repost header in this bridge (confirmed
    drifted to a capitalized "Reposted" until 2026-11-27).

    Same reasoning as ``build_sibling_reply_note_content`` for why this is
    plain embedded content rather than a protocol-level ``Announce``/
    ``quoteUri`` relation (there's no real foreign AP object here at all),
    and mirrors that function's header shape -- this just didn't exist
    until now, so a cross-bridge repost federated to the fediverse with no
    attribution at all while the exact same situation already gets one on
    both the Nostr and Bluesky side (confirmed live 2026-11-26: a repost of
    a poa.st post showed "🔁 reposted X's post" on its Nostr mirror but only
    a bare "RT: <link>" on the fediverse side). Shared between the live
    send (``bridge.reaction_bridge.send_cross_bridge_quote``) and
    ``bridge.activitypub.routes``'s own reconstruction (see
    ``_reconstruct_note_body``) so a re-fetched/outbox copy never drifts
    from what was actually delivered."""
    who = display_name or external_url
    header = f'<p>\U0001F501 reposted <a href="{html.escape(external_url)}">{html.escape(who)}</a>\'s post:</p>'
    link = f'<p>RT: <a href="{html.escape(external_url)}">{html.escape(external_url)}</a></p>'
    return (
        (plain_text_to_note_html(caption, mention_links) if caption else "")
        + header
        + (f"<blockquote>{plain_text_to_note_html(original_text)}</blockquote>" if original_text else "")
        + link
    )


async def sibling_author_name(request: Request, room_id: str, event_id: str) -> str | None:
    """The Matrix display name of whoever sent ``event_id`` (a sibling
    bridge's ghost), for a header whose post carries no handle or name of
    its own. None if it can't be found."""
    config = request.app.state.config
    synapse = request.app.state.synapse
    bot = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    try:
        sender = (await synapse.get_event(room_id, event_id, as_user_id=bot)).get("sender")
    except SynapseError:
        return None
    if not isinstance(sender, str) or not sender:
        return None
    for lookup in (
        lambda: synapse.get_room_state(room_id, "m.room.member", sender, as_user_id=bot),
        lambda: synapse.get_profile(sender),
    ):
        try:
            name = (await lookup() or {}).get("displayname")
        except SynapseError:
            continue
        if isinstance(name, str) and name.strip():
            return " ".join(name.split())
    return None


def build_sibling_note(
    base_url: str,
    *,
    original_content: dict,
    target_room_id: str,
    target_event_id: str,
    server_name: str,
    caption: str,
    is_reply: bool,
    own_media_content: dict | None = None,
    author_name: str | None = None,
) -> tuple[str, dict | None, str]:
    """``(content_html, attachment, link)`` of the AP Note for a repost
    of, or reply to, a sibling bridge's post (``original_content``: that
    post's current Matrix content). Shared by the live send
    (``bridge.reaction_bridge.send_cross_bridge_quote``), edits
    (``bridge.edit_bridge``) and the serving routes' reconstruction, so
    the three never drift. The attachment is the poster's own media
    (``own_media_content``, a quote's or reply's own image) when there is
    one, else the original's. ``author_name`` (``sibling_author_name``)
    names the original's author when the post itself doesn't; failing
    both, the header says "Anonymous"."""
    link = original_content.get("external_url")
    if not isinstance(link, str) or not link:
        link = matrix_to_link(target_room_id, target_event_id, via=[server_name])
    handle = resolve_cross_bridge_handle(original_content, fallback=author_name or "Anonymous")
    if is_reply:
        content_html = build_sibling_reply_note_content(caption, link, handle)
    else:
        content_html = build_sibling_repost_note_content(caption, link, handle, sibling_post_text(original_content))
    attachment = build_ap_attachment(base_url, own_media_content) if own_media_content else None
    if attachment is None and original_content:
        attachment = build_ap_attachment(base_url, original_content)
    return content_html, attachment, link


def split_repost_caption(echo_body: str) -> str:
    """Recovers just the caption typed into ``;repost <caption>`` from its
    own Matrix profile-room echo body (see ``bridge.commands.
    _handle_repost`` -- the echo reads "{caption}\n\n\U0001F501 reposted
    X's post: ..." for a Matrix audience, which is NOT the same content
    that actually went out over ActivityPub for this same post -- see
    ``build_repost_note_content``). Used by ``bridge.activitypub.routes``
    to reconstruct the correct AP content for the outbox/a dereferenced
    Note, rather than serving the Matrix echo's own wording (which would
    otherwise show a stray matrix.to link and no ``quoteUri`` at all to a
    remote server re-fetching this post fresh, rather than trusting the
    originally-delivered ``Create``'s embedded copy). Returns the whole
    string unchanged if the marker isn't present -- shouldn't happen for
    anything actually built by ``_handle_repost``, but never worse than
    treating the whole thing as the caption."""
    return echo_body.split(REPOST_CAPTION_MARKER, 1)[0]


def resolve_actor_display_name(actor_doc: dict, fallback: str) -> str:
    """``actor_doc``'s own ``name`` (falling back to ``fallback``, e.g. the
    username), stripped -- the ONE place every ghost-display-name-setting
    call site derives this string, so ``synapse.set_display_name``, the
    MSC4589 ``formatted_displayname`` built from it, and ``m.room.name``
    (see ``bridge.ghosts.sync_ghost_profile``'s own room-name sync) always
    get byte-for-byte the SAME string.

    Confirmed live 2026-11-27 (Haven): a remote actor's own ``name`` field
    can carry trailing (or internal) whitespace a non-Matrix-aware remote
    server never trims -- and MSC4589's own consistency rule requires
    ``formatted_displayname``'s reconstructed text to be byte-for-byte the
    plain ``displayname`` with NO tolerance at all, so even a single
    trailing space anywhere this string flows through (but not through
    SOME other copy of it) silently breaks the whole feature for that
    ghost. Stripping ONCE, here, and reusing the result everywhere,
    guarantees that rather than relying on every caller -- or Synapse
    itself -- to normalize identically on their own."""
    return (actor_doc.get("name") or "").strip() or fallback


async def resolve_actor_matrix_identity(request: Request, actor_id: str) -> tuple[str, str, str | None]:
    """``(handle, display_name, mxid_or_None)`` for ``actor_id`` -- the
    shared lookup ``actor_html_with_avatar`` builds its pill from, factored
    out so a caller that needs the raw mxid/display_name themselves (rather
    than an HTML snippet) doesn't have to re-derive this same
    local-actor-vs-ghost-profile-vs-unknown-remote resolution by hand. Used
    by ``bridge.inbox_dispatch``/``bridge.commands``/``bridge.reaction_bridge``
    to populate ``m.social.relates_to``'s mandatory ``sender`` (and
    RECOMMENDED ``displayname``) fields per MSC4501 -- see
    ``SOCIAL_RELATES_TO_FIELD``'s own docstring."""
    config = request.app.state.config
    repository = request.app.state.repository
    base = config.bridge.public_base_url

    username = username_from_actor_url(base, actor_id)
    display_name: str
    handle: str
    mxid: str | None
    if username is not None:
        local_actor = await repository.get_local_actor(username)
        if local_actor is None:
            return actor_id, actor_id, None
        handle = domains.handle(username)
        display_name = local_actor.display_name or username
        mxid = local_actor.matrix_user_id
    else:
        profile = await repository.get_ghost_profile(actor_id)
        if profile is None:
            domain = urlsplit(actor_id).hostname or ""
            localpart = actor_id.rstrip("/").rsplit("/", 1)[-1]
            handle = f"@{localpart}@{domain}" if domain else localpart
            return handle, handle, None
        handle = profile.handle or actor_id
        display_name = profile.display_name or handle
        mxid = profile.mxid
    return handle, display_name, mxid


async def actor_html_with_avatar(request: Request, actor_id: str) -> tuple[str, str]:
    """``(plain_handle, html_snippet)`` for ``actor_id`` -- a Matrix pill if
    there's a real mxid for them (a ghost, or a local actor's own account),
    bold plain text otherwise. No explicit avatar image: a Matrix pill
    already renders one on its own in every client this bridge has been
    checked against, so embedding a second, separate ``<img>`` next to it
    would just be redundant.

    The pill anchor ALWAYS carries the display name as its inner text --
    the project-wide convention for every user pill this bridge emits, set
    by the user (2026-07-03). It used to be empty (an older Element X
    build had been observed rendering its own generated pill AND the
    anchor's inner content side by side), but an empty anchor contributes
    NOTHING to anything that extracts the message's text content, which
    is exactly what Element Web's desktop notification text does: a repost
    card notified as "reposted 's post" with both names missing (reported
    live via dunst, 2026-07-03). With the name inside, the user confirmed
    it renders correctly on BOTH Element Web and current Element X -- the
    old double-render no longer reproduces, so there is no tradeoff left:
    never emit an empty pill anchor.

    Shared by the repost profile notices (``bridge.reaction_bridge``,
    ``bridge.commands``), inbound quote rendering (``bridge.inbox_dispatch``),
    and the mirrored-repost card (``bridge.inbox_dispatch._build_repost_message``)
    -- every rendering of "X reposted Y's post" looks the same
    regardless of whether X and Y are local, remote, or which side of the
    bridge made the repost.
    """
    handle, display_name, mxid = await resolve_actor_matrix_identity(request, actor_id)
    if mxid:
        pill_href = html.escape(f"https://matrix.to/#/{mxid}", quote=True)
        name = await formatted_name_html(
            request.app.state.synapse, mxid, display_name,
            enabled=request.app.state.config.bridge.use_msc4589_formatted_displayname,
        )
        name_html = f'<a href="{pill_href}">{name}</a>'
    else:
        name_html = f"<strong>{html.escape(display_name)}</strong>"
    return handle, name_html


async def _source_thumbnail_fields(request: Request, video_mxc: str, icon_url: str) -> dict:
    """``thumbnail_url``/``thumbnail_info`` from a thumbnail image the
    source server sent alongside a video, re-hosted on Synapse (once per
    ``icon_url``, so a reused video doesn't re-upload it); empty if it
    couldn't be fetched or isn't an image."""
    cached = cached_source_thumbnail(icon_url)
    if cached is not None:
        return dict(cached)
    result = await fetch_and_upload_media_with_dimensions(
        request.app.state.http_client, request.app.state.synapse, icon_url,
        public_base_url=request.app.state.config.bridge.public_base_url,
    )
    if result is None:
        return {}
    thumbnail_mxc, width, height, content_type = result
    if not content_type.startswith("image/"):
        logger.info("Ignoring a non-image thumbnail (%s) for %s", content_type, video_mxc)
        return {}
    thumbnail_info: dict = {"mimetype": content_type}
    if width and height:
        thumbnail_info["w"] = width
        thumbnail_info["h"] = height
    fields = {"thumbnail_url": thumbnail_mxc, "thumbnail_info": thumbnail_info}
    remember_source_thumbnail(icon_url, fields)
    return dict(fields)


async def merge_attachment_into_content(
    request: Request, message_content: dict, attachment: dict, *,
    mxc_uri: str | None = None, width: int | None = None, height: int | None = None,
    media_type: str | None = None,
) -> tuple[dict, str | None]:
    """Fold ``attachment`` into ``message_content`` -- switching its
    ``msgtype`` to the media type and adding ``url``/``info``/``filename`` --
    so a post's text and its primary attachment travel as a single Matrix
    event, the way a real client posts an image with a caption, instead of
    two separate ones. ``filename`` (not part of the stable spec, but a
    widely-supported convention -- MSC2529) preserves the original filename
    separately from ``body``, which keeps carrying the caption/text exactly
    as it would for a plain text message. Any keys already in
    ``message_content`` (like a thread ``m.relates_to``) are preserved.

    ``mxc_uri``, if given, is reused as-is rather than fetching/re-uploading
    the attachment's source URL again -- same reasoning as
    ``mirror_attachment``'s identical parameter. Since that path never
    (re-)fetches the file, it has no way to work out ``width``/``height``/
    ``media_type`` itself -- pass them in too (read back from the FIRST
    call's own returned ``info.w``/``info.h``/``info.mimetype``, e.g. via
    ``ImportedNote.first_attachment_width``/``_height``/``_media_type``)
    if the caller has them, or they're silently dropped for this copy
    (confirmed live 2026-07-10: a reposted video's confirmation card was
    missing its dimensions entirely -- cut off in Element's timeline --
    because the reuse path here had no way to carry them over before this
    parameter existed). ``media_type`` matters more than it looks: if the
    FIRST upload converted an unsupported format (JPEG XL/AVIF/HEIC; see
    ``bridge.media._convert_unsupported_image``), ``attachment["media_type"]``
    is still the ORIGINAL, no-longer-true AP-declared type -- the caller
    must pass the real, already-converted one back in here instead of
    letting it fall back to that.

    When no ``mxc_uri`` is given, a fresh fetch still recognizes -- and
    reuses without re-uploading -- an attachment URL that turns out to be
    this bridge's OWN media proxy (e.g. reposting a local user's post; see
    ``fetch_and_upload_media_with_dimensions``'s ``public_base_url``).

    Returns ``(content, mxc_uri)`` -- ``message_content`` unchanged and
    ``mxc_uri`` None if the attachment couldn't actually be fetched/
    uploaded; otherwise the merged content and whichever mxc:// URI was
    used (freshly uploaded, or the given one), so a caller can pass it on
    to mirror the same attachment elsewhere without re-uploading it.
    """
    if mxc_uri is None:
        # Any given width/height/media_type are meaningless for a fresh
        # fetch of a DIFFERENT mxc_uri -- ignored in favor of whatever this
        # fetch itself determines (image formats too, not just video -- see
        # fetch_and_upload_media_with_dimensions).
        width = height = media_type = None
        result = await fetch_and_upload_media_with_dimensions(
            request.app.state.http_client, request.app.state.synapse, attachment["url"],
            public_base_url=request.app.state.config.bridge.public_base_url,
        )
        if result is None:
            return message_content, None
        mxc_uri, width, height, media_type = result
    if not mxc_uri:
        return message_content, None
    # Falls back to the AP-declared type only when nothing more specific
    # came back from an actual upload (freshly done above, or passed in by
    # a reuse caller) -- see this function's own docstring for why that
    # matters once a format gets converted before upload.
    effective_media_type = media_type or attachment["media_type"]
    merged = dict(message_content)
    merged["msgtype"] = matrix_msgtype_for_mimetype(effective_media_type)
    merged["url"] = mxc_uri
    info = {"mimetype": effective_media_type}
    if width and height:
        info["w"] = width
        info["h"] = height
    if merged["msgtype"] == "m.video":
        # Poster frame, size and duration (bridge.video_thumbnails): already
        # worked out during a fresh upload above, or fetched back for a
        # reused mxc_uri. The source's own thumbnail, when it sent one
        # (Mastodon's attachment `icon`, PeerTube's video `icon`), wins over
        # a decoded frame.
        info.update(await video_info_fields(request.app.state.synapse, mxc_uri))
        if attachment.get("icon_url"):
            info.update(await _source_thumbnail_fields(request, mxc_uri, attachment["icon_url"]))
    merged["info"] = info
    raw_filename = attachment["name"] or url_filename(attachment["url"]) or "attachment"
    if effective_media_type != attachment["media_type"]:
        # A conversion actually happened -- raw_filename's own extension
        # (if any) names the ORIGINAL, no-longer-true format, so it must be
        # replaced, not just filled in when missing.
        merged["filename"] = retargeted_filename(raw_filename, effective_media_type)
    else:
        merged["filename"] = filename_with_extension(raw_filename, effective_media_type)
    # A caption-less attachment (the common case for a plain image/video
    # post) otherwise leaves `body` blank -- real clients (confirmed
    # against Element's own outbound convention) always fall back to the
    # filename there instead, since a blank body renders as nothing at
    # all in a timeline preview/notification/any client that doesn't
    # specifically know to look at `filename` (MSC2529, not part of the
    # stable spec).
    if not merged.get("body"):
        merged["body"] = merged["filename"]
    return merged, mxc_uri


async def attach_media_to_content(
    request: Request, message_content: dict, attachments: list[dict], *,
    mxc_uri: str | None = None, width: int | None = None, height: int | None = None,
    media_type: str | None = None,
) -> tuple[dict, str | None]:
    """Attach ``attachments`` to ``message_content`` -- embedding only the
    FIRST as real Matrix media (see ``merge_attachment_into_content``) so an
    ActivityPub post always maps to exactly one Matrix event, regardless of
    how many files it has. Any additional attachments are appended under an
    "Other Attachments:" header at the end of the body, each as a link
    labeled with just its filename (not the full URL -- cleaner-looking,
    and consistent between the plain body, which spells it out as a literal
    markdown link, and ``formatted_body``, which -- forced into existence
    here if the post didn't already have rich content, so the links always
    render as real clickable text instead of a client-dependent markdown
    guess -- gets a proper ``<a>`` anchor) rather than downloaded/
    re-uploaded and sent as their own separate events the way they used to
    be: Matrix only supports one piece of embedded media per event anyway,
    so a 2nd+ attachment was never going to be part of the SAME event
    either way, and giving it its own event split one ActivityPub post
    across several Matrix ones -- surprising for anyone trying to react to
    or otherwise refer to "the post" as a single thing.

    ``mxc_uri``, if given, is reused for the first attachment as-is rather
    than fetching/re-uploading it again -- same reasoning as
    ``merge_attachment_into_content``'s identical parameter, including
    ``width``/``height``/``media_type`` needing to be passed in alongside
    it (see that function's own docstring) since the reuse path can't work
    them out itself.

    Returns ``(content, mxc_uri)`` matching ``merge_attachment_into_content``'s
    own shape: the second element is the mxc:// URI the FIRST attachment
    ended up uploaded as (None if there were no attachments, or embedding
    it failed), for a caller needing to reuse that same upload elsewhere
    (e.g. mirroring the same reposted post's first attachment into both the
    original author's room and a repost summary card). If embedding the
    first attachment fails outright, every attachment (including that
    first one) is linked instead, rather than silently dropping it. That
    fallback list is headed "Attachments:", not "Other Attachments:": with
    no first attachment actually embedded, calling the rest "other" would
    misleadingly imply a primary one was shown elsewhere in the post."""
    if not attachments:
        return message_content, None
    merged, used_mxc_uri = await merge_attachment_into_content(
        request, message_content, attachments[0], mxc_uri=mxc_uri, width=width, height=height,
        media_type=media_type,
    )
    extra = attachments[1:] if used_mxc_uri else attachments
    if not extra:
        return merged, used_mxc_uri

    merged = dict(merged)
    extra_names = [a["name"] or url_filename(a["url"]) or "attachment" for a in extra]
    extra_urls = [a["url"] for a in extra]

    # "Other" only when these are genuinely additional attachments beyond a
    # successfully-embedded first one. When the first attachment itself
    # failed to embed (used_mxc_uri falsy, see the extra= line above), this
    # list IS the whole attachment set, not "other" ones alongside a
    # primary that was actually shown (confirmed live 2026-07-25: a
    # single-image post whose only attachment failed to fetch/upload
    # rendered as "Other Attachments:" with nothing else in the post at
    # all, implying a primary attachment that was never there).
    header = "Other Attachments:" if used_mxc_uri else "Attachments:"
    plain_links = "\n".join(f"[{name}]({url})" for name, url in zip(extra_names, extra_urls))
    plain_section = f"{header}\n{plain_links}"
    body = merged.get("body") or ""
    merged["body"] = f"{body}\n\n{plain_section}" if body else plain_section

    html_links = "<br>".join(
        f'<a href="{html.escape(url, quote=True)}">{html.escape(name)}</a>'
        for name, url in zip(extra_names, extra_urls)
    )
    html_section = f"{header}<br>{html_links}"
    formatted_body = merged.get("formatted_body")
    if formatted_body is None:
        # No rich content yet -- escape the existing plain body into HTML so
        # the links can still get real anchors: a bare markdown-style link
        # in plain-text body renders as literal, unclickable "[name](url)"
        # text in any client that only renders formatted_body when present
        # (most of them).
        merged["format"] = "org.matrix.custom.html"
        formatted_body = html.escape(body) if body else ""
    merged["formatted_body"] = f"{formatted_body}<br><br>{html_section}" if formatted_body else html_section
    return merged, used_mxc_uri


async def send_bridge_info(
    request: Request,
    *,
    room_id: str,
    actor_id: str,
    as_user_id: str,
) -> None:
    """Tag a freshly-created room (a Remote User Room mirroring someone
    else's fediverse account, or a local user's own via ``create profile``)
    with bridge-info state events identifying it as bridge-made and naming
    the specific ActivityPub actor it represents, so bridge-aware clients
    can show that provenance instead of it looking like an ordinary room.
    Best-effort -- the room is already fully usable without it.

    Sent under both the current ``m.bridge`` type (MSC2346) and the legacy
    ``uk.half-shot.bridge`` type it was renamed from: Element Web's room
    settings "Bridges" tab still only reads the legacy type as of 2026-07
    (the ``m.bridge`` lookup is present in its source but commented out),
    so relying on ``m.bridge`` alone leaves the tab empty in that client."""
    config = request.app.state.config
    # A domain bot's own room names that bot (bridge.domain_bots).
    bot_mxid = request.app.state.synapse.bot_of_room(room_id) or _bot_mxid(config)
    # The channel is only its ID: a name or avatar here would go stale,
    # and keeping it current costs state events on every profile edit.
    channel: dict = {"id": actor_id}
    protocol: dict = {"id": "activitypub", "displayname": "ActivityPub"}
    if config.appservice.bot_avatar_mxc:
        # The bot's own Matrix avatar doubles as the ActivityPub protocol
        # icon for now -- there's no separate branding asset to point to.
        protocol["avatar_url"] = config.appservice.bot_avatar_mxc
    content = {
        "bridgebot": bot_mxid,
        "creator": bot_mxid,
        "protocol": protocol,
        "channel": channel,
    }
    state_key = f"activitypub://{actor_id}"
    for event_type in ("m.bridge", "uk.half-shot.bridge"):
        try:
            await request.app.state.synapse.send_state_event(
                room_id, event_type, state_key, content, as_user_id=as_user_id
            )
        except SynapseError:
            logger.info("Could not set %s state event in %s", event_type, room_id, exc_info=True)


async def set_ghost_profile_room(request: Request, *, mxid: str, room_id: str) -> None:
    """Point ``mxid`` (a ghost, never a local user -- see
    SOCIAL_PROFILE_ROOM_FIELD's docstring) at ``room_id`` as its MSC4501
    ``social.profile_room`` profile field -- a block, not a bare string,
    ``{"room_id": room_id, "via": [our own server_name]}``: room IDs
    aren't independently routable, so without `via` a viewer whose
    homeserver has never seen this room has no path to actually resolve
    it. Every room this sets `via` for is one this bridge itself created
    on its own homeserver, so that's always the one (and only) server
    worth listing. Best-effort, same as the rest of the bridge's room
    bookkeeping -- silently does nothing useful on a homeserver without
    MSC4133 support enabled, which is NOT the default even on this
    bridge's own target, Synapse (requires
    experimental_features.msc4133_enabled: true in homeserver.yaml,
    confirmed against Synapse's own source 2026-07-08) -- see
    ``bridge.config.BridgeSection.set_msc4501_profile_room``, which lets
    that be turned off entirely rather than eating a guaranteed-failing
    request every time on a deployment that hasn't opted in yet.
    Call this every time a ghost's Remote User Room is registered or
    changes (a first follow, a mention-triggered import, or a
    ``;replace room``), so the field never points at a stale,
    already-superseded room."""
    config = request.app.state.config
    if not config.bridge.set_msc4501_profile_room:
        return
    synapse = request.app.state.synapse
    value = {"room_id": room_id, "via": [config.synapse.server_name]}
    try:
        await synapse.set_profile_field(mxid, SOCIAL_PROFILE_ROOM_FIELD, value)
    except SynapseError:
        logger.info("Could not set %s for %s", SOCIAL_PROFILE_ROOM_FIELD, mxid, exc_info=True)


async def set_ghost_room_banner(
    request: Request, *, room_id: str, ghost_user_id: str, banner_mxc: str
) -> None:
    """Set PROFILE_BANNER_STATE_TYPE on a Remote User Room to mirror the
    remote actor's own AP ``image`` (their profile banner/header) -- same
    room-state-only mechanism as a local user's own ``;banner``, just
    driven by what the remote actor's Actor document says rather than a
    command. Best-effort, same as this room's own m.room.avatar handling
    right next to every call site of this -- a failure here is cosmetic,
    not worth blocking room creation or an Update sync over."""
    synapse = request.app.state.synapse
    try:
        await synapse.send_state_event(
            room_id, PROFILE_BANNER_STATE_TYPE, "", {"url": banner_mxc}, as_user_id=ghost_user_id
        )
    except SynapseError:
        logger.info("Could not set %s in %s", PROFILE_BANNER_STATE_TYPE, room_id, exc_info=True)


async def set_profile_user_id(
    request: Request, *, room_id: str, matrix_user_id: str, as_user_id: str
) -> None:
    """Set SOCIAL_PROFILE_USER_ID_STATE_TYPE on a Profile Room, asserting
    ``matrix_user_id`` as the room's true owner regardless of who actually
    created it (always the bridge's bot, for a bridge-created room -- see
    that constant's own comment). Best-effort, same as the rest of the
    bridge's room bookkeeping. Call this every time a Profile Room is
    created, linked, or replaced. Sends nothing when the room already says so."""
    synapse = request.app.state.synapse
    try:
        current = await synapse.get_room_state(room_id, SOCIAL_PROFILE_USER_ID_STATE_TYPE, as_user_id=as_user_id)
    except SynapseError:
        current = None
    if isinstance(current, dict) and current == {"user_id": matrix_user_id}:
        return
    try:
        await synapse.send_state_event(
            room_id, SOCIAL_PROFILE_USER_ID_STATE_TYPE, "", {"user_id": matrix_user_id}, as_user_id=as_user_id
        )
    except SynapseError:
        logger.info("Could not set %s in %s", SOCIAL_PROFILE_USER_ID_STATE_TYPE, room_id, exc_info=True)


async def protect_profile_user_id_power_level(request: Request, *, room_id: str) -> None:
    """Best-effort read-modify-write of ``room_id``'s CURRENT
    ``m.room.power_levels``, merging in an ``events`` override requiring
    SOCIAL_PROFILE_USER_ID_POWER_LEVEL to set SOCIAL_PROFILE_USER_ID_STATE_TYPE
    -- see that constant's own comment for why this matters (without it,
    any Moderator could silently reassign a profile's ownership). Only
    needed for ``;link profile`` (an already-existing room, whose power
    levels weren't set by ``create_room``'s own ``power_level_content_override``
    in the first place -- see ``_handle_create_profile``/``_replace_profile_room``,
    which bake this in at creation time instead). Sent as the bot; if the
    bot doesn't have high enough power in this room to touch
    ``m.room.power_levels`` at all (routinely true for a room the user
    made themselves, same caveat as this function's caller's own room
    name/avatar attempt), this just silently does nothing, same as that."""
    synapse = request.app.state.synapse
    bot_mxid = _bot_mxid(request.app.state.config)
    try:
        current = await synapse.get_room_state(room_id, "m.room.power_levels", as_user_id=bot_mxid)
    except SynapseError:
        logger.info("Could not read power levels in %s to protect profile_user_id", room_id, exc_info=True)
        return
    events = dict(current.get("events") or {})
    if events.get(SOCIAL_PROFILE_USER_ID_STATE_TYPE) == SOCIAL_PROFILE_USER_ID_POWER_LEVEL:
        return  # already protected -- e.g. a second `;link profile` re-run
    events[SOCIAL_PROFILE_USER_ID_STATE_TYPE] = SOCIAL_PROFILE_USER_ID_POWER_LEVEL
    new_content = {**current, "events": events}
    try:
        await synapse.send_state_event(room_id, "m.room.power_levels", "", new_content, as_user_id=bot_mxid)
    except SynapseError:
        logger.info("Could not protect profile_user_id power level in %s", room_id, exc_info=True)


async def resolve_old_remote_actor_room(request: Request, room_id: str) -> RemoteActorRoom | None:
    """Recognize a Remote User Room even after ``;replace room`` has moved
    on from it -- ``ActorRepository.get_remote_actor_room_by_room_id`` only
    ever reflects the CURRENT room per actor (its upsert overwrites
    ``room_id`` in place). Tries the permanent ``remote_actor_room_history``
    table first (fast, indexed, and independent of any external state-event
    schema), falling back to reading the room's own
    ``m.bridge``/``uk.half-shot.bridge`` state (set once at creation by
    ``send_bridge_info``, never touched again) only for a room old enough
    to predate that table -- no ``ghost_profiles`` row for a local (not
    fediverse) actor_id naturally makes this fall through instead of
    misidentifying a Profile Room, which also carries ``m.bridge`` state.

    A ghost DM/Chat room's own ``m.bridge`` state names the exact same
    remote actor a genuine Remote User Room for them would, so the state-
    scan fallback below is guarded against ``resolve_old_ghost_room_owner``
    first: without it, a Chat room predating (or simply missing) its own
    history row gets misidentified as a Remote User Room too, and ends up
    wrongly receiving that room kind's own join-time notices (confirmed
    live: a Chat room getting a spurious, and doubled, "not following"
    notice never meant for it)."""
    repository = request.app.state.repository
    remote_room = await repository.get_remote_actor_room_by_room_id(room_id)
    if remote_room is not None:
        return remote_room

    if await resolve_old_ghost_room_owner(request, room_id) is not None:
        return None

    actor_id = await repository.get_remote_actor_room_history_actor_id(room_id)
    if actor_id is None:
        actor_id = await _actor_id_from_bridge_state(request, room_id)
    if actor_id is None:
        return None

    ghost_profile = await repository.get_ghost_profile(actor_id)
    if ghost_profile is None or not ghost_profile.mxid:
        return None
    return RemoteActorRoom(
        actor_id=actor_id, room_id=room_id, ghost_user_id=ghost_profile.mxid,
        inbox_url="", display_name=ghost_profile.display_name or "", icon_url=ghost_profile.icon_url,
    )


async def _actor_id_from_bridge_state(request: Request, room_id: str) -> str | None:
    """Read ``room_id``'s own permanent ``m.bridge``/``uk.half-shot.bridge``
    state back out to recover which actor it was created for -- the
    fallback of last resort for a room old enough to predate the relevant
    history table, used by both ``resolve_old_remote_actor_room`` and
    ``resolve_old_ghost_room_owner``."""
    synapse = request.app.state.synapse
    bot_mxid = _bot_mxid(request.app.state.config)
    try:
        state_events = await synapse.get_full_room_state(room_id, as_user_id=bot_mxid)
    except SynapseError:
        return None
    for event in state_events:
        if event.get("type") in ("m.bridge", "uk.half-shot.bridge"):
            channel = (event.get("content") or {}).get("channel") or {}
            if channel.get("id"):
                return channel["id"]
    return None


async def resolve_old_ghost_room_owner(request: Request, room_id: str) -> tuple[str, str] | None:
    """Recover ``(actor_id, matrix_user_id)`` for an old, no-longer-tracked
    ghost DM or Chat room -- ``ghost_dm_rooms``/``ghost_chat_rooms`` only
    ever reflect the CURRENT room per ``(actor_id, matrix_user_id)`` pair
    (their upsert overwrites ``room_id`` in place on replace). Tries the
    permanent ``ghost_dm_room_history``/``ghost_chat_room_history`` tables
    first (fast, indexed, independent of any external state-event schema),
    falling back to reading the room's own state back out of Synapse only
    for a room old enough to predate those tables: ``actor_id`` from the
    room's permanent ``m.bridge`` state, ``matrix_user_id`` from the room's
    own historical membership -- the one non-bot, non-ghost member who was
    ever in it, a DM/Chat room being exactly a (ghost, one local user) pair
    by construction. Doesn't distinguish DM from Chat rooms either way --
    callers only care that a member was ever there at all, not which of
    the two room kinds this was."""
    repository = request.app.state.repository
    resolved = await repository.get_ghost_dm_room_history(room_id)
    if resolved is None:
        resolved = await repository.get_ghost_chat_room_history(room_id)
    if resolved is not None:
        return resolved

    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    ghost_prefix = f"@{config.appservice.user_prefix}"
    synapse = request.app.state.synapse
    try:
        state_events = await synapse.get_full_room_state(room_id, as_user_id=bot_mxid)
    except SynapseError:
        return None

    actor_id: str | None = None
    matrix_user_id: str | None = None
    for event in state_events:
        event_type = event.get("type")
        if event_type in ("m.bridge", "uk.half-shot.bridge") and actor_id is None:
            channel = (event.get("content") or {}).get("channel") or {}
            if channel.get("id"):
                actor_id = channel["id"]
        elif event_type == "m.room.member":
            member = event.get("state_key", "")
            if member and not is_own_bot(member, config) and not member.startswith(ghost_prefix):
                matrix_user_id = member
    if actor_id is None or matrix_user_id is None:
        return None
    return actor_id, matrix_user_id


async def push_profile_update(request: Request, actor_record: ActorRecord) -> None:
    """Send a signed ``Update(Person)`` -- carrying ``actor_record``'s
    CURRENT name/bio/avatar/banner, built exactly the way
    ``GET /actor/{username}`` itself would -- to every one of their
    followers.

    A fresh fetch of the actor document already reflects a just-changed
    name/bio/avatar/banner on its own (all read live from
    ``ActorRepository`` by ``bridge.activitypub.routes.get_actor``); this is
    what makes an ALREADY-cached copy on a follower's server actually
    refresh too, instead of silently going stale until that server next
    decides on its own to re-fetch it -- which, in practice, for plenty of
    implementations, might be "never" for an account they already follow.
    Best-effort, like every other delivery in this bridge: a follower whose
    inbox can't be resolved, or whose server rejects the delivery, just
    keeps showing the old cached copy until some later Update gets through.

    Called by ``bridge.profile_posts`` (Profile Room topic/name/avatar
    changes) and ``bridge.commands`` (the ``banner`` command).

    Never for a third party's identity while their grant is matrix-only:
    it stays as it was, unused."""
    config = request.app.state.config
    base = config.bridge.public_base_url
    repository = request.app.state.repository
    from bridge.shadow_identity import counts_as_third_party, is_matrix_only  # local: keeps the import graph as it was

    if counts_as_third_party(config, actor_record) and await is_matrix_only(
        config, repository, actor_record.matrix_user_id
    ):
        return
    if actor_record.room_id:
        from bridge.ghosts import tidy_bridge_channel  # local: keeps the import graph as it was

        synapse = request.app.state.synapse
        await tidy_bridge_channel(
            synapse, actor_record.room_id, actor_url(base, actor_record.username),
            as_user_id=synapse.bot_of_room(actor_record.room_id) or _bot_mxid(config),
        )

    actor = Actor(
        id=actor_url(base, actor_record.username),
        preferred_username=domains.local_part(actor_record.username),
        name=actor_record.display_name or actor_record.username,
        # Same reasoning as bridge.activitypub.routes._build_actor's
        # identical conversion -- plain actor_record.summary has no <a
        # href> around a URL in someone's bio, so it renders as inert text
        # on the far end instead of a clickable link (confirmed live
        # 2026-07-11).
        summary=plain_text_to_note_html(actor_record.summary) if actor_record.summary else actor_record.summary,
        url=actor_url(base, actor_record.username),
        inbox=inbox_url(base, actor_record.username),
        outbox=outbox_url(base, actor_record.username),
        followers=followers_url(base, actor_record.username),
        following=following_url(base, actor_record.username),
        icon_url=actor_record.icon_url,
        icon_media_type=await resolve_media_type(request, actor_record.icon_url),
        image_url=actor_record.banner_url,
        image_media_type=await resolve_media_type(request, actor_record.banner_url),
        shared_inbox=shared_inbox_url(domains.base_of(actor_record.username, base)),
        public_key=PublicKey(
            id=main_key_id(base, actor_record.username),
            owner=actor_url(base, actor_record.username),
            public_key_pem=actor_record.public_key_pem,
        ),
    )
    published = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    update_activity = Activity(
        id=f"{actor.id}/updates/{uuid.uuid4().hex}",
        type="Update",
        actor=actor.id,
        object=actor.to_dict(),
        published=published,
        to=[AS_PUBLIC],
        cc=[followers_url(base, actor_record.username)],
    )

    followers = await repository.list_followers(actor_record.username)
    for follower_actor_id in followers:
        inbox = await resolve_actor_inbox(request, follower_actor_id)
        if inbox is None:
            logger.warning("No inbox known for %s; skipping profile-update delivery", follower_actor_id)
            continue
        try:
            await deliver_activity(
                request.app.state.http_client,
                inbox_url=inbox,
                activity=update_activity.to_dict(),
                key_id=main_key_id(base, actor_record.username),
                private_key_pem=actor_record.private_key_pem,
            )
        except DeliveryError:
            logger.warning("Failed to deliver profile update to %s", follower_actor_id, exc_info=True)


# Caps how many deliveries (actor-inbox resolves + signed POSTs, each its
# own outbound HTTPS connection) run at once across the WHOLE app, not per
# call -- callers like bridge.commands's ;publish/;edit/etc. already fan
# out concurrently (asyncio.gather) over every one of a popular owner's
# followers, and firing dozens of simultaneous outbound connections at once
# turned out to saturate this host's own network/DNS resolution capacity
# rather than any single remote server actually being down: confirmed live
# 2026-07-25, a burst of httpx.ConnectTimeout across a dozen COMPLETELY
# UNRELATED remote hosts within the same one-second window, including the
# one delivery that actually mattered to the user's own report. A bounded
# semaphore keeps the "don't block the confirmation notice" benefit of
# concurrent delivery while queueing the rest instead of firing them all at
# once.
_DELIVERY_SEMAPHORE = asyncio.Semaphore(8)


async def deliver_to_actor_or_followers(
    request: Request, *, target_actor_id: str, activity: dict, key_id: str, private_key_pem: str
) -> None:
    """Deliver ``activity`` to ``target_actor_id`` -- or, if it turns out to
    be one of our OWN local actors (a reply or reaction whose target is
    another user on this same bridge, not a genuinely remote account), to
    every one of THEIR followers instead.

    A local actor has no fediverse inbox worth delivering to: self-POSTing
    to our own ``/inbox/{username}`` would just loop the activity back into
    our own inbound handler, which (correctly) refuses to do anything with
    it, since its ``actor`` is also one of our own local actors -- see
    ``resolve_and_invite_ghost``'s docstring for why ghosting a local actor
    is always refused. The local target already sees the reply/reaction
    live in Matrix regardless of any of this; what they'd otherwise miss
    entirely is it ever reaching THEIR remote followers, since nothing else
    in this flow would deliver it there. Best-effort per recipient
    throughout, like every other delivery in this bridge -- never raises,
    and callers should record whatever bookkeeping they need unconditionally
    afterward rather than gating it on a single success/failure the way a
    single-recipient delivery would.
    """
    config = request.app.state.config
    repository = request.app.state.repository
    base = config.bridge.public_base_url

    local_username = username_from_actor_url(base, target_actor_id)
    recipients = await repository.list_followers(local_username) if local_username is not None else [target_actor_id]

    async def _deliver_one(recipient_actor_id: str) -> None:
        async with _DELIVERY_SEMAPHORE:
            inbox = await resolve_actor_inbox(request, recipient_actor_id)
            if inbox is None:
                logger.warning("No inbox known for %s; skipping delivery", recipient_actor_id)
                return
            try:
                await deliver_activity(
                    request.app.state.http_client,
                    inbox_url=inbox,
                    activity=activity,
                    key_id=key_id,
                    private_key_pem=private_key_pem,
                )
            except DeliveryError:
                logger.warning("Failed to deliver to %s", recipient_actor_id, exc_info=True)

    # Fanned out (bounded by _DELIVERY_SEMAPHORE) rather than one recipient
    # at a time -- a sequential loop here made this function's own total
    # wall-clock time scale linearly with follower count, easily exceeding
    # Synapse's AS-transaction retry timeout for a popular local actor (38
    # followers, confirmed live 2026-08-10) and causing the SAME
    # transaction to be redelivered and reprocessed mid-flight -- see
    # ActorRepository.claim_reaction's docstring for the duplicate-Announce
    # symptom that produced. Every OTHER multi-recipient caller in this
    # bridge (e.g. bridge.commands's video publish/edit) already gathers
    # concurrently instead of awaiting this function in a loop themselves;
    # this just makes that the default here too, for every caller.
    await asyncio.gather(*(_deliver_one(recipient_actor_id) for recipient_actor_id in recipients))


async def _inviter_for_room(request: Request, room_id: str) -> str:
    """Whichever of our own identities actually has presence in ``room_id``
    and so can invite into it -- the bot for a linked Profile Room (invited
    there by its owner when they linked their profile, a precondition for
    that to have worked at all), or that Remote User Room's own ghost
    (which created it, so has full permissions there) for one of those."""
    repository = request.app.state.repository
    remote_room = await repository.get_remote_actor_room_by_room_id(room_id)
    if remote_room is not None:
        return remote_room.ghost_user_id
    return _bot_mxid(request.app.state.config)


async def resolve_and_invite_ghost(request: Request, actor_id: str, room_id: str) -> tuple[str, dict] | None:
    """Provision a ghost for a remote actor (fetching their profile for
    name/avatar) and invite it into ``room_id``. Returns ``(ghost_mxid,
    actor_doc)``, or None if the actor's domain couldn't even be determined
    or ``actor_id`` turned out to be one of our OWN local actors.

    That local-actor case is a deliberate refusal, not an oversight: a ghost
    exists to give a genuinely remote fediverse account a controllable
    Matrix stand-in, since the bridge has no other way to act as them. A
    local actor already has a real Matrix account and room the bridge
    doesn't (and shouldn't) impersonate -- minting `@fedi_username_ourdomain`
    or similar for one would be a fake, parallel identity for someone who
    already has a real one, and the bridge has no authority to send
    messages "as" them or force-join their real account into anything the
    way it can for a ghost it fully controls. Every caller of this function
    mirrors/announces/reacts-to content on a ghost's behalf, which simply
    isn't a sensible operation for a local actor to begin with -- their own
    content already lives natively in their own Profile Room.

    Deliberately doesn't wait for or force the join itself -- the ghost's own
    join happens via the same AppService-transaction-driven auto-accept path
    used everywhere else a ghost/the bot is invited (see
    ``bridge.membership``), since Synapse notifies us of this invite the same
    way it would any other membership event for one of our namespace's users.
    Callers that need the ghost to be an actual (not just invited) member
    *immediately*, because they're about to send a message as it (or pill it)
    right away, should follow up with their own explicit
    ``synapse.join_room`` instead of relying on that async path.
    """
    config = request.app.state.config
    synapse = request.app.state.synapse
    http_client = request.app.state.http_client
    repository = request.app.state.repository

    if username_from_actor_url(config.bridge.public_base_url, actor_id) is not None:
        logger.info("Refusing to ghost %s -- it looks like one of our own local actors", actor_id)
        return None

    try:
        actor_doc = await fetch_actor(request, actor_id)
    except RemoteActorFetchError:
        actor_doc = {}

    domain = urlsplit(actor_id).hostname or ""
    if not domain:
        logger.info("Could not determine domain for actor %s; skipping ghost", actor_id)
        return None
    remote_username = actor_doc.get("preferredUsername") or actor_id.rstrip("/").rsplit("/", 1)[-1]
    display_name = resolve_actor_display_name(actor_doc, remote_username)
    icon_url = extract_icon_url(actor_doc) if actor_doc else None
    localpart = ghost_localpart(config.appservice.user_prefix, remote_username, domain)
    mxid = ghost_mxid(config.appservice.user_prefix, remote_username, domain, config.synapse.server_name)

    try:
        await sync_ghost_profile(
            synapse,
            http_client,
            repository,
            config,
            server_name=config.synapse.server_name,
            localpart=localpart,
            actor_id=actor_id,
            display_name=display_name,
            icon_url=icon_url,
            handle=f"@{remote_username}@{domain}",
            tag=actor_doc.get("tag") if actor_doc else None,
            formatted_displayname_enabled=config.bridge.use_msc4589_formatted_displayname,
        )
        if not await ensure_ghost_access(synapse, repository, config, room_id=room_id, ghost_mxid=mxid):
            inviter = await _inviter_for_room(request, room_id)
            await synapse.invite_user(room_id, mxid, as_user_id=inviter)
    except (SynapseError, httpx.HTTPError):
        # A homeserver too slow to answer (a timeout) loses the invite, not
        # the activity the ghost is for: the caller carries on, and its own
        # join or send says whether the ghost really can't act here.
        logger.info("Could not invite ghost %s into %s", mxid, room_id, exc_info=True)
    return mxid, actor_doc


def _mention_targets(note: dict) -> list[tuple[str, str, str]]:
    """Extract ``(username, domain, href)`` triples from a Note's ``tag``
    array's ``Mention`` entries -- ``username``/``domain`` parsed from the
    tag's own ``name`` (e.g. ``@alice@instance.social``), ``href`` is the
    actor IRI to actually resolve/ghost. ``username``/``domain`` are what
    end up in the pill lookup key (see
    ``bridge.activitypub.sanitize.mention_pill_key``) -- not ``href``,
    since that routinely does NOT match the ``href`` on the mention's own
    anchor in ``content`` for the very same account (see that function's
    docstring).

    ``name`` routinely omits the ``@domain`` suffix entirely for a mention
    of an account on the SAME server as the poster (observed live from
    poa.st: ``"@JoeBravo77"``, not ``"@JoeBravo77@poa.st"``, right next to
    a cross-server mention in the same post that DID carry one) -- falls
    back to ``href``'s own hostname in that case rather than dropping the
    mention, since that's always a real, resolvable domain regardless of
    what ``name`` chose to spell out."""
    targets = []
    for tag in note.get("tag") or []:
        if not isinstance(tag, dict) or tag.get("type") != "Mention":
            continue
        name, href = tag.get("name"), tag.get("href")
        if not isinstance(name, str) or not isinstance(href, str) or not href:
            continue
        username, _, domain = name.lstrip("@").partition("@")
        if not domain:
            domain = urlsplit(href).hostname or ""
        if username and domain:
            targets.append((username, domain, href))
    return targets


def note_mentions_local_actor(request: Request, note: dict) -> bool:
    """Cheap, no-network, no-DB pre-check: does ``note`` mention anyone
    whose ``href`` merely LOOKS like one of our own actor URLs (i.e.
    ``username_from_actor_url`` parses it)? Doesn't confirm that username
    is an actual currently-linked local actor -- ``resolve_mention_pills``
    does the real (DB-backed) resolution later and is what actually acts on
    it. This exists so a caller that would otherwise drop a post outright
    (e.g. ``_handle_create``, when nobody follows its author) can decide to
    process it anyway just for the mention, without needing to do that
    real resolution (and everything it costs -- ghost/room bootstrapping)
    up front merely to find out whether it's warranted."""
    config = request.app.state.config
    return any(
        username_from_actor_url(config.bridge.public_base_url, href) is not None
        for _username, _domain, href in _mention_targets(note)
    )


def note_is_direct_message(note: dict, *, extra_to: list[str] | None = None, extra_cc: list[str] | None = None) -> bool:
    """Whether ``note`` was addressed as a private/direct message rather
    than a public, unlisted, or followers-only post.

    AS2 defines a direct message purely by exclusion: it isn't addressed to
    the special ``Public`` collection (a public OR unlisted post always is,
    just swapped between ``to``/``cc``), and it isn't addressed to the
    author's own followers collection either (a followers-only post is) --
    what's left once both of those are ruled out is one or more specific
    accounts and only those, which is exactly what a direct message is.

    Detecting the followers collection is a heuristic -- matching a
    "/followers" URL segment, the shape essentially every real
    implementation (Mastodon, Pleroma, Akkoma, ...) uses -- rather than an
    authoritative fetch of the author's actor document, to avoid a network
    round-trip just to classify every single inbound Note. The heuristic is
    deliberately loose in the direction that matters: misclassifying a
    genuine direct message as more widely addressed would be a privacy
    leak, while misclassifying an ordinary post as a direct message just
    means it lands in a private 1:1 room instead of the shared one --
    unwanted, but not unsafe.

    ``extra_to``/``extra_cc`` let a caller also fold in the wrapping
    ``Create`` activity's own addressing (some implementations only set it
    there, not on the Note itself) without this needing to know about
    ``Activity`` at all.
    """
    addressed = [
        *as2_list(note.get("to")), *as2_list(note.get("cc")),
        *(extra_to or []), *(extra_cc or []),
    ]
    if not addressed:
        return False  # no explicit audience at all -- don't guess; same as today's behavior
    if AS_PUBLIC in addressed:
        return False
    return not any(isinstance(a, str) and "/followers" in a for a in addressed)


@dataclass
class MentionPills:
    """Result of ``resolve_mention_pills``. ``pills`` is what
    ``bridge.activitypub.sanitize.strip_to_matrix_message`` needs to
    actually render pills; ``mentioned_locals`` is every local actor found
    among the mentions (a subset -- ghosted remote mentions aren't
    included), for a caller to run ``notify_mentioned_locals`` with once
    the post mentioning them has actually been sent somewhere."""

    pills: dict[str, str] = field(default_factory=dict)
    mentioned_locals: list[ActorRecord] = field(default_factory=list)


async def resolve_mention_pills(
    request: Request, *, room_id: str, note: dict, allow_remote: bool = True
) -> MentionPills:
    """For each ``Mention`` on ``note``, resolve who to pill. Best-effort
    per mention: one that can't be resolved is just omitted, left as
    sanitize.py's plain-text fallback -- never blocks the post itself.

    A mention whose ``href`` is one of OUR OWN local actors (i.e. someone
    here mentioning another bridge user by their fediverse identity,
    ``@user@our-domain``) pills that person's real Matrix ID directly --
    never a ghost. A ghost exists to represent a genuinely remote account
    locally; minting one for a local user would just be a redundant, fake
    stand-in for an identity that already has a real Matrix account, and
    unlike a ghost we don't control, isn't ours to invite/join into
    arbitrary rooms, so this path skips that step entirely too (see
    ``notify_mentioned_locals`` for what happens instead). Only a truly
    remote mention resolves/joins a ghost, same as before.

    ``allow_remote``, if False, skips that ghost resolve/invite/join
    entirely for a genuinely remote mention (a local-actor mention is
    unaffected either way -- pilling one never touches ghosts/room
    membership at all) -- used by ``mirror_direct_message`` for a private
    1:1 DM room, where inviting some OTHER remote account's ghost in
    response to a mention merely appearing in the message text (as opposed
    to being one of the DM's own explicit recipients) would leak that
    room's membership beyond the two people it's actually between.
    """
    targets = _mention_targets(note)
    if not targets:
        return MentionPills()
    config = request.app.state.config
    repository = request.app.state.repository
    synapse = request.app.state.synapse
    result = MentionPills()
    for username, domain, href in targets:
        key = mention_pill_key(hostname=domain, username=username)
        if key is None:
            continue

        local_username = username_from_actor_url(config.bridge.public_base_url, href)
        if local_username is not None:
            local_actor = await repository.get_local_actor(local_username)
            if local_actor is not None:
                result.pills[key] = local_actor.matrix_user_id
                result.mentioned_locals.append(local_actor)
            continue  # never ghost a local actor, resolved or not

        if not allow_remote:
            continue

        resolved = await resolve_and_invite_ghost(request, href, room_id)
        if resolved is None:
            continue
        ghost_mxid_, _actor_doc = resolved
        try:
            await synapse.join_room(room_id, as_user_id=ghost_mxid_)
        except SynapseError:
            logger.info("Could not join mentioned ghost %s into %s", ghost_mxid_, room_id, exc_info=True)
            continue
        result.pills[key] = ghost_mxid_
    return result


async def is_silenced(repository: ActorRepository, local_username: str, remote_actor_id: str) -> bool:
    """Whether ``local_username`` has blocked OR muted ``remote_actor_id``
    (see ``bridge.commands``'s ``block``/``mute`` commands) -- checked
    everywhere an inbound interaction would otherwise (a) send a
    notification about them into the Fediverse Notifications DM, or (b)
    auto-invite the local user into a room because of them (a fresh DM/Chat
    room, or being pulled into someone else's room over a mention) --
    see ``notify_mentioned_locals``/``ensure_ghost_dm_room``/
    ``ensure_ghost_chat_room`` below, and ``bridge.inbox_dispatch``'s own
    ``_announce_new_follower``/``_notify_post_owner``. A block implies
    everything a mute does on top of the stronger things only ``;block``
    itself does (cutting the follow relationship, kicking existing rooms,
    rejecting future Follows) -- this single combined check is what makes
    that "on top of" true without duplicating the mute logic for blocked
    accounts separately."""
    return await repository.is_blocked(local_username, remote_actor_id) or await repository.is_muted(
        local_username, remote_actor_id
    )


async def _recipient_silenced(request: Request, matrix_user_id: str, remote_actor_id: str) -> bool:
    """``is_silenced``, starting from a recipient's Matrix ID rather than
    their already-resolved username -- for ``ensure_ghost_dm_room``/
    ``ensure_ghost_chat_room``, which only ever have the former on hand.
    False if ``matrix_user_id`` isn't even a linked local actor (shouldn't
    normally happen -- both are only ever called for an actual bridge
    user -- but there's nothing to silence against otherwise)."""
    repository = request.app.state.repository
    local_actor = await repository.get_local_actor_by_matrix_id(matrix_user_id)
    if local_actor is None:
        return False
    return await is_silenced(repository, local_actor.username, remote_actor_id)


async def unfollow_remote_actor(request: Request, actor_record: ActorRecord, remote_room: RemoteActorRoom) -> None:
    """Send a signed ``Undo(Follow)`` as ``actor_record``'s own identity and
    drop their following relationship -- never the shared bridge/service
    identity, so this only affects the specific user unfollowing. Shared by
    ``bridge.membership`` (a human leaving/being kicked from a Remote User
    Room) and ``bridge.commands``'s ``block`` command (cutting an existing
    follow relationship as part of blocking someone) -- lives here rather
    than in either of those (see this module's own docstring) since both
    need it and importing one from the other would cycle."""
    repository = request.app.state.repository
    await repository.remove_following(actor_record.username, remote_room.actor_id)

    base = request.app.state.config.bridge.public_base_url
    undo = Activity(
        id=f"{actor_url(base, actor_record.username)}/undos/{uuid.uuid4().hex}",
        type="Undo",
        actor=actor_url(base, actor_record.username),
        object=Activity(
            id=f"{actor_url(base, actor_record.username)}/follows/{uuid.uuid4().hex}",
            type="Follow",
            actor=actor_url(base, actor_record.username),
            object=remote_room.actor_id,
        ),
    )
    try:
        await deliver_activity(
            request.app.state.http_client,
            inbox_url=remote_room.inbox_url,
            activity=undo.to_dict(),
            key_id=main_key_id(base, actor_record.username),
            private_key_pem=actor_record.private_key_pem,
        )
    except DeliveryError:
        logger.warning("Failed to deliver Undo(Follow) to %s", remote_room.actor_id, exc_info=True)


async def _is_current_member(request: Request, *, room_id: str, matrix_user_id: str, as_user_id: str) -> bool:
    try:
        content = await request.app.state.synapse.get_room_state(
            room_id, "m.room.member", matrix_user_id, as_user_id=as_user_id
        )
    except SynapseError:
        return False
    return content.get("membership") == "join"


async def notify_mentioned_locals(
    request: Request, *, mentioned: list[ActorRecord], room_id: str, event_id: str, author_actor_id: str,
    respect_silence: bool = True,
) -> None:
    """For each local actor mentioned in the post that just became
    ``room_id``/``event_id`` (see ``resolve_mention_pills``, which already
    filtered these down to genuinely linked local identities -- an
    unlinked mention target simply can't be resolved to an ActorRecord at
    all, satisfying "only if they've created their profile via the bridge"
    on its own): if they're not ALREADY a member of ``room_id``, invite them
    there (so they can actually see themselves being talked about, not just
    get told about it blind) and notify them via DM pointing at it -- not
    their Profile Room, which other Matrix users may have been invited into;
    see ``bridge.notifications``. Both gated on that same "not already
    there" check -- if they're already in the room they'll see the mention
    live and don't need either. Best-effort throughout; never blocks the
    post itself.

    ``respect_silence`` (default True) additionally skips a mentioned local
    actor entirely if THEY have blocked/muted ``author_actor_id`` (see
    ``is_silenced``) -- an unsolicited mention from someone you've silenced
    shouldn't be what pulls you into a room with them. Only ``;dm``/``;chat``
    (the local user's own deliberate action, not an inbound interaction they
    didn't choose) pass ``False`` here.

    ``author_actor_id`` names who actually wrote the mentioning post, so
    the notice can say who mentioned them rather than just that a mention
    happened -- looked up against the ghost profile synced for that actor
    (always present by this point, since mirroring the post itself already
    required one) to show their ``@user@instance.org`` handle; falls back
    to the bare actor IRI on the (should-be-impossible) chance no profile
    is on file for them."""
    if not mentioned:
        return
    repository = request.app.state.repository
    as_user_id = await _inviter_for_room(request, room_id)
    link = matrix_to_link(room_id, event_id)
    author_profile = await repository.get_ghost_profile(author_actor_id)
    author_handle = (author_profile.handle if author_profile else None) or author_actor_id
    # A real pill (see notification_actor_html, same convention every other
    # notification in this bridge uses -- e.g. bridge.inbox_dispatch's own
    # "X liked/reposted your post") rather than the bare "@user@instance"
    # text this used to be stuck with -- falls back to plain escaped text
    # only if we somehow have no synced ghost profile/mxid for them at all,
    # which shouldn't normally happen (mirroring the mentioning post itself
    # already required one).
    author_html = (
        await notification_actor_html(
            request, mxid=author_profile.mxid, handle=author_handle, display_name=author_profile.display_name
        )
        if author_profile is not None and author_profile.mxid
        else html.escape(author_handle)
    )

    for actor_record in mentioned:
        if respect_silence and await is_silenced(repository, actor_record.username, author_actor_id):
            continue

        if await _is_current_member(
            request, room_id=room_id, matrix_user_id=actor_record.matrix_user_id, as_user_id=as_user_id
        ):
            continue

        try:
            await invite_into_bridge_room(request.app, room_id, actor_record.matrix_user_id, as_user_id)
        except SynapseError as exc:
            logger.info("Could not invite mentioned user %s to %s: %s", actor_record.matrix_user_id, room_id, exc)

        await notify_user(
            request,
            matrix_user_id=actor_record.matrix_user_id,
            content={
                "msgtype": "m.text",
                "body": f"\U0001F514 You were mentioned in {author_handle}'s post: {link}",
                "format": "org.matrix.custom.html",
                "formatted_body": (
                    f"\U0001F514 You were mentioned in {author_html}'s post: "
                    f'<a href="{html.escape(link)}">{html.escape(link)}</a>'
                ),
            },
            kind="notify_mentions",
        )


async def provision_ghost(request: Request, actor_id: str) -> tuple[str, dict, str, str | None] | None:
    """Fetch and sync a ghost for ``actor_id`` -- returns ``(mxid,
    actor_doc, display_name, avatar_mxc)``, or None if ``actor_id``'s
    domain couldn't be determined, or it turned out to be one of our OWN
    local actors (see ``resolve_and_invite_ghost``'s docstring for why
    that's a deliberate refusal). Doesn't invite the ghost anywhere --
    callers that need it in a specific room do that themselves (see
    ``resolve_and_invite_ghost`` for the "invite into an existing room"
    case, ``ensure_ghost_dm_room``/``ensure_ghost_chat_room`` below for
    the "get-or-create a private 1:1 room" case)."""
    config = request.app.state.config
    synapse = request.app.state.synapse
    http_client = request.app.state.http_client
    repository = request.app.state.repository

    if username_from_actor_url(config.bridge.public_base_url, actor_id) is not None:
        logger.info("Refusing to ghost %s -- it looks like one of our own local actors", actor_id)
        return None

    try:
        actor_doc = await fetch_actor(request, actor_id)
    except RemoteActorFetchError:
        actor_doc = {}

    domain = urlsplit(actor_id).hostname or ""
    if not domain:
        logger.info("Could not determine domain for actor %s; skipping ghost", actor_id)
        return None
    username = actor_doc.get("preferredUsername") or actor_id.rstrip("/").rsplit("/", 1)[-1]
    display_name = resolve_actor_display_name(actor_doc, username)
    icon_url = extract_icon_url(actor_doc) if actor_doc else None
    localpart = ghost_localpart(config.appservice.user_prefix, username, domain)
    mxid = ghost_mxid(config.appservice.user_prefix, username, domain, config.synapse.server_name)
    avatar_mxc = await fetch_and_upload_media(http_client, synapse, icon_url) if icon_url else None

    await sync_ghost_profile(
        synapse, http_client, repository, config,
        server_name=config.synapse.server_name, localpart=localpart, actor_id=actor_id,
        display_name=display_name, icon_url=icon_url, handle=f"@{username}@{domain}",
        tag=actor_doc.get("tag") if actor_doc else None,
        formatted_displayname_enabled=config.bridge.use_msc4589_formatted_displayname,
    )
    return mxid, actor_doc, display_name, avatar_mxc


def encrypted_room_notice(bot_mxid: str) -> str:
    return (
        "This room is end-to-end encrypted, and I can't read encrypted messages -- "
        f"tagging me won't work here. Please message me ({bot_mxid}) in a new, unencrypted room "
        "instead (in Element: turn off the encryption toggle before sending the invite -- once a "
        "room is encrypted it can't be switched back)."
    )


async def room_is_encrypted(request: Request, room_id: str, bot_mxid: str) -> bool:
    """Whether ``room_id`` has an ``m.room.encryption`` state event, checked
    as ``bot_mxid``. A failed check counts as unencrypted. Unlike
    ``warn_if_encrypted`` this sends nothing into the room."""
    try:
        await request.app.state.synapse.get_room_state(room_id, "m.room.encryption", as_user_id=bot_mxid)
    except SynapseError as exc:
        if exc.errcode != "M_NOT_FOUND":
            logger.debug("Could not check encryption state for %s: %s", room_id, exc)
        return False  # no m.room.encryption state event -> room is unencrypted
    return True


async def warn_if_encrypted(request: Request, room_id: str, bot_mxid: str) -> bool:
    """Returns whether ``room_id`` turned out to be encrypted (and, if so,
    warns into it) -- so a caller can skip ALSO sending something else that
    would just be another plaintext event into the same encrypted room.
    Shared by ``bridge.membership``'s own invite-acceptance check (a local
    user created their own encrypted room and invited the bot into it) and
    ``ensure_ghost_dm_room``/``ensure_ghost_chat_room`` below (a room THIS
    bridge itself just created via ``create_room`` can still come out
    encrypted -- Synapse's ``encryption_enabled_by_default_for_room_type``
    forces it server-side, with no Client-Server API parameter to override
    per-request; confirmed 2026-09-13 against Synapse's own source, see
    issue #7)."""
    synapse = request.app.state.synapse
    if not await room_is_encrypted(request, room_id, bot_mxid):
        return False

    # The state event exists, so the room is encrypted. Room *state* (unlike
    # message content) is never encrypted, so we could see this even though
    # we can't read any messages sent in the room -- but our own reply here
    # is a plaintext event going into a room marked encrypted, which most
    # clients (correctly) treat with suspicion; it may show with a warning
    # or not render at all depending on the client. Best effort.
    try:
        await synapse.send_message_event(
            room_id, {"msgtype": "m.notice", "body": encrypted_room_notice(bot_mxid)}, as_user_id=bot_mxid
        )
    except SynapseError:
        logger.debug("Could not send encrypted-room notice to %s", room_id, exc_info=True)
    return True


class RoomForcedEncryptedError(Exception):
    """Raised by ``ensure_ghost_dm_room``/``ensure_ghost_chat_room`` when a
    room they just created came out encrypted (see ``warn_if_encrypted``'s
    docstring) -- distinct from returning ``None`` (an ordinary creation
    failure) so a caller with an actual room to talk back into (``;dm``/
    ``;chat``'s own invoking room) can give a specific, actionable notice
    instead of a generic "could not create" one. ``room_id`` is the
    encrypted room itself, for a caller that wants to reference it anyway
    (best-effort -- it may not even be legible to whoever's in it)."""

    def __init__(self, room_id: str) -> None:
        super().__init__(f"{room_id} came out encrypted")
        self.room_id = room_id


async def ensure_ghost_dm_room(
    request: Request, *, actor_id: str, matrix_user_id: str, local_username: str, display_name: str,
    avatar_mxc: str | None, mxid: str, respect_silence: bool = True,
) -> str | None:
    """Get-or-create the 1:1 Note-based DM room (``ActorRepository.get_ghost_dm_room``)
    between the ghost for ``actor_id`` and ``matrix_user_id``, re-inviting
    them if they've since left an existing one -- see
    ``mirror_direct_message``'s docstring for the full naming/lifecycle
    reasoning, shared here with ``bridge.commands``' ``dm`` command (the
    other way this room gets created/reused, alongside an inbound direct
    message actually arriving). Returns None only if room creation itself
    failed, OR (``respect_silence``, default True) ``matrix_user_id`` has
    blocked/muted ``actor_id`` and no room exists yet -- never auto-create
    one just so a silenced account can start pulling them into it.
    ``bridge.commands``'s ``;dm`` command passes ``respect_silence=False``:
    that's the local user's own deliberate choice to reach out, not an
    inbound interaction they didn't choose, so it's never silenced.

    ``local_username`` is WHICH of ``matrix_user_id``'s own (possibly
    several) identities this DM belongs to -- stamped once, on first
    creation, and never changed afterward even if that identity's owner
    later switches their Active identity elsewhere (see
    ``bridge.identity_resolution``'s module docstring). Ignored on an
    already-existing room (the column is set once, at row creation)."""
    repository = request.app.state.repository
    synapse = request.app.state.synapse
    config = request.app.state.config
    bot_mxid = _bot_mxid(config)

    # The bot of the user's own domain when it has one (bridge.domain_bots);
    # the ghost still makes the room.
    room_bot = bot_for_user(config, matrix_user_id)
    dm_room_id = await repository.get_ghost_dm_room(actor_id, matrix_user_id)
    if dm_room_id is None:
        if respect_silence and await _recipient_silenced(request, matrix_user_id, actor_id):
            return None
        try:
            dm_room_id = await synapse.create_room(
                as_user_id=mxid,
                name=f"{display_name} (DM)",
                invite=[matrix_user_id, room_bot],
                is_direct=True,
                avatar_mxc=avatar_mxc,
                preset="trusted_private_chat",
                # Knockable (not just invite-only) so the intended local
                # user can let themselves back in with just the room ID --
                # e.g. after a `;replace room` they can still see the old
                # room ID via the new room's predecessor pointer -- without
                # needing to run `;dm` again. See maybe_handle_knock's
                # _resolve_ghost_room_inviter for the acceptance side.
                join_rule=KNOCK_JOIN_RULE,
                # bot_mxid kept at the same level as the ghost creator,
                # regardless of room version -- see SynapseClient.create_room's
                # own additional_creators docstring for how it handles pre-v12
                # vs v12+ differently under the hood.
                additional_creators=[room_bot],
                room_type=SOCIAL_PROFILE_ROOM_TYPE,
            )
        except SynapseError:
            logger.warning("Could not create DM room for %s with %s", actor_id, matrix_user_id, exc_info=True)
            return None
        if room_bot != bot_mxid:
            synapse.note_bot_room(dm_room_id, room_bot)
        if await warn_if_encrypted(request, dm_room_id, bot_mxid):
            # Never registered as "the" DM room for this pair -- it's
            # unusable, and leaving it registered would make every future
            # ;dm/inbound message for this pair silently point right back
            # at the same broken room forever instead of trying again.
            logger.warning(
                "DM room %s for %s with %s came out encrypted despite create_room -- "
                "this homeserver forces encryption on new private rooms (see issue #7)",
                dm_room_id, actor_id, matrix_user_id,
            )
            raise RoomForcedEncryptedError(dm_room_id)
        await repository.register_ghost_dm_room(actor_id, matrix_user_id, dm_room_id, local_username=local_username)
        await send_bridge_info(
            request, room_id=dm_room_id, actor_id=actor_id,
            as_user_id=mxid,
        )
    else:
        # The room already existed -- but the recipient may have left it
        # since (e.g. after an earlier DM conversation wrapped up, or --
        # see ``;block`` -- was kicked from it). Without this, a later
        # message mirrored into the same room they're no longer in would
        # arrive with nothing to tell them it happened at all: no invite to
        # notice, no membership in the room to see it live in. Re-invite
        # them if they're not currently a member and haven't silenced
        # ``actor_id`` (a no-op either way if they're still there or already
        # have a pending invite) -- this is also what stops a blocked
        # account from just getting re-invited back into a room ``;block``
        # already kicked them from.
        if not await _is_current_member(
            request, room_id=dm_room_id, matrix_user_id=matrix_user_id, as_user_id=mxid
        ):
            if respect_silence and await _recipient_silenced(request, matrix_user_id, actor_id):
                return dm_room_id
            try:
                await synapse.invite_user(dm_room_id, matrix_user_id, as_user_id=mxid)
            except SynapseError:
                logger.info("Could not re-invite %s into %s", matrix_user_id, dm_room_id, exc_info=True)
    return dm_room_id


async def mirror_direct_message(
    request: Request, *, note: dict, author_actor_id: str, recipient_matrix_user_id: str,
    recipient_username: str, reply_header: tuple[str, str] | None = None,
) -> FederatedEvent | None:
    """Mirror an inbound Note addressed as a private/direct message (see
    ``note_is_direct_message``) into a dedicated 1:1 Matrix DM room between
    the author's ghost and ``recipient_matrix_user_id`` -- never into that
    author's shared Remote User Room, and never into the recipient's own
    Profile Room even if the DM happens to be structured as an AP reply to
    something they posted there (a common way to start a DM on Mastodon:
    hitting "reply" and narrowing the audience down to just the person
    being replied to). Either would put a private conversation in a room
    other Matrix users may have been invited into.

    Named "{display name} (DM)" (distinct from that same author's Remote
    User Room, just "{display name}"), with the author's AP avatar and the
    same ``m.bridge``/``uk.half-shot.bridge`` state (see
    ``send_bridge_info``) as every other bridge-made room. The bot is
    invited and made admin alongside the ghost (which -- as the room's
    creator -- is admin by default). One DM room per (author, recipient)
    pair, created lazily and reused after
    (``ActorRepository.get_ghost_dm_room``), same lifecycle as
    ``bridge.notifications``'s bot DM rooms.

    Threads as a Matrix thread reply if this Note's ``inReplyTo`` names
    something we already track THAT LIVES IN THIS SAME DM ROOM (an earlier
    turn of the same DM conversation); anything else -- including a reply
    to a public post, which is how a DM conversation often starts -- is
    sent as a fresh top-level message in the DM room instead, since the
    "parent" it's structurally replying to doesn't actually belong to this
    private conversation. In that case, ``reply_header`` -- a caller's own
    pre-rendered ``_render_reply_header`` result for ``note.inReplyTo``, if
    it has one -- is prepended instead, same reasoning as ``import_note``'s
    identical parameter: without it, a DM started by replying to a public
    post (the common way to start one on Mastodon) would land with zero
    indication of what it was structurally replying to. Never applied once
    this DOES thread within the DM room itself -- the real thread relation
    already shows that.

    Returns the recorded ``FederatedEvent``, or None if the author's domain
    couldn't be determined or actually sending into Matrix failed.

    ``recipient_username`` is the specific local identity (of possibly
    several ``recipient_matrix_user_id`` owns) this Note was actually
    addressed to -- resolved by the caller (``_resolve_dm_recipient``) from
    the inbound Note's own addressing, not guessed here. See
    ``ensure_ghost_dm_room``'s ``local_username`` parameter.
    """
    repository = request.app.state.repository
    synapse = request.app.state.synapse

    ap_object_id = note.get("id")
    existing = await repository.get_federated_event_by_ap_object(ap_object_id) if ap_object_id else None
    if existing is not None:
        return existing  # already mirrored -- e.g. a redelivered transaction

    provisioned = await provision_ghost(request, author_actor_id)
    if provisioned is None:
        logger.info("Could not provision a ghost for %s; dropping direct message", author_actor_id)
        return None
    mxid, actor_doc, display_name, avatar_mxc = provisioned

    try:
        dm_room_id = await ensure_ghost_dm_room(
            request, actor_id=author_actor_id, matrix_user_id=recipient_matrix_user_id,
            local_username=recipient_username, display_name=display_name, avatar_mxc=avatar_mxc, mxid=mxid,
        )
    except RoomForcedEncryptedError:
        # warn_if_encrypted already left an explanation in the room itself
        # (best-effort -- may not even be legible there); there's no
        # interactive command context here to notice into instead, this
        # was triggered by an inbound message arriving.
        return None
    if dm_room_id is None:
        return None

    in_reply_to_ap = note.get("inReplyTo")
    parent = await repository.get_federated_event_by_ap_object(in_reply_to_ap) if in_reply_to_ap else None
    thread_root_event_id: str | None = None
    relates_to: dict | None = None
    if parent is not None and parent.room_id == dm_room_id:
        thread_root_event_id = parent.thread_root_event_id or parent.event_id
        relates_to = {
            "rel_type": "m.thread",
            "event_id": thread_root_event_id,
            "is_falling_back": True,
            "m.in_reply_to": {"event_id": parent.event_id},
        }

    # allow_remote=False: never invite some OTHER remote account's ghost
    # into this private 1:1 room just because the DM's text happens to
    # mention them too -- see resolve_mention_pills's docstring. A mention
    # of the recipient themselves (the actual bug this fixes) still pills
    # correctly either way, since that branch never touches ghosts at all.
    mentions = await resolve_mention_pills(request, room_id=dm_room_id, note=note, allow_remote=False)
    plain, safe_html = strip_to_matrix_message(
        note.get("content") or "", mention_pills=mentions.pills, media_type=note.get("mediaType"),
    )
    if safe_html:
        safe_html = await inline_custom_emoji(
            request.app.state.http_client, synapse, repository, safe_html, note.get("tag") or [], subject_id=ap_object_id
        )
    message_content: dict = {"msgtype": "m.text", "body": plain}
    if safe_html and safe_html != plain:
        message_content["format"] = "org.matrix.custom.html"
        message_content["formatted_body"] = safe_html
    if mentions.mentioned_locals:
        message_content["m.mentions"] = {"user_ids": [a.matrix_user_id for a in mentions.mentioned_locals]}
    if relates_to is not None:
        message_content["m.relates_to"] = relates_to
    elif reply_header is not None:
        header_plain, header_html = reply_header
        message_content["body"] = f"{header_plain}\n\n{message_content['body']}".strip()
        message_content["format"] = "org.matrix.custom.html"
        existing_html = message_content.get("formatted_body") or (html.escape(plain) if plain else "")
        message_content["formatted_body"] = header_html + existing_html
    src = source_post_url(note)
    if src:
        message_content["external_url"] = src
    handle_content = await event_external_handle_content(request, author_actor_id)
    if handle_content:
        message_content[EXTERNAL_HANDLE_FIELD] = handle_content

    # Only the first attachment (if any) is embedded as real Matrix media --
    # see attach_media_to_content's docstring for why the rest are appended
    # as plain links instead of split into their own separate events: an
    # ActivityPub post always maps to exactly one Matrix event now.
    attachments = extract_attachments(note)
    message_content, _ = await attach_media_to_content(request, message_content, attachments)

    config = request.app.state.config
    max_clock_skew = config.federation.max_clock_skew
    max_backdate_days = config.federation.max_backdate_days
    try:
        event_id = await synapse.send_message_event(
            dm_room_id, message_content, as_user_id=mxid,
            ts=resolve_event_ts(note, max_clock_skew=max_clock_skew, max_backdate_days=max_backdate_days),
        )
    except SynapseError:
        logger.warning("Failed to mirror direct message from %s", author_actor_id, exc_info=True)
        return None

    new_event: FederatedEvent | None = None
    if ap_object_id:
        new_event = FederatedEvent(
            event_id=event_id, room_id=dm_room_id, ap_object_id=ap_object_id, author_actor_id=author_actor_id,
            thread_root_event_id=thread_root_event_id,
        )
        await repository.record_federated_event(new_event)

    return new_event


async def ensure_ghost_chat_room(
    request: Request, *, actor_id: str, matrix_user_id: str, local_username: str, display_name: str,
    avatar_mxc: str | None, mxid: str, respect_silence: bool = True,
) -> str | None:
    """The ``ChatMessage`` counterpart of ``ensure_ghost_dm_room`` --
    identical get-or-create-and-re-invite (and ``respect_silence``-gated)
    logic, against the SEPARATE ``ActorRepository.get_ghost_chat_room``
    table instead (see that method's docstring for why a DM room and a Chat
    room are never the same room), named "{display name} (Chat)" instead of
    "(DM)" so the two are distinguishable in a room list if someone has both
    with the same person. Returns None only if room creation itself failed,
    or (see ``ensure_ghost_dm_room``'s identical case) it was skipped
    because the recipient has silenced ``actor_id`` and no room exists yet.
    ``local_username`` -- see ``ensure_ghost_dm_room``'s identical parameter."""
    repository = request.app.state.repository
    synapse = request.app.state.synapse
    config = request.app.state.config
    bot_mxid = _bot_mxid(config)

    room_bot = bot_for_user(config, matrix_user_id)  # as in the DM room
    chat_room_id = await repository.get_ghost_chat_room(actor_id, matrix_user_id)
    if chat_room_id is None:
        if respect_silence and await _recipient_silenced(request, matrix_user_id, actor_id):
            return None
        try:
            chat_room_id = await synapse.create_room(
                as_user_id=mxid,
                name=f"{display_name} (Chat)",
                invite=[matrix_user_id, room_bot],
                is_direct=True,
                avatar_mxc=avatar_mxc,
                preset="trusted_private_chat",
                # Knockable -- see ensure_ghost_dm_room's identical reasoning.
                join_rule=KNOCK_JOIN_RULE,
                # bot_mxid kept at the same level as the ghost creator -- see
                # the identical reasoning in ensure_ghost_dm_room above.
                additional_creators=[room_bot],
            )
        except SynapseError:
            logger.warning("Could not create chat room for %s with %s", actor_id, matrix_user_id, exc_info=True)
            return None
        if room_bot != bot_mxid:
            synapse.note_bot_room(chat_room_id, room_bot)
        if await warn_if_encrypted(request, chat_room_id, bot_mxid):
            # See ensure_ghost_dm_room's identical reasoning: never
            # registered, so a retry isn't stuck pointing at a dead room.
            logger.warning(
                "Chat room %s for %s with %s came out encrypted despite create_room -- "
                "this homeserver forces encryption on new private rooms (see issue #7)",
                chat_room_id, actor_id, matrix_user_id,
            )
            raise RoomForcedEncryptedError(chat_room_id)
        await repository.register_ghost_chat_room(
            actor_id, matrix_user_id, chat_room_id, local_username=local_username
        )
        await send_bridge_info(
            request, room_id=chat_room_id, actor_id=actor_id,
            as_user_id=mxid,
        )
    else:
        # Same reasoning as ensure_ghost_dm_room: re-invite if they've left,
        # unless they've silenced actor_id -- also what stops a blocked
        # account from getting re-invited back into a room ;block already
        # kicked them from.
        if not await _is_current_member(
            request, room_id=chat_room_id, matrix_user_id=matrix_user_id, as_user_id=mxid
        ):
            if respect_silence and await _recipient_silenced(request, matrix_user_id, actor_id):
                return chat_room_id
            try:
                await synapse.invite_user(chat_room_id, matrix_user_id, as_user_id=mxid)
            except SynapseError:
                logger.info("Could not re-invite %s into %s", matrix_user_id, chat_room_id, exc_info=True)
    return chat_room_id


async def mirror_chat_message(
    request: Request, *, chat_message: dict, author_actor_id: str, recipient_matrix_user_id: str,
    recipient_username: str,
) -> FederatedEvent | None:
    """Mirror an inbound ``ChatMessage`` (see ``Actor.accepts_chat_messages``
    and ``bridge.chat_bridge``) into a dedicated 1:1 Matrix room between the
    author's ghost and ``recipient_matrix_user_id`` -- the ``ChatMessage``
    counterpart of ``mirror_direct_message``, but deliberately simpler:
    Pleroma's own Chats are a flat, linear conversation with exactly one
    other party for the room's whole lifetime, not something with a reply
    tree to thread against the way a Note-based DM (routinely started as a
    reply to some public post) is -- so every message here is just sent
    fresh, no ``inReplyTo``/thread-relation handling at all.

    Returns the recorded ``FederatedEvent``, or None if the author's ghost
    couldn't be provisioned, the room couldn't be created, or actually
    sending into Matrix failed.

    ``recipient_username`` -- see ``mirror_direct_message``'s identical
    parameter.
    """
    repository = request.app.state.repository
    synapse = request.app.state.synapse

    ap_object_id = chat_message.get("id")
    existing = await repository.get_federated_event_by_ap_object(ap_object_id) if ap_object_id else None
    if existing is not None:
        return existing  # already mirrored -- e.g. a redelivered transaction

    provisioned = await provision_ghost(request, author_actor_id)
    if provisioned is None:
        logger.info("Could not provision a ghost for %s; dropping chat message", author_actor_id)
        return None
    mxid, _actor_doc, display_name, avatar_mxc = provisioned

    try:
        chat_room_id = await ensure_ghost_chat_room(
            request, actor_id=author_actor_id, matrix_user_id=recipient_matrix_user_id,
            local_username=recipient_username, display_name=display_name, avatar_mxc=avatar_mxc, mxid=mxid,
        )
    except RoomForcedEncryptedError:
        # See mirror_direct_message's identical reasoning: no interactive
        # command context to notice into here, warn_if_encrypted already
        # left a best-effort explanation in the room itself.
        return None
    if chat_room_id is None:
        return None

    plain, safe_html = strip_to_matrix_message(chat_message.get("content") or "", media_type=chat_message.get("mediaType"))
    message_content: dict = {"msgtype": "m.text", "body": plain}
    if safe_html and safe_html != plain:
        message_content["format"] = "org.matrix.custom.html"
        message_content["formatted_body"] = safe_html

    attachments = extract_attachments(chat_message)
    message_content, _ = await attach_media_to_content(request, message_content, attachments)

    config = request.app.state.config
    max_clock_skew = config.federation.max_clock_skew
    max_backdate_days = config.federation.max_backdate_days
    try:
        event_id = await synapse.send_message_event(
            chat_room_id, message_content, as_user_id=mxid,
            ts=resolve_event_ts(chat_message, max_clock_skew=max_clock_skew, max_backdate_days=max_backdate_days),
        )
    except SynapseError:
        logger.warning("Failed to mirror chat message from %s", author_actor_id, exc_info=True)
        return None

    new_event: FederatedEvent | None = None
    if ap_object_id:
        new_event = FederatedEvent(
            event_id=event_id, room_id=chat_room_id, ap_object_id=ap_object_id, author_actor_id=author_actor_id,
        )
        await repository.record_federated_event(new_event)

    return new_event


@dataclass
class ImportedNote:
    """Result of ``import_note``. ``first_attachment_mxc`` is the ``mxc://``
    URI the note's first (only embedded -- see ``attach_media_to_content``)
    attachment ended up uploaded as, if it had one (``first_attachment_width``/
    ``_height``/``_media_type`` alongside it, if they could be determined --
    needed so a caller reusing ``first_attachment_mxc`` can pass them
    straight through to ``attach_media_to_content`` too, since THAT reuse
    path has no way to work them out itself; see its own docstring), and
    ``author_avatar_mxc`` is the author's ghost/room avatar (if a new
    Remote User Room had to be created for them) -- all exposed so a
    caller that separately builds its own message referencing the same
    attachment/avatar (e.g. ``_handle_announce``'s repost summary card)
    can reuse them instead of re-uploading the same files to the
    homeserver. ``first_attachment_media_type`` matters beyond just being
    "the mimetype": once an unsupported format (JPEG XL/AVIF/HEIC) gets
    converted before upload, it's the only place that still knows the
    REAL, now-uploaded type -- the original AP attachment's own declared
    one is stale by then."""

    federated_event: FederatedEvent | None
    first_attachment_mxc: str | None = None
    first_attachment_width: int | None = None
    first_attachment_height: int | None = None
    first_attachment_media_type: str | None = None
    author_avatar_mxc: str | None = None


# Per-key locks so two concurrent handlers for the SAME activity (observed
# live 2026-07-08: a followed account's own post arriving as its own
# top-level Create at the same time someone else's quote-post of it
# triggers _maybe_import_quoted_note to import that exact same post as
# the quote target) don't both pass a "not tracked yet" check before
# either has recorded it, each upload their own copy of any attachment, and
# both send a duplicate Matrix event. Self-cleaning (refcounted, popped once
# nothing's waiting on a given id) rather than left to grow forever -- entries
# only live as long as a handler for that specific key is actually in
# flight. Only closes the race within this one process; record_federated_event
# still has a real partial-unique DB index as a backstop (see import_note's
# own handling of a lost race there) for the case this doesn't cover, e.g. a
# future multi-process deployment sharing one Postgres database. Generic
# over any string key (not just an imported post's own AP object id) --
# reused by bridge.inbox_dispatch._handle_announce, keyed by the Announce
# activity's own id, to close the identical race for a redelivered repost
# (confirmed live 2026-07-10: two near-simultaneous deliveries of the same
# Announce both passed its own top-level "already handled?" dedup check
# before either had recorded it, each re-uploading the reposted attachment
# under its own fresh mxc:// and sending its own duplicate repost card).
_activity_locks: dict[str, asyncio.Lock] = {}
_activity_lock_waiters: dict[str, int] = {}


@asynccontextmanager
async def activity_lock(key: str):
    _activity_lock_waiters[key] = _activity_lock_waiters.get(key, 0) + 1
    lock = _activity_locks.setdefault(key, asyncio.Lock())
    try:
        async with lock:
            yield
    finally:
        _activity_lock_waiters[key] -= 1
        if _activity_lock_waiters[key] <= 0:
            _activity_lock_waiters.pop(key, None)
            _activity_locks.pop(key, None)


_QUOTE_FIELDS = ("quoteUri", "quoteUrl", "_misskey_quote")


def extract_quote_uri(note: dict) -> str | None:
    """The URI of the post ``note`` quotes/reposts, if any -- checked under
    every field name a real implementation might send it as (see
    ``bridge.activitypub.models.Note.quote_uri``'s docstring for why
    there's more than one). Lives here (not ``bridge.inbox_dispatch``,
    where it's actually used from) because ``import_note`` below also
    needs it, for a quote-post that only ever reaches this module's own
    import path (an ancestor-chain root, a mention-only carve-out, ...)
    rather than ``inbox_dispatch._handle_create``'s own top-level case --
    see this module's own docstring on why anything more than one of
    ``commands``/``inbox_dispatch`` needs has to live here."""
    for field_name in _QUOTE_FIELDS:
        value = note.get(field_name)
        if isinstance(value, str) and value:
            return value
    return None


def strip_quote_tail(body: str, quote_uri: str) -> str:
    """Drop a trailing line that's just the quoted post's own link -- e.g.
    Akkoma appends a plain-text "RT: <link>" fallback to a quote-post's OWN
    content for receivers that don't understand ``quoteUri``, which reads
    as redundant clutter once a proper quote line/preview is rendered from
    ``quote_uri`` anyway. A no-op if the body doesn't actually end with it
    (some implementations don't add a fallback at all)."""
    lines = body.rstrip().split("\n")
    if lines and lines[-1].strip().endswith(quote_uri):
        lines.pop()
    return "\n".join(lines).rstrip()


def strip_quote_tail_html(safe_html: str, quote_uri: str) -> str:
    """HTML counterpart of ``strip_quote_tail`` -- the same fallback is
    typically wrapped in markup here (``<br>``s, a ``<span>``, ...) rather
    than plain newlines, so a trailing-line check can't find it. Strips a
    trailing anchor whose ``href`` is exactly ``quote_uri``, plus any
    immediately-surrounding whitespace/``<br>``/``<span>`` wrapper -- a
    no-op if the markup doesn't actually end in one (this is inherently a
    best-effort heuristic against one observed real-world shape, not a full
    HTML parse, so a differently-structured fallback just won't match). The
    fallback is usually the tail of the note's own single wrapping ``<p>``
    (Akkoma appends it inside the same paragraph as the caption), so the
    match is allowed to land right before a trailing ``</p>`` rather than
    only at the very end of the string -- otherwise that closing tag alone
    stops the anchor from ever being recognized as "trailing" and the whole
    strip silently no-ops."""
    escaped_uri = re.escape(html.escape(quote_uri, quote=True))
    pattern = re.compile(
        rf"(?:<span>)?\s*(?:<br\s*/?>\s*)*(?:RT|QT|RE)?:?\s*"
        rf'<a[^>]*?href="{escaped_uri}"[^>]*>.*?</a>\s*(?:</span>)?\s*(?=(?:</p>)?\s*$)',
        re.IGNORECASE | re.DOTALL,
    )
    return pattern.sub("", safe_html).rstrip()


def merge_quote_preview_attachment(
    content: dict, *, preview_image: dict[str, object] | None, preview_video: dict[str, object] | None,
) -> dict:
    """If ``content`` (a quote-post's own mirrored Matrix event -- caption
    text/HTML, ``m.mentions``, ``external_url``, and whatever
    ``attach_media_to_content`` did with the quoting post's OWN
    attachments, if it had any) is still a plain ``m.text``, upgrades it to
    a real ``m.image``/``m.video`` attachment for the QUOTED post's preview
    media instead -- same reasoning as ``bridge.inbox_dispatch.
    build_preview_media_content`` (Element X doesn't render an inline
    ``<img>`` in a caption at all), just merged into an already-built
    content dict rather than one built fresh, since this one has other
    fields on it worth keeping.

    A quoting post that already has its own attachment is left exactly as
    ``attach_media_to_content`` built it: one Matrix event can only ever
    carry one real attachment, and the quoter's own is what they actually
    posted, so it always wins over the thing they merely quoted -- the
    quoted post's preview stays text-only in that case, same as it's
    always been."""
    preview_media = preview_video or preview_image
    if content.get("msgtype") != "m.text" or preview_media is None:
        return content
    return {
        **content,
        "msgtype": "m.video" if preview_video is not None else "m.image",
        "filename": preview_media["filename"],
        "url": preview_media["mxc"],
        "info": {
            "mimetype": preview_media["mimetype"],
            "w": preview_media["width"],
            "h": preview_media["height"],
        },
    }


async def import_note(
    request: Request, *, note: dict, author_actor_id: str, author_doc: dict, inviter: str | None = None,
    reply_header: tuple[str, str] | None = None,
    quote_uri: str | None = None, quote_tail: tuple[str, str] | None = None,
    quote_social_relates_to: dict | None = None,
    quote_preview_image: dict[str, object] | None = None, quote_preview_video: dict[str, object] | None = None,
) -> ImportedNote:
    """Mirror ``note`` (an already-fetched, already-type-checked Note, with
    its author already resolved/fetched too) into a Remote User Room for
    ``author_actor_id`` -- creating that room (and a ghost for the author)
    first if it doesn't exist yet. Reuses, rather than re-imports, whatever
    already mirrors this exact post by any path (a follow, an earlier
    import, an earlier repost, ...). ``inviter``, if given, is best-effort
    invited into the room either way. ``ImportedNote.federated_event`` is
    None if the post has no usable ``id``, or actually sending it into
    Matrix failed outright.

    Shared by ``bridge.commands``'s ``import`` command and
    ``bridge.inbox_dispatch``'s ``Announce``/quote-post handling
    (automatically importing whatever a followed account reposts/reposts, or
    whatever an inbound quote-post's own target turns out to be). Doesn't
    WALK ``note``'s own ancestor chain the way ``import``/``_handle_create``
    do for their own top-level case -- a caller that cares should check for
    a trackable parent first and only fall back to this for the plain-top-
    level-post case, same as ``import`` itself does.

    ``reply_header``, if given -- a caller's own pre-rendered
    ``_render_reply_header`` result -- is prepended to the mirrored post's
    body/formatted_body exactly like ``_handle_create``'s own unthreaded-
    reply fallback does: for a ``note`` that IS itself a reply but is being
    imported here as a flat top-level post anyway (e.g. a reply mentioning
    a local user, or a reply that's itself someone else's quote target),
    this is the only way such a post ever gets ANY indication it's a reply
    at all, since this function itself never walks ``note.inReplyTo``.

    ``quote_uri``/``quote_tail``/``quote_social_relates_to``/
    ``quote_preview_image``/``quote_preview_video``, if given, are a
    caller's own pre-computed ``bridge.inbox_dispatch._quoted_post_render``
    result (plus the quote URI itself, for stripping a redundant "RT:
    <link>"-shaped fallback tail some implementations append to their own
    content) -- this function never extracts or resolves a quote target
    itself, same reasoning as ``reply_header`` above: ``note`` being
    imported here instead of through ``_handle_create``'s own top-level
    case (an ancestor-chain root, a mention-only carve-out, a quote's own
    quote target, ...) must never mean its own ``quoteUri`` silently goes
    unrendered. Confirmed live 2026-11-06: a quote-post whose target wasn't
    already tracked got imported as an ancestor-chain root with none of
    this wired in at all, mirroring as nothing but its bare mention tag --
    every visible trace of it being a repost/quote of something else was
    lost.

    Serializes concurrent calls for the SAME ``note`` (see ``activity_lock``)
    -- two different inbound deliveries can legitimately both want to
    import the exact same post at the same time (e.g. it arrives as its
    own top-level ``Create`` right as someone else's quote-post of it is
    ALSO independently resolving it as their quote target), and without
    this, both would pass the "not tracked yet" check before either
    finishes, each upload their own copy of any attachment, and both send
    a duplicate Matrix event for the same post -- confirmed live 2026-07-08."""
    ap_object_id = note.get("id")
    if not ap_object_id:
        # Nothing to key a lock (or future dedup lookups) on regardless.
        return await _import_note_locked(
            request, note=note, author_actor_id=author_actor_id, author_doc=author_doc, inviter=inviter,
            reply_header=reply_header, quote_uri=quote_uri, quote_tail=quote_tail,
            quote_social_relates_to=quote_social_relates_to,
            quote_preview_image=quote_preview_image, quote_preview_video=quote_preview_video,
        )
    async with activity_lock(ap_object_id):
        return await _import_note_locked(
            request, note=note, author_actor_id=author_actor_id, author_doc=author_doc, inviter=inviter,
            reply_header=reply_header, quote_uri=quote_uri, quote_tail=quote_tail,
            quote_social_relates_to=quote_social_relates_to,
            quote_preview_image=quote_preview_image, quote_preview_video=quote_preview_video,
        )


def _select_video_media_link(url_field: Any) -> dict[str, Any] | None:
    """Pick the actual playable video/audio ``Link`` entry out of a
    ``Video`` object's own ``url`` array -- which also typically carries a
    ``text/html`` Link to the video's watch page, not a playable file.
    Mirrors this bridge's own outbound ``Video.url`` construction (a
    video/audio Link plus a text/html one, see
    ``bridge.activitypub.models.Video.to_dict``), just parsing it back for
    an inbound object instead of building it."""
    if isinstance(url_field, dict):
        url_field = [url_field]
    if not isinstance(url_field, list):
        return None
    for entry in url_field:
        if not isinstance(entry, dict):
            continue
        media_type = entry.get("mediaType") or ""
        if (media_type.startswith("video/") or media_type.startswith("audio/")) and isinstance(
            entry.get("href"), str
        ):
            return entry
    return None


def _select_video_icon(icon_field: Any) -> dict[str, Any] | None:
    """Same normalization ``extract_attachments`` already does for a Note's
    own ``attachment`` field, for a ``Video``'s ``icon`` (a single Image
    object or a list of them -- PeerTube itself sends several resolutions
    as a list, see the real ``frankhassle@poast.tv`` channel actor
    confirmed live 2026-07-25 -- the first usable one is good enough for a
    post's thumbnail)."""
    if isinstance(icon_field, dict):
        return icon_field if isinstance(icon_field.get("url"), str) else None
    if isinstance(icon_field, list):
        for entry in icon_field:
            if isinstance(entry, dict) and isinstance(entry.get("url"), str):
                return entry
    return None


async def import_video(
    request: Request, *, video: dict, author_actor_id: str, remote_room: RemoteActorRoom,
) -> FederatedEvent | None:
    """Mirror an inbound PeerTube ``Video`` object into ``remote_room`` as a
    post -- the ``Video``-object counterpart to ``import_note``, for a
    followed PeerTube channel's or account's own uploads (see
    ``project_peertube_channel_following_scoping``). Unlike ``import_note``,
    ``remote_room`` must already be resolved by the caller: both of
    ``bridge.inbox_dispatch``'s ``Create``/``Announce`` handlers already
    need it for their own relevance gating before ever reaching here, so
    there's no reason to re-derive it a second time.

    Whether the video itself gets downloaded and re-hosted as real Matrix
    media, or just linked back to its original instance as a text/
    thumbnail card, is controlled by ``bridge.follow_video_media_mode``
    (falling back to the card if the video's own declared ``size`` is
    over ``bridge.follow_video_max_embed_mb`` even in "embed" mode) -- see
    that setting's own docstring in ``bridge/config.py``. Either way this
    reuses ``attach_media_to_content``, the exact same download-and-
    reupload path an ordinary post's own image/video attachment already
    goes through -- just choosing which file (the video itself, or its
    thumbnail) becomes the embedded attachment.

    Dedups the same way ``import_note`` does: a no-op returning the
    existing ``FederatedEvent`` if this exact video is already tracked."""
    repository = request.app.state.repository
    config = request.app.state.config
    synapse = request.app.state.synapse

    ap_object_id = video.get("id")
    if isinstance(ap_object_id, str):
        existing = await repository.get_federated_event_by_ap_object(ap_object_id)
        if existing is not None:
            return existing

    name = video.get("name") or "Untitled video"
    plain_description, safe_description_html = strip_to_matrix_message(
        video.get("content") or "", media_type=video.get("mediaType"),
    )
    src = source_post_url(video)

    media_link = _select_video_media_link(video.get("url"))
    icon = _select_video_icon(video.get("icon"))

    plain_body = f"\U0001F3AC {name}" + (f"\n\n{plain_description}" if plain_description else "")
    formatted_body = f"<p><strong>\U0001F3AC {html.escape(name)}</strong></p>"
    if safe_description_html:
        formatted_body += safe_description_html
    message_content: dict = {"msgtype": "m.text", "body": plain_body}
    if safe_description_html:
        message_content["format"] = "org.matrix.custom.html"
        message_content["formatted_body"] = formatted_body

    used_video_embed = False
    if config.bridge.follow_video_media_mode == "embed" and media_link is not None:
        size = media_link.get("size")
        max_bytes = config.bridge.follow_video_max_embed_mb * 1024 * 1024
        if isinstance(size, (int, float)) and size <= max_bytes:
            attachment = {
                "url": media_link["href"], "media_type": media_link.get("mediaType") or "video/mp4", "name": name,
            }
            if icon is not None:
                attachment["icon_url"] = icon["url"]
            message_content, embed_mxc = await attach_media_to_content(request, message_content, [attachment])
            used_video_embed = embed_mxc is not None

    if not used_video_embed and icon is not None:
        icon_attachment = {"url": icon["url"], "media_type": icon.get("mediaType") or "image/jpeg", "name": name}
        message_content, _ = await attach_media_to_content(request, message_content, [icon_attachment])

    if src:
        message_content["external_url"] = src
        if not used_video_embed:
            # The embedded thumbnail (or, with no icon at all, plain text)
            # isn't itself playable -- unlike the embed-mode case, where
            # external_url alone is the same discreet "view original"
            # affordance an ordinary mirrored post already gets, this is
            # the PRIMARY way to actually watch, so it needs to be a real
            # visible link, not just client-dependent external_url UI.
            domain = urlsplit(src).hostname or src
            message_content["body"] += f"\n\nWatch on {domain}: {src}"
            if "formatted_body" not in message_content:
                message_content["format"] = "org.matrix.custom.html"
                message_content["formatted_body"] = formatted_body
            message_content["formatted_body"] += (
                f'<p><a href="{html.escape(src, quote=True)}">Watch on {html.escape(domain)}</a></p>'
            )

    max_clock_skew = config.federation.max_clock_skew
    max_backdate_days = config.federation.max_backdate_days
    try:
        event_id = await synapse.send_message_event(
            remote_room.room_id, message_content, as_user_id=remote_room.ghost_user_id,
            event_type=mirrored_post_event_type(config),
            ts=resolve_event_ts(video, max_clock_skew=max_clock_skew, max_backdate_days=max_backdate_days),
        )
    except SynapseError:
        logger.warning("Failed to import video from %s", author_actor_id, exc_info=True)
        return None

    if not isinstance(ap_object_id, str):
        return None
    new_event = FederatedEvent(
        event_id=event_id, room_id=remote_room.room_id, ap_object_id=ap_object_id, author_actor_id=author_actor_id,
    )
    try:
        await repository.record_federated_event(new_event)
    except Exception:
        # Lost a race some caller-side lock didn't catch -- same
        # best-effort reasoning as _import_note_locked's identical guard.
        logger.warning("Failed to record federated event for video %s", ap_object_id, exc_info=True)
    else:
        refresh_counts(request, ap_object_id, doc=video, interaction=False)
    return new_event


async def ensure_remote_actor_room(
    request: Request, *, author_actor_id: str, author_doc: dict, inviter: str | None
) -> tuple[RemoteActorRoom | None, str | None]:
    """Resolve (or provision, if this is the first-ever import from
    ``author_actor_id``) their Remote User Room -- ghost user, room, bridge
    info/widget, MSC4501 profile-room state, banner. Returns
    ``(None, None)`` only when ``author_actor_id`` turns out to be one of
    this bridge's own local actors (never ghosted -- see the refusal
    branch's own reasoning) or its domain can't be determined. Best-effort
    invites ``inviter`` either way (folded into a brand-new room's own
    creation, or via ``synapse.invite_user`` for an existing one).

    The second tuple element is the ghost's own freshly-uploaded avatar
    mxc://, but ONLY when this call is the one that actually created the
    room (``None`` if it already existed) -- callers that render an
    author's avatar (e.g. a repost card) need this because
    ``RemoteActorRoom.icon_url`` alone is a remote https:// URL, not yet
    uploaded to this homeserver's own media repo.

    Shared by ``_import_note_locked`` and ``_import_question_locked`` --
    identical provisioning regardless of whether the post being imported
    turns out to be a Note or a Question."""
    repository = request.app.state.repository
    config = request.app.state.config
    synapse = request.app.state.synapse
    bot_mxid = _bot_mxid(config)

    if username_from_actor_url(config.bridge.public_base_url, author_actor_id) is not None:
        # A local actor's own post always gets a FederatedEvent recorded the
        # moment it's actually posted (see bridge.profile_posts), so the
        # caller's own dedup check should already have caught this --
        # reaching here means we somehow have no record of a post that
        # claims to be ours. Ghosting a local actor is never right
        # regardless (see resolve_and_invite_ghost's docstring for why);
        # refuse rather than minting a fake identity for someone who
        # already has a real one.
        logger.info("Refusing to import %s as a Remote User Room -- it looks like a local actor", author_actor_id)
        return None, None

    username = author_doc.get("preferredUsername") or author_actor_id.rstrip("/").rsplit("/", 1)[-1]
    domain = urlsplit(author_actor_id).hostname or ""
    if not domain:
        logger.info("Could not determine a domain for %s; dropping import", author_actor_id)
        return None, None
    localpart = ghost_localpart(config.appservice.user_prefix, username, domain)
    mxid = ghost_mxid(config.appservice.user_prefix, username, domain, config.synapse.server_name)

    remote_room = await repository.get_remote_actor_room(author_actor_id)
    author_avatar_mxc: str | None = None
    if remote_room is None:
        display_name = resolve_actor_display_name(author_doc, username)
        icon_url = extract_icon_url(author_doc)
        avatar_mxc = await fetch_and_upload_media(request.app.state.http_client, synapse, icon_url) if icon_url else None
        author_avatar_mxc = avatar_mxc
        banner_url = extract_banner_url(author_doc)
        banner_mxc = await fetch_and_upload_media(request.app.state.http_client, synapse, banner_url) if banner_url else None

        await ensure_ghost_user(
            synapse,
            repository,
            config,
            server_name=config.synapse.server_name,
            localpart=localpart,
            display_name=display_name,
            avatar_mxc=avatar_mxc,
        )
        await resolve_and_persist_emoji(
            request.app.state.http_client, synapse, repository, display_name, author_doc.get("tag") or [], author_actor_id
        )
        await repository.record_ghost_profile(
            GhostProfile(
                actor_id=author_actor_id, display_name=display_name, icon_url=icon_url,
                mxid=mxid, handle=f"@{username}@{domain}",
            )
        )
        # A person a domain bot invites (bridge.inviting) is invited once the room exists.
        invite_now, invite_later = await creation_invites(request.app, mxid, [inviter] if inviter else [])
        new_room_id = await synapse.create_room(
            as_user_id=mxid,
            name=display_name or f"{username}@{domain}",
            topic=html_to_plain_text(author_doc.get("summary")) or f"Fediverse posts from {username}@{domain}",
            # See _handle_follow's identical reasoning: the bot is invited
            # into every Remote User Room, not just its own ghost -- and
            # made admin there too (not just the ghost that created it), so
            # it can always assist with re-inviting people later.
            invite=[*invite_now, bot_mxid],
            avatar_mxc=avatar_mxc,
            room_type=SOCIAL_PROFILE_ROOM_TYPE,
            **await room_creation_join_kwargs(
                synapse, repository, config, base_join_rule=config.bridge.ghost_room_join_rule
            ),
            # bot_mxid kept at the same level as the ghost creator -- see
            # ensure_ghost_dm_room's identical reasoning. events'
            # SOCIAL_PROFILE_USER_ID_STATE_TYPE override matches every
            # other Remote User Room creation path's identical reasoning.
            additional_creators=[bot_mxid],
            power_level_content_override=creation_power_override(config.bridge.ghost_room_invite_level, {
                "events": {SOCIAL_PROFILE_USER_ID_STATE_TYPE: SOCIAL_PROFILE_USER_ID_POWER_LEVEL},
            }),
        )
        remote_room = RemoteActorRoom(
            actor_id=author_actor_id,
            room_id=new_room_id,
            ghost_user_id=mxid,
            inbox_url=author_doc.get("inbox") or "",
            display_name=display_name,
            icon_url=icon_url,
            banner_url=banner_url,
        )
        await repository.register_remote_actor_room(remote_room)
        await send_bridge_info(
            request, room_id=new_room_id, actor_id=author_actor_id,
            as_user_id=mxid,
        )
        await sync_remote_room_history_visibility(request, room_id=new_room_id)
        await set_ghost_profile_room(request, mxid=mxid, room_id=new_room_id)
        await set_ghost_external_handle(
            request, mxid=mxid, handle=f"@{username}@{domain}", profile_url=extract_actor_url(author_doc)
        )
        await set_profile_user_id(request, room_id=new_room_id, matrix_user_id=mxid, as_user_id=mxid)
        if banner_mxc:
            await set_ghost_room_banner(request, room_id=new_room_id, ghost_user_id=mxid, banner_mxc=banner_mxc)
        await invite_after_creation(request.app, new_room_id, invite_later, mxid)
    elif inviter:
        try:
            await invite_into_bridge_room(request.app, remote_room.room_id, inviter, remote_room.ghost_user_id)
        except SynapseError as exc:
            if exc.errcode != "M_FORBIDDEN":
                logger.warning("Could not invite %s to %s: %s", inviter, remote_room.room_id, exc)

    return remote_room, author_avatar_mxc


async def _import_note_locked(
    request: Request, *, note: dict, author_actor_id: str, author_doc: dict, inviter: str | None = None,
    reply_header: tuple[str, str] | None = None,
    quote_uri: str | None = None, quote_tail: tuple[str, str] | None = None,
    quote_social_relates_to: dict | None = None,
    quote_preview_image: dict[str, object] | None = None, quote_preview_video: dict[str, object] | None = None,
) -> ImportedNote:
    """``import_note``'s actual body, run while holding that post's own
    ``activity_lock`` -- see ``import_note``'s own docstring for why."""
    repository = request.app.state.repository
    config = request.app.state.config
    synapse = request.app.state.synapse
    bot_mxid = _bot_mxid(config)

    ap_object_id = note.get("id")
    existing = await repository.get_federated_event_by_ap_object(ap_object_id) if ap_object_id else None
    if existing is not None:
        if inviter:
            try:
                await invite_into_bridge_room(request.app, existing.room_id, inviter, bot_mxid)
            except SynapseError as exc:
                if exc.errcode != "M_FORBIDDEN":
                    logger.warning("Could not invite %s to %s: %s", inviter, existing.room_id, exc)
        # Confirmed live 2026-09-02: this used to return with
        # first_attachment_mxc left at its default None, so a caller
        # reusing it (e.g. _handle_announce's repost summary card) had no
        # way to tell this post already has a real uploaded attachment and
        # fell through to fetching+re-uploading the SAME file fresh from
        # its own (often differently-signed/re-hosted) copy of the
        # attachment URL -- a genuine duplicate upload under a new mxc://
        # for byte-identical content, confirmed via SHA-256. Reading the
        # ALREADY-mirrored event's own content back is a single cheap GET,
        # only paid on this already-imported path (which is already
        # skipping the far more expensive fetch+upload), and lets EVERY
        # caller of import_note -- not just the repost path -- reuse it.
        first_attachment_mxc: str | None = None
        first_attachment_width: int | None = None
        first_attachment_height: int | None = None
        first_attachment_media_type: str | None = None
        try:
            existing_event = await synapse.get_event(existing.room_id, existing.event_id, as_user_id=bot_mxid)
        except SynapseError:
            logger.info(
                "Could not fetch existing event %s in %s to reuse its attachment",
                existing.event_id, existing.room_id, exc_info=True,
            )
        else:
            existing_content = existing_event.get("content") or {}
            url = existing_content.get("url")
            if isinstance(url, str) and url.startswith("mxc://"):
                first_attachment_mxc = url
                info = existing_content.get("info") or {}
                first_attachment_width = info.get("w")
                first_attachment_height = info.get("h")
                first_attachment_media_type = info.get("mimetype")
        return ImportedNote(
            federated_event=existing, first_attachment_mxc=first_attachment_mxc,
            first_attachment_width=first_attachment_width, first_attachment_height=first_attachment_height,
            first_attachment_media_type=first_attachment_media_type,
        )

    remote_room, author_avatar_mxc = await ensure_remote_actor_room(
        request, author_actor_id=author_actor_id, author_doc=author_doc, inviter=inviter
    )
    if remote_room is None:
        return ImportedNote(federated_event=None)

    mentions = await resolve_mention_pills(request, room_id=remote_room.room_id, note=note)
    plain, safe_html = strip_to_matrix_message(
        note.get("content") or "", mention_pills=mentions.pills, media_type=note.get("mediaType"),
    )
    if safe_html:
        safe_html = await inline_custom_emoji(
            request.app.state.http_client, synapse, repository, safe_html, note.get("tag") or [], subject_id=ap_object_id
        )
    if quote_uri:
        # Drop a quote-post's own "RT: <link>"-shaped plaintext fallback
        # (some implementations append one for receivers that don't
        # understand quoteUri/quoteUrl) before it ends up duplicated
        # alongside the quote_tail this function's caller already rendered
        # from the SAME quote_uri -- see import_note's own docstring for
        # why this function, not _handle_create, is the one handling it
        # here.
        plain = strip_quote_tail(plain, quote_uri)
        if safe_html:
            safe_html = strip_quote_tail_html(safe_html, quote_uri)
    message_content: dict = {"msgtype": "m.text", "body": plain}
    if safe_html and safe_html != plain:
        message_content["format"] = "org.matrix.custom.html"
        message_content["formatted_body"] = safe_html
    if quote_tail is not None:
        quote_plain_tail, quote_html_tail = quote_tail
        if quote_plain_tail:
            message_content["body"] += f"\n\n{quote_plain_tail}"
        if quote_html_tail:
            message_content["format"] = "org.matrix.custom.html"
            message_content["formatted_body"] = (
                message_content.get("formatted_body") or html.escape(plain)
            ) + quote_html_tail
    if (
        request.app.state.config.bridge.set_msc4501_relates_to
        and quote_social_relates_to is not None
    ):
        message_content[SOCIAL_RELATES_TO_FIELD] = quote_social_relates_to
        # Same reasoning as _handle_create's identical assignment; a
        # wordless quote with media of its own gets an empty one below
        # (mark_wordless_attachment).
        if plain:
            message_content[SOCIAL_BODY_FIELD] = plain
            if "formatted_body" in message_content:
                message_content[SOCIAL_FORMATTED_BODY_FIELD] = safe_html or html.escape(plain)
    if mentions.mentioned_locals:
        # A pill alone (the <a href="matrix.to/..."> above) only makes the
        # mention a clickable link -- an intentional mention (MSC3952) is
        # what actually highlights/notifies the tagged user's client.
        message_content["m.mentions"] = {"user_ids": [a.matrix_user_id for a in mentions.mentioned_locals]}
    if reply_header is not None:
        header_plain, header_html = reply_header
        message_content["body"] = f"{header_plain}\n\n{message_content['body']}".strip()
        message_content["format"] = "org.matrix.custom.html"
        existing_html = message_content.get("formatted_body") or (html.escape(plain) if plain else "")
        message_content["formatted_body"] = header_html + existing_html
    src = source_post_url(note)
    if src:
        message_content["external_url"] = src
    handle_content = await event_external_handle_content(request, author_actor_id)
    if handle_content:
        message_content[EXTERNAL_HANDLE_FIELD] = handle_content

    # Only the first attachment (if any) is embedded as real Matrix media --
    # see attach_media_to_content's docstring for why the rest are appended
    # as plain links instead of split into their own separate events: an
    # ActivityPub post always maps to exactly one Matrix event now.
    attachments = extract_attachments(note)
    message_content, first_attachment_mxc = await attach_media_to_content(request, message_content, attachments)
    if quote_preview_image is not None or quote_preview_video is not None:
        # The quoted post's own preview media, promoted to this event's
        # real attachment slot IF the quoter didn't already use it for
        # their own (see merge_quote_preview_attachment's docstring) --
        # must run after attach_media_to_content above, which is what
        # actually decides whether the quoter's own attachment took that
        # slot already.
        message_content = merge_quote_preview_attachment(
            message_content, preview_image=quote_preview_image, preview_video=quote_preview_video,
        )
        merged_url = message_content.get("url")
        if isinstance(merged_url, str) and merged_url.startswith("mxc://"):
            first_attachment_mxc = merged_url
    first_attachment_info = message_content.get("info") or {}
    first_attachment_width = first_attachment_info.get("w")
    first_attachment_height = first_attachment_info.get("h")
    first_attachment_media_type = first_attachment_info.get("mimetype")

    config = request.app.state.config
    max_clock_skew = config.federation.max_clock_skew
    max_backdate_days = config.federation.max_backdate_days
    import_event_type = mirrored_post_event_type(config)
    mark_wordless_attachment(message_content, has_own_attachment=bool(attachments))
    strip_social_body_for_post_event_type(message_content, import_event_type)
    try:
        event_id = await synapse.send_message_event(
            remote_room.room_id, message_content, as_user_id=remote_room.ghost_user_id,
            event_type=import_event_type,
            ts=resolve_event_ts(note, max_clock_skew=max_clock_skew, max_backdate_days=max_backdate_days),
        )
    except SynapseError:
        logger.warning("Failed to import post from %s", author_actor_id, exc_info=True)
        return ImportedNote(
            federated_event=None, first_attachment_mxc=first_attachment_mxc,
            first_attachment_width=first_attachment_width, first_attachment_height=first_attachment_height,
            first_attachment_media_type=first_attachment_media_type, author_avatar_mxc=author_avatar_mxc,
        )

    new_event: FederatedEvent | None = None
    if ap_object_id:
        new_event = FederatedEvent(
            event_id=event_id, room_id=remote_room.room_id, ap_object_id=ap_object_id, author_actor_id=author_actor_id,
        )
        try:
            await repository.record_federated_event(new_event)
        except Exception:
            # Lost a race activity_lock (see import_note's own docstring)
            # didn't catch -- e.g. a future multi-process deployment
            # sharing one Postgres database, where the real partial-unique
            # index on ap_object_id is the actual backstop. event_id above
            # has already been sent as a genuine duplicate of whatever won
            # that race; redact it and hand back the winner's own record
            # instead of leaving two live copies of the same post around.
            existing = await repository.get_federated_event_by_ap_object(ap_object_id)
            if existing is None:
                # Not actually a duplicate -- some other failure recording
                # this (a transient DB hiccup, say). The Matrix event
                # itself is real and otherwise fine; leave it unrecorded
                # rather than redact a message that isn't a duplicate of
                # anything.
                logger.warning("Failed to record federated event for %s", ap_object_id, exc_info=True)
            else:
                try:
                    await synapse.redact_event(
                        remote_room.room_id, event_id, reason="Duplicate import",
                        as_user_id=remote_room.ghost_user_id,
                    )
                except SynapseError:
                    logger.warning(
                        "Lost an import race for %s but could not redact the duplicate %s",
                        ap_object_id, event_id, exc_info=True,
                    )
                new_event = existing

    if new_event is not None and new_event.event_id == event_id:
        refresh_counts(request, ap_object_id, doc=note, interaction=False)

    await notify_mentioned_locals(
        request,
        mentioned=mentions.mentioned_locals,
        room_id=remote_room.room_id,
        event_id=event_id,
        author_actor_id=author_actor_id,
    )

    return ImportedNote(
        federated_event=new_event, first_attachment_mxc=first_attachment_mxc,
        first_attachment_width=first_attachment_width, first_attachment_height=first_attachment_height,
        first_attachment_media_type=first_attachment_media_type, author_avatar_mxc=author_avatar_mxc,
    )


async def import_question(
    request: Request, *, question: dict, author_actor_id: str, author_doc: dict, inviter: str | None = None
) -> ImportedNote:
    """Mirror ``question`` (an already-fetched, already-type-checked
    ActivityStreams ``Question`` -- a poll) into a Remote User Room for
    ``author_actor_id``, as a REAL Matrix ``org.matrix.msc3381.poll.start``
    event (not a text message) so Matrix clients render an actual
    interactive poll widget, ghost-authored exactly like an ordinary
    mirrored post. Otherwise follows ``import_note``'s exact shape -- see
    its own docstring for the dedup/locking/room-provisioning reasoning,
    all of which is identical here (including sharing its ``activity_lock``
    keyspace -- a poll and a Note never collide on ``id``)."""
    ap_object_id = question.get("id")
    if not ap_object_id:
        return await _import_question_locked(
            request, question=question, author_actor_id=author_actor_id, author_doc=author_doc, inviter=inviter
        )
    async with activity_lock(ap_object_id):
        return await _import_question_locked(
            request, question=question, author_actor_id=author_actor_id, author_doc=author_doc, inviter=inviter
        )


async def _import_question_locked(
    request: Request, *, question: dict, author_actor_id: str, author_doc: dict, inviter: str | None = None
) -> ImportedNote:
    """``import_question``'s actual body, run while holding that poll's own
    ``activity_lock`` -- see ``import_note``'s docstring for why that's
    needed."""
    repository = request.app.state.repository
    config = request.app.state.config
    synapse = request.app.state.synapse
    bot_mxid = _bot_mxid(config)

    ap_object_id = question.get("id")
    existing = await repository.get_federated_event_by_ap_object(ap_object_id) if ap_object_id else None
    if existing is not None:
        if inviter:
            try:
                await invite_into_bridge_room(request.app, existing.room_id, inviter, bot_mxid)
            except SynapseError as exc:
                if exc.errcode != "M_FORBIDDEN":
                    logger.warning("Could not invite %s to %s: %s", inviter, existing.room_id, exc)
        return ImportedNote(federated_event=existing)

    remote_room, author_avatar_mxc = await ensure_remote_actor_room(
        request, author_actor_id=author_actor_id, author_doc=author_doc, inviter=inviter
    )
    if remote_room is None:
        return ImportedNote(federated_event=None)

    question_text, _ = strip_to_matrix_message(question.get("content") or "", media_type=question.get("mediaType"))
    options_raw = question.get("oneOf") or question.get("anyOf") or []
    multi = bool(question.get("anyOf"))
    answers = [
        {"id": f"option-{i}", "org.matrix.msc1767.text": (opt.get("name") or "").strip()}
        for i, opt in enumerate(options_raw)
        if isinstance(opt, dict) and (opt.get("name") or "").strip()
    ]
    if not answers:
        logger.info("Question %s has no usable options; dropping import", ap_object_id)
        return ImportedNote(federated_event=None, author_avatar_mxc=author_avatar_mxc)

    fallback_lines = "\n".join(f"- {a['org.matrix.msc1767.text']}" for a in answers)
    poll_content: dict = {
        "org.matrix.msc1767.text": f"{question_text}\n{fallback_lines}" if question_text else fallback_lines,
        "org.matrix.msc3381.poll.start": {
            # Mastodon's own AP wire format has no reliable "hide results"
            # signal on a Question object to map to "undisclosed" -- always
            # disclosed until a real signal turns up to key off of.
            "kind": "org.matrix.msc3381.poll.disclosed",
            "max_selections": len(answers) if multi else 1,
            "question": {"org.matrix.msc1767.text": question_text},
            "answers": answers,
        },
    }
    src = source_post_url(question)
    if src:
        poll_content["external_url"] = src
    handle_content = await event_external_handle_content(request, author_actor_id)
    if handle_content:
        poll_content[EXTERNAL_HANDLE_FIELD] = handle_content

    config = request.app.state.config
    max_clock_skew = config.federation.max_clock_skew
    max_backdate_days = config.federation.max_backdate_days
    try:
        event_id = await synapse.send_message_event(
            remote_room.room_id, poll_content, as_user_id=remote_room.ghost_user_id,
            event_type="org.matrix.msc3381.poll.start",
            ts=resolve_event_ts(question, max_clock_skew=max_clock_skew, max_backdate_days=max_backdate_days),
        )
    except SynapseError:
        logger.warning("Failed to import poll from %s", author_actor_id, exc_info=True)
        return ImportedNote(federated_event=None, author_avatar_mxc=author_avatar_mxc)

    new_event: FederatedEvent | None = None
    if ap_object_id:
        new_event = FederatedEvent(
            event_id=event_id, room_id=remote_room.room_id, ap_object_id=ap_object_id, author_actor_id=author_actor_id,
        )
        try:
            await repository.record_federated_event(new_event)
        except Exception:
            # Same lost-race handling as _import_note_locked -- see its own
            # comment on this exact block for why.
            existing = await repository.get_federated_event_by_ap_object(ap_object_id)
            if existing is None:
                logger.warning("Failed to record federated event for %s", ap_object_id, exc_info=True)
            else:
                try:
                    await synapse.redact_event(
                        remote_room.room_id, event_id, reason="Duplicate import",
                        as_user_id=remote_room.ghost_user_id,
                    )
                except SynapseError:
                    logger.warning(
                        "Lost an import race for %s but could not redact the duplicate %s",
                        ap_object_id, event_id, exc_info=True,
                    )
                new_event = existing
        else:
            # Seed an initial tallies snapshot from whatever the just-fetched
            # Question already shows -- some remote implementations
            # (confirmed for Pleroma/Akkoma) never push a live Update at
            # all, so this one-time snapshot may be the ONLY tally data
            # this poll ever gets without someone running
            # ";refresh poll"/voting (see refresh_poll_tallies). thread_children=[]
            # since a poll that was JUST created can't have a thread yet.
            initial_tallies = extract_poll_tallies(question)
            if initial_tallies is not None:
                await upsert_poll_tally_reply(
                    request, target=new_event, tallies=initial_tallies, thread_children=[],
                )

    return ImportedNote(federated_event=new_event, author_avatar_mxc=author_avatar_mxc)
