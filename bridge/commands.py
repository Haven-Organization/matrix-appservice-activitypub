"""Bridge bot commands, dispatched from incoming AppService transactions.

Triggered either by tagging the bot -- a proper Matrix mention
(``m.mentions.user_ids`` includes the bot) or its bare MXID typed at the
start of the message -- or by the ``;command`` shorthand prefix (e.g.
``;help``), for anyone who'd rather not type/select the bot's full MXID
every time. The recognized command keyword is then looked for on the
message's first line -- restricted to one line so tagging the bot inside an
unrelated multi-line message can't accidentally misfire on a command word
appearing later in the text, and so we don't need to know the exact
display-name text a client rendered for the mention pill in order to find
where the command starts. The ``;`` form is stricter than the tag form: it
only counts as addressing the bot at all if a real command keyword
immediately follows the prefix (see ``_PREFIXED_COMMAND_RE``), since unlike
deliberately tagging the bot's mxid, a single leading symbol is plausible in
someone's ordinary message text for unrelated reasons. Either form is
rejected outright if the message's ``sender`` is one of our own
ghosts/the bot itself (see ``maybe_handle_command``), so a mirrored
fediverse post that happens to start with ``;`` can never be mistaken for a
command -- it always arrives from that account's ghost, not a real local
Matrix user.

Supported commands (sent as a plain Matrix message, tagging the bot):

    <tag> create profile          Do the whole setup: creates a fresh room
                                  (the bot as its admin), invites the sender
                                  and promotes them to admin there too, sets
                                  its name/avatar to the sender's current
                                  Matrix profile, tags it as bridge-made
                                  (MSC2346) and as an ActivityPub profile room
                                  (MSC4501), and links it -- one command
                                  instead of manually making a room, inviting
                                  the bot with enough power, and running
                                  ``link profile`` yourself. Already linked?
                                  Re-invites you to your existing profile
                                  room and Fediverse space instead of
                                  refusing -- recovers a still-linked identity
                                  a Matrix account deactivation force-left
                                  you from everything in.
    <tag> link profile           Bind the sending Matrix user's identity to
                                  the room the command was sent in, minting a
                                  local AP actor (``username@bridge.domain``).
                                  The room's name/avatar are set to match the
                                  user's current Matrix profile. Still here
                                  for anyone who'd rather use their own
                                  already-existing room instead of
                                  ``create profile`` making one for them.
    <tag> unlink profile         Detach this room from the sender's linked
                                  identity WITHOUT telling the fediverse side
                                  anything -- followers, following, and keys
                                  are all preserved untouched, so relinking
                                  (``link profile``/``create profile``, even
                                  in a different room) reattaches the exact
                                  same identity. Use this to move your
                                  profile to a new room invisibly.
    <tag> delete profile          The old ``unlink``'s full behavior: sends a
                                  signed ``Delete`` to every follower and then
                                  permanently erases the identity -- keys,
                                  followers, following, all of it.
                                  Irreversible, unlike ``unlink profile``.
    <tag> follow @user@instance.org (or no argument, from inside that
                                  account's own Remote User Room)
                                  Start following a fediverse account, as the
                                  sender's own linked actor (not the bridge
                                  itself) -- creates/reuses its Remote User
                                  Room and invites the sender into it.
                                  Requires the sender to already have a
                                  linked profile, both so the Follow has a
                                  real identity to come from and so a reply
                                  they send never comes from an identity the
                                  remote server has never seen. If the
                                  target is actually another user ON THIS
                                  BRIDGE (tagged directly, or named by their
                                  own @user@ourdomain handle), this is
                                  handled entirely in-process instead --
                                  invites the sender straight into that
                                  user's own existing Profile Room, never a
                                  ghost/Remote User Room (see
                                  ``resolve_and_invite_ghost``'s docstring
                                  for why a local user never gets ghosted).
    <tag> unfollow @user@instance.org (or no argument, from inside that
                                  account's own room)
                                  Kicks the sender from the Remote User Room
                                  representing that account -- the actual
                                  unfollow happens in ``bridge.membership``
                                  when it sees the resulting leave, the same
                                  as if the sender had just left the room
                                  themselves (an equivalent alternative to
                                  this command, not just a side effect of it).
    <tag> following                List every fediverse account the sender's
                                  own linked actor is following, with a
                                  matrix.to link to each one's Remote User
                                  Room where there is one.
    <tag> set                     View or change a per-identity setting (see
        (or list/<key>/            ``bridge.identity_settings``): bare or
         <key> <value>/            ``list`` shows them all, a bare key shows
         <key> default)            just that one, a key plus a value sets
                                  it, and a key plus ``default`` clears any
                                  override. Scoped to whichever identity owns
                                  the CURRENT room: the sender's own linked
                                  Profile Room or Fediverse Notifications
                                  room (private, so a Matrix-side follower
                                  in the Profile Room can't see it) for
                                  their main identity, or a PeerTube
                                  channel room they own for that channel's
                                  own, separate settings.
    <tag> block @user@instance.org (or no argument, from inside the room
                                  representing that account -- their Remote
                                  User Room, or another local bridge user's
                                  Profile Room)
                                  Blocks the target: cuts any existing follow
                                  relationship in either direction (a real
                                  ``Undo(Follow)`` if you were following
                                  them), kicks you from their Remote User
                                  Room and any DM/Chat room open between you
                                  (never a local target's own Profile Room --
                                  see ``unfollow``'s identical restriction),
                                  declines (``Reject``) any future ``Follow``
                                  from them, and silences them exactly like
                                  ``mute`` below. Does NOT stop their posts
                                  from mirroring altogether -- that's shared
                                  infrastructure other followers may still
                                  need. ``unblock`` undoes just the block
                                  itself (not the follow/room memberships --
                                  redo those yourself once unblocked).
    <tag> mute @user@instance.org (or no argument, same as ``block``)
                                  Mutes the target: no notifications about
                                  them into your Fediverse Notifications DM,
                                  and no auto-invite into a room because of
                                  them (a fresh DM/Chat room, or being pulled
                                  into someone else's room over a mention) --
                                  explicitly running ``dm``/``chat`` toward
                                  them yourself is unaffected. Doesn't touch
                                  any existing follow relationship, room
                                  membership, or mirroring. ``unmute`` undoes
                                  it.
    <tag> import <url>            Fetch a single post by its source URL and
                                  force-mirror it, regardless of whether
                                  anyone follows its author -- creates/reuses
                                  a Remote User Room for that author (same as
                                  ``follow``, but without actually following)
                                  and invites the sender into it. A post
                                  that's already been mirrored (by this or
                                  any other path) isn't duplicated; the
                                  existing event is reported instead. Replies
                                  a matrix.to link to the resulting Matrix
                                  event so the sender can jump straight to it.
    <tag> replace room            Replace the room this command was run in
                                  with a freshly-created one representing the
                                  exact same identity (a local profile, or a
                                  Remote User Room) -- for bringing an old
                                  room up to date with features added to the
                                  bridge after it was originally created
                                  (MSC4501 room type, m.bridge info, the bot
                                  always being a member, ...). Purely a local
                                  Matrix-side operation -- nothing goes out
                                  over ActivityPub. A regular user can only
                                  do this for their own linked Profile Room;
                                  replacing a Remote User Room (representing
                                  someone else's fediverse account) requires
                                  being a Matrix server admin.
    <tag> replace dm/chat @user@instance.org
                                  Same as ``replace room``, but for a DM/Chat
                                  room with that account -- run from ANYWHERE
                                  (not inside the room itself), since a room
                                  that ended up encrypted (see ``dm``/``chat``
                                  above) can never have a command typed
                                  inside it read at all.
    <tag> rejoin <room_id>|profile|space [@other:matrix.id]
                                  Force-attempt an invite into a room the
                                  bridge manages -- for recovering from a
                                  lockout (e.g. a room's join rule got set to
                                  knocking with nobody left to approve it, or
                                  a Matrix account deactivation force-left
                                  you from everything). ``profile``/``space``
                                  invite you back into your own without
                                  needing to know its room ID. Self-service
                                  into any Remote User Room, or a room that
                                  is or ever was your own linked Profile
                                  Room; inviting anyone but yourself, or
                                  targeting any other room, requires being a
                                  Matrix server admin. Does NOT also follow
                                  the account on the fediverse -- following
                                  only ever happens via ``follow`` itself.
    <tag> banner mxc://server/mediaid
                                  Set your fediverse profile's banner/header
                                  image (distinct from your avatar) to
                                  already-uploaded Matrix media, run from
                                  inside your own linked Profile Room.
                                  Matrix has no stable room-level state for a
                                  banner separate from the room's own avatar
                                  yet -- MSC4221 proposes ``m.room.banner``,
                                  so this is recorded under that MSC's own
                                  unstable prefix (``PROFILE_BANNER_STATE_TYPE``)
                                  until it's merged. Pushed to followers
                                  immediately, every time this is run.
    <tag> sync profile [on|off]   Show, or turn on or off, whether this
                                  Profile Room's name, avatar and banner
                                  follow its owner's global Matrix profile
                                  (bridge.profile_sync). Owner or admin.
    <tag> keys unfetched|pinned|unpin <keyId>
                                  Admin: senders whose actor key couldn't
                                  be fetched, keys pinned for them, and
                                  removing a pin (bridge.activitypub.pinned_keys).
    <tag> help                  List these commands.
"""

from __future__ import annotations

import asyncio
import dataclasses
import html
import inspect
import logging
import mimetypes
import re
import time
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastapi import Request

from bridge import domains
from bridge.activitypub import pinned_keys
from bridge.activitypub.delivery import DeliveryError, deliver_activity
from bridge.activitypub.models import AS_PUBLIC, VIDEO_JSON_LD_CONTEXT, Activity, Note, Video, VideoIdentifier
from bridge.activitypub.remote_actor import (
    RemoteActorFetchError,
    extract_actor_url,
    extract_attachments,
    extract_banner_url,
    extract_icon_url,
    fetch_actor,
    known_documents,
    resolve_actor_inbox,
)
from bridge.activitypub.sanitize import strip_reply_fallback, strip_to_matrix_message
from bridge.activitypub.urls import (
    actor_url,
    followers_url,
    main_key_id,
    media_url,
    new_activity_id,
    username_from_actor_url,
)
from bridge.activitypub.webfinger import (
    WebfingerError,
    WebfingerNotFoundError,
    WebfingerUnreachableError,
    resolve_invite_code,
    resolve_remote_actor_id,
)
from bridge.backstage_space import maybe_upgrade_join_rule, room_creation_join_kwargs
from bridge.config import BridgeConfig
from bridge.crypto import generate_keypair
from bridge.domain_bots import bot_for_user, is_own_bot, own_bots
from bridge.invite_levels import creation_power_override
from bridge.inviting import creation_invites, invite_after_creation, invite_into_bridge_room
from bridge.social_posting import start_trusted_posting
from bridge.custom_emoji import (
    FORMATTED_DISPLAYNAME_FIELD,
    bio_topic_content,
    extract_outbound_emoji_tags,
    room_name_content,
    sync_bio_topic,
)
from bridge.ghosts import (
    ensure_ghost_user,
    ghost_localpart,
    ghost_mxid,
    sanitize_localpart_component,
    set_ghost_profile,
)
from bridge.allowed_posters import add_poster, clear_posters, list_posters, remove_poster
from bridge.identity_resolution import resolve_acting_identity
from bridge.shadow_identity import (
    default_actor_username,
    effective_identity_tier,
    has_full_profile,
    ensure_shadow_actor,
    homeserver_of,
    is_local_homeserver,
    is_local_user,
    is_third_party_still_allowed,
    GRANT_TIERS,
    MATRIX_ONLY,
    MATRIX_ONLY_NOTICE,
    shadow_created_notice,
)
from bridge.identity_settings import (
    SettingError,
    apply_set,
    get_effective_setting,
    get_effective_settings,
    known_settings,
    reset_to_default,
)
from bridge.inbox_dispatch import (
    _backfill_ancestor_chain,
    _fetch_post_preview,
    _handle_create,
    _mirror_note_as_reply,
    _note_author,
    _notify_post_owner,
    _render_reply_header,
    _resolve_ancestor_chain,
    _resolve_reply_header_context,
    build_preview_media_content,
    quote_block_html,
)
from bridge.group_bridge import (
    backfill_group_posts,
    establish_group_follow,
    is_generic_group_actor,
    mint_owned_group,
)
from bridge.lemmy_bridge import (
    backfill_community_posts,
    backfill_community_thread,
    ensure_lemmy_community_room,
    establish_lemmy_community_follow,
    import_lemmy_page,
    is_lemmy_community_actor,
    maybe_resync_community,
    mint_owned_community,
    push_community_update,
)
from bridge.matrix_links import matrix_to_link, matrix_to_room_link, room_pill_html
from bridge.media import build_ap_attachment, fetch_and_upload_media, resolve_attachment_or_request_confirmation
from bridge.peertube import (
    DEFAULT_THUMBNAIL_HEIGHT,
    DEFAULT_THUMBNAIL_WIDTH,
    VIDEO_METADATA_STATE_TYPE,
    VIDEO_MIMETYPE_ALLOWLIST,
    add_to_video_index,
    format_video_uuid,
    parse_key_value_command,
    remove_from_video_index,
    resolve_category,
    resolve_licence,
    resolve_language,
    video_media_url,
)
from bridge import profile_sync
from bridge.mentions import resolve_pill_mentions, resolve_plaintext_mentions, resolve_plaintext_mxid_mentions
from bridge.notifications import create_notifications_room
from bridge.notifications import ensure_bot_dm_invite, notification_actor_html, notify_user, welcome_new_user
from bridge.note_mirroring import KNOCK_JOIN_RULE as _KNOCK_JOIN_RULE
from bridge.note_mirroring import PROFILE_BANNER_STATE_TYPE
from bridge.note_mirroring import REPLACE_ROOM_VERSION as _REPLACE_ROOM_VERSION
from bridge.note_mirroring import SOCIAL_GROUP_ROOM_TYPE as _SOCIAL_GROUP_ROOM_TYPE
from bridge.note_mirroring import SOCIAL_PROFILE_ROOM_TYPE as _SOCIAL_PROFILE_ROOM_TYPE
from bridge.note_mirroring import attach_media_to_content as _attach_media_to_content
from bridge.note_mirroring import resolve_old_remote_actor_room as _resolve_old_remote_actor_room
from bridge.note_mirroring import (
    PER_MESSAGE_PROFILE_FIELD,
    SOCIAL_BODY_FIELD,
    SOCIAL_FORMATTED_BODY_FIELD,
    SOCIAL_REL_TYPE_REPOST,
    SOCIAL_RELATES_TO_FIELD,
    RoomForcedEncryptedError,
    actor_html_with_avatar,
    build_repost_note_content,
    deliver_to_actor_or_followers,
    ensure_ghost_chat_room,
    ensure_ghost_dm_room,
    ensure_remote_actor_room,
    import_question,
    import_video,
    notify_mentioned_locals,
    provision_ghost,
    push_profile_update,
    refresh_poll_tallies,
    resolve_actor_display_name,
    resolve_actor_matrix_identity,
    resolve_event_ts,
    resolve_mention_pills,
    set_ghost_connections,
    social_relates_to,
    thread_reply_relates_to,
    unfollow_remote_actor,
    warn_if_encrypted,
)
from bridge.note_mirroring import send_bridge_info as _send_bridge_info
from bridge.note_mirroring import set_ghost_profile_room as _set_ghost_profile_room
from bridge.note_mirroring import set_ghost_room_banner as _set_ghost_room_banner
from bridge.note_mirroring import set_profile_user_id as _set_profile_user_id
from bridge.note_mirroring import protect_profile_user_id_power_level as _protect_profile_user_id_power_level
from bridge.note_mirroring import SOCIAL_PROFILE_USER_ID_STATE_TYPE, SOCIAL_PROFILE_USER_ID_POWER_LEVEL
from bridge.note_mirroring import source_post_url as _source_post_url
from bridge.note_mirroring import sync_remote_room_history_visibility as _sync_remote_room_history_visibility
from bridge.repository import (
    ActorRecord,
    ActorRepository,
    ChannelRoom,
    FederatedEvent,
    GhostProfile,
    GroupRoom,
    LemmyCommunityRoom,
    PeerTubeChannelRecord,
    PendingGuildFollow,
    RemoteActorRoom,
)
from bridge.room_widget import add_bridge_widget
from bridge.spaces import (
    NOTIFICATIONS_ROOM_SPACE_ORDER,
    PROFILE_ROOM_SPACE_ORDER,
    add_room_to_space,
    ensure_user_space,
    get_guild_invite_code,
    set_guild_invite_code,
)
from bridge.synapse_client import SynapseError
from bridge.post_counts import refresh_counts
from bridge.widget_answers import say

logger = logging.getLogger(__name__)

# ";" rather than something like "!" or "." -- both extremely common
# defaults for other Matrix bots/bridges (maubot plugins, IRC/Discord
# bridges, ...) that might share a room with this one -- and never "/",
# which Element and other clients already reserve client-side for their own
# slash commands (/me, /ban, ...) before an event is even sent, so a "/"
# prefix could never actually reach us as ordinary message text in the first
# place. ";" is short (one character, matching the brief to keep it as
# terse as tagging allows) and, in practice, rare as a bot prefix. Just the
# module-load-time DEFAULT, though -- see configure_command_prefix below for
# why this and _PREFIXED_COMMAND_RE are reassigned once for real from
# bridge.command_prefix, not frozen constants.
_COMMAND_PREFIX = ";"

_COMMAND_KEYWORDS = (
    r"unlink|unfollow|following|import|follow|link|delete|create|replace|rejoin|banner|"
    r"dm|chat|boost|repost|set|unblock|block|unmute|mute|backfill|widget|leave|help|"
    r"disallow|allowed|allow|refresh|joinguild|leaveguild|unpublish|publish|edit|id|posters|members|sync|keys"
)


_COMMAND_RE = re.compile(rf"\b({_COMMAND_KEYWORDS})\b\s*(.*)", re.IGNORECASE | re.DOTALL)

# Anchored to the very start of the line and requires a recognized keyword
# to immediately follow (unlike _COMMAND_RE, which just looks for one
# anywhere in the line) -- a bare ";" with no SPACE and no valid keyword
# after it (e.g. a sentence that just starts with ";)", a Lisp snippet, ...)
# is deliberately NOT treated as addressing the bot at all, since a
# one-character symbol with nothing separating it from the next character is
# comparatively likely to appear in someone's ordinary message text for
# unrelated reasons. This regex is what actually dispatches a real command
# (see _extract_prefixed_command); _PREFIX_ADDRESS_RE below is the separate,
# looser check for "never federate this" that doesn't require a real
# keyword.
_PREFIXED_COMMAND_RE = re.compile(
    rf"^{re.escape(_COMMAND_PREFIX)}\s*({_COMMAND_KEYWORDS})\b\s*(.*)", re.IGNORECASE | re.DOTALL
)

# Looser than _PREFIXED_COMMAND_RE: matches the prefix followed by whitespace
# (or nothing else at all), with NO requirement that a recognized keyword
# follows. The prefix immediately followed by whitespace is a strong,
# deliberate signal that a message was typed as an attempt to address the
# bot -- unlike the no-space case _PREFIXED_COMMAND_RE's own comment worries
# about (";)", a Lisp comment's "; text" has a space too, but someone pasting
# Lisp into chat is accepted collateral here) -- so a message matching this,
# even with a typo'd or unrecognized command after it, must never be
# mistaken for ordinary chat and federated out as a post (see
# message_addresses_bot/maybe_handle_command).
_PREFIX_ADDRESS_RE = re.compile(rf"^{re.escape(_COMMAND_PREFIX)}(?:\s|$)")


def configure_command_prefix(prefix: str) -> None:
    """Applies ``bridge.command_prefix`` for real, once, at startup (see
    ``bridge.server.create_app``) -- config isn't loaded yet at the
    module-import time ``_COMMAND_PREFIX``/``_PREFIXED_COMMAND_RE`` above
    are first defined, so those are just the pre-config defaults, and this
    is what actually makes the setting take effect. Every other use of
    ``_COMMAND_PREFIX`` in this module (help text, usage/error strings) is
    a plain module-global lookup evaluated at request-handling time, so
    reassigning it here once is enough for all of them to pick up the
    configured value -- only the compiled ``_PREFIXED_COMMAND_RE`` regex
    needs rebuilding alongside it. This bridge has no config-hot-reload
    story anywhere else either, so calling this more than once with the
    same value (e.g. constructing a second app in the same process, as
    tests do) is harmless, just redundant."""
    global _COMMAND_PREFIX, _PREFIXED_COMMAND_RE, _PREFIX_ADDRESS_RE
    _COMMAND_PREFIX = prefix
    _PREFIXED_COMMAND_RE = re.compile(
        rf"^{re.escape(_COMMAND_PREFIX)}\s*({_COMMAND_KEYWORDS})\b\s*(.*)", re.IGNORECASE | re.DOTALL
    )
    _PREFIX_ADDRESS_RE = re.compile(rf"^{re.escape(_COMMAND_PREFIX)}(?:\s|$)")

# _SOCIAL_PROFILE_ROOM_TYPE and _KNOCK_JOIN_RULE now live in
# bridge.note_mirroring (imported above, aliased to these same names) --
# bridge.note_mirroring.import_note needs them too, for the exact same
# room-creation shape, and commands.py already depended on inbox_dispatch.py
# in a way that made note_mirroring.py the only cycle-free place for
# anything shared between the two.


def _extract_command(body: str) -> tuple[str, str] | None:
    """Find a recognized command keyword on the first line of ``body``.

    Returns ``(keyword, rest_of_line)``, or None if no keyword is found.
    """
    first_line = body.split("\n", 1)[0]
    match = _COMMAND_RE.search(first_line)
    if not match:
        return None
    return match.group(1).lower(), match.group(2).strip()


def _extract_prefixed_command(body: str) -> tuple[str, str] | None:
    """Find a ``;``-prefixed command keyword anchored to the very start of
    ``body``'s first line (see ``_PREFIXED_COMMAND_RE`` for why this is
    stricter than ``_extract_command``'s anywhere-in-the-line search).

    Returns ``(keyword, rest_of_line)``, or None if the first line isn't a
    recognized ``;command``.
    """
    first_line = body.split("\n", 1)[0]
    match = _PREFIXED_COMMAND_RE.match(first_line)
    if not match:
        return None
    return match.group(1).lower(), match.group(2).strip()


def _bot_mxid(config) -> str:
    return f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"


def _is_tag_addressed(content: dict, config) -> bool:
    """Whether ``content`` tags the bot via a proper Matrix intentional
    mention (``m.mentions.user_ids``) or its bare MXID appearing anywhere in
    the plain body -- the "someone deliberately tagged the bot" half of
    ``message_addresses_bot``, split out so ``maybe_handle_command`` can
    tell that case apart from the looser bare-prefix one (see
    ``_looks_like_prefix_address``)."""
    mentioned = (content.get("m.mentions") or {}).get("user_ids") or []
    body = content.get("body") or ""
    # Any of our bots: the primary one or an additional domain's own.
    return any(bot in mentioned or bot in body for bot in own_bots(config))


def _looks_like_prefix_address(body: str) -> bool:
    """True if ``body``'s first line starts with the bare command prefix
    followed by whitespace, or nothing else at all (see
    ``_PREFIX_ADDRESS_RE``) -- regardless of whether a recognized keyword
    follows. Deliberately looser than ``_extract_prefixed_command``: a
    message typed as an attempt to address the bot (even with a typo'd or
    unrecognized command after it) must never be mistaken for ordinary chat
    and federated out as a post."""
    first_line = body.split("\n", 1)[0]
    return bool(_PREFIX_ADDRESS_RE.match(first_line))


def message_addresses_bot(content: dict, config) -> bool:
    """Whether a Matrix message's content tags/addresses the bridge bot --
    via a proper Matrix intentional mention (``m.mentions.user_ids``), the
    bot's bare MXID appearing anywhere in the plain body (some clients never
    send intentional mentions at all, or someone might type the MXID by hand
    without it becoming a real pill), the ``;command`` shorthand prefix (see
    ``_PREFIXED_COMMAND_RE``) at the very start of the message, or just the
    bare prefix followed by whitespace with no recognized keyword after it
    at all (see ``_looks_like_prefix_address``).

    Used both to recognize a bot command (see ``maybe_handle_command``,
    below) and, independently, as a safety check in the outbound
    federation paths (``bridge.profile_posts``, ``bridge.reply_bridge``) so
    a message that's clearly directed at the bot is never mistaken for an
    ordinary post and sent out over ActivityPub -- even in a hypothetical
    case where it isn't recognized as a valid command (a typo, an unknown
    subcommand, ...), since it still was never meant to be public. Messages
    about internal bridge bookkeeping should stay in Matrix, full stop.

    Safe against a ghosted fediverse account's own mirrored post incidentally
    starting with ";": ``maybe_handle_command`` (the only place this feeds
    into an actual command execution) separately checks the event's
    ``sender`` against our own ghost namespace, same as it always has for
    the tag-based forms -- this function only decides whether a message
    LOOKS bot-directed, not who gets to act on that."""
    if _is_tag_addressed(content, config):
        return True
    body = content.get("body") or ""
    if _extract_prefixed_command(body) is not None:
        return True
    return _looks_like_prefix_address(body)


def is_foreign_bot_command(content: dict, config) -> bool:
    """Whether ``content`` looks like a command meant for a DIFFERENT bot
    or bridge sharing this room (a Bluesky or Nostr bridge, another
    Matrix bot, ...), per ``bridge.other_bot_prefixes`` -- never this
    bridge's own (see ``message_addresses_bot`` for that).

    Each configured entry is matched one of two ways, depending on its
    shape -- mirroring ``message_addresses_bot``'s own two-tier approach
    for exactly the same reason:
    - An entry shaped like a full Matrix ID (``_MXID_RE``, e.g.
      ``@bluesky:yourdomain``) is treated as that bridge's BOT, addressed
      the same way ours is: a real intentional mention
      (``m.mentions.user_ids``, position-independent -- a client's own
      plain-text fallback for a mention pill is usually the mentioned
      user's DISPLAY NAME, not their raw mxid, so this structured field is
      the only reliable signal for an actual pill) OR the literal mxid
      typed anywhere in the body (for clients that never send intentional
      mentions, or someone typing it by hand). Safe to match ANYWHERE,
      unlike the prefix case below -- a full mxid is specific enough that
      it won't appear in ordinary prose by coincidence.
    - Anything else is a short/punctuation-style prefix (``;``, ``]``,
      ``!``, ``nostr:``, ...), matched only at the very START of the
      first line (same anchoring as ``_PREFIXED_COMMAND_RE``) AND only
      when the prefix is immediately followed by whitespace, the end of
      the line, or a lowercase command word that itself ends there
      (``]republish``, added after a sibling bridge's command federated
      as a group post in 2026-12) -- same loose-but-deliberate heuristic as this
      bridge's own ``_PREFIX_ADDRESS_RE`` (there's no way to know another
      bot's own keyword vocabulary, so this is as close to "looks
      command-shaped" as we can get without one). A bare
      ``.startswith(prefix)`` used to be enough, which meant an ordinary
      reply that merely started with a bracketed tag -- "[FREE] song x
      ..." -- was indistinguishable from a real ``[``-addressed command
      and got silently swallowed before it ever reached
      ``bridge.reply_bridge`` (confirmed live 2026-11-26: a real reply to
      a poa.st post never federated, no error, no notice, nothing
      recorded). Requiring whitespace-or-end directly after the prefix
      rules that out -- a tag's closing word runs right up against the
      bracket with no space -- while still catching a genuine ``[``/``]``
      command, a bare prefix with nothing else, or anything else actually
      addressed the way this bridge's own prefix is.

    Checked everywhere ``message_addresses_bot`` already is (profile/
    reply/chat/channel/Lemmy post distribution) as an ADDITIONAL reason to
    skip federating a message as ordinary content, but kept entirely
    SEPARATE from that function -- a foreign bot's own command must never
    be treated as addressed to OUR bot (``maybe_handle_command`` checks
    this only when ``message_addresses_bot`` already said no, and returns
    True -- handled, no federation -- without attempting to parse or
    reply to it; replying "not sure what you mean" to a command that was
    never meant for us in the first place would just be noise in a room
    someone else's bridge is also using).

    Empty ``bridge.other_bot_prefixes`` (the default) always returns
    False with no per-message overhead."""
    prefixes = config.bridge.other_bot_prefixes
    if not prefixes:
        return False
    mentioned = (content.get("m.mentions") or {}).get("user_ids") or []
    body = content.get("body") or ""
    first_line = body.split("\n", 1)[0]
    for prefix in prefixes:
        if _MXID_RE.match(prefix):
            if prefix in mentioned or prefix in body:
                return True
        elif re.match(rf"^{re.escape(prefix)}(?:[a-z][a-z0-9_-]*)?(?:\s|$)", first_line):
            # The prefix alone, or glued to a lowercase command word the
            # way the sibling bridges' commands are written ("]republish",
            # "[posters add ..."). A bracketed tag ("[FREE] song",
            # "[Release notes] ...") still isn't one.
            return True
    return False


def is_foreign_bridge_user(mxid: str, config) -> bool:
    """Whether ``mxid`` belongs to a DIFFERENT bridge's own bot/ghost
    namespace sharing this room, per ``bridge.other_bridge_users`` (a list
    of regex patterns, e.g. ``@bsky_.*:yourdomain`` for a Bluesky bridge's
    ghosts, matched in full -- the whole mxid must match the pattern, not
    just part of it).

    Checked everywhere this module's existing "is this sender OUR OWN
    bot/ghost" pattern (``sender == bot_mxid or
    sender.startswith(f"@{{config.appservice.user_prefix}}")``) already is
    -- extending that SAME check, not a separate one, since the two are
    the same question ("should this sender's message be treated as
    ordinary content from a real local Matrix user, or skipped") just
    widened to recognize ghosts/bots from sibling bridges too, not only
    this bridge's own.

    Without this, a message/reaction/vote from another bridge's ghost in
    a shared room -- a puppet account, not a real human, who could never
    act on a reply -- falls through to this bridge's own "does this
    sender have a linked profile" check, finds none (a foreign ghost is
    never one of THIS bridge's own ``ActorRecord``s), and sends a "link a
    profile first" notice that ghost obviously can't do anything about --
    confirmed as the concrete, repeated-every-message failure mode this
    exists to prevent, discovered via the sibling Bluesky bridge's own
    equivalent ``other_bridge_users`` setting for exactly this reason.

    ``appservice.other_bot_users`` (exact MXIDs of sibling bridges' bots)
    count too. Both empty (the default) always returns False with no
    per-message overhead."""
    if mxid in (getattr(config.appservice, "other_bot_users", None) or ()):
        return True
    patterns = config.bridge.other_bridge_users
    if not patterns:
        return False
    return any(re.fullmatch(pattern, mxid) for pattern in patterns)


# Single-word commands blocked outright for a third-party sender currently
# effective-shadow-tier, regardless of argument (see effective_identity_tier
# in bridge.shadow_identity). Never applies to a first-party sender -- a
# first-party shadow identity is never command-restricted, that's precisely
# how they're expected to reach ";create profile" and graduate.
_SHADOW_TIER_BLOCKED_ANY_ARG = {"banner", "dm", "chat", "backfill", "repost", "boost", "publish", "unpublish", "edit"}

# (subcommand, lowercased argument) pairs blocked the same way -- these
# subcommands only actually dispatch to anything when paired with this
# exact argument (see maybe_handle_command's own dispatch chain), so this
# mirrors that shape rather than blocking the subcommand word outright.
_SHADOW_TIER_BLOCKED_EXACT = {
    ("create", "profile"),
    ("link", "profile"),
    ("unlink", "profile"),
    ("replace", "room"),
}


def _shadow_tier_block_notice(subcommand: str, normalized_argument: str) -> str | None:
    """The refusal a THIRD-PARTY sender at shadow tier gets for
    ``subcommand``/``normalized_argument`` (already stripped and
    lowercased), or None if they may run it. Shared by
    ``maybe_handle_command``'s own gate and ``;help``'s per-user filtering
    (``_help_row_visible``), so the two can never disagree."""
    if subcommand in _SHADOW_TIER_BLOCKED_ANY_ARG:
        if subcommand == "chat":
            return "Chat is disabled for third-party accounts at shadow tier."
        return f'"{_COMMAND_PREFIX}{subcommand}" is disabled for third-party accounts at shadow tier.'
    if (subcommand, normalized_argument) in _SHADOW_TIER_BLOCKED_EXACT:
        return (
            f'"{_COMMAND_PREFIX}{subcommand} {normalized_argument}" is disabled for '
            "third-party accounts at shadow tier."
        )
    # Same self-service-provisioning concern as ";create profile"
    # above (mints a brand new federating identity), but can't
    # join _SHADOW_TIER_BLOCKED_EXACT: unlike "create profile",
    # "create channel" always carries a variable <id> argument,
    # never that one exact literal string.
    if subcommand == "create" and normalized_argument.startswith("channel"):
        return f'"{_COMMAND_PREFIX}create channel" is disabled for third-party accounts at shadow tier.'
    # Same reasoning, for "replace video" specifically. "Replace
    # room" (the other "replace" subcommand) is unaffected, it's
    # already covered by its own _SHADOW_TIER_BLOCKED_EXACT entry.
    if subcommand == "replace" and normalized_argument.startswith("video"):
        return f'"{_COMMAND_PREFIX}replace video" is disabled for third-party accounts at shadow tier.'
    # Same reasoning: "dm"/"chat" are already blocked outright
    # (_SHADOW_TIER_BLOCKED_ANY_ARG), so replacing one from
    # outside it shouldn't be a back door to the same capability.
    # Word-boundary checked the same way maybe_handle_command's
    # dispatch matches these, so a nonsense argument like "dmitri"
    # isn't mistaken for one of these two subcommands.
    if subcommand == "replace" and (
        normalized_argument in ("dm", "chat")
        or normalized_argument.startswith("dm ")
        or normalized_argument.startswith("chat ")
    ):
        return (
            f'"{_COMMAND_PREFIX}replace {normalized_argument.split()[0]}" is disabled for '
            "third-party accounts at shadow tier."
        )
    return None


def _is_delete_profile_command(subcommand: str, argument: str) -> bool:
    """``;delete profile [...]``: the one command besides ``;help`` that
    any third party may run, granted or not (see ``maybe_handle_command``)."""
    return subcommand == "delete" and (argument.lower() == "profile" or argument.lower().startswith("profile "))


async def maybe_handle_command(request: Request, event: dict) -> bool:
    """Handle a bot-tagged command event.

    Returns True if the message tagged the bot (handled, regardless of
    whether a recognized command keyword was found in it), OR if it's a
    command meant for a DIFFERENT bot/bridge sharing this room (see
    ``is_foreign_bot_command``) -- handled in the sense of "never federate
    this," but silently: no reply is sent and no command parsing is
    attempted, since it was never actually addressed to us.
    """
    if event.get("type") != "m.room.message":
        return False

    content = event.get("content") or {}
    config = request.app.state.config

    if not message_addresses_bot(content, config):
        return is_foreign_bot_command(content, config)
    body = content.get("body") or ""

    sender = event.get("sender", "")
    room_id = event.get("room_id", "")
    if not sender or not room_id:
        return False

    # Never act on our own ghosts/bot talking -- avoids command loops, and
    # (together with message_addresses_bot's own docstring note) is what
    # keeps a remote fediverse post that happens to start with ";" from
    # ever being mistaken for a ;command: a mirrored post always arrives
    # here as a message from that account's ghost, so it's caught right
    # here regardless of which form (tag or ;prefix) made
    # message_addresses_bot return True for it. Same reasoning extends to
    # a SIBLING bridge's own ghost (see is_foreign_bridge_user) -- its
    # mirrored content could coincidentally start with ";<keyword>" too.
    if is_own_bot(sender, config) or sender.startswith(f"@{config.appservice.user_prefix}") or is_foreign_bridge_user(
        sender, config
    ):
        return True

    # The ;prefix form is checked first and, unlike _extract_command, only
    # ever matches when a real keyword immediately follows the prefix (see
    # _PREFIXED_COMMAND_RE). _extract_command's anywhere-in-the-line search
    # is deliberately only tried for a real TAG address (someone
    # unambiguously mentioned the bot, so searching their sentence for an
    # intended keyword is reasonable) -- never for the looser bare-prefix
    # address (_looks_like_prefix_address), where doing the same would risk
    # e.g. "; I could use some help" being mistaken for a real ;help command
    # just because "help" appears somewhere in it.
    tagged = _is_tag_addressed(content, config)
    parsed = _extract_prefixed_command(body) or (_extract_command(body) if tagged else None)
    if parsed is None:
        if not tagged:
            # Addressed only via the loose bare-prefix form (";" or
            # "; <unrecognized text>"), never a real @-tag/mxid mention --
            # never federate it, but stay silent too, regardless of whether
            # there's other text after the prefix. This used to only apply
            # to a truly bare "; "/";" with nothing else; unrecognized text
            # after it (e.g. "; yes", meant as ordinary in-room chat that
            # just happens to start with the prefix) got the "not sure what
            # you mean" notice instead, which read as the bot nagging over
            # a plain reply to another human in the room -- confirmed live
            # 2026-10-28. A real @-tag/mxid mention below is still an
            # unambiguous, deliberate attempt to address the bot, so THAT
            # case keeps the nag/help-dump behavior.
            return True
        # Tagging the bot with nothing else recognizable as a command --
        # either truly nothing beyond the tag itself, or some other text
        # that isn't a known command keyword, once the tag's own mxid/
        # display name and a bare prefix are stripped out. Show the full
        # help message directly for the "nothing else" case (most likely
        # someone just poking the bot to see what it does), and a brief
        # pointer to it otherwise (already tried to say SOMETHING, so a
        # whole command table would bury that they got it wrong).
        residue = body
        for own_bot in own_bots(config):
            residue = residue.replace(own_bot, "")
        if config.appservice.bot_display_name:
            residue = residue.replace(config.appservice.bot_display_name, "")
        residue = residue.strip(f" \t\n\r{_COMMAND_PREFIX}")
        if not residue:
            await _handle_help(request, room_id=room_id, sender=sender)
        else:
            await _notice(
                request, room_id, f'Not sure what you mean -- try "{_COMMAND_PREFIX}help" to see what I can do.'
            )
        return True
    subcommand, argument = parsed

    # Set for the rest of this dispatch (reset in the finally below) so
    # _notice -- and the handful of raw send_message_event calls for
    # responses _notice's plain-notice shape can't express -- automatically
    # keep every response in the same thread the command itself was run in,
    # with no explicit relates_to threaded through each individual call.
    # See _command_relates_to_var's own docstring for why a ContextVar
    # rather than a plain parameter.
    token = _command_relates_to_var.set(_preserve_command_thread(content, event.get("event_id")))
    try:
        if subcommand == "help":
            await _handle_help(request, room_id=room_id, sender=sender, argument=argument)
            return True

        # Every other command mints identities or triggers signed federation
        # traffic under our own domain, so they're only honored for users on our
        # own homeserver -- anyone can invite the bot into a room they control
        # from any Matrix server, and without this check they could otherwise
        # squat usernames on our domain or use our bridge's reputation to follow
        # arbitrary fediverse accounts. An admin can lift this for specific
        # outside users/homeservers via ";allow" -- see
        # bridge.shadow_identity.resolve_third_party_tier/effective_identity_tier.
        repository = request.app.state.repository
        sender_server = homeserver_of(sender)
        is_third_party_sender = not is_local_homeserver(config, sender_server)
        is_delete_profile_command = _is_delete_profile_command(subcommand, argument)
        # ";delete profile" is exempt from the allowlist check itself (not
        # just the shadow-tier block below) -- it's their own identity to
        # walk away from, and revoking a grant deliberately never tears one
        # down on its own (see this feature's design notes), so someone
        # already removed from the allowlist must still be able to trigger
        # their own signed Delete/cleanup rather than being stuck as an
        # orphaned identity with no way to remove themselves.
        third_party_tier: str | None = None
        if is_third_party_sender and not is_delete_profile_command:
            if not config.bridge.third_party_access:
                logger.info("Ignoring tagged command from %s -- third-party access is globally disabled", sender)
                await _notice(request, room_id, "Third-party access is currently disabled.")
                return True
            # room_id="" -- deliberately never consults a room-level grant
            # here. A room grant covers passive content only; ";follow" in
            # particular would hand a room-allowed-only sender a signed
            # Follow under this bridge's own reputation and continue into
            # a brand new Remote User Room that single room's grant was
            # never meant to cover -- see ThirdPartyAllowRecord's docstring.
            third_party_tier = await repository.resolve_third_party_tier(
                mxid=sender, homeserver=sender_server, room_id="",
            )
            if third_party_tier is None:
                logger.info("Ignoring tagged command from non-local, non-allowlisted user %s", sender)
                await _notice(
                    request, room_id, f"Commands are only available to users on {config.synapse.server_name}."
                )
                return True
            # Matrix-only: room access without a bridge identity, so no
            # command but ;help and ;delete profile (both handled above).
            if third_party_tier == MATRIX_ONLY:
                await _notice(request, room_id, MATRIX_ONLY_NOTICE)
                return True

        # A THIRD-PARTY sender currently at shadow tier (full tier already
        # ruled out above by third_party_tier staying None for a local
        # sender, or being "full" for one) can't self-service-provision a
        # full Profile Room via ";create profile"/";link profile" or use
        # this handful of other full-only commands -- only ";follow" is
        # allowed to auto-mint a shadow identity for them (see
        # _handle_follow/ensure_shadow_actor). A first-party sender is
        # NEVER restricted here, shadow tier or not -- this is precisely
        # how they're expected to reach ";create profile" and graduate.
        if third_party_tier == "shadow":
            blocked_notice = _shadow_tier_block_notice(subcommand, argument.strip().lower())
            if blocked_notice is not None:
                await _notice(request, room_id, blocked_notice)
                return True

        if subcommand == "follow":
            await _handle_follow(request, sender=sender, room_id=room_id, handle=argument, content=content)
        elif subcommand == "unfollow":
            await _handle_unfollow(request, sender=sender, room_id=room_id, handle=argument, content=content)
        elif subcommand == "import" and argument.strip().lower() in ("follows", "following"):
            await _handle_import_follows(request, sender=sender, room_id=room_id, content=content)
        elif subcommand == "import":
            await _handle_import(request, sender=sender, room_id=room_id, url=argument)
        elif subcommand == "link" and argument.lower() == "profile":
            await _handle_link_profile(request, sender=sender, room_id=room_id)
        elif subcommand == "unlink" and argument.lower() == "profile":
            await _handle_unlink_profile(request, sender=sender, room_id=room_id, selector="")
        elif subcommand == "unlink" and argument.lower().startswith("profile "):
            await _handle_unlink_profile(
                request, sender=sender, room_id=room_id, selector=argument[len("profile"):].strip()
            )
        elif subcommand == "delete" and argument.lower() == "profile":
            await _handle_delete_profile(request, sender=sender, room_id=room_id, selector="")
        elif subcommand == "delete" and argument.lower().startswith("profile "):
            await _handle_delete_profile(
                request, sender=sender, room_id=room_id, selector=argument[len("profile"):].strip()
            )
        elif subcommand == "delete" and (argument.lower() == "channel" or argument.lower().startswith("channel ")):
            await _handle_delete_channel(request, sender=sender, room_id=room_id, argument=argument[len("channel"):].strip())
        elif subcommand == "delete" and (argument.lower() == "community" or argument.lower().startswith("community ")):
            await _handle_delete_community(request, sender=sender, room_id=room_id, argument=argument[len("community"):].strip())
        elif subcommand == "delete" and (argument.lower() == "group" or argument.lower().startswith("group ")):
            await _handle_delete_group(request, sender=sender, room_id=room_id, argument=argument[len("group"):].strip())
        elif subcommand == "create" and argument.lower() == "profile":
            await _handle_create_profile(request, sender=sender, room_id=room_id, custom_id="")
        elif subcommand == "create" and argument.lower().startswith("profile "):
            await _handle_create_profile(
                request, sender=sender, room_id=room_id, custom_id=argument[len("profile"):].strip()
            )
        elif subcommand == "create" and (argument.lower() == "channel" or argument.lower().startswith("channel ")):
            await _handle_create_channel(request, sender=sender, room_id=room_id, argument=argument[len("channel"):].strip())
        elif subcommand == "create" and (
            argument.lower() == "community" or argument.lower().startswith("community ")
        ):
            await _handle_create_community(
                request, sender=sender, room_id=room_id, argument=argument[len("community"):].strip()
            )
        elif subcommand == "link" and (
            argument.lower() == "community" or argument.lower().startswith("community ")
        ):
            await _handle_link_community(
                request, sender=sender, room_id=room_id, argument=argument[len("community"):].strip()
            )
        elif subcommand == "create" and (argument.lower() == "group" or argument.lower().startswith("group ")):
            await _handle_create_group(request, sender=sender, room_id=room_id, argument=argument[len("group"):].strip())
        elif subcommand == "link" and (argument.lower() == "group" or argument.lower().startswith("group ")):
            await _handle_link_group(request, sender=sender, room_id=room_id, argument=argument[len("group"):].strip())
        elif subcommand == "publish":
            await _handle_publish(
                request, sender=sender, room_id=room_id, content=content, command_event_id=event.get("event_id")
            )
        elif subcommand == "unpublish":
            await _handle_unpublish(request, sender=sender, room_id=room_id, content=content)
        elif subcommand == "edit":
            await _handle_edit(request, sender=sender, room_id=room_id, content=content)
        elif subcommand == "replace" and argument.lower() == "room":
            await _handle_replace_room(request, sender=sender, room_id=room_id)
        elif subcommand == "replace" and (argument.lower() == "video" or argument.lower().startswith("video ")):
            await _handle_replace_video(
                request, sender=sender, room_id=room_id, content=content, argument=argument[len("video"):].strip()
            )
        elif subcommand == "replace" and (argument.lower() == "dm" or argument.lower().startswith("dm ")):
            await _handle_replace_ghost_room(
                request, sender=sender, room_id=room_id, kind="dm",
                argument=argument[len("dm"):].strip(), content=content,
            )
        elif subcommand == "replace" and (argument.lower() == "chat" or argument.lower().startswith("chat ")):
            await _handle_replace_ghost_room(
                request, sender=sender, room_id=room_id, kind="chat",
                argument=argument[len("chat"):].strip(), content=content,
            )
        elif subcommand == "leave" and argument.lower() == "unfollowed":
            await _handle_leave_unfollowed(request, sender=sender, room_id=room_id)
        elif subcommand == "rejoin":
            await _handle_rejoin(request, sender=sender, room_id=room_id, argument=argument)
        elif subcommand == "following":
            await _handle_list_following(request, sender=sender, room_id=room_id)
        elif subcommand == "id":
            await _handle_id(request, sender=sender, room_id=room_id, argument=argument)
        elif subcommand == "set":
            await _handle_set(request, sender=sender, room_id=room_id, argument=argument)
        elif subcommand == "block":
            await _handle_block(request, sender=sender, room_id=room_id, handle=argument, content=content)
        elif subcommand == "unblock":
            await _handle_unblock(request, sender=sender, room_id=room_id, handle=argument, content=content)
        elif subcommand == "mute":
            await _handle_mute(request, sender=sender, room_id=room_id, handle=argument, content=content)
        elif subcommand == "unmute":
            await _handle_unmute(request, sender=sender, room_id=room_id, handle=argument, content=content)
        elif subcommand == "banner":
            await _handle_banner(request, sender=sender, room_id=room_id, argument=argument)
        elif subcommand == "sync" and (argument.lower() == "profile" or argument.lower().startswith("profile ")):
            await _handle_sync_profile(request, sender=sender, room_id=room_id, argument=argument[len("profile"):].strip())
        elif subcommand == "posters":
            await _handle_posters(request, sender=sender, room_id=room_id, argument=argument)
        elif subcommand == "members":
            await _handle_members(request, sender=sender, room_id=room_id, argument=argument, content=content)
        elif subcommand == "dm":
            await _handle_dm(request, sender=sender, room_id=room_id, handle=argument, content=content)
        elif subcommand == "chat":
            await _handle_chat(request, sender=sender, room_id=room_id, handle=argument, content=content)
        elif subcommand == "boost":
            # Undocumented alias for a caption-less ";repost" -- kept for
            # muscle memory/anyone still typing the old keyword, but never
            # shown in _handle_help/COMMANDS.md (see _handle_repost's own
            # docstring for the full reasoning). Always treated as
            # caption-less regardless of any trailing text, matching what
            # ";boost" always meant historically -- it never took a caption.
            await _handle_repost(
                request, sender=sender, room_id=room_id, content=content, caption="",
                event_id=event.get("event_id"),
            )
        elif subcommand == "repost":
            await _handle_repost(
                request, sender=sender, room_id=room_id, content=content, caption=argument,
                event_id=event.get("event_id"),
            )
        elif subcommand == "backfill":
            await _handle_backfill(request, sender=sender, room_id=room_id, argument=argument, content=content)
        elif subcommand == "widget":
            await _handle_widget(request, room_id=room_id)
        elif subcommand == "allow":
            await _handle_allow(request, sender=sender, room_id=room_id, argument=argument)
        elif subcommand == "disallow":
            await _handle_disallow(request, sender=sender, room_id=room_id, argument=argument)
        elif subcommand == "allowed":
            await _handle_allowed(request, sender=sender, room_id=room_id)
        elif subcommand == "keys":
            await _handle_keys(request, sender=sender, room_id=room_id, argument=argument)
        elif subcommand == "refresh" and argument.strip().lower() == "poll":
            await _handle_poll_refresh(request, room_id=room_id, content=content)
        elif subcommand == "refresh" and argument.strip().lower() == "counts":
            await _handle_counts_refresh(request, room_id=room_id, content=content)
        elif subcommand == "refresh":
            await _handle_refresh(request, sender=sender, room_id=room_id, argument=argument, content=content)
        elif subcommand == "joinguild":
            await _handle_joinguild(request, sender=sender, room_id=room_id, argument=argument)
        elif subcommand == "leaveguild":
            await _handle_leaveguild(request, sender=sender, room_id=room_id)
        else:
            await _notice(
                request, room_id, f'Unknown command -- try "{_COMMAND_PREFIX}help" to see what I can do.'
            )
        return True
    finally:
        _command_relates_to_var.reset(token)


def _check_command_keywords_cover_dispatch() -> None:
    """Fails loudly, at import time, if ``_COMMAND_KEYWORDS`` is missing a
    subcommand this function's own ``elif subcommand == "..."``/``subcommand
    in (...)`` dispatch chain actually recognizes -- confirmed live
    2026-07-11, TWICE (``;poll refresh`` and, moments earlier, ``;refresh``
    itself): a subcommand added to the dispatch chain without also adding
    it here is never recognized as addressing the bot at all (see
    ``message_addresses_bot``'s own ``;``-prefix check, which requires a
    keyword match specifically so an ordinary message that merely starts
    with ``;`` for unrelated reasons isn't swallowed) -- so the message
    falls through this function entirely and gets federated to the
    fediverse as if it were an ordinary post/reply, silently leaking a
    bot command onto the network instead of running it. Parses the
    keywords straight out of THIS function's own source (the actual
    dispatch, the only real source of truth) rather than a second
    hand-maintained list, so the two can never silently drift apart again
    -- a missing keyword now crashes the bridge on startup instead of
    leaking a future command over ActivityPub in production."""
    source = inspect.getsource(maybe_handle_command)
    dispatched = set(re.findall(r'subcommand == "([a-z_]+)"', source))
    for group in re.findall(r'subcommand in \(([^)]+)\)', source):
        dispatched.update(re.findall(r'"([a-z_]+)"', group))
    recognized = set(_COMMAND_KEYWORDS.split("|"))
    missing = dispatched - recognized
    if missing:
        raise AssertionError(
            f"_COMMAND_KEYWORDS is missing {sorted(missing)} -- present in maybe_handle_command's own dispatch "
            "chain but not recognized by the ;prefix command detector, so a message using it would silently "
            "fall through to federation instead of running the command. Add it to _COMMAND_KEYWORDS."
        )


_check_command_keywords_cover_dispatch()


# The bot response(s) to whichever command is currently being dispatched,
# so a command run as a thread reply gets every one of its responses kept
# in that same thread instead of landing at the room root -- set once, in
# maybe_handle_command, around the dispatch to whichever _handle_* was
# matched, then read automatically by _notice (and a handful of raw
# send_message_event calls for responses _notice's plain-notice shape
# can't express, e.g. _handle_help's rich HTML). A ContextVar rather than
# a parameter threaded through every handler/_notice call (which would
# mean touching ~130 call sites across ~25 functions) because a few
# handlers (_run_backfill, _run_follows_import) hand off to a detached
# asyncio.create_task that can still be running long after
# maybe_handle_command has returned -- a Task copies the current context
# at creation time, so it keeps seeing the right value regardless of
# whatever the outer request handling does afterward, without needing
# this threaded through its own signature either.
_command_relates_to_var: ContextVar[dict | None] = ContextVar("_command_relates_to_var", default=None)


async def _notice(
    request: Request, room_id: str, message: str, *, relates_to: dict | None = None, html_message: str | None = None,
) -> None:
    """Sends a plain ``m.notice`` -- ``message`` -- or, when ``html_message``
    is given too, an HTML-formatted one instead (``message`` stays the
    plain-text fallback for clients/notification text that don't render
    ``formatted_body``). Pass ``html_message`` whenever the notice names a
    room -- e.g. via ``bridge.matrix_links.room_pill_html`` -- so it renders
    as a real clickable pill rather than a bare, unclickable room id."""
    config = request.app.state.config
    room_id = await say(room_id, message, request.app.state.repository.get_bot_dm_room) or ""
    if not room_id:
        return
    if relates_to is None:
        relates_to = _command_relates_to_var.get()
    content: dict = {"msgtype": "m.notice", "body": message}
    if html_message is not None:
        content["format"] = "org.matrix.custom.html"
        content["formatted_body"] = html_message
    if relates_to:
        content["m.relates_to"] = relates_to
    try:
        await request.app.state.synapse.send_message_event(room_id, content, as_user_id=_bot_mxid(config))
    except SynapseError:
        logger.warning("Failed to send notice to %s", room_id, exc_info=True)


def _command_reply_relates_to(content: dict, command_event_id: str | None) -> dict | None:
    """``m.relates_to`` for the bot's own reply to a ``;boost``/``;repost``
    command message -- so its "Reposted." confirmation lands as
    a reply to the command itself (and, if the command was sent as a
    thread reply, in that same thread -- see ``thread_reply_relates_to``)
    instead of a bare unrelated message in the room. None if there's no
    command event id to reply to at all (shouldn't normally happen, but
    every ``_notice`` call already tolerates it being omitted).

    Unlike ``_preserve_command_thread`` below, this ALWAYS ties the reply
    to the command -- starting a fresh thread rooted at the command
    itself even if it wasn't already in one -- which is deliberately
    right for ;boost/;repost's own confirmation but too aggressive as the
    general behavior every other command's plainer notices should get."""
    if not command_event_id:
        return None
    command_relates_to = content.get("m.relates_to") or {}
    thread_root_event_id = (
        command_relates_to.get("event_id") if command_relates_to.get("rel_type") == "m.thread" else None
    )
    return thread_reply_relates_to(event_id=command_event_id, thread_root_event_id=thread_root_event_id)


def _preserve_command_thread(content: dict, command_event_id: str | None) -> dict | None:
    """``m.relates_to`` for a general command response, so running a
    command as a thread reply keeps its response(s) in that same thread
    instead of at the room root. None (today's plain, unrelated message)
    if the command wasn't already sent inside an existing thread --
    deliberately NOT starting a brand new thread for an ordinary,
    not-yet-threaded command the way ``_command_reply_relates_to`` does
    for ;boost/;repost, since turning every simple command reply into a
    visible "in reply to" quote block would be a bigger, unrequested
    change to how the bulk of commands read."""
    if not command_event_id:
        return None
    command_relates_to = content.get("m.relates_to") or {}
    if command_relates_to.get("rel_type") != "m.thread":
        return None
    thread_root_event_id = command_relates_to.get("event_id")
    if not thread_root_event_id:
        return None
    return thread_reply_relates_to(event_id=command_event_id, thread_root_event_id=thread_root_event_id)


async def _last_event_id(request: Request, room_id: str, *, as_user_id: str) -> str | None:
    """Best-effort: the most recent event ID in ``room_id``, for use as a
    room-replacement's ``predecessor.event_id`` -- fetched *before* the old
    room is tombstoned (see ``_replace_profile_room``/``_replace_remote_actor_room``),
    since a room's ``creation_content`` (which is where ``predecessor`` lives)
    is immutable and must be set in the very same call that creates the new
    room, before the old room's tombstone event (and its own event ID) exist
    yet. None if the room has no events yet or the lookup fails -- callers
    just omit ``event_id`` from ``predecessor`` in that case, per spec ("It is
    possible for this event ID to be undefined")."""
    try:
        result = await request.app.state.synapse.get_room_messages(
            room_id, limit=1, direction="b", as_user_id=as_user_id,
        )
    except SynapseError:
        return None
    chunk = result.get("chunk") or []
    return chunk[0]["event_id"] if chunk else None


async def _send_tombstone(
    request: Request, *, old_room_id: str, new_room_id: str, as_user_id: str, body: str
) -> None:
    """Mark ``old_room_id`` as superseded by ``new_room_id`` with a standard
    room-upgrade ``m.room.tombstone`` state event, so bridge-aware clients
    can point people at the replacement the same way they would for a
    regular room upgrade. ``as_user_id`` must hold sufficient power level in
    the OLD room (the room's creator, in practice -- either the bot or the
    ghost that made it, depending on which kind of room this is).
    Best-effort -- the old room already carries a plain-text notice pointing
    at the new one regardless."""
    try:
        await request.app.state.synapse.send_state_event(
            old_room_id, "m.room.tombstone", "", {"body": body, "replacement_room": new_room_id},
            as_user_id=as_user_id,
        )
    except SynapseError:
        logger.info("Could not set m.room.tombstone state event in %s", old_room_id, exc_info=True)


_REPLACED_SUFFIX_RE = re.compile(r" \(Replaced \d{2}/\d{2}/\d{4}\)$")


def _replaced_suffix() -> str:
    return f" (Replaced {datetime.now(timezone.utc).strftime('%m/%d/%Y')})"


async def _mark_room_replaced(request: Request, *, old_room_id: str, as_user_id: str) -> None:
    """Rename the old room to flag it as superseded (appending a
    ``(Replaced MM/DD/YYYY)`` suffix to whatever its current name already
    is), so someone who ends up there anyway (an old bookmark, a stale room
    list entry, a matrix.to link some other room's post still points at,
    ...) can tell at a glance it's not the current one -- the tombstone and
    plain-text notice already cover that, but not every client surfaces a
    tombstone prominently, and a renamed room list entry is unmissable.
    ``as_user_id`` needs the same power level in the OLD room
    ``_send_tombstone`` does. Best-effort, and a no-op if the room has no
    name to begin with (nothing to append the suffix to), or if it's
    already been marked (a second replace of an already-replaced room)."""
    synapse = request.app.state.synapse
    try:
        content = await synapse.get_room_state(old_room_id, "m.room.name", as_user_id=as_user_id)
    except SynapseError:
        return
    current_name = content.get("name")
    if not current_name or _REPLACED_SUFFIX_RE.search(current_name):
        return
    try:
        await synapse.send_state_event(
            old_room_id, "m.room.name", "", {"name": f"{current_name}{_replaced_suffix()}"}, as_user_id=as_user_id
        )
    except SynapseError:
        logger.info("Could not rename replaced room %s", old_room_id, exc_info=True)


def _help_sections(
    config: BridgeConfig, *, is_admin: bool = True, third_party_tier: str | None = None,
) -> dict[str, tuple[str, str, list[tuple[str, str]]]]:
    """Every ``;help`` section, keyed by the word that selects it
    (``;help <key>``) -- ``(display name, one-line blurb, [(command, description), ...])``.
    Built fresh per-request since a couple of descriptions embed live config
    (``bridge.domain``, ``bridge.backfill_default_count``) and the PeerTube
    section only exists at all when ``bridge.peertube_channels_enabled`` is
    on. Matches COMMANDS.md's own section breakdown 1:1 -- keep both in
    sync when adding/moving a command.

    Filtered for whoever asked: ``is_admin`` False drops the Admin section,
    admin-only rows elsewhere and admin-only arguments/mentions;
    ``third_party_tier`` (see ``_help_viewer``) drops every row
    ``_help_row_visible`` says that sender can't run. A section left with
    no rows is dropped entirely."""
    sections: dict[str, tuple[str, str, list[tuple[str, str]]]] = {
        "profile": (
            "Profile",
            "Setting up and maintaining your own linked fediverse identity.",
            [
                (
                    f"{_COMMAND_PREFIX}create profile"
                    + (" [<id>]" if config.bridge.custom_identities_enabled else ""),
                    f"Set up a new fediverse identity ({config.bridge.domain}, or a custom <id> if enabled) "
                    "and Matrix room for you in one step.",
                ),
                (
                    f"{_COMMAND_PREFIX}id",
                    "List your ActivityPub identities (numbered, Active one marked), or switch which one "
                    f'is Active: "{_COMMAND_PREFIX}id <number|id>". Active is used for anything that '
                    "doesn't already have an identity implicitly tied to it.",
                ),
                (
                    f"{_COMMAND_PREFIX}import follows",
                    "Import a follows list exported from another fediverse account: upload the CSV "
                    "(Pleroma/Akkoma data export, or Mastodon's follows CSV) to a room I'm in, then reply "
                    "to that upload with this command. Already-followed accounts are skipped; a summary "
                    "with any failures follows when it finishes.",
                ),
                (
                    f"{_COMMAND_PREFIX}banner mxc://server/mediaid",
                    "Set your fediverse profile's banner image from already-uploaded Matrix media.",
                ),
                (
                    f"{_COMMAND_PREFIX}sync profile [on|off]",
                    "Run inside a Profile Room: show, or (its owner or a bridge admin) turn on or off, whether "
                    "its name, avatar and banner follow the owner's global Matrix profile.",
                ),
                (
                    f"{_COMMAND_PREFIX}members [add|remove @alice@example.social]",
                    "Run inside the room of a group or community you made: list who may post to it, or (its "
                    "admins) let a Fediverse account or Matrix user post to it, or stop them. Only members' "
                    "new posts that mention it are taken in and boosted.",
                ),
                (
                    f"{_COMMAND_PREFIX}posters [add|remove @user:example.org]",
                    "Run inside a Profile Room: list who may post as its identity from that room, or (its "
                    "owner or a bridge admin) allow or remove someone. Their posts there go out as the "
                    "identity, never as themselves.",
                ),
            ],
        ),
        "general": (
            "General",
            "Following, messaging, and everyday commands.",
            [
                (f"{_COMMAND_PREFIX}help", "Show this message, or run with a section name to see its commands."),
                (
                    f"{_COMMAND_PREFIX}follow @user@instance.org",
                    "Follow a fediverse account, creating or reusing a room for their posts "
                    f'(requires a linked profile first). Undo it with "{_COMMAND_PREFIX}unfollow".',
                ),
                (f"{_COMMAND_PREFIX}following", "List every fediverse account you're following."),
                (
                    f"{_COMMAND_PREFIX}dm @user@instance.org",
                    "Start or reuse a private direct-message room with a fediverse account.",
                ),
                (
                    f"{_COMMAND_PREFIX}chat @user@instance.org",
                    "Start or reuse an ActivityPub Chat with a fediverse account.",
                ),
                (f"{_COMMAND_PREFIX}import <url>", "Fetch and mirror a single fediverse post by its URL."),
                (
                    f"{_COMMAND_PREFIX}repost [<caption>]",
                    "Reply to a fediverse post with this to repost it -- bare, a plain repost (same as "
                    "reacting with 🔁); with a caption, a new post of your own quoting the original with "
                    "your added commentary.",
                ),
            ],
        ),
        "advanced": (
            "Advanced/Maintenance",
            "One-off account/room-recovery operations and other things almost nobody needs day to day.",
            [
                (
                    f"{_COMMAND_PREFIX}rejoin <room_id>|profile|space" + (" [@other:matrix.id]" if is_admin else ""),
                    "Force an invite into a room the bridge manages, e.g. to recover from a lockout. "
                    "\"profile\"/\"space\" invite you back into your own without needing to know its room ID.",
                ),
                (
                    f"{_COMMAND_PREFIX}leave unfollowed",
                    "Leave every Remote User Room you're a member of but no longer (or never actually) "
                    "follow. Shows a count and asks for confirmation first.",
                ),
                (
                    f"{_COMMAND_PREFIX}refresh poll",
                    "Reply to a poll (or anything in its thread) to actively re-fetch its current "
                    "tallies/closed state right now, rather than waiting for the remote server to push an "
                    "update (some, like Pleroma/Akkoma, never do)."
                    + (
                        " Any local user -- unlike the admin-only "
                        f'"{_COMMAND_PREFIX}refresh" in the Admin section.'
                        if is_admin else ""
                    ),
                ),
                (
                    f"{_COMMAND_PREFIX}refresh counts",
                    "Reply to a post to refetch its likes, reposts and reactions from its server, at most once "
                    f"every few minutes per post. A bare \"{_COMMAND_PREFIX}refresh\" as a reply does this too "
                    "(and refreshes a poll's tallies).",
                ),
                (
                    f"{_COMMAND_PREFIX}set",
                    "View or change your settings (hiding your followers/following list, "
                    f'"discoverable" in remote directories, etc.). Run bare, or as "{_COMMAND_PREFIX}set '
                    'list", to see them all. Also works from inside your Fediverse Notifications room, '
                    "privately, if you'd rather not run it somewhere a Matrix-side follower in your Profile "
                    "Room could see. Run inside a PeerTube channel room you own to control that channel's "
                    "own settings instead of your main identity's.",
                ),
                (
                    f"{_COMMAND_PREFIX}block @user@instance.org",
                    "Block an account (or run with no argument inside the room representing them): cuts "
                    "any existing follow, kicks you from their room/DM/chat, declines future follows, and "
                    f'silences them like "{_COMMAND_PREFIX}mute" below. "{_COMMAND_PREFIX}unblock" undoes it.',
                ),
                (
                    f"{_COMMAND_PREFIX}mute @user@instance.org",
                    "Mute an account (or run with no argument inside their room): no notifications about "
                    "them, and no auto-invites into a DM/chat/mention room because of them. "
                    f'"{_COMMAND_PREFIX}unmute" undoes it.',
                ),
                (
                    f"{_COMMAND_PREFIX}backfill" + (" [N]" if is_admin else ""),
                    f"Pull that account's latest {config.bridge.backfill_default_count} posts into this "
                    "room (already-mirrored ones are skipped). Run as a reply inside a Matrix thread "
                    "mirroring a fediverse conversation to backfill that thread's replies instead."
                    + (" Only a Matrix server admin can pass a custom N." if is_admin else ""),
                ),
                (
                    f"{_COMMAND_PREFIX}widget",
                    "Add a room widget with buttons for most of these commands, for clients that support "
                    "Matrix widgets.",
                ),
            ],
        ),
        "guild": (
            "Guild",
            "Shoot guild and channel commands (FEP-bebd).",
            [
                (
                    f"{_COMMAND_PREFIX}joinguild CODE@guild.example.com",
                    "Join a Shoot guild using an invite code. If you're already a member (e.g. you left "
                    "its Space and want back in), this re-invites you instead of erroring out.",
                ),
                (
                    f"{_COMMAND_PREFIX}leaveguild",
                    "Run inside one of that guild's Channel rooms: sends a real Undo(Follow) and drops "
                    "this bridge's own membership tracking for it.",
                ),
                (
                    f"{_COMMAND_PREFIX}refresh guild",
                    "Run inside a joined guild's Space or one of its Channel rooms: re-fetches its live "
                    "channel list right now, and self-heals a Channel room the bridge finds tombstoned. "
                    "Matrix server admins only.",
                ),
                (
                    f"{_COMMAND_PREFIX}refresh guild invite CODE@domain",
                    "Run inside a joined guild's Space or one of its Channel rooms: stores an invite code "
                    "so joining the Space/a Channel room afterward auto-joins the guild over ActivityPub, "
                    "no ;joinguild needed. Matrix server admins only.",
                ),
            ],
        ),
        "peertube": (
            "PeerTube",
            "Publishing and managing a PeerTube-compatible video channel"
            + ("" if config.bridge.peertube_channels_enabled else " (not enabled on this bridge)")
            + ".",
            [
                (
                    f"{_COMMAND_PREFIX}create channel <id> [as <number|id>] [display name]",
                    "Set up a real, federating PeerTube-compatible video channel and Matrix room (requires "
                    "a linked profile first, which becomes the channel's owner -- say which one with "
                    f'"as <number|id>" if you own more than one).',
                ),
                (
                    f"{_COMMAND_PREFIX}publish",
                    'Reply to a video message in one of your channel rooms with this (followed by '
                    '"name: ..." and any of category/license/language/tags/sensitive/commentsEnabled, '
                    "then a blank line and a description) to federate it as a real video.",
                ),
                (
                    f"{_COMMAND_PREFIX}edit",
                    'Reply to an already-published video with this (same "key: value" fields as '
                    f'"{_COMMAND_PREFIX}publish") to change its metadata. Only the fields you include '
                    "change; the video file itself is untouched.",
                ),
                (
                    f"{_COMMAND_PREFIX}replace video [mxc://...]",
                    "Swap an already-published video's underlying file: reply to the new file with no "
                    "argument, or reply to the original video naming the new file's mxc:// directly.",
                ),
                (
                    f"{_COMMAND_PREFIX}unpublish",
                    "Reply to an already-published video with this to retract it from the fediverse. The "
                    "Matrix message itself is left alone, so you can re-publish it later.",
                ),
            ],
        ),
        "lemmy": (
            "Lemmy communities",
            "Following/mirroring a remote Lemmy community, and (if enabled) hosting your own.",
            [
                (
                    f"{_COMMAND_PREFIX}follow @community@instance.org",
                    "Mirror a remote Lemmy community into a shared room -- each poster/comment shows up "
                    "as its own ghost, and real community moderators get Matrix power level 50. A "
                    "community link (.../c/name) works too, not just the handle.",
                ),
                (
                    f"{_COMMAND_PREFIX}backfill" + (" [N]" if is_admin else ""),
                    "Run inside a mirrored community room to pull its latest posts, or as a reply inside "
                    "a mirrored post/comment's own thread to pull that thread's replies.",
                ),
                (
                    f"{_COMMAND_PREFIX}create community <id> [as <number|id>] [display name]"
                    + ("" if config.bridge.lemmy_community_hosting_enabled else " (not enabled on this bridge)"),
                    "Mint a real, federating Lemmy-compatible community hosted by this bridge (requires a "
                    "linked profile first, which becomes its first moderator -- say which one with "
                    '"as <number|id>" if you own more than one). Just post a message to '
                    "publish: the first line becomes the title, a blank line, then the body. Reply to an "
                    "existing post/comment to add a comment instead.",
                ),
            ],
        ),
        "admin": (
            "Admin",
            "Bridge-wide access control and maintenance, gated to a Matrix server admin.",
            [
                (
                    f"{_COMMAND_PREFIX}allow mxid|homeserver|room <value> [full|shadow|matrix-only] [domain <domain>]",
                    "Let a third party use this bridge: an exact MXID or a whole homeserver's users, at "
                    '"full" access (self-service profile/DM/Chat), "shadow" (auto-minted identity that '
                    "mirrors their Matrix profile, no self-service commands -- the default if you don't "
                    'say) or "matrix-only" (they can join the bridge\'s rooms, but get no identity and '
                    "nothing they do is bridged); or any third party's passive content (posts/reactions/replies) in one specific "
                    'already-bridged room, always "shadow", never covering commands even there -- takes a '
                    "room ID or #alias, or no room at all to default to wherever you run it (if that room "
                    "is already bridged as something). Whitelisting a homeserver asks for confirmation first. "
                    '"domain <domain>" (mxid/homeserver only) puts their new identities on one of this '
                    "bridge's domains instead of the primary one; omitted, a re-run keeps the stored one. "
                    f'"{_COMMAND_PREFIX}disallow mxid <value>" bans that one user outright (even on an '
                    f'otherwise-allowed homeserver or room); "{_COMMAND_PREFIX}disallow homeserver|room <value>" '
                    "removes that grant (room also defaults to the current room the same way).",
                ),
                (f"{_COMMAND_PREFIX}allowed", "List every current third-party access grant."),
                (
                    f"{_COMMAND_PREFIX}keys unfetched|pinned",
                    "List senders whose actor key couldn't be fetched (so their deliveries fail to "
                    "verify), or the keys pinned for such senders through the widget's admin API.",
                ),
                (
                    f"{_COMMAND_PREFIX}keys unpin <keyId>",
                    "Remove a pinned actor key; that sender's deliveries need a live key fetch again.",
                ),
                (
                    f"{_COMMAND_PREFIX}refresh [@user@instance.org]",
                    "Re-fetch a ghost's live profile right now and bring their display name/avatar, their "
                    "room's name/avatar/banner, and (with bridge.msc4607_profile_connections) their profile "
                    "connections all up to date immediately. The handle can be omitted when run inside that "
                    "account's own room.",
                ),
            ],
        ),
        "danger": (
            "⚠️ Danger Zone",
            "Commands that can leave a bridged identity in a bugged state, or cause irreversible damage, "
            "if used without understanding them. Each sends a warning and requires a \"confirm\" reply "
            "before anything actually happens.",
            [
                (
                    f"{_COMMAND_PREFIX}link profile",
                    f"Bind this room to your fediverse identity ({config.bridge.domain}) instead of "
                    "creating a new one -- a lasting change to what this room IS, not a one-off action.",
                ),
                (
                    f"{_COMMAND_PREFIX}link community <id>"
                    + ("" if config.bridge.lemmy_community_hosting_enabled else " (not enabled on this bridge)"),
                    "Turn an existing room you control into a real, federating Lemmy-compatible community "
                    "instead of creating a new one -- adopts the room's current name/avatar/topic/banner.",
                ),
                (
                    f"{_COMMAND_PREFIX}unlink profile [<number|id>]",
                    "Detach this room from your identity without notifying the fediverse. Relinking (even "
                    "in a different room) reattaches the same identity, but this room is immediately open "
                    "to becoming a DIFFERENT identity in the meantime. If you own more than one identity, "
                    "lists them and asks you to pick which with no selector given.",
                ),
                (
                    f"{_COMMAND_PREFIX}replace room",
                    "Replace this room with a freshly-created one for the same identity, fixing missing "
                    "features.",
                ),
                (
                    f"{_COMMAND_PREFIX}delete profile [<number|id>]",
                    "Permanently delete an identity and notify its followers. Irreversible -- unlike "
                    "everything else in this section. If you own more than one identity, lists them and "
                    "asks you to pick which with no selector given, so this can't land on the wrong one.",
                ),
                (
                    f"{_COMMAND_PREFIX}delete channel|community|group [<id>]",
                    "Permanently delete a channel, community or group you host here and send its followers a "
                    "Delete. Irreversible. The room stays, as an ordinary Matrix room. The id can be omitted "
                    "when run inside that room.",
                ),
            ],
        ),
    }
    if not config.bridge.peertube_channels_enabled:
        del sections["peertube"]
    if not config.bridge.lemmy_communities_enabled and not config.bridge.lemmy_community_hosting_enabled:
        del sections["lemmy"]
    if is_admin:
        return sections
    del sections["admin"]
    filtered: dict[str, tuple[str, str, list[tuple[str, str]]]] = {}
    for key, (name, blurb, commands) in sections.items():
        rows = [
            (cmd, desc) for cmd, desc in commands
            if _help_row_visible(config, key, cmd, third_party_tier=third_party_tier)
        ]
        if rows:
            filtered[key] = (name, blurb, rows)
    return filtered


# Help rows (subcommand, literal argument) that only a Matrix server admin
# can run, living outside the Admin section. Each handler does its own
# _is_matrix_admin check; this only keeps ;help from listing them.
_HELP_ADMIN_ONLY_ROWS = {("refresh", "guild"), ("refresh", "guild invite")}


def _help_row_invocation(cmd: str) -> tuple[str, str]:
    """``(subcommand, literal argument)`` for a help row's command column,
    e.g. ``";create profile [<id>]"`` gives ``("create", "profile")``: the
    leading literal words only, stopping at the first placeholder
    (``[...]``, ``<...>``, a handle/URL or an ``a|b`` choice)."""
    words = cmd.removeprefix(_COMMAND_PREFIX).split()
    if not words:
        return "", ""
    literal: list[str] = []
    for word in words[1:]:
        if word[0] in "[<" or any(ch in word for ch in "@:|"):
            break
        literal.append(word.lower())
    return words[0].lower(), " ".join(literal)


def _help_row_visible(config: BridgeConfig, section: str, cmd: str, *, third_party_tier: str | None) -> bool:
    """Whether a NON-admin should see this help row. ``third_party_tier``
    is ``_help_viewer``'s value: None for a local user, "full"/"shadow" for
    a granted third party, "none" for one who may run nothing but ``;help``
    and ``;delete profile``, "matrix-only" for one who may run only ``;help``. Uses the same gates as the real dispatch
    (``_is_delete_profile_command``, ``_shadow_tier_block_notice``) plus the
    config flags the handlers themselves check."""
    subcommand, argument = _help_row_invocation(cmd)
    if (subcommand, argument) in _HELP_ADMIN_ONLY_ROWS:
        return False
    if section == "lemmy":
        if subcommand in ("follow", "backfill") and not config.bridge.lemmy_communities_enabled:
            return False
        if argument.startswith("community") and not config.bridge.lemmy_community_hosting_enabled:
            return False
    if section == "danger" and argument.startswith("community") and not config.bridge.lemmy_community_hosting_enabled:
        return False
    if third_party_tier == "none":
        return subcommand == "help" or _is_delete_profile_command(subcommand, argument)
    if third_party_tier == MATRIX_ONLY:
        return subcommand == "help"
    if third_party_tier == "shadow":
        return _shadow_tier_block_notice(subcommand, argument) is None
    return True


async def _help_viewer(request: Request, sender: str) -> tuple[bool, str | None]:
    """``(is_admin, third_party_tier)`` for filtering ``;help``. The tier is
    None for a local user, else resolved exactly as ``maybe_handle_command``
    does (no room grant consulted), with "none" standing in for a third
    party that dispatch would refuse (access off, banned or ungranted). A
    matrix-only third party with an identity from an earlier tier gets
    "none" too: ``;delete profile`` is theirs to run, which help shows."""
    config = request.app.state.config
    sender_server = homeserver_of(sender)
    is_local = is_local_homeserver(config, sender_server)
    # A third party can only be an admin via bridge.admins; skipping the
    # Synapse lookup for them avoids a failing admin API call per ;help.
    if (is_local or sender in config.bridge.admins) and await _is_matrix_admin(request, sender):
        return True, None
    if is_local:
        return False, None
    if not config.bridge.third_party_access:
        return False, "none"
    repository = request.app.state.repository
    tier = await repository.resolve_third_party_tier(mxid=sender, homeserver=sender_server, room_id="")
    if tier == MATRIX_ONLY and await repository.list_local_actors_by_matrix_id(sender):
        return False, "none"
    return False, tier or "none"


def _render_help_table(intro: str, intro_html: str, commands: list[tuple[str, str]]) -> tuple[str, str]:
    """Shared plain-text/HTML rendering for a help table -- either the
    section overview or one section's own command list, both just a list
    of (left column, right column) rows under an intro paragraph. Each
    command's own invocation is bolded in the HTML rendering, set apart
    from its description below it -- a plain, unstyled wall of
    "command\\n  description" pairs is hard to scan for the one command
    you're actually looking for."""
    body = intro + "\n\n" + "\n\n".join(f"{cmd}\n  - {desc}" for cmd, desc in commands)
    formatted_body = (
        f"<p>{intro_html}</p>"
        "<table><thead><tr><th>Command</th><th>Description</th></tr></thead>"
        f"<tbody>{''.join(f'<tr><td>{html.escape(cmd)}</td><td>{html.escape(desc)}</td></tr>' for cmd, desc in commands)}</tbody></table>"
    )
    return body, formatted_body


async def _handle_help(request: Request, *, room_id: str, sender: str, argument: str = "") -> None:
    """Sent as an ordinary ``m.text`` message, not ``m.notice`` -- someone
    asking what the bot can do should get an answer that stands out, not
    one muted into whatever quieter styling (or, per
    ``.m.rule.suppress_notices``, no notification at all) a client gives
    notices.

    Two-level browsing, added live 2026-08-29 in place of the old flat
    ``;help``/``;help all``/``;help admin`` tiers -- the full command set
    had grown too large for a single scrollable list to stay scannable.
    Bare ``;help`` (or an unrecognized ``argument``) shows a table of
    SECTION names with a one-line blurb each; ``;help <section>`` (e.g.
    ``;help profile``, ``;help danger``) shows that section's own command
    table, in the same rich format the old flat list used. ``;help all``
    is kept as a convenience flattening every section but ``admin`` into
    one table (unchanged from before: deliberately never combined with the
    admin tier, which lists real capabilities a non-admin literally cannot
    use, not just "advanced"/inconvenient ones -- exposing it to anyone
    else is a real, if minor, information leak). ``;help admin`` is just
    this model's normal ``<section>`` argument.

    Everything is filtered for the sender (see ``_help_sections``): a
    non-admin never sees the Admin section or admin-only rows, and a third
    party only sees what dispatch would let them run. A hidden section
    asked for by name gets the overview, same as an unknown one."""
    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    is_admin, third_party_tier = await _help_viewer(request, sender)
    sections = _help_sections(config, is_admin=is_admin, third_party_tier=third_party_tier)
    key = argument.strip().lower()

    intro = (
        f'Hi, I\'m the fediverse bridge! Start a message with "{_COMMAND_PREFIX}" to give me a command '
        f'(e.g. "{_COMMAND_PREFIX}help"). You can also tag me in place of "{_COMMAND_PREFIX}":'
    )
    intro_html = (
        f"Hi, I'm the fediverse bridge! Start a message with <code>{html.escape(_COMMAND_PREFIX)}</code> to give "
        f"me a command (e.g. <code>{html.escape(_COMMAND_PREFIX)}help</code>). You can also tag me in place of "
        f"<code>{html.escape(_COMMAND_PREFIX)}</code>:"
    )

    if key == "all":
        combined: list[tuple[str, str]] = []
        for section_key, (_name, _blurb, commands) in sections.items():
            if section_key != "admin":
                combined.extend(commands)
        body, formatted_body = _render_help_table(intro, intro_html, combined)
    elif key in sections:
        _name, _blurb, commands = sections[key]
        body, formatted_body = _render_help_table(intro, intro_html, commands)
    else:
        section_rows = [(f"{_COMMAND_PREFIX}help {key}", blurb) for key, (_name, blurb, _cmds) in sections.items()]
        overview_intro = intro + f'\n\nRun "{_COMMAND_PREFIX}help <section>" to see a section\'s own commands.'
        overview_intro_html = (
            intro_html + f'</p><p>Run <code>{html.escape(_COMMAND_PREFIX)}help &lt;section&gt;</code> to see a '
            "section's own commands."
        )
        body, formatted_body = _render_help_table(overview_intro, overview_intro_html, section_rows)

    help_content: dict = {
        "msgtype": "m.text",
        "body": body,
        "format": "org.matrix.custom.html",
        "formatted_body": formatted_body,
    }
    relates_to = _command_relates_to_var.get()
    if relates_to:
        help_content["m.relates_to"] = relates_to
    try:
        await request.app.state.synapse.send_message_event(room_id, help_content, as_user_id=bot_mxid)
    except SynapseError:
        logger.warning("Failed to send help message to %s", room_id, exc_info=True)


_COMMAND_PILL_MXID_RE = re.compile(r'href="https://matrix\.to/#/(@[^"/?]+)"')


def _mentioned_mxids(content: dict) -> list[str]:
    """All mxids ``content`` names as a mention target -- both the
    structured, reliable ``m.mentions.user_ids`` (MSC3952 intentional
    mentions, set when a mention is picked from a client's autocomplete) AND
    any matrix.to pill anchor literally present in ``formatted_body``. The
    latter covers a pill that ended up in the message body WITHOUT also
    setting ``m.mentions`` -- e.g. pasted in rather than picked from
    autocomplete -- which is otherwise indistinguishable from a hand-typed
    handle to everything downstream of here. Order doesn't matter to any
    caller, only membership; de-duplicated so a pill that's ALSO in
    ``m.mentions`` (the common case) isn't checked twice."""
    mxids = list((content.get("m.mentions") or {}).get("user_ids") or [])
    formatted_body = content.get("formatted_body")
    if isinstance(formatted_body, str):
        for mxid in _COMMAND_PILL_MXID_RE.findall(formatted_body):
            if mxid not in mxids:
                mxids.append(mxid)
    return mxids


async def _resolve_tagged_ghost(request: Request, content: dict) -> GhostProfile | None:
    """If ``content`` names one of our own ghost users (a fediverse account
    already mirrored here) via ``m.mentions`` or a matrix.to pill in
    ``formatted_body`` -- see ``_mentioned_mxids`` -- return that ghost's
    profile. Lets ``follow``/``unfollow`` accept a tagged ghost pill the
    same way they accept a typed-out ``@user@instance.org`` handle -- without
    a redundant webfinger round-trip, since we already know the actor id
    from having ghosted them before. The reverse-direction counterpart of
    ``bridge.mentions.resolve_pill_mentions``, which does this same
    mxid-to-ghost lookup for an outgoing post's mentions. A bare, hand-typed
    Matrix ID with no pill/mention structure at all is handled separately --
    see ``_resolve_mxid_handle``."""
    config = request.app.state.config
    repository = request.app.state.repository
    ghost_prefix = f"@{config.appservice.user_prefix}"
    for mxid in _mentioned_mxids(content):
        if not mxid.startswith(ghost_prefix):
            continue  # a mention of a real Matrix user, or the bot -- not a fediverse ghost
        profile = await repository.get_ghost_profile_by_mxid(mxid)
        if profile is not None and profile.handle:
            return profile
    return None


async def _resolve_tagged_local_actor(request: Request, content: dict) -> ActorRecord | None:
    """If ``content`` names a real local Matrix user (never a ghost, never
    the bot) via ``m.mentions`` or a matrix.to pill in ``formatted_body`` --
    see ``_mentioned_mxids`` -- who has a linked fediverse profile, return
    their ``ActorRecord``. The local-user counterpart of
    ``_resolve_tagged_ghost`` -- lets ``follow``/``unfollow`` accept tagging
    a fellow bridge user directly, the same way tagging a ghost already
    works."""
    config = request.app.state.config
    repository = request.app.state.repository
    ghost_prefix = f"@{config.appservice.user_prefix}"
    for mxid in _mentioned_mxids(content):
        if is_own_bot(mxid, config) or mxid.startswith(ghost_prefix):
            continue
        record = await repository.get_local_actor_by_matrix_id(mxid)
        if record is not None:
            return record
    return None


async def _resolve_mxid_handle(request: Request, handle: str) -> tuple[str, str, ActorRecord | None] | None:
    """If ``handle`` is itself a bare Matrix ID (``@localpart:server``) --
    typed by hand with no client-recorded mention structure at all, unlike
    a pill/autocomplete mention (see ``_resolve_tagged_ghost``/
    ``_resolve_tagged_local_actor``/``_mentioned_mxids``, which cover those)
    -- resolves it the same way a tagged mention would: a ghost's own
    cached handle, or a local bridge user's own fediverse handle. Returns
    ``(remote_actor_id, display_handle, local_record)``, shaped exactly
    like ``_resolve_target_actor``'s return value -- ``local_record`` is set
    only for a local bridge user. Returns None if ``handle`` doesn't even
    look like a Matrix ID (most calls -- this is checked well before any
    webfinger attempt), or looks like one but isn't a ghost or local user we
    actually know: callers should fall through to their usual webfinger
    resolution either way, exactly as if this function didn't exist."""
    if not _MXID_RE.match(handle):
        return None
    config = request.app.state.config
    repository = request.app.state.repository
    base = config.bridge.public_base_url

    local_record = await repository.get_local_actor_by_matrix_id(handle)
    if local_record is not None:
        return (
            actor_url(base, local_record.username),
            domains.handle(local_record.username),
            local_record,
        )

    profile = await repository.get_ghost_profile_by_mxid(handle)
    if profile is not None and profile.handle:
        return profile.actor_id, profile.handle, None

    return None


async def _resolve_target_actor(
    request: Request, *, room_id: str, handle: str, content: dict, verb: str,
) -> tuple[str, str, ActorRecord | None] | None:
    """Resolves a ``block``/``unblock``/``mute``/``unmute`` command's target
    into ``(actor_id, display_handle, local_record)`` -- ``local_record`` is
    the target's own ``ActorRecord`` if they're another LOCAL bridge user,
    else ``None`` for a genuinely remote account. Same resolution order as
    ``follow``/``unfollow`` (see ``_handle_follow``'s docstring): a tagged
    ghost/local-actor mention pill, a bare Matrix ID (see
    ``_resolve_mxid_handle``), an explicit ``@user@instance.org`` handle,
    or -- with no argument at all -- whichever account's own room
    this command was run inside (a Remote User Room, or another local
    user's Profile Room). Unlike ``follow``, never requires an existing
    Remote User Room/fetches the target's actor document at all -- you can
    block/mute someone you've never otherwise interacted with, purely by
    handle. Sends its own usage notice and returns None on failure --
    callers just check for that.
    """
    config = request.app.state.config
    base = config.bridge.public_base_url
    repository = request.app.state.repository

    tagged_ghost = await _resolve_tagged_ghost(request, content)
    tagged_local = None if tagged_ghost is not None else await _resolve_tagged_local_actor(request, content)
    if tagged_local is not None:
        return actor_url(base, tagged_local.username), domains.handle(tagged_local.username), tagged_local

    if tagged_ghost is not None:
        return tagged_ghost.actor_id, tagged_ghost.handle or tagged_ghost.actor_id, None

    if handle:
        mxid_match = await _resolve_mxid_handle(request, handle)
        if mxid_match is not None:
            return mxid_match
        try:
            remote_actor_id = await resolve_remote_actor_id(request.app.state.http_client, handle)
        except WebfingerNotFoundError:
            await _notice(request, room_id, f"Couldn't find {handle} -- check the handle and try again.")
            return None
        except WebfingerUnreachableError:
            await _notice(
                request, room_id, f"Couldn't reach {handle}'s server right now -- try again in a bit."
            )
            return None
        except WebfingerError as exc:
            await _notice(request, room_id, f"Could not resolve {handle}: {exc}")
            return None
        local_username = username_from_actor_url(base, remote_actor_id)
        if local_username is not None:
            target = await repository.get_local_actor(local_username)
            if target is None:
                await _notice(request, room_id, f"{handle} doesn't look like an active profile on this bridge.")
                return None
            return remote_actor_id, domains.handle(target.username), target
        return remote_actor_id, handle, None

    remote_room_here = await repository.get_remote_actor_room_by_room_id(room_id)
    if remote_room_here is not None:
        return remote_room_here.actor_id, remote_room_here.display_name or remote_room_here.actor_id, None

    local_here = await repository.get_local_actor_by_room_id(room_id)
    if local_here is not None:
        return actor_url(base, local_here.username), domains.handle(local_here.username), local_here

    await _notice(
        request, room_id,
        f'Usage: "{_COMMAND_PREFIX}{verb} @user@instance.org", or run "{_COMMAND_PREFIX}{verb}" '
        "from inside the room representing that account.",
    )
    return None


async def _handle_follow(request: Request, *, sender: str, room_id: str, handle: str, content: dict) -> None:
    """Follow ``handle`` (``@user@instance.org``) as the sender's own linked
    actor. ``handle`` may be omitted entirely if this is run from inside
    that account's own Remote User Room -- the room itself already names
    exactly who'd otherwise have to be spelled out. A tagged ghost pill
    (``content``'s ``m.mentions``, or a matrix.to pill pasted into
    ``formatted_body`` -- see ``_mentioned_mxids``) works the same as typing
    out the handle -- see ``_resolve_tagged_ghost`` -- and takes priority
    over ``handle`` if somehow both are present, since a resolved mention is
    unambiguous where parsed text could in principle be wrong. ``handle``
    itself may ALSO be a bare Matrix ID (typed by hand, with none of that
    mention structure at all) instead of a ``@user@instance.org`` fediverse
    handle -- see ``_resolve_mxid_handle``, checked first and, on no match,
    falling through to the ordinary webfinger resolution below exactly as
    before.

    If the target turns out to be another LOCAL bridge user -- tagged
    directly (see ``_resolve_tagged_local_actor``), named by their own
    Matrix ID (see ``_resolve_mxid_handle``), or named by their own
    ``@user@ourdomain`` handle, which webfinger resolves exactly like any
    other account's -- this hands off to ``_follow_local_actor`` instead of
    the remote flow below: a ghost/Remote User Room is never appropriate
    for someone who already has a real Matrix account and Profile Room of
    their own (see ``resolve_and_invite_ghost``'s docstring for the full
    reasoning)."""
    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    http_client = request.app.state.http_client
    repository = request.app.state.repository

    tagged_ghost = await _resolve_tagged_ghost(request, content)
    tagged_local = None if tagged_ghost is not None else await _resolve_tagged_local_actor(request, content)
    if tagged_local is not None:
        await _follow_local_actor(request, sender=sender, room_id=room_id, target=tagged_local)
        return

    if tagged_ghost is not None:
        remote_actor_id = tagged_ghost.actor_id
        try:
            actor_doc = await fetch_actor(request, remote_actor_id)
        except RemoteActorFetchError as exc:
            await _notice(request, room_id, f"Could not fetch {remote_actor_id}: {exc}")
            return
        handle = tagged_ghost.handle
    elif handle.startswith(("http://", "https://")):
        # A bare AP actor URL (e.g. pasted straight from a browser --
        # https://instance.example/c/community or .../users/alice), not a
        # @user@instance.org handle at all -- skip webfinger entirely
        # (resolve_remote_actor_id requires a literal "@", so this would
        # otherwise always fail as "Expected user@domain").
        local_username = username_from_actor_url(config.bridge.public_base_url, handle)
        if local_username is not None:
            target = await repository.get_local_actor(local_username)
            if target is None:
                await _notice(request, room_id, f"{handle} doesn't look like an active profile on this bridge.")
                return
            await _follow_local_actor(request, sender=sender, room_id=room_id, target=target)
            return
        remote_actor_id = handle
        try:
            actor_doc = await fetch_actor(request, remote_actor_id)
        except RemoteActorFetchError as exc:
            await _notice(request, room_id, f"Could not fetch {handle}: {exc}")
            return
        # Nicer for notices than echoing the raw URL back -- same
        # @user@domain shape the webfinger/mxid branches below already
        # display.
        domain = urlsplit(remote_actor_id).hostname
        if domain:
            username = actor_doc.get("preferredUsername") or remote_actor_id.rstrip("/").rsplit("/", 1)[-1]
            handle = f"@{username}@{domain}"
    elif handle:
        mxid_match = await _resolve_mxid_handle(request, handle)
        if mxid_match is not None:
            remote_actor_id, handle, local_record = mxid_match
            if local_record is not None:
                await _follow_local_actor(request, sender=sender, room_id=room_id, target=local_record)
                return
            try:
                actor_doc = await fetch_actor(request, remote_actor_id)
            except RemoteActorFetchError as exc:
                await _notice(request, room_id, f"Could not fetch {remote_actor_id}: {exc}")
                return
        else:
            try:
                remote_actor_id = await resolve_remote_actor_id(http_client, handle)
            except WebfingerNotFoundError:
                await _notice(request, room_id, f"Couldn't find {handle} -- check the handle and try again.")
                return
            except WebfingerUnreachableError:
                await _notice(
                    request, room_id, f"Couldn't reach {handle}'s server right now -- try again in a bit."
                )
                return
            except WebfingerError as exc:
                await _notice(request, room_id, f"Could not resolve {handle}: {exc}")
                return
            local_username = username_from_actor_url(config.bridge.public_base_url, remote_actor_id)
            if local_username is not None:
                target = await repository.get_local_actor(local_username)
                if target is None:
                    await _notice(request, room_id, f"{handle} doesn't look like an active profile on this bridge.")
                    return
                await _follow_local_actor(request, sender=sender, room_id=room_id, target=target)
                return
            try:
                actor_doc = await fetch_actor(request, remote_actor_id)
            except RemoteActorFetchError as exc:
                await _notice(request, room_id, f"Could not resolve {handle}: {exc}")
                return
    else:
        remote_room_here = await repository.get_remote_actor_room_by_room_id(room_id)
        community_room_here = (
            await repository.get_lemmy_community_room_by_room_id(room_id) if remote_room_here is None else None
        )
        if remote_room_here is None and community_room_here is None:
            await _notice(
                request, room_id,
                f"Usage: {_COMMAND_PREFIX}follow @user@instance.org (or run this with no argument inside "
                "that account's own room)",
            )
            return
        remote_actor_id = (
            remote_room_here.actor_id if remote_room_here is not None else community_room_here.community_actor_id
        )
        try:
            actor_doc = await fetch_actor(request, remote_actor_id)
        except RemoteActorFetchError as exc:
            await _notice(request, room_id, f"Could not fetch {remote_actor_id}: {exc}")
            return
        handle = (
            remote_room_here.display_name if remote_room_here is not None else community_room_here.display_name
        ) or remote_actor_id

    # ";follow" is the one command a shadow-tier identity (first- or
    # third-party) always gets, and the primary real-world trigger for
    # minting a shadow identity in the first place -- unlike every other
    # command here, which requires an identity to already exist,
    # ensure_shadow_actor mints one on the spot if this sender doesn't
    # have one yet (gated appropriately for a third party -- see its own
    # docstring; reaching this handler at all already means the dispatch
    # gate in maybe_handle_command found them allowlisted, so None here
    # means something changed in the brief window since, not the common
    # case).
    resolution = await ensure_shadow_actor(request, sender=sender, room_id=room_id)
    actor_record = resolution.record
    if actor_record is None:
        await _notice(
            request, room_id,
            f'You need a linked profile before following anyone -- run "{_COMMAND_PREFIX}link profile" '
            "in your own room first. (Without one, a reply you send to a followed account "
            "would come from an identity the remote server has never seen.)",
        )
        return
    if resolution.created:
        await _notice(request, room_id, await shadow_created_notice(request, actor_record))

    if await repository.is_following(actor_record.username, remote_actor_id):
        # Same re-invite reasoning as _follow_local_actor's identical
        # branch: a `following` row can outlive actual room membership
        # (left the Remote User Room, was kicked, an earlier invite
        # silently failed, ...), and without this "already following" was
        # a dead end -- ";follow" refused to help, and self-service
        # recovery (";rejoin"/knocking) already covers this exact room
        # kind, so there's no reason this couldn't too.
        remote_room = await repository.get_remote_actor_room(remote_actor_id)
        if remote_room is not None:
            try:
                await invite_into_bridge_room(request.app, remote_room.room_id, sender, remote_room.ghost_user_id)
            except SynapseError as exc:
                if exc.errcode != "M_FORBIDDEN":
                    logger.warning("Could not invite %s to %s: %s", sender, remote_room.room_id, exc)
        else:
            community_room = await repository.get_lemmy_community_room(remote_actor_id)
            group_room = await repository.get_group_room(remote_actor_id) if community_room is None else None
            target_room = community_room or group_room
            if target_room is not None:
                try:
                    await invite_into_bridge_room(request.app, target_room.room_id, sender, bot_mxid)
                except SynapseError as exc:
                    if exc.errcode != "M_FORBIDDEN":
                        logger.warning("Could not invite %s to %s: %s", sender, target_room.room_id, exc)
        await _notice(request, room_id, f"You're already following {handle}.")
        return

    if config.bridge.lemmy_communities_enabled and await is_lemmy_community_actor(request, actor_doc):
        followed_room_id, follow_error = await establish_lemmy_community_follow(
            request, sender=sender, actor_record=actor_record, community_actor_id=remote_actor_id,
            actor_doc=actor_doc, handle=handle,
        )
        if follow_error is not None:
            if followed_room_id is not None:
                await _notice(
                    request, room_id,
                    f"Joined the room, but delivering the Follow to {handle} failed "
                    "(it is not retried automatically yet).",
                )
            else:
                await _notice(request, room_id, f"Could not follow {handle}: {follow_error}.")
            return
        await _notice(
            request, room_id, f"Following the Lemmy community {handle}. Posts will appear in {followed_room_id}.",
            html_message=(
                f"Following the Lemmy community {html.escape(handle)}. "
                f"Posts will appear in {room_pill_html(followed_room_id)}."
            ),
        )
        return

    if config.bridge.groups_enabled and await is_generic_group_actor(request, actor_doc):
        followed_room_id, follow_error = await establish_group_follow(
            request, sender=sender, actor_record=actor_record, group_actor_id=remote_actor_id,
            actor_doc=actor_doc, handle=handle,
        )
        if follow_error is not None:
            if followed_room_id is not None:
                await _notice(
                    request, room_id,
                    f"Joined the room, but delivering the Follow to {handle} failed "
                    "(it is not retried automatically yet).",
                )
            else:
                await _notice(request, room_id, f"Could not follow {handle}: {follow_error}.")
            return
        await _notice(
            request, room_id, f"Following the group {handle}. Messages will appear in {followed_room_id}.",
            html_message=(
                f"Following the group {html.escape(handle)}. "
                f"Messages will appear in {room_pill_html(followed_room_id)}."
            ),
        )
        return

    followed_room_id, follow_error = await _establish_remote_follow(
        request, sender=sender, actor_record=actor_record, remote_actor_id=remote_actor_id,
        actor_doc=actor_doc, handle=handle,
    )
    if follow_error is not None:
        if followed_room_id is not None:
            await _notice(
                request, room_id,
                f"Joined the room, but delivering the Follow to {handle} failed "
                "(it is not retried automatically yet).",
            )
        else:
            await _notice(request, room_id, f"Could not follow {handle}: {follow_error}.")
        return
    await _notice(
        request, room_id, f"Following {handle}. Posts will appear in {followed_room_id}.",
        html_message=f"Following {html.escape(handle)}. Posts will appear in {room_pill_html(followed_room_id)}.",
    )




async def _establish_remote_follow(
    request: Request, *, sender: str, actor_record: ActorRecord, remote_actor_id: str, actor_doc: dict, handle: str
) -> tuple[str | None, str | None]:
    """The shared core of following a REMOTE account as ``actor_record``:
    ghost + Remote User Room provisioning (or reusing + re-inviting into an
    existing one), then the signed ``Follow`` delivery -- exactly the flow
    ``;follow`` has always run, extracted verbatim so the follows-list
    import (``_handle_import_follows``) can run it once per account without
    ``;follow``'s own conversational notices.

    Returns ``(room_id, None)`` on success, ``(room_id, reason)`` when the
    room exists but the Follow delivery failed, or ``(None, reason)`` when
    nothing could be established at all. Assumes the caller has already
    checked ``is_following`` (both callers do).
    """
    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    http_client = request.app.state.http_client
    synapse = request.app.state.synapse
    repository = request.app.state.repository

    inbox = actor_doc.get("inbox")
    if not inbox:
        return None, "their account document has no inbox"

    username = actor_doc.get("preferredUsername") or remote_actor_id.rstrip("/").rsplit("/", 1)[-1]
    domain = urlsplit(remote_actor_id).hostname or handle.lstrip("@").split("@", 1)[-1]
    localpart = ghost_localpart(config.appservice.user_prefix, username, domain)
    mxid = ghost_mxid(config.appservice.user_prefix, username, domain, config.synapse.server_name)

    remote_room = await repository.get_remote_actor_room(remote_actor_id)
    if remote_room is None:
        display_name = resolve_actor_display_name(actor_doc, username)
        icon_url = extract_icon_url(actor_doc)
        # Uploaded once and reused for both the ghost's own Matrix avatar and
        # the room's avatar below, rather than uploading the same image
        # twice -- this only runs once, at room creation, so there's no
        # earlier sync to compare against; still records it into the same
        # cache _resolve_and_invite_ghost checks, so a later reply/reaction
        # from this same actor doesn't think this still needs (re-)applying.
        avatar_mxc = await fetch_and_upload_media(http_client, synapse, icon_url) if icon_url else None
        banner_url = extract_banner_url(actor_doc)
        banner_mxc = await fetch_and_upload_media(http_client, synapse, banner_url) if banner_url else None

        await ensure_ghost_user(
            synapse,
            repository,
            config,
            server_name=config.synapse.server_name,
            localpart=localpart,
            display_name=display_name,
            avatar_mxc=avatar_mxc,
        )
        await repository.record_ghost_profile(
            GhostProfile(
                actor_id=remote_actor_id, display_name=display_name, icon_url=icon_url,
                mxid=mxid, handle=f"@{username}@{domain}",
            )
        )
        # A person a domain bot invites (bridge.inviting) is invited once the room exists.
        invite_now, invite_later = await creation_invites(request.app, mxid, [sender])
        new_room_id = await synapse.create_room(
            as_user_id=mxid,
            name=display_name or f"{username}@{domain}",
            topic=await bio_topic_content(
                request.app.state.http_client, request.app.state.synapse, request.app.state.repository,
                request.app.state.config, actor_doc, f"Fediverse posts from {username}@{domain}",
            ),
            # The bot is invited into every Remote User Room too (not just
            # its own ghost), so bridge commands work from inside it without
            # needing the bot to already be a member for some other reason
            # -- and made admin there too (not just the ghost), so it can
            # always assist with re-inviting people later.
            invite=[*invite_now, bot_mxid],
            avatar_mxc=avatar_mxc,
            room_type=_SOCIAL_PROFILE_ROOM_TYPE,
            **await room_creation_join_kwargs(synapse, repository, config, base_join_rule=_KNOCK_JOIN_RULE),
            # bot_mxid kept at the same level as the ghost creator,
            # regardless of room version -- see SynapseClient.create_room's
            # own additional_creators docstring for how it handles pre-v12
            # vs v12+ differently under the hood. events'
            # SOCIAL_PROFILE_USER_ID_STATE_TYPE override matches
            # _handle_create_profile's identical reasoning -- redundant
            # with mxid already being this room's creator, but set anyway
            # for a client checking the state event itself rather than
            # falling back to m.room.create.
            additional_creators=[bot_mxid],
            power_level_content_override=creation_power_override(config.bridge.ghost_room_invite_level, {
                "events": {SOCIAL_PROFILE_USER_ID_STATE_TYPE: SOCIAL_PROFILE_USER_ID_POWER_LEVEL},
            }),
        )
        remote_room = RemoteActorRoom(
            actor_id=remote_actor_id,
            room_id=new_room_id,
            ghost_user_id=mxid,
            inbox_url=inbox,
            display_name=display_name,
            icon_url=icon_url,
            banner_url=banner_url,
            # This branch only ever runs when nobody on the server has
            # followed this actor before (see get_remote_actor_room's None
            # check above) -- flags the room for a one-time auto-backfill
            # the moment the follower actually joins it (bridge.membership's
            # maybe_handle_join), same mechanism as ";backfill". Never set
            # True anywhere else a RemoteActorRoom gets (re-)registered
            # (room replace, mention-triggered import, ...), since those
            # aren't "the first ever follow" -- see mark_backfill_pending_done.
            pending_backfill=True,
        )
        await repository.register_remote_actor_room(remote_room)
        await _send_bridge_info(
            request, room_id=new_room_id, actor_id=remote_actor_id,
            as_user_id=mxid,
        )
        await _sync_remote_room_history_visibility(request, room_id=new_room_id)
        await _set_ghost_profile_room(request, mxid=mxid, room_id=new_room_id)
        await set_ghost_connections(
            request, mxid=mxid, room_id=new_room_id, handle=handle, profile_url=extract_actor_url(actor_doc),
        )
        await _set_profile_user_id(request, room_id=new_room_id, matrix_user_id=mxid, as_user_id=mxid)
        if banner_mxc:
            await _set_ghost_room_banner(request, room_id=new_room_id, ghost_user_id=mxid, banner_mxc=banner_mxc)
        await invite_after_creation(request.app, new_room_id, invite_later, mxid)
    else:
        try:
            await invite_into_bridge_room(request.app, remote_room.room_id, sender, remote_room.ghost_user_id)
        except SynapseError as exc:
            if exc.errcode != "M_FORBIDDEN":
                logger.warning("Could not invite %s to %s: %s", sender, remote_room.room_id, exc)

    followed = await _ensure_following(
        request, actor_record=actor_record, remote_actor_id=remote_actor_id, remote_room=remote_room
    )
    if not followed:
        return remote_room.room_id, "delivering the Follow to their server failed"
    return remote_room.room_id, None


async def _follow_local_actor(
    request: Request, *, sender: str, room_id: str, target: ActorRecord, quiet: bool = False
) -> str | None:
    """Follow another LOCAL bridge user -- entirely in-process, never over
    HTTP: both identities are already fully known here, so there's no
    reason to round-trip a signed Follow/Accept out to our own server and
    back. Invites the sender straight into ``target``'s own, already-
    existing Profile Room -- never a ghost, never a fabricated Remote User
    Room for someone who already has a real Matrix account and room (see
    ``resolve_and_invite_ghost``'s docstring). Records the relationship
    both ways (following/follower) and notifies ``target`` via DM, the same
    as a genuinely remote follow would via ``bridge.inbox_dispatch``'s
    ``_announce_new_follower``. Already-following re-invites too (see that
    branch's own comment) rather than being a silent no-op, so a follow
    that survived leaving/losing access to the room isn't a dead end."""
    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    repository = request.app.state.repository
    base = config.bridge.public_base_url

    actor_record = await resolve_acting_identity(request, sender=sender, room_id=room_id)
    if actor_record is None:
        if not quiet:
            await _notice(
                request, room_id,
                f'You need a linked profile before following anyone -- run "{_COMMAND_PREFIX}link profile" '
                "in your own room first.",
            )
        return "you have no linked profile"

    handle = domains.handle(target.username)
    if actor_record.username == target.username:
        if not quiet:
            await _notice(request, room_id, "You can't follow yourself.")
        return "you can't follow yourself"

    target_actor_id = actor_url(base, target.username)
    if await repository.is_following(actor_record.username, target_actor_id):
        # Re-invite even here, best-effort -- confirmed live 2026-07-28: a
        # `following` row can outlive actual room membership (e.g. leaving
        # a local-followed Profile Room doesn't clear it the way leaving a
        # Remote User Room does -- there's no per-room unfollow trigger for
        # a room that isn't one, see bridge.membership.maybe_handle_leave),
        # and without this, "already following" was a permanent dead end:
        # `;follow` refused to do anything, and there was no other
        # self-service way back in (";rejoin"/knock auto-accept only cover
        # your OWN Profile Room or a Remote User Room, never someone
        # else's Profile Room you merely follow).
        if target.room_id:
            try:
                await invite_into_bridge_room(request.app, target.room_id, sender, bot_mxid)
            except SynapseError as exc:
                if exc.errcode != "M_FORBIDDEN":
                    logger.warning("Could not invite %s to %s: %s", sender, target.room_id, exc)
        if not quiet:
            await _notice(request, room_id, f"You're already following {handle}.")
        return None  # already following -- success as far as any caller cares

    if not target.room_id:
        if not quiet:
            await _notice(request, room_id, f"{handle} doesn't currently have a linked room to invite you into.")
        return "they don't currently have a linked room"

    try:
        await invite_into_bridge_room(request.app, target.room_id, sender, bot_mxid)
    except SynapseError as exc:
        if exc.errcode != "M_FORBIDDEN":
            logger.warning("Could not invite %s to %s: %s", sender, target.room_id, exc)

    await repository.add_following(actor_record.username, target_actor_id)
    await repository.add_follower(target.username, actor_url(base, actor_record.username))

    follower_handle = domains.handle(actor_record.username)
    actor_html = await notification_actor_html(request, mxid=sender, handle=follower_handle)
    await notify_user(
        request,
        matrix_user_id=target.matrix_user_id,
        content={
            "msgtype": "m.text",
            "body": f"\U0001F464 {follower_handle} is now following you.",
            "format": "org.matrix.custom.html",
            "formatted_body": f"<p>\U0001F464 {actor_html} is now following you.</p>",
        },
        kind="notify_follows",
    )
    if not quiet:
        await _notice(
            request, room_id, f"Following {handle}. You've been invited to {target.room_id}.",
            html_message=f"Following {html.escape(handle)}. You've been invited to {room_pill_html(target.room_id)}.",
        )
    return None


async def _ensure_following(
    request: Request, *, actor_record: ActorRecord, remote_actor_id: str, remote_room: RemoteActorRoom
) -> bool:
    """Deliver a signed ``Follow`` from ``actor_record`` to ``remote_actor_id``
    if not already following, recording it on success. Returns whether
    ``actor_record`` now (or already did) follow ``remote_actor_id``.

    The ``follow`` command's own helper -- deliberately NOT reused by
    ``rejoin`` or knock-acceptance (``bridge.membership.maybe_handle_knock``)
    even though both also invite someone into a Remote User Room: getting
    into a room should never have the side effect of following its account,
    only actually running ``follow`` should."""
    repository = request.app.state.repository
    if await repository.is_following(actor_record.username, remote_actor_id):
        return True

    config = request.app.state.config
    base = config.bridge.public_base_url
    follow_activity = Activity(
        id=f"{actor_url(base, actor_record.username)}/follows/{uuid.uuid4().hex}",
        type="Follow",
        actor=actor_url(base, actor_record.username),
        object=remote_actor_id,
    )
    try:
        await deliver_activity(
            request.app.state.http_client,
            inbox_url=remote_room.inbox_url,
            activity=follow_activity.to_dict(),
            key_id=main_key_id(base, actor_record.username),
            private_key_pem=actor_record.private_key_pem,
        )
    except DeliveryError as exc:
        logger.warning("Follow delivery failed for %s -> %s: %s", actor_record.username, remote_actor_id, exc)
        return False

    # Recorded as soon as delivery succeeds, not on receiving a formal Accept
    # back: plenty of real-world software (locked accounts pending manual
    # approval aside) never sends one for an open account and just starts
    # delivering posts directly, which we'd otherwise silently drop forever
    # waiting for an Accept that isn't coming. `_handle_accept` still exists
    # and calling this again there is a harmless no-op if one does arrive.
    await repository.add_following(actor_record.username, remote_actor_id)
    return True


class GuildJoinError(Exception):
    """Raised by ``send_guild_join_follow`` for any reason a guild join
    couldn't even be sent -- carries a human-readable ``notice`` (same
    convention as ``_BackfillSourceError``), left to the caller to decide
    how to surface: a direct command reply for ``;joinguild``, vs. a
    best-effort log + DM for an auto-triggered join (see
    ``bridge.membership``)."""

    def __init__(self, notice: str) -> None:
        super().__init__(notice)
        self.notice = notice


async def send_guild_join_follow(
    request: Request, *, actor_record: ActorRecord, code: str, domain: str,
) -> tuple[str, str]:
    """Resolves ``CODE@domain`` (the bare form, not the ``invite:CODE@domain``
    WebFinger resource string itself -- see ``resolve_invite_code``) to a
    real Shoot guild, sends the FEP-bebd join ``Follow`` signed as
    ``actor_record``, and records it as pending. Returns ``(guild_actor_id,
    guild_name)`` once the Follow has actually been sent -- NOT once the
    guild has actually accepted; that arrives later over the inbox (see
    ``bridge.inbox_dispatch``'s ``_handle_accept``/``_handle_reject``).
    Raises ``GuildJoinError`` for any reason it couldn't even be sent (bad/
    unreachable invite code, a guild we're already a member of, a
    delivery failure, ...) -- never partially completes: the
    ``pending_guild_follows`` row is rolled back on any failure after it's
    recorded. Shared by ``;joinguild`` (``_handle_joinguild``) and the
    auto-join-on-room-join path (``bridge.membership``)."""
    config = request.app.state.config
    repository = request.app.state.repository
    base = config.bridge.public_base_url

    try:
        invite_code_doc, qualified_mention = await resolve_invite_code(request, code, domain)
    except WebfingerNotFoundError:
        raise GuildJoinError(f"That invite code wasn't found on {domain} -- check it and try again.") from None
    except WebfingerUnreachableError:
        raise GuildJoinError(f"Couldn't reach {domain} right now -- try again in a bit.") from None
    except WebfingerError as exc:
        raise GuildJoinError(f"Could not resolve that invite code: {exc}") from exc

    guild_actor_id = invite_code_doc.get("attributedTo")
    # Confirmed live 2026-07-14: Shoot's own InviteCode embeds the full
    # guild actor object here rather than a bare IRI -- same
    # embedded-object-or-bare-IRI ambiguity Activity.from_dict already
    # normalizes for `actor`, just missed here on the first pass.
    if isinstance(guild_actor_id, dict):
        guild_actor_id = guild_actor_id.get("id")
    if not guild_actor_id:
        raise GuildJoinError("That invite code's own object is missing required fields.")

    # Per-USER, not is_guild_member's whole-bridge "has ANYONE joined"
    # check (correct for its own actual callers -- see that method's own
    # docstring -- but wrong here): each local user needs their OWN real
    # Follow accepted by the guild for Shoot to recognize THEM specifically
    # as a member, same as any other federated action -- one person's
    # Follow doesn't vouch for a second, unrelated local actor. Confirmed
    # live 2026-08-25: this gate used to check is_guild_member instead,
    # meaning only the very first local user to ever ;joinguild a given
    # guild got a real Follow at all -- everyone else joining the same
    # guild's Space/Channels afterward had messages signed and delivered
    # (bridge.channel_bridge.maybe_distribute_channel_message has no
    # per-user membership check of its own either) to a guild that had
    # never actually accepted a Follow from them.
    if await repository.get_guild_membership(actor_record.username, guild_actor_id) is not None:
        raise GuildJoinError("You've already joined that guild.")

    try:
        guild_doc = await fetch_actor(request, guild_actor_id)
    except RemoteActorFetchError as exc:
        raise GuildJoinError(f"Could not fetch the guild's own actor document: {exc}") from exc
    guild_inbox = guild_doc.get("inbox")
    if not guild_inbox:
        raise GuildJoinError("The guild's own actor document has no inbox.")

    follow_id = f"{actor_url(base, actor_record.username)}/follows/{uuid.uuid4().hex}"
    follow_activity = Activity(
        id=follow_id,
        type="Follow",
        actor=actor_url(base, actor_record.username),
        object=guild_actor_id,
        instrument=qualified_mention,
    )

    # Recorded BEFORE delivery, not after -- confirmed live 2026-07-14:
    # Shoot's own FollowActivityHandler processes the join and sends its
    # Accept back to us SYNCHRONOUSLY, inside the same request our
    # deliver_activity POST is still waiting on -- their Accept can reach
    # our inbox and finish processing before our own delivery call even
    # returns. Recording the pending row only after delivery "succeeded"
    # lost that race every time: _handle_accept found no row yet, fell
    # through to the generic (no-op-for-guilds) path, and by the time this
    # function got around to recording it, the Accept had already come and
    # gone. Rolled back below if delivery turns out to have failed after all.
    await repository.record_pending_guild_follow(
        PendingGuildFollow(
            follow_id=follow_id, guild_actor_id=guild_actor_id, username=actor_record.username,
            matrix_user_id=actor_record.matrix_user_id, invite_code=code, created_at=time.time(),
        )
    )
    try:
        await deliver_activity(
            request.app.state.http_client,
            inbox_url=guild_inbox,
            activity=follow_activity.to_dict(),
            key_id=main_key_id(base, actor_record.username),
            private_key_pem=actor_record.private_key_pem,
        )
    except DeliveryError as exc:
        await repository.remove_pending_guild_follow(follow_id)
        raise GuildJoinError(f"Could not send the join request: {exc}") from exc

    guild_name = guild_doc.get("name") or guild_doc.get("preferredUsername") or domain
    return guild_actor_id, guild_name


async def _handle_joinguild(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """Join a Shoot guild (an ``Organization`` actor) using an invite code,
    per FEP-bebd. ``argument`` is ``CODE@guild.example.com``.

    Unlike ``;follow``, this can't resolve synchronously: the guild's
    ``Accept``/``Reject`` arrives later over the inbox, so this only ever
    sends the join request and records it as pending -- the notice
    deliberately doesn't say "Joined", since the invite code might turn
    out to be invalid/expired. See ``send_guild_join_follow`` for the
    actual mechanics, shared with the auto-join-on-room-join path.

    Resolves the code itself first (duplicating a little of
    ``send_guild_join_follow``'s own resolution -- cheap, and only on this
    already-a-member path, not the common case) rather than calling
    straight into it, so an ALREADY-a-real-member sender can be re-invited
    to the guild's Space instead of just told "already joined" and left
    stuck outside it. Confirmed live 2026-08-27: leaving a guild's Space is
    a purely local Matrix action that never touches the real ActivityPub
    Follow at all, so ``get_guild_membership`` (and therefore
    ``send_guild_join_follow``'s own gate) stays truthy forever after --
    with nothing anywhere re-inviting them back in, ``;joinguild`` with a
    perfectly good fresh code was a permanent dead end for anyone who'd
    left."""
    repository = request.app.state.repository

    argument = argument.strip()
    if "@" not in argument:
        await _notice(
            request, room_id, f"Usage: {_COMMAND_PREFIX}joinguild CODE@guild.example.com",
        )
        return
    code, domain = argument.split("@", 1)
    code = code.removeprefix("invite:")

    actor_record = await resolve_acting_identity(request, sender=sender, room_id=room_id)
    if actor_record is None:
        await _notice(
            request, room_id,
            f'You need a linked profile before joining a guild -- run "{_COMMAND_PREFIX}link profile" '
            "in your own room first.",
        )
        return

    try:
        invite_code_doc, _qualified_mention = await resolve_invite_code(request, code, domain)
    except WebfingerNotFoundError:
        await _notice(request, room_id, f"That invite code wasn't found on {domain} -- check it and try again.")
        return
    except WebfingerUnreachableError:
        await _notice(request, room_id, f"Couldn't reach {domain} right now -- try again in a bit.")
        return
    except WebfingerError as exc:
        await _notice(request, room_id, f"Could not resolve that invite code: {exc}")
        return

    guild_actor_id = invite_code_doc.get("attributedTo")
    if isinstance(guild_actor_id, dict):
        guild_actor_id = guild_actor_id.get("id")
    if not guild_actor_id:
        await _notice(request, room_id, "That invite code's own object is missing required fields.")
        return

    if await repository.get_guild_membership(actor_record.username, guild_actor_id) is not None:
        await _reinvite_to_guild_space(request, guild_actor_id=guild_actor_id, matrix_user_id=sender, room_id=room_id)
        return

    try:
        _guild_actor_id, guild_name = await send_guild_join_follow(
            request, actor_record=actor_record, code=code, domain=domain,
        )
    except GuildJoinError as exc:
        await _notice(request, room_id, exc.notice)
        return

    await _notice(
        request, room_id, f"Join request sent to {guild_name} -- you'll be notified once it's confirmed.",
    )


async def _reinvite_to_guild_space(request: Request, *, guild_actor_id: str, matrix_user_id: str, room_id: str) -> None:
    """Re-invites ``matrix_user_id`` to ``guild_actor_id``'s Matrix Space --
    the recovery path for ``;handle_joinguild``'s already-a-member branch
    above. Channel rooms don't need their own re-invite: they're MSC3083
    RESTRICTED to the Space (see ``bridge.channel_bridge.ensure_channel_room``),
    so any current Space member can join one freely on their own once back
    in the Space."""
    repository = request.app.state.repository
    config = request.app.state.config

    space_room_id = await repository.get_guild_space(guild_actor_id)
    if space_room_id is None:
        await _notice(
            request, room_id,
            "You're already a member of that guild, but it has no Matrix Space on record -- "
            "something's gone wrong; contact a Matrix server admin.",
        )
        return

    try:
        await invite_into_bridge_room(request.app, space_room_id, matrix_user_id, _bot_mxid(config))
    except SynapseError as exc:
        await _notice(
            request, room_id, f"You're already a member of that guild, but couldn't re-invite you to its Space: {exc}",
        )
        return

    await _notice(
        request, room_id,
        "You're already a member of that guild -- you've been re-invited to its Space. Channel rooms "
        "there can be joined freely once you're back in.",
        html_message=(
            "You're already a member of that guild -- you've been re-invited to its "
            f"{room_pill_html(space_room_id)}. Channel rooms there can be joined freely once you're back in."
        ),
    )


async def _execute_leave_guild(
    request: Request, *, actor_record: ActorRecord, guild_actor_id: str,
) -> tuple[bool, str]:
    """Core of ``;leaveguild``: sends a real ``Undo(Follow)`` (the spec-
    correct way to leave, so a server that DOES handle it properly stops
    treating us as a member) and drops this bridge's own local membership
    tracking. Shared by the room-scoped ``;leaveguild`` command below
    (which resolves ``guild_actor_id`` from the Channel room it's run in)
    and the widget's own Guilds list (``widget_leave_guild``), which
    already has ``guild_actor_id`` directly off the membership list it's
    rendering and has no Channel room to resolve it from at all.

    Only the local side actually takes effect right now: confirmed live
    2026-07-14 by reading Shoot's own ``Undo`` handler
    (``src/util/activitypub/inbox/handlers/undo.ts``) -- it validates the
    undone object is Follow-shaped and then does nothing else at all
    (a literal ``// TODO: undo the follow`` with no implementation below
    it), so Shoot itself never actually removes the membership, its cached
    (possibly avatar-less -- see ``bridge.channel_bridge``'s own docstring
    on why a stale cache can get permanently stuck) ``User``/``Member``
    row, or anything else. This still sends the Undo (it's free, and
    correct behavior for any OTHER implementation that DOES honor it) and
    still drops OUR OWN tracking regardless -- ``;joinguild`` on a NEW
    guild is unaffected by any of this either way, since it's keyed
    entirely by that guild's own distinct ``guild_actor_id``.

    Returns ``(ok, message)`` -- ``message`` is the same notice text
    either caller shows verbatim."""
    repository = request.app.state.repository
    config = request.app.state.config
    base = config.bridge.public_base_url
    own_actor_id = actor_url(base, actor_record.username)

    try:
        guild_doc = await fetch_actor(request, guild_actor_id)
    except RemoteActorFetchError as exc:
        return False, f"Could not fetch the guild's own actor document: {exc}"

    guild_inbox = guild_doc.get("inbox")
    if guild_inbox:
        undo_activity = Activity(
            id=f"{own_actor_id}/undos/{uuid.uuid4().hex}",
            type="Undo",
            actor=own_actor_id,
            object={"type": "Follow", "actor": own_actor_id, "object": guild_actor_id},
        )
        try:
            await deliver_activity(
                request.app.state.http_client,
                inbox_url=guild_inbox,
                activity=undo_activity.to_dict(),
                key_id=main_key_id(base, actor_record.username),
                private_key_pem=actor_record.private_key_pem,
            )
        except DeliveryError as exc:
            logger.warning("Failed to deliver guild-leave Undo(Follow) to %s: %s", guild_inbox, exc)

    await repository.remove_guild_membership(actor_record.username, guild_actor_id)
    guild_name = guild_doc.get("name") or guild_doc.get("preferredUsername") or guild_actor_id
    return True, (
        f"Left {guild_name} on this bridge's own side. Its Space and Channel rooms are untouched -- "
        f'leave them yourself in Matrix if you don\'t want them anymore. Note: Shoot itself doesn\'t '
        f"actually process guild-leave yet, so it will still list you as a member there regardless."
    )


async def _handle_leaveguild(request: Request, *, sender: str, room_id: str) -> None:
    """``;leaveguild``, run inside one of that guild's own Channel rooms
    -- see ``_execute_leave_guild`` for the actual mechanics, shared with
    the widget's own Guilds list."""
    repository = request.app.state.repository
    channel_room = await repository.get_channel_room_by_room_id(room_id)
    if channel_room is None:
        await _notice(
            request, room_id, f'"{_COMMAND_PREFIX}leaveguild" only works inside one of that guild\'s own Channel rooms.',
        )
        return

    actor_record = await resolve_acting_identity(request, sender=sender, room_id=room_id)
    if actor_record is None:
        await _notice(
            request, room_id,
            f'You need a linked profile before leaving a guild -- run "{_COMMAND_PREFIX}link profile" '
            "in your own room first.",
        )
        return

    _ok, message = await _execute_leave_guild(request, actor_record=actor_record, guild_actor_id=channel_room.guild_actor_id)
    await _notice(request, room_id, message)


async def widget_list_guilds(request: Request, *, matrix_user_id: str) -> list[dict]:
    """Every guild any of this Matrix user's OWN local identities has
    joined -- the widget's Guilds list. Guild membership is tracked per
    local-actor username (``GuildMembership``), not per Matrix user
    directly, since ``;joinguild`` runs as whichever identity is active
    in the room it's run from -- so this checks every identity this
    account has, not just the currently-active one, the same multi-
    identity awareness the widget's own Identity tab already has.
    De-duplicated by guild (the same guild joined under two different
    identities only ever shows up once, attributed to whichever identity
    this happens to see first)."""
    repository = request.app.state.repository
    identities = await repository.list_local_actors_by_matrix_id(matrix_user_id)
    seen: set[str] = set()
    guilds: list[dict] = []
    for identity in identities:
        for membership in await repository.list_guild_memberships(identity.username):
            if membership.guild_actor_id in seen:
                continue
            seen.add(membership.guild_actor_id)
            try:
                guild_doc = await fetch_actor(request, membership.guild_actor_id)
            except RemoteActorFetchError:
                guild_doc = {}
            space_room_id = await repository.get_guild_space(membership.guild_actor_id)
            guilds.append({
                "guild_actor_id": membership.guild_actor_id,
                "name": guild_doc.get("name") or guild_doc.get("preferredUsername") or membership.guild_actor_id,
                "icon_url": extract_icon_url(guild_doc),
                "space_room_id": space_room_id,
                "joined_as": identity.username,
            })
    guilds.sort(key=lambda g: g["name"].lower())
    return guilds


async def widget_leave_guild(request: Request, *, matrix_user_id: str, guild_actor_id: str) -> tuple[bool, str]:
    """Leaves a guild from the widget's own Guilds list -- same mechanics
    as ``;leaveguild`` (``_execute_leave_guild``), just resolved directly
    from ``guild_actor_id`` (already known from the membership list the
    widget is rendering) instead of requiring a Channel room of that
    guild to run the command from, which the Guilds list has no reason to
    be embedded in."""
    repository = request.app.state.repository
    identities = await repository.list_local_actors_by_matrix_id(matrix_user_id)
    actor_record = None
    for identity in identities:
        if await repository.get_guild_membership(identity.username, guild_actor_id) is not None:
            actor_record = identity
            break
    if actor_record is None:
        return False, "You're not a member of that guild."
    return await _execute_leave_guild(request, actor_record=actor_record, guild_actor_id=guild_actor_id)


async def _handle_unfollow(request: Request, *, sender: str, room_id: str, handle: str, content: dict) -> None:
    """Kicks the sender from the Remote User Room representing ``handle`` (or
    the current room, if run from inside it without an argument). The actual
    unfollow -- a signed ``Undo(Follow)``, and dropping the following
    relationship -- happens in ``bridge.membership`` when it sees the
    resulting membership-leave event, the same as if the sender had simply
    left the room themselves; this command is just a kick that triggers it,
    to avoid duplicating that logic here. A tagged ghost pill (``content``'s
    ``m.mentions``) works the same as typing out the handle -- see
    ``_resolve_tagged_ghost``.

    If the target is another LOCAL bridge user instead -- tagged directly,
    or named by their own ``@user@ourdomain`` handle -- hands off to
    ``_unfollow_local_actor``: there's no Remote User Room to kick anyone
    from (a local user's Profile Room is a real room they own, with
    ordinary Matrix membership the bridge has no business forcibly
    changing), just the following/follower bookkeeping to undo."""
    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    repository = request.app.state.repository

    tagged_ghost = await _resolve_tagged_ghost(request, content)
    tagged_local = None if tagged_ghost is not None else await _resolve_tagged_local_actor(request, content)
    if tagged_local is not None:
        await _unfollow_local_actor(request, sender=sender, room_id=room_id, target=tagged_local)
        return

    if tagged_ghost is not None:
        remote_room = await repository.get_remote_actor_room(tagged_ghost.actor_id)
    elif handle:
        mxid_match = await _resolve_mxid_handle(request, handle)
        if mxid_match is not None:
            remote_actor_id, handle, local_record = mxid_match
            if local_record is not None:
                await _unfollow_local_actor(request, sender=sender, room_id=room_id, target=local_record)
                return
            remote_room = await repository.get_remote_actor_room(remote_actor_id)
        else:
            try:
                remote_actor_id = await resolve_remote_actor_id(request.app.state.http_client, handle)
            except WebfingerNotFoundError:
                await _notice(request, room_id, f"Couldn't find {handle} -- check the handle and try again.")
                return
            except WebfingerUnreachableError:
                await _notice(
                    request, room_id, f"Couldn't reach {handle}'s server right now -- try again in a bit."
                )
                return
            except WebfingerError as exc:
                await _notice(request, room_id, f"Could not resolve {handle}: {exc}")
                return
            local_username = username_from_actor_url(config.bridge.public_base_url, remote_actor_id)
            if local_username is not None:
                target = await repository.get_local_actor(local_username)
                if target is None:
                    await _notice(request, room_id, f"{handle} doesn't look like an active profile on this bridge.")
                    return
                await _unfollow_local_actor(request, sender=sender, room_id=room_id, target=target)
                return
            remote_room = await repository.get_remote_actor_room(remote_actor_id)
    else:
        remote_room = await repository.get_remote_actor_room_by_room_id(room_id)

    if remote_room is None:
        await _notice(
            request, room_id,
            f'Usage: "{_COMMAND_PREFIX}unfollow @user@instance.org", or run "{_COMMAND_PREFIX}unfollow" '
            "from inside the room representing that account.",
        )
        return

    try:
        await request.app.state.synapse.kick_user(
            remote_room.room_id, sender, as_user_id=bot_mxid, reason="Unfollowed via bridge command"
        )
    except SynapseError as exc:
        logger.warning("Could not kick %s from %s: %s", sender, remote_room.room_id, exc)
        await _notice(request, room_id, "Could not remove you from that room -- are you actually a member of it?")
        return

    if room_id != remote_room.room_id:
        await _notice(
            request, room_id, f"Unfollowed and removed you from {remote_room.room_id}.",
            html_message=f"Unfollowed and removed you from {room_pill_html(remote_room.room_id)}.",
        )

    # The kick above is what actually drives the unfollow (see this
    # function's own docstring -- bridge.membership sees the resulting
    # leave and does the real bookkeeping/Undo(Follow) from there), so this
    # is safe to send right away rather than waiting on that to happen.
    # See _handle_list_following's identical fix/reasoning -- not derived
    # from remote_room.actor_id's own URL, which isn't always the real
    # localpart.
    remote_actual_handle, _display_name, _mxid = await resolve_actor_matrix_identity(request, remote_room.actor_id)
    remote_handle = remote_room.display_name or remote_actual_handle
    unfollowed_pill = await notification_actor_html(
        request, mxid=remote_room.ghost_user_id, handle=remote_actual_handle, display_name=remote_room.display_name,
    )
    await notify_user(
        request,
        matrix_user_id=sender,
        content={
            "msgtype": "m.text",
            "body": f"Successfully unfollowed {remote_handle}",
            "format": "org.matrix.custom.html",
            "formatted_body": f"<p>Successfully unfollowed {unfollowed_pill}</p>",
        },
    )


async def _unfollow_local_actor(request: Request, *, sender: str, room_id: str, target: ActorRecord) -> None:
    """Unfollow another LOCAL bridge user -- pure following/follower
    bookkeeping, entirely in-process (the follow itself never touched HTTP
    either, see ``_follow_local_actor``, so there's no ``Undo(Follow)`` to
    send). Deliberately does NOT kick the sender from ``target``'s Profile
    Room: unlike a Remote User Room (which exists solely to mirror one
    account and which leaving IS the unfollow signal), a local user's
    Profile Room is a real room they own that may have other members for
    reasons having nothing to do with this bridge -- removing someone from
    it as a side effect of an unrelated command would be well outside what
    this bridge has any business doing."""
    repository = request.app.state.repository
    config = request.app.state.config
    base = config.bridge.public_base_url

    actor_record = await resolve_acting_identity(request, sender=sender, room_id=room_id)
    handle = domains.handle(target.username)
    if actor_record is None:
        await _notice(request, room_id, f"You're not following {handle}.")
        return

    target_actor_id = actor_url(base, target.username)
    if not await repository.is_following(actor_record.username, target_actor_id):
        await _notice(request, room_id, f"You're not following {handle}.")
        return

    await repository.remove_following(actor_record.username, target_actor_id)
    await repository.remove_follower(target.username, actor_url(base, actor_record.username))
    await _notice(
        request, room_id,
        f"Unfollowed {handle}. You're still in {target.room_id} if you were invited there -- "
        "leave it yourself if you'd like to.",
        html_message=(
            f"Unfollowed {html.escape(handle)}. You're still in {room_pill_html(target.room_id)} "
            "if you were invited there -- leave it yourself if you'd like to."
        ),
    )

    unfollowed_pill = await notification_actor_html(request, mxid=target.matrix_user_id, handle=handle)
    await notify_user(
        request,
        matrix_user_id=sender,
        content={
            "msgtype": "m.text",
            "body": f"Successfully unfollowed {handle}",
            "format": "org.matrix.custom.html",
            "formatted_body": f"<p>Successfully unfollowed {unfollowed_pill}</p>",
        },
    )


async def _handle_list_following(request: Request, *, sender: str, room_id: str) -> None:
    """List every fediverse account the sender's own linked actor follows,
    each with a matrix.to link to the Remote User Room mirroring it (if any
    -- following and having a room for someone are tracked separately, so
    it's a best-effort lookup, not guaranteed)."""
    repository = request.app.state.repository
    actor_record = await resolve_acting_identity(request, sender=sender, room_id=room_id)
    if actor_record is None:
        await _notice(request, room_id, "You don't have a linked profile, so you're not following anyone.")
        return

    following = await repository.list_following(actor_record.username)
    if not following:
        await _notice(request, room_id, "You're not following anyone yet.")
        return

    lines = []
    html_lines = []
    for actor_id in sorted(following):
        remote_room = await repository.get_remote_actor_room(actor_id)
        # NOT derived from actor_id's own URL (its last path segment is
        # only the real localpart for software that happens to use it that
        # way -- e.g. Smithereen actor IDs end in an opaque numeric id
        # instead, confirmed live 2026-09-30: "@1@friends.grishka.me"
        # shown instead of the real "@grishka@friends.grishka.me").
        # resolve_actor_matrix_identity already resolves this correctly
        # everywhere else (the ghost profile's own handle, set at
        # provisioning time from the actor document's real
        # preferredUsername) -- this just hadn't been using it.
        handle, _display_name, _mxid = await resolve_actor_matrix_identity(request, actor_id)
        label = f"{remote_room.display_name} ({handle})" if remote_room and remote_room.display_name else handle
        html_label = html.escape(label)
        if remote_room is not None:
            label += f" -- {matrix_to_room_link(remote_room.room_id)}"
            html_label += f" -- {room_pill_html(remote_room.room_id)}"
        lines.append(f"- {label}")
        html_lines.append(f"- {html_label}")

    await _notice(
        request, room_id, f"Following {len(following)} account(s):\n" + "\n".join(lines),
        html_message=(
            f"<p>Following {len(following)} account(s):</p><p>" + "<br>".join(html_lines) + "</p>"
        ),
    )


def _format_identity_lines(
    identities: list[ActorRecord], *, active_username: str | None, domain: str
) -> list[str]:
    """Numbered ``1. handle@domain (active)`` lines for ``identities``
    (already ordered by ``created_at`` -- see
    ``ActorRepository.list_local_actors_by_matrix_id``), the one shared
    rendering ``;id list``, the disambiguation notice in
    ``;create channel``/``;create community``, and ``;delete profile``/
    ``;unlink profile`` all reuse, so a user only ever has to learn one
    numbering convention for "which of my identities is this." This is a
    deliberately new (numbered, not dash-bulleted) list style for this
    codebase -- see the design note in the multi-identity plan for why."""
    lines = []
    for index, identity in enumerate(identities, start=1):
        marker = " (active)" if identity.username == active_username else ""
        lines.append(f"{index}. {domains.handle(identity.username, at=False)}{marker}")
    return lines


def _resolve_identity_selector(identities: list[ActorRecord], token: str) -> ActorRecord | None:
    """``token`` as either a 1-based index into ``identities`` (same
    ordering/numbering as ``_format_identity_lines``) or a username,
    matched case-insensitively. ``None`` if it matches neither."""
    token = token.strip()
    if not token:
        return None
    if token.isdigit():
        index = int(token)
        if 1 <= index <= len(identities):
            return identities[index - 1]
        return None
    lowered = token.lower()
    for identity in identities:
        if identity.username.lower() == lowered:
            return identity
    return None


async def _handle_id(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """``;id`` / ``;id list``: lists every ActivityPub identity ``sender``
    owns (numbered, marking which is Active -- see
    ``_format_identity_lines``). ``;id <number|id>``: switches Active to
    that identity (``_resolve_identity_selector``).

    Works, and shows a useful (if always one-line) answer, even when
    ``bridge.custom_identities_enabled`` is off or sender has exactly one
    identity -- no reason to hide the command just because there's nothing
    to switch between yet."""
    repository = request.app.state.repository
    config = request.app.state.config
    identities = await repository.list_local_actors_by_matrix_id(sender)
    if not identities:
        await _notice(
            request, room_id,
            f'You don\'t have a linked identity yet -- run "{_COMMAND_PREFIX}create profile" first.',
        )
        return

    arg = argument.strip()
    if not arg or arg.lower() == "list":
        active = await repository.get_active_local_actor(sender)
        active_username = active.username if active is not None else None
        lines = ["Your ActivityPub identities:"]
        lines.extend(
            _format_identity_lines(identities, active_username=active_username, domain=config.bridge.domain)
        )
        if len(identities) > 1:
            lines.append(f'Switch with "{_COMMAND_PREFIX}id <number|id>".')
        await _notice(request, room_id, "\n".join(lines))
        return

    target = _resolve_identity_selector(identities, arg)
    if target is None:
        await _notice(
            request, room_id,
            f'No identity matching "{arg}" -- run "{_COMMAND_PREFIX}id list" to see yours.',
        )
        return

    await repository.set_active_identity(sender, target.username)
    await _notice(request, room_id, f"Active identity is now {domains.handle(target.username, at=False)}.")


async def _resolve_owned_identity(
    request: Request, *, sender: str, room_id: str
) -> tuple[str, str] | None:
    """The ActivityPub identity (``(username, "profile"|"channel")``) that
    ``room_id`` belongs to, if ``sender`` actually owns it. Generalizes
    the two ownership-check patterns already used separately elsewhere in
    this file: a Profile Room (``get_local_actor_by_matrix_id`` + exact
    ``room_id`` match, same check ``banner``/the old hide/show used) and a
    PeerTube channel room (``get_peertube_channel_by_room_id`` then the
    channel's own ``owner_username`` resolved back to a Matrix id, same
    check ``_handle_publish``/``_handle_edit`` use).

    Also resolves to the sender's own main identity from inside their own
    Notifications DM room (``get_bot_dm_room_owner``, same lookup
    ``;replace room`` already uses to find whose Notifications room one
    is). Lets someone manage their own settings (hiding their followers
    list, turning off discoverable, ...) somewhere only they can see,
    rather than only from their Profile Room, which anyone who's joined it
    (e.g. a Matrix-side follower) can also see the traffic in.

    ``None`` if ``room_id`` is none of the three, or ``sender`` doesn't own
    whichever it is.

    With multi-identity support, ``sender`` may own more than one Profile
    Room -- this checks every one of their identities' own room, not just
    a single assumed one (see ``bridge.identity_resolution``, which this
    function predates and partially overlaps with; the Notifications-DM
    shortcut below is specific to ``;set`` and deliberately not folded into
    that shared resolver)."""
    repository = request.app.state.repository
    identities = await repository.list_local_actors_by_matrix_id(sender)

    for identity in identities:
        if identity.room_id and identity.room_id == room_id:
            return identity.username, "profile"

    channel = await repository.get_peertube_channel_by_room_id(room_id)
    if channel is not None:
        owner = await repository.get_local_actor(channel.owner_username)
        if owner is not None and owner.matrix_user_id == sender:
            return channel.username, "channel"

    if identities and sender in await repository.get_bot_dm_room_owners(room_id):
        active = await repository.get_active_local_actor(sender)
        if active is not None:
            return active.username, "profile"

    return None


async def _handle_set(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """``;set``: the one mechanism for every per-ActivityPub-identity
    preference (see ``bridge.identity_settings``), replacing the old
    one-command-per-toggle pattern (``;hide``/``;show`` used to be the only
    example). Settings are scoped to whichever identity owns the CURRENT
    room: your own Profile Room OR your Fediverse Notifications room (a
    private place only you can see, for anyone who'd rather not run it
    somewhere a Matrix-side follower in the Profile Room could see the
    traffic) for your main identity, or a PeerTube channel room you own
    for that channel's own, separate settings (see
    ``_resolve_owned_identity``).

    ``;set`` / ``;set list``: every setting applicable to this identity,
    current value, default noted. ``;set <key>``: just that one. ``;set
    <key> default``: clears an override. ``;set <key> <value>``: sets it
    (silently clears the stored override instead, if ``<value>`` turns out
    to equal the default, since storage here is sparse by design)."""
    repository = request.app.state.repository
    resolved = await _resolve_owned_identity(request, sender=sender, room_id=room_id)
    if resolved is None:
        await _notice(
            request, room_id,
            f'Run "{_COMMAND_PREFIX}set" from inside your own linked Profile Room, your Fediverse '
            "Notifications room, or a PeerTube channel room you own, to control that identity's settings.",
        )
        return
    username, identity_kind = resolved

    parts = argument.strip().split(maxsplit=1)
    key = parts[0] if parts else ""
    value = parts[1].strip() if len(parts) > 1 else None

    if not key or key == "list":
        settings = await get_effective_settings(repository, username, identity_kind)
        lines = [f"Settings for {username} ({identity_kind}):"]
        for definition in known_settings(identity_kind):
            lines.append(f"- {definition.key}: {definition.format(settings[definition.key])}")
        lines.append(f'Change one with "{_COMMAND_PREFIX}set <key> <value>".')
        await _notice(request, room_id, "\n".join(lines))
        return

    if value is None:
        try:
            current = await get_effective_setting(repository, username, identity_kind, key)
        except SettingError as error:
            await _notice(request, room_id, str(error))
            return
        definition = next(d for d in known_settings(identity_kind) if d.key == key)
        await _notice(
            request, room_id,
            f"{key}: {definition.format(current)} (default: {definition.format(definition.default)}). "
            f"{definition.description}",
        )
        return

    try:
        if value.lower() == "default":
            message = await reset_to_default(repository, username, identity_kind, key)
        else:
            message = await apply_set(repository, username, identity_kind, key, value)
    except SettingError as error:
        await _notice(request, room_id, str(error))
        return

    await _notice(request, room_id, message)


async def _handle_block(request: Request, *, sender: str, room_id: str, handle: str, content: dict) -> None:
    """Blocks the target account, as the sender's own linked actor.
    ``handle`` may be omitted if run from inside the room representing that
    account (its own Remote User Room, or -- for another LOCAL bridge user
    -- their Profile Room); see ``_resolve_target_actor``.

    Full policy (deliberately broader than ``;mute``, which this also
    subsumes -- see ``bridge.note_mirroring.is_silenced``, checked
    everywhere ``;mute`` is):

    - Cuts any existing follow relationship in either direction immediately
      -- a real signed ``Undo(Follow)`` (``unfollow_remote_actor``) if the
      sender was following them, since their side has no other way to know;
      just dropped locally if they were following the sender, since a
      follower relationship was never announced to begin with.
    - Kicks the sender from that account's Remote User Room (never a local
      target's own Profile Room -- a real room they own that may have other
      members for reasons having nothing to do with this bridge, same
      restriction ``_unfollow_local_actor`` already applies), and from any
      DM/Chat room open between them.
    - Declines (``Reject``, not silence) any future ``Follow`` from them --
      see ``bridge.inbox_dispatch._handle_follow``.
    - Suppresses notifications and DM/Chat/mention auto-invites the same
      way ``;mute`` does.

    Deliberately does NOT stop their posts from being mirrored at all --
    that mirroring is shared infrastructure (the same Remote User Room, if
    anyone else on this homeserver still follows them, or a repost by
    someone the sender follows), not something scoped to one blocker."""
    repository = request.app.state.repository
    config = request.app.state.config
    base = config.bridge.public_base_url
    bot_mxid = _bot_mxid(config)
    synapse = request.app.state.synapse

    actor_record = await resolve_acting_identity(request, sender=sender, room_id=room_id)
    if actor_record is None:
        await _notice(
            request, room_id,
            f'You need a linked profile before blocking anyone -- run "{_COMMAND_PREFIX}link profile" '
            "in your own room first.",
        )
        return

    resolved = await _resolve_target_actor(request, room_id=room_id, handle=handle, content=content, verb="block")
    if resolved is None:
        return
    target_actor_id, target_handle, target_local = resolved

    own_actor_id = actor_url(base, actor_record.username)
    if target_actor_id == own_actor_id:
        await _notice(request, room_id, "You can't block yourself.")
        return

    if await repository.is_blocked(actor_record.username, target_actor_id):
        await _notice(request, room_id, f"{target_handle} is already blocked.")
        return

    await repository.add_blocked(actor_record.username, target_actor_id)
    await repository.remove_follower(actor_record.username, target_actor_id)

    if await repository.is_following(actor_record.username, target_actor_id):
        if target_local is not None:
            await repository.remove_following(actor_record.username, target_actor_id)
        else:
            remote_room = await repository.get_remote_actor_room(target_actor_id)
            if remote_room is not None:
                await unfollow_remote_actor(request, actor_record, remote_room)
            else:
                await repository.remove_following(actor_record.username, target_actor_id)

    # Room kicks -- best-effort throughout, same reasoning as everywhere
    # else this bridge kicks someone from a room it manages: a failure here
    # shouldn't stop the block itself, which has already taken effect above.
    if target_local is None:
        remote_room = await repository.get_remote_actor_room(target_actor_id)
        if remote_room is not None:
            try:
                await synapse.kick_user(
                    remote_room.room_id, sender, as_user_id=bot_mxid, reason="Blocked via bridge command"
                )
            except SynapseError as exc:
                logger.info("Could not kick %s from %s: %s", sender, remote_room.room_id, exc)

        dm_room_id = await repository.get_ghost_dm_room(target_actor_id, sender)
        if dm_room_id is not None:
            try:
                await synapse.kick_user(dm_room_id, sender, as_user_id=bot_mxid, reason="Blocked via bridge command")
            except SynapseError as exc:
                logger.info("Could not kick %s from %s: %s", sender, dm_room_id, exc)

        chat_room_id = await repository.get_ghost_chat_room(target_actor_id, sender)
        if chat_room_id is not None:
            try:
                await synapse.kick_user(
                    chat_room_id, sender, as_user_id=bot_mxid, reason="Blocked via bridge command"
                )
            except SynapseError as exc:
                logger.info("Could not kick %s from %s: %s", sender, chat_room_id, exc)

    await _notice(request, room_id, f"Blocked {target_handle}.")


async def _handle_unblock(request: Request, *, sender: str, room_id: str, handle: str, content: dict) -> None:
    """Undoes ``;block`` -- only the block itself: doesn't restore the
    follow relationship or re-invite the sender into any room they were
    kicked from, both of which are things the sender can just redo
    themselves (``;follow``, ``;dm``, ``;chat``) now that they're able to."""
    repository = request.app.state.repository

    actor_record = await resolve_acting_identity(request, sender=sender, room_id=room_id)
    if actor_record is None:
        await _notice(request, room_id, f'You need a linked profile first -- run "{_COMMAND_PREFIX}link profile".')
        return

    resolved = await _resolve_target_actor(request, room_id=room_id, handle=handle, content=content, verb="unblock")
    if resolved is None:
        return
    target_actor_id, target_handle, _target_local = resolved

    if not await repository.is_blocked(actor_record.username, target_actor_id):
        await _notice(request, room_id, f"{target_handle} isn't blocked.")
        return

    await repository.remove_blocked(actor_record.username, target_actor_id)
    await _notice(request, room_id, f"Unblocked {target_handle}.")


async def _handle_mute(request: Request, *, sender: str, room_id: str, handle: str, content: dict) -> None:
    """Mutes the target account, as the sender's own linked actor --
    ``handle`` may be omitted the same way ``;block`` allows (see
    ``_resolve_target_actor``). Unlike ``;block``, doesn't touch any
    existing follow relationship, room membership, or their ability to
    follow the sender -- their posts/replies/reactions keep mirroring and
    they can still follow normally. Only suppresses (see
    ``bridge.note_mirroring.is_silenced``, checked everywhere this
    matters): notifications about them into the sender's Fediverse
    Notifications DM, and auto-inviting the sender into a room because of
    them (a fresh DM/Chat room, or being pulled into someone else's room
    over a mention) -- explicitly running ``;dm``/``;chat`` toward them is
    unaffected, since that's the sender's own deliberate choice, not an
    inbound interaction they didn't choose."""
    repository = request.app.state.repository

    actor_record = await resolve_acting_identity(request, sender=sender, room_id=room_id)
    if actor_record is None:
        await _notice(
            request, room_id,
            f'You need a linked profile before muting anyone -- run "{_COMMAND_PREFIX}link profile" '
            "in your own room first.",
        )
        return

    resolved = await _resolve_target_actor(request, room_id=room_id, handle=handle, content=content, verb="mute")
    if resolved is None:
        return
    target_actor_id, target_handle, _target_local = resolved

    base = request.app.state.config.bridge.public_base_url
    if target_actor_id == actor_url(base, actor_record.username):
        await _notice(request, room_id, "You can't mute yourself.")
        return

    if await repository.is_muted(actor_record.username, target_actor_id):
        await _notice(request, room_id, f"{target_handle} is already muted.")
        return

    await repository.add_muted(actor_record.username, target_actor_id)
    await _notice(request, room_id, f"Muted {target_handle}.")


async def _handle_unmute(request: Request, *, sender: str, room_id: str, handle: str, content: dict) -> None:
    """Undoes ``;mute``."""
    repository = request.app.state.repository

    actor_record = await resolve_acting_identity(request, sender=sender, room_id=room_id)
    if actor_record is None:
        await _notice(request, room_id, f'You need a linked profile first -- run "{_COMMAND_PREFIX}link profile".')
        return

    resolved = await _resolve_target_actor(request, room_id=room_id, handle=handle, content=content, verb="unmute")
    if resolved is None:
        return
    target_actor_id, target_handle, _target_local = resolved

    if not await repository.is_muted(actor_record.username, target_actor_id):
        await _notice(request, room_id, f"{target_handle} isn't muted.")
        return

    await repository.remove_muted(actor_record.username, target_actor_id)
    await _notice(request, room_id, f"Unmuted {target_handle}.")


async def _handle_banner(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """Set the sender's fediverse profile banner/header image (AS2's
    ``image``, distinct from ``icon`` -- the avatar) to the ``mxc://...``
    media given as the command's argument, run from inside their own linked
    Profile Room.

    Matrix has no STABLE ``m.room``-level state for a "banner" separate
    from the room's own avatar (``m.room.avatar``) yet, so there's nothing
    to reuse the way ``create profile``/``link profile`` reuse the Matrix
    account's own avatar for ``icon``. Recorded instead as
    ``PROFILE_BANNER_STATE_TYPE`` (MSC4221's own unstable-prefixed
    ``m.room.banner``) on the Profile Room -- see that constant's own
    comment. Every later run of this command overwrites both that state
    event and ``ActorRecord.banner_url``, and re-pushes a signed ``Update``
    (see ``push_profile_update``) so the change actually reaches followers
    immediately rather than waiting for some unrelated later change to a
    name/bio/avatar to carry it along.
    """
    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    repository = request.app.state.repository

    actor_record = await resolve_acting_identity(request, sender=sender, room_id=room_id)
    if actor_record is None or actor_record.room_id != room_id:
        await _notice(
            request, room_id,
            f'Run "{_COMMAND_PREFIX}banner mxc://server/mediaid" from inside your own linked Profile Room.',
        )
        return

    mxc = argument.strip()
    if not mxc.startswith("mxc://"):
        await _notice(
            request, room_id,
            f'Usage: {_COMMAND_PREFIX}banner mxc://server/mediaid -- upload the image in this room first '
            "(or any room I can see) to get its mxc:// URL.",
        )
        return

    try:
        icon_url = media_url(domains.base_of(actor_record.username, config.bridge.public_base_url), mxc)
    except ValueError:
        await _notice(request, room_id, f"{mxc!r} doesn't look like a valid mxc:// URL.")
        return

    synapse = request.app.state.synapse
    try:
        await synapse.send_state_event(
            room_id, PROFILE_BANNER_STATE_TYPE, "", {"url": mxc}, as_user_id=bot_mxid
        )
    except SynapseError:
        logger.info("Could not set banner state event in %s", room_id, exc_info=True)

    await repository.mark_media_published(mxc)
    actor_record = dataclasses.replace(actor_record, banner_url=icon_url)
    await repository.register_local_actor(actor_record)
    await push_profile_update(request, actor_record)

    await _notice(request, room_id, "Banner updated and pushed to your followers.")


def describe_sync_result(result: "profile_sync.ApplyResult | None") -> str:
    """One line on what a profile sync did, for a notice or the widget."""
    if result is None or not (result.sent or result.needs_power or result.not_allowed or result.failed):
        return "The room already matches."
    parts = []
    if result.sent:
        labels = {"display_name": "name", "avatar_mxc": "avatar", "banner_mxc": "banner", "topic": "bio"}
        parts.append("Updated the room's " + ", ".join(labels.get(name, name) for name in result.sent) + ".")
    if result.needs_power:
        parts.append(
            "I need a higher power level in the room to set " + ", ".join(result.needs_power) + "."
        )
    if result.not_allowed:
        parts.append("Skipped what the profile's owner may not change in the room themselves.")
    if result.failed:
        parts.append("Some of it couldn't be set right now; it will be tried again.")
    return " ".join(parts) or "The room already matches."


async def _handle_sync_profile(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """``;sync profile [on|off]``: whether this Profile Room's name, avatar
    and banner follow its owner's global Matrix profile (``bridge.profile_sync``).
    Anyone in the room may see it; its owner or a bridge admin may change it."""
    repository = request.app.state.repository
    record = await repository.get_local_actor_by_room_id(room_id) if room_id else None
    if record is None:
        await _notice(request, room_id, f'Run "{_COMMAND_PREFIX}sync profile" from inside a linked Profile Room.')
        return
    action = argument.strip().lower()
    if action not in ("", "on", "off"):
        await _notice(request, room_id, f'Usage: "{_COMMAND_PREFIX}sync profile [on|off]".')
        return
    state = await profile_sync.load_state(repository, record.username)
    on = profile_sync.is_on(state, record)
    if not action:
        await _notice(
            request, room_id,
            f"Profile sync is {'on' if on else 'off'}: this room's name, avatar and banner "
            + ("follow" if on else "don't follow")
            + f' {record.matrix_user_id}\'s global Matrix profile. Change it with "{_COMMAND_PREFIX}sync profile on|off".',
        )
        return
    if sender != record.matrix_user_id and not await _is_matrix_admin(request, sender):
        await _notice(request, room_id, "Only the owner of this profile or a bridge admin can change profile sync.")
        return
    result = await profile_sync.set_sync(request.app, record, action == "on")
    if action == "off":
        await _notice(request, room_id, "Profile sync is off. The room keeps its current name, avatar and banner.")
        return
    await _notice(request, room_id, "Profile sync is on. " + describe_sync_result(result))


async def _is_matrix_admin(request: Request, mxid: str) -> bool:
    """Whether ``mxid`` counts as a bridge admin -- gates commands that
    manage a room representing someone *else's* identity (a Remote User
    Room mirroring a fediverse account nobody here necessarily owns), as
    opposed to a user's own linked Profile Room, which they can always
    manage themselves regardless of admin status.

    ``bridge.admins`` (an explicit MXID list) is checked first, no live
    query at all -- ADDITIVE only: being left off it never takes admin
    rights away from an actual Synapse server admin. Only if ``mxid``
    isn't listed there AND ``bridge.use_synapse_admin_api`` is on does
    this fall back to asking Synapse itself (the only way to learn that
    for an MXID the operator didn't already name) -- with that setting
    off, an unlisted MXID is simply not an admin, full stop; no API call
    is even attempted (see that setting's own docstring for why)."""
    config = request.app.state.config
    if mxid in config.bridge.admins:
        return True
    if not config.bridge.use_synapse_admin_api:
        return False
    try:
        return await request.app.state.synapse.admin_is_server_admin(mxid)
    except SynapseError:
        logger.warning("Could not check admin status for %s", mxid, exc_info=True)
        return False


_POSTERS_USAGE = (
    f"Usage: {_COMMAND_PREFIX}posters (list who may post as this room's identity) | "
    f"{_COMMAND_PREFIX}posters add @user:example.org | {_COMMAND_PREFIX}posters remove @user:example.org"
)


async def _handle_posters(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """List, add or remove the allowed posters of the identity whose Profile
    Room this is run in (see ``bridge.allowed_posters``). Anyone in the room
    may list them; only the identity's owner or a bridge admin may change
    them. Adding someone invites them to the room if they aren't in it."""
    config = request.app.state.config
    repository = request.app.state.repository
    record = await repository.get_local_actor_by_room_id(room_id) if room_id else None
    if record is None:
        await _notice(request, room_id, f'Run "{_COMMAND_PREFIX}posters" from inside a linked Profile Room.')
        return
    identity = domains.handle(record.username)

    parts = argument.strip().split()
    action = parts[0].lower() if parts else "list"
    if action == "list" and len(parts) <= 1:
        posters = await list_posters(repository, record.username)
        if not posters:
            await _notice(
                request, room_id,
                f"Only {record.matrix_user_id} posts as {identity} from this room. "
                f'Add someone with "{_COMMAND_PREFIX}posters add @user:example.org".',
            )
            return
        lines = [f"Allowed to post as {identity} from this room, besides its owner {record.matrix_user_id}:"]
        lines.extend(f"- {mxid}" for mxid in posters)
        await _notice(request, room_id, "\n".join(lines))
        return
    if action not in ("add", "remove") or len(parts) != 2:
        await _notice(request, room_id, _POSTERS_USAGE)
        return

    if sender != record.matrix_user_id and not await _is_matrix_admin(request, sender):
        await _notice(request, room_id, f"Only the owner of {identity} or a bridge admin can change who posts as it.")
        return
    mxid = parts[1].strip()
    if not _MXID_RE.match(mxid):
        await _notice(request, room_id, f"{mxid} doesn't look like a valid MXID (e.g. @user:example.org).")
        return

    if action == "remove":
        if await remove_poster(repository, record.username, mxid):
            await _notice(
                request, room_id,
                f"{mxid} can no longer post as {identity}. What they already published stays up.",
            )
        else:
            await _notice(request, room_id, f"{mxid} isn't one of the allowed posters of {identity}.")
        return

    if mxid == record.matrix_user_id:
        await _notice(request, room_id, f"{mxid} owns {identity} and already posts as it.")
        return
    if (
        is_own_bot(mxid, config)
        or mxid.startswith(f"@{config.appservice.user_prefix}")
        or is_foreign_bridge_user(mxid, config)
    ):
        await _notice(
            request, room_id,
            f"{mxid} is a bridge account (a bot, or a mirrored account from another network), "
            "so it can't post as an identity.",
        )
        return
    if not await add_poster(repository, record.username, mxid):
        await _notice(request, room_id, f"{mxid} can already post as {identity} from this room.")
        return

    synapse = request.app.state.synapse
    bot_mxid = _bot_mxid(config)
    try:
        membership = (await synapse.get_room_state(room_id, "m.room.member", mxid, as_user_id=bot_mxid)).get("membership")
    except SynapseError:
        membership = None
    invited = ""
    if membership not in ("join", "invite"):
        try:
            await invite_into_bridge_room(request.app, room_id, mxid, bot_mxid)
            invited = " I've invited them to this room."
        except SynapseError as exc:
            logger.warning("Could not invite poster %s to %s: %s", mxid, room_id, exc)
            invited = " I couldn't invite them to this room, so invite them yourself."
    await _notice(
        request, room_id,
        f"{mxid} can now post as {identity} from this room: their posts, replies, polls and reactions "
        f"here go out as {identity}, never as themselves.{invited}",
    )


_MEMBERS_USAGE = (
    f"Usage: {_COMMAND_PREFIX}members (list who may post here) | "
    f"{_COMMAND_PREFIX}members add @alice@example.social | {_COMMAND_PREFIX}members remove @alice@example.social "
    "(a Fediverse handle, a mention of one already here, or a Matrix ID)"
)


async def _handle_members(request: Request, *, sender: str, room_id: str, argument: str, content: dict) -> None:
    """List, add or remove who may post in the room of a Group or community
    this bridge hosts (see ``bridge.social_posting``). Anyone in the room
    may list them; changing them takes the level needed to change the
    room's power levels, or a bridge admin. Adding a Fediverse account
    brings its ghost in at the posting level; adding a Matrix user invites
    them if they aren't in the room. Removing someone only lowers them to
    the default level: their ghost stays, as do their posts."""
    from bridge.note_mirroring import resolve_and_invite_ghost
    from bridge.social_posting import required_level, room_levels, user_level, with_member

    config = request.app.state.config
    repository = request.app.state.repository
    synapse = request.app.state.synapse
    group = await repository.get_group_by_room_id(room_id) if room_id else None
    community = None if group is not None or not room_id else await repository.get_lemmy_community_by_room_id(room_id)
    hosted = group or community
    if hosted is None:
        await _notice(
            request, room_id,
            f'Run "{_COMMAND_PREFIX}members" inside the room of a group or community made with '
            f'"{_COMMAND_PREFIX}create group" or "{_COMMAND_PREFIX}create community".',
        )
        return
    name = domains.handle(hosted.username)
    bot_mxid = _bot_mxid(config)
    levels = await room_levels(synapse, room_id, bot_mxid)

    parts = argument.strip().split(None, 1)
    action = parts[0].lower() if parts else "list"
    if action == "list" and len(parts) <= 1:
        required = required_level(levels)
        if required is None:
            await _notice(
                request, room_id,
                f"Everyone in this room can post to {name}, and so can any Fediverse account that mentions it. "
                f'"{_COMMAND_PREFIX}members add" makes it members only.',
            )
            return
        lines = []
        for mxid, level in sorted((levels.get("users") or {}).items()):
            if not isinstance(level, int) or level < required or is_own_bot(mxid, config):
                continue
            ghost = await repository.get_ghost_profile_by_mxid(mxid)
            lines.append(f"- {ghost.handle or ghost.actor_id}" if ghost is not None else f"- {mxid}")
        if not lines:
            await _notice(request, room_id, f'Nobody may post to {name} yet. Add someone with "{_COMMAND_PREFIX}members add".')
            return
        await _notice(request, room_id, "\n".join([f"May post to {name}:", *lines]))
        return
    if action not in ("add", "remove") or len(parts) != 2:
        await _notice(request, room_id, _MEMBERS_USAGE)
        return

    events = levels.get("events") or {}
    needed = events.get("m.room.power_levels", levels.get("state_default", 50))
    if user_level(levels, sender) < (needed if isinstance(needed, int) else 50) and not await _is_matrix_admin(request, sender):
        await _notice(request, room_id, f"Only this room's admins or a bridge admin can change who posts to {name}.")
        return

    target = parts[1].strip()
    allow = action == "add"
    member: str | None = None
    label = target
    actor_id: str | None = None
    tagged = await _resolve_tagged_ghost(request, content)
    if tagged is not None:
        actor_id, label = tagged.actor_id, tagged.handle or tagged.actor_id
    elif target.startswith(("http://", "https://")):
        await _notice(request, room_id, f"Give a handle such as @alice@example.social, not a link. {_MEMBERS_USAGE}")
        return
    elif _MXID_RE.match(target):
        ghost = await repository.get_ghost_profile_by_mxid(target)
        if ghost is not None:
            actor_id, label = ghost.actor_id, ghost.handle or ghost.actor_id
        elif is_own_bot(target, config) or is_foreign_bridge_user(target, config):
            await _notice(request, room_id, f"{target} is a bridge account, not someone who posts.")
            return
        else:
            member = target
    else:
        try:
            actor_id = await resolve_remote_actor_id(request.app.state.http_client, target)
        except WebfingerNotFoundError:
            await _notice(request, room_id, f"Couldn't find {target}: check the handle and try again.")
            return
        except WebfingerUnreachableError:
            await _notice(request, room_id, f"Couldn't reach {target}'s server right now: try again in a bit.")
            return
        except WebfingerError:
            await _notice(request, room_id, _MEMBERS_USAGE)
            return
        local_username = username_from_actor_url(config.bridge.public_base_url, actor_id)
        if local_username is not None:
            local = await repository.get_local_actor(local_username)
            if local is None or not local.matrix_user_id:
                await _notice(request, room_id, f"{target} isn't an active profile on this bridge.")
                return
            actor_id, member = None, local.matrix_user_id

    if actor_id is not None:
        if allow:
            resolved = await resolve_and_invite_ghost(request, actor_id, room_id)
            if resolved is None:
                await _notice(request, room_id, f"Couldn't bring {label} into this room.")
                return
            member = resolved[0]
        else:
            ghost = await repository.get_ghost_profile(actor_id)
            member = ghost.mxid if ghost is not None else None
            if not member:
                await _notice(request, room_id, f"{label} isn't a member of {name}.")
                return

    assert member is not None
    changed = with_member(levels, member, allow)
    if changed == levels:
        await _notice(
            request, room_id,
            f"{label} can already post to {name}." if allow else f"{label} isn't a member of {name}.",
        )
        return
    try:
        await synapse.send_state_event(room_id, "m.room.power_levels", "", changed, as_user_id=bot_mxid)
    except SynapseError as exc:
        logger.warning("Could not change who posts in %s: %s", room_id, exc)
        await _notice(request, room_id, f"Couldn't change who may post to {name}.")
        return
    if allow and actor_id is None:
        try:
            membership = (await synapse.get_room_state(room_id, "m.room.member", member, as_user_id=bot_mxid)).get("membership")
        except SynapseError:
            membership = None
        if membership not in ("join", "invite"):
            try:
                await invite_into_bridge_room(request.app, room_id, member, bot_mxid)
            except SynapseError:
                logger.warning("Could not invite %s to %s", member, room_id, exc_info=True)
    if allow:
        await _notice(
            request, room_id,
            f"{label} can now post to {name}: their new posts that mention it are boosted to its followers.",
        )
    else:
        await _notice(
            request, room_id,
            f"{label} can no longer post to {name}. What they already posted stays, and replies to posts "
            "here still come in.",
        )


def _forced_encryption_notice(kind_label: str) -> str:
    """Shared by ``_handle_dm``/``_handle_chat`` for the one room-creation
    failure worth a specific explanation rather than a generic "could not
    create" -- see ``RoomForcedEncryptedError``'s own docstring for why
    this can happen at all despite the bridge never asking for it."""
    return (
        f"Your homeserver encrypts new private rooms by default, and I can't read or send encrypted "
        f"messages, so this {kind_label} room is unusable -- I've left an explanation in it, but you may "
        "not even be able to read that either. Ask your Matrix server admin to set "
        '"encryption_enabled_by_default_for_room_type" to "off" (or exclude invite-only rooms) in the '
        f"homeserver config, then run {_COMMAND_PREFIX}{kind_label.lower()} again."
    )


async def _handle_dm(request: Request, *, sender: str, room_id: str, handle: str, content: dict) -> None:
    """Start (or reuse) a 1:1 Note-based direct-message room with ``handle``
    -- lets a local user proactively open a DM instead of only ever getting
    one by receiving a message or replying to something narrowed down to
    just one recipient. A tagged ghost pill (``content``'s ``m.mentions``)
    works the same as typing out the handle -- see ``_resolve_tagged_ghost``
    -- and ``handle`` may be omitted entirely if this is run from inside
    that account's own Remote User Room instead, same as ``;follow``.

    If a room for this exact (sender, handle) pair already exists, this
    reuses it -- re-inviting the sender if they've since left (see
    ``ensure_ghost_dm_room``) -- and just points them back at it, rather
    than ever creating a second one for the same conversation.

    This is the Note-based DM counterpart of ``_handle_chat`` below -- see
    ``ActorRepository.get_ghost_chat_room``'s docstring for why they're
    deliberately different rooms even for the exact same fediverse account,
    not two names for the same feature."""
    config = request.app.state.config
    repository = request.app.state.repository

    tagged_ghost = await _resolve_tagged_ghost(request, content)
    if tagged_ghost is not None:
        remote_actor_id = tagged_ghost.actor_id
    elif handle:
        mxid_match = await _resolve_mxid_handle(request, handle)
        if mxid_match is not None:
            remote_actor_id, handle, local_record = mxid_match
            if local_record is not None:
                await _notice(
                    request, room_id,
                    f"{handle} looks like a local user on this bridge -- just start an "
                    "ordinary Matrix DM with them directly, no bridge command needed.",
                )
                return
        else:
            try:
                remote_actor_id = await resolve_remote_actor_id(request.app.state.http_client, handle)
            except WebfingerNotFoundError:
                await _notice(request, room_id, f"Couldn't find {handle} -- check the handle and try again.")
                return
            except WebfingerUnreachableError:
                await _notice(
                    request, room_id, f"Couldn't reach {handle}'s server right now -- try again in a bit."
                )
                return
            except WebfingerError as exc:
                await _notice(request, room_id, f"Could not resolve {handle}: {exc}")
                return
    else:
        remote_room_here = await repository.get_remote_actor_room_by_room_id(room_id)
        if remote_room_here is None:
            await _notice(
                request, room_id,
                f"Usage: {_COMMAND_PREFIX}dm @user@instance.org (or run this with no argument inside "
                "that account's own room)",
            )
            return
        remote_actor_id = remote_room_here.actor_id

    if username_from_actor_url(config.bridge.public_base_url, remote_actor_id) is not None:
        await _notice(
            request, room_id,
            f"{handle or remote_actor_id} looks like a local user on this bridge -- just start an "
            "ordinary Matrix DM with them directly, no bridge command needed.",
        )
        return

    actor_record = await resolve_acting_identity(request, sender=sender, room_id=room_id)
    if actor_record is None:
        await _notice(
            request, room_id,
            f'You need a linked profile before starting a DM -- run "{_COMMAND_PREFIX}link profile" '
            "in your own room first.",
        )
        return

    # Belt-and-suspenders alongside maybe_handle_command's own gate (which
    # already keeps a Follow-Only third party from ever reaching this
    # handler at all) -- see is_third_party_still_allowed's docstring.
    if not await is_third_party_still_allowed(request, actor_record, room_id=room_id):
        return

    provisioned = await provision_ghost(request, remote_actor_id)
    if provisioned is None:
        await _notice(request, room_id, f"Could not resolve {handle or remote_actor_id}.")
        return
    mxid, _actor_doc, display_name, avatar_mxc = provisioned

    already_existed = await repository.get_ghost_dm_room(remote_actor_id, sender) is not None
    try:
        dm_room_id = await ensure_ghost_dm_room(
            request, actor_id=remote_actor_id, matrix_user_id=sender, local_username=actor_record.username,
            display_name=display_name, avatar_mxc=avatar_mxc, mxid=mxid, respect_silence=False,
        )
    except RoomForcedEncryptedError:
        await _notice(request, room_id, _forced_encryption_notice("DM"))
        return
    if dm_room_id is None:
        await _notice(request, room_id, f"Could not create a DM room with {display_name}.")
        return

    link = matrix_to_room_link(dm_room_id)
    pill = room_pill_html(dm_room_id, display_name)
    if already_existed:
        await _notice(
            request, room_id, f"You already have a DM room with {display_name}: {link} -- send your message there.",
            html_message=f"You already have a DM room with {html.escape(display_name)}: {pill} -- send your message there.",
        )
    else:
        await _notice(
            request, room_id,
            f"Started a DM with {display_name}: {link} -- you've been invited, send your message there.",
            html_message=f"Started a DM with {html.escape(display_name)}: {pill} -- you've been invited, send your message there.",
        )


async def _handle_chat(request: Request, *, sender: str, room_id: str, handle: str, content: dict) -> None:
    """Start (or reuse) a 1:1 ActivityPub ``ChatMessage`` room with
    ``handle`` -- the ``ChatMessage`` counterpart of ``_handle_dm`` above,
    identical except for using the separate chat-room tracking/creation
    (``ensure_ghost_chat_room``/``ActorRepository.get_ghost_chat_room``)
    instead. The other way to start one is a plain Matrix-native DM invite
    sent directly to the ghost's own mxid -- see
    ``bridge.membership.maybe_accept_invite``. ``handle`` may be omitted
    entirely if this is run from inside that account's own Remote User Room
    instead, same as ``;follow``/``;dm``."""
    config = request.app.state.config
    repository = request.app.state.repository

    tagged_ghost = await _resolve_tagged_ghost(request, content)
    if tagged_ghost is not None:
        remote_actor_id = tagged_ghost.actor_id
    elif handle:
        mxid_match = await _resolve_mxid_handle(request, handle)
        if mxid_match is not None:
            remote_actor_id, handle, local_record = mxid_match
            if local_record is not None:
                await _notice(
                    request, room_id,
                    f"{handle} looks like a local user on this bridge -- just start an "
                    "ordinary Matrix DM with them directly, no bridge command needed.",
                )
                return
        else:
            try:
                remote_actor_id = await resolve_remote_actor_id(request.app.state.http_client, handle)
            except WebfingerNotFoundError:
                await _notice(request, room_id, f"Couldn't find {handle} -- check the handle and try again.")
                return
            except WebfingerUnreachableError:
                await _notice(
                    request, room_id, f"Couldn't reach {handle}'s server right now -- try again in a bit."
                )
                return
            except WebfingerError as exc:
                await _notice(request, room_id, f"Could not resolve {handle}: {exc}")
                return
    else:
        remote_room_here = await repository.get_remote_actor_room_by_room_id(room_id)
        if remote_room_here is None:
            await _notice(
                request, room_id,
                f"Usage: {_COMMAND_PREFIX}chat @user@instance.org (or run this with no argument inside "
                "that account's own room)",
            )
            return
        remote_actor_id = remote_room_here.actor_id

    if username_from_actor_url(config.bridge.public_base_url, remote_actor_id) is not None:
        await _notice(
            request, room_id,
            f"{handle or remote_actor_id} looks like a local user on this bridge -- just start an "
            "ordinary Matrix DM with them directly, no bridge command needed.",
        )
        return

    actor_record = await resolve_acting_identity(request, sender=sender, room_id=room_id)
    if actor_record is None:
        await _notice(
            request, room_id,
            f'You need a linked profile before starting a chat -- run "{_COMMAND_PREFIX}link profile" '
            "in your own room first.",
        )
        return

    # Belt-and-suspenders alongside maybe_handle_command's own gate (which
    # already keeps a Follow-Only third party from ever reaching this
    # handler at all) -- see is_third_party_still_allowed's docstring.
    if not await is_third_party_still_allowed(request, actor_record, room_id=room_id):
        return

    provisioned = await provision_ghost(request, remote_actor_id)
    if provisioned is None:
        await _notice(request, room_id, f"Could not resolve {handle or remote_actor_id}.")
        return
    mxid, actor_doc, display_name, avatar_mxc = provisioned

    if not actor_doc.get("capabilities", {}).get("acceptsChatMessages"):
        # Best-effort courtesy notice, not a hard block -- their profile not
        # advertising Chat support usually means their software doesn't
        # implement it (in which case the ChatMessage we'd send would
        # likely just be silently dropped or misread as something else),
        # but there's no harm in still creating the room in case it works
        # anyway (implementations differ in how faithfully they advertise
        # this).
        await _notice(
            request, room_id,
            f"Note: {display_name} doesn't appear to advertise Chat support -- this might not work, "
            "but creating the room anyway.",
        )

    already_existed = await repository.get_ghost_chat_room(remote_actor_id, sender) is not None
    try:
        chat_room_id = await ensure_ghost_chat_room(
            request, actor_id=remote_actor_id, matrix_user_id=sender, local_username=actor_record.username,
            display_name=display_name, avatar_mxc=avatar_mxc, mxid=mxid, respect_silence=False,
        )
    except RoomForcedEncryptedError:
        await _notice(request, room_id, _forced_encryption_notice("Chat"))
        return
    if chat_room_id is None:
        await _notice(request, room_id, f"Could not create a chat room with {display_name}.")
        return

    link = matrix_to_room_link(chat_room_id)
    pill = room_pill_html(chat_room_id, display_name)
    if already_existed:
        await _notice(
            request, room_id, f"You already have a chat with {display_name}: {link} -- send your message there.",
            html_message=f"You already have a chat with {html.escape(display_name)}: {pill} -- send your message there.",
        )
    else:
        await _notice(
            request, room_id,
            f"Started a chat with {display_name}: {link} -- you've been invited, send your message there.",
            html_message=f"Started a chat with {html.escape(display_name)}: {pill} -- you've been invited, send your message there.",
        )


_PRETTY_POST_URL_RE = re.compile(r"^/@[^/]+/(?:posts/)?([A-Za-z0-9_-]+)/?$")


def _pretty_post_url_fallback(url: str) -> str | None:
    """If ``url`` looks like a human-facing "pretty" post URL -- Mastodon's
    ``/@user/ID``, or Pleroma/Akkoma/Soapbox's ``/@user/posts/ID`` -- return
    that same instance's Pleroma-style ``/notice/ID`` URL as a fallback, or
    None if ``url`` doesn't look like a post URL at all.

    Some instances' web frontend serves the human-facing HTML page for
    these "pretty" routes regardless of the ``Accept: application/activity+json``
    header sent (seen in the wild on poa.st), so a normal ``fetch_actor``
    call against them fails with "not valid JSON" even though the exact
    same post has a working AP representation one URL shape away.
    ``/notice/ID`` is a long-standing, stable convention across the whole
    Pleroma family (Pleroma/Akkoma/Rebased) -- it 302s to the post's real
    ``/objects/{uuid}`` AP document, which ``fetch_actor``'s ``http_client``
    (``follow_redirects=True``) follows transparently -- using the exact
    same trailing ID segment either URL shape already carries.
    """
    parsed = urlsplit(url)
    match = _PRETTY_POST_URL_RE.match(parsed.path)
    if not match:
        return None
    return urlunsplit((parsed.scheme, parsed.netloc, f"/notice/{match.group(1)}", "", ""))


def _parse_follows_export(text: str) -> list[str]:
    """``user@domain`` handles from a follows export, in file order,
    de-duplicated case-insensitively.

    Handles both shapes seen in the wild: Pleroma/Akkoma's (one bare handle
    per line, no header -- see the user-provided friends.csv this was built
    against) and Mastodon's (a CSV with an "Account address" header column,
    plus extra columns like "Show boosts"). A leading "@" and surrounding
    quotes are tolerated per entry; any line that doesn't look like a
    handle at all is skipped, and the CALLER treats an overall-empty result
    as "not a follows export" (better one clear warning than 141 per-line
    ones for a file that was never a follows list to begin with)."""
    handles: list[str] = []
    seen: set[str] = set()
    for index, line in enumerate(text.splitlines()):
        first_column = line.split(",")[0].strip().strip('"').strip().lstrip("@")
        if not first_column:
            continue
        if index == 0 and first_column.lower() == "account address":
            continue  # Mastodon's header row
        if not re.fullmatch(r"[^@\s,]+@[^@\s,]+\.[^@\s,]+", first_column):
            continue
        key = first_column.lower()
        if key in seen:
            continue
        seen.add(key)
        handles.append(first_column)
    return handles


_IMPORT_FOLLOWS_USAGE = (
    "To import a follows list: export it from your other fediverse account "
    "(Pleroma/Akkoma: Settings > Data export; Mastodon: Preferences > Import and export > Follows), "
    "upload the CSV file to a room I'm in, then REPLY to that upload (a plain or thread reply both "
    f'work) with "{_COMMAND_PREFIX}import follows".'
)

# Strong references to in-flight follows imports -- a bare create_task
# result a caller drops can be garbage-collected mid-run.
_RUNNING_FOLLOWS_IMPORTS: set = set()


async def _handle_import_follows(request: Request, *, sender: str, room_id: str, content: dict) -> None:
    """Bulk-follow every account in an uploaded follows export (see
    ``_parse_follows_export``). The command must be a REPLY to the upload
    event -- that's how the file is named, per the user's design.

    Validation (linked profile, reply target, file, parseability) happens
    inline so the sender gets immediate feedback; the actual following runs
    as a BACKGROUND task. That split isn't cosmetic: each new account means
    WebFinger + an actor fetch + possibly ghost/room provisioning, so a
    real export (141 rows in the one this was built against) takes minutes
    -- far past Synapse's AppService transaction timeout. Blocking the
    transaction handler that long would make Synapse re-deliver the whole
    transaction and re-run every event in it mid-import."""
    repository = request.app.state.repository
    actor_record = await resolve_acting_identity(request, sender=sender, room_id=room_id)
    if actor_record is None:
        await _notice(
            request, room_id,
            f'You need a linked profile before following anyone -- run "{_COMMAND_PREFIX}link profile" '
            "in your own room first.",
        )
        return

    target_event_id = _reply_target_event_id(content)
    if target_event_id is None:
        await _notice(
            request, room_id, f"This command must be sent as a reply to your uploaded export. {_IMPORT_FOLLOWS_USAGE}"
        )
        return

    bot_mxid = _bot_mxid(request.app.state.config)
    try:
        target_event = await request.app.state.synapse.get_event(room_id, target_event_id, as_user_id=bot_mxid)
    except SynapseError:
        await _notice(request, room_id, f"Couldn't fetch the message you replied to. {_IMPORT_FOLLOWS_USAGE}")
        return

    target_content = target_event.get("content") or {}
    mxc = target_content.get("url")
    if not isinstance(mxc, str) or not mxc.startswith("mxc://"):
        await _notice(
            request, room_id, f"The message you replied to doesn't have a file attached. {_IMPORT_FOLLOWS_USAGE}"
        )
        return

    server_name, _, media_id = mxc.removeprefix("mxc://").partition("/")
    try:
        download = await request.app.state.synapse.download_media(server_name, media_id)
    except SynapseError:
        await _notice(request, room_id, "Couldn't download that file from Matrix -- try re-uploading it.")
        return

    handles = _parse_follows_export(download.content.decode("utf-8", errors="replace"))
    if not handles:
        await _notice(
            request, room_id,
            "That file doesn't look like a follows export -- expected one @user@instance.org handle per "
            'line (Pleroma/Akkoma), or a CSV with an "Account address" column (Mastodon). '
            + _IMPORT_FOLLOWS_USAGE,
        )
        return

    await _notice(
        request, room_id,
        f"Importing {len(handles)} follows -- this can take a while (each new account gets its own "
        "room). I'll post a summary here when it's done.",
    )
    task = asyncio.get_running_loop().create_task(
        _run_follows_import(request, sender=sender, room_id=room_id, actor_record=actor_record, handles=handles)
    )
    _RUNNING_FOLLOWS_IMPORTS.add(task)
    task.add_done_callback(_RUNNING_FOLLOWS_IMPORTS.discard)


async def _run_follows_import(
    request: Request, *, sender: str, room_id: str, actor_record: ActorRecord, handles: list[str]
) -> None:
    """The background half of ``_handle_import_follows``: follow each
    handle, then post ONE summary -- successes and already-followed
    accounts (including the sender's own exported account, which every
    export of your old account naturally contains) are silently counted,
    only failures get itemized, each with its reason, per the user's spec."""
    config = request.app.state.config
    base = config.bridge.public_base_url
    repository = request.app.state.repository
    http_client = request.app.state.http_client

    followed = 0
    skipped = 0
    failures: list[tuple[str, str]] = []
    try:
        for handle in handles:
            try:
                remote_actor_id = await resolve_remote_actor_id(http_client, handle)
            except WebfingerNotFoundError:
                failures.append((handle, "no such account (WebFinger lookup found nothing)"))
                continue
            except WebfingerUnreachableError:
                failures.append((handle, "their server couldn't be reached"))
                continue
            except WebfingerError as exc:
                failures.append((handle, f"WebFinger lookup failed: {exc}"))
                continue

            local_username = username_from_actor_url(base, remote_actor_id)
            if local_username is not None:
                target = await repository.get_local_actor(local_username)
                if target is None:
                    failures.append((handle, "not an active profile on this bridge"))
                    continue
                if target.username == actor_record.username:
                    skipped += 1  # the export naturally contains the account it came from -- silently ignore
                    continue
                if await repository.is_following(actor_record.username, actor_url(base, target.username)):
                    skipped += 1
                    continue
                reason = await _follow_local_actor(request, sender=sender, room_id=room_id, target=target, quiet=True)
                if reason is None:
                    followed += 1
                else:
                    failures.append((handle, reason))
                continue

            if await repository.is_following(actor_record.username, remote_actor_id):
                skipped += 1
                continue
            try:
                actor_doc = await fetch_actor(request, remote_actor_id)
            except RemoteActorFetchError as exc:
                failures.append((handle, f"couldn't fetch their account: {exc}"))
                continue
            _followed_room, error = await _establish_remote_follow(
                request, sender=sender, actor_record=actor_record,
                remote_actor_id=remote_actor_id, actor_doc=actor_doc, handle=f"@{handle}",
            )
            if error is None:
                followed += 1
            else:
                failures.append((handle, error))
    except Exception:
        logger.exception("Follows import crashed for %s in %s", sender, room_id)
        await _notice(
            request, room_id,
            "The follows import hit an unexpected error and stopped early -- the summary below covers "
            "what completed.",
        )

    summary = (
        f"Follows import finished: {followed} followed, {skipped} already followed (skipped), "
        f"{len(failures)} failed."
    )
    if not failures:
        await _notice(request, room_id, summary)
        return
    plain = summary + "\n" + "\n".join(f"  - {h}: {r}" for h, r in failures)
    items = "".join(f"<li><code>{html.escape(h)}</code> -- {html.escape(r)}</li>" for h, r in failures)
    summary_content: dict = {
        "msgtype": "m.notice",
        "body": plain,
        "format": "org.matrix.custom.html",
        "formatted_body": f"<p>{html.escape(summary)}</p><ul>{items}</ul>",
    }
    room_id = await say(room_id, plain, request.app.state.repository.get_bot_dm_room) or ""
    if not room_id:
        return
    relates_to = _command_relates_to_var.get()
    if relates_to:
        summary_content["m.relates_to"] = relates_to
    try:
        await request.app.state.synapse.send_message_event(room_id, summary_content, as_user_id=_bot_mxid(config))
    except SynapseError:
        logger.warning("Failed to send follows-import summary to %s", room_id, exc_info=True)


_RUNNING_BACKFILLS: set = set()

# Same "strong reference until done" purpose as _RUNNING_BACKFILLS, kept
# separate since it's a genuinely different class of background task --
# see bridge.membership.maybe_handle_join, which backgrounds
# handle_guild_auto_join the same way it already backgrounds
# _run_auto_backfill right next to it.
_RUNNING_GUILD_AUTO_JOINS: set = set()

_RUNNING_VIDEO_DELIVERIES: set = set()


def _deliver_video_activity_in_background(delivery) -> None:
    """Fire-and-forget wrapper for a ;publish/;unpublish/;edit/;replace
    video command's federation delivery -- concurrent (asyncio.gather)
    delivery to a whole follower list still blocks on the SLOWEST single
    recipient (deliver_to_actor_or_followers's own per-recipient timeout)
    before returning, and awaiting that before the command's own
    confirmation notice reads as the bot never responding at all
    (confirmed live 2026-07-25: a routine ;edit took 141 seconds even
    after switching to gather, because one of the owner's 37 followers was
    slow to respond). The confirmation notice now fires the moment our own
    bridge-side state is durably saved; delivery to the fediverse happens
    after, same fire-and-track pattern as this module's own
    _RUNNING_BACKFILLS, so the task isn't garbage-collected mid-flight.

    ``delivery`` is wrapped in a real coroutine before scheduling --
    production runs on uvloop, whose ``Loop.create_task`` is stricter than
    stock asyncio's and outright rejects an ``asyncio.gather(...)`` call's
    own return value (a ``_GatheringFuture``, not a coroutine), raising
    ``TypeError: a coroutine was expected`` synchronously at the call site
    (confirmed live 2026-07-25: this silently broke ;edit/;unpublish/
    ;publish/;replace video entirely -- the exception was swallowed by
    _handle_transaction's own outer try/except, so neither the state
    change nor the confirmation notice ever happened)."""
    async def _run() -> None:
        await delivery

    task = asyncio.get_running_loop().create_task(_run())
    _RUNNING_VIDEO_DELIVERIES.add(task)
    task.add_done_callback(_RUNNING_VIDEO_DELIVERIES.discard)


async def _collect_recent_items(request: Request, collection: dict | str, *, limit: int) -> list[dict]:
    """Page through an ActivityPub collection (a remote actor's ``outbox``,
    or a Note's own ``replies``) and return up to ``limit`` raw items,
    newest first -- fewer if the collection doesn't have that many.
    Handles a collection with its items embedded directly (no paging), one
    whose ``first`` page is embedded inline, and the ordinary case of
    ``first``/``next`` as separate URLs to fetch. Tolerates both
    ``orderedItems`` (OrderedCollection, the outbox's own shape) and
    ``items`` (a plain Collection, the shape a Note's ``replies`` commonly
    uses instead). Bare IRI entries (rather than embedded objects) are
    individually fetched, since some implementations list a page of
    ``replies`` as plain Note IRIs instead of embedding the full objects."""
    http_client = request.app.state.http_client
    items: list[dict] = []

    async def _extend(raw: object) -> None:
        raw_items = raw if isinstance(raw, list) else ([raw] if raw is not None else [])
        for entry in raw_items:
            if len(items) >= limit:
                return
            if isinstance(entry, dict):
                items.append(entry)
            elif isinstance(entry, str):
                try:
                    items.append(await fetch_actor(request, entry))
                except RemoteActorFetchError:
                    continue

    if isinstance(collection, dict):
        root = collection
    else:
        try:
            root = await fetch_actor(request, collection)
        except RemoteActorFetchError:
            return items

    await _extend(root.get("orderedItems") if root.get("orderedItems") is not None else root.get("items"))

    page_ref = root.get("first")
    seen_urls: set[str] = set()
    while len(items) < limit and page_ref:
        if isinstance(page_ref, dict):
            page = page_ref
        else:
            if page_ref in seen_urls:
                break  # a misbehaving server looping "next" back on itself
            seen_urls.add(page_ref)
            try:
                page = await fetch_actor(request, page_ref)
            except RemoteActorFetchError:
                break
        await _extend(page.get("orderedItems") if page.get("orderedItems") is not None else page.get("items"))
        page_ref = page.get("next")

    return items[:limit]


async def _note_from_item(request: Request, item: dict, *, fallback_author: str | None) -> dict | None:
    """Normalize a raw outbox/replies collection item into a ``Create``
    activity JSON dict ready for ``Activity.from_dict``. Items show up as
    either a full ``Create`` activity (typical of an outbox) or a bare
    ``Note`` (typical of a ``replies`` collection) -- wraps the latter. A
    ``Create`` whose own ``object`` is a bare IRI rather than embedded
    (GoToSocial and Misskey-family outboxes both do this -- see the
    ``Create`` branch's own comment) is resolved by fetching it first.
    Returns None for anything else (Questions, ...) -- backfill only ever
    mirrors the account's own authored posts, same scope as a live
    ``Create`` delivery.

    A ``Create`` whose object is a ``Video`` is accepted too (see
    ``project_peertube_channel_following_scoping``): some PeerTube outboxes
    (an account's own) carry full ``Create(Video)`` entries the same way
    this bridge's own ``;publish`` does.

    A real PeerTube CHANNEL's outbox, though (confirmed 2026-07-25 against
    a live instance, not assumed), carries ONLY ``Announce`` entries with a
    bare video-URL string as their object -- no ``Create`` at all. The
    earlier assumption that those Announces were a redundant, skippable
    echo of a Create was wrong for that real-world shape and is why
    ``;backfill`` on a followed channel returned nothing. So an
    ``Announce`` whose object resolves (fetching it if it's a bare string)
    to a ``Video`` is accepted too, synthesizing a ``Create`` around it.
    This does NOT extend to ``Announce`` of a ``Note`` -- that's a genuine
    repost of someone else's content and stays out of scope, same as
    before."""
    if item.get("type") == "Create":
        obj = item.get("object")
        if isinstance(obj, str):
            # GoToSocial (and Misskey-family software -- Iceshrimp.NET,
            # Sharkey, ...) wrap each outbox post as a Create whose object
            # is a bare IRI, not embedded -- confirmed live 2026-09-17
            # (issue #8) against real gts.dc09.xyz/gts.artegoser.ru/
            # gts.redume.lol and a Misskey-family instance's outboxes: every
            # item was silently dropped here despite real posts actually
            # being present, matching the reported "0 post(s) mirrored".
            # Same "fetch it if it's a bare string" handling the Announce
            # branch right below already has.
            try:
                obj = await fetch_actor(request, obj)
            except RemoteActorFetchError:
                return None
        return {**item, "object": obj} if isinstance(obj, dict) and obj.get("type") in ("Note", "Video") else None
    if item.get("type") == "Announce":
        obj = item.get("object")
        if isinstance(obj, str):
            try:
                obj = await fetch_actor(request, obj)
            except RemoteActorFetchError:
                return None
        if not isinstance(obj, dict) or obj.get("type") != "Video":
            return None
        actor = item.get("actor") or fallback_author
        if not isinstance(actor, str):
            return None
        return {
            "id": f"{item.get('id', '')}#backfill",
            "type": "Create",
            "actor": actor,
            "object": obj,
            "published": obj.get("published") or item.get("published"),
            "to": item.get("to") or obj.get("to") or [],
            "cc": item.get("cc") or obj.get("cc") or [],
        }
    if item.get("type") == "Note":
        actor = item.get("attributedTo") or fallback_author
        if not isinstance(actor, str):
            return None
        return {
            "id": f"{item.get('id', '')}#backfill",
            "type": "Create",
            "actor": actor,
            "object": item,
            "published": item.get("published"),
            "to": item.get("to") or [],
            "cc": item.get("cc") or [],
        }
    return None


async def _handle_backfill(request: Request, *, sender: str, room_id: str, argument: str, content: dict) -> None:
    """Pull a remote actor's latest posts into the Remote User Room this
    command was run in -- or, run as a reply inside a Matrix thread that
    mirrors an ActivityPub conversation, that specific thread's replies
    instead (resolved via the thread root's own tracked ``ap_object_id``
    and its live ``replies`` collection). In a guild Channel room,
    dispatches to ``_handle_guild_channel_backfill`` instead, pulling the
    Channel's own outbox (every member's messages, not one actor's own
    posts) -- see that function's own docstring.

    Everyone gets ``config.bridge.backfill_default_count`` posts; only a
    Matrix server admin may override that with an explicit ``N``, since an
    arbitrarily large backfill means an unbounded number of outbound
    fetches (and, for media-bearing posts, media downloads) any local user
    could otherwise trigger against a remote server at will.

    Reuses ``bridge.inbox_dispatch._handle_create`` for the actual
    mirroring -- the exact same code path a live inbound ``Create`` runs
    through (dedup via ``federated_events``, reply-thread placement,
    mentions, quote-posts, attachments) -- so a backfilled post is
    indistinguishable from one that arrived live, and already-mirrored
    posts are skipped rather than duplicated.
    """
    config = request.app.state.config
    repository = request.app.state.repository

    community_room = await repository.get_lemmy_community_room_by_room_id(room_id)
    if community_room is not None:
        await _handle_community_backfill(
            request, sender=sender, room_id=room_id, argument=argument, content=content,
            community_room=community_room,
        )
        return

    if await repository.get_lemmy_community_by_room_id(room_id) is not None:
        # Nothing to pull FROM -- we're the authoritative source for this
        # community's own posts/comments, there's no remote copy of
        # ourselves to backfill from.
        await _notice(request, room_id, "This community is hosted here -- there's nothing to backfill.")
        return

    channel_room = await repository.get_channel_room_by_room_id(room_id)
    if channel_room is not None:
        await _handle_guild_channel_backfill(
            request, sender=sender, room_id=room_id, argument=argument, channel_room=channel_room,
        )
        return

    remote_room = await repository.get_remote_actor_room_by_room_id(room_id)
    if remote_room is None:
        await _notice(
            request, room_id,
            f"Run {_COMMAND_PREFIX}backfill inside the Remote User Room for the fediverse account "
            "you want to backfill.",
        )
        return

    argument = argument.strip()
    if argument:
        if not await _is_matrix_admin(request, sender):
            await _notice(request, room_id, "Only a Matrix server admin can choose a custom backfill count.")
            return
        try:
            count = int(argument)
        except ValueError:
            await _notice(request, room_id, f'"{argument}" isn\'t a number.')
            return
        if count <= 0:
            await _notice(request, room_id, "Give a positive number of posts to backfill.")
            return
    else:
        count = config.bridge.backfill_default_count

    thread_root_event_id = None
    relates_to = content.get("m.relates_to") or {}
    if relates_to.get("rel_type") == "m.thread":
        thread_root_event_id = relates_to.get("event_id")

    await _notice(
        request, room_id,
        f"Backfilling up to {count} posts -- this can take a while. I'll post a summary here when it's done.",
    )
    task = asyncio.get_running_loop().create_task(
        _run_backfill(
            request, room_id=room_id, remote_room=remote_room, count=count,
            thread_root_event_id=thread_root_event_id,
        )
    )
    _RUNNING_BACKFILLS.add(task)
    task.add_done_callback(_RUNNING_BACKFILLS.discard)


class _BackfillSourceError(Exception):
    """Raised by ``_resolve_backfill_source`` for any reason backfilling
    can't even start -- carries the user-facing notice text."""

    def __init__(self, notice: str) -> None:
        super().__init__(notice)
        self.notice = notice


def _item_ap_object_id(item: dict) -> str | None:
    """The AP object id a raw backfill collection item actually names --
    ``object.id`` for a ``Create``, the item's own ``id`` for a bare Note
    (the two shapes ``_note_from_item`` itself accepts). Used to dedupe
    against ``_discover_mastodon_api_reply_notes``'s own discoveries."""
    if item.get("type") == "Create":
        obj = item.get("object")
        return obj.get("id") if isinstance(obj, dict) else None
    return item.get("id") if isinstance(item.get("id"), str) else None


async def _discover_mastodon_api_reply_notes(
    request: Request, *, root_ap_object_id: str, limit: int, already_seen: set[str],
) -> list[dict]:
    """Best-effort fallback for a thread root whose own AP ``replies``
    collection under-reports -- confirmed live 2026-08-07 against a real
    poa.st/Pleroma thread: the collection itself said ``totalItems: 0``
    while a real remote reply existed and showed up fine through
    Pleroma's own Mastodon-API ``/context`` endpoint. Pleroma/Akkoma's AP
    replies collection is a known-unreliable source for this.

    Uses the Mastodon API purely to DISCOVER which posts reply to this
    one (search by the object's own URL to find its local status id, then
    ``/statuses/{id}/context`` for descendants) -- every discovered post
    is then fetched for real via the ordinary signed ``fetch_actor``, so
    the Note content this bridge actually imports always comes from
    ActivityPub itself, never parsed out of the Mastodon API response.
    Both calls are unauthenticated (confirmed live: works for a public
    thread, no bearer token needed).

    ``already_seen`` are AP object ids the caller already has from the
    native replies collection -- skipped, so this only adds what that
    collection missed. Best-effort throughout: non-Mastodon-API software,
    an unreachable/malformed response, or no match at all just returns an
    empty list, exactly as if this fallback didn't exist. Returns
    newest-first, matching ``_collect_recent_items``'s own contract."""
    http_client = request.app.state.http_client
    parsed = urlsplit(root_ap_object_id)
    origin = f"{parsed.scheme}://{parsed.netloc}"

    try:
        search_response = await http_client.get(
            f"{origin}/api/v1/search", params={"q": root_ap_object_id, "type": "statuses"},
        )
        search_response.raise_for_status()
        statuses = search_response.json().get("statuses") or []
    except (httpx.HTTPError, ValueError):
        return []
    status_id = next(
        (
            status.get("id") for status in statuses
            if isinstance(status, dict) and root_ap_object_id in (status.get("uri"), status.get("url"))
        ),
        None,
    )
    if not status_id:
        return []

    try:
        context_response = await http_client.get(f"{origin}/api/v1/statuses/{status_id}/context")
        context_response.raise_for_status()
        descendants = context_response.json().get("descendants") or []
    except (httpx.HTTPError, ValueError):
        return []

    counts_by_uri: dict[str, dict] = {}
    discovered_uris: list[str] = []
    for status in descendants:
        uri = status.get("uri") if isinstance(status, dict) else None
        if isinstance(uri, str) and uri not in already_seen and uri not in discovered_uris:
            discovered_uris.append(uri)
            counts_by_uri[uri] = {
                "replies": status.get("replies_count"),
                "reblogs": status.get("reblogs_count"),
                "favourites": status.get("favourites_count"),
            }

    notes: list[dict] = []
    for uri in discovered_uris:
        if len(notes) >= limit:
            break
        try:
            note = await fetch_actor(request, uri)
        except RemoteActorFetchError:
            continue
        if note.get("type") == "Note":
            # bridge.widget_browse's own display-only use of this
            # function's result reads this (real Mastodon-API counts,
            # already fetched for discovery -- not thrown away for free)
            # in preference to the doc's own AS2 "replies"/"shares"/
            # "likes" collection counts, confirmed unreliable on Pleroma.
            # Every OTHER caller (;import, ;backfill, the Lemmy bridge)
            # only ever reads the AS2 fields this function has always
            # returned, so this extra key is inert for them.
            note["_mastodon_counts"] = counts_by_uri.get(uri)
            notes.append(note)
    notes.reverse()  # /context's descendants arrive oldest-first
    return notes


async def _resolve_backfill_source(
    request: Request, *, remote_room: RemoteActorRoom, count: int, thread_root_event_id: str | None,
) -> tuple[list[dict], str | None]:
    """Fetches and pages whichever collection this backfill draws from --
    the thread root's own ``replies`` (thread mode) or the actor's
    ``outbox`` (the ordinary case) -- and returns ``(raw_items,
    fallback_author)`` ready for ``_mirror_backfilled_notes``. Thread mode
    also falls back to ``_discover_mastodon_api_reply_notes`` when the AP
    replies collection comes up short, since that's a known-unreliable
    source on Pleroma/Akkoma. Raises ``_BackfillSourceError`` with a
    ready-to-send notice for anything that stops backfilling before it
    can even start."""
    repository = request.app.state.repository
    http_client = request.app.state.http_client

    if thread_root_event_id is not None:
        root_event = await repository.get_federated_event_by_matrix_event(thread_root_event_id)
        if root_event is None:
            raise _BackfillSourceError(
                "That thread isn't one I'm tracking -- can't tell which fediverse post it maps to."
            )
        if root_event.reposted_object_id is not None:
            # A thread rooted on a REPOST echo isn't a mirrored AP
            # conversation at all -- ap_object_id here names the Announce
            # activity itself (see FederatedEvent's docstring), and any
            # Matrix thread under it is purely a local construct (replies
            # to the bot's own repost notice), not something the original
            # post's real replies belong in. Backfilling the ACTUAL
            # post's replies into it would misrepresent a Matrix-only
            # thread as an AP one, so this refuses rather than guessing.
            raise _BackfillSourceError(
                "This thread is under a repost, not a mirrored ActivityPub conversation -- "
                "there's no real thread here to backfill."
            )
        try:
            root_note = await fetch_actor(request, root_event.ap_object_id)
        except RemoteActorFetchError as exc:
            raise _BackfillSourceError(f"Couldn't fetch that thread's post: {exc}") from exc
        replies = root_note.get("replies")
        raw_items = await _collect_recent_items(request, replies, limit=count) if replies else []
        if len(raw_items) < count:
            # The AP replies collection is either missing or came up
            # short -- see _discover_mastodon_api_reply_notes's own
            # docstring for why that alone isn't trustworthy (Pleroma/
            # Akkoma in particular). Only ever ADDS to raw_items, never
            # replaces it, and never duplicates what's already there.
            already_seen = {aid for item in raw_items if (aid := _item_ap_object_id(item))}
            raw_items = raw_items + await _discover_mastodon_api_reply_notes(
                request, root_ap_object_id=root_event.ap_object_id,
                limit=count - len(raw_items), already_seen=already_seen,
            )
        if not raw_items:
            raise _BackfillSourceError("Couldn't find any replies to backfill from.")
        return raw_items, None

    try:
        actor_doc = await fetch_actor(request, remote_room.actor_id)
    except RemoteActorFetchError as exc:
        raise _BackfillSourceError(f"Couldn't fetch their account: {exc}") from exc
    outbox = actor_doc.get("outbox")
    if not outbox:
        raise _BackfillSourceError("Their account doesn't expose an outbox to backfill from.")
    raw_items = await _collect_recent_items(request, outbox, limit=count)
    return raw_items, remote_room.actor_id


async def _resolve_guild_channel_backfill_source(
    request: Request, *, channel_room: ChannelRoom, count: int,
) -> list[dict]:
    """Fetches and pages a guild Channel's own outbox -- confirmed by
    reading Shoot's own source (github.com/MaddyUnderStars/shoot,
    ``src/util/activitypub/transformers/actor.ts``/``src/http/s2s/
    channel/$id/index.ts``): every actor it serves, a Channel included,
    carries a real ``outbox`` field at ``GET /channel/:id/outbox``, a
    paginated collection of ``Create<Note>`` entries for every message
    ever sent in it -- the exact same shape ``_collect_recent_items``/
    ``_note_from_item`` already page and parse for an ordinary actor's
    own outbox, so no new parsing logic is needed here, just a different
    source to point them at. Raises ``_BackfillSourceError`` (same
    convention as ``_resolve_backfill_source``) if the channel's own
    actor document doesn't expose one -- an instance not running Shoot,
    or a channel this bridge somehow lost track of."""
    try:
        actor_doc = await fetch_actor(request, channel_room.channel_actor_id)
    except RemoteActorFetchError as exc:
        raise _BackfillSourceError(f"Couldn't fetch this channel: {exc}") from exc
    outbox = actor_doc.get("outbox")
    if not outbox:
        raise _BackfillSourceError("This channel doesn't expose a message history to backfill from.")
    return await _collect_recent_items(request, outbox, limit=count)


async def _mirror_guild_channel_backfill_items(
    request: Request, *, raw_items: list[dict], channel_room: ChannelRoom,
) -> tuple[int, int, int]:
    """Guild-channel counterpart of ``_mirror_backfilled_notes`` right
    below -- but mirrors each item through ``bridge.channel_bridge``'s
    own ``_mirror_channel_note`` (the exact per-message ghost-resolve/
    dedupe/send logic the LIVE channel-message path already uses), never
    ``_handle_create``: that resolves rooms via Remote User Room lookup,
    the wrong room-resolution entirely for a channel message, which
    always belongs in this one shared ``channel_room`` regardless of
    which guild member wrote it.

    Unlike an ordinary actor's outbox (always the SAME author), a
    channel's outbox mixes messages from every member who's ever posted
    in it, so each item's own ``attributedTo`` decides the ghost -- there
    is no single ``fallback_author`` to give ``_note_from_item`` (and
    Shoot's own outbox shape, confirmed above, never needs one: every
    entry is already a ``Create`` with its ``Note`` embedded and its own
    ``attributedTo`` set)."""
    from bridge.channel_bridge import _mirror_channel_note

    notes = []
    for item in raw_items:
        note = await _note_from_item(request, item, fallback_author=None)
        if note:
            notes.append(note)
    notes.reverse()  # oldest of the collected batch first, same convention as _mirror_backfilled_notes

    repository = request.app.state.repository
    imported = 0
    already = 0
    failed = 0
    for activity_json in notes:
        obj = activity_json.get("object")
        author_actor_id = obj.get("attributedTo") if isinstance(obj, dict) else None
        if not isinstance(obj, dict) or not isinstance(author_actor_id, str):
            failed += 1
            continue
        ap_object_id = obj.get("id")
        already_had = bool(
            ap_object_id and await repository.get_federated_event_by_ap_object(ap_object_id) is not None
        )
        ok = await _mirror_channel_note(request, obj=obj, author_actor_id=author_actor_id, channel_room=channel_room)
        if not ok:
            failed += 1
        elif already_had:
            already += 1
        else:
            imported += 1
    return imported, already, failed


async def _handle_guild_channel_backfill(
    request: Request, *, sender: str, room_id: str, argument: str, channel_room: ChannelRoom,
) -> None:
    """The guild-Channel counterpart of ``;backfill``'s ordinary
    Remote-User-Room handling above -- same count-parsing/admin-gating,
    just pulling from the Channel's own outbox (see
    ``_resolve_guild_channel_backfill_source``) instead of a single
    actor's. No thread mode (unlike the Remote-User-Room/Lemmy-community
    cases): a guild Channel's own reply/thread semantics aren't something
    this bridge mirrors in any trackable way yet, so there's no thread
    root to resolve a specific conversation from here."""
    config = request.app.state.config

    argument = argument.strip()
    if argument:
        if not await _is_matrix_admin(request, sender):
            await _notice(request, room_id, "Only a Matrix server admin can choose a custom backfill count.")
            return
        try:
            count = int(argument)
        except ValueError:
            await _notice(request, room_id, f'"{argument}" isn\'t a number.')
            return
        if count <= 0:
            await _notice(request, room_id, "Give a positive number of posts to backfill.")
            return
    else:
        count = config.bridge.backfill_default_count

    await _notice(
        request, room_id,
        f"Backfilling up to {count} messages -- this can take a while. I'll post a summary here when it's done.",
    )
    task = asyncio.get_running_loop().create_task(
        _run_guild_channel_backfill(request, room_id=room_id, channel_room=channel_room, count=count)
    )
    _RUNNING_BACKFILLS.add(task)
    task.add_done_callback(_RUNNING_BACKFILLS.discard)


async def _run_guild_channel_backfill(
    request: Request, *, room_id: str, channel_room: ChannelRoom, count: int,
) -> None:
    """The background half of ``_handle_guild_channel_backfill``."""
    try:
        raw_items = await _resolve_guild_channel_backfill_source(request, channel_room=channel_room, count=count)
        imported, already, failed = await _mirror_guild_channel_backfill_items(
            request, raw_items=raw_items, channel_room=channel_room,
        )
    except _BackfillSourceError as exc:
        await _notice(request, room_id, exc.notice)
        return
    except Exception:
        logger.exception("Guild channel backfill crashed in %s", room_id)
        await _notice(request, room_id, "Backfill hit an unexpected error and stopped early.")
        return

    summary = f"Backfill finished: {imported} message(s) mirrored, {already} already here"
    if failed:
        summary += f", {failed} couldn't be mirrored"
    summary += "."
    await _notice(request, room_id, summary)


async def _mirror_backfilled_notes(
    request: Request, *, raw_items: list[dict], fallback_author: str | None,
) -> tuple[int, int, int]:
    """Normalizes raw outbox/replies items into ``Create`` activities and
    mirrors each via ``_handle_create`` (``force=True`` -- see its
    docstring), oldest of the batch first. Returns ``(imported, already,
    failed)`` counts. Shared by ``;backfill`` (``_run_backfill``) and the
    one-time auto-backfill a brand-new follow's first join triggers
    (``_run_auto_backfill``)."""
    repository = request.app.state.repository
    notes = []
    for item in raw_items:
        note = await _note_from_item(request, item, fallback_author=fallback_author)
        if note:
            notes.append(note)
    notes.reverse()  # oldest of the collected batch first, closer to true chronological order

    imported = 0
    already = 0
    failed = 0
    for activity_json in notes:
        note = activity_json.get("object")
        ap_object_id = note.get("id") if isinstance(note, dict) else None
        if ap_object_id and await repository.get_federated_event_by_ap_object(ap_object_id) is not None:
            already += 1
            continue
        try:
            activity = Activity.from_dict(activity_json)
        except ValueError:
            failed += 1
            continue
        try:
            await _handle_create(request, "", activity, force=True)
        except Exception:
            logger.warning("Backfill failed to mirror %s", ap_object_id, exc_info=True)
            failed += 1
            continue
        if ap_object_id and await repository.get_federated_event_by_ap_object(ap_object_id) is not None:
            imported += 1
    return imported, already, failed


async def _run_backfill(
    request: Request, *, room_id: str, remote_room: RemoteActorRoom, count: int, thread_root_event_id: str | None,
) -> None:
    """The background half of ``_handle_backfill`` -- same
    inline-validate/background-run split as ``_run_follows_import``, for
    the same reason: even the default 15 posts means at least that many
    outbound HTTP round trips, easily past Synapse's AppService
    transaction timeout."""
    try:
        raw_items, fallback_author = await _resolve_backfill_source(
            request, remote_room=remote_room, count=count, thread_root_event_id=thread_root_event_id,
        )
        imported, already, failed = await _mirror_backfilled_notes(
            request, raw_items=raw_items, fallback_author=fallback_author,
        )
    except _BackfillSourceError as exc:
        await _notice(request, room_id, exc.notice)
        return
    except Exception:
        logger.exception("Backfill crashed in %s", room_id)
        await _notice(request, room_id, "Backfill hit an unexpected error and stopped early.")
        return

    summary = f"Backfill finished: {imported} post(s) mirrored, {already} already here"
    if failed:
        summary += f", {failed} couldn't be mirrored"
    summary += "."
    await _notice(request, room_id, summary)


async def _run_auto_backfill(request: Request, *, room_id: str, remote_room: RemoteActorRoom, count: int) -> None:
    """The one-time auto-backfill a brand-new follow's first join triggers
    (see ``bridge.membership.maybe_handle_join``, which consumes
    ``RemoteActorRoom.pending_backfill`` before calling this) -- same
    mechanism as ``;backfill`` with no explicit count, always the outbox
    (never a thread -- there's no Matrix thread to be inside yet for a
    room that was just created and hasn't even been joined).

    Failures are logged, not surfaced as a room notice -- unlike
    ``;backfill``, nobody asked for this, so an error notice about
    something they never requested would just be confusing. Success still
    gets an explanatory notice, since a pile of new messages appearing
    unprompted right after joining needs the context."""
    await _notice(
        request, room_id,
        f"New follow -- backfilling their latest {count} posts now. I'll post a summary here when it's done.",
    )
    try:
        raw_items, fallback_author = await _resolve_backfill_source(
            request, remote_room=remote_room, count=count, thread_root_event_id=None,
        )
        imported, already, failed = await _mirror_backfilled_notes(
            request, raw_items=raw_items, fallback_author=fallback_author,
        )
    except _BackfillSourceError as exc:
        logger.info("Auto-backfill for %s couldn't start: %s", remote_room.actor_id, exc.notice)
        return
    except Exception:
        logger.exception("Auto-backfill crashed in %s", room_id)
        return

    summary = f"Backfill finished: {imported} post(s) mirrored, {already} already here"
    if failed:
        summary += f", {failed} couldn't be mirrored"
    summary += "."
    await _notice(request, room_id, summary)


async def _handle_community_backfill(
    request: Request, *, sender: str, room_id: str, argument: str, content: dict,
    community_room: LemmyCommunityRoom,
) -> None:
    """The Lemmy-community counterpart of ``;backfill``'s ordinary
    Remote-User-Room handling above -- same count-parsing/admin-gating and
    thread-vs-outbox resolution, just dispatching to
    ``bridge.lemmy_bridge.backfill_community_posts``/
    ``backfill_community_thread`` instead, which land each result in the
    shared community room rather than a 1:1 room."""
    config = request.app.state.config
    repository = request.app.state.repository

    argument = argument.strip()
    if argument:
        if not await _is_matrix_admin(request, sender):
            await _notice(request, room_id, "Only a Matrix server admin can choose a custom backfill count.")
            return
        try:
            count = int(argument)
        except ValueError:
            await _notice(request, room_id, f'"{argument}" isn\'t a number.')
            return
        if count <= 0:
            await _notice(request, room_id, "Give a positive number of posts to backfill.")
            return
    else:
        count = config.bridge.backfill_default_count

    root_event = None
    relates_to = content.get("m.relates_to") or {}
    if relates_to.get("rel_type") == "m.thread":
        thread_root_event_id = relates_to.get("event_id")
        if thread_root_event_id:
            root_event = await repository.get_federated_event_by_matrix_event(thread_root_event_id)
            if root_event is None or root_event.room_id != room_id:
                await _notice(
                    request, room_id, "That thread isn't one I'm tracking -- can't tell which post/comment it maps to.",
                )
                return

    await _notice(
        request, room_id,
        f"Backfilling up to {count} {'replies' if root_event else 'posts'} -- this can take a while. "
        "I'll post a summary here when it's done.",
    )
    task = asyncio.get_running_loop().create_task(
        _run_community_backfill(request, room_id=room_id, community_room=community_room, count=count, root_event=root_event)
    )
    _RUNNING_BACKFILLS.add(task)
    task.add_done_callback(_RUNNING_BACKFILLS.discard)


async def _run_community_backfill(
    request: Request, *, room_id: str, community_room: LemmyCommunityRoom, count: int,
    root_event: FederatedEvent | None,
) -> None:
    """The background half of ``_handle_community_backfill``."""
    try:
        if root_event is not None:
            imported, already, failed = await backfill_community_thread(
                request, community_room=community_room, root_event=root_event, count=count,
            )
        else:
            imported, already, failed = await backfill_community_posts(
                request, community_room=community_room, count=count,
            )
    except Exception:
        logger.exception("Community backfill crashed in %s", room_id)
        await _notice(request, room_id, "Backfill hit an unexpected error and stopped early.")
        return

    summary = f"Backfill finished: {imported} post(s) mirrored, {already} already here"
    if failed:
        summary += f", {failed} couldn't be mirrored"
    summary += "."
    await _notice(request, room_id, summary)


async def _run_community_auto_backfill(
    request: Request, *, room_id: str, community_room: LemmyCommunityRoom, count: int,
) -> None:
    """The one-time auto-backfill a brand-new Lemmy community follow's
    first join triggers (see ``bridge.membership.maybe_handle_join``, which
    consumes ``LemmyCommunityRoom.pending_backfill`` before calling this) --
    same mechanism/notice style as ``_run_auto_backfill``, always the
    community's outbox (never a thread -- there's no Matrix thread to be
    inside yet for a room that was just created and hasn't even been
    joined)."""
    await _notice(
        request, room_id,
        f"New follow -- backfilling this community's latest {count} posts now. "
        "I'll post a summary here when it's done.",
    )
    try:
        imported, already, failed = await backfill_community_posts(
            request, community_room=community_room, count=count,
        )
    except Exception:
        logger.exception("Community auto-backfill crashed in %s", room_id)
        return

    summary = f"Backfill finished: {imported} post(s) mirrored, {already} already here"
    if failed:
        summary += f", {failed} couldn't be mirrored"
    summary += "."
    await _notice(request, room_id, summary)


async def _run_group_auto_backfill(request: Request, *, room_id: str, group_room: GroupRoom, count: int) -> None:
    """The one-time auto-backfill a brand-new Group follow's first join
    triggers -- same mechanism/notice style as
    ``_run_community_auto_backfill``, always the Group's outbox."""
    await _notice(
        request, room_id,
        f"New follow -- backfilling this group's latest {count} messages now. "
        "I'll post a summary here when it's done.",
    )
    try:
        imported, already, failed = await backfill_group_posts(request, group_room=group_room, count=count)
    except Exception:
        logger.exception("Group auto-backfill crashed in %s", room_id)
        return

    summary = f"Backfill finished: {imported} message(s) mirrored, {already} already here"
    if failed:
        summary += f", {failed} couldn't be mirrored"
    summary += "."
    await _notice(request, room_id, summary)


async def _handle_widget(request: Request, *, room_id: str) -> None:
    """Adds this bridge's room widget (``bridge.widget``) to the current
    room, on explicit ``;widget`` request -- see
    ``bridge.room_widget.add_bridge_widget`` for the actual mechanics
    (shared with every room the bridge creates automatically).

    A fresh widget id is minted every time this runs (rather than reusing
    a fixed one), so running it again in the same room adds a second
    instance instead of silently no-op'ing against an existing one -- if
    an old one is still there, remove it via the room's own widgets/apps
    settings; this command has no way to know from here whether removing
    it was actually wanted."""
    if await add_bridge_widget(request, room_id=room_id):
        await _notice(
            request, room_id,
            "Added the Fediverse widget to this room -- open it from your client's widgets/apps panel.",
        )
    else:
        await _notice(request, room_id, "Could not add the widget -- check the bridge's logs.")


async def _resolve_page_community(request: Request, page: dict) -> str | None:
    """Find which Lemmy community a standalone ``Page`` (post) belongs to
    for ``;import`` -- its own ``audience`` field names the community
    directly (Lemmy's own convention, confirmed against join-lemmy.org's
    federation docs: a real ``Page``'s ``audience`` is its community's
    actor id). Falls back to checking ``cc``/``to`` entries for something
    that actually resolves to a real Lemmy community, in case ``audience``
    is ever missing."""
    audience = page.get("audience")
    if isinstance(audience, str):
        return audience

    candidates: list[str] = []
    for field in ("cc", "to"):
        value = page.get(field)
        if isinstance(value, str):
            candidates.append(value)
        elif isinstance(value, list):
            candidates.extend(v for v in value if isinstance(v, str))

    for candidate in candidates:
        if candidate == AS_PUBLIC:
            continue
        try:
            candidate_doc = await fetch_actor(request, candidate)
        except RemoteActorFetchError:
            continue
        if await is_lemmy_community_actor(request, candidate_doc):
            return candidate
    return None


IMPORT_NEEDS_PROFILE = f'Importing posts needs a profile: run "{_COMMAND_PREFIX}create profile" first.'


async def may_import(request: Request, sender: str) -> bool:
    """Who may import posts, by ``;import`` or the widget's button."""
    return await has_full_profile(request, sender)


# Set while the widget's post buttons import a post (import_quietly): the
# user acts on it from the widget, so isn't invited to its room.
_importing_quietly: ContextVar[bool] = ContextVar("_importing_quietly", default=False)
# The instance the post was seen on in the widget, if any: where to look for
# the author's avatar when their own server's is gone (_avatar_seen_on).
_import_seen_on: ContextVar[str | None] = ContextVar("_import_seen_on", default=None)
_DOMAIN_NAME = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+")


async def import_quietly(request: Request, *, sender: str, url: str, seen_on: str | None = None) -> None:
    """``_handle_import`` for the widget's post buttons: the post is
    brought into Matrix without inviting ``sender`` to its room.
    ``seen_on``: the instance the widget showed it from."""
    quiet = _importing_quietly.set(True)
    seen = _import_seen_on.set(seen_on.lower() if isinstance(seen_on, str) and _DOMAIN_NAME.fullmatch(seen_on.lower()) else None)
    try:
        await _handle_import(request, sender=sender, room_id="", url=url)
    finally:
        _import_seen_on.reset(seen)
        _importing_quietly.reset(quiet)


_PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
_MEDIA_TYPES = {"image": "image/jpeg", "gifv": "video/mp4", "video": "video/mp4", "audio": "audio/mpeg"}


def _real_image(url: Any) -> str | None:
    """A Mastodon API image URL, unless it is the placeholder for none."""
    return url if isinstance(url, str) and url.startswith("https://") and "/missing." not in url else None


def _emoji_tags(emojis: Any) -> list[dict]:
    return [
        {"type": "Emoji", "name": f":{e['shortcode']}:", "icon": {"type": "Image", "url": e.get("static_url") or e["url"]}}
        for e in emojis or [] if isinstance(e, dict) and isinstance(e.get("shortcode"), str) and isinstance(e.get("url"), str)
    ]


def _actor_from_account(account: dict) -> dict:
    """A Mastodon API account as the ActivityPub actor it stands for, with
    the inbox and collections at Mastodon's usual paths."""
    actor_id = account["uri"]
    host = urlsplit(actor_id).hostname
    actor: dict[str, Any] = {
        "id": actor_id, "type": "Service" if account.get("bot") else "Person",
        "preferredUsername": account.get("username"), "name": account.get("display_name") or None,
        "summary": account.get("note") or "", "url": account.get("url") or actor_id,
        "inbox": f"{actor_id}/inbox", "outbox": f"{actor_id}/outbox",
        "followers": f"{actor_id}/followers", "following": f"{actor_id}/following",
        "endpoints": {"sharedInbox": f"https://{host}/inbox"},
        "tag": _emoji_tags(account.get("emojis")),
    }
    if avatar := _real_image(account.get("avatar_static") or account.get("avatar")):
        actor["icon"] = {"type": "Image", "url": avatar}
    if header := _real_image(account.get("header_static") or account.get("header")):
        actor["image"] = {"type": "Image", "url": header}
    return actor


def _note_from_status(status: dict) -> dict:
    """A Mastodon API status as the ActivityPub Note it stands for. Without
    its mentions and what it replies to: each would be one more fetch the
    same server refuses."""
    attachments = []
    for media in status.get("media_attachments") or []:
        if not isinstance(media, dict) or not isinstance(media.get("url"), str):
            continue
        original = (media.get("meta") or {}).get("original") or {}
        attachment: dict[str, Any] = {
            "type": "Document", "url": media["url"], "name": media.get("description") or None,
            "mediaType": mimetypes.guess_type(urlsplit(media["url"]).path)[0] or _MEDIA_TYPES.get(media.get("type"), "application/octet-stream"),
        }
        if isinstance(original.get("width"), int) and isinstance(original.get("height"), int):
            attachment["width"], attachment["height"] = original["width"], original["height"]
        if media.get("blurhash"):
            attachment["blurhash"] = media["blurhash"]
        if media.get("type") in ("video", "gifv") and isinstance(media.get("preview_url"), str):
            attachment["icon"] = {"type": "Image", "url": media["preview_url"]}
        attachments.append(attachment)
    tags = _emoji_tags(status.get("emojis")) + [
        {"type": "Hashtag", "name": f"#{t['name']}", "href": t.get("url")}
        for t in status.get("tags") or [] if isinstance(t, dict) and isinstance(t.get("name"), str)
    ]
    return {
        "id": status["uri"], "type": "Note", "attributedTo": status["account"]["uri"],
        "content": status.get("content") or "", "published": status.get("created_at"),
        "url": status.get("url") or status["uri"], "to": [_PUBLIC], "cc": [],
        "sensitive": bool(status.get("sensitive")), "summary": status.get("spoiler_text") or None,
        "attachment": attachments, "tag": tags,
    }


async def _public_status(request: Request, uri: str, seen_on: str | None, local_id: str | None) -> dict | None:
    """The public post ``uri`` from a Mastodon API: the instance the widget
    showed it from, by its id there, else the post's own server, by the id
    at the end of a Mastodon post URI."""
    candidates = []
    if seen_on and isinstance(local_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", local_id):
        candidates.append(f"https://{seen_on}/api/v1/statuses/{local_id}")
    own = re.fullmatch(r"https://([^/]+)/users/[^/]+/statuses/(\d{1,32})", uri)
    if own:
        candidates.append(f"https://{own.group(1)}/api/v1/statuses/{own.group(2)}")
    for api_url in candidates:
        try:
            response = await request.app.state.http_client.get(api_url, headers={"Accept": "application/json"})
            status = response.json() if response.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            continue
        if (
            isinstance(status, dict) and status.get("uri") == uri and status.get("visibility") == "public"
            and isinstance(status.get("account"), dict) and isinstance(status["account"].get("uri"), str)
            and not status.get("reblog")
        ):
            return status
    return None


async def import_from_public_api(
    request: Request, *, sender: str, uri: str, seen_on: str | None = None, local_id: str | None = None
) -> bool:
    """Imports the public post ``uri`` as read from a Mastodon API, for a
    server that refuses this bridge's signed fetches (one that has blocked
    it): the import ``import_quietly`` does, with the post and its author
    rebuilt from the API instead of fetched. Whether there was such a post."""
    seen = seen_on.lower() if isinstance(seen_on, str) and _DOMAIN_NAME.fullmatch(seen_on.lower()) else None
    status = await _public_status(request, uri, seen, local_id)
    if status is None:
        return False
    note = _note_from_status(status)
    known = known_documents.set({note["id"]: note, note["attributedTo"]: _actor_from_account(status["account"])})
    try:
        await import_quietly(request, sender=sender, url=uri, seen_on=seen)
    finally:
        known_documents.reset(known)
    return True


async def _avatar_seen_on(request: Request, author_actor_id: str, username: str, domain: str) -> str | None:
    """The author's avatar as the instance the widget showed the post from
    keeps it (Mastodon API), uploaded: for an author whose own server no
    longer serves theirs, which that instance may still have a copy of."""
    seen_on = _import_seen_on.get()
    if not seen_on or seen_on == domain:
        return None
    http_client = request.app.state.http_client
    try:
        response = await http_client.get(
            f"https://{seen_on}/api/v1/accounts/lookup", params={"acct": f"{username}@{domain}"},
            headers={"Accept": "application/json"},
        )
        account = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(account, dict) or account.get("uri", author_actor_id) != author_actor_id:
        return None
    url = account.get("avatar_static") or account.get("avatar")
    if not isinstance(url, str) or not url.startswith("https://") or "/missing." in url:
        return None
    return await fetch_and_upload_media(http_client, request.app.state.synapse, url)


async def _handle_import(request: Request, *, sender: str, room_id: str, url: str) -> None:
    """Fetch a single post by its source URL and force-mirror it, regardless
    of whether anyone follows its author -- for pulling in one specific post
    someone links you to, without committing to following the account.
    Never duplicates a post that's already been mirrored by this or any
    other path (a follow, another import, ...). Replies with a matrix.to
    link so the sender can jump straight to the resulting event.

    If the post is a reply, its AP ancestor chain is walked UP to wherever
    we already track one -- importing/mirroring any untracked ancestor
    along the way, all the way to the conversation's true root if nothing
    in between is tracked either (see ``bridge.inbox_dispatch``'s
    ``_backfill_ancestor_chain``, the same machinery a live inbound reply
    into an untracked conversation already uses) -- and threads the
    requested post onto whatever that resolves to, in THAT parent's own
    room. Deliberately does not walk back DOWN to pull in the rest of that
    thread -- ``;backfill``, run inside the resulting room, covers that.

    Only when there's no ``inReplyTo`` at all, or the chain can't be
    resolved (a deleted/inaccessible ancestor, or one deeper than
    ``_resolve_ancestor_chain`` is willing to fetch), does this fall back
    to the original behavior: creating/reusing a Remote User Room for the
    post's own author exactly like ``follow`` does (minus actually
    following), and inviting the sender into it.

    A PeerTube ``Video`` URL is accepted too, imported via ``import_video``
    into a Remote User Room for its own author -- no reply-chain-walk
    applies (a video is never itself a reply), so this is otherwise the
    same standalone-author path a non-reply Note falls through to.

    Only for someone with a Profile Room (``may_import``), here as in the
    widget."""
    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    if not await may_import(request, sender):
        await _notice(request, room_id, IMPORT_NEEDS_PROFILE)
        return
    if not url:
        await _notice(request, room_id, f"Usage: {_COMMAND_PREFIX}import <fediverse post URL>")
        return
    if not url.startswith(("http://", "https://")):
        await _notice(request, room_id, "That doesn't look like a URL.")
        return

    http_client = request.app.state.http_client
    synapse = request.app.state.synapse
    repository = request.app.state.repository

    try:
        obj = await fetch_actor(request, url)
    except RemoteActorFetchError as exc:
        fallback_url = _pretty_post_url_fallback(url)
        if fallback_url is None:
            await _notice(request, room_id, f"Could not fetch {url}: {exc}")
            return
        try:
            obj = await fetch_actor(request, fallback_url)
        except RemoteActorFetchError:
            await _notice(request, room_id, f"Could not fetch {url}: {exc}")
            return

    if obj.get("type") not in ("Note", "Question", "Video", "Page"):
        await _notice(request, room_id, f"{url} doesn't look like a fediverse post (got {obj.get('type')!r}).")
        return

    author_actor_id = _note_author(obj)
    if not author_actor_id:
        await _notice(request, room_id, f"Could not determine who posted {url}.")
        return

    local_author_username = username_from_actor_url(config.bridge.public_base_url, author_actor_id)
    if local_author_username is not None:
        # A local actor's own post is already natively in Matrix, in their
        # own Profile Room -- there's nothing to "import" (and never a
        # ghost to invent for someone who already has a real Matrix
        # account; see resolve_and_invite_ghost's docstring). Just invite
        # into their real room instead, if they're linked at all.
        local_author = await repository.get_local_actor(local_author_username)
        if local_author is None or not local_author.room_id:
            await _notice(request, room_id, f"{url} looks like a local post, but that profile no longer exists.")
            return
        try:
            if not _importing_quietly.get():
                await invite_into_bridge_room(request.app, local_author.room_id, sender, bot_mxid)
        except SynapseError as exc:
            if exc.errcode != "M_FORBIDDEN":
                logger.warning("Could not invite %s to %s: %s", sender, local_author.room_id, exc)
        await _notice(
            request, room_id,
            f"{url} is a local post -- you've been invited to {local_author.room_id} instead of importing it.",
            html_message=(
                f"{html.escape(url)} is a local post -- you've been invited to "
                f"{room_pill_html(local_author.room_id)} instead of importing it."
            ),
        )
        return

    ap_object_id = obj.get("id")
    existing = await repository.get_federated_event_by_ap_object(ap_object_id) if ap_object_id else None
    if existing is not None:
        try:
            if not _importing_quietly.get():
                await invite_into_bridge_room(request.app, existing.room_id, sender, bot_mxid)
        except SynapseError as exc:
            if exc.errcode != "M_FORBIDDEN":
                logger.warning("Could not invite %s to %s: %s", sender, existing.room_id, exc)
        await _notice(
            request, room_id,
            f"Already imported: {matrix_to_link(existing.room_id, existing.event_id)}",
        )
        return

    if obj.get("type") == "Question":
        # Polls have no reply-chain-walk path (Mastodon's poll UI doesn't
        # offer replying to the poll object itself) -- straight to
        # import_question, which does its own ghost/room provisioning
        # (shared with live inbound poll mirroring; see its own docstring).
        try:
            author_doc = await fetch_actor(request, author_actor_id)
        except RemoteActorFetchError as exc:
            await _notice(request, room_id, f"Could not fetch the poll's author ({author_actor_id}): {exc}")
            return
        imported = await import_question(
            request, question=obj, author_actor_id=author_actor_id, author_doc=author_doc, inviter=None if _importing_quietly.get() else sender
        )
        if imported.federated_event is None:
            await _notice(request, room_id, f"Fetched {url}, but failed to post it into Matrix.")
            return
        await _notice(
            request, room_id,
            f"Imported: {matrix_to_link(imported.federated_event.room_id, imported.federated_event.event_id)}",
        )
        return

    if obj.get("type") == "Video":
        # Same reasoning as the Question branch above: no reply-chain-walk
        # concept applies to a video (it's never itself a reply to
        # anything), and unlike the standalone Note path below this reuses
        # ensure_remote_actor_room directly rather than duplicating its own
        # ghost/room provisioning inline -- see
        # project_peertube_channel_following_scoping on why that function
        # is already fully generic (Note/Question/Video alike). author_id
        # here is the video's first attributedTo entry (real PeerTube order
        # is owner Person, then channel Group -- see _note_author), the
        # same "first tracked-or-not attribution wins" convention already
        # used for plain post imports.
        try:
            author_doc = await fetch_actor(request, author_actor_id)
        except RemoteActorFetchError as exc:
            await _notice(request, room_id, f"Could not fetch the video's author ({author_actor_id}): {exc}")
            return
        remote_room, _ = await ensure_remote_actor_room(
            request, author_actor_id=author_actor_id, author_doc=author_doc, inviter=None if _importing_quietly.get() else sender
        )
        if remote_room is None:
            await _notice(request, room_id, f"Could not set up a room to import {url} into.")
            return
        new_federated_event = await import_video(
            request, video=obj, author_actor_id=author_actor_id, remote_room=remote_room
        )
        if new_federated_event is None:
            await _notice(request, room_id, f"Fetched {url}, but failed to post it into Matrix.")
            return
        await _notice(
            request, room_id,
            f"Imported: {matrix_to_link(new_federated_event.room_id, new_federated_event.event_id)}",
        )
        return

    if obj.get("type") == "Page":
        # A standalone Lemmy post -- belongs in its COMMUNITY's own shared
        # room (see bridge.lemmy_bridge), never a 1:1 Remote User Room the
        # way a Note/Video/Question's own author gets one: comments on it
        # (a later ;backfill, or live replies) are threaded against the
        # community room specifically. No reply-chain-walk concept applies
        # here either (a Page is never itself a reply -- only a Note/
        # comment can be).
        if not config.bridge.lemmy_communities_enabled:
            await _notice(request, room_id, "Lemmy community support isn't enabled on this bridge.")
            return
        community_actor_id = await _resolve_page_community(request, obj)
        if community_actor_id is None:
            await _notice(request, room_id, f"Could not tell which Lemmy community {url} belongs to.")
            return
        try:
            community_doc = await fetch_actor(request, community_actor_id)
        except RemoteActorFetchError as exc:
            await _notice(
                request, room_id, f"Could not fetch that post's community ({community_actor_id}): {exc}",
            )
            return
        community_room = await ensure_lemmy_community_room(
            request, community_actor_id=community_actor_id, actor_doc=community_doc,
        )
        if community_room is None:
            await _notice(request, room_id, f"Could not set up a room to import {url} into.")
            return
        new_federated_event = await import_lemmy_page(
            request, page=obj, author_actor_id=author_actor_id, community_room=community_room,
        )
        if new_federated_event is None:
            await _notice(request, room_id, f"Fetched {url}, but failed to post it into Matrix.")
            return
        try:
            if not _importing_quietly.get():
                await invite_into_bridge_room(request.app, community_room.room_id, sender, bot_mxid)
        except SynapseError as exc:
            if exc.errcode != "M_FORBIDDEN":
                logger.warning("Could not invite %s to %s: %s", sender, community_room.room_id, exc)
        await _notice(
            request, room_id,
            f"Imported: {matrix_to_link(new_federated_event.room_id, new_federated_event.event_id)}",
        )
        return

    # If this is a reply, walk its AP ancestor chain up to wherever we
    # already track one, importing/mirroring any untracked ancestor along
    # the way -- all the way up to the conversation's true root if nothing
    # in between is tracked either (same machinery _handle_create already
    # uses for a live inbound reply into an untracked conversation; see
    # _backfill_ancestor_chain's own docstring). Deliberately does NOT walk
    # back down again to pull in the rest of that thread -- ";backfill"
    # covers that, given a room in that thread to run it from. If this
    # resolves to a real parent, the requested post is threaded onto it (in
    # THAT parent's room, not necessarily a room of its own -- a reply
    # belongs in the conversation it's part of, same convention as every
    # other reply this bridge mirrors) instead of getting its own Remote
    # User Room at all.
    in_reply_to = obj.get("inReplyTo")
    parent: FederatedEvent | None = None
    reply_header_context: tuple[str | None, str | None, str] | None = None
    if in_reply_to:
        chain = await _resolve_ancestor_chain(request, in_reply_to)
        missing_ancestors: list[dict] = []
        if chain is not None:
            chain_parent, missing_ancestors = chain
            parent, _imported_root = await _backfill_ancestor_chain(request, chain_parent, missing_ancestors)
        if parent is None:
            # Couldn't actually thread it (chain unusable, or resolved fine
            # but importing the untracked root failed outright) -- same
            # fallback a live inbound reply gets from _handle_create: still
            # mark this as a reply, reusing the chain walk's own
            # already-fetched immediate parent when we have one instead of
            # a second, redundant fetch (see _resolve_reply_header_context's
            # own docstring -- this command used to have no such fallback
            # at all, mirroring bare with zero reply context whenever the
            # chain couldn't be walked).
            known_parent_note = missing_ancestors[-1] if missing_ancestors else None
            reply_header_context = await _resolve_reply_header_context(
                request, in_reply_to_ap=in_reply_to, obj=obj, known_parent_note=known_parent_note,
            )

    if parent is not None:
        new_federated_event = await _mirror_note_as_reply(request, obj, parent, author_actor_id)
        if new_federated_event is None:
            await _notice(request, room_id, f"Fetched {url}, but failed to post it into Matrix.")
            return
        try:
            if not _importing_quietly.get():
                await invite_into_bridge_room(request.app, new_federated_event.room_id, sender, bot_mxid)
        except SynapseError as exc:
            if exc.errcode != "M_FORBIDDEN":
                logger.warning("Could not invite %s to %s: %s", sender, new_federated_event.room_id, exc)
        await _notice(
            request, room_id,
            f"Imported: {matrix_to_link(new_federated_event.room_id, new_federated_event.event_id)}",
        )
        return

    # Not a reply, or its ancestor chain couldn't be resolved/imported at
    # all (deleted/inaccessible ancestor, or too deep) -- the original
    # standalone behavior: mirror into a Remote User Room dedicated to THIS
    # post's own author, creating one on demand.
    try:
        author_doc = await fetch_actor(request, author_actor_id)
    except RemoteActorFetchError as exc:
        await _notice(request, room_id, f"Could not fetch the post's author ({author_actor_id}): {exc}")
        return

    username = author_doc.get("preferredUsername") or author_actor_id.rstrip("/").rsplit("/", 1)[-1]
    domain = urlsplit(author_actor_id).hostname or ""
    if not domain:
        await _notice(request, room_id, f"Could not determine a domain for {author_actor_id}.")
        return
    localpart = ghost_localpart(config.appservice.user_prefix, username, domain)
    mxid = ghost_mxid(config.appservice.user_prefix, username, domain, config.synapse.server_name)

    remote_room = await repository.get_remote_actor_room(author_actor_id)
    if remote_room is None:
        display_name = resolve_actor_display_name(author_doc, username)
        icon_url = extract_icon_url(author_doc)
        avatar_mxc = await fetch_and_upload_media(http_client, synapse, icon_url) if icon_url else None
        if avatar_mxc is None:
            avatar_mxc = await _avatar_seen_on(request, author_actor_id, username, domain)
        banner_url = extract_banner_url(author_doc)
        banner_mxc = await fetch_and_upload_media(http_client, synapse, banner_url) if banner_url else None

        await ensure_ghost_user(
            synapse,
            repository,
            config,
            server_name=config.synapse.server_name,
            localpart=localpart,
            display_name=display_name,
            avatar_mxc=avatar_mxc,
        )
        await repository.record_ghost_profile(
            GhostProfile(
                actor_id=author_actor_id, display_name=display_name, icon_url=icon_url,
                mxid=mxid, handle=f"@{username}@{domain}",
            )
        )
        # A person a domain bot invites (bridge.inviting) is invited once the room exists.
        invite_now, invite_later = await creation_invites(request.app, mxid, [] if _importing_quietly.get() else [sender])
        new_room_id = await synapse.create_room(
            as_user_id=mxid,
            name=display_name or f"{username}@{domain}",
            topic=await bio_topic_content(
                request.app.state.http_client, request.app.state.synapse, request.app.state.repository,
                request.app.state.config, author_doc, f"Fediverse posts from {username}@{domain}",
            ),
            # See _handle_follow's identical reasoning: the bot is invited
            # into every Remote User Room, not just its own ghost -- and
            # made admin there too.
            invite=[*invite_now, bot_mxid],
            avatar_mxc=avatar_mxc,
            room_type=_SOCIAL_PROFILE_ROOM_TYPE,
            **await room_creation_join_kwargs(synapse, repository, config, base_join_rule=_KNOCK_JOIN_RULE),
            # bot_mxid kept at the same level as the ghost creator -- see
            # _establish_remote_follow's identical reasoning. events'
            # SOCIAL_PROFILE_USER_ID_STATE_TYPE override matches that same
            # function's identical reasoning too.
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
        await _send_bridge_info(
            request, room_id=new_room_id, actor_id=author_actor_id,
            as_user_id=mxid,
        )
        await _sync_remote_room_history_visibility(request, room_id=new_room_id)
        await _set_ghost_profile_room(request, mxid=mxid, room_id=new_room_id)
        await set_ghost_connections(
            request, mxid=mxid, room_id=new_room_id, handle=f"@{username}@{domain}",
            profile_url=extract_actor_url(author_doc),
        )
        await _set_profile_user_id(request, room_id=new_room_id, matrix_user_id=mxid, as_user_id=mxid)
        if banner_mxc:
            await _set_ghost_room_banner(request, room_id=new_room_id, ghost_user_id=mxid, banner_mxc=banner_mxc)
        await invite_after_creation(request.app, new_room_id, invite_later, mxid)
    else:
        try:
            if not _importing_quietly.get():
                await invite_into_bridge_room(request.app, remote_room.room_id, sender, remote_room.ghost_user_id)
        except SynapseError as exc:
            if exc.errcode != "M_FORBIDDEN":
                logger.warning("Could not invite %s to %s: %s", sender, remote_room.room_id, exc)

    # Plain top-level post (no inReplyTo at all, or the reply-chain handling
    # above couldn't resolve/import a parent to thread onto).
    mentions = await resolve_mention_pills(request, room_id=remote_room.room_id, note=obj)
    plain, safe_html = strip_to_matrix_message(
        obj.get("content") or "", mention_pills=mentions.pills, media_type=obj.get("mediaType"),
    )
    message_content: dict = {"msgtype": "m.text", "body": plain}
    if safe_html and safe_html != plain:
        message_content["format"] = "org.matrix.custom.html"
        message_content["formatted_body"] = safe_html
    if mentions.mentioned_locals:
        # A pill alone (the <a href="matrix.to/..."> above) only makes
        # the mention a clickable link -- an intentional mention
        # (MSC3952) is what actually highlights/notifies the tagged
        # user's client.
        message_content["m.mentions"] = {"user_ids": [a.matrix_user_id for a in mentions.mentioned_locals]}
    if reply_header_context is not None:
        header_plain, header_html = _render_reply_header(reply_header_context)
        message_content["body"] = f"{header_plain}\n\n{message_content['body']}".strip()
        message_content["format"] = "org.matrix.custom.html"
        existing_html = message_content.get("formatted_body") or (html.escape(plain) if plain else "")
        message_content["formatted_body"] = header_html + existing_html
    source_url = _source_post_url(obj)
    if source_url:
        message_content["external_url"] = source_url

    # Only the first attachment (if any) is embedded as real Matrix
    # media -- see attach_media_to_content's docstring for why the rest
    # are appended as plain links: an ActivityPub post always maps to
    # exactly one Matrix event.
    attachments = extract_attachments(obj)
    message_content, _ = await _attach_media_to_content(request, message_content, attachments)

    federation_config = request.app.state.config.federation
    try:
        event_id = await synapse.send_message_event(
            remote_room.room_id, message_content, as_user_id=remote_room.ghost_user_id,
            ts=resolve_event_ts(
                obj, max_clock_skew=federation_config.max_clock_skew,
                max_backdate_days=federation_config.max_backdate_days,
            ),
        )
    except SynapseError:
        logger.warning("Failed to import post from %s", author_actor_id, exc_info=True)
        await _notice(request, room_id, f"Fetched {url}, but failed to post it into Matrix.")
        return

    if ap_object_id:
        await repository.record_federated_event(
            FederatedEvent(
                event_id=event_id,
                room_id=remote_room.room_id,
                ap_object_id=ap_object_id,
                author_actor_id=author_actor_id,
            )
        )

    await notify_mentioned_locals(
        request,
        mentioned=mentions.mentioned_locals,
        room_id=remote_room.room_id,
        event_id=event_id,
        author_actor_id=author_actor_id,
    )

    await _notice(request, room_id, f"Imported: {matrix_to_link(remote_room.room_id, event_id)}")


def _reply_target_event_id(content: dict) -> str | None:
    """Find the event a ``;boost``/``;repost`` command was sent as a reply
    to -- covers both Matrix relation shapes (rich reply, thread reply),
    same as ``bridge.reply_bridge``'s own extraction. Duplicated rather than
    imported from there: ``reply_bridge`` imports ``message_addresses_bot``
    from this module, so the reverse import would be circular."""
    relates_to = content.get("m.relates_to") or {}
    if relates_to.get("rel_type") == "m.thread":
        in_reply_to = relates_to.get("m.in_reply_to") or {}
        return in_reply_to.get("event_id") or relates_to.get("event_id")
    in_reply_to = relates_to.get("m.in_reply_to") or {}
    return in_reply_to.get("event_id")


def _is_confirm_reply_body(body: str) -> bool:
    """Whether a reply's (already ``strip_reply_fallback``ed) body counts as
    confirming one of the bot's own "reply with confirm" warnings -- every
    ``;link group``/``;link community``/``;link profile``/``;delete ...``/
    etc. two-step confirmation flow in this module shares this single
    check, rather than each repeating its own literal ``== "confirm"``.
    Accepts a bare ``confirm`` (what every warning's own instructions say
    to type) AND ``;confirm`` (the configured command prefix + ``confirm``)
    -- never mentioned in the warning text itself, just quietly also
    recognized since a user naturally tried it anyway (confirmed live
    2026-11-01) and there's no reason not to let it work."""
    normalized = body.strip().lower()
    return normalized == "confirm" or normalized == f"{_COMMAND_PREFIX}confirm"


def _direct_reply_target_event_id(content: dict) -> str | None:
    """Like ``_reply_target_event_id``, but for ``;publish``/``;unpublish``/
    ``;edit`` specifically: these need the EXACT message being replied to
    (the video file itself), never a generic "somewhere in this thread"
    fallback to the thread root the way ``_reply_target_event_id`` does for
    ``;boost``/``;repost`` (where that's the right call: an ordinary
    Matrix thread reply really does relate to the thread's own root Note).
    Falling back to the thread root here risks resolving to a COMPLETELY
    UNRELATED piece of tracked content that just happens to share the same
    thread. Confirmed live 2026-07-25: a ``;publish`` sent as a generic
    "reply in thread" with no specific ``m.in_reply_to`` target fell back
    to the thread's own root event, which turned out to already be tracked
    as an unrelated Chat message's own ``FederatedEvent``, producing a
    false "already published" for a genuinely fresh video. Always requires
    a real ``m.in_reply_to.event_id``, regardless of ``rel_type``; returns
    None (never falls back to anything) if one isn't present."""
    relates_to = content.get("m.relates_to") or {}
    return (relates_to.get("m.in_reply_to") or {}).get("event_id")


async def _video_reply_target_federated_event(request: Request, content: dict) -> FederatedEvent | None:
    """Like ``_direct_reply_target_event_id``, but for ``;unpublish``/
    ``;edit``/``;replace video`` specifically -- these run AFTER a video is
    already published, so a real thread already exists under it, and an
    ordinary Matrix client's "reply in thread" sets ``m.in_reply_to`` to
    the thread's latest event (its own last ``;edit``, the bridge's own
    confirmation notice, ...), not the thread's root -- unlike
    ``;boost``/``;repost``, this is expected, everyday usage, not an edge
    case. Requiring an exact ``m.in_reply_to`` match alone (as
    ``_direct_reply_target_event_id`` does) rejects that ordinary case
    outright (confirmed live 2026-07-25: a genuine in-thread ``;edit``
    reply to the bridge's own prior notice was told to "reply to an
    already-published video").

    Falls back to the thread's root event ONLY when that root itself
    resolves to a tracked video ``FederatedEvent`` -- unlike
    ``_reply_target_event_id``'s unconditional thread-root fallback, this
    still refuses to match an unrelated tracked event that merely shares
    the thread (the exact failure mode ``_direct_reply_target_event_id``'s
    own docstring describes)."""
    repository = request.app.state.repository
    relates_to = content.get("m.relates_to") or {}
    direct = (relates_to.get("m.in_reply_to") or {}).get("event_id")
    if direct:
        federated = await repository.get_federated_event_by_matrix_event(direct)
        if federated is not None and "/videos/" in federated.ap_object_id:
            return federated
    if relates_to.get("rel_type") == "m.thread":
        root = relates_to.get("event_id")
        if root and root != direct:
            federated = await repository.get_federated_event_by_matrix_event(root)
            if federated is not None and "/videos/" in federated.ap_object_id:
                return federated
    return None


async def _resolve_poll_refresh_target(request: Request, content: dict) -> FederatedEvent | None:
    """Resolves whatever poll ``content`` was sent as a reply to -- either
    directly to the poll's own event, or to anything else inside its
    thread (most naturally the tallies reply itself, or a human reply),
    trying the specific reply target first and falling back to the
    thread's own root event id, since only the poll's own root event has a
    tracked ``FederatedEvent`` to resolve at all. ``None`` if ``content``
    isn't a reply/thread message at all, or resolves to nothing tracked.
    Shared by ``_handle_poll_refresh`` (";refresh poll") and bare
    ";refresh" (``_handle_refresh``, when run as a reply inside a poll's
    own thread instead of naming a ghost)."""
    repository = request.app.state.repository
    relates_to = content.get("m.relates_to") or {}
    candidate_ids: list[str] = []
    direct = (relates_to.get("m.in_reply_to") or {}).get("event_id")
    if direct:
        candidate_ids.append(direct)
    if relates_to.get("rel_type") == "m.thread":
        root = relates_to.get("event_id")
        if root and root not in candidate_ids:
            candidate_ids.append(root)

    for candidate_id in candidate_ids:
        target = await repository.get_federated_event_by_matrix_event(candidate_id)
        if target is not None:
            return target
    return None


async def _handle_poll_refresh(request: Request, *, room_id: str, content: dict) -> None:
    """";refresh poll" -- actively re-fetches a mirrored poll's own live AP
    object and refreshes its tallies reply / closed state right now,
    rather than only ever waiting for a push ``Update`` some remote
    implementations (confirmed for Pleroma/Akkoma) never send at all --
    see ``bridge.note_mirroring.refresh_poll_tallies``'s own docstring for
    the shared mechanism (the same one that already runs automatically
    right after a local vote)."""
    target = await _resolve_poll_refresh_target(request, content)
    if target is None:
        await _notice(
            request, room_id,
            f'Reply to a poll (or anything in its thread) with "{_COMMAND_PREFIX}refresh poll" '
            "to refresh its tallies.",
        )
        return

    if await refresh_poll_tallies(request, target=target):
        await _notice(request, room_id, "Refreshed.")
    else:
        await _notice(request, room_id, "Couldn't refresh that poll -- it may no longer be reachable.")


async def _is_poll(request: Request, target: FederatedEvent) -> bool:
    try:
        event = await request.app.state.synapse.get_event(target.room_id, target.event_id)
    except SynapseError:
        return False
    return event.get("type") == "org.matrix.msc3381.poll.start"


def _counts_refresh_text(wait: float | None) -> str | None:
    """What a refresh command says about a post's counts, given what
    ``refresh_counts`` returned."""
    if wait is None:
        return None
    if wait <= 0:
        return "Fetching its likes and reposts now."
    minutes = max(1, round(wait / 60))
    return (
        "Its likes and reposts were fetched in the last few minutes, so they'll be fetched again in about "
        f"{minutes} minute{'s' if minutes != 1 else ''}."
    )


async def _refresh_post(request: Request, *, room_id: str, target: FederatedEvent) -> None:
    """Bare ``;refresh`` as a reply to a mirrored post (or anything in its
    thread): a poll's tallies, and the post's likes, reposts and reactions
    (``bridge.post_counts``) at most once per
    ``bridge.post_counts_refresh_seconds``. Any local user, as for
    ``;refresh poll``; never touches anyone's profile."""
    lines: list[str] = []
    if await _is_poll(request, target):
        if await refresh_poll_tallies(request, target=target):
            lines.append("Refreshed the poll's tallies.")
        else:
            lines.append("Couldn't refresh that poll: it may no longer be reachable.")
    counts = _counts_refresh_text(refresh_counts(request, target.reposted_object_id or target.ap_object_id))
    if counts:
        lines.append(counts)
    await _notice(request, room_id, " ".join(lines) or "There's nothing to refresh on that post.")


async def _handle_counts_refresh(request: Request, *, room_id: str, content: dict) -> None:
    """``;refresh counts``: refetch a mirrored post's likes, reposts and
    reactions now (see ``_refresh_post``)."""
    target = await _resolve_poll_refresh_target(request, content)
    if target is None:
        await _notice(
            request, room_id, f'Reply to a post with "{_COMMAND_PREFIX}refresh counts" to refetch its likes and reposts.'
        )
        return
    text = _counts_refresh_text(refresh_counts(request, target.reposted_object_id or target.ap_object_id))
    await _notice(request, room_id, text or "There are no counts to refresh on that post.")


async def _handle_refresh(request: Request, *, sender: str, room_id: str, argument: str, content: dict) -> None:
    """``;refresh @user@instance.org`` (admin-only, or bare ``;refresh`` run
    inside that account's own Remote User Room, same "argument or implied
    by the room" convention as ``;follow`` -- see its own docstring; a
    tagged ghost mention pill or a bare Matrix ID both work here too, same
    as ``;follow`` -- see ``_resolve_tagged_ghost``/``_resolve_mxid_handle``)
    re-fetches a ghost's live ActivityPub actor document right now and
    brings everything this bridge keeps in sync with it up to date
    immediately, rather than waiting for whatever next triggers it
    naturally (a reply/reaction re-running ``sync_ghost_profile``, or an
    inbound ``Update`` the remote server may not even send -- Pleroma/Akkoma
    confirmed to never send one for a poll's own Question, and there's no
    reason to assume every implementation is better about a profile
    Update either):

    - The ghost's own Matrix display name/avatar -- only actually touched
      when the live document's value differs from what's already on
      record, same change-detection convention as sync_ghost_profile, so
      a repeat ;refresh with nothing genuinely changed doesn't re-upload
      the same avatar and show a spurious "changed their avatar" event.
    - The Remote User Room's name/avatar/banner (same change detection).
    - The MSC4462/MSC4607 connections profile field and the room's
      verified connections state, when
      ``bridge.msc4607_profile_connections`` is on. Nothing is cleared
      when it is off, and an older MSC4503 field is left as it is.
    - The room's ``history_visibility``, brought into line with the
      CURRENT ``bridge.world_readable_remote_rooms`` setting either way --
      see ``bridge.note_mirroring.sync_remote_room_history_visibility``.

    Bare ``;refresh`` (no argument) run as a reply inside a poll's own
    thread refreshes THAT poll instead -- same resolution and permission
    level (any local user, no admin check) as ``;refresh poll`` itself,
    and mutually exclusive with the ghost-profile refresh above: replying
    to refresh a poll never also touches anyone's profile (explicit user
    request 2026-07-11). Only falls through to the admin-gated
    ghost-profile behavior below when this ISN'T a reply that resolves to
    a tracked poll at all.

    ``;refresh guild``, run inside one of that guild's own Channel rooms,
    re-syncs its live channel list instead -- see ``_handle_refresh_guild``.
    Admin-gated, same as ``;refresh guild invite`` below: a Channel room
    isn't "owned" by anyone on the Matrix side the way a Profile Room is,
    and Channel rooms use MSC3083 RESTRICTED joins (see
    ``bridge.channel_bridge.ensure_channel_room``) -- any current member of
    the guild's Space can join one freely, no elevated power needed at all,
    so being present in one is a much weaker signal of trust than it looks.

    Bare ``;refresh`` run inside a mirrored Lemmy community room instead
    resyncs that community's own name/topic/avatar and moderator list right
    now (``bridge.lemmy_bridge.maybe_resync_community``, bypassing its
    usual debounce since this is an explicit request) -- same "not owned
    by anyone on the Matrix side" reasoning as guild Channel rooms, so no
    elevated power is required here either; the per-room resync lock still
    applies.
    """
    if argument.strip() == "guild":
        await _handle_refresh_guild(request, sender=sender, room_id=room_id)
        return

    if argument.strip().lower().startswith("guild invite "):
        await _handle_refresh_guild_invite(
            request, sender=sender, room_id=room_id, argument=argument.strip()[len("guild invite "):],
        )
        return

    if not argument.strip():
        owned_community = await request.app.state.repository.get_lemmy_community_by_room_id(room_id)
        if owned_community is not None:
            # Nothing remote to pull FROM -- we're the authoritative source
            # for this community, so a "resync" here just re-broadcasts
            # the current state (useful if an earlier delivery failed),
            # same as every other owned-community state push.
            await push_community_update(request, owned_community)
            await _notice(request, room_id, "Re-announced this community's current state to its followers.")
            return

        resynced = await maybe_resync_community(request, room_id=room_id, reason="manual", bypass_debounce=True)
        if resynced:
            await _notice(request, room_id, "Resyncing this community now.")
            return

        post_target = await _resolve_poll_refresh_target(request, content)
        if post_target is not None:
            await _refresh_post(request, room_id=room_id, target=post_target)
            return

    if not await _is_matrix_admin(request, sender):
        await _notice(request, room_id, "Only a Matrix server admin can refresh a ghost's profile.")
        return

    config = request.app.state.config
    http_client = request.app.state.http_client
    synapse = request.app.state.synapse
    repository = request.app.state.repository

    tagged_ghost = await _resolve_tagged_ghost(request, content)
    handle = argument.strip()
    if tagged_ghost is not None:
        remote_room = await repository.get_remote_actor_room(tagged_ghost.actor_id)
        if remote_room is None:
            await _notice(request, room_id, f"{tagged_ghost.handle} isn't a ghost on this bridge yet.")
            return
    elif handle:
        mxid_match = await _resolve_mxid_handle(request, handle)
        if mxid_match is not None:
            remote_actor_id, handle, local_record = mxid_match
            if local_record is not None:
                await _notice(request, room_id, f"{handle} is a local bridge user, not a ghost -- nothing to refresh.")
                return
        else:
            try:
                remote_actor_id = await resolve_remote_actor_id(http_client, handle)
            except WebfingerNotFoundError:
                await _notice(request, room_id, f"Couldn't find {handle} -- check the handle and try again.")
                return
            except WebfingerUnreachableError:
                await _notice(request, room_id, f"Couldn't reach {handle}'s server right now -- try again in a bit.")
                return
            except WebfingerError as exc:
                await _notice(request, room_id, f"Could not resolve {handle}: {exc}")
                return
        remote_room = await repository.get_remote_actor_room(remote_actor_id)
        if remote_room is None:
            await _notice(request, room_id, f"{handle} isn't a ghost on this bridge yet.")
            return
    else:
        remote_room = await repository.get_remote_actor_room_by_room_id(room_id)
        if remote_room is None:
            await _notice(
                request, room_id,
                f"Usage: {_COMMAND_PREFIX}refresh @user@instance.org (or run this with no argument inside "
                "that account's own room)",
            )
            return
        remote_actor_id = remote_room.actor_id

    try:
        actor_doc = await fetch_actor(request, remote_actor_id)
    except RemoteActorFetchError as exc:
        await _notice(request, room_id, f"Could not fetch {remote_actor_id}: {exc}")
        return

    mxid = remote_room.ghost_user_id
    username = actor_doc.get("preferredUsername") or remote_actor_id.rstrip("/").rsplit("/", 1)[-1]
    domain = urlsplit(remote_actor_id).hostname or ""
    display_name = resolve_actor_display_name(actor_doc, username)
    icon_url = extract_icon_url(actor_doc)
    banner_url = extract_banner_url(actor_doc)

    # Compared against what's already on record (same convention as
    # sync_ghost_profile) rather than unconditionally re-fetching/
    # re-uploading/re-setting every single time -- Synapse mints a brand
    # new mxc:// for every upload even of byte-identical content, so
    # skipping this check would re-upload the SAME avatar on every
    # ;refresh and show it as a spurious "changed their avatar" event in
    # the room and the ghost's own membership, even when nothing on the
    # ActivityPub side actually changed (confirmed live 2026-07-10).
    name_changed = display_name != remote_room.display_name
    icon_changed = icon_url != remote_room.icon_url
    banner_changed = banner_url != remote_room.banner_url

    avatar_mxc = await fetch_and_upload_media(http_client, synapse, icon_url) if icon_changed and icon_url else None
    banner_mxc = (
        await fetch_and_upload_media(http_client, synapse, banner_url) if banner_changed and banner_url else None
    )

    # Ghost's own Matrix profile.
    formatted_body = None
    if name_changed or avatar_mxc:
        formatted_body = await set_ghost_profile(
            http_client, synapse, repository, config, actor_id=remote_actor_id, mxid=mxid,
            display_name=display_name if name_changed else None, avatar_mxc=avatar_mxc, tag=actor_doc.get("tag") or [],
        )

    # The Remote User Room's own name/avatar/banner.
    if name_changed:
        try:
            await synapse.send_state_event(
                remote_room.room_id, "m.room.name", "", room_name_content(display_name, formatted_body), as_user_id=mxid
            )
        except SynapseError:
            logger.info("Could not refresh room name for %s", remote_room.room_id, exc_info=True)
    if avatar_mxc:
        try:
            await synapse.send_state_event(
                remote_room.room_id, "m.room.avatar", "", {"url": avatar_mxc}, as_user_id=mxid
            )
        except SynapseError:
            logger.info("Could not refresh room avatar for %s", remote_room.room_id, exc_info=True)
    if banner_mxc:
        await _set_ghost_room_banner(request, room_id=remote_room.room_id, ghost_user_id=mxid, banner_mxc=banner_mxc)
    # The bio as the topic, with its custom emoji, when that setting is on.
    await sync_bio_topic(
        http_client, synapse, repository, config, room_id=remote_room.room_id, mxid=mxid, actor_doc=actor_doc,
    )

    # MSC4462/MSC4607 connections, when bridge.msc4607_profile_connections
    # is on. An older MSC4503 field stays as it is.
    handle_str = f"@{username}@{domain}"
    await set_ghost_connections(
        request, mxid=mxid, room_id=remote_room.room_id, handle=handle_str,
        profile_url=extract_actor_url(actor_doc),
    )

    # bridge.world_readable_remote_rooms: "converge to the current
    # setting either way" treatment, not just applied once
    # at room creation and then forgotten.
    await _sync_remote_room_history_visibility(request, room_id=remote_room.room_id)

    # Keep this bridge's own cached bookkeeping (used by sync_ghost_profile
    # and every other reply/reaction-driven sync) from immediately treating
    # this as "changed again" the next time one of those runs.
    await repository.record_ghost_profile(
        GhostProfile(actor_id=remote_actor_id, display_name=display_name, icon_url=icon_url, mxid=mxid, handle=handle_str)
    )
    await repository.register_remote_actor_room(
        dataclasses.replace(remote_room, display_name=display_name, icon_url=icon_url, banner_url=banner_url)
    )

    await _notice(request, room_id, f"Refreshed {handle_str}.")


async def _handle_refresh_guild(request: Request, *, sender: str, room_id: str) -> None:
    """``;refresh guild``, run inside a joined guild's own Space or one of
    its Channel rooms -- re-fetches that guild's live ``channels``
    collection right now and creates a Matrix room for any channel added
    since it was joined (or since the last refresh), rather than waiting
    for a new channel's first message to trigger lazy discovery (see
    ``bridge.channel_bridge.maybe_handle_channel_message``'s own docstring
    on why that's the only OTHER way this bridge ever finds out -- Shoot
    itself never federates channel creation at all, confirmed by reading
    its own source). Useful specifically for an empty new channel nobody's
    posted in yet, which lazy discovery alone would never surface -- also
    the way to recover a Channel room ensure_channel_room finds tombstoned
    (see its own docstring) if that Channel room's client won't even let
    you type a message into it to ask, which most won't; the guild's Space
    is always still a live, postable room to run this from instead.

    Admin-gated -- see ``_handle_refresh``'s own docstring for why being
    present in a Channel room isn't a meaningful trust signal here."""
    if not await _is_matrix_admin(request, sender):
        await _notice(request, room_id, "Only a Matrix server admin can refresh a guild's channel list.")
        return

    repository = request.app.state.repository
    channel_room = await repository.get_channel_room_by_room_id(room_id)
    guild_actor_id = (
        channel_room.guild_actor_id if channel_room is not None
        else await repository.get_guild_by_space_room_id(room_id)
    )
    if guild_actor_id is None:
        await _notice(
            request, room_id,
            f'"{_COMMAND_PREFIX}refresh guild" only works inside a joined guild\'s own Space or one of '
            "its Channel rooms.",
        )
        return

    # Deferred: bridge.channel_bridge already imports from bridge.commands
    # (message_addresses_bot, _collect_recent_items -- both deferred
    # themselves for the identical reason), so importing from there at
    # module level here would be circular.
    from bridge.channel_bridge import sync_guild_channels

    channels, problems = await sync_guild_channels(request, guild_actor_id)
    if not channels:
        await _notice(request, room_id, "Couldn't refresh that guild's channel list -- it may not be reachable.")
        return

    summary = f"Refreshed -- {len(channels)} channel(s) known now."
    if problems:
        summary += " But " + "; ".join(problems) + "."
    await _notice(request, room_id, summary)


async def _handle_refresh_guild_invite(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """``;refresh guild invite CODE@domain``, run inside a joined guild's
    own Space or one of its Channel rooms (admin-only, unlike bare
    ``;refresh guild`` above -- this drives a real federated side effect
    for every future joiner, not just a re-fetch): stores ``CODE@domain``
    on the guild's Space (``bridge.spaces.set_guild_invite_code``) so a
    Matrix user joining the Space or any of its Channel rooms afterward
    is automatically joined to the guild over ActivityPub too (see
    ``bridge.membership.maybe_handle_join``) -- no ``;joinguild`` needed
    from them.

    Also resyncs right now: any CURRENT local member of the guild's Space
    who doesn't already have their own accepted Follow gets one sent with
    this code immediately (see ``_resync_guild_members``), rather than
    waiting for them to leave and rejoin -- covers both a stale/expired
    code being replaced, and anyone who joined before an invite code was
    ever stored at all."""
    if not await _is_matrix_admin(request, sender):
        await _notice(request, room_id, "Only a Matrix server admin can set a guild's invite code.")
        return

    repository = request.app.state.repository
    channel_room = await repository.get_channel_room_by_room_id(room_id)
    guild_actor_id = (
        channel_room.guild_actor_id if channel_room is not None
        else await repository.get_guild_by_space_room_id(room_id)
    )
    if guild_actor_id is None:
        await _notice(
            request, room_id,
            f'"{_COMMAND_PREFIX}refresh guild invite" only works inside a joined guild\'s own Space or one '
            "of its Channel rooms.",
        )
        return

    argument = argument.strip()
    if "@" not in argument:
        await _notice(request, room_id, f"Usage: {_COMMAND_PREFIX}refresh guild invite CODE@guild.example.com")
        return
    code, domain = argument.split("@", 1)
    code = code.removeprefix("invite:")

    _ok, message = await _execute_set_guild_invite_code(request, guild_actor_id=guild_actor_id, code=code, domain=domain)
    await _notice(request, room_id, message)


async def _execute_set_guild_invite_code(
    request: Request, *, guild_actor_id: str, code: str, domain: str,
) -> tuple[bool, str]:
    """Core of ``;refresh guild invite``: stores ``code``/``domain`` on
    the guild's Space (``bridge.spaces.set_guild_invite_code``) and
    resyncs any CURRENT local member who doesn't already have an
    accepted Follow for this guild (``_resync_guild_members``). Shared by
    the room-scoped command above and the widget's own Guilds-list
    invite-code management (``widget_set_guild_invite_code``), which has
    no guild Space/Channel room to resolve ``guild_actor_id`` from the
    way the command does -- it already has it directly off the
    membership list it's rendering. Returns ``(ok, message)``, the same
    notice text either caller shows verbatim."""
    repository = request.app.state.repository
    space_room_id = await repository.get_guild_space(guild_actor_id)
    if space_room_id is None:
        return False, "This guild has no Matrix Space on record -- something's gone wrong."

    await set_guild_invite_code(request, space_room_id=space_room_id, code=code, domain=domain)

    joined, failed = await _resync_guild_members(
        request, guild_actor_id=guild_actor_id, space_room_id=space_room_id, code=code, domain=domain,
    )
    summary = "Invite code set for this guild."
    if joined or failed:
        summary += f" Resynced {joined} member(s) who hadn't joined over ActivityPub yet"
        if failed:
            summary += f" ({failed} couldn't be joined -- they'll need to run {_COMMAND_PREFIX}joinguild themselves)"
        summary += "."
    return True, summary


async def widget_set_guild_invite_code(
    request: Request, *, matrix_user_id: str, guild_actor_id: str, code: str, domain: str,
) -> tuple[bool, str]:
    """Sets a guild's stored invite code from the widget's own Guilds
    list -- same mechanics and admin-gating as ``;refresh guild invite``
    (``_execute_set_guild_invite_code``), just resolved directly from
    ``guild_actor_id`` instead of requiring the guild's own Space/Channel
    room to run the command from."""
    if not await _is_matrix_admin(request, matrix_user_id):
        return False, "Only a Matrix server admin can set a guild's invite code."
    code = code.strip().removeprefix("invite:")
    domain = domain.strip()
    if not code or not domain:
        return False, "Both a code and a domain are required."
    return await _execute_set_guild_invite_code(request, guild_actor_id=guild_actor_id, code=code, domain=domain)


async def _resync_guild_members(
    request: Request, *, guild_actor_id: str, space_room_id: str, code: str, domain: str,
) -> tuple[int, int]:
    """Sends a fresh guild-join Follow (``send_guild_join_follow``) for
    every CURRENT Matrix member of ``space_room_id`` who has a linked
    profile but no accepted membership for ``guild_actor_id`` yet -- the
    bot and any ghost are skipped (never real candidates), same as
    everywhere else this bridge distinguishes a genuine local Matrix user
    from either of those. Returns ``(sent, failed)`` counts. Best-effort
    per member: one failure doesn't stop the sweep, matching the rest of
    this bridge's own bulk operations."""
    repository = request.app.state.repository
    config = request.app.state.config
    synapse = request.app.state.synapse
    bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"

    try:
        member_mxids = await synapse.get_joined_members(space_room_id, as_user_id=bot_mxid)
    except SynapseError:
        return 0, 0

    sent = 0
    failed = 0
    for mxid in member_mxids:
        if is_own_bot(mxid, config) or mxid.startswith(f"@{config.appservice.user_prefix}"):
            continue
        actor_record = await repository.get_local_actor_by_matrix_id(mxid)
        if actor_record is None:
            continue  # no linked profile -- can't join them over ActivityPub at all
        if await repository.get_guild_membership(actor_record.username, guild_actor_id) is not None:
            continue  # already a real member
        try:
            await send_guild_join_follow(request, actor_record=actor_record, code=code, domain=domain)
            sent += 1
        except GuildJoinError:
            failed += 1
    return sent, failed


async def handle_guild_auto_join(request: Request, *, guild_actor_id: str, matrix_user_id: str) -> None:
    """Background half of the invite-code-driven auto-join (see
    ``bridge.membership.maybe_handle_join``, ``bridge.spaces.set_guild_invite_code``):
    joins ``matrix_user_id`` to ``guild_actor_id`` over ActivityPub using
    whatever invite code is currently stored on its Space, the moment
    they join that Space or one of its Channel rooms themselves -- no
    ``;joinguild`` needed from them.

    Nobody explicitly asked for THIS particular attempt (it's triggered
    by an ordinary room join, not a command), so failures are DMed rather
    than posted as a room notice -- same reasoning ``_run_auto_backfill``'s
    own docstring gives for its own failures. Silently returns (no DM at
    all) once already a real member -- covers a redelivered/duplicate
    join event racing this same check twice, and anyone this bridge's own
    ``_resync_guild_members`` sweep already caught up separately."""
    repository = request.app.state.repository
    actor_record = await repository.get_local_actor_by_matrix_id(matrix_user_id)
    if actor_record is None:
        await notify_user(
            request, matrix_user_id=matrix_user_id,
            content={
                "msgtype": "m.text",
                "body": "You joined a bridged Shoot guild, but without a linked fediverse profile your "
                f'messages there won\'t reach Shoot at all. Run "{_COMMAND_PREFIX}link profile" and then '
                f'"{_COMMAND_PREFIX}joinguild CODE@domain" yourself to fix that.',
            },
        )
        return
    if await repository.get_guild_membership(actor_record.username, guild_actor_id) is not None:
        return

    space_room_id = await repository.get_guild_space(guild_actor_id)
    if space_room_id is None:
        return  # shouldn't happen -- the caller only resolves guild_actor_id via an already-known Space
    invite = await get_guild_invite_code(request, space_room_id)
    if invite is None:
        return  # no invite code stored on this guild's Space -- nothing to auto-join with
    code, domain = invite

    try:
        await send_guild_join_follow(request, actor_record=actor_record, code=code, domain=domain)
    except GuildJoinError as exc:
        logger.info("Auto-join to guild %s failed for %s: %s", guild_actor_id, matrix_user_id, exc.notice)
        await notify_user(
            request, matrix_user_id=matrix_user_id,
            content={
                "msgtype": "m.text",
                "body": f"Couldn't automatically join you to that guild ({exc.notice}) -- run "
                f'"{_COMMAND_PREFIX}joinguild CODE@domain" yourself with a current invite code.',
            },
        )


async def _handle_repost(
    request: Request, *, sender: str, room_id: str, content: dict, caption: str, event_id: str | None,
) -> None:
    """Repost the fediverse post ``;repost`` (or its undocumented ``;boost``
    alias) was sent as a reply to -- MSC4501 models a caption-less repost
    and one WITH added commentary (a "quote-post" in Mastodon/Fediverse
    terms) as the same underlying ``social.repost`` relation, just with or
    without inline content, so this bridge merges them into one command the
    same way (renamed/unified 2026-07-11; ``;boost`` used to be this
    caption-less half's own separate, since-retired command):

    - No caption (bare ``;repost``, or ``;boost``): a real ``Announce`` of
      the original -- see ``bridge.reaction_bridge.send_repost``, the exact
      same function reacting with 🔁 already calls, so a command-triggered
      repost and a reaction-triggered one are indistinguishable afterwards
      (same "you reposted" card, same ``ReactionRecord``, same Undo path).
    - A caption (``;repost <your caption>``): a brand new ``Create`` of the
      sender's own, with ``caption`` as its text, so it carries commentary
      an Announce has no room for. Marked as quoting the original via
      ``Note.quote_uri`` (see its docstring) for AP receivers that render
      an actual quote card, with a plain link still appended to the content
      for ones that don't.

    Delivered and recorded like an ordinary top-level post (see
    ``bridge.profile_posts``) either way, but the bot's own rendering of it
    always posts into the sender's OWN Profile Room specifically -- never
    wherever the command happened to be run from (most commonly a reply to
    the original post inside ITS OWN author's Remote User Room), which
    would otherwise read as a notification landing in a room that isn't the
    reposter's timeline at all, and that their own followers -- the actual
    intended audience -- aren't even in. A plain "Reposted." notice still
    goes wherever the command was run, but only when that's a different
    room, so the sender gets some acknowledgement there too. With a
    caption, that rendering is the caption, then an "X reposted Y's post"
    line (pills -- see ``actor_html_with_avatar``) and a preview of the
    original underneath: a real image/video attachment if the original
    post had one (see ``build_preview_media_content`` -- Element X doesn't
    render one embedded in a caption's own HTML at all), otherwise a
    ``<blockquote>`` of its text, not a bare appended link.

    Every notice this sends (including the usage/error ones, and the final
    "Reposted." ack) replies to the command message itself, in the same
    thread if it was sent as a thread reply -- see
    ``_command_reply_relates_to``."""
    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    repository = request.app.state.repository
    relates_to = _command_reply_relates_to(content, event_id)

    target_event_id = _reply_target_event_id(content)
    caption = caption.strip()
    if not target_event_id:
        await _notice(
            request, room_id,
            f'Reply to a fediverse post with "{_COMMAND_PREFIX}repost" (or "{_COMMAND_PREFIX}repost '
            '<your caption>" to add your own commentary) to repost it.',
            relates_to=relates_to,
        )
        return

    parent = await repository.get_federated_event_by_matrix_event(target_event_id)
    if parent is None:
        # Not a federated post we track -- but it might still be a
        # SIBLING bridge's own ghost mirroring in native Bluesky/Nostr
        # content (see bridge.reaction_bridge.send_cross_bridge_quote, the
        # same cross-bridge path reacting with 🔁 uses). A reply's target
        # is always an event in the SAME room the reply itself was sent in
        # (Matrix's own reply/thread relations have no cross-room form),
        # so target_event_id is looked up in room_id directly.
        target_sender: str | None = None
        try:
            target_event = await request.app.state.synapse.get_event(room_id, target_event_id, as_user_id=bot_mxid)
            target_sender = target_event.get("sender")
        except SynapseError:
            pass
        if not (target_sender and is_foreign_bridge_user(target_sender, config)):
            await _notice(
                request, room_id,
                "That message isn't a fediverse post I'm tracking, so there's nothing to repost.",
                relates_to=relates_to,
            )
            return

        actor_record = await resolve_acting_identity(request, sender=sender, room_id=room_id)
        if actor_record is None:
            await _notice(
                request, room_id, f'Link a profile first: run "{_COMMAND_PREFIX}link profile".',
                relates_to=relates_to,
            )
            return

        from bridge.reaction_bridge import send_cross_bridge_quote

        await send_cross_bridge_quote(
            request, actor_record=actor_record, target_room_id=room_id, target_event_id=target_event_id,
            caption=caption, reactor_matrix_user_id=sender, matrix_event_id=event_id,
        )
        if room_id != actor_record.room_id:
            await _notice(request, room_id, "Reposted.", relates_to=relates_to)
        return

    actor_record = await resolve_acting_identity(request, sender=sender, room_id=room_id)
    if actor_record is None:
        await _notice(
            request, room_id, f'Link a profile first: run "{_COMMAND_PREFIX}link profile".', relates_to=relates_to,
        )
        return

    if not caption:
        # Bare repost -- exactly what reacting with 🔁 already does; see
        # send_repost's own docstring for why this is shared code, not a
        # separate implementation. Imported locally (not at module level)
        # to avoid a circular import: bridge.reaction_bridge itself
        # imports from this module (is_third_party_still_allowed), same
        # reasoning bridge.reply_bridge's own docstring gives for why IT
        # duplicates rather than imports a helper from here.
        from bridge.reaction_bridge import send_repost

        await send_repost(
            request, actor_record=actor_record, parent=parent, matrix_event_id=event_id,
            room_id=room_id, reactor_matrix_user_id=sender,
        )
        if room_id != actor_record.room_id:
            await _notice(request, room_id, "Reposted.", relates_to=relates_to)
        return

    # Same reasoning as send_repost: repost the actual original post/author,
    # not a mirrored repost message's own Announce-activity bookkeeping.
    target_object_id = parent.reposted_object_id or parent.ap_object_id
    target_author_actor_id = parent.reposted_author_actor_id or parent.author_actor_id

    base = config.bridge.public_base_url
    own_actor_id = actor_url(base, actor_record.username)

    body, mention_tags, mention_cc = await resolve_pill_mentions(request, caption, content)
    already_tagged = {tag["name"].lstrip("@").lower() for tag in mention_tags if tag.get("name")}
    plaintext_tags, plaintext_cc = await resolve_plaintext_mentions(request, body, already_tagged=already_tagged)
    mention_tags += plaintext_tags
    mention_cc += plaintext_cc
    already_tagged = {tag["name"].lstrip("@").lower() for tag in mention_tags if tag.get("name")}
    body, mxid_tags, mxid_cc = await resolve_plaintext_mxid_mentions(request, body, already_tagged=already_tagged)
    mention_tags += mxid_tags
    mention_cc += mxid_cc
    mention_links = {tag["name"]: tag["href"] for tag in mention_tags if tag.get("name") and tag.get("href")}
    emoji_tags = await extract_outbound_emoji_tags(repository, base, content.get("formatted_body"))

    note_id = f"{own_actor_id}/notes/{uuid.uuid4().hex}"
    published = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Shared with bridge.activitypub.routes's outbox/get_note
    # reconstruction (see build_repost_note_content's docstring) so a
    # re-fetch of this same post can never drift from what actually went
    # out here.
    note_html = build_repost_note_content(body, target_object_id, mention_links)
    note = Note(
        id=note_id,
        attributed_to=own_actor_id,
        content=note_html,
        published=published,
        to=[AS_PUBLIC],
        cc=[followers_url(base, actor_record.username), target_author_actor_id, *mention_cc],
        tag=mention_tags + emoji_tags,
        quote_uri=target_object_id,
    )
    create_activity = Activity(
        id=f"{note_id}/activity", type="Create", actor=own_actor_id, object=note,
        published=published, to=note.to, cc=note.cc,
    )
    activity_dict = create_activity.to_dict()

    # Fanned out (asyncio.gather) rather than one recipient at a time -- see
    # bridge.profile_posts.maybe_distribute_profile_post's own fan-out
    # comment for why a sequential loop here would scale with recipient
    # count instead of with the slowest single delivery.
    recipients = list(dict.fromkeys([own_actor_id, target_author_actor_id, *mention_cc]))
    recipients = [r for r in recipients if r]
    await asyncio.gather(*(
        deliver_to_actor_or_followers(
            request, target_actor_id=target_actor_id, activity=activity_dict,
            key_id=main_key_id(base, actor_record.username), private_key_pem=actor_record.private_key_pem,
        )
        for target_actor_id in recipients
    ))

    # The real (possibly mirrored-copy) Matrix event for the ORIGINAL post,
    # not necessarily `parent` itself -- `parent` is whatever message the
    # ";repost" command was sent as a reply to, which (same reasoning as
    # send_repost) might itself be a mirrored repost's own card rather than
    # the original post. Falls back to `parent` in the (shouldn't-happen)
    # case that lookup somehow misses.
    preview_target = await repository.get_federated_event_by_ap_object(target_object_id) or parent
    # Only ever reaches a real inbox to notify through when the target is
    # genuinely remote -- a LOCAL target's "delivery" above loops back into
    # our own inbound handler and is dropped (see
    # deliver_to_actor_or_followers's own docstring), same reasoning as
    # bridge.reaction_bridge.send_repost's own identical call.
    # _notify_post_owner already no-ops for anything but a genuinely local
    # target, so this is safe to call unconditionally.
    if target_author_actor_id and target_author_actor_id != own_actor_id:
        await _notify_post_owner(
            request, target=preview_target, actor_id=own_actor_id, actor_doc={}, verb_phrase="reposted your post",
        )
    preview_text, preview_full_content, preview_image, preview_video = await _fetch_post_preview(
        request, preview_target
    )
    post_link = matrix_to_link(preview_target.room_id, preview_target.event_id, via=[config.synapse.server_name])

    # preview_text alongside preview media means the post had BOTH media
    # and a real caption (_fetch_post_preview only returns caption-worthy
    # text for media posts) -- quote the caption AND attach the media
    # preview, same as bridge.reaction_bridge.send_repost's identical card.
    quote_html = quote_block_html(preview_text, preview_full_content or {})

    _, reposter_html = await actor_html_with_avatar(request, own_actor_id)
    original_handle, original_author_html = await actor_html_with_avatar(request, target_author_actor_id)
    _, original_displayname, original_sender = await resolve_actor_matrix_identity(
        request, target_author_actor_id
    )

    plain_body = f"\U0001F501 reposted {original_handle}'s post:"
    if preview_text:
        plain_body += f"\n> {preview_text}"
    plain_body += f"\n{post_link}"
    plain_body = f"{caption}\n\n{plain_body}"

    post_pill_html = f'<a href="{html.escape(post_link, quote=True)}">post</a>'
    caption_html = f"<p>{html.escape(caption)}</p>"
    formatted_caption = (
        caption_html
        + f"<p>\U0001F501 {reposter_html} reposted {original_author_html}'s {post_pill_html}:</p>{quote_html}"
    )
    echo_content = build_preview_media_content(
        plain_body=plain_body, formatted_caption=formatted_caption,
        preview_image=preview_image, preview_video=preview_video,
    )
    # Same reasoning as bridge.reaction_bridge.send_repost's identical
    # addition: a real web permalink for the ORIGINAL post, so a sibling
    # bridge sharing this room can build its own link/repost without a
    # separate (room-visibility-dependent) fetch of its own.
    echo_content["external_url"] = (preview_full_content or {}).get("external_url") or target_object_id
    if config.bridge.set_msc4501_relates_to and preview_full_content and original_sender is not None:
        echo_content[SOCIAL_RELATES_TO_FIELD] = social_relates_to(
            SOCIAL_REL_TYPE_REPOST,
            event_id=preview_target.event_id, room_id=preview_target.room_id,
            sender=original_sender, displayname=original_displayname, content=preview_full_content,
            via=[config.synapse.server_name],
        )
        # A compliant client's replacement for body/formatted_body: just the
        # reposter's OWN caption, without the "🔁 reposted X's post: ..."
        # tail appended above -- see SOCIAL_BODY_FIELD's own docstring. This
        # branch only runs with a real caption (the bare-repost case returns
        # via send_repost long before here), so it's never empty.
        echo_content[SOCIAL_BODY_FIELD] = caption
        echo_content[SOCIAL_FORMATTED_BODY_FIELD] = caption_html
    # Always lands in the reposter's OWN Profile Room -- never wherever the
    # command happened to be run from (e.g. a reply inside the ORIGINAL
    # author's Remote User Room, replying to their own mirrored post there),
    # which would otherwise post what reads as a self-notification into a
    # room that isn't the reposter's own timeline at all, and that their own
    # followers (the actual intended audience) aren't even in.
    destination_room_id = actor_record.room_id
    try:
        echo_event_id = await request.app.state.synapse.send_message_event(
            destination_room_id, echo_content, as_user_id=bot_mxid
        )
    except SynapseError:
        logger.warning("Failed to post repost echo in %s", destination_room_id, exc_info=True)
        return

    await repository.record_federated_event(
        FederatedEvent(
            event_id=echo_event_id, room_id=destination_room_id, ap_object_id=note_id, author_actor_id=own_actor_id,
            # So a re-dereference of this Note (see
            # bridge.activitypub.routes.get_note) still knows it's a quote
            # and can put quoteUri back on the reconstructed object --
            # without this, a receiver that re-fetches the Note fresh
            # (rather than trusting the originally-delivered Create's
            # embedded copy) would see a plain post with no quote at all.
            reposted_object_id=target_object_id, reposted_author_actor_id=target_author_actor_id,
        )
    )
    if room_id != destination_room_id:
        await _notice(request, room_id, "Reposted.", relates_to=relates_to)


async def _reinvite_to_profile_and_space(
    request: Request, *, sender: str, room_id: str, actor_record: ActorRecord,
) -> None:
    """Best-effort re-invite ``sender`` (already linked, per
    ``actor_record``) back into their own Profile Room and Fediverse
    space -- user-requested 2026-09-29 (issue #9): a Matrix account
    deactivation force-leaves every room it's in (confirmed against
    Synapse's own admin docs), but the bridge's own linked-identity record
    survives that untouched (nothing auto-unlinks on the owner leaving
    their own Profile Room -- see ``bridge.membership.maybe_handle_leave``'s
    own docstring), so a later-reactivated account is still fully linked,
    just no longer a member of either room. Harmless to run even when
    they're still a member of both -- inviting an existing member is just
    a no-op 403 (``M_FORBIDDEN``), swallowed the same way every other
    re-invite path in this codebase already does."""
    config = request.app.state.config
    bot_mxid = _bot_mxid(config)

    try:
        await invite_into_bridge_room(request.app, actor_record.room_id, sender, bot_mxid)
    except SynapseError as exc:
        if exc.errcode != "M_FORBIDDEN":
            logger.warning("Could not re-invite %s to their profile room %s: %s", sender, actor_record.room_id, exc)

    space_room_id = await ensure_user_space(request, matrix_user_id=sender)
    if space_room_id is not None:
        try:
            await invite_into_bridge_room(request.app, space_room_id, sender, bot_mxid)
        except SynapseError as exc:
            if exc.errcode != "M_FORBIDDEN":
                logger.warning("Could not re-invite %s to their Fediverse space %s: %s", sender, space_room_id, exc)

    await _notice(
        request, room_id,
        f"{sender} is already linked as {domains.handle(actor_record.username, at=False)} -- sent a fresh "
        f"invite to your profile room ({actor_record.room_id}) and your Fediverse space"
        + (f" ({space_room_id})." if space_room_id else " (couldn't reach it, sorry).")
        + " Already a member of either? That invite is just a harmless no-op.",
        html_message=(
            f"{html.escape(sender)} is already linked as {domains.handle(actor_record.username, at=False)} -- "
            f"sent a fresh invite to your profile room ({room_pill_html(actor_record.room_id)}) and your "
            "Fediverse space"
            + (f" ({room_pill_html(space_room_id)})." if space_room_id else " (couldn't reach it, sorry).")
            + " Already a member of either? That invite is just a harmless no-op."
        ),
    )


async def _check_reserved_or_colliding_username(
    request: Request, username: str, *, allow_own_localpart_for: str | None = None
) -> str | None:
    """Returns a human-readable rejection reason if ``username`` can't be
    claimed for a new identity/PeerTube channel/Lemmy community -- they
    share one global username namespace (see this function's callers'
    identical "already taken" checks against each of the three) -- or
    ``None`` if it's fine. Two independent checks, both guarding against
    the same underlying problem (a fediverse handle, ``username@domain``,
    that reads as belonging to someone it doesn't):

    1. ``config.bridge.reserved_usernames`` -- a fixed, configurable list
       (admin/staff/support-shaped names by default) blocked regardless of
       whether any matching Matrix account actually exists. Catches the
       case a live Matrix-user lookup can't: nobody named "admin" has to
       be registered on THIS homeserver for "admin@yourdomain" showing up
       in someone's federated timeline to read as this instance's staff.

    2. A live check against a real Matrix user's own localpart on this
       homeserver (``synapse.get_profile`` -- a plain 404 means nobody by
       that name exists; any other outcome, including an unrelated error,
       is treated as "exists" out of caution, since the whole point is
       not to under-block). Always on, not configurable -- this is about
       not impersonating a specific real person, not a style preference.
       ``allow_own_localpart_for``, when given the caller's own mxid,
       exempts the one case where "collides with a real Matrix user" is
       actually fine: that user claiming their OWN localpart (on the
       homeserver checked, so never a same-named user of another one) as
       their own identity's username (``_handle_create_profile``'s bare form always
       does exactly this, which is why IT never calls this function at
       all -- this exemption only matters for the custom-id form, where
       picking your own localpart on purpose is still valid)."""
    config = request.app.state.config
    # A stored name on an additional domain (bridge.domains): its local part
    # is what's checked, against users of that domain's own homeserver.
    domain_entry = domains.entry(domains.domain_of(username))
    server_name = domain_entry.matrix_server_name if domain_entry is not None else config.synapse.server_name
    username = domains.local_part(username)
    lowered = username.lower()
    if lowered in config.bridge.reserved_usernames:
        return f'"{username}" is reserved and can\'t be used.'
    if allow_own_localpart_for is not None:
        # Only that very Matrix user: the same localpart on ANOTHER
        # homeserver (a third party whose identities live on this domain)
        # is exactly the impersonation this check is for.
        own_local, _, own_server = allow_own_localpart_for[1:].partition(":")
        own_localpart = sanitize_localpart_component(own_local)
        if lowered == own_localpart.lower() and own_server.lower() == server_name.lower():
            return None
    synapse = request.app.state.synapse
    candidate_mxid = f"@{username}:{server_name}"
    try:
        await synapse.get_profile(candidate_mxid)
    except SynapseError as exc:
        if exc.status_code == 404:
            return None
        logger.warning("Could not check whether %s collides with a real Matrix user: %s", candidate_mxid, exc)
        return f"Could not verify {username} is available right now -- try again shortly."
    return f"{username} is already a Matrix user's username on this homeserver."


async def _new_profile_username(
    request: Request, *, sender: str, custom_id: str
) -> tuple[str, ActorRecord | None, bool, str | None]:
    """The username a new profile of ``sender`` gets (``custom_id`` "" for
    their default one), checked the way ``;create profile`` checks it:
    returns ``(username, existing, is_first_identity_ever, error)``.
    ``existing`` is ``sender``'s own identity of that name, if any (to
    reattach); ``error`` is the refusal to show, with nothing else set.
    Touches nothing."""
    repository = request.app.state.repository
    config = request.app.state.config

    is_third_party_sender = not is_local_user(config, sender)
    custom_id = custom_id.strip()
    if custom_id and not config.bridge.custom_identities_enabled:
        message = (
            "Custom identity ids aren't enabled on this bridge -- an admin needs to turn on "
            f'bridge.custom_identities_enabled first. Run "{_COMMAND_PREFIX}create profile" with no id '
            "to link your Matrix username instead."
        )
        return "", None, False, message

    existing_identities = await repository.list_local_actors_by_matrix_id(sender)
    is_first_identity_ever = not existing_identities

    if custom_id:
        # Always on the sender's own domain (bridge.domains): "<id>" or
        # "<id>@<that domain>", stored with the domain when it isn't the
        # primary one.
        own_domain = domains.user_domain(sender)
        local, at, typed_domain = custom_id.lstrip("@").partition("@")
        if at and typed_domain.lower().rstrip(".") != own_domain:
            message = f"Your fediverse identities are always @{own_domain}."
            return "", None, False, message
        username = sanitize_localpart_component(local)
        if not username:
            message = f'Usage: "{_COMMAND_PREFIX}create profile <id>".'
            return "", None, False, message
        username = domains.stored(username, own_domain)
    else:
        # Bare form -- always the sender's default id, unaffected by
        # custom_identities_enabled either way (see this function's own
        # docstring). default_actor_username (bridge.shadow_identity) is
        # the SAME rule a shadow identity for this sender would already
        # have been minted under -- using anything else here would mean
        # this reattach-by-username-match never finds it, which used to be
        # exactly the bug that made third-party shadow-to-full graduation
        # silently mint a second, independent identity instead of
        # upgrading the existing one in place.
        username = default_actor_username(sender, is_third_party=is_third_party_sender)

    existing = next((identity for identity in existing_identities if identity.username == username), None)
    if existing is None:
        if custom_id:
            # Bare-form usernames are exempt -- that's always the sender's
            # OWN Matrix localpart (see this function's own docstring), so
            # there's no impersonation question to ask in the first place.
            rejection = await _check_reserved_or_colliding_username(
                request, username, allow_own_localpart_for=sender,
            )
            if rejection is not None:
                return "", None, False, rejection
        # Channels/communities share this same global username namespace
        # (see _handle_create_channel's identical check) -- a genuinely new
        # identity must not collide with either.
        if (
            await repository.get_local_actor(username) is not None
            or await repository.get_peertube_channel(username) is not None
            or await repository.get_lemmy_community(username) is not None
            or await repository.get_group(username) is not None
        ):
            message = f"{domains.handle(username, at=False)} is already taken."
            return "", None, False, message
        if not is_first_identity_ever and not await _is_matrix_admin(request, sender):
            if len(existing_identities) >= config.bridge.max_identities_per_user:
                message = (
                    f"You already have {len(existing_identities)} identities, the maximum allowed "
                    f'({config.bridge.max_identities_per_user}). Run "{_COMMAND_PREFIX}delete profile" '
                    "to remove one first."
                )
                return "", None, False, message

    return username, existing, is_first_identity_ever, None


async def _create_room_as(synapse, creator: str, **kwargs) -> str:
    """Create a room as ``creator`` (the primary bot or a domain bot, see
    ``bridge.domain_bots.bot_for_user``). A domain bot's room is recorded
    as its own at once, so whatever the bridge then does there "as the
    bot" is done as that domain bot and the primary bot is never needed in
    it (``bridge.synapse_client``)."""
    room_id = await synapse.create_room(as_user_id=creator, **kwargs)
    synapse.note_bot_room(room_id, creator)
    return room_id


async def _handle_create_profile(
    request: Request, *, sender: str, room_id: str, custom_id: str = "",
    display_name_override: str | None = None, avatar_mxc_override: str | None = None,
    topic_override: str | None = None,
) -> tuple[bool, str | None]:
    """Do everything ``link profile`` otherwise requires the user to have
    already set up manually themselves (their own room, with the bot
    invited into it and given enough power to set its name/avatar) -- create
    the room itself (the bot as creator/admin), invite the sender and
    promote them to admin there too, mirror their current Matrix display
    name/avatar onto it, tag it as bridge-made (MSC2346) and as an
    ActivityPub profile room (MSC4501), and mint the actual linked local
    actor -- all as a single atomic command. ``link profile`` still exists
    unchanged for anyone who'd rather use their own already-existing room.

    Already linked (to the SAME username this call resolves to)? Re-invites
    instead of just refusing (see ``_reinvite_to_profile_and_space``) --
    this doubles as the recovery path for someone locked out of (and, if
    their homeserver admin reactivated them, back into) their own account:
    still fully linked in our own records, just no longer a member of
    either room.

    ``custom_id`` (``";create profile <id>"``) picks a custom id instead of
    the Matrix localpart, gated on ``bridge.custom_identities_enabled`` --
    bare ``";create profile"`` (``custom_id=""``) always derives from the
    localpart exactly as it always has, REGARDLESS of that setting; the
    setting only gates whether the ``<id>`` FORM is available at all, never
    changes what the bare form does. If the resulting username is a
    genuinely new identity (not a reattach) and the sender already owns at
    least one other, the new one does NOT become their Active identity
    (``ActorRepository.register_local_actor`` already enforces this -- see
    its own docstring) and is subject to ``bridge.max_identities_per_user``
    (bypassed for a bridge admin, see ``_is_matrix_admin``).

    Returns ``(ok, message)`` -- the same text already posted as a room
    notice either way, just also handed back directly so a caller that
    isn't a chat command (the widget's own "create identity" page, which
    has nowhere else to show it -- there's no room notice panel there)
    can display it without needing to go read the room's timeline.

    The ``*_override`` arguments (the widget's Create Profile form) give the
    new room's name, avatar and topic instead of the Matrix profile's (and,
    for the topic, a reattached identity's bio); None keeps the default."""
    repository = request.app.state.repository
    config = request.app.state.config
    synapse = request.app.state.synapse
    bot_mxid = _bot_mxid(config)

    username, existing, is_first_identity_ever, rejection = await _new_profile_username(
        request, sender=sender, custom_id=custom_id,
    )
    if rejection is not None:
        await _notice(request, room_id, rejection)
        return False, rejection
    is_third_party_sender = not is_local_user(config, sender)

    # An `existing` record with no room_id is a previously `unlink profile`d
    # identity, OR a shadow identity never graduated yet -- either way,
    # reattach the SAME actor (same keys, same username) to the freshly
    # created room instead of minting a new one; see _handle_link_profile's
    # identical reasoning.
    if existing is not None and existing.room_id:
        # A full identity whose grant has since been demoted/banned/had its
        # homeserver removed keeps its Profile Room (never deleted), but
        # it's no longer authoritative -- don't silently re-invite them
        # back into using it as though nothing changed; point at why instead.
        if await effective_identity_tier(request, existing) == "shadow":
            message = (
                "You already have a profile room, but profile access isn't currently enabled for you. "
                "It's parked, not deleted -- ask an admin to grant full access again to use it."
            )
            await _notice(request, room_id, message)
            return False, message
        await _reinvite_to_profile_and_space(request, sender=sender, room_id=room_id, actor_record=existing)
        return True, None

    try:
        profile = await synapse.get_profile(sender)
    except SynapseError:
        profile = {}
    matrix_display_name = profile.get("displayname")
    matrix_avatar_mxc = avatar_mxc_override or profile.get("avatar_url")
    display_name = display_name_override or matrix_display_name or domains.local_part(username)
    icon_url = None
    if matrix_avatar_mxc:
        try:
            icon_url = media_url(domains.base_of(username, config.bridge.public_base_url), matrix_avatar_mxc)
        except ValueError:
            icon_url = None
        else:
            await repository.mark_media_published(matrix_avatar_mxc)

    # A person a domain bot invites (bridge.inviting) is invited once the room exists.
    # The room is the domain bot's when sender's identities live on a domain
    # with one (bridge.domain_bots), else the primary bot's.
    creator = bot_for_user(config, sender)
    invite_now, invite_later = await creation_invites(request.app, creator, [sender])
    try:
        new_room_id = await _create_room_as(
            synapse, creator,
            name=display_name,
            # No placeholder topic -- the room's topic IS the bio now (see
            # maybe_handle_topic_change), so it starts unset for a brand
            # new identity, or carries an existing bio over verbatim when
            # reattaching a previously `unlink profile`d one.
            topic=(topic_override or None) if topic_override is not None else (
                existing.summary if existing is not None and existing.summary else None
            ),
            invite=invite_now,
            avatar_mxc=matrix_avatar_mxc,
            room_type=_SOCIAL_PROFILE_ROOM_TYPE,
            **await room_creation_join_kwargs(synapse, repository, config, base_join_rule=_KNOCK_JOIN_RULE),
            # sender is 99, not 100 -- one level below the bot (the
            # creator, as_user_id above -- deliberately NOT listed here;
            # room v12 rejects m.room.power_levels outright if the creator
            # appears in its own `users`, and every earlier room version
            # already defaults a room's creator to 100 on its own), so
            # sender is never locked out of moderating its own creation
            # (kicking the owner back out, e.g. as part of `delete
            # profile`) by them being at the exact same power level.
            # events' SOCIAL_PROFILE_USER_ID_STATE_TYPE override is
            # MSC4501's own explicit guidance -- without it, any Moderator
            # (not just this room's actual owner) could reassign the
            # profile out from under sender.
            power_level_content_override=creation_power_override(config.bridge.profile_room_invite_level, {
                "users": {sender: 99},
                "events": {SOCIAL_PROFILE_USER_ID_STATE_TYPE: SOCIAL_PROFILE_USER_ID_POWER_LEVEL},
            }),
        )
    except SynapseError as exc:
        logger.warning("Could not create profile room for %s: %s", sender, exc)
        message = (
            f'Could not create a room for you -- you can still make one yourself and run '
            f'"{_COMMAND_PREFIX}link profile" in it instead.'
        )
        await _notice(request, room_id, message)
        return False, message

    if existing is not None:
        record = dataclasses.replace(
            existing, room_id=new_room_id, display_name=display_name, icon_url=icon_url,
            summary=existing.summary if topic_override is None else topic_override,
        )
    else:
        private_key_pem, public_key_pem = generate_keypair()
        record = ActorRecord(
            username=username,
            matrix_user_id=sender,
            room_id=new_room_id,
            public_key_pem=public_key_pem,
            private_key_pem=private_key_pem,
            display_name=display_name,
            icon_url=icon_url,
            summary=topic_override or "",
            is_third_party=is_third_party_sender,
        )
    await repository.register_local_actor(record)
    await invite_after_creation(request.app, new_room_id, invite_later, creator)
    if existing is None:
        await welcome_new_user(request, matrix_user_id=sender)
    else:
        # welcome_new_user (above) already covers a brand-new identity --
        # this is the reattach-after-`unlink profile` case instead, whose
        # own welcome message below unconditionally claims they've been
        # invited to their notifications room. ensure_bot_dm_invite makes
        # that true even if they'd left it (or it was somehow never
        # actually joined) since the room record itself was created.
        await ensure_bot_dm_invite(request, matrix_user_id=sender)

    base = config.bridge.public_base_url
    await _send_bridge_info(
        request, room_id=new_room_id, actor_id=actor_url(base, username),
        as_user_id=bot_mxid,
    )
    await add_bridge_widget(request, room_id=new_room_id, owner=sender)
    await _set_profile_user_id(request, room_id=new_room_id, matrix_user_id=sender, as_user_id=bot_mxid)
    await add_room_to_space(
        request, matrix_user_id=sender, child_room_id=new_room_id, order=PROFILE_ROOM_SPACE_ORDER
    )

    verb = "Re-created" if existing is not None else "Created"
    message = f"{verb} {new_room_id} and linked it as {domains.handle(username, at=False)} -- you've been invited and made admin there."
    html_message = (
        f"{verb} {room_pill_html(new_room_id)} and linked it as {domains.handle(username, at=False)} "
        "-- you've been invited and made admin there."
    )
    if existing is not None:
        message += " Your followers/following from before are preserved."
        html_message += " Your followers/following from before are preserved."
    elif not is_first_identity_ever:
        message += (
            f' This is an additional identity -- it is not your Active one until you switch to it with '
            f'"{_COMMAND_PREFIX}id <number|id>".'
        )
        html_message += (
            f' This is an additional identity -- it is not your Active one until you switch to it with '
            f'"{_COMMAND_PREFIX}id &lt;number|id&gt;".'
        )
    await _notice(request, room_id, message, html_message=html_message)
    return True, message


async def _resolve_owner_for_new_identity(
    repository: ActorRepository, *, sender: str, rest: str, domain: str
) -> tuple[ActorRecord | None, str, str | None]:
    """Parses an optional leading ``as <number|id>`` off ``rest`` (the text
    after a ``;create channel``/``;create community``'s own ``<id>``
    argument), resolving which of ``sender``'s identities should own the
    new channel/community. Returns ``(owner, remaining_text, error)``:
    on success ``error`` is ``None`` and ``remaining_text`` is whatever's
    left (the display name, if any) with the ``as ...`` token stripped
    off; on failure ``owner`` is ``None`` and ``error`` is a ready-to-send
    notice.

    If ``sender`` has exactly one identity, ``as ...`` is accepted (and
    stripped) but never required -- that one identity is used
    automatically either way, so existing single-identity muscle-memory
    syntax with no ``as`` at all keeps working completely unchanged. If
    they have more than one and no ``as ...`` was given, this is
    ambiguous: returns an error listing every identity (same numbered
    format as ``;id list``) asking them to re-run with ``as
    <number|id>``."""
    identities = await repository.list_local_actors_by_matrix_id(sender)
    if not identities:
        return None, rest, (
            f'You need a linked profile first -- run "{_COMMAND_PREFIX}create profile" or '
            f'"{_COMMAND_PREFIX}link profile" first.'
        )

    remaining = rest
    selector: str | None = None
    if remaining.lower().startswith("as "):
        selector, _, remaining = remaining[len("as "):].partition(" ")

    if selector is not None:
        owner = _resolve_identity_selector(identities, selector)
        if owner is None:
            return None, rest, f'No identity matching "{selector}" -- run "{_COMMAND_PREFIX}id list" to see yours.'
        return owner, remaining, None

    if len(identities) == 1:
        return identities[0], remaining, None

    active = await repository.get_active_local_actor(sender)
    active_username = active.username if active is not None else None
    lines = ["You have more than one identity -- say which one owns this:"]
    lines.extend(_format_identity_lines(identities, active_username=active_username, domain=domain))
    lines.append('Re-run with "as <number|id>" right after the id, e.g. "... <id> as 2 ...".')
    return None, rest, "\n".join(lines)


async def _handle_create_channel(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """``;create channel <id> [as <number|id>] [display name]``: mints a
    real, federating PeerTube-compatible video channel (see
    ``PeerTubeChannelRecord``'s own docstring and the agreed design
    captured in the ``project_peertube_channels_scoping`` memory). Requires
    ``sender`` to already have a linked Profile: that Profile's own
    ``username`` becomes the new channel's ``owner_username``, since a
    channel is never ownerless, though one Profile can own several
    channels.

    With multi-identity support, ``sender`` may own more than one
    Profile -- if they do, which one owns this channel must be
    disambiguated via a leading ``as <number|id>`` right after ``<id>``
    (see ``_resolve_owner_for_new_identity``); with exactly one, that one
    is used automatically and ``as ...`` stays optional, so existing
    muscle-memory syntax keeps working unchanged."""
    config = request.app.state.config
    if not config.bridge.peertube_channels_enabled:
        await _notice(request, room_id, "PeerTube channels are not enabled on this bridge.")
        return

    repository = request.app.state.repository
    synapse = request.app.state.synapse

    raw_id, _, rest = argument.partition(" ")
    channel_id = sanitize_localpart_component(raw_id)
    if not channel_id:
        await _notice(
            request, room_id,
            f'Usage: "{_COMMAND_PREFIX}create channel <id> [as <number|id>] [display name]".',
        )
        return

    owner, rest, error = await _resolve_owner_for_new_identity(
        repository, sender=sender, rest=rest.strip(), domain=config.bridge.domain
    )
    if error is not None:
        await _notice(request, room_id, error)
        return
    if owner is None or not owner.room_id:
        await _notice(
            request, room_id,
            f'You need a linked profile first -- run "{_COMMAND_PREFIX}create profile" or '
            f'"{_COMMAND_PREFIX}link profile" before creating a channel.',
        )
        return

    display_name = rest.strip() or channel_id

    # Unlike a profile's own username, a channel id is never "your own
    # Matrix localpart" -- no allow_own_localpart_for exemption applies.
    # On its owner's domain (bridge.domains), as their identities are.
    channel_id = domains.stored(channel_id, domains.domain_of(owner.username))
    rejection = await _check_reserved_or_colliding_username(request, channel_id)
    if rejection is not None:
        await _notice(request, room_id, rejection)
        return

    # Channels, profiles, AND communities share one global actor-username
    # namespace (see PeerTubeChannelRecord's docstring; all three are
    # ultimately served at the same /actor/{username} URL shape), so an id
    # already taken by any of the three is rejected here, not just a
    # same-kind duplicate. This used to only check profiles/channels --
    # missing the community check meant a channel could silently steal a
    # live community's id (confirmed never actually exploited, caught by
    # inspection while auditing this check against its own sibling
    # functions, all of which already checked all three).
    if (
        await repository.get_local_actor(channel_id) is not None
        or await repository.get_peertube_channel(channel_id) is not None
        or await repository.get_lemmy_community(channel_id) is not None
        or await repository.get_group(channel_id) is not None
    ):
        await _notice(request, room_id, f"{domains.handle(channel_id, at=False)} is already taken.")
        return

    bot_mxid = _bot_mxid(config)
    # A person a domain bot invites (bridge.inviting) is invited once the room exists.
    # The room is the domain bot's when sender's identities live on a domain
    # with one (bridge.domain_bots), else the primary bot's.
    creator = bot_for_user(config, sender)
    invite_now, invite_later = await creation_invites(request.app, creator, [sender])
    try:
        new_room_id = await _create_room_as(
            synapse, creator,
            name=display_name,
            invite=invite_now,
            room_type=_SOCIAL_PROFILE_ROOM_TYPE,
            **await room_creation_join_kwargs(synapse, repository, config, base_join_rule=_KNOCK_JOIN_RULE),
            # sender is 99, not 100 -- same reasoning as _handle_create_profile's
            # identical override: one level below the bot (the room's real
            # creator under room v12), so sender is never locked out of
            # moderating their own channel room.
            power_level_content_override={"users": {sender: 99}},
        )
    except SynapseError as exc:
        logger.warning("Could not create channel room for %s: %s", sender, exc)
        await _notice(request, room_id, "Could not create a room for that channel.")
        return

    private_key_pem, public_key_pem = generate_keypair()
    record = PeerTubeChannelRecord(
        username=channel_id,
        owner_username=owner.username,
        room_id=new_room_id,
        public_key_pem=public_key_pem,
        private_key_pem=private_key_pem,
        display_name=display_name,
    )
    await repository.register_peertube_channel(record)
    await invite_after_creation(request.app, new_room_id, invite_later, creator)

    base = config.bridge.public_base_url
    await _send_bridge_info(
        request, room_id=new_room_id, actor_id=actor_url(base, channel_id),
        as_user_id=bot_mxid,
    )
    await add_room_to_space(request, matrix_user_id=sender, child_room_id=new_room_id)

    message = (
        f"Created {new_room_id} as the channel {domains.handle(channel_id, at=False)}, owned by "
        f"{domains.handle(owner.username, at=False)} -- you've been invited and made admin there. "
        f'Send a video into the room, then reply to it with "{_COMMAND_PREFIX}publish" to publish it.'
    )
    html_message = (
        f"Created {room_pill_html(new_room_id)} as the channel {domains.handle(channel_id, at=False)}, owned by "
        f"{domains.handle(owner.username, at=False)} -- you've been invited and made admin there. "
        f'Send a video into the room, then reply to it with "{_COMMAND_PREFIX}publish" to publish it.'
    )
    await _notice(request, room_id, message, html_message=html_message)


async def _handle_create_community(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """``;create community <id> [as <number|id>] [display name]``: mints a
    real, federating Lemmy-compatible community HOSTED by this bridge (see
    ``LemmyCommunityRecord``'s own docstring, and ``bridge.lemmy_bridge``'s
    module-level docstring for the design). Requires ``sender`` to already
    have a linked Profile (explicit user requirement) -- that Profile's own
    ``username`` becomes the community's first moderator; a community has
    no single "owner" beyond that, see ``LemmyCommunityRecord.owner_username``'s
    own docstring. Run ``;link community`` instead to turn an
    already-existing room into one.

    Same multi-identity disambiguation as ``;create channel`` -- see
    ``_resolve_owner_for_new_identity``."""
    config = request.app.state.config
    if not config.bridge.lemmy_community_hosting_enabled:
        await _notice(request, room_id, "Hosting Lemmy communities is not enabled on this bridge.")
        return

    repository = request.app.state.repository
    synapse = request.app.state.synapse

    raw_id, _, rest = argument.partition(" ")
    community_id = sanitize_localpart_component(raw_id)
    if not community_id:
        await _notice(
            request, room_id,
            f'Usage: "{_COMMAND_PREFIX}create community <id> [as <number|id>] [display name]".',
        )
        return

    owner, rest, error = await _resolve_owner_for_new_identity(
        repository, sender=sender, rest=rest.strip(), domain=config.bridge.domain
    )
    if error is not None:
        await _notice(request, room_id, error)
        return
    if owner is None or not owner.room_id:
        await _notice(
            request, room_id,
            f'You need a linked profile first -- run "{_COMMAND_PREFIX}create profile" or '
            f'"{_COMMAND_PREFIX}link profile" before creating a community.',
        )
        return

    display_name = rest.strip() or community_id

    # On its owner's domain (bridge.domains), as their identities are.
    community_id = domains.stored(community_id, domains.domain_of(owner.username))
    rejection = await _check_reserved_or_colliding_username(request, community_id)
    if rejection is not None:
        await _notice(request, room_id, rejection)
        return

    # Shares the same global actor-username namespace as profiles/channels
    # (all ultimately served at /actor/{username}) -- same reasoning as
    # _handle_create_channel's identical check.
    if (
        await repository.get_local_actor(community_id) is not None
        or await repository.get_peertube_channel(community_id) is not None
        or await repository.get_lemmy_community(community_id) is not None
        or await repository.get_group(community_id) is not None
    ):
        await _notice(request, room_id, f"{domains.handle(community_id, at=False)} is already taken.")
        return

    # A person a domain bot invites (bridge.inviting) is invited once the room exists.
    # The room is the domain bot's when sender's identities live on a domain
    # with one (bridge.domain_bots), else the primary bot's.
    creator = bot_for_user(config, sender)
    invite_now, invite_later = await creation_invites(request.app, creator, [sender])
    try:
        new_room_id = await _create_room_as(
            synapse, creator,
            name=display_name,
            invite=invite_now,
            room_type=_SOCIAL_GROUP_ROOM_TYPE,
            **await room_creation_join_kwargs(synapse, repository, config, base_join_rule=_KNOCK_JOIN_RULE),
            # The creator becomes the community's first MODERATOR (power
            # level 50), not a near-admin owner -- a Lemmy community has no
            # single all-powerful owner, see LemmyCommunityRecord's own
            # docstring.
            power_level_content_override={"users": {sender: 50}},
        )
    except SynapseError as exc:
        logger.warning("Could not create community room for %s: %s", sender, exc)
        await _notice(request, room_id, "Could not create a room for that community.")
        return

    await mint_owned_community(
        request, owner=owner, community_id=community_id, room_id=new_room_id,
        display_name=display_name, summary="", icon_mxc=None, banner_mxc=None,
    )
    await start_trusted_posting(request, new_room_id)
    await invite_after_creation(request.app, new_room_id, invite_later, creator)
    await add_room_to_space(request, matrix_user_id=sender, child_room_id=new_room_id)

    message = (
        f"Created {new_room_id} as the community {domains.handle(community_id, at=False)}, moderated as "
        f"{domains.handle(owner.username, at=False)} -- you've been invited and made its first moderator "
        "there. Just post a message to publish it: the first line becomes the title, a blank line, "
        "then the body. Reply to an existing post/comment to add a comment instead."
    )
    html_message = (
        f"Created {room_pill_html(new_room_id)} as the community {domains.handle(community_id, at=False)}, "
        f"moderated as {domains.handle(owner.username, at=False)} -- you've been invited and made its first "
        "moderator there. Just post a message to publish it: the first line becomes the title, a blank "
        "line, then the body. Reply to an existing post/comment to add a comment instead."
    )
    await _notice(request, room_id, message, html_message=html_message)


_LINK_COMMUNITY_WARNING_MARKER = "This will make this room a permanent, federating Lemmy community"


async def _handle_link_community(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """First half of a two-step, confirmation-gated ";link community <id>":
    runs the real gating checks up front (already a community, room already
    used for something else, sender doesn't actually control the room,
    sender has no linked profile, id already taken), then sends an
    itemized warning and tells the sender to reply "confirm" -- nothing is
    linked yet just from running this command. Same pattern as
    ``_handle_link_profile``, including WHY it's confirmation-gated:
    turning an existing room into a federating community is just as much a
    lasting, surprising change to what that room IS."""
    config = request.app.state.config
    if not config.bridge.lemmy_community_hosting_enabled:
        await _notice(request, room_id, "Hosting Lemmy communities is not enabled on this bridge.")
        return

    repository = request.app.state.repository
    owner = await resolve_acting_identity(request, sender=sender, room_id=room_id)
    if owner is None or not owner.room_id:
        await _notice(
            request, room_id,
            f'You need a linked profile first -- run "{_COMMAND_PREFIX}create profile" or '
            f'"{_COMMAND_PREFIX}link profile" before linking a community.',
        )
        return

    community_id = sanitize_localpart_component(argument.strip())
    if not community_id:
        await _notice(request, room_id, f'Usage: "{_COMMAND_PREFIX}link community <id>", run inside the room.')
        return
    # On its owner's domain (bridge.domains), as their identities are.
    community_id = domains.stored(community_id, domains.domain_of(owner.username))
    rejection = await _check_reserved_or_colliding_username(request, community_id)
    if rejection is not None:
        await _notice(request, room_id, rejection)
        return
    if (
        await repository.get_local_actor(community_id) is not None
        or await repository.get_peertube_channel(community_id) is not None
        or await repository.get_lemmy_community(community_id) is not None
        or await repository.get_group(community_id) is not None
    ):
        await _notice(request, room_id, f"{domains.handle(community_id, at=False)} is already taken.")
        return

    already_used_as = await _room_already_bridged_as(request, room_id)
    if already_used_as is not None:
        await _notice(
            request, room_id,
            f"This room is already {already_used_as} -- it can't also become a community. Run "
            f'"{_COMMAND_PREFIX}create community {community_id}" instead for a fresh room of its own.',
        )
        return

    if not await _sender_controls_room(request, room_id=room_id, sender=sender):
        await _notice(
            request, room_id,
            f'"{_COMMAND_PREFIX}link community" needs you to actually control this room -- high enough '
            "power to set its name/avatar yourself -- not just be a member of it. Give yourself (or have "
            f'an admin give you) a higher power level here, or run "{_COMMAND_PREFIX}create community '
            f'{community_id}" instead for a fresh room the bot makes you the first moderator of.',
        )
        return

    warning = (
        f"⚠️ {_LINK_COMMUNITY_WARNING_MARKER} ({domains.handle(community_id, at=False)}). From now on, "
        "everything posted here publishes to the fediverse as a real community post or comment, and "
        "anyone who can already set this room's name/avatar becomes a real moderator -- this isn't a "
        "one-off action, it's a lasting change to what this room IS. This room's own current name/avatar/"
        'topic/banner will be adopted as the community\'s (best-effort). Reply to THIS message with '
        '"confirm" to go ahead.'
    )
    formatted_warning = (
        f"<p>⚠️ {_LINK_COMMUNITY_WARNING_MARKER} ({domains.handle(community_id, at=False)}). From now "
        "on, everything posted here publishes to the fediverse as a real community post or comment, and "
        "anyone who can already set this room's name/avatar becomes a real moderator -- this isn't a "
        "one-off action, it's a lasting change to what this room IS. This room's own current name/avatar/"
        "topic/banner will be adopted as the community's (best-effort).</p><p>Reply to THIS message with "
        '"confirm" to go ahead.</p>'
    )
    warning_content: dict = {
        "msgtype": "m.text", "body": warning,
        "format": "org.matrix.custom.html", "formatted_body": formatted_warning,
    }
    relates_to = _command_relates_to_var.get()
    if relates_to:
        warning_content["m.relates_to"] = relates_to
    try:
        await request.app.state.synapse.send_message_event(room_id, warning_content, as_user_id=_bot_mxid(config))
    except SynapseError:
        logger.warning("Failed to send link-community warning to %s", room_id, exc_info=True)


async def _execute_link_community(request: Request, *, sender: str, room_id: str, community_id: str) -> None:
    """The actual link, run once ``maybe_handle_link_community_confirmation``
    sees the "confirm" reply -- redoes ``_handle_link_community``'s own
    gating checks fresh rather than trusting anything found there, same
    reasoning ``_execute_link_profile`` gives for its own identical
    re-check (state can change between the warning and the confirmation)."""
    config = request.app.state.config
    repository = request.app.state.repository
    synapse = request.app.state.synapse

    owner = await resolve_acting_identity(request, sender=sender, room_id=room_id)
    if owner is None or not owner.room_id:
        await _notice(request, room_id, "You no longer have a linked profile -- link one first, then try again.")
        return
    rejection = await _check_reserved_or_colliding_username(request, community_id)
    if rejection is not None:
        await _notice(request, room_id, rejection)
        return
    if (
        await repository.get_local_actor(community_id) is not None
        or await repository.get_peertube_channel(community_id) is not None
        or await repository.get_lemmy_community(community_id) is not None
        or await repository.get_group(community_id) is not None
    ):
        await _notice(request, room_id, f"{domains.handle(community_id, at=False)} is already taken.")
        return
    if not await _sender_controls_room(request, room_id=room_id, sender=sender):
        await _notice(request, room_id, "You no longer control this room -- link community cancelled.")
        return

    bot_mxid = _bot_mxid(config)
    display_name = community_id
    summary = ""
    icon_mxc = None
    banner_mxc = None
    try:
        name_content = await synapse.get_room_state(room_id, "m.room.name", as_user_id=bot_mxid)
        display_name = name_content.get("name") or community_id
    except SynapseError:
        pass
    try:
        topic_content = await synapse.get_room_state(room_id, "m.room.topic", as_user_id=bot_mxid)
        summary = topic_content.get("topic") or ""
    except SynapseError:
        pass
    try:
        avatar_content = await synapse.get_room_state(room_id, "m.room.avatar", as_user_id=bot_mxid)
        icon_mxc = avatar_content.get("url") or None
    except SynapseError:
        pass
    try:
        banner_content = await synapse.get_room_state(room_id, PROFILE_BANNER_STATE_TYPE, as_user_id=bot_mxid)
        banner_mxc = banner_content.get("url") or None
    except SynapseError:
        pass

    await mint_owned_community(
        request, owner=owner, community_id=community_id, room_id=room_id,
        display_name=display_name, summary=summary, icon_mxc=icon_mxc, banner_mxc=banner_mxc,
    )
    await add_room_to_space(request, matrix_user_id=sender, child_room_id=room_id)
    # Best-effort, see _execute_link_profile's identical call/comment.
    await maybe_upgrade_join_rule(synapse, repository, config, room_id)

    await _notice(
        request, room_id,
        f"Linked! This room now publishes as the community {domains.handle(community_id, at=False)}.",
    )


async def maybe_handle_link_community_confirmation(request: Request, event: dict) -> bool:
    """Returns True if this event was a "confirm" reply to one of our own
    ``link community`` warnings -- same stateless-marker mechanism as
    ``maybe_handle_link_profile_confirmation`` (see its own docstring);
    must run in the same place in the dispatch chain, for the same
    reason. The community id is parsed back out of the warning's own text
    (it's never stored anywhere else between the warning and this)."""
    if event.get("type") != "m.room.message":
        return False
    content = event.get("content") or {}
    if not _is_confirm_reply_body(strip_reply_fallback(content.get("body") or "")):
        return False
    target_event_id = _reply_target_event_id(content)
    if not target_event_id:
        return False

    room_id = event.get("room_id", "")
    sender = event.get("sender", "")
    if not room_id or not sender:
        return False

    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    try:
        target_event = await request.app.state.synapse.get_event(room_id, target_event_id, as_user_id=bot_mxid, decrypt=True)
    except SynapseError:
        return False
    if not is_own_bot(target_event.get("sender"), config):
        return False
    warning_body = (target_event.get("content") or {}).get("body") or ""
    if _LINK_COMMUNITY_WARNING_MARKER not in warning_body:
        return False

    # Character class must match sanitize_localpart_component's own allowed
    # set (bridge/ghosts.py's _UNSAFE_CHARS_RE: a-z0-9._=-/), not just
    # a-z0-9_ -- a community/group id sanitized from a room alias like
    # "#hwtofedi:doesnmlab.xyz" keeps its dot (e.g. "_hwtofedi_doesnmlab.xyz"),
    # and a too-narrow class here makes the whole match fail, silently
    # dropping every "confirm" reply for such an id (confirmed live
    # 2026-11-01: a real ";link group" confirm got "Not sure what you mean").
    match = re.search(r"\(([a-z0-9._=\-/]+)@", warning_body)
    if match is None:
        return False
    community_id = match.group(1)

    token = _command_relates_to_var.set(_preserve_command_thread(content, event.get("event_id")))
    try:
        await _execute_link_community(request, sender=sender, room_id=room_id, community_id=community_id)
    finally:
        _command_relates_to_var.reset(token)
    return True


async def _handle_create_group(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """``;create group <id> [as <number|id>] [display name]``: mints a
    real, federating FEP-1b12 Group HOSTED by this bridge (see
    ``GroupRecord``'s own docstring, and ``bridge.group_bridge``'s
    module-level docstring for the design) -- a flat chat room, unlike
    ``;create community``'s forum shape: just post a message to send it,
    no title convention. Requires ``sender`` to already have a linked
    Profile; that Profile becomes the group's first moderator (Matrix
    power level only -- FEP-1b12 has no moderator-collection concept to
    grant). Run ``;link group`` instead to turn an already-existing room
    into one.

    Same multi-identity disambiguation as ``;create channel``/``;create
    community`` -- see ``_resolve_owner_for_new_identity``."""
    config = request.app.state.config
    if not config.bridge.groups_enabled:
        await _notice(request, room_id, "Hosting Groups is not enabled on this bridge.")
        return

    repository = request.app.state.repository
    synapse = request.app.state.synapse

    raw_id, _, rest = argument.partition(" ")
    group_id = sanitize_localpart_component(raw_id)
    if not group_id:
        await _notice(
            request, room_id, f'Usage: "{_COMMAND_PREFIX}create group <id> [as <number|id>] [display name]".',
        )
        return

    owner, rest, error = await _resolve_owner_for_new_identity(
        repository, sender=sender, rest=rest.strip(), domain=config.bridge.domain
    )
    if error is not None:
        await _notice(request, room_id, error)
        return
    if owner is None or not owner.room_id:
        await _notice(
            request, room_id,
            f'You need a linked profile first -- run "{_COMMAND_PREFIX}create profile" or '
            f'"{_COMMAND_PREFIX}link profile" before creating a group.',
        )
        return

    display_name = rest.strip() or group_id

    # On its owner's domain (bridge.domains), as their identities are.
    group_id = domains.stored(group_id, domains.domain_of(owner.username))
    rejection = await _check_reserved_or_colliding_username(request, group_id)
    if rejection is not None:
        await _notice(request, room_id, rejection)
        return

    # Shares the same global actor-username namespace as profiles/channels/
    # communities -- same reasoning as _handle_create_community's identical
    # check.
    if (
        await repository.get_local_actor(group_id) is not None
        or await repository.get_peertube_channel(group_id) is not None
        or await repository.get_lemmy_community(group_id) is not None
        or await repository.get_group(group_id) is not None
    ):
        await _notice(request, room_id, f"{domains.handle(group_id, at=False)} is already taken.")
        return

    # A person a domain bot invites (bridge.inviting) is invited once the room exists.
    # The room is the domain bot's when sender's identities live on a domain
    # with one (bridge.domain_bots), else the primary bot's.
    creator = bot_for_user(config, sender)
    invite_now, invite_later = await creation_invites(request.app, creator, [sender])
    try:
        new_room_id = await _create_room_as(
            synapse, creator,
            name=display_name,
            invite=invite_now,
            # The MSC4501 group room type, as a community's room has (see
            # bridge.group_bridge's own module docstring).
            room_type=_SOCIAL_GROUP_ROOM_TYPE,
            **await room_creation_join_kwargs(synapse, repository, config, base_join_rule=_KNOCK_JOIN_RULE),
            # The creator becomes the group's first moderator (power level
            # 50) -- any member can post, not just the owner, same "no
            # single all-powerful owner" framing as a Lemmy community.
            power_level_content_override={"users": {sender: 50}},
        )
    except SynapseError as exc:
        logger.warning("Could not create group room for %s: %s", sender, exc)
        await _notice(request, room_id, "Could not create a room for that group.")
        return

    await mint_owned_group(
        request, owner=owner, group_id=group_id, room_id=new_room_id,
        display_name=display_name, summary="", icon_mxc=None, banner_mxc=None,
    )
    await start_trusted_posting(request, new_room_id)
    await invite_after_creation(request.app, new_room_id, invite_later, creator)
    await add_room_to_space(request, matrix_user_id=sender, child_room_id=new_room_id)

    message = (
        f"Created {new_room_id} as the group {domains.handle(group_id, at=False)}, moderated as "
        f"{domains.handle(owner.username, at=False)} -- you've been invited and made its first moderator "
        "there. Just post a message to send it -- no title, no special formatting."
    )
    html_message = (
        f"Created {room_pill_html(new_room_id)} as the group {domains.handle(group_id, at=False)}, "
        f"moderated as {domains.handle(owner.username, at=False)} -- you've been invited and made its first "
        "moderator there. Just post a message to send it -- no title, no special formatting."
    )
    await _notice(request, room_id, message, html_message=html_message)


_LINK_GROUP_WARNING_MARKER = "This will make this room a permanent, federating Group"


async def _handle_link_group(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """First half of a two-step, confirmation-gated ";link group <id>" --
    same pattern (and the same reason it's confirmation-gated) as
    ``_handle_link_community``."""
    config = request.app.state.config
    if not config.bridge.groups_enabled:
        await _notice(request, room_id, "Hosting Groups is not enabled on this bridge.")
        return

    repository = request.app.state.repository
    owner = await resolve_acting_identity(request, sender=sender, room_id=room_id)
    if owner is None or not owner.room_id:
        await _notice(
            request, room_id,
            f'You need a linked profile first -- run "{_COMMAND_PREFIX}create profile" or '
            f'"{_COMMAND_PREFIX}link profile" before linking a group.',
        )
        return

    group_id = sanitize_localpart_component(argument.strip())
    if not group_id:
        await _notice(request, room_id, f'Usage: "{_COMMAND_PREFIX}link group <id>", run inside the room.')
        return
    # On its owner's domain (bridge.domains), as their identities are.
    group_id = domains.stored(group_id, domains.domain_of(owner.username))
    rejection = await _check_reserved_or_colliding_username(request, group_id)
    if rejection is not None:
        await _notice(request, room_id, rejection)
        return
    if (
        await repository.get_local_actor(group_id) is not None
        or await repository.get_peertube_channel(group_id) is not None
        or await repository.get_lemmy_community(group_id) is not None
        or await repository.get_group(group_id) is not None
    ):
        await _notice(request, room_id, f"{domains.handle(group_id, at=False)} is already taken.")
        return

    already_used_as = await _room_already_bridged_as(request, room_id)
    if already_used_as is not None:
        await _notice(
            request, room_id,
            f"This room is already {already_used_as} -- it can't also become a group. Run "
            f'"{_COMMAND_PREFIX}create group {group_id}" instead for a fresh room of its own.',
        )
        return

    if not await _sender_controls_room(request, room_id=room_id, sender=sender):
        await _notice(
            request, room_id,
            f'"{_COMMAND_PREFIX}link group" needs you to actually control this room -- high enough '
            "power to set its name/avatar yourself -- not just be a member of it. Give yourself (or have "
            f'an admin give you) a higher power level here, or run "{_COMMAND_PREFIX}create group '
            f'{group_id}" instead for a fresh room the bot makes you the first moderator of.',
        )
        return

    warning = (
        f"⚠️ {_LINK_GROUP_WARNING_MARKER} ({domains.handle(group_id, at=False)}). From now on, everything "
        "posted here publishes to the fediverse as a real Group message, and anyone who can already set "
        "this room's name/avatar becomes a real moderator -- this isn't a one-off action, it's a lasting "
        "change to what this room IS. This room's own current name/avatar/topic/banner will be adopted as "
        'the group\'s (best-effort). Reply to THIS message with "confirm" to go ahead.'
    )
    formatted_warning = (
        f"<p>⚠️ {_LINK_GROUP_WARNING_MARKER} ({domains.handle(group_id, at=False)}). From now on, "
        "everything posted here publishes to the fediverse as a real Group message, and anyone who can "
        "already set this room's name/avatar becomes a real moderator -- this isn't a one-off action, "
        "it's a lasting change to what this room IS. This room's own current name/avatar/topic/banner "
        "will be adopted as the group's (best-effort).</p><p>Reply to THIS message with "
        '"confirm" to go ahead.</p>'
    )
    warning_content: dict = {
        "msgtype": "m.text", "body": warning,
        "format": "org.matrix.custom.html", "formatted_body": formatted_warning,
    }
    relates_to = _command_relates_to_var.get()
    if relates_to:
        warning_content["m.relates_to"] = relates_to
    try:
        await request.app.state.synapse.send_message_event(room_id, warning_content, as_user_id=_bot_mxid(config))
    except SynapseError:
        logger.warning("Failed to send link-group warning to %s", room_id, exc_info=True)


async def _execute_link_group(request: Request, *, sender: str, room_id: str, group_id: str) -> None:
    """The actual link, run once ``maybe_handle_link_group_confirmation``
    sees the "confirm" reply -- same re-check-everything-fresh reasoning
    as ``_execute_link_community``."""
    config = request.app.state.config
    repository = request.app.state.repository
    synapse = request.app.state.synapse

    owner = await resolve_acting_identity(request, sender=sender, room_id=room_id)
    if owner is None or not owner.room_id:
        await _notice(request, room_id, "You no longer have a linked profile -- link one first, then try again.")
        return
    rejection = await _check_reserved_or_colliding_username(request, group_id)
    if rejection is not None:
        await _notice(request, room_id, rejection)
        return
    if (
        await repository.get_local_actor(group_id) is not None
        or await repository.get_peertube_channel(group_id) is not None
        or await repository.get_lemmy_community(group_id) is not None
        or await repository.get_group(group_id) is not None
    ):
        await _notice(request, room_id, f"{domains.handle(group_id, at=False)} is already taken.")
        return
    if not await _sender_controls_room(request, room_id=room_id, sender=sender):
        await _notice(request, room_id, "You no longer control this room -- link group cancelled.")
        return

    bot_mxid = _bot_mxid(config)
    display_name = group_id
    summary = ""
    icon_mxc = None
    banner_mxc = None
    try:
        name_content = await synapse.get_room_state(room_id, "m.room.name", as_user_id=bot_mxid)
        display_name = name_content.get("name") or group_id
    except SynapseError:
        pass
    try:
        topic_content = await synapse.get_room_state(room_id, "m.room.topic", as_user_id=bot_mxid)
        summary = topic_content.get("topic") or ""
    except SynapseError:
        pass
    try:
        avatar_content = await synapse.get_room_state(room_id, "m.room.avatar", as_user_id=bot_mxid)
        icon_mxc = avatar_content.get("url") or None
    except SynapseError:
        pass
    try:
        banner_content = await synapse.get_room_state(room_id, PROFILE_BANNER_STATE_TYPE, as_user_id=bot_mxid)
        banner_mxc = banner_content.get("url") or None
    except SynapseError:
        pass

    await mint_owned_group(
        request, owner=owner, group_id=group_id, room_id=room_id,
        display_name=display_name, summary=summary, icon_mxc=icon_mxc, banner_mxc=banner_mxc,
    )
    await add_room_to_space(request, matrix_user_id=sender, child_room_id=room_id)
    # Best-effort, see _execute_link_profile's identical call/comment.
    await maybe_upgrade_join_rule(synapse, repository, config, room_id)

    await _notice(
        request, room_id, f"Linked! This room now publishes as the group {domains.handle(group_id, at=False)}.",
    )


async def maybe_handle_link_group_confirmation(request: Request, event: dict) -> bool:
    """Returns True if this event was a "confirm" reply to one of our own
    ``link group`` warnings -- same stateless-marker mechanism as
    ``maybe_handle_link_community_confirmation``; must run in the same
    place in the dispatch chain, for the same reason."""
    if event.get("type") != "m.room.message":
        return False
    content = event.get("content") or {}
    if not _is_confirm_reply_body(strip_reply_fallback(content.get("body") or "")):
        return False
    target_event_id = _reply_target_event_id(content)
    if not target_event_id:
        return False

    room_id = event.get("room_id", "")
    sender = event.get("sender", "")
    if not room_id or not sender:
        return False

    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    try:
        target_event = await request.app.state.synapse.get_event(room_id, target_event_id, as_user_id=bot_mxid, decrypt=True)
    except SynapseError:
        return False
    if not is_own_bot(target_event.get("sender"), config):
        return False
    warning_body = (target_event.get("content") or {}).get("body") or ""
    if _LINK_GROUP_WARNING_MARKER not in warning_body:
        return False

    # See the identical comment in maybe_handle_link_community_confirmation
    # above -- same bug, same fix: the character class has to match every
    # char sanitize_localpart_component can actually produce, not just
    # a-z0-9_.
    match = re.search(r"\(([a-z0-9._=\-/]+)@", warning_body)
    if match is None:
        return False
    group_id = match.group(1)

    token = _command_relates_to_var.set(_preserve_command_thread(content, event.get("event_id")))
    try:
        await _execute_link_group(request, sender=sender, room_id=room_id, group_id=group_id)
    finally:
        _command_relates_to_var.reset(token)
    return True


_TRUTHY_FIELD_VALUES = {"true", "yes", "on", "1"}
_FALSY_FIELD_VALUES = {"false", "no", "off", "0"}


def _parse_bool_field(value: str, *, default: bool) -> bool:
    lowered = value.strip().lower()
    if lowered in _TRUTHY_FIELD_VALUES:
        return True
    if lowered in _FALSY_FIELD_VALUES:
        return False
    return default


# ";publish" is real, consequential, and slow (an HTTP delivery round-trip
# per follower). Confirmed live 2026-07-25: Synapse redelivered the same
# command event via a second AppService transaction while the first was
# still mid-delivery, so its OWN early "already published?" check (keyed on
# the VIDEO's event, only recorded partway through the first run) hadn't
# been written yet by the time the second run's identical check ran, and
# the second run's fast "not yet published" path raced ahead of the first
# run's slow one, replying "already published" BEFORE the first run's own
# real "Published" notice ("already published" arrived first purely
# because it did far less work before replying). No actual duplicate
# content was created (the video-level check still correctly prevented a
# second video object once the first run's write landed), but the extra,
# confusing notice is exactly the same "no guard against redelivery"
# failure mode ``bridge.reaction_bridge.maybe_federate_reaction`` already
# hit and fixed for reactions (see its own near-identical comment); this
# is that same fix, for the COMMAND event itself rather than a video.
_PUBLISH_REDELIVERY_DEDUP_WINDOW_SECONDS = 300.0
_recent_publish_command_events: dict[str, float] = {}


def _is_redelivered_publish_command(command_event_id: str | None) -> bool:
    if not command_event_id:
        return False  # no event id to key on at all -- nothing to dedup against, let it proceed
    now = time.monotonic()
    seen_at = _recent_publish_command_events.get(command_event_id)
    _recent_publish_command_events[command_event_id] = now
    return seen_at is not None and now - seen_at < _PUBLISH_REDELIVERY_DEDUP_WINDOW_SECONDS


async def widget_publish_video(
    request: Request, *, matrix_user_id: str, channel_username: str,
    mxc: str, filename: str, mimetype: str, size: int | None,
    name: str, category: str, licence: str, language: str, tags: str,
    sensitive: bool, comments_enabled: bool, description: str, thumbnail_mxc: str,
    duration_ms: int | None = None, width: int | None = None, height: int | None = None,
) -> tuple[bool, str]:
    """Publishes a video to a channel from the widget's own Publish form.

    This needs to exist separately from ``_handle_publish`` at all because
    that command requires a REAL Matrix video message already sent by the
    channel's owner inside the channel room, for it to reply to -- and the
    widget (via the AppService's own access token) can never send a
    message as an arbitrary real human user (a hard platform constraint,
    confirmed repeatedly elsewhere in this bridge -- see
    ``bridge.reaction_bridge``'s own notes on it). This bridges the gap by
    having the BOT send that message instead, decorated with MSC4144's
    ``com.beeper.per_message_profile`` (``_build_per_message_profile``) so
    it reads as the owner's own post -- the same mechanism already used
    for ``send_repost``'s echo cards and other bot-sent-but-attributed
    messages elsewhere in this bridge, not a new impersonation path. Once
    that real Matrix event exists, it's functionally indistinguishable
    from one the owner sent by hand, so this hands off to the EXACT SAME
    ``_handle_publish`` the chat command uses (via a synthesized reply
    whose body is the same ``key: value`` text ``;publish`` itself parses)
    rather than reimplementing any of its validation/AP-building/delivery
    logic.

    ``duration_ms``/``width``/``height`` -- a browser upload has no way to
    carry real video metadata in the raw bytes POST itself (unlike a
    native Matrix client, which probes the file and sets these on
    ``content.info`` before sending), so the widget's own publish form
    probes them client-side (an offscreen ``<video>`` element) and passes
    them along here to go in the SAME place a native client's own upload
    would have put them. Without a real ``duration``, PeerTube's own
    remote-video validator silently discards the video entirely on
    import -- same failure class as a missing icon (see
    ``bridge.peertube``'s own ``DEFAULT_THUMBNAIL_WIDTH``/``HEIGHT``
    comment for the icon case, and this field's own ``Video.uuid``
    docstring in ``bridge.activitypub.models`` for the identical
    "delivery succeeds, video never appears, no error anywhere" pattern)
    -- confirmed live 2026-10-25: the first two videos ever published
    through this widget feature had no duration (this parameter didn't
    exist yet) and never showed up on any following remote instance
    despite a confirmed-successful federation delivery.

    Returns ``(ok, message)`` the same shape ``_handle_create_profile``
    does, for the SAME reason (the widget has nowhere to show a room
    notice from) -- but ``_handle_publish`` itself was NOT given that same
    treatment (too large a function to be worth it for this one caller),
    so a `True` here only means "a video message was sent and handed to
    `_handle_publish`", not "publishing definitely succeeded" -- the real
    outcome is still only visible as a room notice in the channel room."""
    repository = request.app.state.repository
    channel = await repository.get_peertube_channel(channel_username)
    if channel is None:
        return False, "No such channel."
    owner = await repository.get_local_actor(channel.owner_username)
    if owner is None or owner.matrix_user_id != matrix_user_id:
        return False, "Only the channel's owner can publish to it."
    name = name.strip()
    if not name:
        return False, "A name is required."

    config = request.app.state.config
    synapse = request.app.state.synapse
    bot_mxid = _bot_mxid(config)

    info: dict[str, Any] = {"mimetype": mimetype or "video/mp4"}
    if size:
        info["size"] = size
    if thumbnail_mxc:
        info["thumbnail_url"] = thumbnail_mxc
    if duration_ms:
        info["duration"] = duration_ms
    if width:
        info["w"] = width
    if height:
        info["h"] = height
    video_content: dict[str, Any] = {
        "msgtype": "m.video", "body": filename or "video", "url": mxc, "info": info,
    }

    # Local import -- reaction_bridge imports FROM this module, so a
    # top-level import here would be circular.
    from bridge.reaction_bridge import _build_per_message_profile

    per_message_profile = await _build_per_message_profile(request, owner)
    if per_message_profile is not None:
        video_content[PER_MESSAGE_PROFILE_FIELD] = per_message_profile

    try:
        video_event_id = await synapse.send_message_event(channel.room_id, video_content, as_user_id=bot_mxid)
    except SynapseError as exc:
        logger.warning("Could not send widget-published video into %s: %s", channel.room_id, exc)
        return False, "Could not send that video into the channel room."

    body_lines = [";publish", f"name: {name}"]
    if category:
        body_lines.append(f"category: {category}")
    if licence:
        body_lines.append(f"license: {licence}")
    if language:
        body_lines.append(f"language: {language}")
    if tags:
        body_lines.append(f"tags: {tags}")
    if sensitive:
        body_lines.append("sensitive: true")
    if not comments_enabled:
        body_lines.append("commentsenabled: false")
    body = "\n".join(body_lines)
    if description:
        body += "\n\n" + description
    synthetic_content = {
        "body": body,
        "m.relates_to": {"m.in_reply_to": {"event_id": video_event_id}},
    }
    await _handle_publish(request, sender=matrix_user_id, room_id=channel.room_id, content=synthetic_content)
    return True, "Submitted -- check the channel room for the result."


async def widget_edit_video(
    request: Request, *, matrix_user_id: str, channel_username: str, local_video_id: str,
    name: str, category: str, licence: str, language: str, tags: str,
    sensitive: bool, comments_enabled: bool, description: str, thumbnail_mxc: str,
) -> tuple[bool, str]:
    """Edits an already-published video's metadata from the widget's own
    channel page. Unlike ``widget_publish_video``, this needs no bot-sent
    stand-in message at all: the video's own ``FederatedEvent`` record
    already points at a real Matrix event to target, whether that
    message was originally sent by the bot (a widget-originated publish)
    or by the owner's own Matrix client directly (a chat-command
    publish) -- edits work identically either way. Hands off to the
    exact same ``_handle_edit`` the ``;edit`` command uses (same
    key:value body syntax), mirroring ``widget_publish_video``'s own
    handoff to ``_handle_publish``.

    The video FILE itself is intentionally not editable here, same as
    ``;edit`` itself (see its own docstring) -- use "replace video" for
    that, unchanged, chat-only.

    Every field below is always sent explicitly (never omitted) except
    ``thumbnail_mxc``, so this always behaves as a full overwrite of the
    form's current state -- including clearing a category/tags/etc. the
    widget form shows as blank -- EXCEPT the thumbnail, which is left
    alone (``_handle_edit`` keeps whatever's already set) unless a new
    one was actually picked, since the widget always pre-fills the
    existing one and "didn't touch it" shouldn't read as "clear it".

    Returns ``(ok, message)`` for the same reason ``widget_publish_video``
    does -- a `True` here only means "an edit was submitted", not that it
    definitely took; the real outcome is still only a room notice."""
    repository = request.app.state.repository
    channel = await repository.get_peertube_channel(channel_username)
    if channel is None:
        return False, "No such channel."
    owner = await repository.get_local_actor(channel.owner_username)
    if owner is None or owner.matrix_user_id != matrix_user_id:
        return False, "Only the channel's owner can edit its videos."

    name = name.strip()
    if not name:
        return False, "A name is required."

    config = request.app.state.config
    base = config.bridge.public_base_url
    ap_object_id = f"{actor_url(base, channel.username)}/videos/{local_video_id}"
    federated = await repository.get_federated_event_by_ap_object(ap_object_id)
    if federated is None:
        return False, "No such video."

    body_lines = [
        ";edit", f"name: {name}", f"category: {category}", f"license: {licence}", f"language: {language}",
        f"tags: {tags}", f"sensitive: {'true' if sensitive else 'false'}",
        f"commentsenabled: {'true' if comments_enabled else 'false'}",
    ]
    if thumbnail_mxc:
        body_lines.append(f"thumbnail: {thumbnail_mxc}")
    body = "\n".join(body_lines)
    if description:
        body += "\n\n" + description
    synthetic_content = {
        "body": body,
        "m.relates_to": {"m.in_reply_to": {"event_id": federated.event_id}},
    }
    await _handle_edit(request, sender=matrix_user_id, room_id=federated.room_id, content=synthetic_content)
    return True, "Submitted -- check the channel room for the result."


async def widget_unpublish_video(
    request: Request, *, matrix_user_id: str, channel_username: str, local_video_id: str,
) -> tuple[bool, str]:
    """Retracts an already-published video from the widget's own channel
    page (a real AP ``Delete``), resolved from the video's own
    ``FederatedEvent`` record instead of a reply-to Matrix event, since
    the widget has no message to reply to. Hands off to the exact same
    ``_handle_unpublish`` the ``;unpublish`` command uses, which does
    NOT touch the underlying Matrix video message (see its own
    docstring) -- so the same video can be re-published afterward,
    through this widget or the chat command, either way.

    Returns ``(ok, message)`` for the same reason ``widget_edit_video``
    does."""
    repository = request.app.state.repository
    channel = await repository.get_peertube_channel(channel_username)
    if channel is None:
        return False, "No such channel."
    owner = await repository.get_local_actor(channel.owner_username)
    if owner is None or owner.matrix_user_id != matrix_user_id:
        return False, "Only the channel's owner can unpublish from it."

    config = request.app.state.config
    base = config.bridge.public_base_url
    ap_object_id = f"{actor_url(base, channel.username)}/videos/{local_video_id}"
    federated = await repository.get_federated_event_by_ap_object(ap_object_id)
    if federated is None:
        return False, "No such video."

    synthetic_content = {"m.relates_to": {"m.in_reply_to": {"event_id": federated.event_id}}}
    await _handle_unpublish(request, sender=matrix_user_id, room_id=federated.room_id, content=synthetic_content)
    return True, "Submitted -- check the channel room for the result."


async def _handle_publish(
    request: Request, *, sender: str, room_id: str, content: dict, command_event_id: str | None = None,
) -> None:
    """``;publish``: reply to a video message inside a channel room to
    federate it as a real PeerTube-compatible ``Video`` (see the agreed
    design in the ``project_peertube_channels_scoping`` memory, and
    ``Video``'s own docstring for the object shape this builds). See
    ``parse_key_value_command`` for the shared ``;publish``/``;edit`` body
    syntax this parses ``content["body"]`` with."""
    if _is_redelivered_publish_command(command_event_id):
        return  # same command event seen again recently -- see this check's own module-level comment

    config = request.app.state.config
    if not config.bridge.peertube_channels_enabled:
        await _notice(request, room_id, "PeerTube channels are not enabled on this bridge.")
        return

    repository = request.app.state.repository
    synapse = request.app.state.synapse

    channel = await repository.get_peertube_channel_by_room_id(room_id)
    if channel is None:
        await _notice(
            request, room_id,
            f'"{_COMMAND_PREFIX}publish" only works inside a channel room '
            f'(see "{_COMMAND_PREFIX}create channel").',
        )
        return
    owner = await repository.get_local_actor(channel.owner_username)
    if owner is None or owner.matrix_user_id != sender:
        await _notice(request, room_id, "Only the channel's owner can publish to it.")
        return

    target_event_id = _direct_reply_target_event_id(content)
    if not target_event_id:
        await _notice(
            request, room_id, f'Reply to the video message with "{_COMMAND_PREFIX}publish" to publish it.'
        )
        return
    if await repository.get_federated_event_by_matrix_event(target_event_id) is not None:
        await _notice(
            request, room_id,
            f'That video is already published. Use "{_COMMAND_PREFIX}edit" to change its metadata, or '
            f'"{_COMMAND_PREFIX}replace video" to swap the file.',
        )
        return

    try:
        target_event = await synapse.get_event(room_id, target_event_id)
    except SynapseError:
        await _notice(request, room_id, "Couldn't find that video message.")
        return

    video_content = target_event.get("content") or {}
    # Checked directly off msgtype here, NOT via build_ap_attachment: an
    # ENCRYPTED video (content.file, no top-level content.url) would make
    # build_ap_attachment return None too, indistinguishable from "not a
    # video at all" if checked before resolve_attachment_or_request_
    # confirmation below has a chance to resolve/decrypt it first.
    if video_content.get("msgtype") != "m.video":
        await _notice(request, room_id, f'Reply to an actual video file with "{_COMMAND_PREFIX}publish".')
        return
    mimetype = (video_content.get("info") or {}).get("mimetype") or ""
    if mimetype and mimetype.lower() not in VIDEO_MIMETYPE_ALLOWLIST:
        await _notice(
            request, room_id,
            f'"{mimetype}" isn\'t a recognized video format. Make sure it actually plays in your Matrix '
            "client first.",
        )
        return

    if not await resolve_attachment_or_request_confirmation(
        request, content=video_content, room_id=room_id, sender=sender, trigger_event_id=target_event_id,
        convert_video=False,
    ):
        return  # encrypted; a confirmation request was just sent, nothing to publish yet

    base = config.bridge.public_base_url
    attachment = build_ap_attachment(base, video_content)
    if attachment is None:
        await _notice(request, room_id, "Couldn't resolve that video's media URL.")
        return

    body = content.get("body") or ""
    fields, description = parse_key_value_command(body)
    name = fields.get("name", "").strip()
    if not name:
        await _notice(request, room_id, f'"{_COMMAND_PREFIX}publish" needs a "name: ..." field.')
        return

    category = None
    if fields.get("category"):
        category_id = resolve_category(fields["category"])
        if category_id is None:
            await _notice(request, room_id, f'"{fields["category"]}" isn\'t a recognized category.')
            return
        category = VideoIdentifier(str(category_id), fields["category"])

    licence = None
    licence_name = fields.get("license") or fields.get("licence")
    if licence_name:
        licence_id = resolve_licence(licence_name)
        if licence_id is None:
            await _notice(request, room_id, f'"{licence_name}" isn\'t a recognized license.')
            return
        licence = VideoIdentifier(str(licence_id), licence_name)

    language = None
    if fields.get("language"):
        lang_id, lang_name = resolve_language(fields["language"])
        language = VideoIdentifier(lang_id, lang_name)

    tags = [t.strip() for t in fields.get("tags", "").split(",") if t.strip()]
    sensitive = _parse_bool_field(fields.get("sensitive", ""), default=False)
    comments_enabled = _parse_bool_field(fields.get("commentsenabled", ""), default=True)

    info = video_content.get("info") or {}
    duration_ms = info.get("duration")
    duration_seconds = (
        round(duration_ms / 1000) if isinstance(duration_ms, (int, float)) and duration_ms > 0 else None
    )

    thumbnail_mxc = fields.get("thumbnail") or info.get("thumbnail_url")
    thumbnail_file = info.get("thumbnail_file")
    if not thumbnail_mxc and isinstance(thumbnail_file, dict):
        thumbnail_mxc = thumbnail_file.get("url")
    icon_url = None
    if thumbnail_mxc:
        try:
            icon_url = media_url(base, thumbnail_mxc)
        except ValueError:
            icon_url = None
    thumbnail_info = info.get("thumbnail_info") or {}

    local_video_id = uuid.uuid4().hex
    video_id = f"{actor_url(base, channel.username)}/videos/{local_video_id}"
    published = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    owner_actor_id = actor_url(base, owner.username)
    channel_actor_id = actor_url(base, channel.username)

    video = Video(
        id=video_id,
        uuid=format_video_uuid(local_video_id),
        name=name,
        attributed_to=[{"type": "Person", "id": owner_actor_id}, {"type": "Group", "id": channel_actor_id}],
        published=published,
        # Same value as published, not left unset -- PeerTube's own remote-
        # video validator (sanitizeAndCheckVideoTorrentObject, confirmed by
        # reading their real source 2026-07-25) requires "updated" to be a
        # valid date UNCONDITIONALLY, not just when a video has actually
        # been edited; a fresh video with no "updated" field at all fails
        # that check outright and never imports, one more silent
        # PeerTube-side rejection in the same family as Video.uuid's own.
        updated=published,
        url_html=video_id,
        media_url=video_media_url(attachment["url"], attachment.get("mediaType") or "video/mp4"),
        media_type=attachment.get("mediaType") or "video/mp4",
        duration_seconds=duration_seconds,
        media_size=info.get("size"),
        media_width=info.get("w"),
        media_height=info.get("h"),
        icon_url=icon_url,
        icon_width=thumbnail_info.get("w") or DEFAULT_THUMBNAIL_WIDTH,
        icon_height=thumbnail_info.get("h") or DEFAULT_THUMBNAIL_HEIGHT,
        content=description or None,
        category=category,
        licence=licence,
        language=language,
        tags=tags,
        sensitive=sensitive,
        comments_enabled=comments_enabled,
        to=[AS_PUBLIC, channel_actor_id],
        cc=[followers_url(base, owner.username)],
        audience=channel_actor_id,
    )

    create_activity = Activity(
        id=f"{video_id}/activity", type="Create", actor=owner_actor_id, object=video,
        published=published, to=video.to, cc=video.cc,
    )
    announce_activity = Activity(
        id=new_activity_id(channel_actor_id, "announces", video_id), type="Announce", actor=channel_actor_id, object=video_id,
        published=published, to=video.to, cc=video.cc,
    )

    await repository.mark_media_published(video_content["url"])
    if thumbnail_mxc:
        await repository.mark_media_published(thumbnail_mxc)

    await repository.record_federated_event(
        FederatedEvent(
            event_id=target_event_id, room_id=room_id, ap_object_id=video_id, author_actor_id=owner_actor_id,
        )
    )
    await add_to_video_index(synapse, room_id=room_id, local_video_id=local_video_id)

    await synapse.send_state_event(
        room_id, VIDEO_METADATA_STATE_TYPE, local_video_id,
        {
            "name": name,
            "category": fields.get("category"),
            "license": licence_name,
            "language": fields.get("language"),
            "tags": tags,
            "description": description,
            "sensitive": sensitive,
            "commentsEnabled": comments_enabled,
            "thumbnail_mxc": thumbnail_mxc,
            "published": published,
        },
    )

    owner_followers = await repository.list_followers(owner.username)
    channel_followers = await repository.list_followers(channel.username)
    # Backgrounded, not awaited -- see _deliver_video_activity_in_background's
    # own docstring for why even concurrent (gather) delivery still isn't
    # safe to await before the confirmation notice below.
    _deliver_video_activity_in_background(asyncio.gather(
        *(
            deliver_to_actor_or_followers(
                request, target_actor_id=recipient_actor_id, activity=create_activity.to_dict(),
                key_id=main_key_id(base, owner.username), private_key_pem=owner.private_key_pem,
            )
            for recipient_actor_id in owner_followers
        ),
        *(
            deliver_to_actor_or_followers(
                request, target_actor_id=recipient_actor_id, activity=announce_activity.to_dict(),
                key_id=main_key_id(base, channel.username), private_key_pem=channel.private_key_pem,
            )
            for recipient_actor_id in channel_followers
        ),
    ))

    message = f'Published "{name}" to {domains.handle(channel.username, at=False)}.'
    if not icon_url:
        message += (
            f' No thumbnail was found on that video message. You can set one later with '
            f'"{_COMMAND_PREFIX}edit thumbnail: mxc://...".'
        )
    await _notice(request, room_id, message)


async def _handle_unpublish(request: Request, *, sender: str, room_id: str, content: dict) -> None:
    """``;unpublish``: reply to an already-published video to retract it (a
    real AP ``Delete``) WITHOUT touching the underlying Matrix message,
    see the agreed design. Clears the ``FederatedEvent`` record tying that
    Matrix event to its AP video id, which is what makes a clean
    re-";publish" of the same still-existing message work afterward."""
    config = request.app.state.config
    if not config.bridge.peertube_channels_enabled:
        await _notice(request, room_id, "PeerTube channels are not enabled on this bridge.")
        return
    repository = request.app.state.repository
    synapse = request.app.state.synapse

    channel = await repository.get_peertube_channel_by_room_id(room_id)
    if channel is None:
        await _notice(request, room_id, f'"{_COMMAND_PREFIX}unpublish" only works inside a channel room.')
        return
    owner = await repository.get_local_actor(channel.owner_username)
    if owner is None or owner.matrix_user_id != sender:
        await _notice(request, room_id, "Only the channel's owner can unpublish from it.")
        return

    federated = await _video_reply_target_federated_event(request, content)
    if federated is None:
        await _notice(
            request, room_id,
            f'Reply to an already-published video with "{_COMMAND_PREFIX}unpublish" to retract it.',
        )
        return

    base = config.bridge.public_base_url
    owner_actor_id = actor_url(base, owner.username)
    channel_actor_id = actor_url(base, channel.username)
    delete_activity = Activity(
        id=f"{federated.ap_object_id}/deletes/{uuid.uuid4().hex}",
        type="Delete",
        actor=owner_actor_id,
        object=federated.ap_object_id,
    )
    # A separate, independently-signed twin for the channel's OWN followers
    # (e.g. someone who subscribed to the channel on PeerTube but never
    # followed the owner personally) -- see _handle_publish's Create+
    # Announce split for the identical reasoning. Delivering the
    # owner-signed activity straight to a channel-only follower gets
    # rejected outright (confirmed live: PeerTube 403 "Invalid signature"
    # for a recipient that had only ever seen an Accept from the channel
    # actor, never from the owner).
    delete_activity_as_channel = Activity(
        id=new_activity_id(channel_actor_id, "deletes"),
        type="Delete",
        actor=channel_actor_id,
        object=federated.ap_object_id,
    )
    owner_followers = await repository.list_followers(owner.username)
    channel_followers = await repository.list_followers(channel.username)
    # Backgrounded, not awaited -- see _deliver_video_activity_in_background's
    # own docstring for why even concurrent (gather) delivery still isn't
    # safe to await before the confirmation notice below.
    _deliver_video_activity_in_background(asyncio.gather(
        *(
            deliver_to_actor_or_followers(
                request, target_actor_id=recipient_actor_id, activity=delete_activity.to_dict(),
                key_id=main_key_id(base, owner.username), private_key_pem=owner.private_key_pem,
            )
            for recipient_actor_id in owner_followers
        ),
        *(
            deliver_to_actor_or_followers(
                request, target_actor_id=recipient_actor_id, activity=delete_activity_as_channel.to_dict(),
                key_id=main_key_id(base, channel.username), private_key_pem=channel.private_key_pem,
            )
            for recipient_actor_id in channel_followers
        ),
    ))

    await repository.delete_federated_event(federated.event_id)
    local_video_id = federated.ap_object_id.rsplit("/", 1)[-1]
    await remove_from_video_index(synapse, room_id=room_id, local_video_id=local_video_id)
    await _notice(
        request, room_id, "Unpublished. The video message itself is untouched, so you can re-publish it later."
    )


async def _handle_edit(request: Request, *, sender: str, room_id: str, content: dict) -> None:
    """``;edit``: reply to an already-published video to change its
    metadata ONLY (name/category/license/language/tags/description/
    sensitive/commentsEnabled/thumbnail); the video FILE is immutable
    through this command (see ``;replace video``). Sends a real AP
    ``Update`` on the SAME existing video id. Same key:value syntax as
    ``;publish`` (see ``parse_key_value_command``), but every field is
    OPTIONAL here: whatever isn't given is left exactly as it already was."""
    config = request.app.state.config
    if not config.bridge.peertube_channels_enabled:
        await _notice(request, room_id, "PeerTube channels are not enabled on this bridge.")
        return
    repository = request.app.state.repository
    synapse = request.app.state.synapse

    channel = await repository.get_peertube_channel_by_room_id(room_id)
    if channel is None:
        await _notice(request, room_id, f'"{_COMMAND_PREFIX}edit" only works inside a channel room.')
        return
    owner = await repository.get_local_actor(channel.owner_username)
    if owner is None or owner.matrix_user_id != sender:
        await _notice(request, room_id, "Only the channel's owner can edit its videos.")
        return

    federated = await _video_reply_target_federated_event(request, content)
    if federated is None:
        await _notice(
            request, room_id,
            f'Reply to an already-published video with "{_COMMAND_PREFIX}edit" to change its metadata.',
        )
        return

    local_video_id = federated.ap_object_id.rsplit("/", 1)[-1]
    try:
        existing = await synapse.get_room_state(room_id, VIDEO_METADATA_STATE_TYPE, local_video_id)
    except SynapseError:
        existing = {}

    try:
        video_event = await synapse.get_event(room_id, federated.event_id)
    except SynapseError:
        await _notice(request, room_id, "Couldn't find that video's own message anymore.")
        return
    video_content = video_event.get("content") or {}
    base = config.bridge.public_base_url
    attachment = build_ap_attachment(base, video_content)
    if attachment is None:
        await _notice(request, room_id, "Couldn't resolve that video's media URL.")
        return
    info = video_content.get("info") or {}
    duration_ms = info.get("duration")
    duration_seconds = (
        round(duration_ms / 1000) if isinstance(duration_ms, (int, float)) and duration_ms > 0 else None
    )

    body = content.get("body") or ""
    fields, description = parse_key_value_command(body)

    name = (fields.get("name") if "name" in fields else existing.get("name")) or ""
    name = name.strip()
    if not name:
        await _notice(request, room_id, f'"{_COMMAND_PREFIX}edit" needs a name (either already set, or given now).')
        return

    category_name = fields.get("category") if "category" in fields else existing.get("category")
    category = None
    if category_name:
        category_id = resolve_category(category_name)
        if category_id is None:
            await _notice(request, room_id, f'"{category_name}" isn\'t a recognized category.')
            return
        category = VideoIdentifier(str(category_id), category_name)

    licence_name = (
        (fields.get("license") or fields.get("licence")) if ("license" in fields or "licence" in fields)
        else existing.get("license")
    )
    licence = None
    if licence_name:
        licence_id = resolve_licence(licence_name)
        if licence_id is None:
            await _notice(request, room_id, f'"{licence_name}" isn\'t a recognized license.')
            return
        licence = VideoIdentifier(str(licence_id), licence_name)

    language_code = fields.get("language") if "language" in fields else existing.get("language")
    language = VideoIdentifier(*resolve_language(language_code)) if language_code else None

    tags = (
        [t.strip() for t in fields["tags"].split(",") if t.strip()] if "tags" in fields
        else list(existing.get("tags") or [])
    )
    sensitive = (
        _parse_bool_field(fields["sensitive"], default=False) if "sensitive" in fields
        else bool(existing.get("sensitive", False))
    )
    comments_enabled = (
        _parse_bool_field(fields["commentsenabled"], default=True) if "commentsenabled" in fields
        else bool(existing.get("commentsEnabled", True))
    )
    thumbnail_mxc = fields.get("thumbnail") if "thumbnail" in fields else existing.get("thumbnail_mxc")
    icon_url = None
    if thumbnail_mxc:
        try:
            icon_url = media_url(base, thumbnail_mxc)
        except ValueError:
            icon_url = None
    thumbnail_info = info.get("thumbnail_info") or {}
    # An empty description here is ambiguous (never sent one at all, vs.
    # sent a blank line then nothing); parse_key_value_command can't tell
    # those apart, so this always treats it as "unchanged" rather than
    # risking silently wiping out a real existing description.
    final_description = description or existing.get("description", "")

    owner_actor_id = actor_url(base, owner.username)
    channel_actor_id = actor_url(base, channel.username)
    published_at = existing.get("published") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    updated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    video = Video(
        id=federated.ap_object_id,
        uuid=format_video_uuid(local_video_id),
        name=name,
        attributed_to=[{"type": "Person", "id": owner_actor_id}, {"type": "Group", "id": channel_actor_id}],
        published=published_at,
        updated=updated,
        url_html=federated.ap_object_id,
        media_url=video_media_url(attachment["url"], attachment.get("mediaType") or "video/mp4"),
        media_type=attachment.get("mediaType") or "video/mp4",
        duration_seconds=duration_seconds,
        media_size=info.get("size"),
        media_width=info.get("w"),
        media_height=info.get("h"),
        icon_url=icon_url,
        icon_width=thumbnail_info.get("w") or DEFAULT_THUMBNAIL_WIDTH,
        icon_height=thumbnail_info.get("h") or DEFAULT_THUMBNAIL_HEIGHT,
        content=final_description or None,
        category=category,
        licence=licence,
        language=language,
        tags=tags,
        sensitive=sensitive,
        comments_enabled=comments_enabled,
        to=[AS_PUBLIC, channel_actor_id],
        cc=[followers_url(base, owner.username)],
        audience=channel_actor_id,
    )
    update_activity = Activity(
        id=f"{federated.ap_object_id}/updates/{uuid.uuid4().hex}", type="Update", actor=owner_actor_id,
        object=video, published=updated, to=video.to, cc=video.cc,
    )
    # A separate, independently-signed twin for the channel's OWN followers
    # -- see _handle_publish's Create+Announce split for the identical
    # reasoning. Delivering the owner-signed activity straight to a
    # channel-only follower gets rejected outright (confirmed live:
    # PeerTube 403 "Invalid signature" for a recipient that had only ever
    # seen an Accept from the channel actor, never from the owner).
    update_activity_as_channel = Activity(
        id=new_activity_id(channel_actor_id, "updates"), type="Update", actor=channel_actor_id,
        object=video, published=updated, to=video.to, cc=video.cc,
    )

    await synapse.send_state_event(
        room_id, VIDEO_METADATA_STATE_TYPE, local_video_id,
        {
            "name": name,
            "category": category_name,
            "license": licence_name,
            "language": language_code,
            "tags": tags,
            "description": final_description,
            "sensitive": sensitive,
            "commentsEnabled": comments_enabled,
            "thumbnail_mxc": thumbnail_mxc,
            "published": published_at,
        },
    )

    owner_followers = await repository.list_followers(owner.username)
    channel_followers = await repository.list_followers(channel.username)
    # Backgrounded, not awaited -- see _deliver_video_activity_in_background's
    # own docstring for why even concurrent (gather) delivery still isn't
    # safe to await before the confirmation notice below.
    _deliver_video_activity_in_background(asyncio.gather(
        *(
            deliver_to_actor_or_followers(
                request, target_actor_id=recipient_actor_id, activity=update_activity.to_dict(),
                key_id=main_key_id(base, owner.username), private_key_pem=owner.private_key_pem,
            )
            for recipient_actor_id in owner_followers
        ),
        *(
            deliver_to_actor_or_followers(
                request, target_actor_id=recipient_actor_id, activity=update_activity_as_channel.to_dict(),
                key_id=main_key_id(base, channel.username), private_key_pem=channel.private_key_pem,
            )
            for recipient_actor_id in channel_followers
        ),
    ))

    await _notice(request, room_id, f'Updated "{name}".')


async def _handle_replace_video(request: Request, *, sender: str, room_id: str, content: dict, argument: str) -> None:
    """``;replace video``: swap the underlying file of an already-published
    video. Sends ``Update`` on the SAME AP video id (not a fresh publish),
    re-runs the mimetype gate, re-derives duration/dimensions. Two
    invocation shapes (see the agreed design):

    (a) Bare, replying DIRECTLY to the newly-sent replacement file (which
        itself sits inside the published video's own thread), resolved
        by walking to whichever published video that thread belongs to.
    (b) ``;replace video mxc://server/mediaid``, replying directly to the
        ORIGINAL published video, explicitly naming the new file."""
    config = request.app.state.config
    if not config.bridge.peertube_channels_enabled:
        await _notice(request, room_id, "PeerTube channels are not enabled on this bridge.")
        return
    repository = request.app.state.repository
    synapse = request.app.state.synapse

    channel = await repository.get_peertube_channel_by_room_id(room_id)
    if channel is None:
        await _notice(request, room_id, f'"{_COMMAND_PREFIX}replace video" only works inside a channel room.')
        return
    owner = await repository.get_local_actor(channel.owner_username)
    if owner is None or owner.matrix_user_id != sender:
        await _notice(request, room_id, "Only the channel's owner can replace its videos.")
        return

    base = config.bridge.public_base_url
    mxc_argument = argument.strip()

    if mxc_argument:
        # Reply is to the ORIGINAL published video, same as ";edit"/
        # ";unpublish" -- _video_reply_target_federated_event's thread-root
        # fallback (only when that root is itself video-shaped) is needed
        # here for the exact same reason it's needed there: a genuine
        # Matrix thread reply's m.in_reply_to points at the thread's latest
        # event, not its root.
        federated = await _video_reply_target_federated_event(request, content)
        if federated is None:
            await _notice(request, room_id, "That reply isn't to an already-published video.")
            return
        if not mxc_argument.startswith("mxc://"):
            await _notice(request, room_id, f'"{mxc_argument}" isn\'t a valid mxc:// URI.')
            return
        new_mxc = mxc_argument
        # No Matrix event carries this mxc's own info block here (nothing
        # sent it as a real m.video message in view); a real content-type
        # probe against Synapse's own media API is the only trustworthy way
        # to get a mimetype for the gate below; width/height/duration stay
        # unknown for this shape, which Video already treats as optional.
        try:
            server_name, media_id = new_mxc.removeprefix("mxc://").split("/", 1)
            media_download = await synapse.download_media(server_name, media_id)
        except (SynapseError, ValueError):
            await _notice(request, room_id, "Couldn't fetch that media; check the mxc:// URI.")
            return
        new_mimetype = media_download.content_type
        new_info: dict = {}
    else:
        # Reply is to the newly-sent replacement file itself, not the
        # published video -- an exact m.in_reply_to match, no thread-root
        # fallback: this is naturally a direct "reply to the file I just
        # sent" action, not a reply somewhere inside an existing thread.
        target_event_id = _direct_reply_target_event_id(content)
        if not target_event_id:
            await _notice(
                request, room_id,
                f'Reply to the already-published video (with "{_COMMAND_PREFIX}replace video mxc://...") or to '
                f'the newly-sent replacement file (with bare "{_COMMAND_PREFIX}replace video") to use it.',
            )
            return
        try:
            new_file_event = await synapse.get_event(room_id, target_event_id)
        except SynapseError:
            await _notice(request, room_id, "Couldn't find that replacement file.")
            return
        new_file_content = new_file_event.get("content") or {}
        if new_file_content.get("msgtype") != "m.video":
            await _notice(
                request, room_id,
                f'Reply to an actual video file with bare "{_COMMAND_PREFIX}replace video", or name one '
                f'explicitly with "{_COMMAND_PREFIX}replace video mxc://...".',
            )
            return

        relates_to = new_file_content.get("m.relates_to") or {}
        candidate_ids: list[str] = []
        direct = (relates_to.get("m.in_reply_to") or {}).get("event_id")
        if direct:
            candidate_ids.append(direct)
        if relates_to.get("rel_type") == "m.thread":
            root = relates_to.get("event_id")
            if root and root not in candidate_ids:
                candidate_ids.append(root)
        federated = None
        for candidate_id in candidate_ids:
            candidate = await repository.get_federated_event_by_matrix_event(candidate_id)
            # Only accept a candidate whose tracked object actually IS a
            # video -- the thread-root fallback (unlike the direct-reply
            # candidate before it) can land on completely unrelated tracked
            # content that happens to share the same thread (e.g. a Chat
            # message's own FederatedEvent), confirmed live 2026-07-25 as
            # the exact cause of a false "already published"/wrong-target
            # match elsewhere in this same command family.
            if candidate is not None and "/videos/" in candidate.ap_object_id:
                federated = candidate
                break
        if federated is None:
            await _notice(request, room_id, "Couldn't find which published video this replacement belongs to.")
            return

        mimetype = (new_file_content.get("info") or {}).get("mimetype") or ""
        if mimetype and mimetype.lower() not in VIDEO_MIMETYPE_ALLOWLIST:
            await _notice(
                request, room_id,
                f'"{mimetype}" isn\'t a recognized video format. Make sure it actually plays in your Matrix '
                "client first.",
            )
            return
        if not await resolve_attachment_or_request_confirmation(
            request, content=new_file_content, room_id=room_id, sender=sender, trigger_event_id=target_event_id,
            convert_video=False,
        ):
            return
        attachment = build_ap_attachment(base, new_file_content)
        if attachment is None:
            await _notice(request, room_id, "Couldn't resolve that video's media URL.")
            return
        new_mxc = new_file_content["url"]
        new_mimetype = attachment.get("mediaType") or "video/mp4"
        new_info = new_file_content.get("info") or {}

    local_video_id = federated.ap_object_id.rsplit("/", 1)[-1]
    try:
        existing = await synapse.get_room_state(room_id, VIDEO_METADATA_STATE_TYPE, local_video_id)
    except SynapseError:
        existing = {}
    name = (existing.get("name") or "").strip()
    if not name:
        await _notice(request, room_id, "Couldn't find that video's existing metadata.")
        return

    await repository.mark_media_published(new_mxc)
    new_media_url = video_media_url(media_url(base, new_mxc), new_mimetype)

    duration_ms = new_info.get("duration")
    duration_seconds = (
        round(duration_ms / 1000) if isinstance(duration_ms, (int, float)) and duration_ms > 0 else None
    )

    category_name = existing.get("category")
    category = None
    if category_name:
        category_id = resolve_category(category_name)
        category = VideoIdentifier(str(category_id), category_name) if category_id is not None else None
    licence_name = existing.get("license")
    licence = None
    if licence_name:
        licence_id = resolve_licence(licence_name)
        licence = VideoIdentifier(str(licence_id), licence_name) if licence_id is not None else None
    language_code = existing.get("language")
    language = VideoIdentifier(*resolve_language(language_code)) if language_code else None
    thumbnail_mxc = existing.get("thumbnail_mxc")
    icon_url = None
    if thumbnail_mxc:
        try:
            icon_url = media_url(base, thumbnail_mxc)
        except ValueError:
            icon_url = None

    owner_actor_id = actor_url(base, owner.username)
    channel_actor_id = actor_url(base, channel.username)
    published_at = existing.get("published") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    updated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    video = Video(
        id=federated.ap_object_id,
        uuid=format_video_uuid(local_video_id),
        name=name,
        attributed_to=[{"type": "Person", "id": owner_actor_id}, {"type": "Group", "id": channel_actor_id}],
        published=published_at,
        updated=updated,
        url_html=federated.ap_object_id,
        media_url=new_media_url,
        media_type=new_mimetype,
        duration_seconds=duration_seconds,
        media_size=new_info.get("size"),
        media_width=new_info.get("w"),
        media_height=new_info.get("h"),
        icon_url=icon_url,
        icon_width=DEFAULT_THUMBNAIL_WIDTH,
        icon_height=DEFAULT_THUMBNAIL_HEIGHT,
        content=existing.get("description") or None,
        category=category,
        licence=licence,
        language=language,
        tags=list(existing.get("tags") or []),
        sensitive=bool(existing.get("sensitive", False)),
        comments_enabled=bool(existing.get("commentsEnabled", True)),
        to=[AS_PUBLIC, channel_actor_id],
        cc=[followers_url(base, owner.username)],
        audience=channel_actor_id,
    )
    update_activity = Activity(
        id=f"{federated.ap_object_id}/updates/{uuid.uuid4().hex}", type="Update", actor=owner_actor_id,
        object=video, published=updated, to=video.to, cc=video.cc,
    )
    # A separate, independently-signed twin for the channel's OWN followers
    # -- see _handle_publish's Create+Announce split for the identical
    # reasoning. Delivering the owner-signed activity straight to a
    # channel-only follower gets rejected outright (confirmed live:
    # PeerTube 403 "Invalid signature" for a recipient that had only ever
    # seen an Accept from the channel actor, never from the owner).
    update_activity_as_channel = Activity(
        id=new_activity_id(channel_actor_id, "updates"), type="Update", actor=channel_actor_id,
        object=video, published=updated, to=video.to, cc=video.cc,
    )

    owner_followers = await repository.list_followers(owner.username)
    channel_followers = await repository.list_followers(channel.username)
    # Backgrounded, not awaited -- see _deliver_video_activity_in_background's
    # own docstring for why even concurrent (gather) delivery still isn't
    # safe to await before the confirmation notice below.
    _deliver_video_activity_in_background(asyncio.gather(
        *(
            deliver_to_actor_or_followers(
                request, target_actor_id=recipient_actor_id, activity=update_activity.to_dict(),
                key_id=main_key_id(base, owner.username), private_key_pem=owner.private_key_pem,
            )
            for recipient_actor_id in owner_followers
        ),
        *(
            deliver_to_actor_or_followers(
                request, target_actor_id=recipient_actor_id, activity=update_activity_as_channel.to_dict(),
                key_id=main_key_id(base, channel.username), private_key_pem=channel.private_key_pem,
            )
            for recipient_actor_id in channel_followers
        ),
    ))

    await _notice(request, room_id, f'Replaced the file for "{name}".')


async def _room_already_bridged_as(request: Request, room_id: str) -> str | None:
    """A short description of what ``room_id`` is ALREADY being used for by
    this bridge, or ``None`` if it isn't recognized as any of them yet.
    Confirmed live 2026-08-27: ``;link profile`` used to skip this check
    entirely, so a user merely invited into a guild's own Shoot Channel
    room could ``;link profile`` there and get it registered as BOTH a
    Profile Room and a Channel room at once -- corrupting bridge state
    while leaving channel messages bridging as if nothing had happened.
    Checked here for every kind of room this bridge tracks by room_id,
    not just the one that was actually hit, since the same hijack shape
    applies to all of them identically."""
    repository = request.app.state.repository

    if await repository.get_local_actor_by_room_id(room_id) is not None:
        return "someone's linked Profile Room"
    if await repository.get_remote_actor_room_by_room_id(room_id) is not None:
        return "a Remote User Room"
    if await repository.get_channel_room_by_room_id(room_id) is not None:
        return "a Shoot guild's Channel room"
    if await repository.get_guild_by_space_room_id(room_id) is not None:
        return "a Shoot guild's Space"
    if await repository.get_peertube_channel_by_room_id(room_id) is not None:
        return "a PeerTube Channel room"
    # The two Lemmy checks and the two Group checks below were missing
    # entirely before this comment was added -- the same hijack this
    # function exists to prevent (confirmed live 2026-08-27, see the
    # docstring) was still open for every one of these four room kinds.
    if await repository.get_lemmy_community_by_room_id(room_id) is not None:
        return "a hosted Lemmy community room"
    if await repository.get_lemmy_community_room_by_room_id(room_id) is not None:
        return "a mirrored Lemmy community room"
    if await repository.get_group_by_room_id(room_id) is not None:
        return "a hosted Group room"
    if await repository.get_group_room_by_room_id(room_id) is not None:
        return "a mirrored Group room"
    if await repository.is_ghost_dm_room(room_id):
        return "a DM room"
    if await repository.is_ghost_chat_room(room_id):
        return "a Chat room"
    if await repository.get_bot_dm_room_owner(room_id) is not None:
        return "a Notifications room"
    return None


async def _sender_controls_room(request: Request, *, room_id: str, sender: str) -> bool:
    """Whether ``sender`` actually has enough power in ``room_id`` right now
    to be trusted with linking it as their own fediverse identity --
    concretely, whether Matrix's own power_levels would let them set
    m.room.name themselves, the same state event ``;link profile`` itself
    tries to set. Fails CLOSED (False) if room state can't even be read --
    unlike the room name/avatar sync later in this function, which is
    best-effort and fine to silently skip, this is the actual security
    gate, so an unverifiable room must never be treated as controlled.

    Room version 12+ gives a room's creator(s) -- the ``m.room.create``
    event's own ``sender``, plus any ``additional_creators`` -- implicit,
    PERMANENT infinite power, and its auth rules forbid them from EVER
    appearing in ``power_levels``' ``users`` map. A plain
    ``power_levels.users.get(sender, users_default)`` lookup never finds
    the real owner of a v12+ room, so creator status has to be checked for
    separately there (confirmed live 2026-11-01: a v12 room's actual
    creator was told by ``;link group`` that they didn't control their own
    room, while another member who merely had an explicit power_levels
    entry passed fine). This bypass is gated on the room actually BEING
    v12+, not just applied to whoever created any room: below v12 a
    creator's power is ordinary and fully mutable (self-demotable, and a
    later admin can hold a higher PL than them), so the plain power_levels
    lookup must stay the sole authority there, same as before this
    existed."""
    config = request.app.state.config
    synapse = request.app.state.synapse
    try:
        state_events = await synapse.get_full_room_state(room_id, as_user_id=_bot_mxid(config))
    except SynapseError:
        return False
    power_levels: dict[str, Any] = {}
    creators: set[str] = set()
    is_v12_plus = False
    for event in state_events:
        if event.get("type") == "m.room.power_levels":
            power_levels = event.get("content") or {}
        elif event.get("type") == "m.room.create":
            create_content = event.get("content") or {}
            try:
                is_v12_plus = int(create_content.get("room_version", "1")) >= 12
            except ValueError:
                is_v12_plus = False  # a non-numeric (e.g. org.*-namespaced) version is never v12+
            if is_v12_plus:
                if event.get("sender"):
                    creators.add(event["sender"])
                creators.update(create_content.get("additional_creators") or [])
    if is_v12_plus and sender in creators:
        return True
    users_default = power_levels.get("users_default", 0)
    sender_level = power_levels.get("users", {}).get(sender, users_default)
    required_level = power_levels.get("events", {}).get("m.room.name", power_levels.get("state_default", 50))
    return sender_level >= required_level


_LINK_PROFILE_WARNING_MARKER = "This will make this room your permanent fediverse profile"


async def _handle_link_profile(request: Request, *, sender: str, room_id: str) -> None:
    """First half of a two-step, confirmation-gated link: runs the real
    gating checks (already linked, room already used for something else,
    sender doesn't actually control the room) up front so an obviously
    invalid request never even gets a scary warning, then sends an
    itemized warning and tells the sender to reply "confirm" -- nothing is
    linked yet just from running this command. See
    ``maybe_handle_link_profile_confirmation`` for how that reply is
    recognized, and ``_execute_link_profile`` for what actually runs once
    confirmed (which redoes these same checks fresh rather than trusting
    anything found here -- state can change in the meantime, same
    reasoning ``_execute_delete_profile`` gives for its own identical
    re-check). Added live 2026-08-29: this used to link immediately with
    no warning at all, and a user who didn't understand a Profile Room is
    permanent (not a one-off action) linked a room already serving another
    purpose entirely -- see issue #6.

    Always derives its username from ``sender``'s Matrix localpart (no
    ``<id>`` form, unlike ``;create profile <id>``) -- but with
    multi-identity support, resolves by THAT SPECIFIC username, not by a
    (now possibly ambiguous) ``matrix_user_id`` lookup, so this correctly
    links an ADDITIONAL identity if ``sender`` already owns one or more
    others, subject to the same ``bridge.max_identities_per_user`` cap as
    ``;create profile``."""
    repository = request.app.state.repository
    config = request.app.state.config

    is_third_party_sender = not is_local_user(config, sender)
    username = default_actor_username(sender, is_third_party=is_third_party_sender)
    existing = await repository.get_local_actor(username)
    if existing is not None and existing.matrix_user_id != sender:
        await _notice(request, room_id, f"{domains.handle(username, at=False)} is already taken.")
        return
    # Same global username namespace as _handle_create_profile's identical
    # check -- unlike that one, this never had a custom_id to validate (the
    # bare form always derives from sender's own localpart), but it can
    # still collide with an existing channel/community of that same name.
    if existing is None and (
        await repository.get_peertube_channel(username) is not None
        or await repository.get_lemmy_community(username) is not None
        or await repository.get_group(username) is not None
    ):
        await _notice(request, room_id, f"{domains.handle(username, at=False)} is already taken.")
        return
    if existing is not None and existing.room_id:
        await _notice(
            request, room_id,
            f"{sender} is already linked as {domains.handle(existing.username, at=False)} "
            f"(room {existing.room_id}).",
            html_message=(
                f"{html.escape(sender)} is already linked as {domains.handle(existing.username, at=False)} "
                f"(room {room_pill_html(existing.room_id)})."
            ),
        )
        return

    if existing is None:
        other_identities = await repository.list_local_actors_by_matrix_id(sender)
        if other_identities and not await _is_matrix_admin(request, sender):
            if len(other_identities) >= config.bridge.max_identities_per_user:
                await _notice(
                    request, room_id,
                    f"You already have {len(other_identities)} identities, the maximum allowed "
                    f'({config.bridge.max_identities_per_user}). Run "{_COMMAND_PREFIX}delete profile" '
                    "to remove one first.",
                )
                return

    already_used_as = await _room_already_bridged_as(request, room_id)
    if already_used_as is not None:
        await _notice(
            request, room_id,
            f"This room is already {already_used_as} -- it can't also become your Profile Room. "
            f'Run "{_COMMAND_PREFIX}create profile" instead for a fresh room of your own, or '
            f'"{_COMMAND_PREFIX}link profile" in a different room you actually control.',
        )
        return

    if not await _sender_controls_room(request, room_id=room_id, sender=sender):
        await _notice(
            request, room_id,
            f'"{_COMMAND_PREFIX}link profile" needs you to actually control this room -- high enough '
            "power to set its name/avatar yourself -- not just be a member of it. Give yourself (or "
            f'have an admin give you) a higher power level here, or run "{_COMMAND_PREFIX}create '
            'profile" instead for a fresh room the bot makes you the owner of.',
        )
        return

    reattaching = existing is not None
    warning = (
        f"⚠️ {_LINK_PROFILE_WARNING_MARKER}. From now on, everything sent here publishes to the "
        "fediverse under this identity -- this isn't a one-off action, it's a lasting change to what "
        "this room IS. "
        + (
            "Your previous followers/following will be restored onto it. "
            if reattaching else
            "This room's own name/avatar/topic will be adopted as the profile's (best-effort, needs "
            "the bot to have enough power here). "
        )
        + 'Reply to THIS message with "confirm" to go ahead.'
    )
    formatted_warning = (
        f"<p>⚠️ {_LINK_PROFILE_WARNING_MARKER}. From now on, everything sent here publishes to the "
        "fediverse under this identity -- this isn't a one-off action, it's a lasting change to what "
        "this room IS. "
        + (
            "Your previous followers/following will be restored onto it. "
            if reattaching else
            "This room's own name/avatar/topic will be adopted as the profile's (best-effort, needs "
            "the bot to have enough power here). "
        )
        + '</p><p>Reply to THIS message with "confirm" to go ahead.</p>'
    )
    warning_content: dict = {
        "msgtype": "m.text", "body": warning,
        "format": "org.matrix.custom.html", "formatted_body": formatted_warning,
    }
    relates_to = _command_relates_to_var.get()
    if relates_to:
        warning_content["m.relates_to"] = relates_to
    try:
        await request.app.state.synapse.send_message_event(room_id, warning_content, as_user_id=_bot_mxid(config))
    except SynapseError:
        logger.warning("Failed to send link-profile warning to %s", room_id, exc_info=True)


async def _execute_link_profile(request: Request, *, sender: str, room_id: str) -> None:
    """The actual linking, only ever reached via a confirmed
    ``maybe_handle_link_profile_confirmation``. See ``link_profile_room``."""
    await link_profile_room(request, sender=sender, room_id=room_id)


async def link_profile_room(
    request: Request, *, sender: str, room_id: str, custom_id: str = "", notice_room: str | None = None,
    fill_blank_name_avatar: bool = True,
) -> tuple[bool, str]:
    """Link ``room_id`` as ``sender``'s Profile Room. Redoes every gating
    check from ``_handle_link_profile`` fresh (see that function's own
    docstring for why), so it's just as safe to call this directly as it
    would be to re-run the command from scratch. The username is resolved
    the way ``;create profile`` resolves it (``_new_profile_username``):
    ``custom_id`` "" for ``sender``'s default one.

    ``notice_room`` is where the notices go (``room_id`` by default; "" for
    the widget's answer). ``fill_blank_name_avatar`` False leaves a room
    without a name or avatar as it is (the widget sets them itself).
    Returns ``(ok, message)``."""
    repository = request.app.state.repository
    config = request.app.state.config
    synapse = request.app.state.synapse
    notice_room = room_id if notice_room is None else notice_room

    async def refuse(message: str, html_message: str | None = None) -> tuple[bool, str]:
        await _notice(request, notice_room, message, html_message=html_message)
        return False, message

    is_third_party_sender = not is_local_user(config, sender)
    username, existing, _first, rejection = await _new_profile_username(request, sender=sender, custom_id=custom_id)
    if rejection is not None:
        return await refuse(rejection)
    if existing is not None and existing.room_id:
        return await refuse(
            f"{sender} is already linked as {domains.handle(existing.username, at=False)} "
            f"(room {existing.room_id}).",
            html_message=(
                f"{html.escape(sender)} is already linked as {domains.handle(existing.username, at=False)} "
                f"(room {room_pill_html(existing.room_id)})."
            ),
        )

    already_used_as = await _room_already_bridged_as(request, room_id)
    if already_used_as is not None:
        return await refuse(
            f"This room is already {already_used_as} -- it can't also become your Profile Room. "
            f'Run "{_COMMAND_PREFIX}create profile" instead for a fresh room of your own, or '
            f'"{_COMMAND_PREFIX}link profile" in a different room you actually control.',
        )

    if not await _sender_controls_room(request, room_id=room_id, sender=sender):
        return await refuse(
            f'"{_COMMAND_PREFIX}link profile" needs you to actually control this room -- high enough '
            "power to set its name/avatar yourself -- not just be a member of it. Give yourself (or "
            f'have an admin give you) a higher power level here, or run "{_COMMAND_PREFIX}create '
            'profile" instead for a fresh room the bot makes you the owner of.',
        )

    # An `existing` record with no room_id is a previously `unlink profile`d
    # identity -- reattach the SAME actor (same username, keys, followers,
    # following) to this room instead of minting a brand new one, which is
    # what actually lets someone move their profile to a different room
    # without their fediverse followers ever noticing anything changed.
    # (`username` was already resolved to this exact value above.)

    try:
        profile = await synapse.get_profile(sender)
    except SynapseError:
        profile = {}
    matrix_display_name = profile.get("displayname")
    matrix_avatar_mxc = profile.get("avatar_url")
    display_name = matrix_display_name or domains.local_part(username)
    icon_url = None
    if matrix_avatar_mxc:
        try:
            icon_url = media_url(domains.base_of(username, config.bridge.public_base_url), matrix_avatar_mxc)
        except ValueError:
            icon_url = None
        else:
            await repository.mark_media_published(matrix_avatar_mxc)

    if existing is not None:
        # Preserve their existing bio as-is -- don't adopt whatever topic
        # this (possibly entirely different) room happens to already have.
        record = dataclasses.replace(existing, room_id=room_id, display_name=display_name, icon_url=icon_url)
    else:
        # A brand new identity has no bio yet -- if this pre-existing room
        # already has a topic, treat it as the starting one rather than
        # discarding it, since the room's topic IS the bio now (see
        # maybe_handle_topic_change).
        initial_summary = ""
        try:
            topic_content = await synapse.get_room_state(room_id, "m.room.topic", as_user_id=_bot_mxid(config))
            initial_summary = topic_content.get("topic") or ""
        except SynapseError:
            pass
        private_key_pem, public_key_pem = generate_keypair()
        record = ActorRecord(
            username=username,
            matrix_user_id=sender,
            room_id=room_id,
            public_key_pem=public_key_pem,
            private_key_pem=private_key_pem,
            display_name=display_name,
            icon_url=icon_url,
            summary=initial_summary,
            is_third_party=is_third_party_sender,
        )
    await repository.register_local_actor(record)
    if existing is None:
        await welcome_new_user(request, matrix_user_id=sender)
    else:
        # Same reasoning as _handle_create_profile's identical branch: this
        # is a reattach-after-`unlink profile`, whose own welcome message
        # below unconditionally claims they've been invited to their
        # notifications room -- make sure that's actually still true.
        await ensure_bot_dm_invite(request, matrix_user_id=sender)
    await add_room_to_space(request, matrix_user_id=sender, child_room_id=room_id, order=PROFILE_ROOM_SPACE_ORDER)
    # Best-effort: this is a pre-existing room the bridge didn't create, so
    # unlike every other room type it's genuinely unknown whether the bridge
    # has enough power here to touch m.room.join_rules at all, see
    # maybe_upgrade_join_rule's own docstring for the "mods never granted
    # it" fallback this silently leaves in place.
    await maybe_upgrade_join_rule(synapse, repository, config, room_id)

    # Best-effort: this requires the bot to have a high enough power level in
    # the user's room, which it won't by default unless granted one. Same
    # "preserve whatever this pre-existing room already has" reasoning as
    # the topic/bio adoption above -- NEVER overwrite an already-set
    # name/avatar with the sender's own Matrix profile, only fill in
    # whichever one is still blank. Without this, linking a room a
    # DIFFERENT bridge already branded (e.g. a Bluesky or Nostr bridge's
    # own name/avatar on a room now being shared as this bridge's identity
    # too) would immediately clobber that branding -- confirmed as a real
    # risk once rooms started being shared across bridges, not just a
    # single-bridge concern.
    room_styling_failed = False
    if fill_blank_name_avatar:
        try:
            existing_name = ""
            try:
                name_content = await synapse.get_room_state(room_id, "m.room.name", as_user_id=_bot_mxid(config))
                existing_name = (name_content.get("name") or "").strip()
            except SynapseError:
                pass
            if not existing_name:
                # Named after the user, so it carries their formatted display
                # name too (MSC4591) when they have one that matches.
                formatted_body = None
                if config.bridge.use_msc4589_formatted_displayname and matrix_display_name == display_name:
                    formatted_body = (profile.get(FORMATTED_DISPLAYNAME_FIELD) or {}).get("formatted_body")
                await synapse.send_state_event(room_id, "m.room.name", "", room_name_content(display_name, formatted_body))

            if matrix_avatar_mxc:
                existing_avatar = ""
                try:
                    avatar_content = await synapse.get_room_state(room_id, "m.room.avatar", as_user_id=_bot_mxid(config))
                    existing_avatar = (avatar_content.get("url") or "").strip()
                except SynapseError:
                    pass
                if not existing_avatar:
                    await synapse.send_state_event(room_id, "m.room.avatar", "", {"url": matrix_avatar_mxc})
        except SynapseError:
            logger.info("Could not set room name/avatar for %s's profile room", sender, exc_info=True)
            room_styling_failed = True

    # Same best-effort caveat as room name/avatar above -- an already-
    # existing room's power levels weren't set up by us at creation time
    # the way _handle_create_profile's own power_level_content_override
    # is, so protecting this is only possible if the bot happens to have
    # high enough power here already.
    await _set_profile_user_id(request, room_id=room_id, matrix_user_id=sender, as_user_id=_bot_mxid(config))
    await _protect_profile_user_id_power_level(request, room_id=room_id)

    verb = "Relinked" if existing is not None else "Linked"
    message = f"{verb}! This room now publishes as {domains.handle(username, at=False)}."
    if existing is not None:
        message += " Your followers/following from before are preserved."
    if room_styling_failed:
        message += (
            " (Couldn't automatically set this room's name/avatar -- give the bot a higher "
            "power level here if you'd like that to happen automatically.)"
        )
    await _notice(request, notice_room, message)
    return True, message


async def maybe_handle_link_profile_confirmation(request: Request, event: dict) -> bool:
    """Returns True if this event was a "confirm" reply to one of our own
    ``link profile`` warnings -- same stateless-marker mechanism as
    ``maybe_handle_delete_confirmation`` (see its own docstring for the
    full reasoning); must run in the same place in the dispatch chain, for
    the same reason."""
    if event.get("type") != "m.room.message":
        return False
    content = event.get("content") or {}
    if not _is_confirm_reply_body(strip_reply_fallback(content.get("body") or "")):
        return False
    target_event_id = _reply_target_event_id(content)
    if not target_event_id:
        return False

    room_id = event.get("room_id", "")
    sender = event.get("sender", "")
    if not room_id or not sender:
        return False

    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    try:
        target_event = await request.app.state.synapse.get_event(room_id, target_event_id, as_user_id=bot_mxid, decrypt=True)
    except SynapseError:
        return False
    if not is_own_bot(target_event.get("sender"), config):
        return False
    if _LINK_PROFILE_WARNING_MARKER not in ((target_event.get("content") or {}).get("body") or ""):
        return False

    token = _command_relates_to_var.set(_preserve_command_thread(content, event.get("event_id")))
    try:
        await _execute_link_profile(request, sender=sender, room_id=room_id)
    finally:
        _command_relates_to_var.reset(token)
    return True


async def _resolve_identity_for_destructive_command(
    request: Request, *, sender: str, room_id: str, selector: str, action_verb: str
) -> ActorRecord | None:
    """Shared disambiguation for ``;delete profile``/``;unlink profile``:
    resolves which of ``sender``'s identities ``selector`` (an optional
    trailing ``<number|id>`` -- "" if none was given) names, or sends the
    appropriate notice and returns ``None`` if it can't be resolved
    unambiguously.

    With exactly one identity, ``selector`` is accepted (and still works)
    but never required -- that one identity is used automatically, exactly
    as this command always worked before multi-identity existed. With more
    than one and no ``selector``, this is deliberately NOT inferred from
    room context (even though the command conceptually happens "in" a
    specific identity's room): the whole point is forcing an explicit,
    deliberate choice so a destructive command never accidentally lands on
    the wrong identity -- so every identity is listed (same numbered
    format as ``;id list``) and nothing is deleted/unlinked yet.
    ``action_verb`` ("delete"/"unlink") only phrases the notices."""
    repository = request.app.state.repository
    identities = await repository.list_local_actors_by_matrix_id(sender)
    if not identities:
        await _notice(request, room_id, f"You don't have a linked profile to {action_verb}.")
        return None

    if selector:
        target = _resolve_identity_selector(identities, selector)
        if target is None:
            await _notice(
                request, room_id,
                f'No identity matching "{selector}" -- run "{_COMMAND_PREFIX}id list" to see yours.',
            )
            return None
        return target

    if len(identities) == 1:
        return identities[0]

    config = request.app.state.config
    active = await repository.get_active_local_actor(sender)
    active_username = active.username if active is not None else None
    lines = [f"You have more than one identity -- say which one to {action_verb}:"]
    lines.extend(_format_identity_lines(identities, active_username=active_username, domain=config.bridge.domain))
    lines.append(f'Re-run as "{_COMMAND_PREFIX}{action_verb} profile <number|id>".')
    await _notice(request, room_id, "\n".join(lines))
    return None


def _extract_warned_username(marker: str, body: str) -> str | None:
    """Pulls the ``username`` back out of a
    ``f"{marker} ({username}@{domain})."``-shaped warning body (see
    ``_handle_delete_profile``/``_handle_unlink_profile``) -- so the
    "confirm" reply, sent well after the identity was chosen, acts on the
    SAME identity that was actually warned about, not whatever ambiguous
    thing a fresh ``sender``-only lookup might resolve to once multiple
    identities exist. ``None`` if the body doesn't match the expected
    shape at all (shouldn't happen for a body that already matched the
    marker check right before this is called)."""
    match = re.search(rf"{re.escape(marker)} \(([^@\s]+)@", body)
    return match.group(1) if match else None


_UNLINK_PROFILE_WARNING_MARKER = "This will detach this room from your fediverse identity"


async def _handle_unlink_profile(request: Request, *, sender: str, room_id: str, selector: str = "") -> None:
    """First half of a two-step, confirmation-gated unlink: sends a
    warning and tells the sender to reply "confirm" -- nothing is unlinked
    yet just from running this command. See
    ``maybe_handle_unlink_profile_confirmation``/``_execute_unlink_profile``
    for the rest, same stateless-marker pattern as ``delete profile``.
    Added live 2026-08-29 -- see issue #6: this used to unlink immediately,
    and while unlinking itself is reversible (nothing is told to the
    fediverse, keys/followers/following all survive -- see
    ``_execute_unlink_profile``'s own docstring), it still detaches a room
    someone may not have meant to, and immediately opens that room back up
    to being linked as something else entirely by ANYONE with enough
    power in it.

    ``selector`` (``";unlink profile <number|id>"``) picks which identity
    when ``sender`` owns more than one -- see
    ``_resolve_identity_for_destructive_command``."""
    record = await _resolve_identity_for_destructive_command(
        request, sender=sender, room_id=room_id, selector=selector, action_verb="unlink"
    )
    if record is None:
        return

    warning = (
        f"⚠️ {_UNLINK_PROFILE_WARNING_MARKER} ({domains.handle(record.username, at=False)}). "
        "The identity itself survives (followers, following, and keys are all preserved, nobody on the "
        "fediverse is told anything), but this room stops publishing for it immediately, and becomes "
        "linkable as a DIFFERENT identity by anyone with enough power here. "
        'Reply to THIS message with "confirm" to go ahead.'
    )
    formatted_warning = (
        f"<p>⚠️ {_UNLINK_PROFILE_WARNING_MARKER} "
        f"(<strong>{html.escape(domains.handle(record.username, at=False))}</strong>). "
        "The identity itself survives (followers, following, and keys are all preserved, nobody on the "
        "fediverse is told anything), but this room stops publishing for it immediately, and becomes "
        "linkable as a DIFFERENT identity by anyone with enough power here.</p>"
        '<p>Reply to THIS message with "confirm" to go ahead.</p>'
    )
    warning_content: dict = {
        "msgtype": "m.text", "body": warning,
        "format": "org.matrix.custom.html", "formatted_body": formatted_warning,
    }
    relates_to = _command_relates_to_var.get()
    if relates_to:
        warning_content["m.relates_to"] = relates_to
    try:
        await request.app.state.synapse.send_message_event(
            room_id, warning_content, as_user_id=_bot_mxid(request.app.state.config)
        )
    except SynapseError:
        logger.warning("Failed to send unlink-profile warning to %s", room_id, exc_info=True)


async def _execute_unlink_profile(request: Request, *, sender: str, room_id: str, username: str) -> None:
    """The actual unlinking, only ever reached via a confirmed
    ``maybe_handle_unlink_profile_confirmation``. Detaches this room from
    the IDENTITY NAMED IN THE ORIGINAL WARNING (``username``, extracted via
    ``_extract_warned_username`` -- not re-derived from ``sender`` alone,
    which is ambiguous once multiple identities exist) WITHOUT telling the
    fediverse side anything at all -- no Delete is sent, and followers/
    following/keys are all left exactly as they are. This is what lets
    someone move their identity to a different room (unlink here, then
    `link profile`/`create profile` in the new one to reattach the same
    actor) with nobody on the other end ever noticing the room changed.
    For a permanent, fediverse-visible removal instead, use `delete profile`.
    """
    repository = request.app.state.repository

    record = await repository.get_local_actor(username)
    if record is None or record.matrix_user_id != sender:
        await _notice(request, room_id, "You don't have a linked profile to unlink.")
        return

    await repository.register_local_actor(dataclasses.replace(record, room_id=""))
    await clear_posters(repository, record.username)

    await _notice(
        request, room_id,
        f"Unlinked -- {domains.handle(record.username, at=False)} still exists on the fediverse exactly as "
        "it was (followers, following, and keys are all preserved); nobody there was told anything "
        f'changed. Run "{_COMMAND_PREFIX}link profile" or "{_COMMAND_PREFIX}create profile" in a room to '
        f'reattach it, or "{_COMMAND_PREFIX}delete profile" instead if you actually want to permanently '
        "remove it from the fediverse.",
    )


async def maybe_handle_unlink_profile_confirmation(request: Request, event: dict) -> bool:
    """Returns True if this event was a "confirm" reply to one of our own
    ``unlink profile`` warnings -- same stateless-marker mechanism as
    ``maybe_handle_delete_confirmation`` (see its own docstring for the
    full reasoning); must run in the same place in the dispatch chain, for
    the same reason."""
    if event.get("type") != "m.room.message":
        return False
    content = event.get("content") or {}
    if not _is_confirm_reply_body(strip_reply_fallback(content.get("body") or "")):
        return False
    target_event_id = _reply_target_event_id(content)
    if not target_event_id:
        return False

    room_id = event.get("room_id", "")
    sender = event.get("sender", "")
    if not room_id or not sender:
        return False

    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    try:
        target_event = await request.app.state.synapse.get_event(room_id, target_event_id, as_user_id=bot_mxid, decrypt=True)
    except SynapseError:
        return False
    if not is_own_bot(target_event.get("sender"), config):
        return False
    warned_body = (target_event.get("content") or {}).get("body") or ""
    if _UNLINK_PROFILE_WARNING_MARKER not in warned_body:
        return False
    username = _extract_warned_username(_UNLINK_PROFILE_WARNING_MARKER, warned_body)
    if username is None:
        return False

    token = _command_relates_to_var.set(_preserve_command_thread(content, event.get("event_id")))
    try:
        await _execute_unlink_profile(request, sender=sender, room_id=room_id, username=username)
    finally:
        _command_relates_to_var.reset(token)
    return True


_DELETE_PROFILE_WARNING_MARKER = "This will permanently delete your fediverse identity"


async def _handle_delete_profile(request: Request, *, sender: str, room_id: str, selector: str = "") -> None:
    """First half of a two-step, confirmation-gated deletion: sends an
    itemized warning of everything this is about to do (irreversible) and
    tells the sender to reply "confirm" to it to actually go through --
    nothing is deleted yet just from running this command. See
    ``maybe_handle_delete_confirmation`` for how that reply is recognized
    (deliberately not tied to any DB state -- see its own docstring), and
    ``_execute_delete_profile`` for what actually runs once confirmed.

    ``selector`` (``";delete profile <number|id>"``) picks which identity
    when ``sender`` owns more than one -- see
    ``_resolve_identity_for_destructive_command``."""
    repository = request.app.state.repository
    config = request.app.state.config

    record = await _resolve_identity_for_destructive_command(
        request, sender=sender, room_id=room_id, selector=selector, action_verb="delete"
    )
    if record is None:
        return

    other_identities_remain = len(await repository.list_local_actors_by_matrix_id(sender)) > 1
    kick_step = (
        "Kick you from every ghost DM/Chat room this identity specifically has open (other "
        "identities you still have keep theirs) -- except this room."
        if other_identities_remain else
        "Kick you from every other fediverse room the bridge put you in (accounts you follow, "
        "any fediverse DMs/Chats) -- except this room."
    )
    steps = [
        "Notify your followers with a signed Delete, so their side actually cleans up "
        "(no more endless retries or a stale follow of an identity that's about to 404).",
        kick_step,
        "Kick you from your Fediverse space.",
        "Unlink this room from your fediverse identity.",
        'Rename this room to end in " (Deleted)".',
        "Permanently delete your fediverse identity -- keys, followers, following, all of it.",
        "Post a notice here once it's done -- this room is otherwise left alone; you can leave "
        "it whenever you like, then or now.",
    ]
    warning = (
        f"⚠️ {_DELETE_PROFILE_WARNING_MARKER} ({domains.handle(record.username, at=False)}). "
        "This cannot be undone. Specifically, I will:\n"
        + "\n".join(f"- {step}" for step in steps)
        + '\n\nReply to THIS message with "confirm" to go ahead.'
    )
    formatted_warning = (
        f"<p>⚠️ {_DELETE_PROFILE_WARNING_MARKER} "
        f"(<strong>{html.escape(domains.handle(record.username, at=False))}</strong>). "
        "This cannot be undone. Specifically, I will:</p><ul>"
        + "".join(f"<li>{html.escape(step)}</li>" for step in steps)
        + '</ul><p>Reply to THIS message with "confirm" to go ahead.</p>'
    )
    warning_content: dict = {
        "msgtype": "m.text",
        "body": warning,
        "format": "org.matrix.custom.html",
        "formatted_body": formatted_warning,
    }
    relates_to = _command_relates_to_var.get()
    if relates_to:
        warning_content["m.relates_to"] = relates_to
    try:
        await request.app.state.synapse.send_message_event(room_id, warning_content, as_user_id=_bot_mxid(config))
    except SynapseError:
        logger.warning("Failed to send delete-profile warning to %s", room_id, exc_info=True)


async def maybe_handle_delete_confirmation(request: Request, event: dict) -> bool:
    """Returns True if this event was a "confirm" reply to one of our own
    ``delete profile`` warnings (handled, whether or not it actually
    matched one) -- checked independent of ``message_addresses_bot``/the
    ``;`` prefix, since the reply is just the bare word "confirm", not a
    tagged command. Must run before ``maybe_federate_reply``/
    ``maybe_distribute_profile_post`` in the dispatch chain (see
    ``bridge.appservice_routes``), or a genuine "confirm" reply sent inside
    a Profile Room would otherwise get mirrored out as an ordinary post.

    Deliberately stateless (no DB row recording "a deletion is pending"):
    the replied-to event is fetched and checked for
    ``_DELETE_PROFILE_WARNING_MARKER`` (only ever present in a message this
    bridge itself sent, from ``_handle_delete_profile``) instead, and the
    identity actually acted on is whichever one was named in that warning's
    own text (``_extract_warned_username`` -- see its own docstring for why
    a fresh ``sender``-only lookup isn't enough once multiple identities can
    exist). ``_execute_delete_profile`` still independently verifies that
    identity actually belongs to whoever sent "confirm" -- so someone else
    replying "confirm" in the same room can never delete an identity that
    isn't theirs."""
    if event.get("type") != "m.room.message":
        return False
    content = event.get("content") or {}
    # A rich reply's body carries a "> quoted text" fallback prefix ahead of
    # what was actually typed (for clients that don't render rich replies)
    # -- has to come off before comparing, or a genuine "confirm" reply
    # would never match.
    if not _is_confirm_reply_body(strip_reply_fallback(content.get("body") or "")):
        return False
    target_event_id = _reply_target_event_id(content)
    if not target_event_id:
        return False

    room_id = event.get("room_id", "")
    sender = event.get("sender", "")
    if not room_id or not sender:
        return False

    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    try:
        target_event = await request.app.state.synapse.get_event(room_id, target_event_id, as_user_id=bot_mxid, decrypt=True)
    except SynapseError:
        return False
    if not is_own_bot(target_event.get("sender"), config):
        return False
    warned_body = (target_event.get("content") or {}).get("body") or ""
    if _DELETE_PROFILE_WARNING_MARKER not in warned_body:
        return False
    username = _extract_warned_username(_DELETE_PROFILE_WARNING_MARKER, warned_body)
    if username is None:
        return False

    # A "confirm" reply is its own separate dispatch entry point (this
    # function), not routed through maybe_handle_command -- so it needs
    # its own _command_relates_to_var scoping, from this reply's own
    # content, for _execute_delete_profile's own notices to land back in
    # whatever thread the "confirm" was itself sent in (independent of
    # whether the original ";delete profile" was also sent in-thread).
    token = _command_relates_to_var.set(_preserve_command_thread(content, event.get("event_id")))
    try:
        await _execute_delete_profile(request, sender=sender, room_id=room_id, username=username)
    finally:
        _command_relates_to_var.reset(token)
    return True


class _RoomListingUnreliable(Exception):
    """Raised by ``_list_bridge_managed_rooms`` when ``bridge.use_synapse_admin_api``
    is on but the one Admin API call it depends on failed -- e.g. a stale
    ``synapse.admin_token``. Distinct from that setting being OFF (a
    deliberate, fully-reliable slower path) and from an individual room's
    ``get_joined_members`` failing (already tolerated as best-effort,
    since skipping ONE room doesn't invalidate the rest of the list) --
    this means the ENTIRE result is untrustworthy, not just incomplete, so
    callers should say so rather than silently act on an empty/partial
    list as if it were a genuine answer."""


async def _list_bridge_managed_rooms(request: Request, sender: str) -> list[str]:
    """Every bridge-managed room (Remote User Room, ghost DM/Chat room)
    ``sender`` -- a real local Matrix user, never a ghost/the bot -- is
    CURRENTLY a member of. Shared by ``_execute_delete_profile``'s room
    sweep and ``_list_unfollowed_ghost_rooms``. Raises
    ``_RoomListingUnreliable`` if ``bridge.use_synapse_admin_api`` is on
    but its one Admin API call fails -- see that exception's own
    docstring for why this can't just return a partial/empty list instead.

    Ghost DM/Chat rooms are found directly and exactly, straight from this
    bridge's own repository (each row already records its one owning
    local user -- ``list_ghost_dm_rooms_for_user``/
    ``list_ghost_chat_rooms_for_user``), then confirmed via a live
    ``get_joined_members`` check (the bot is already a member of every
    one of these -- see ``ensure_ghost_dm_room``/its Chat counterpart)
    before being included. That confirmation step is required, not
    redundant: confirmed live 2026-07-14 that this bridge's own
    bookkeeping can list a DM/Chat room as ``sender``'s CURRENT one for a
    ghost even after they've actually left it in Matrix (nothing clears
    that record on a plain room-leave) -- without this check, a stale row
    would make ``_execute_delete_profile`` attempt (harmlessly, but
    noisily) to kick someone from a room they're not even in anymore.
    Cheap regardless -- bounded by this ONE user's own DM/Chat room count,
    not bridge-wide.

    A Remote User Room has no such single owner (anyone following, or
    who's ever had a post imported from, that same remote actor can be a
    member), so it's resolved differently depending on
    ``bridge.use_synapse_admin_api``:
    - On (default): one ``admin_list_joined_rooms`` call gets EVERY room
      ``sender`` is in, homeserver-wide; kept only the ones that turn out
      to already be a tracked Remote User Room. O(1) Admin API call, and
      already exclusively "join" state by construction -- no separate
      confirmation step needed here the way the DM/Chat case above does.
    - Off (see that setting's own docstring -- only tested against
      Synapse itself, untested on every other homeserver): no admin call
      exists to make, so this instead walks EVERY Remote User Room this
      bridge tracks bridge-wide (``list_all_remote_actor_room_ids``) and
      checks live room membership per room as the bot (already a member
      of each -- see ``ensure_remote_actor_room``). Correct, but
      O(bridge-wide room count) instead of O(this user's rooms) --
      meaningfully slower at real scale, which is exactly why the fast
      path above is still used whenever the Admin API is actually
      available."""
    repository = request.app.state.repository
    config = request.app.state.config
    synapse = request.app.state.synapse
    bot_mxid = _bot_mxid(config)

    dm_chat_room_ids = list(await repository.list_ghost_dm_rooms_for_user(sender))
    dm_chat_room_ids += await repository.list_ghost_chat_rooms_for_user(sender)
    rooms: list[str] = []
    for candidate_room_id in dm_chat_room_ids:
        try:
            members = await synapse.get_joined_members(candidate_room_id, as_user_id=bot_mxid)
        except SynapseError:
            continue
        if sender in members:
            rooms.append(candidate_room_id)

    if config.bridge.use_synapse_admin_api:
        try:
            joined_rooms = await synapse.admin_list_joined_rooms(sender)
        except SynapseError as exc:
            # Deliberately NOT the same "best-effort, just skip it" treatment
            # as an individual room's get_joined_members failing below --
            # this ONE call stands in for sender's ENTIRE Remote User Room
            # membership, so silently treating a failure here as "0 rooms"
            # previously made ;leave unfollowed confidently report "nothing
            # to leave" and _execute_delete_profile silently skip its whole
            # room-kick sweep, both indistinguishable from a real empty
            # result -- confirmed live 2026-08-21 (a stale admin_token, not
            # a logic bug, but the caller had no way to tell the
            # difference). Raised so each caller can decide how to be
            # honest about it instead.
            logger.error("Could not list rooms for %s via Admin API", sender, exc_info=True)
            raise _RoomListingUnreliable(str(exc)) from exc
        for candidate_room_id in joined_rooms:
            if await repository.get_remote_actor_room_by_room_id(candidate_room_id) is not None:
                rooms.append(candidate_room_id)
        return rooms

    for candidate_room_id in await repository.list_all_remote_actor_room_ids():
        try:
            members = await synapse.get_joined_members(candidate_room_id, as_user_id=bot_mxid)
        except SynapseError:
            continue
        if sender in members:
            rooms.append(candidate_room_id)
    return rooms


async def _execute_delete_profile(request: Request, *, sender: str, room_id: str, username: str) -> None:
    """The actual, irreversible deletion -- only ever reached via a
    confirmed ``maybe_handle_delete_confirmation``. See
    ``_handle_delete_profile``'s warning message for the itemized list of
    what this does; kept in that same order here.

    Acts on the specific identity ``username`` (extracted from the
    original warning -- see ``_extract_warned_username``), independently
    re-verified here as actually belonging to ``sender`` -- never a fresh
    ``sender``-only lookup, which is ambiguous once multiple identities can
    exist."""
    repository = request.app.state.repository
    config = request.app.state.config
    synapse = request.app.state.synapse
    bot_mxid = _bot_mxid(config)

    record = await repository.get_local_actor(username)
    if record is None or record.matrix_user_id != sender:
        await _notice(request, room_id, "You don't have a linked profile to delete.")
        return

    # Whether sender has any OTHER identity left besides this one -- their
    # Fediverse space (one per Matrix user, shared across every identity
    # they have) and Remote User Rooms (shared with whoever else follows
    # that same account, possibly including one of their OTHER identities)
    # are NOT identity-specific, so both must be left alone unless this is
    # genuinely their last identity disappearing -- only ghost DM/Chat
    # rooms this SPECIFIC identity opened (see the new local_username
    # binding) are unambiguously safe to tear down regardless.
    other_identities_remain = any(
        identity.username != record.username
        for identity in await repository.list_local_actors_by_matrix_id(sender)
    )

    base = config.bridge.public_base_url
    actor_id = actor_url(base, record.username)
    followers = await repository.list_followers(record.username)
    profile_room_id = record.room_id

    # 1. Tell the fediverse side first, while the actor's key is still
    # valid -- a signed Delete lets remote followers clean up their side
    # instead of endlessly retrying delivery to (or just silently keeping a
    # stale follow of) an identity that's about to 404.
    delete_activity = Activity(
        id=f"{actor_id}/deletes/{uuid.uuid4().hex}",
        type="Delete",
        actor=actor_id,
        object=actor_id,
    )
    http_client = request.app.state.http_client
    for follower_actor_id in followers:
        inbox = await resolve_actor_inbox(request, follower_actor_id)
        if inbox is None:
            continue
        try:
            await deliver_activity(
                http_client,
                inbox_url=inbox,
                activity=delete_activity.to_dict(),
                key_id=main_key_id(base, record.username),
                private_key_pem=record.private_key_pem,
            )
        except DeliveryError:
            logger.warning("Failed to deliver Delete to follower %s", follower_actor_id, exc_info=True)

    # 2. Kick from every OTHER bridge-managed room they're in (Remote User
    # Rooms for accounts they follow, ghost DM/chat rooms) -- never the
    # profile room itself (stays around, renamed below, for the notice at
    # the end to land in) or their Fediverse space (kicked separately,
    # next, since it isn't one of these room *kinds* at all).
    space_room_id = await repository.get_user_space(sender)
    # The identity is already gone from the fediverse's own perspective
    # (step 1, above) by this point -- there's no "abort the deletion"
    # option left if this listing turns out unreliable (see
    # _RoomListingUnreliable's own docstring), only "proceed best-effort
    # and be honest about what might have been missed" in the final
    # notice below.
    room_sweep_incomplete = False
    try:
        other_room_ids = await _list_bridge_managed_rooms(request, sender)
    except _RoomListingUnreliable:
        other_room_ids = []
        room_sweep_incomplete = True
    if other_identities_remain:
        # Narrow the sweep to ghost DM/Chat rooms specifically bound (at
        # creation) to THIS identity -- a Remote User Room isn't
        # identity-specific, so leave those for the identity/ies that
        # remain to keep using.
        scoped_room_ids = []
        for other_room_id in other_room_ids:
            bound_username = await repository.get_ghost_dm_room_local_username(other_room_id)
            if bound_username is None:
                bound_username = await repository.get_ghost_chat_room_local_username(other_room_id)
            if bound_username == record.username:
                scoped_room_ids.append(other_room_id)
        other_room_ids = scoped_room_ids
    for other_room_id in other_room_ids:
        if other_room_id in (profile_room_id, space_room_id):
            continue
        try:
            await synapse.kick_user(other_room_id, sender, as_user_id=bot_mxid, reason="Fediverse profile deleted")
        except SynapseError:
            logger.warning("Could not kick %s from %s while deleting profile", sender, other_room_id, exc_info=True)

    # 3. Kick from their Fediverse space -- only once every identity is
    # gone (see other_identities_remain above; the space is shared across
    # all of a Matrix user's identities, not one per identity).
    if space_room_id and not other_identities_remain:
        try:
            await synapse.kick_user(space_room_id, sender, as_user_id=bot_mxid, reason="Fediverse profile deleted")
        except SynapseError:
            logger.warning("Could not kick %s from their space %s", sender, space_room_id, exc_info=True)

    # 4. Unlink the profile room from the identity before actually erasing
    # the identity itself (next), so nothing else in the bridge treats it
    # as a live profile room even mid-way through this.
    await repository.register_local_actor(dataclasses.replace(record, room_id=""))

    # 5. Rename the room so it's visually obvious at a glance it's defunct
    # -- same convention as _mark_room_replaced for a replaced room.
    if profile_room_id:
        try:
            room_state = await synapse.get_room_state(profile_room_id, "m.room.name", as_user_id=bot_mxid)
            current_name = room_state.get("name")
        except SynapseError:
            current_name = None
        if current_name and not current_name.endswith(" (Deleted)"):
            try:
                await synapse.send_state_event(
                    profile_room_id, "m.room.name", "", {"name": f"{current_name} (Deleted)"}, as_user_id=bot_mxid,
                )
            except SynapseError:
                logger.info("Could not rename deleted profile room %s", profile_room_id, exc_info=True)

    # 6. Actually erase the identity: keys, followers, following, all of it.
    await repository.unregister_local_actor(record.username)

    # 7. Let them know. A roomless identity (a third-party Follow-Only
    # actor, or -- in principle -- our own service actor, though that one
    # is never reachable via this command) has no profile_room_id to post
    # the notice into -- fall back to wherever "confirm" was actually sent
    # (this function's own room_id parameter), which is guaranteed to be
    # a room both the bot and sender are already in. Otherwise, same as
    # before: post in the profile room itself, still theirs to leave
    # whenever they like, just no longer tied to anything on the fediverse.
    sweep_caveat = (
        " (A bridge-side error meant I couldn't reliably remove you from every other room you might have "
        "been in for this identity -- let the operator know if you're still in some you'd expect to have "
        "left.)" if room_sweep_incomplete else ""
    )
    if profile_room_id:
        deletion_notice_content: dict = {
            "msgtype": "m.text",
            "body": f"Your fediverse identity ({domains.handle(record.username, at=False)}) has been "
            "deleted, and this room is no longer associated with ActivityPub. You can safely leave "
            f"it whenever you like.{sweep_caveat}",
        }
        notice_room_id = profile_room_id
    else:
        deletion_notice_content = {
            "msgtype": "m.text",
            "body": f"Your fediverse identity ({domains.handle(record.username, at=False)}) has been "
            f"deleted.{sweep_caveat}",
        }
        notice_room_id = room_id
    relates_to = _command_relates_to_var.get()
    if relates_to:
        deletion_notice_content["m.relates_to"] = relates_to
    if notice_room_id:
        try:
            await synapse.send_message_event(notice_room_id, deletion_notice_content, as_user_id=bot_mxid)
        except SynapseError:
            logger.info("Could not send deletion notice to %s", notice_room_id, exc_info=True)


# -- ";delete channel"/";delete community"/";delete group" -------------------
#
# A shared implementation for all three: unlike a personal Profile (one
# ActorRecord, "yours" if its matrix_user_id is you), these are each a
# PeerTubeChannelRecord/LemmyCommunityRecord/GroupRecord sharing the exact
# same (username, owner_username, room_id, private_key_pem, ...) shape and
# the exact same destructive choreography (signed Delete to followers,
# room rename, repository unregister) -- genuinely the same ~80 lines of
# logic three times over, not "three similar lines," so it's written once
# and parameterized by `kind` rather than copy-pasted. Permission is
# owner-OR-admin (unlike ";delete profile", which is always "your own
# identity only"): these are often managed day-to-day by someone other
# than whoever happened to run ";create <kind>" originally, and a bridge
# admin needs an escape hatch regardless of who that was.

_HOSTED_ENTITY_METHODS = {
    "channel": {
        "get": "get_peertube_channel", "get_by_room": "get_peertube_channel_by_room_id",
        "list_by_owner": "list_peertube_channels_by_owner", "unregister": "unregister_peertube_channel",
    },
    "community": {
        "get": "get_lemmy_community", "get_by_room": "get_lemmy_community_by_room_id",
        "list_by_owner": "list_lemmy_communities_by_owner", "unregister": "unregister_lemmy_community",
    },
    "group": {
        "get": "get_group", "get_by_room": "get_group_by_room_id",
        "list_by_owner": "list_groups_by_owner", "unregister": "unregister_group",
    },
}

_DELETE_CHANNEL_WARNING_MARKER = "This will permanently delete this PeerTube channel"
_DELETE_COMMUNITY_WARNING_MARKER = "This will permanently delete this Lemmy community"
_DELETE_GROUP_WARNING_MARKER = "This will permanently delete this Group"
_DELETE_HOSTED_ENTITY_WARNING_MARKERS = {
    "channel": _DELETE_CHANNEL_WARNING_MARKER,
    "community": _DELETE_COMMUNITY_WARNING_MARKER,
    "group": _DELETE_GROUP_WARNING_MARKER,
}


async def _is_owner_or_admin_of_hosted_entity(request: Request, *, entity, sender: str) -> bool:
    """Whether ``sender`` may delete ``entity`` (a PeerTubeChannelRecord/
    LemmyCommunityRecord/GroupRecord) -- its owner, or a bridge admin."""
    if await _is_matrix_admin(request, sender):
        return True
    repository = request.app.state.repository
    owner = await repository.get_local_actor(entity.owner_username)
    return owner is not None and owner.matrix_user_id == sender


async def _resolve_hosted_entity_for_destructive_command(
    request: Request, *, sender: str, room_id: str, argument: str, kind: str,
):
    """Shared resolver for ";delete channel"/";delete community"/";delete
    group": an explicit trailing ``<id>`` names the entity directly
    (checked for ownership/admin regardless of which room the command was
    run in); omitted, it resolves to the one living in the room the
    command was run in -- same "explicit argument, or infer from the
    room you're actually in" convention ";refresh"/";link <kind>" already
    use elsewhere. Sends its own notice and returns ``None`` on any
    failure to resolve or authorize."""
    repository = request.app.state.repository
    methods = _HOSTED_ENTITY_METHODS[kind]
    get_by_username = getattr(repository, methods["get"])
    get_by_room_id = getattr(repository, methods["get_by_room"])
    list_by_owner = getattr(repository, methods["list_by_owner"])

    argument = argument.strip()
    if argument:
        entity = await get_by_username(sanitize_localpart_component(argument))
        if entity is None:
            await _notice(request, room_id, f'No {kind} "{argument}" found.')
            return None
        if not await _is_owner_or_admin_of_hosted_entity(request, entity=entity, sender=sender):
            await _notice(request, room_id, f"You don't own that {kind}, and you're not a bridge admin.")
            return None
        return entity

    entity = await get_by_room_id(room_id)
    if entity is not None:
        if await _is_owner_or_admin_of_hosted_entity(request, entity=entity, sender=sender):
            return entity
        await _notice(request, room_id, f"You don't own this {kind}, and you're not a bridge admin.")
        return None

    # Not run inside one of this kind's own rooms -- if sender owns any,
    # list them so they can name one explicitly instead of guessing.
    identities = await repository.list_local_actors_by_matrix_id(sender)
    owned = [e for identity in identities for e in await list_by_owner(identity.username)]
    if not owned:
        await _notice(
            request, room_id,
            f'Run "{_COMMAND_PREFIX}delete {kind} <id>" inside the {kind}\'s own room, or name it directly '
            f"-- you don't own any {kind}s to delete.",
        )
        return None
    if len(owned) == 1:
        return owned[0]
    listing = "\n".join(f"- {e.username}" for e in owned)
    await _notice(
        request, room_id, f'Which {kind}? Run "{_COMMAND_PREFIX}delete {kind} <id>" with one of:\n{listing}',
    )
    return None


async def _handle_delete_hosted_entity(request: Request, *, sender: str, room_id: str, argument: str, kind: str) -> None:
    """First half of a two-step, confirmation-gated ";delete <kind>" --
    sends an itemized warning (irreversible) and tells the sender to
    reply "confirm" -- nothing is deleted yet. See
    ``_resolve_hosted_entity_for_destructive_command`` for how the target
    is picked, and ``_execute_delete_hosted_entity`` for what actually
    runs once confirmed."""
    entity = await _resolve_hosted_entity_for_destructive_command(
        request, sender=sender, room_id=room_id, argument=argument, kind=kind,
    )
    if entity is None:
        return
    config = request.app.state.config
    marker = _DELETE_HOSTED_ENTITY_WARNING_MARKERS[kind]
    steps = [
        f"Notify this {kind}'s followers with a signed Delete, so their side actually cleans up.",
        'Rename this room to end in " (Deleted)".',
        f"Permanently delete this {kind}'s fediverse identity -- keys, followers, all of it.",
        "Post a notice here once it's done. This room itself is left alone -- it can keep being used "
        "as an ordinary Matrix room, or its members can leave whenever they like.",
    ]
    warning = (
        f"⚠️ {marker} ({domains.handle(entity.username, at=False)}). This cannot be undone. Specifically, "
        "I will:\n" + "\n".join(f"- {step}" for step in steps)
        + '\n\nReply to THIS message with "confirm" to go ahead.'
    )
    formatted_warning = (
        f"<p>⚠️ {marker} (<strong>{html.escape(domains.handle(entity.username, at=False))}</strong>). "
        "This cannot be undone. Specifically, I will:</p><ul>"
        + "".join(f"<li>{html.escape(step)}</li>" for step in steps)
        + '</ul><p>Reply to THIS message with "confirm" to go ahead.</p>'
    )
    warning_content: dict = {
        "msgtype": "m.text", "body": warning,
        "format": "org.matrix.custom.html", "formatted_body": formatted_warning,
    }
    relates_to = _command_relates_to_var.get()
    if relates_to:
        warning_content["m.relates_to"] = relates_to
    try:
        await request.app.state.synapse.send_message_event(room_id, warning_content, as_user_id=_bot_mxid(config))
    except SynapseError:
        logger.warning("Failed to send delete-%s warning to %s", kind, room_id, exc_info=True)


async def _handle_delete_channel(request: Request, *, sender: str, room_id: str, argument: str = "") -> None:
    await _handle_delete_hosted_entity(request, sender=sender, room_id=room_id, argument=argument, kind="channel")


async def _handle_delete_community(request: Request, *, sender: str, room_id: str, argument: str = "") -> None:
    await _handle_delete_hosted_entity(request, sender=sender, room_id=room_id, argument=argument, kind="community")


async def _handle_delete_group(request: Request, *, sender: str, room_id: str, argument: str = "") -> None:
    await _handle_delete_hosted_entity(request, sender=sender, room_id=room_id, argument=argument, kind="group")


async def _execute_delete_hosted_entity(request: Request, *, sender: str, room_id: str, username: str, kind: str) -> None:
    """The actual, irreversible deletion -- only ever reached via a
    confirmed ``_maybe_handle_delete_hosted_entity_confirmation`` (or,
    from the widget, called directly -- its own modal IS the
    confirmation step there, same shortcut ``widget_delete_profile``
    already takes). Re-verifies ownership/admin status fresh here,
    independent of whatever was checked before the warning was sent --
    state can change in between."""
    repository = request.app.state.repository
    config = request.app.state.config
    synapse = request.app.state.synapse
    bot_mxid = _bot_mxid(config)
    methods = _HOSTED_ENTITY_METHODS[kind]
    get_by_username = getattr(repository, methods["get"])
    unregister = getattr(repository, methods["unregister"])

    entity = await get_by_username(username)
    if entity is None:
        await _notice(request, room_id, f"That {kind} no longer exists.")
        return
    if not await _is_owner_or_admin_of_hosted_entity(request, entity=entity, sender=sender):
        await _notice(request, room_id, f"You don't own that {kind}, and you're not a bridge admin.")
        return

    base = config.bridge.public_base_url
    actor_id = actor_url(base, entity.username)
    followers = await repository.list_followers(entity.username)
    entity_room_id = entity.room_id

    # 1. Tell the fediverse side first, while the key is still valid.
    delete_activity = Activity(
        id=f"{actor_id}/deletes/{uuid.uuid4().hex}", type="Delete", actor=actor_id, object=actor_id,
    )
    http_client = request.app.state.http_client
    for follower_actor_id in followers:
        inbox = await resolve_actor_inbox(request, follower_actor_id)
        if inbox is None:
            continue
        try:
            await deliver_activity(
                http_client, inbox_url=inbox, activity=delete_activity.to_dict(),
                key_id=main_key_id(base, entity.username), private_key_pem=entity.private_key_pem,
            )
        except DeliveryError:
            logger.warning("Failed to deliver Delete to follower %s", follower_actor_id, exc_info=True)

    # 2. Rename the room so it's visually obvious at a glance it's defunct
    # -- same convention as _execute_delete_profile's identical step.
    if entity_room_id:
        try:
            room_state = await synapse.get_room_state(entity_room_id, "m.room.name", as_user_id=bot_mxid)
            current_name = room_state.get("name")
        except SynapseError:
            current_name = None
        if current_name and not current_name.endswith(" (Deleted)"):
            try:
                await synapse.send_state_event(
                    entity_room_id, "m.room.name", "", {"name": f"{current_name} (Deleted)"}, as_user_id=bot_mxid,
                )
            except SynapseError:
                logger.info("Could not rename deleted %s room %s", kind, entity_room_id, exc_info=True)

    # 3. Actually erase it: keys, followers, all of it.
    await unregister(entity.username)

    # 4. Let them know -- same room-survives-untouched framing as
    # _execute_delete_profile's own final notice.
    notice_content: dict = {
        "msgtype": "m.text",
        "body": f"The {kind} {domains.handle(entity.username, at=False)} has been deleted. This room is no "
        "longer associated with ActivityPub -- it can keep being used as an ordinary Matrix room, or be "
        "left whenever you like.",
    }
    relates_to = _command_relates_to_var.get()
    if relates_to:
        notice_content["m.relates_to"] = relates_to
    notice_room_id = entity_room_id or room_id
    if notice_room_id:
        try:
            await synapse.send_message_event(notice_room_id, notice_content, as_user_id=bot_mxid)
        except SynapseError:
            logger.info("Could not send delete-%s notice to %s", kind, notice_room_id, exc_info=True)


async def _maybe_handle_delete_hosted_entity_confirmation(request: Request, event: dict, *, kind: str) -> bool:
    """Shared "confirm" recognizer for all three -- same stateless-marker
    pattern as ``maybe_handle_delete_confirmation`` (profiles)."""
    marker = _DELETE_HOSTED_ENTITY_WARNING_MARKERS[kind]
    if event.get("type") != "m.room.message":
        return False
    content = event.get("content") or {}
    if not _is_confirm_reply_body(strip_reply_fallback(content.get("body") or "")):
        return False
    target_event_id = _reply_target_event_id(content)
    if not target_event_id:
        return False

    room_id = event.get("room_id", "")
    sender = event.get("sender", "")
    if not room_id or not sender:
        return False

    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    try:
        target_event = await request.app.state.synapse.get_event(room_id, target_event_id, as_user_id=bot_mxid, decrypt=True)
    except SynapseError:
        return False
    if not is_own_bot(target_event.get("sender"), config):
        return False
    warned_body = (target_event.get("content") or {}).get("body") or ""
    if marker not in warned_body:
        return False
    username = _extract_warned_username(marker, warned_body)
    if username is None:
        return False

    token = _command_relates_to_var.set(_preserve_command_thread(content, event.get("event_id")))
    try:
        await _execute_delete_hosted_entity(request, sender=sender, room_id=room_id, username=username, kind=kind)
    finally:
        _command_relates_to_var.reset(token)
    return True


async def maybe_handle_delete_channel_confirmation(request: Request, event: dict) -> bool:
    return await _maybe_handle_delete_hosted_entity_confirmation(request, event, kind="channel")


async def maybe_handle_delete_community_confirmation(request: Request, event: dict) -> bool:
    return await _maybe_handle_delete_hosted_entity_confirmation(request, event, kind="community")


async def maybe_handle_delete_group_confirmation(request: Request, event: dict) -> bool:
    return await _maybe_handle_delete_hosted_entity_confirmation(request, event, kind="group")


async def _list_unfollowed_ghost_rooms(
    request: Request, *, sender: str, usernames: list[str]
) -> list[tuple[str, str, str]]:
    """Every Remote User Room ``sender`` currently belongs to that NONE of
    ``usernames`` (every identity ``sender`` owns -- see
    ``ActorRepository.list_local_actors_by_matrix_id``) follow --
    ``(room_id, actor_id, handle)`` tuples. A room followed by even ONE of
    sender's identities is deliberately kept: the Matrix user still has a
    real reason to be there, even if it isn't via their Active one.
    Membership (``_list_bridge_managed_rooms``, shared with
    ``_execute_delete_profile``) and following (``ActorRepository.is_following``)
    are two genuinely independent things in this bridge: a room invite can
    outlive an unfollow (there's no code path that kicks someone out just
    because they unfollowed), and various on-demand imports (a mention, a
    reply's ancestor chain, someone else's repost) can land a user in a
    Remote User Room's membership without them ever having run ``;follow``
    there at all. Best-effort against an INDIVIDUAL room failing to
    enumerate; propagates ``_RoomListingUnreliable`` unchanged if the
    listing itself is entirely untrustworthy (see that exception's own
    docstring) rather than silently returning an empty/partial list --
    ``_handle_leave_unfollowed`` is what turns that into an honest
    message instead of a false "nothing to leave"."""
    repository = request.app.state.repository
    unfollowed: list[tuple[str, str, str]] = []
    for candidate_room_id in await _list_bridge_managed_rooms(request, sender):
        remote_room = await repository.get_remote_actor_room_by_room_id(candidate_room_id)
        if remote_room is None:
            continue  # not a Remote User Room at all (a DM/Chat room)
        followed_by_any_identity = False
        for username in usernames:
            if await repository.is_following(username, remote_room.actor_id):
                followed_by_any_identity = True
                break
        if followed_by_any_identity:
            continue
        handle = remote_room.display_name or remote_room.actor_id
        unfollowed.append((candidate_room_id, remote_room.actor_id, handle))
    return unfollowed


_LEAVE_UNFOLLOWED_WARNING_MARKER = "This will remove you from every Remote User Room you don't follow"
_LEAVE_UNFOLLOWED_LIST_LIMIT = 25


async def _handle_leave_unfollowed(request: Request, *, sender: str, room_id: str) -> None:
    """First half of a two-step, confirmation-gated cleanup: shows how many
    Remote User Rooms ``sender`` would be removed from (see
    ``_list_unfollowed_ghost_rooms``) and, only if there's at least one,
    asks them to reply "confirm" to actually go through -- nothing is left
    yet just from running this command. See
    ``maybe_handle_leave_unfollowed_confirmation`` for how that reply is
    recognized, and ``_execute_leave_unfollowed`` for what actually runs
    once confirmed."""
    repository = request.app.state.repository
    relates_to = _command_relates_to_var.get()

    identities = await repository.list_local_actors_by_matrix_id(sender)
    if not identities:
        await _notice(
            request, room_id, f'Link a profile first: run "{_COMMAND_PREFIX}link profile".', relates_to=relates_to,
        )
        return

    try:
        unfollowed = await _list_unfollowed_ghost_rooms(
            request, sender=sender, usernames=[identity.username for identity in identities]
        )
    except _RoomListingUnreliable:
        await _notice(
            request, room_id,
            "Couldn't reliably check your rooms just now (a bridge-side error, not anything about your account) "
            "-- try again in a bit, or let the operator know if it keeps happening.",
            relates_to=relates_to,
        )
        return
    if not unfollowed:
        await _notice(
            request, room_id,
            "You're not in any Remote User Rooms for accounts you don't follow -- nothing to leave.",
            relates_to=relates_to,
        )
        return

    shown = unfollowed[:_LEAVE_UNFOLLOWED_LIST_LIMIT]
    handle_list = "\n".join(f"- {handle}" for _room_id, _actor_id, handle in shown)
    remaining = len(unfollowed) - len(shown)
    if remaining > 0:
        handle_list += f"\n...and {remaining} more"

    warning = (
        f"⚠️ {_LEAVE_UNFOLLOWED_WARNING_MARKER} -- {len(unfollowed)} room"
        f"{'s' if len(unfollowed) != 1 else ''}:\n{handle_list}"
        '\n\nReply to THIS message with "confirm" to go ahead.'
    )
    formatted_list = "".join(f"<li>{html.escape(handle)}</li>" for _room_id, _actor_id, handle in shown)
    formatted_warning = (
        f"<p>⚠️ {html.escape(_LEAVE_UNFOLLOWED_WARNING_MARKER)} -- "
        f"<strong>{len(unfollowed)}</strong> room{'s' if len(unfollowed) != 1 else ''}:</p><ul>{formatted_list}</ul>"
        + (f"<p>...and {remaining} more</p>" if remaining > 0 else "")
        + '<p>Reply to THIS message with "confirm" to go ahead.</p>'
    )
    warning_content: dict = {
        "msgtype": "m.text",
        "body": warning,
        "format": "org.matrix.custom.html",
        "formatted_body": formatted_warning,
    }
    if relates_to:
        warning_content["m.relates_to"] = relates_to
    config = request.app.state.config
    try:
        await request.app.state.synapse.send_message_event(room_id, warning_content, as_user_id=_bot_mxid(config))
    except SynapseError:
        logger.warning("Failed to send leave-unfollowed warning to %s", room_id, exc_info=True)


async def maybe_handle_leave_unfollowed_confirmation(request: Request, event: dict) -> bool:
    """Returns True if this event was a "confirm" reply to one of our own
    ``;leave unfollowed`` warnings (handled, whether or not it actually
    matched one) -- same pattern as ``maybe_handle_delete_confirmation``
    (checked independent of ``message_addresses_bot``/the ``;`` prefix,
    since the reply is just the bare word "confirm"; deliberately stateless
    -- the replied-to event is checked for ``_LEAVE_UNFOLLOWED_WARNING_MARKER``
    instead of any DB-tracked "pending confirmation" row). Must run before
    ``maybe_federate_reply``/``maybe_distribute_profile_post`` in the
    dispatch chain, same reasoning as that function."""
    if event.get("type") != "m.room.message":
        return False
    content = event.get("content") or {}
    if not _is_confirm_reply_body(strip_reply_fallback(content.get("body") or "")):
        return False
    target_event_id = _reply_target_event_id(content)
    if not target_event_id:
        return False

    room_id = event.get("room_id", "")
    sender = event.get("sender", "")
    if not room_id or not sender:
        return False

    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    try:
        target_event = await request.app.state.synapse.get_event(room_id, target_event_id, as_user_id=bot_mxid, decrypt=True)
    except SynapseError:
        return False
    if not is_own_bot(target_event.get("sender"), config):
        return False
    if _LEAVE_UNFOLLOWED_WARNING_MARKER not in ((target_event.get("content") or {}).get("body") or ""):
        return False

    token = _command_relates_to_var.set(_preserve_command_thread(content, event.get("event_id")))
    try:
        await _execute_leave_unfollowed(request, sender=sender, room_id=room_id)
    finally:
        _command_relates_to_var.reset(token)
    return True


async def _execute_leave_unfollowed(request: Request, *, sender: str, room_id: str) -> None:
    """The actual room-kicking, only ever reached via a confirmed
    ``maybe_handle_leave_unfollowed_confirmation``. Recomputes the
    unfollowed-room list fresh rather than trusting whatever
    ``_handle_leave_unfollowed`` found earlier -- room membership/follow
    state could have changed in between (e.g. they re-followed one before
    confirming), same reasoning as ``_execute_delete_profile`` recomputing
    from scratch rather than trusting anything from its own warning step.

    Kicks (never just a Matrix-side leave) as the bot -- the bridge has no
    puppeting rights over a real local user's own account to make them
    literally "leave" it themselves (see
    ``bridge.note_mirroring.resolve_and_invite_ghost``'s docstring for why
    that's true everywhere else in this bridge too); the bot has power in
    every Remote User Room it created (or that has invited it), so kicking
    from there is always possible without needing the room owner/creator
    to intervene."""
    repository = request.app.state.repository
    synapse = request.app.state.synapse
    config = request.app.state.config
    bot_mxid = _bot_mxid(config)

    identities = await repository.list_local_actors_by_matrix_id(sender)
    if not identities:
        await _notice(request, room_id, f'Link a profile first: run "{_COMMAND_PREFIX}link profile".')
        return

    unfollowed = await _list_unfollowed_ghost_rooms(
        request, sender=sender, usernames=[identity.username for identity in identities]
    )
    if not unfollowed:
        await _notice(
            request, room_id, "Nothing to leave anymore -- looks like this already changed since you asked.",
        )
        return

    left = 0
    for other_room_id, _actor_id, _handle in unfollowed:
        try:
            await synapse.kick_user(other_room_id, sender, as_user_id=bot_mxid, reason="Not followed")
        except SynapseError:
            logger.warning("Could not remove %s from %s for ;leave unfollowed", sender, other_room_id, exc_info=True)
            continue
        left += 1

    await _notice(
        request, room_id,
        f"Done -- left {left} of {len(unfollowed)} room{'s' if len(unfollowed) != 1 else ''}"
        + ("." if left == len(unfollowed) else f" ({len(unfollowed) - left} failed, see the logs)."),
    )


class _ReplaceRoomTargetError(Exception):
    """Raised by ``_classify_replace_room_target`` for any reason ``room_id``
    isn't a valid ``;replace room`` target for ``sender`` right now --
    carries the exact refusal notice to show."""

    def __init__(self, notice: str) -> None:
        super().__init__(notice)
        self.notice = notice


async def _classify_replace_room_target(request: Request, *, room_id: str, sender: str) -> str:
    """Read-only: what kind of room ``room_id`` currently is, after
    checking ``sender`` is actually allowed to replace it -- or raises
    ``_ReplaceRoomTargetError`` with the exact refusal notice otherwise.
    Used only for ``_handle_replace_room``'s own warning label; the actual
    replace (``_execute_replace_room``) redoes this whole classification
    independently rather than trusting anything found here, same
    "recompute fresh at confirm time" reasoning as ``_execute_delete_profile``.
    """
    repository = request.app.state.repository

    # Defense in depth against the exact corruption class issue #6 reported:
    # a room double-registered as BOTH a Profile Room AND a Channel room
    # (from the now-fixed ;link profile hijack bug) got ;replace room'd as
    # if it were only ever the Profile Room, tombstoning it while leaving
    # the Channel room mapping silently pointing at the now-dead room.
    # Neither a Channel room nor a guild Space is ever a valid target for
    # THIS command on its own (there's no _replace_channel_room/
    # _replace_guild_space -- Shoot itself is authoritative for a
    # Channel/guild's own identity, not this bridge), so a room resolving
    # as either means something's already wrong -- refuse outright here
    # rather than silently falling through to whichever OTHER type it also
    # happens to match and compounding the corruption further.
    if await repository.get_channel_room_by_room_id(room_id) is not None:
        raise _ReplaceRoomTargetError(
            "This room is registered as a Shoot guild's Channel room -- it can't be replaced this way. "
            "If it's showing up as something else too, that's a bug -- contact a Matrix server admin "
            "instead of running this command."
        )
    if await repository.get_guild_by_space_room_id(room_id) is not None:
        raise _ReplaceRoomTargetError(
            "This room is a Shoot guild's own Space -- it can't be replaced this way. If it's showing "
            "up as something else too, that's a bug -- contact a Matrix server admin instead of "
            "running this command."
        )

    actor_record = await repository.get_local_actor_by_room_id(room_id)
    if actor_record is not None:
        if actor_record.matrix_user_id != sender and not await _is_matrix_admin(request, sender):
            raise _ReplaceRoomTargetError(
                "Only this profile's owner (or a Matrix server admin) can replace this room."
            )
        return "your linked Profile Room"

    remote_room = await repository.get_remote_actor_room_by_room_id(room_id)
    if remote_room is not None:
        if not await _is_matrix_admin(request, sender):
            raise _ReplaceRoomTargetError(
                "Replacing a room representing someone else's fediverse account requires being a "
                "Matrix server admin."
            )
        return "a Remote User Room"

    dm_actor_id = await repository.get_ghost_dm_room_actor_id(room_id)
    if dm_actor_id is not None:
        owner = await repository.get_ghost_dm_room_matrix_user_id(room_id)
        if owner != sender and not await _is_matrix_admin(request, sender):
            raise _ReplaceRoomTargetError("Only this DM's owner (or a Matrix server admin) can replace this room.")
        return "this DM room"

    chat_actor_id = await repository.get_ghost_chat_room_actor_id(room_id)
    if chat_actor_id is not None:
        owner = await repository.get_ghost_chat_room_matrix_user_id(room_id)
        if owner != sender and not await _is_matrix_admin(request, sender):
            raise _ReplaceRoomTargetError("Only this chat's owner (or a Matrix server admin) can replace this room.")
        return "this Chat room"

    notification_owners = await repository.get_bot_dm_room_owners(room_id)
    if notification_owners:
        if len(notification_owners) > 1:
            # A replacement would be one person's: the others would be left behind.
            raise _ReplaceRoomTargetError("This Notifications room is shared by several people, so it can't be replaced.")
        if notification_owners[0] != sender and not await _is_matrix_admin(request, sender):
            raise _ReplaceRoomTargetError(
                "Only this room's owner (or a Matrix server admin) can replace this Notifications room."
            )
        return "your Notifications room"

    raise _ReplaceRoomTargetError("This isn't a room the bridge manages -- nothing to replace.")


_REPLACE_ROOM_WARNING_MARKER = "This will create a new room and tombstone this one"


async def _handle_replace_room(request: Request, *, sender: str, room_id: str) -> None:
    """First half of a two-step, confirmation-gated replace: classifies
    the room and checks permission via ``_classify_replace_room_target``
    (so an obviously invalid request never even gets a scary warning),
    then sends a warning and tells the sender to reply "confirm" -- nothing
    is replaced yet just from running this command. See
    ``maybe_handle_replace_room_confirmation``/``_execute_replace_room``
    for the rest. Added live 2026-08-29 -- see issue #6: this used to
    replace immediately with no warning, and a room already corrupted by
    the (now-fixed) ;link profile hijack bug got replaced as if it were
    only ever a Profile Room, compounding the damage -- a warning that
    spells out exactly what's about to happen is the only real defense
    against acting on a room you don't fully understand the state of."""
    try:
        kind_label = await _classify_replace_room_target(request, room_id=room_id, sender=sender)
    except _ReplaceRoomTargetError as exc:
        await _notice(request, room_id, exc.notice)
        return

    warning = (
        f"⚠️ {_REPLACE_ROOM_WARNING_MARKER} -- {kind_label}. The new room picks up anything the bridge "
        "has added since this one was created; a predecessor link is set and this room is tombstoned "
        "(renamed, no longer linked). Not everyone who was in this room is necessarily brought along to "
        "the new one -- anyone left behind stays in the old, now-retired room. "
        'Reply to THIS message with "confirm" to go ahead.'
    )
    formatted_warning = (
        f"<p>⚠️ {_REPLACE_ROOM_WARNING_MARKER} -- {html.escape(kind_label)}. The new room picks up anything "
        "the bridge has added since this one was created; a predecessor link is set and this room is "
        "tombstoned (renamed, no longer linked). Not everyone who was in this room is necessarily brought "
        "along to the new one -- anyone left behind stays in the old, now-retired room.</p>"
        '<p>Reply to THIS message with "confirm" to go ahead.</p>'
    )
    warning_content: dict = {
        "msgtype": "m.text", "body": warning,
        "format": "org.matrix.custom.html", "formatted_body": formatted_warning,
    }
    relates_to = _command_relates_to_var.get()
    if relates_to:
        warning_content["m.relates_to"] = relates_to
    config = request.app.state.config
    try:
        await request.app.state.synapse.send_message_event(room_id, warning_content, as_user_id=_bot_mxid(config))
    except SynapseError:
        logger.warning("Failed to send replace-room warning to %s", room_id, exc_info=True)


async def _execute_replace_room(request: Request, *, sender: str, room_id: str) -> None:
    """The actual replace, only ever reached via a confirmed
    ``maybe_handle_replace_room_confirmation``. Replaces whichever bridged
    room this command was run in with a freshly-created one representing
    the exact same identity, bringing it up to date with anything the
    bridge has added since it was originally created (MSC4501 room type,
    m.bridge info, the bot always being invited, ...). Purely local --
    nothing goes out over ActivityPub, since the identity itself isn't
    changing, just which Matrix room represents it. Only the command
    runner (and, for a Remote User Room, nobody else) is invited into the
    replacement; anyone else who was in the old room isn't automatically
    brought along.

    Redoes the full classification+permission check from
    ``_classify_replace_room_target`` fresh rather than trusting anything
    found by ``_handle_replace_room``'s own earlier call to it -- state can
    change in the meantime, same reasoning ``_execute_delete_profile``
    gives for its own identical re-check."""
    repository = request.app.state.repository

    try:
        await _classify_replace_room_target(request, room_id=room_id, sender=sender)
    except _ReplaceRoomTargetError as exc:
        await _notice(request, room_id, exc.notice)
        return

    actor_record = await repository.get_local_actor_by_room_id(room_id)
    if actor_record is not None:
        await _replace_profile_room(request, sender=sender, old_room_id=room_id, actor_record=actor_record)
        return

    remote_room = await repository.get_remote_actor_room_by_room_id(room_id)
    if remote_room is not None:
        await _replace_remote_actor_room(request, sender=sender, old_room_id=room_id, remote_room=remote_room)
        return

    dm_actor_id = await repository.get_ghost_dm_room_actor_id(room_id)
    if dm_actor_id is not None:
        owner = await repository.get_ghost_dm_room_matrix_user_id(room_id)
        await _replace_dm_room(request, old_room_id=room_id, actor_id=dm_actor_id, matrix_user_id=owner)
        return

    chat_actor_id = await repository.get_ghost_chat_room_actor_id(room_id)
    if chat_actor_id is not None:
        owner = await repository.get_ghost_chat_room_matrix_user_id(room_id)
        await _replace_chat_room(request, old_room_id=room_id, actor_id=chat_actor_id, matrix_user_id=owner)
        return

    notification_owner = await repository.get_bot_dm_room_owner(room_id)
    if notification_owner is not None:
        await _replace_notification_room(request, old_room_id=room_id, matrix_user_id=notification_owner)
        return

    # _classify_replace_room_target already succeeded above, so one of the
    # branches above always matches -- unreachable in practice.


async def maybe_handle_replace_room_confirmation(request: Request, event: dict) -> bool:
    """Returns True if this event was a "confirm" reply to one of our own
    ``replace room`` warnings -- same stateless-marker mechanism as
    ``maybe_handle_delete_confirmation`` (see its own docstring for the
    full reasoning); must run in the same place in the dispatch chain, for
    the same reason."""
    if event.get("type") != "m.room.message":
        return False
    content = event.get("content") or {}
    if not _is_confirm_reply_body(strip_reply_fallback(content.get("body") or "")):
        return False
    target_event_id = _reply_target_event_id(content)
    if not target_event_id:
        return False

    room_id = event.get("room_id", "")
    sender = event.get("sender", "")
    if not room_id or not sender:
        return False

    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    try:
        target_event = await request.app.state.synapse.get_event(room_id, target_event_id, as_user_id=bot_mxid, decrypt=True)
    except SynapseError:
        return False
    if not is_own_bot(target_event.get("sender"), config):
        return False
    if _REPLACE_ROOM_WARNING_MARKER not in ((target_event.get("content") or {}).get("body") or ""):
        return False

    token = _command_relates_to_var.set(_preserve_command_thread(content, event.get("event_id")))
    try:
        await _execute_replace_room(request, sender=sender, room_id=room_id)
    finally:
        _command_relates_to_var.reset(token)
    return True


_REPLACE_GHOST_ROOM_WARNING_MARKER = "This will replace your existing"
_REPLACE_GHOST_ROOM_ID_RE = re.compile(r"![^\s()]+:[^\s()]+")


async def _resolve_replace_target_actor(request: Request, *, room_id: str, handle: str, content: dict) -> str | None:
    """Handle resolution for ``;replace dm/chat <handle>`` -- a leaner copy
    of ``_handle_dm``'s own resolution (no "run with no argument inside
    that account's own room" shortcut, since this is a recovery command,
    not an everyday one), sending its own notice and returning None on any
    failure."""
    tagged_ghost = await _resolve_tagged_ghost(request, content)
    if tagged_ghost is not None:
        return tagged_ghost.actor_id
    if not handle:
        await _notice(
            request, room_id,
            f"Usage: {_COMMAND_PREFIX}replace dm @user@instance.org (or {_COMMAND_PREFIX}replace chat ...)",
        )
        return None
    mxid_match = await _resolve_mxid_handle(request, handle)
    if mxid_match is not None:
        remote_actor_id, handle, local_record = mxid_match
        if local_record is not None:
            await _notice(
                request, room_id, f"{handle} is a local user on this bridge -- there's no bridged room to replace.",
            )
            return None
        return remote_actor_id
    try:
        return await resolve_remote_actor_id(request.app.state.http_client, handle)
    except WebfingerNotFoundError:
        await _notice(request, room_id, f"Couldn't find {handle} -- check the handle and try again.")
        return None
    except WebfingerUnreachableError:
        await _notice(request, room_id, f"Couldn't reach {handle}'s server right now -- try again in a bit.")
        return None
    except WebfingerError as exc:
        await _notice(request, room_id, f"Could not resolve {handle}: {exc}")
        return None


async def _handle_replace_ghost_room(
    request: Request, *, sender: str, room_id: str, kind: str, argument: str, content: dict,
) -> None:
    """``;replace dm @user@instance.org`` / ``;replace chat @user@instance.org``
    -- replaces an existing DM/Chat room for (``sender``, that actor) from
    OUTSIDE it, unlike ``;replace room`` (which must be run INSIDE the room
    being replaced). The only way to fix an already-encrypted DM/Chat room
    (issue #7): the bot can never read anything sent inside one (no OLM/
    megolm implementation exists here at all), so a command typed there
    would never arrive readable in the first place -- this has to be
    invocable from somewhere else entirely, e.g. the ghost's own Remote
    User Room. ``kind`` is ``"dm"`` or ``"chat"``."""
    repository = request.app.state.repository
    kind_label = "DM" if kind == "dm" else "Chat"

    remote_actor_id = await _resolve_replace_target_actor(request, room_id=room_id, handle=argument, content=content)
    if remote_actor_id is None:
        return  # already told the sender why

    old_room_id = (
        await repository.get_ghost_dm_room(remote_actor_id, sender) if kind == "dm"
        else await repository.get_ghost_chat_room(remote_actor_id, sender)
    )
    if old_room_id is None:
        await _notice(request, room_id, f"You don't have a {kind_label} room with them to replace.")
        return

    warning = (
        f"⚠️ {_REPLACE_GHOST_ROOM_WARNING_MARKER} {kind_label} room ({old_room_id}) -- a new room is "
        "created and this one is tombstoned (renamed, no longer linked); anyone in the old room isn't "
        "automatically brought along unless they're still a member when this runs. Use this if the "
        f"existing room came out encrypted -- I can't read or fix anything sent inside one. "
        'Reply to THIS message with "confirm" to go ahead.'
    )
    formatted_warning = (
        f"<p>⚠️ {_REPLACE_GHOST_ROOM_WARNING_MARKER} {kind_label} room ({html.escape(old_room_id)}) -- a new "
        "room is created and this one is tombstoned (renamed, no longer linked); anyone in the old room "
        "isn't automatically brought along unless they're still a member when this runs. Use this if the "
        "existing room came out encrypted -- I can't read or fix anything sent inside one.</p>"
        '<p>Reply to THIS message with "confirm" to go ahead.</p>'
    )
    warning_content: dict = {
        "msgtype": "m.text", "body": warning,
        "format": "org.matrix.custom.html", "formatted_body": formatted_warning,
    }
    relates_to = _command_relates_to_var.get()
    if relates_to:
        warning_content["m.relates_to"] = relates_to
    config = request.app.state.config
    try:
        await request.app.state.synapse.send_message_event(room_id, warning_content, as_user_id=_bot_mxid(config))
    except SynapseError:
        logger.warning("Failed to send replace-%s warning to %s", kind, room_id, exc_info=True)


async def _execute_replace_ghost_room(request: Request, *, sender: str, notice_room_id: str, old_room_id: str) -> None:
    """Confirmed execution of ``;replace dm/chat <handle>`` -- the external
    counterpart of ``_execute_replace_room``'s own DM/Chat branches.
    ``old_room_id`` (parsed back out of the warning's own body -- there's
    no other state kept between the warning and the confirm) is looked up
    fresh rather than trusting anything from the warning step, same
    "recompute at confirm time" reasoning as ``_execute_replace_room``
    itself; which of the two tables it's actually in also tells us whether
    this is a DM or a Chat room, so that doesn't need to be encoded too."""
    repository = request.app.state.repository

    dm_actor_id = await repository.get_ghost_dm_room_actor_id(old_room_id)
    if dm_actor_id is not None:
        owner = await repository.get_ghost_dm_room_matrix_user_id(old_room_id)
        if owner != sender and not await _is_matrix_admin(request, sender):
            await _notice(request, notice_room_id, "Only that DM's owner (or a Matrix server admin) can replace it.")
            return
        await _replace_dm_room(
            request, old_room_id=old_room_id, actor_id=dm_actor_id, matrix_user_id=owner,
            notice_room_id=notice_room_id,
        )
        return

    chat_actor_id = await repository.get_ghost_chat_room_actor_id(old_room_id)
    if chat_actor_id is not None:
        owner = await repository.get_ghost_chat_room_matrix_user_id(old_room_id)
        if owner != sender and not await _is_matrix_admin(request, sender):
            await _notice(request, notice_room_id, "Only that chat's owner (or a Matrix server admin) can replace it.")
            return
        await _replace_chat_room(
            request, old_room_id=old_room_id, actor_id=chat_actor_id, matrix_user_id=owner,
            notice_room_id=notice_room_id,
        )
        return

    await _notice(request, notice_room_id, "That room isn't a tracked DM/Chat room anymore -- nothing to replace.")


async def maybe_handle_replace_ghost_room_confirmation(request: Request, event: dict) -> bool:
    """Returns True if this event was a "confirm" reply to one of our own
    ``;replace dm/chat <handle>`` warnings -- same stateless-marker
    mechanism as ``maybe_handle_replace_room_confirmation``, except the
    target room is parsed back out of the warning's own body instead of
    being ``event``'s own ``room_id`` -- the whole point of this command is
    replacing a room from somewhere else entirely (see
    ``_handle_replace_ghost_room``'s docstring)."""
    if event.get("type") != "m.room.message":
        return False
    content = event.get("content") or {}
    if not _is_confirm_reply_body(strip_reply_fallback(content.get("body") or "")):
        return False
    target_event_id = _reply_target_event_id(content)
    if not target_event_id:
        return False

    room_id = event.get("room_id", "")
    sender = event.get("sender", "")
    if not room_id or not sender:
        return False

    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    try:
        target_event = await request.app.state.synapse.get_event(room_id, target_event_id, as_user_id=bot_mxid, decrypt=True)
    except SynapseError:
        return False
    if not is_own_bot(target_event.get("sender"), config):
        return False
    warning_body = (target_event.get("content") or {}).get("body") or ""
    if _REPLACE_GHOST_ROOM_WARNING_MARKER not in warning_body:
        return False
    match = _REPLACE_GHOST_ROOM_ID_RE.search(warning_body)
    if not match:
        return False
    old_room_id = match.group(0)

    token = _command_relates_to_var.set(_preserve_command_thread(content, event.get("event_id")))
    try:
        await _execute_replace_ghost_room(request, sender=sender, notice_room_id=room_id, old_room_id=old_room_id)
    finally:
        _command_relates_to_var.reset(token)
    return True


async def _members_to_reinvite(
    request: Request, *, old_room_id: str, as_user_id: str, already_invited: set[str], exclude_ghosts: bool
) -> list[str]:
    """Everyone from ``old_room_id`` who should follow along into a
    replacement room, beyond whoever a given ``_replace_*`` path already
    invites explicitly. A Profile Room or Remote User Room can accumulate
    ghost members (remote repliers, etc.) that have nothing to do with the
    room's own identity and get re-added automatically as activity resumes,
    so ``exclude_ghosts=True`` drops those and keeps only genuine local
    followers. A DM/Chat room's membership is just the two participants
    (plus the bot), so ``exclude_ghosts=False`` re-adds everyone unconditionally.
    """
    config = request.app.state.config
    try:
        members = await request.app.state.synapse.get_joined_members(old_room_id, as_user_id=as_user_id)
    except SynapseError:
        return []
    ghost_prefix = f"@{config.appservice.user_prefix}"
    return [
        member
        for member in members
        if member not in already_invited and not (exclude_ghosts and member.startswith(ghost_prefix))
    ]


async def _replace_profile_room(
    request: Request, *, sender: str, old_room_id: str, actor_record: ActorRecord
) -> None:
    repository = request.app.state.repository
    config = request.app.state.config
    synapse = request.app.state.synapse
    bot_mxid = _bot_mxid(config)
    owner = actor_record.matrix_user_id

    try:
        profile = await synapse.get_profile(owner)
    except SynapseError:
        profile = {}
    display_name = profile.get("displayname") or actor_record.display_name or actor_record.username
    matrix_avatar_mxc = profile.get("avatar_url")
    icon_url = None
    if matrix_avatar_mxc:
        try:
            icon_url = media_url(domains.base_of(actor_record.username, config.bridge.public_base_url), matrix_avatar_mxc)
        except ValueError:
            icon_url = None
        else:
            await repository.mark_media_published(matrix_avatar_mxc)

    predecessor: dict[str, str] = {"room_id": old_room_id}
    last_event_id = await _last_event_id(request, old_room_id, as_user_id=bot_mxid)
    if last_event_id:
        predecessor["event_id"] = last_event_id

    # Bring along whichever of the old room's members are actual local
    # followers, not just the owner -- see _members_to_reinvite's docstring
    # for why ghost members are excluded here.
    extra_invitees = await _members_to_reinvite(
        request, old_room_id=old_room_id, as_user_id=bot_mxid,
        already_invited={owner, bot_mxid}, exclude_ghosts=True,
    )

    # People a domain bot invites (bridge.inviting) are invited once the room exists.
    # The room is the domain bot's when owner's identities live on a domain
    # with one (bridge.domain_bots), else the primary bot's.
    creator = bot_for_user(config, owner)
    invite_now, invite_later = await creation_invites(request.app, creator, [owner, *extra_invitees])
    try:
        new_room_id = await _create_room_as(
            synapse, creator,
            name=display_name,
            # No placeholder topic -- carry the existing bio over verbatim
            # instead (see maybe_handle_topic_change), same reasoning as
            # _handle_create_profile.
            topic=actor_record.summary or None,
            invite=invite_now,
            avatar_mxc=matrix_avatar_mxc,
            room_type=_SOCIAL_PROFILE_ROOM_TYPE,
            room_version=_REPLACE_ROOM_VERSION,
            predecessor=predecessor,
            **await room_creation_join_kwargs(synapse, repository, config, base_join_rule=_KNOCK_JOIN_RULE),
            # owner is 99, not 100, and bot_mxid (the creator) is omitted
            # entirely -- see _handle_create_profile's identical reasoning,
            # including for the events override below.
            power_level_content_override=creation_power_override(config.bridge.profile_room_invite_level, {
                "users": {owner: 99},
                "events": {SOCIAL_PROFILE_USER_ID_STATE_TYPE: SOCIAL_PROFILE_USER_ID_POWER_LEVEL},
            }),
        )
    except SynapseError as exc:
        logger.warning("Could not create replacement profile room for %s: %s", actor_record.username, exc)
        await _notice(request, old_room_id, "Could not create a replacement room -- please try again.")
        return

    await repository.register_local_actor(
        dataclasses.replace(actor_record, room_id=new_room_id, display_name=display_name, icon_url=icon_url)
    )
    await invite_after_creation(request.app, new_room_id, invite_later, creator)

    base = config.bridge.public_base_url
    await _send_bridge_info(
        request, room_id=new_room_id, actor_id=actor_url(base, actor_record.username),
        as_user_id=bot_mxid,
    )
    await add_bridge_widget(request, room_id=new_room_id, owner=actor_record.matrix_user_id)
    await _set_profile_user_id(request, room_id=new_room_id, matrix_user_id=owner, as_user_id=bot_mxid)
    await add_room_to_space(request, matrix_user_id=owner, child_room_id=new_room_id, order=PROFILE_ROOM_SPACE_ORDER)

    tombstone_body = (
        f"This room has been replaced -- {domains.handle(actor_record.username, at=False)} now "
        f"publishes from {new_room_id} instead."
    )
    await _send_tombstone(
        request, old_room_id=old_room_id, new_room_id=new_room_id, as_user_id=bot_mxid, body=tombstone_body
    )
    await _mark_room_replaced(request, old_room_id=old_room_id, as_user_id=bot_mxid)

    await _notice(
        request, old_room_id,
        f"Replaced. {domains.handle(actor_record.username, at=False)} now publishes from {new_room_id} "
        "instead -- you've been invited there. This room is no longer linked.",
        html_message=(
            f"Replaced. {domains.handle(actor_record.username, at=False)} now publishes from "
            f"{room_pill_html(new_room_id)} instead -- you've been invited there. This room is no longer linked."
        ),
    )


async def _replace_remote_actor_room(
    request: Request, *, sender: str, old_room_id: str, remote_room: RemoteActorRoom
) -> None:
    repository = request.app.state.repository
    config = request.app.state.config
    http_client = request.app.state.http_client
    synapse = request.app.state.synapse
    bot_mxid = _bot_mxid(config)

    try:
        actor_doc = await fetch_actor(request, remote_room.actor_id)
    except RemoteActorFetchError:
        actor_doc = {}

    domain = urlsplit(remote_room.actor_id).hostname or ""
    username = actor_doc.get("preferredUsername") or remote_room.actor_id.rstrip("/").rsplit("/", 1)[-1]
    display_name = resolve_actor_display_name(actor_doc, username)
    # Same fallback-to-what-we-already-had convention as inbox_url below --
    # a failed re-fetch (actor_doc == {}) must NOT be read as "this actor has
    # no icon/banner now", or a transient fetch failure during ;replace room
    # silently wipes a previously-known-good avatar from both the new room
    # and the cache, even though the ghost's own live Matrix avatar is left
    # untouched (ensure_ghost_user only ever sets, never clears, an avatar)
    # -- confirmed live 2026-07-10 as the cause of a room/ghost avatar
    # mismatch after a replace whose actor fetch happened to fail.
    icon_url = extract_icon_url(actor_doc) if actor_doc else remote_room.icon_url
    localpart = ghost_localpart(config.appservice.user_prefix, username, domain)
    mxid = ghost_mxid(config.appservice.user_prefix, username, domain, config.synapse.server_name)
    avatar_mxc = await fetch_and_upload_media(http_client, synapse, icon_url) if icon_url else None
    banner_url = extract_banner_url(actor_doc) if actor_doc else remote_room.banner_url
    banner_mxc = await fetch_and_upload_media(http_client, synapse, banner_url) if banner_url else None

    await ensure_ghost_user(
        synapse,
        repository,
        config,
        server_name=config.synapse.server_name,
        localpart=localpart,
        display_name=display_name,
        avatar_mxc=avatar_mxc,
    )
    await repository.record_ghost_profile(
        GhostProfile(
            actor_id=remote_room.actor_id, display_name=display_name, icon_url=icon_url,
            mxid=mxid, handle=f"@{username}@{domain}",
        )
    )

    predecessor: dict[str, str] = {"room_id": old_room_id}
    last_event_id = await _last_event_id(request, old_room_id, as_user_id=bot_mxid)
    if last_event_id:
        predecessor["event_id"] = last_event_id

    # Bring along whichever of the old room's members are other local
    # followers of this same actor, not just whoever ran the replace -- see
    # _members_to_reinvite's docstring for why ghost members are excluded.
    extra_invitees = await _members_to_reinvite(
        request, old_room_id=old_room_id, as_user_id=bot_mxid,
        already_invited={sender, bot_mxid, mxid}, exclude_ghosts=True,
    )

    # People a domain bot invites (bridge.inviting) are invited once the room exists.
    invite_now, invite_later = await creation_invites(request.app, mxid, [sender, *extra_invitees])
    try:
        new_room_id = await synapse.create_room(
            as_user_id=mxid,
            name=display_name or f"{username}@{domain}",
            topic=await bio_topic_content(
                request.app.state.http_client, request.app.state.synapse, request.app.state.repository,
                request.app.state.config, actor_doc, f"Fediverse posts from {username}@{domain}",
            ),
            invite=[*invite_now, bot_mxid],
            avatar_mxc=avatar_mxc,
            room_type=_SOCIAL_PROFILE_ROOM_TYPE,
            room_version=_REPLACE_ROOM_VERSION,
            predecessor=predecessor,
            **await room_creation_join_kwargs(synapse, repository, config, base_join_rule=_KNOCK_JOIN_RULE),
            # bot_mxid is kept at the SAME level as the ghost creator, same
            # as every non-replace Remote User Room path (see
            # _establish_remote_follow) -- under v11 that was a plain
            # `users: {bot_mxid: 100}` override matching the creator's own
            # 100 default, but v12 reserves numeric 100 for creators only,
            # so parity now requires making the bot a genuine
            # ``additional_creators`` peer instead (see
            # SynapseClient.create_room's docstring). sender/extra_invitees
            # are deliberately NOT elevated -- ordinary local users, not
            # bridge infrastructure.
            additional_creators=[bot_mxid],
            # events' SOCIAL_PROFILE_USER_ID_STATE_TYPE override matches
            # every other Remote User Room creation path's identical
            # reasoning -- independent of additional_creators above, which
            # only handles bot/ghost power parity, not this.
            power_level_content_override=creation_power_override(config.bridge.ghost_room_invite_level, {
                "events": {SOCIAL_PROFILE_USER_ID_STATE_TYPE: SOCIAL_PROFILE_USER_ID_POWER_LEVEL},
            }),
        )
    except SynapseError as exc:
        logger.warning("Could not create replacement room for %s: %s", remote_room.actor_id, exc)
        await _notice(request, old_room_id, "Could not create a replacement room -- please try again.")
        return

    new_remote_room = RemoteActorRoom(
        actor_id=remote_room.actor_id,
        room_id=new_room_id,
        ghost_user_id=mxid,
        inbox_url=remote_room.inbox_url or actor_doc.get("inbox") or "",
        display_name=display_name,
        icon_url=icon_url,
        banner_url=banner_url,
    )
    await repository.register_remote_actor_room(new_remote_room)
    await invite_after_creation(request.app, new_room_id, invite_later, mxid)
    await _send_bridge_info(
        request, room_id=new_room_id, actor_id=remote_room.actor_id,
        as_user_id=mxid,
    )
    await _sync_remote_room_history_visibility(request, room_id=new_room_id)
    await _set_ghost_profile_room(request, mxid=mxid, room_id=new_room_id)
    await set_ghost_connections(
        request, mxid=mxid, room_id=new_room_id, handle=f"@{username}@{domain}",
        profile_url=extract_actor_url(actor_doc),
    )
    await _set_profile_user_id(request, room_id=new_room_id, matrix_user_id=mxid, as_user_id=mxid)
    if banner_mxc:
        await _set_ghost_room_banner(request, room_id=new_room_id, ghost_user_id=mxid, banner_mxc=banner_mxc)

    tombstone_body = f"This room has been replaced -- {username}@{domain}'s posts now mirror into {new_room_id} instead."
    await _send_tombstone(
        request, old_room_id=old_room_id, new_room_id=new_room_id,
        as_user_id=remote_room.ghost_user_id, body=tombstone_body,
    )
    await _mark_room_replaced(request, old_room_id=old_room_id, as_user_id=remote_room.ghost_user_id)

    await _notice(
        request, old_room_id,
        f"Replaced. {username}@{domain}'s posts now mirror into {new_room_id} instead -- "
        "you've been invited there. This room is no longer linked.",
        html_message=(
            f"Replaced. {username}@{domain}'s posts now mirror into {room_pill_html(new_room_id)} instead -- "
            "you've been invited there. This room is no longer linked."
        ),
    )


async def _replace_dm_room(
    request: Request, *, old_room_id: str, actor_id: str, matrix_user_id: str, notice_room_id: str | None = None,
) -> None:
    """The DM-room counterpart of ``_replace_remote_actor_room`` -- same
    identity (the ghost for ``actor_id`` and ``matrix_user_id``), fresh
    room. Reuses the ghost's already-synced profile (``get_ghost_profile``)
    rather than re-fetching the actor doc, since a DM room's identity is
    the (ghost, local user) pair, not a public profile that needs to be
    re-resolved.

    ``notice_room_id``, if given, is where every outcome notice below goes
    instead of ``old_room_id`` -- used by ``_execute_replace_ghost_room``
    (``;replace dm <handle>``, issue #7), which replaces a DM room from
    OUTSIDE it specifically because it might be encrypted and thus
    unreadable; the tombstone itself still goes into ``old_room_id`` as
    usual (best-effort, same as always -- it may just not be legible
    there)."""
    repository = request.app.state.repository
    config = request.app.state.config
    synapse = request.app.state.synapse
    bot_mxid = _bot_mxid(config)
    notice_room_id = notice_room_id or old_room_id

    ghost_profile = await repository.get_ghost_profile(actor_id)
    if ghost_profile is None or not ghost_profile.mxid:
        await _notice(request, notice_room_id, "Could not create a replacement room -- please try again.")
        return
    mxid = ghost_profile.mxid
    display_name = ghost_profile.display_name or ghost_profile.handle or actor_id

    try:
        profile = await synapse.get_profile(mxid)
    except SynapseError:
        profile = {}
    avatar_mxc = profile.get("avatar_url")

    predecessor: dict[str, str] = {"room_id": old_room_id}
    last_event_id = await _last_event_id(request, old_room_id, as_user_id=mxid)
    if last_event_id:
        predecessor["event_id"] = last_event_id

    # Unlike a Profile/Remote User Room, a DM room's whole membership is
    # meant to be re-added -- there's no ghost-noise to filter out, just the
    # (at most handful of) people already in a 1:1-ish conversation.
    extra_invitees = await _members_to_reinvite(
        request, old_room_id=old_room_id, as_user_id=mxid,
        already_invited={matrix_user_id, bot_mxid, mxid}, exclude_ghosts=False,
    )

    try:
        new_room_id = await synapse.create_room(
            as_user_id=mxid,
            name=f"{display_name} (DM)",
            invite=[matrix_user_id, bot_mxid, *extra_invitees],
            is_direct=True,
            avatar_mxc=avatar_mxc,
            # Deliberately "private_chat", NOT "trusted_private_chat" --
            # that preset's defining behavior is giving every invitee the
            # SAME power as the creator (which is also what broke v12
            # above: it promotes them all to implicit "additional
            # creators"). We want the opposite here: matrix_user_id and any
            # extra_invitees are ordinary local users, not bridge
            # infrastructure, and should stay at the preset's normal
            # default (0) -- only the bot gets elevated, via
            # additional_creators below. Ghost (mxid, the creator) already
            # has full control by construction, on any room version.
            preset="private_chat",
            # Knockable -- see ensure_ghost_dm_room's identical reasoning
            # (lets the intended local user let themselves back in with
            # just the room ID, e.g. via this room's own predecessor
            # pointer, without needing to run `;dm` again).
            join_rule=_KNOCK_JOIN_RULE,
            # bot_mxid is kept at the SAME level as the ghost creator, same
            # as every non-replace ghost-DM path (see ensure_ghost_dm_room)
            # -- see _replace_remote_actor_room's identical
            # additional_creators reasoning.
            additional_creators=[bot_mxid],
            room_type=_SOCIAL_PROFILE_ROOM_TYPE,
            room_version=_REPLACE_ROOM_VERSION,
            predecessor=predecessor,
        )
    except SynapseError as exc:
        logger.warning("Could not create replacement DM room for %s with %s: %s", actor_id, matrix_user_id, exc)
        await _notice(request, notice_room_id, "Could not create a replacement room -- please try again.")
        return

    if await warn_if_encrypted(request, new_room_id, bot_mxid):
        # The server is STILL forcing encryption on new private rooms --
        # replacing just produced another unusable room. Don't register,
        # tombstone, or claim success: nothing was actually fixed.
        logger.warning(
            "Replacement DM room %s for %s with %s came out encrypted too -- server config not fixed yet",
            new_room_id, actor_id, matrix_user_id,
        )
        await _notice(
            request, notice_room_id,
            "The replacement room came out encrypted too -- your homeserver still forces encryption on "
            "new private rooms, so this won't work until a Matrix server admin fixes that server-side "
            '(set "encryption_enabled_by_default_for_room_type" to "off", or exclude invite-only rooms).',
        )
        return

    await repository.register_ghost_dm_room(actor_id, matrix_user_id, new_room_id)
    await _send_bridge_info(
        request, room_id=new_room_id, actor_id=actor_id,
        as_user_id=mxid,
    )

    tombstone_body = f"This room has been replaced -- your DMs with {display_name} now continue in {new_room_id} instead."
    await _send_tombstone(request, old_room_id=old_room_id, new_room_id=new_room_id, as_user_id=mxid, body=tombstone_body)
    await _mark_room_replaced(request, old_room_id=old_room_id, as_user_id=mxid)

    await _notice(
        request, notice_room_id,
        f"Replaced. Your DMs with {display_name} now continue in {new_room_id} instead -- "
        "you've been invited there. This room is no longer linked.",
        html_message=(
            f"Replaced. Your DMs with {html.escape(display_name)} now continue in {room_pill_html(new_room_id)} "
            "instead -- you've been invited there. This room is no longer linked."
        ),
    )


async def _replace_chat_room(
    request: Request, *, old_room_id: str, actor_id: str, matrix_user_id: str, notice_room_id: str | None = None,
) -> None:
    """The ``ChatMessage`` counterpart of ``_replace_dm_room`` -- identical
    except for the separate ``ghost_chat_rooms`` table and "(Chat)" naming
    (see ``ensure_ghost_chat_room``'s docstring for why a Chat room and a DM
    room are never the same room). ``notice_room_id`` -- see
    ``_replace_dm_room``'s identical parameter."""
    repository = request.app.state.repository
    config = request.app.state.config
    synapse = request.app.state.synapse
    bot_mxid = _bot_mxid(config)
    notice_room_id = notice_room_id or old_room_id

    ghost_profile = await repository.get_ghost_profile(actor_id)
    if ghost_profile is None or not ghost_profile.mxid:
        await _notice(request, notice_room_id, "Could not create a replacement room -- please try again.")
        return
    mxid = ghost_profile.mxid
    display_name = ghost_profile.display_name or ghost_profile.handle or actor_id

    try:
        profile = await synapse.get_profile(mxid)
    except SynapseError:
        profile = {}
    avatar_mxc = profile.get("avatar_url")

    predecessor: dict[str, str] = {"room_id": old_room_id}
    last_event_id = await _last_event_id(request, old_room_id, as_user_id=mxid)
    if last_event_id:
        predecessor["event_id"] = last_event_id

    try:
        new_room_id = await synapse.create_room(
            as_user_id=mxid,
            name=f"{display_name} (Chat)",
            invite=[matrix_user_id, bot_mxid],
            is_direct=True,
            avatar_mxc=avatar_mxc,
            preset="trusted_private_chat",
            # Knockable -- see ensure_ghost_dm_room's identical reasoning.
            join_rule=_KNOCK_JOIN_RULE,
            # bot_mxid kept at the same level as the ghost creator -- see
            # _establish_remote_follow's identical reasoning. Also forces
            # room_version, matching _replace_dm_room's identical
            # reasoning -- this path had simply been missed when the other
            # replace paths were brought up to explicit v12 (2026-07-07).
            additional_creators=[bot_mxid],
            room_version=_REPLACE_ROOM_VERSION,
            predecessor=predecessor,
        )
    except SynapseError as exc:
        logger.warning("Could not create replacement chat room for %s with %s: %s", actor_id, matrix_user_id, exc)
        await _notice(request, notice_room_id, "Could not create a replacement room -- please try again.")
        return

    if await warn_if_encrypted(request, new_room_id, bot_mxid):
        # See _replace_dm_room's identical reasoning: the server is still
        # forcing encryption, so this replacement didn't actually fix
        # anything -- don't register/tombstone/claim success.
        logger.warning(
            "Replacement chat room %s for %s with %s came out encrypted too -- server config not fixed yet",
            new_room_id, actor_id, matrix_user_id,
        )
        await _notice(
            request, notice_room_id,
            "The replacement room came out encrypted too -- your homeserver still forces encryption on "
            "new private rooms, so this won't work until a Matrix server admin fixes that server-side "
            '(set "encryption_enabled_by_default_for_room_type" to "off", or exclude invite-only rooms).',
        )
        return

    await repository.register_ghost_chat_room(actor_id, matrix_user_id, new_room_id)
    await _send_bridge_info(
        request, room_id=new_room_id, actor_id=actor_id,
        as_user_id=mxid,
    )

    tombstone_body = (
        f"This room has been replaced -- your chat with {display_name} now continues in {new_room_id} instead."
    )
    await _send_tombstone(request, old_room_id=old_room_id, new_room_id=new_room_id, as_user_id=mxid, body=tombstone_body)
    await _mark_room_replaced(request, old_room_id=old_room_id, as_user_id=mxid)

    await _notice(
        request, notice_room_id,
        f"Replaced. Your chat with {display_name} now continues in {new_room_id} instead -- "
        "you've been invited there. This room is no longer linked.",
        html_message=(
            f"Replaced. Your chat with {html.escape(display_name)} now continues in {room_pill_html(new_room_id)} "
            "instead -- you've been invited there. This room is no longer linked."
        ),
    )


async def _replace_notification_room(request: Request, *, old_room_id: str, matrix_user_id: str) -> None:
    """The Notifications-room counterpart of ``_replace_dm_room`` --
    bot-created rather than ghost-created, and untagged with any bridge-info
    (``ensure_bot_dm_room`` never sets any either -- it doesn't represent a
    fediverse actor, just the bot itself)."""
    repository = request.app.state.repository
    config = request.app.state.config
    synapse = request.app.state.synapse
    bot_mxid = _bot_mxid(config)

    predecessor: dict[str, str] = {"room_id": old_room_id}
    last_event_id = await _last_event_id(request, old_room_id, as_user_id=bot_mxid)
    if last_event_id:
        predecessor["event_id"] = last_event_id

    # A user of an additional domain with its own bot gets it from that bot.
    room_bot = bot_for_user(config, matrix_user_id)
    try:
        new_room_id = await create_notifications_room(
            request, matrix_user_id=matrix_user_id, bot_mxid=room_bot, predecessor=predecessor
        )
    except SynapseError as exc:
        logger.warning("Could not create replacement notifications room for %s: %s", matrix_user_id, exc)
        await _notice(request, old_room_id, "Could not create a replacement room -- please try again.")
        return

    if room_bot != bot_mxid:
        synapse.note_bot_room(new_room_id, room_bot)
    await repository.register_bot_dm_room(matrix_user_id, new_room_id)
    await add_bridge_widget(request, room_id=new_room_id, owner=matrix_user_id)
    await add_room_to_space(
        request, matrix_user_id=matrix_user_id, child_room_id=new_room_id, order=NOTIFICATIONS_ROOM_SPACE_ORDER
    )

    tombstone_body = f"This room has been replaced -- your Fediverse Notifications now continue in {new_room_id} instead."
    await _send_tombstone(
        request, old_room_id=old_room_id, new_room_id=new_room_id, as_user_id=bot_mxid, body=tombstone_body,
    )
    await _mark_room_replaced(request, old_room_id=old_room_id, as_user_id=bot_mxid)

    await _notice(
        request, old_room_id,
        f"Replaced. Your Fediverse Notifications now continue in {new_room_id} instead -- "
        "you've been invited there. This room is no longer linked.",
        html_message=(
            f"Replaced. Your Fediverse Notifications now continue in {room_pill_html(new_room_id)} instead -- "
            "you've been invited there. This room is no longer linked."
        ),
    )


# No `:\S+` domain suffix required (unlike _MXID_RE below, whose shape is
# unaffected) -- room v12 room IDs are a hash of the create event with no
# server-name component at all, so requiring one here would reject every
# legitimate v12 room ID passed to `;rejoin`. Deliberately left exactly as
# strict as `;rejoin` depends on it staying -- `;allow room`/`;disallow room`
# accepting a room ALIAS too is handled as a separate check
# (_ROOM_ALIAS_RE/_resolve_room_id_or_alias), not by loosening this one.
_ROOM_ID_RE = re.compile(r"^!\S+$")
_ROOM_ALIAS_RE = re.compile(r"^#\S+:\S+$")
_MXID_RE = re.compile(r"^@\S+:\S+$")


async def _rejoin_invite(
    request: Request, *, room_id: str, target_room_id: str, target_mxid: str, as_user_id: str,
) -> None:
    """Shared tail end of ``;rejoin``'s three forms (a literal room ID, or
    the ``profile``/``space`` keywords) -- actually sends the invite and
    reports the outcome. An invite that fails because the target is
    already a member (confirmed live 2026-09-29: this was the common case
    for ``profile``/``space`` in particular, and surfaced as a raw
    ``Synapse error 403 M_FORBIDDEN: ... is already in the room.`` --
    accurate, but not exactly reassuring on its own) gets a friendly,
    linked "you're already there" notice instead of the bare Synapse
    error text."""
    try:
        await invite_into_bridge_room(request.app, target_room_id, target_mxid, as_user_id)
    except SynapseError as exc:
        if exc.errcode == "M_FORBIDDEN" and exc.error and "already in the room" in exc.error.lower():
            await _notice(
                request, room_id,
                f"{target_mxid} is already in {target_room_id} -- nothing to do.",
                html_message=(
                    f"{html.escape(target_mxid)} is already in {room_pill_html(target_room_id)} -- nothing to do."
                ),
            )
            return
        await _notice(request, room_id, f"Could not invite {target_mxid} to {target_room_id}: {exc}")
        return
    await _notice(
        request, room_id, f"Invited {target_mxid} to {target_room_id}.",
        html_message=f"Invited {html.escape(target_mxid)} to {room_pill_html(target_room_id)}.",
    )


async def _handle_rejoin(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """Force-attempt an invite into a room the bridge manages, for
    recovering from lockouts -- e.g. someone locks themselves out of their
    own Profile Room by setting its join rule to knocking with nobody left
    who can approve the knock, or a Matrix account deactivation force-left
    them from everything (see ``_reinvite_to_profile_and_space``'s
    identical reasoning -- the bridge's own linked-identity record isn't
    affected by that, just their room membership).

    Self-service (inviting only yourself) is allowed into any Remote User
    Room (mirroring a fediverse account) -- those aren't "owned" by any one
    person, anyone here can join one, INCLUDING an already-replaced one no
    longer tracked by ``remote_actor_rooms`` (see
    ``resolve_old_remote_actor_room``) -- or a room that either currently is,
    or (per ``ActorRepository.get_profile_room_owner``, which survives
    ``replace room``) EVER WAS, your own linked Profile Room. Inviting
    anyone other than yourself requires being a Matrix server admin, same
    bar as replacing someone else's Remote User Room; an admin can also
    target any room this way, not just ones the bridge recognizes, since
    the whole point is a manual escape hatch of last resort.

    ``;rejoin profile`` / ``;rejoin space`` (user-requested 2026-09-29,
    issue #9) are shortcuts for the two self/admin-only cases above that
    don't require knowing a room ID at all -- resolved from
    ``[@other:matrix.id]``'s (default: the sender's own) linked
    ``ActorRecord``/``ActorRepository.get_user_space`` directly, which is
    ALSO how ``get_profile_room_owner``'s ownership check for the literal-
    room-ID form is ultimately backed, so this is exactly as safe, just
    without needing that room ID handed to you first (the whole problem
    for someone locked out of everything, including whatever client
    history would normally remember it) -- unlike a literal room ID,
    there's no bare "space" analog to a Remote User Room, so this has no
    third, ownerless case the way that form does.

    Deliberately does NOT also establish an AP Follow the way it briefly did
    -- ActivityPub following only ever happens via the explicit `follow`
    command now, precisely so getting into a room (this way, or by knocking,
    or by clicking a matrix.to link to a reposted post someone else's room
    mirrors) never has the side effect of following someone you never
    actually asked to follow.
    """
    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    repository = request.app.state.repository

    parts = argument.split()
    keyword = parts[0].lower() if parts else ""

    if keyword in ("profile", "space"):
        target_mxid = parts[1] if len(parts) > 1 else sender
        if len(parts) > 1 and not _MXID_RE.match(target_mxid):
            await _notice(request, room_id, f"Usage: {_COMMAND_PREFIX}rejoin {keyword} [@other:matrix.id]")
            return

        is_admin = await _is_matrix_admin(request, sender)
        if target_mxid != sender and not is_admin:
            await _notice(request, room_id, "Only a Matrix server admin can invite someone other than themselves.")
            return

        if keyword == "profile":
            # With multi-identity support, target_mxid may own more than
            # one Profile Room -- re-invite to EVERY one that currently has
            # a room (never just a single assumed one), since this is a
            # recovery command: inviting to a room they're already in is a
            # harmless no-op (see _rejoin_invite's own docstring), so
            # "re-invite to everything you own" is strictly more useful
            # than forcing a choice here.
            target_identities = [
                identity
                for identity in await repository.list_local_actors_by_matrix_id(target_mxid)
                if identity.room_id
            ]
            if not target_identities:
                await _notice(
                    request, room_id,
                    f"{target_mxid} doesn't have a linked profile -- nothing to rejoin."
                    if target_mxid != sender else
                    "You don't have a linked profile yet -- nothing to rejoin.",
                )
                return
            for identity in target_identities:
                await _rejoin_invite(
                    request, room_id=room_id, target_room_id=identity.room_id,
                    target_mxid=target_mxid, as_user_id=bot_mxid,
                )
            return

        space_room_id = await repository.get_user_space(target_mxid)
        if space_room_id is None:
            await _notice(
                request, room_id,
                f"{target_mxid} doesn't have a Fediverse space yet."
                if target_mxid != sender else
                "You don't have a Fediverse space yet.",
            )
            return

        await _rejoin_invite(
            request, room_id=room_id, target_room_id=space_room_id, target_mxid=target_mxid, as_user_id=bot_mxid
        )
        return

    target_room_id = parts[0] if parts else ""
    target_mxid = parts[1] if len(parts) > 1 else sender

    if not _ROOM_ID_RE.match(target_room_id) or (len(parts) > 1 and not _MXID_RE.match(target_mxid)):
        await _notice(
            request, room_id,
            f"Usage: {_COMMAND_PREFIX}rejoin <room_id> [@other:matrix.id], or "
            f"{_COMMAND_PREFIX}rejoin profile|space [@other:matrix.id] for your own (or, as an admin, "
            "someone else's) Profile Room/Fediverse space without needing to know its room ID.",
        )
        return

    is_admin = await _is_matrix_admin(request, sender)
    if target_mxid != sender and not is_admin:
        await _notice(request, room_id, "Only a Matrix server admin can invite someone other than themselves.")
        return

    remote_room = await _resolve_old_remote_actor_room(request, target_room_id)
    profile_owner_mxid = None if remote_room is not None else await repository.get_profile_room_owner(target_room_id)

    if not is_admin and remote_room is None and profile_owner_mxid != sender:
        await _notice(
            request, room_id,
            "You can only rejoin a fediverse account's room, or your own linked Profile Room "
            "(current or past) -- a Matrix server admin can help with anything else.",
        )
        return

    as_user_id = remote_room.ghost_user_id if remote_room is not None else bot_mxid
    await _rejoin_invite(request, room_id=room_id, target_room_id=target_room_id, target_mxid=target_mxid, as_user_id=as_user_id)


# Matrix server_name shape: a domain (optionally with a port) -- deliberately
# permissive rather than a strict RFC952/1123 hostname grammar, same spirit
# as _ROOM_ID_RE/_MXID_RE above not fully validating Matrix ID grammar
# either. Just needs to reject obvious garbage (spaces, a stray "@"/"!"/
# extra ":") before it's stored as an allowlist value.
_HOMESERVER_DOMAIN_RE = re.compile(r"^[A-Za-z0-9.\-]+(?::\d+)?$")

_ALLOW_RULE_TYPES = ("mxid", "homeserver", "room")
_ALLOW_TIERS = GRANT_TIERS

_ALLOW_USAGE = (
    f"Usage: {_COMMAND_PREFIX}allow mxid @user:example.org [full|shadow|matrix-only] [domain <domain>] | "
    f"{_COMMAND_PREFIX}allow homeserver example.org [full|shadow|matrix-only] [domain <domain>] (tier "
    "defaults to shadow if omitted; matrix-only lets them into the bridge's rooms with no bridge identity, "
    "nothing they do is bridged; domain picks which of this bridge's domains their new identities go on "
    "(and whose bot invites them), and keeps the stored one if omitted) | "
    f"{_COMMAND_PREFIX}allow room [!roomid:example.org|#alias:example.org] (always shadow -- passive "
    "content only, doesn't cover commands; room is optional if the CURRENT room is already bridged "
    "as something)"
)
_DISALLOW_USAGE = (
    f"Usage: {_COMMAND_PREFIX}disallow mxid @user:example.org | "
    f"{_COMMAND_PREFIX}disallow homeserver example.org | "
    f"{_COMMAND_PREFIX}disallow room [!roomid:example.org|#alias:example.org] (room is optional if the "
    "CURRENT room is already bridged as something)"
)


async def _resolve_room_id_or_alias(request: Request, value: str) -> tuple[str | None, str | None]:
    """Resolve a user-typed room identifier for ``;allow room``/``;disallow
    room`` -- either a raw room ID (``!xyz:example.org``) or a published
    alias (``#xyz:example.org``) -- to a bare room ID. Returns
    ``(room_id, None)`` on success, or ``(None, error_message)`` for the
    caller to relay straight back to the admin as-is."""
    if _ROOM_ALIAS_RE.match(value):
        try:
            return await request.app.state.synapse.resolve_room_alias(value), None
        except SynapseError as exc:
            return None, f"Couldn't resolve {value}: {exc}"
    if _ROOM_ID_RE.match(value):
        return value, None
    return None, (
        f"{value} doesn't look like a valid room ID or alias (e.g. !roomid:example.org or #alias:example.org)."
    )

# Whitelisting an entire homeserver means trusting every account on a server
# this bridge's admin doesn't control -- confirmation-gated the same
# stateless, marker-based way as ;delete profile/;leave unfollowed (see
# maybe_handle_delete_confirmation's own docstring for why stateless: no DB
# row for "a grant is pending", just this substring checked on the replied-to
# event, with the tier encoded into that same substring so the confirmation
# handler below can recover it without any persisted pending-grant state).
# An mxid grant is immediate -- narrow enough in scope not to warrant the
# extra step.
_ALLOW_HOMESERVER_WARNING_MARKER = "This will let EVERY user on"
_ALLOW_HOMESERVER_DOMAIN_FROM_MARKER_RE = re.compile(
    re.escape(_ALLOW_HOMESERVER_WARNING_MARKER)
    + r" (\S+) use this bridge at (full|shadow|matrix-only) tier(?:, with new identities on (\S+))?"
)


def _own_homeserver_refusal(config, server: str) -> str | None:
    """The refusal for a homeserver grant naming this bridge's own homeserver
    (its server name, or an additional domain that is another name of it):
    its users are local already. None for any other server."""
    lowered = server.lower()
    if lowered == config.synapse.server_name.lower() or is_local_homeserver(config, lowered):
        return f"{server} is this bridge's own homeserver: its users are local and need no grant."
    return None


def _grant_domain_note(tier: str, domain: str | None) -> str:
    """The end of ``;allow``'s reply about the grant's tier and domain."""
    if tier == MATRIX_ONLY:
        note = " They can join the bridge's rooms, but get no bridge identity and nothing they do is bridged."
        if domain is not None:
            note += f" Their grant is on {domain or domains.primary()} (that domain's own bot, if it has one, invites them)."
        return note
    return "" if domain is None else f" Their new identities go on {domain or domains.primary()}."


def _split_allow_domain(parts: list[str]) -> tuple[list[str], str | None, str | None]:
    """Take a trailing ``domain <d>`` off ``;allow``'s arguments. Returns
    ``(rest, domain, error)``: ``domain`` is None when not given, ``""``
    for the primary domain, else one of ``bridge.additional_domains``."""
    lowered = [part.lower() for part in parts]
    if "domain" not in lowered[1:]:
        return parts, None, None
    index = lowered.index("domain", 1)
    if index != len(parts) - 2:
        return parts, None, _ALLOW_USAGE
    domain = parts[-1].lower().rstrip(".")
    if not domains.is_ours(domain):
        return parts, None, (
            f'"{parts[-1]}" isn\'t one of this bridge\'s domains ({", ".join(domains.all_domains())}).'
        )
    return parts[:index], ("" if domain == domains.primary() else domain), None


# Strong references to in-flight pending-knock scans after a grant.
_RUNNING_KNOCK_SCANS: set = set()


def _accept_pending_knocks_later(
    request: Request, room_id: str, done_message: str, *, mxid: str = "", homeserver: str = ""
) -> None:
    """Accept knocks the new grant now allows, after the grant has been
    answered: the scan reads every ghost room's state and can take minutes,
    longer than a widget request may wait. ``done_message`` (with ``{n}``)
    follows only if some knock was accepted; from the widget it goes to the
    admin's notifications room."""
    from bridge.membership import accept_pending_knocks_for_allow_grant  # local: membership imports this module

    async def _run() -> None:
        try:
            accepted = await accept_pending_knocks_for_allow_grant(request, mxid=mxid, homeserver=homeserver)
        except Exception:
            logger.exception("Pending-knock scan after a grant for %s failed", mxid or homeserver)
            return
        if accepted:
            await _notice(request, room_id, done_message.format(n=accepted))

    task = asyncio.get_running_loop().create_task(_run())
    _RUNNING_KNOCK_SCANS.add(task)
    task.add_done_callback(_RUNNING_KNOCK_SCANS.discard)


async def _handle_allow(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """Admin-only: grant third-party access to an exact MXID, a whole
    homeserver, or passive content in a single already-bridged room --
    see ``bridge.shadow_identity``'s module docstring and
    ``effective_identity_tier``/``ThirdPartyAllowRecord`` for what each
    one actually means. A per-user grant always wins over a per-homeserver
    one for that same user, including "banned" (set via
    ``;disallow mxid ...``, not this command -- see ``_handle_disallow``);
    either beats a room grant outright, which is itself always "shadow"
    and never covers commands (``;follow`` included) even in that same
    room -- only ``mxid``/``homeserver`` grant full command access."""
    if not await _is_matrix_admin(request, sender):
        await _notice(request, room_id, "Only a Matrix server admin can manage third-party access.")
        return

    parts = argument.strip().split()
    if not parts or parts[0].lower() not in _ALLOW_RULE_TYPES:
        await _notice(request, room_id, _ALLOW_USAGE)
        return
    rule_type = parts[0].lower()
    repository = request.app.state.repository
    parts, domain, error = _split_allow_domain(parts)
    if error is not None:
        await _notice(request, room_id, error)
        return

    if rule_type == "room":
        if domain is not None:
            await _notice(
                request, room_id,
                "A room grant only covers passive content, so it has no domain: give one with an mxid or "
                "homeserver grant instead.",
            )
            return
        if len(parts) > 2:
            await _notice(request, room_id, _ALLOW_USAGE)
            return
        if len(parts) == 1:
            # No room named at all -- default to wherever this command was
            # typed, but only if that room is already bridged as SOMETHING
            # (see _room_already_bridged_as); an arbitrary, unrelated room
            # silently becoming room-allowed just because an admin typed
            # the command there would be surprising and easy to get wrong.
            if await _room_already_bridged_as(request, room_id) is None:
                await _notice(
                    request, room_id,
                    "This room isn't bridged as anything, so there's no room to default to here -- run "
                    f'"{_COMMAND_PREFIX}allow room <room_id_or_#alias>" naming the room you want to allow.',
                )
                return
            target_room_id = room_id
        else:
            target_room_id, error = await _resolve_room_id_or_alias(request, parts[1].strip())
            if error is not None:
                await _notice(request, room_id, error)
                return
        # Processed either way (per this feature's own design note) --
        # a room grant only does anything once the bot is actually a
        # member of it, but there's no reason to block registering the
        # grant itself if the bot gets invited moments later.
        bot_mxid = _bot_mxid(request.app.state.config)
        try:
            bot_rooms = await request.app.state.synapse.get_joined_rooms(bot_mxid)
        except SynapseError:
            bot_rooms = []
        await repository.add_third_party_allow("room", target_room_id, "shadow", granted_by=sender)
        note = (
            "" if target_room_id in bot_rooms
            else " Note: the bot isn't currently in this room, so this won't take effect until it is."
        )
        await _notice(
            request, room_id,
            f"Allowed any third party to post/react/reply from {target_room_id} (shadow tier, passive "
            f"content only -- commands still need their own mxid/homeserver grant).{note}",
        )
        return

    if len(parts) not in (2, 3):
        await _notice(request, room_id, _ALLOW_USAGE)
        return
    value = parts[1].strip()
    tier = parts[2].lower() if len(parts) == 3 else "shadow"
    if tier not in _ALLOW_TIERS:
        await _notice(request, room_id, f'"{parts[2]}" must be "full", "shadow" or "matrix-only".')
        return

    if rule_type == "mxid":
        if not _MXID_RE.match(value):
            await _notice(request, room_id, f"{value} doesn't look like a valid MXID (e.g. @user:example.org).")
            return
        await repository.add_third_party_allow("mxid", value, tier, granted_by=sender, domain=domain)
        await domains.refresh_grant_domains(repository)
        on = _grant_domain_note(tier, domain)
        await _notice(request, room_id, f"Allowed {value} to use this bridge at {tier} tier.{on}")
        _accept_pending_knocks_later(
            request, room_id, "Accepted {n} already-pending knock(s) of theirs on ghost profiles.", mxid=value
        )
        return

    # homeserver -- confirmation-gated, see _ALLOW_HOMESERVER_WARNING_MARKER.
    if not _HOMESERVER_DOMAIN_RE.match(value):
        await _notice(request, room_id, f"{value} doesn't look like a valid homeserver domain.")
        return
    refusal = _own_homeserver_refusal(request.app.state.config, value)
    if refusal is not None:
        await _notice(request, room_id, refusal)
        return
    if not room_id:  # the widget
        room_id = await request.app.state.repository.get_bot_dm_room(sender) or ""
        if not room_id:
            await _notice(request, "", "Allowing a whole homeserver has to be confirmed in a room, and you have no notifications room: use the command.")
            return
        await _notice(request, "", "Reply to the bot's message in your notifications room to confirm.")
    # Named in the warning (even the primary one) so the confirmation
    # below can recover it, same as the tier.
    on = "" if domain is None else f", with new identities on {domain or domains.primary()}"
    warning = (
        f"⚠️ {_ALLOW_HOMESERVER_WARNING_MARKER} {value} use this bridge at {tier} tier{on} -- that's every "
        "account on a server you don't control, not just people you already trust. This can be "
        f'undone later with "{_COMMAND_PREFIX}disallow homeserver {value}" (though any identity '
        f'already provisioned under it stays around until deleted -- see "{_COMMAND_PREFIX}delete profile").\n\n'
        'Reply to THIS message with "confirm" to go ahead.'
    )
    formatted_warning = (
        f"<p>⚠️ {html.escape(_ALLOW_HOMESERVER_WARNING_MARKER)} <strong>{html.escape(value)}</strong> "
        f"use this bridge at {tier} tier{html.escape(on)} -- that's every account on a server you don't control, "
        "not just people you already trust. "
        f"This can be undone later with \"{_COMMAND_PREFIX}disallow homeserver {html.escape(value)}\" "
        "(though any identity already provisioned under it stays around until deleted).</p>"
        '<p>Reply to THIS message with "confirm" to go ahead.</p>'
    )
    warning_content: dict = {
        "msgtype": "m.text",
        "body": warning,
        "format": "org.matrix.custom.html",
        "formatted_body": formatted_warning,
    }
    relates_to = _command_relates_to_var.get()
    if relates_to:
        warning_content["m.relates_to"] = relates_to
    config = request.app.state.config
    try:
        await request.app.state.synapse.send_message_event(room_id, warning_content, as_user_id=_bot_mxid(config))
    except SynapseError:
        logger.warning("Failed to send allow-homeserver warning to %s", room_id, exc_info=True)


async def maybe_handle_allow_homeserver_confirmation(request: Request, event: dict) -> bool:
    """Returns True if this event was a "confirm" reply to one of our own
    ``;allow homeserver`` warnings (handled, whether or not it actually
    matched one) -- same stateless pattern as ``maybe_handle_delete_confirmation``,
    with one addition: unlike a delete/leave-unfollowed confirmation (which
    only ever act on the CONFIRMER's own identity, so it's safe regardless of
    who sends "confirm"), granting a whole homeserver access is a
    bridge-wide admin action -- so the confirmer's OWN admin status is
    re-checked here too, not just whoever originally ran ``;allow
    homeserver``. Otherwise any non-admin in the same room could confirm
    someone else's pending admin action just by replying "confirm" to it."""
    if event.get("type") != "m.room.message":
        return False
    content = event.get("content") or {}
    if not _is_confirm_reply_body(strip_reply_fallback(content.get("body") or "")):
        return False
    target_event_id = _reply_target_event_id(content)
    if not target_event_id:
        return False

    room_id = event.get("room_id", "")
    sender = event.get("sender", "")
    if not room_id or not sender:
        return False

    config = request.app.state.config
    bot_mxid = _bot_mxid(config)
    try:
        target_event = await request.app.state.synapse.get_event(room_id, target_event_id, as_user_id=bot_mxid, decrypt=True)
    except SynapseError:
        return False
    if not is_own_bot(target_event.get("sender"), config):
        return False
    warning_body = (target_event.get("content") or {}).get("body") or ""
    if _ALLOW_HOMESERVER_WARNING_MARKER not in warning_body:
        return False
    domain_match = _ALLOW_HOMESERVER_DOMAIN_FROM_MARKER_RE.search(warning_body)
    if domain_match is None:
        return False
    homeserver, tier, domain = domain_match.group(1), domain_match.group(2), domain_match.group(3)

    token = _command_relates_to_var.set(_preserve_command_thread(content, event.get("event_id")))
    try:
        if not await _is_matrix_admin(request, sender):
            await _notice(request, room_id, "Only a Matrix server admin can confirm this.")
            return True
        refusal = _own_homeserver_refusal(config, homeserver)
        if refusal is not None:
            await _notice(request, room_id, refusal)
            return True
        if domain is not None:
            domain = domain.lower()
            if not domains.is_ours(domain):
                await _notice(request, room_id, f"{domain} is no longer one of this bridge's domains.")
                return True
            domain = "" if domain == domains.primary() else domain
        repository = request.app.state.repository
        await repository.add_third_party_allow(
            "homeserver", homeserver, tier, granted_by=sender, domain=domain
        )
        await domains.refresh_grant_domains(repository)
        on = _grant_domain_note(tier, domain)
        await _notice(
            request, room_id, f"Allowed every user on {homeserver} to use this bridge at {tier} tier.{on}"
        )
        _accept_pending_knocks_later(
            request,
            room_id,
            "Accepted {n} already-pending knock(s) on ghost profiles from that homeserver.",
            homeserver=homeserver,
        )
    finally:
        _command_relates_to_var.reset(token)
    return True


async def _handle_disallow(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """Admin-only: revoke a third-party access grant. Immediate for all
    three rule types, no confirmation needed -- unlike granting, revoking
    can only narrow access. Never tears down any identity already
    provisioned under the grant (see this feature's design notes) -- it
    just stops being reachable/authoritative going forward.

    For "homeserver"/"room", this deletes the grant row outright -- neither
    has a "banned" tier, absence from the list already means "not
    allowed". For "mxid", this does something DIFFERENT and deliberately
    NOT a deletion: it upserts a persisted ``"banned"`` override for that
    one user (see ``ActorRepository.set_third_party_ban``), so a single
    bad actor can be excluded even while their whole homeserver (or a room
    they happen to be in) stays allowed (more-specific-wins) -- a plain
    delete here would just make them fall back to inheriting whatever else
    applies, which defeats the point of banning them individually in the
    first place."""
    if not await _is_matrix_admin(request, sender):
        await _notice(request, room_id, "Only a Matrix server admin can manage third-party access.")
        return

    parts = argument.strip().split(None, 1)
    if not parts or parts[0].lower() not in _ALLOW_RULE_TYPES:
        await _notice(request, room_id, _DISALLOW_USAGE)
        return
    rule_type = parts[0].lower()
    repository = request.app.state.repository

    if rule_type == "room":
        if len(parts) == 1:
            # Same default-to-current-room reasoning as ;allow room.
            if await _room_already_bridged_as(request, room_id) is None:
                await _notice(
                    request, room_id,
                    "This room isn't bridged as anything, so there's no room to default to here -- run "
                    f'"{_COMMAND_PREFIX}disallow room <room_id_or_#alias>" naming the room.',
                )
                return
            target_room_id = room_id
        else:
            target_room_id, error = await _resolve_room_id_or_alias(request, parts[1].strip())
            if error is not None:
                await _notice(request, room_id, error)
                return
        await repository.remove_third_party_allow("room", target_room_id)
        await _notice(
            request, room_id,
            f"Removed the room grant for {target_room_id}. Any identity already provisioned under it "
            f'stays around until deleted (see "{_COMMAND_PREFIX}allowed" to see current grants).',
        )
        return

    if len(parts) != 2:
        await _notice(request, room_id, _DISALLOW_USAGE)
        return
    value = parts[1].strip()
    if rule_type == "mxid":
        await repository.set_third_party_ban(value, granted_by=sender)
        await domains.refresh_grant_domains(repository)
        await _notice(
            request, room_id,
            f"Banned {value} from this bridge. This overrides any homeserver- or room-level grant for "
            f'them specifically, to lift it, run "{_COMMAND_PREFIX}allow mxid {value} full|shadow|matrix-only" again.',
        )
        return
    await repository.remove_third_party_allow(rule_type, value)
    await domains.refresh_grant_domains(repository)
    await _notice(
        request, room_id,
        f"Removed the {rule_type} grant for {value}. Any identity already provisioned under it stays "
        f'around until deleted (see "{_COMMAND_PREFIX}allowed" to see current grants).',
    )


async def _handle_keys(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """Admin-only: ``;keys unfetched``, ``;keys pinned``, ``;keys unpin <keyId>``
    (see ``bridge.activitypub.pinned_keys``). Pinning takes a whole actor
    document, so it is only in the widget's admin API."""
    if not await _is_matrix_admin(request, sender):
        await _notice(request, room_id, "Only a Matrix server admin can manage actor keys.")
        return
    repository = request.app.state.repository
    words = argument.split()
    action = words[0].lower() if words else ""

    def when(ts: object) -> str:
        if not isinstance(ts, (int, float)):
            return "?"
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    if action == "unfetched":
        entries = await pinned_keys.list_unfetched(repository)
        if not entries:
            await _notice(request, room_id, "No senders with an unfetchable actor key are recorded.")
            return
        lines = [f"Senders whose actor key couldn't be fetched ({len(entries)}, most recent first):", ""]
        for entry in entries[:50]:
            lines.append(
                f"- {entry['key_id']}: {entry['count']}x, last {when(entry['last_seen'])}"
                f" ({entry['last_error'] or 'no detail'})"
            )
        if len(entries) > 50:
            lines.append(f"...and {len(entries) - 50} more (the widget's admin API lists them all).")
        await _notice(request, room_id, "\n".join(lines))
    elif action == "pinned":
        pins = await pinned_keys.list_pins(repository)
        if not pins:
            await _notice(request, room_id, "No actor keys are pinned.")
            return
        lines = [f"Pinned actor keys ({len(pins)}):", ""]
        lines.extend(f"- {pin['key_id']} (actor {pin['actor']}, pinned {when(pin['pinned_at'])})" for pin in pins)
        await _notice(request, room_id, "\n".join(lines))
    elif action == "unpin" and len(words) == 2:
        key_id = words[1]
        removed = await pinned_keys.delete_pin(repository, key_id)
        request.app.state.key_cache.invalidate(key_id)
        if removed:
            logger.info("Actor key %s unpinned by %s.", key_id, sender)
            await _notice(request, room_id, f"Unpinned {key_id}.")
        else:
            await _notice(request, room_id, f"No pinned key for {key_id}.")
    else:
        await _notice(
            request, room_id,
            f'Usage: "{_COMMAND_PREFIX}keys unfetched", "{_COMMAND_PREFIX}keys pinned" or '
            f'"{_COMMAND_PREFIX}keys unpin <keyId>".',
        )


async def _handle_allowed(request: Request, *, sender: str, room_id: str) -> None:
    """Admin-only: list every current third-party access grant, grouped by
    rule type, with each one's tier, plus the current global on/off switch."""
    if not await _is_matrix_admin(request, sender):
        await _notice(request, room_id, "Only a Matrix server admin can view third-party access grants.")
        return

    repository = request.app.state.repository
    grants = await repository.list_third_party_allows()
    switch = "on" if request.app.state.config.bridge.third_party_access else "off"
    if not grants:
        await _notice(
            request, room_id,
            f"No third-party access grants (bridge.third_party_access is {switch}) -- everyone stays local-only.",
        )
        return

    lines = [f"Third-party access is {switch}.", ""]
    for rule_type in _ALLOW_RULE_TYPES:
        matching = [grant for grant in grants if grant.rule_type == rule_type]
        if not matching:
            continue
        lines.append(f"{rule_type}:")
        lines.extend(
            f"- {grant.value}: {grant.tier}{f', on {grant.domain}' if grant.domain else ''} (by {grant.granted_by})"
            for grant in matching
        )
    await _notice(request, room_id, "\n".join(lines))
