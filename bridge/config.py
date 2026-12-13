"""Loader for the bridge's ``config.yaml``.

Parses the YAML file described in ``config.example.yaml`` into typed,
validated dataclasses so the rest of the codebase never touches raw dicts.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml

from bridge import additional_domains
from bridge.additional_domains import AdditionalDomain

DEFAULT_CONFIG_PATH = "config.yaml"
CONFIG_PATH_ENV_VAR = "BRIDGE_CONFIG"

# Default for BridgeSection.reserved_usernames -- applied whenever the
# config file doesn't mention the key at all, so a fresh install is
# protected out of the box rather than needing an operator to know to add
# it. An explicit (even empty) "reserved_usernames:" in config.yaml always
# overrides this rather than merging with it.
DEFAULT_RESERVED_USERNAMES = [
    "admin", "administrator", "root", "support", "staff", "moderator", "mod",
    "help", "security", "abuse", "webmaster", "postmaster", "system",
    "official", "contact", "noreply", "no-reply", "owner",
]


class ConfigError(Exception):
    """Raised when ``config.yaml`` is missing required fields or malformed."""


_MXID = re.compile(r"@[^\s:]+:[^\s:]+(?::\d+)?")


def is_mxid(value: object) -> bool:
    return isinstance(value, str) and bool(_MXID.fullmatch(value))


def _other_bot_users(appservice_raw: dict) -> tuple[str, ...]:
    raw = appservice_raw.get("other_bot_users") or []
    if not isinstance(raw, list):
        raise ConfigError("appservice.other_bot_users must be a list of Matrix user IDs")
    out = []
    for mxid in raw:
        mxid = mxid.strip() if isinstance(mxid, str) else mxid
        if not is_mxid(mxid):
            raise ConfigError(f"appservice.other_bot_users: {mxid!r} is not a Matrix user ID like @bot:example.org")
        out.append(mxid)
    return tuple(dict.fromkeys(out))


@dataclass(frozen=True)
class EncryptionSection:
    """The bot's end-to-end encryption (``bridge.e2ee``): lets it read and
    answer commands in encrypted rooms. Off by default; needs the Postgres
    backend and the homeserver setup described in INSTALL.md."""

    enabled: bool = False
    # Encrypts the bot's keys in the database and derives its cross-signing
    # keys. Never change it once set. Never shown anywhere.
    pickle_key: str | None = field(default=None, repr=False)
    # Name of the bot's device, as other users see it.
    device_display_name: str | None = None


@dataclass(frozen=True)
class BridgeSection:
    domain: str
    public_base_url: str
    listen_host: str = "127.0.0.1"
    listen_port: int = 8090
    # Address Synapse should push AppService transactions to. Defaults to
    # http://{listen_host}:{listen_port} -- i.e. directly, bypassing the public
    # internet/reverse proxy entirely, since that traffic never needs to leave
    # the host (or trusted network) Synapse and the bridge run on. Override
    # this only if Synapse and the bridge are on different hosts and can't
    # reach each other directly.
    internal_base_url: str | None = None
    # Whether a knock on a Remote User Room from a Matrix user on a DIFFERENT
    # homeserver is auto-accepted the way a local user's is (see
    # bridge.membership.maybe_handle_knock). Off by default: mirrored posts
    # are public fediverse content, but who gets auto-admitted into this
    # server's rooms is this server's call -- a federated user can still be
    # invited manually by someone already inside either way.
    accept_federated_knocks: bool = False
    # Whether each user's Fediverse Notifications room is created as a
    # direct message with the bot (true) or as an ordinary private room.
    # Only affects rooms created after the change.
    notifications_room_as_dm: bool = True
    # Default number of posts ``;backfill`` pulls from a remote actor's own
    # outbox (or, run inside a Matrix thread mirroring an AP conversation,
    # from that post's own replies) when no explicit count is given -- see
    # bridge.commands._handle_backfill. Only a Matrix server admin can
    # override this with an explicit argument; anyone else always gets this
    # default.
    backfill_default_count: int = 15
    # Whether to set org.matrix.msc4501.social.profile_room (MSC4133
    # Extensible Profiles) on every ghost, pointing at its Remote User
    # Room -- see bridge.note_mirroring.set_ghost_profile_room. Off by
    # default, matching Synapse's own default for MSC4133 itself: it
    # requires experimental_features.msc4133_enabled: true in
    # homeserver.yaml (confirmed against Synapse's own source, 2026-07-08)
    # -- not set by default even there, so a fresh bridge deployment
    # shouldn't eat a guaranteed-failing request on every ghost
    # registration until the operator has actually opted into MSC4133 on
    # the homeserver side too. Turn on once that's done. Renamed from
    # set_msc4501_profile_room_id 2026-08-15, matching the field's own
    # rename (now a {room_id, via} block, not a bare room-id string).
    set_msc4501_profile_room: bool = False
    # Whether/where to set org.matrix.msc4503.external_handle (MSC4503,
    # "External Protocol Handles") on every ghost -- carrying the actual
    # ActivityPub handle (e.g. "@alice@mastodon.social") a display name and
    # bridge-generated MXID alone can't express. Two independent places it
    # can go, since they have different tradeoffs (see
    # bridge.note_mirroring.set_ghost_external_handle/
    # event_external_handle_content):
    #   - "profile": an MSC4133 profile field on the ghost's own Matrix
    #     account, kept current -- needs the homeserver's own MSC4133
    #     support (same as set_msc4501_profile_room above; not on by
    #     default even there).
    #   - "events": a point-in-time snapshot on every event the ghost
    #     sends -- no such dependency, always safe/additive.
    #   - "both": both of the above.
    #   - "off" (default): neither -- same off-by-default reasoning as
    #     set_msc4501_profile_room, since at least the "profile" half
    #     needs an explicit homeserver opt-in first.
    msc4503_external_handle: str = "off"
    # Whether an inbound Like/EmojiReact whose custom-emoji shortcode
    # resolves to an image (see bridge.custom_emoji.resolve_custom_emoji_image)
    # gets mirrored as a real MSC4027 custom-image reaction -- an m.reaction
    # whose m.relates_to.key is the image's own mxc:// (not the shortcode
    # text) plus a top-level "shortcode" field carrying that text for
    # alt-text/accessibility, matching Element's own shipped implementation
    # (confirmed against its actual source, not just the MSC text: key
    # becomes the mxc:// URI directly, no separate fallback field -- a
    # client with no idea what MSC4027 is just shows the literal mxc://...
    # string as the reaction's "emoji"). Off by default for exactly that
    # reason: unlike set_msc4501_relates_to's purely-additive field, this
    # replaces the one field every client (MSC4027-aware or not) actually
    # renders, so it's a real regression for anyone on a client that
    # doesn't understand it yet -- an operator should turn this on only
    # once they know their users' clients support it.
    msc4027_custom_reactions: bool = False
    # Whether a message the bridge sends as itself but on behalf of a local
    # user's own identity (currently just send_repost's "you reposted"
    # card) carries a real MSC4144 com.beeper.per_message_profile
    # (id/displayname/avatar_url), so it visually reads as the room
    # owner's own action instead of the generic bridge bot. On by default;
    # purely additive, ignored by a client that's never heard of MSC4144.
    msc4144_per_message_profiles: bool = True
    # Formatted names for ghosts whose fediverse name has :shortcode:
    # emoji with images: the displayname (draft MSC4589) and, together
    # with it, the name of a profile room named after them (draft
    # MSC4591). Off by default: an extra write per room the ghost is in.
    use_msc4589_formatted_displayname: bool = False
    # The homeserver can skip copying a profile change into a user's rooms
    # (MSC4069), so a ghost with a formatted name gets one member event per
    # change, not a second to put that name back. Needs homeserver support.
    use_msc4069_inhibit_propagation: bool = False
    # Whether to set org.matrix.msc4501.social.relates_to (rel_type-tagged,
    # same convention as Matrix's own m.relates_to) on every mirrored repost
    # (Announce), quote-post, and cross-posted reply echo -- see
    # bridge.inbox_dispatch's _handle_announce/_handle_create/
    # _echo_reply_in_own_room. On by default: unlike
    # use_msc4501_post_event_type below, this is purely additive content
    # on an ordinary m.room.message event, so a client with no idea what
    # MSC4501 is just ignores the extra field and renders the message
    # exactly as it always has.
    set_msc4501_relates_to: bool = True
    # For a mirrored repost specifically (never a quote-post or reply, which
    # always carry real commentary of their own -- see
    # bridge.inbox_dispatch._build_repost_message's own docstring): whether
    # relates_to asserts content_inline (the mirrored event's own content
    # already IS the reposted post's content, so relates_to.content would
    # just be a second copy of the same thing) instead of duplicating that
    # content into relates_to.content a second time. On by default -- less
    # redundant storage per event. Set to false to duplicate into
    # relates_to.content instead (the original behavior, before
    # content_inline existed), e.g. if some client you care about doesn't
    # yet handle content_inline.
    use_msc4501_content_inline: bool = True
    # Whether a quote-post's TARGET (the post it quotes, when we don't
    # already have a local mirror of it -- see
    # bridge.inbox_dispatch._quoted_post_render) gets actually imported
    # into its own Remote User Room, the same on-demand
    # ghost/room-provisioning bridge.note_mirroring.import_note already
    # does for an untracked reply's root. Doing so is what lets
    # set_msc4501_relates_to above actually populate for a quote of a post
    # nobody here already tracks -- MSC4501 requires a real room_id/event_id
    # to point at, and there's nothing to reference without a local mirror.
    # Unlike a reply's root (unambiguously wanted conversational context),
    # a quote is frequently adversarial ("quote-dunking" someone to mock
    # them, not to amplify them) -- importing it unconditionally means
    # provisioning a room/ghost for a total stranger purely because someone
    # we follow made fun of them.
    #   - "known" (default): only import if the quoted post's author
    #     already has a Remote User Room for some other reason (followed,
    #     replied to, previously imported, ...) -- never provisions a
    #     brand-new room/ghost purely from being quoted.
    #   - "always": import unconditionally, maximizing relates_to coverage.
    #   - "never": the old read-only behavior -- fetch a preview over AP,
    #     never mirror the quoted post, relates_to stays unset.
    quote_import_policy: str = "known"
    # How long (seconds, 0 to 10) a 🔁 reaction's repost waits for the repost
    # or quote record an MSC4501 client sends with it, so one act goes out
    # once. 0 publishes the reaction's repost at once.
    repost_reaction_grace_seconds: float = 3.0
    # Whether to mirror a remote fediverse account's posts (their own new
    # posts, replies, and reposts -- never DMs/Chats, which aren't "posts")
    # using org.matrix.msc4501.social.post as the event TYPE, instead of
    # the ordinary m.room.message every other client already understands.
    # Off by default, and NOT recommended to turn on until Phase 2 of
    # MSC4501's own message-interoperability rollout plan -- unlike
    # set_msc4501_relates_to above, this changes the event's actual type,
    # so a client that has never heard of MSC4501 won't render the event
    # at all (not even as a blank bubble), rather than just ignoring a
    # field it doesn't recognize.
    use_msc4501_post_event_type: bool = False
    # Default join_rule for a Remote User Room (a ghost's mirror of a
    # remote fediverse account) -- "knock" (default) lets anyone locked
    # out (e.g. after a `;replace room`) ask their way back in without an
    # admin, see bridge.membership.maybe_handle_knock. "invite"/"public"
    # are the other supported values. When bridge.backstage_space_enabled
    # is also on, "knock"/"invite" rooms of this type additionally get a
    # space-restriction allow-list layered on top (knock_restricted/
    # restricted) so ghosts can self-join, see bridge.backstage_space.
    ghost_room_join_rule: str = "knock"
    # Same as ghost_room_join_rule, but for a local user's own Profile
    # Room (`;create profile`/`;link profile`/`;replace room`). Separate
    # setting since a local user's own room and a ghost's mirror of a
    # stranger's account are different trust situations -- e.g. an
    # operator might want their own users' profiles knockable but a
    # remote account's mirror invite-only, or vice versa.
    local_profile_room_join_rule: str = "knock"
    # Whether a Remote User Room (including a followed PeerTube channel's --
    # both use this same room type) gets history_visibility: world_readable,
    # letting anyone on THIS homeserver preview its content without joining
    # or knocking first -- e.g. to verify a repost's own social.relates_to
    # block against its actual claimed source, rather than trusting it.
    # Off by default; independent of ghost_room_join_rule above, which
    # still governs whether joining itself needs an invite/knock/nothing.
    # ";refresh" run inside one of these rooms re-syncs its current
    # history_visibility to match this setting, so a later config change
    # converges already-existing rooms too, not just newly-created ones.
    world_readable_remote_rooms: bool = False
    # Master on/off switch for letting ANY user on a different Matrix
    # homeserver interact with this bridge at all. Turning this off never
    # deletes anything -- any third party already allowed or already
    # holding an AP identity just has every outbound action (posts,
    # commands, follows) rejected with a notice that third-party access is
    # currently disabled, until this flips back on. Who specifically is
    # allowed, and whether they get "full" (self-service `;create
    # profile`/`;link profile`, their own Profile Room, DM, Chat) or
    # "shadow" (auto-minted AP identity that always mirrors their live
    # Matrix display name/avatar, no self-service profile commands) or
    # "matrix-only" (room access only, no identity, nothing bridged) access
    # is now a per-user/per-homeserver grant via `;allow`/`;disallow`/
    # `;allowed`, not a deployment-wide mode.
    third_party_access: bool = True
    # Migration-only, not a real setting: the OLD bridge.third_party_access_mode
    # value ("follow_only"/"full"), read straight from the raw YAML if a
    # deployment's config.yaml still has it, purely so the repository's
    # one-time per-grant tier backfill (see PostgresActorRepository._migrate/
    # SqliteActorRepository._migrate) knows whether to default existing
    # third_party_allowlist rows to "full" or "shadow". None if the key is
    # absent (a fresh install, or one that's already removed it). Safe to
    # delete this field entirely once no supported deployment is expected to
    # still carry the old key.
    legacy_third_party_access_mode: str | None = None
    # Matrix polls (MSC3381) have no expiry concept, but Mastodon-family
    # receivers are known to refuse a Question with no endTime at all -- see
    # bridge.activitypub.models.Question.end_time. This bridge synthesizes
    # one at creation time (poll's own published time + this many days)
    # rather than omit the field outright.
    poll_default_duration_days: int = 7
    # The largest video (MB) converted to MP4 before it's published when the
    # fediverse can't play its format (see bridge.converted_video). 0 turns
    # conversion off.
    video_conversion_max_mb: float = 10.0
    # Publish a post its owner made in another network's app, shown in their
    # Profile Room by another bridge's bot with the software.haven.posted_elsewhere
    # marker, here too, as if posted from Matrix.
    posts_from_other_apps: bool = True
    # Keep the like, repost, reply and reaction counts mirrored posts have
    # on their own server, in a hidden event on each (see bridge.post_counts).
    post_counts: bool = True
    # The least time (seconds) between two refreshes of one post's counts.
    post_counts_refresh_seconds: int = 300
    # How often (minutes) Profile Rooms with profile sync on (";sync profile")
    # are checked against their owner's global Matrix profile, which also
    # catches banner changes. 0 turns the poll off.
    profile_sync_interval_minutes: int = 20
    # The m.room.power_levels "invite" level of new Profile Rooms the bridge
    # creates, and of new Remote User Rooms (0-100). 10 matches Haven's
    # "Trusted" members. Existing rooms are brought in line when a person's
    # membership changes there (see bridge.invite_levels).
    profile_room_invite_level: int = 10
    ghost_room_invite_level: int = 10
    # MXIDs treated as bridge admins regardless of their actual Synapse
    # server-admin status (gates the same commands _is_matrix_admin always
    # has -- custom ;backfill counts, managing a Remote User Room that
    # isn't theirs, the full ;delete profile room sweep). Checked BEFORE
    # any live Synapse Admin API query, so listing someone here works
    # whether or not use_synapse_admin_api is even on. A real Synapse
    # server admin NOT listed here still gets bridge-admin rights too, as
    # long as use_synapse_admin_api is on -- this list only ever ADDS
    # admins, it doesn't take the role away from anyone Synapse itself
    # already grants it to.
    admins: list[str] = field(default_factory=list)
    # Whether this bridge is allowed to call Synapse's own Admin API at
    # all (see bridge.synapse_client.SynapseClient's "-- Admin API --"
    # section) -- checking whether an arbitrary OTHER user is a server
    # admin, and enumerating which rooms an arbitrary OTHER user currently
    # belongs to (used by ;delete profile's full room sweep and ;leave
    # unfollowed). Both have no Client-Server API equivalent: AS
    # impersonation only ever covers this bridge's OWN registered
    # namespace (ghosts + the bot), never an arbitrary real human account
    # on someone else's. On by default, matching every deployment of this
    # bridge before this setting existed.
    #
    # Turning this OFF is what makes the bridge able to run against a
    # homeserver that doesn't implement (or won't grant) Synapse's
    # Admin API -- e.g. a non-Synapse homeserver, or a Synapse deployment
    # where the operator doesn't want to hand out an admin token. This
    # path is EXPERIMENTAL: only ever tested against Synapse itself --
    # untested on every other homeserver implementation as of this
    # setting's introduction. Admin-gated status falls back entirely to
    # the `admins` list above
    # (so give it real entries, or nobody gets those commands), and the
    # two room-sweep commands switch to a slower, bridge-wide fallback
    # (see bridge.commands._list_bridge_managed_rooms) that hasn't been
    # exercised against real non-Synapse traffic yet. Spot-test every
    # admin-gated command and watch this bridge's own logs closely after
    # turning this off -- don't just assume it works the same as the
    # Synapse-backed path.
    use_synapse_admin_api: bool = True
    # Master off-switch for the whole bridge_settings DB-override mechanism
    # (see bridge.bridge_settings) -- most settings in this file can also be
    # set from the widget's Admin -> Settings page, with a stored database
    # value always taking priority over this file. On by default. Set to
    # false to lock this deployment to config.yaml-only regardless of who
    # later gets admin access. Existing bridge_settings rows are left
    # untouched (not deleted) and simply ignored while this is off, so
    # flipping it back on resumes exactly where it left off. Always read
    # from the raw, unmerged config object (never the effective one a DB
    # override could have touched), so a stored override can never disable
    # this lockdown itself.
    allow_db_setting_overrides: bool = True
    # Whether Matrix rooms can be turned into PeerTube-compatible video
    # channels at all (;create channel, ;publish, and friends). Off by
    # default: this is a real, substantial behavior change, not a purely
    # additive field a client without the feature just ignores. Every
    # remote view/scrub of a hosted video streams through this bridge's
    # own media proxy straight from Synapse with no caching layer, a much
    # heavier and more sustained bandwidth pattern per view than the
    # images this proxy already serves, so only turn this on once you've
    # weighed that cost for your own deployment.
    peertube_channels_enabled: bool = False
    # How a followed PeerTube channel/account's videos show up as posts:
    # "link" never downloads the video, always a text/thumbnail card
    # linking back to the original instance. "embed" tries to download and
    # re-host the video natively as a real m.video (the same
    # download-and-reupload path an ordinary post's video attachment
    # already goes through), falling back to the same link-card behavior
    # when the file is bigger than follow_video_max_embed_mb. Defaults to
    # "link" for the same "opt-in for anything with a real bandwidth/
    # storage cost" reasoning as peertube_channels_enabled itself.
    follow_video_media_mode: str = "link"
    # Only consulted in "embed" mode -- checked against the video's own
    # declared file size (part of the AP object already, no extra request
    # needed) before ever starting a download.
    follow_video_max_embed_mb: int = 100
    # Whether following a Lemmy community (a Group actor with its own
    # moderators collection) mirrors it as a shared Matrix room, with each
    # remote poster/commenter as their own ghost and real community
    # moderators mapped to Matrix power level 50. Off by default: a real,
    # substantial behavior change, same reasoning as peertube_channels_enabled.
    lemmy_communities_enabled: bool = False
    # Minimum seconds between automatic resyncs of the same mirrored Lemmy
    # community room (re-checking its name/topic/avatar and moderator list)
    # -- a burst of several triggering activities in a row (e.g. a mod
    # editing several settings back to back, or several Add/Remove
    # moderator activities) shouldn't each force their own full re-fetch.
    # ";refresh" always bypasses this and resyncs immediately.
    lemmy_community_resync_min_interval_seconds: int = 60
    # Whether a Matrix room can become a real, federating Lemmy-compatible
    # community HOSTED by this bridge (";create community"/";link
    # community") -- distinct from lemmy_communities_enabled (following/
    # mirroring a REMOTE community): hosting means this bridge is the
    # authoritative home instance, responsible for accepting posts/comments
    # from anyone (local or remote) and re-announcing them to its own
    # followers, a real new fan-out responsibility this bridge doesn't have
    # for anything else. Off by default, same "real, substantial behavior
    # change" reasoning as every other *_enabled flag here.
    lemmy_community_hosting_enabled: bool = False
    # Whether FEP-1b12 Groups are enabled at all: hosting your own
    # (";create group"/";link group") AND following/mirroring a remote one
    # (a flat-chat Group actor -- e.g. Mitra, Friendica, Hubzilla -- NOT a
    # Lemmy community/PeerTube channel, see
    # bridge.group_bridge.is_generic_group_actor) both share this one
    # flag, unlike Lemmy's separate hosting/following flags: hosting and
    # following a Group are the same real, substantial behavior change
    # (this bridge becoming a fan-out point for a flat chat room, in
    # either direction), with no reason so far to turn on one without the
    # other. Off by default, same reasoning as every other *_enabled flag
    # here.
    groups_enabled: bool = False
    # Whether the bridge maintains a single "backstage" Matrix space that
    # every ghost joins once, then points Remote User Room/local Profile
    # Room/Group room/Lemmy community room join_rules at (restricted or
    # knock_restricted) so ghosts can self-join those rooms directly
    # instead of needing an invite every time, see bridge.backstage_space.
    # Off by default. DM/Chat/Notification rooms are never touched by this,
    # regardless of this setting, they stay invite-gated permanently.
    backstage_space_enabled: bool = False
    # How many feed pages, searches, threads and the like one user's widget
    # may ask for each minute. 0: no limit.
    widget_requests_per_minute: int = 120
    # Let users of other homeservers sign in to the widget. Without a grant
    # they can only browse, loading everything from its source.
    widget_other_homeservers: bool = False
    # More domains this bridge serves, each for one homeserver's users
    # (bridge.additional_domains, see bridge.additional_domains).
    additional_domains: tuple[AdditionalDomain, ...] = ()
    # How many instances one user may stay signed in to in the widget.
    max_instance_logins: int = 10
    # Whether a remote actor's reply into a conversation that's ALREADY
    # tracked here also gets an annotated "⤵️ Reply to X's post" copy
    # posted into THEIR OWN Remote User Room (not just threaded into the
    # parent's room); see bridge.inbox_dispatch._echo_reply_in_own_room.
    # A reply whose conversation root had to be freshly imported here for
    # the first time ALWAYS gets this echo regardless of this setting (see
    # that function's own docstring: a separate, long-standing fallback
    # that predates this setting and protects against silently dropping a
    # post that used to be visible as a standalone). This setting only
    # governs the newer, additional case of a reply into a conversation
    # this bridge already knew about one way or another.
    #   "off"      - never.
    #   "followed" (default) - only if the replier already has a Remote
    #                User Room here (i.e. is already followed/known);
    #                never provisions a new room/ghost just for this echo.
    #   "always"   - echo regardless, provisioning a Remote User Room/
    #                ghost for the replier on demand if they don't have
    #                one yet. Can mint a room for every chatty remote
    #                account that ever replies to anything tracked here,
    #                followed or not, so weigh that before turning this on.
    reply_cross_post_mode: str = "followed"
    # Local username (not a full MXID) advertised as this instance's admin
    # contact in the Mastodon-compatible /api/v1/instance document (see
    # bridge.activitypub.instance_api). Directory sites read this to show
    # who runs the instance. Must already be a registered local actor (i.e.
    # has linked a Profile Room). Leave unset to omit contact_account entirely.
    instance_admin_username: str | None = None
    # Whether a Matrix user may own more than one ActivityPub identity, and
    # pick a custom id for one instead of always being stuck with their
    # Matrix localpart (";create profile <id>", ";id", and friends). Off by
    # default: with this off, the bridge behaves exactly as it always has --
    # one identity per Matrix user, username always equal to the localpart,
    # no selection/switching commands exposed at all.
    custom_identities_enabled: bool = False
    # Per-user cap on how many ActivityPub identities they may create once
    # custom_identities_enabled is on. A bridge admin (see bridge.admins /
    # use_synapse_admin_api) is never subject to this cap.
    max_identities_per_user: int = 5
    # Usernames (case-insensitive) nobody may claim for a new identity,
    # PeerTube channel, or Lemmy community -- they share one global
    # username namespace, see _handle_create_profile's own check. Guards
    # against impersonating staff/support-style names regardless of
    # whether anyone has actually registered a same-named Matrix account.
    # This is in ADDITION to an always-on check against real Matrix users'
    # own localparts on this homeserver (not configurable -- see
    # _check_reserved_or_colliding_username). Defaults to
    # DEFAULT_RESERVED_USERNAMES when unset; set to [] to disable entirely.
    reserved_usernames: list[str] = field(default_factory=lambda: list(DEFAULT_RESERVED_USERNAMES))
    # Instance domain(s) whose "whole known network" (federated) timeline
    # feeds the widget's own default Home view -- e.g. ["mastodon.social"],
    # or several merged together by recency. Only instances running
    # Mastodon-API-compatible software (Mastodon, Pleroma/Akkoma, GoToSocial,
    # Sharkey) or Misskey-family software (Misskey, Calckey, Firefish,
    # Iceshrimp) can supply one; this bridge's own AS2-only outbox has no
    # site-wide timeline concept to browse at all. Defaults to just this
    # bridge's own domain if left unset.
    default_timeline_domains: list[str] = field(default_factory=list)
    # The character(s) that start a bot command in chat (";follow ...",
    # ";help", and so on) -- see bridge.commands._COMMAND_PREFIX /
    # bridge.commands.configure_command_prefix, which applies this once at
    # startup. Change this if ";" collides with another bot/bridge sharing
    # the same room (see other_bot_prefixes below for the other half of
    # that same room-sharing scenario: recognizing THEIR prefix, not just
    # picking a different one for yourself).
    command_prefix: str = ";"
    # Other bots'/bridges' own command prefixes (e.g. ["!", "nostr:"]), for
    # a room shared with other bridges (a Bluesky or Nostr bridge, another
    # Matrix bot, ...) on the same homeserver. A message starting with one
    # of these is never federated out as an ordinary post by THIS bridge,
    # even though it's correctly never treated as addressed to this
    # bridge's own bot either (no reply, no attempted command parsing --
    # see bridge.commands.is_foreign_bot_command) -- without this, a
    # command meant for a different bridge would fall straight through
    # this bridge's own "not one of my commands" check and get posted to
    # the fediverse as if it were ordinary content, since this bridge has
    # no way to otherwise recognize another bot's own keyword vocabulary.
    # Empty (the default) if this room isn't shared with anything else.
    other_bot_prefixes: list[str] = field(default_factory=list)
    # Regex patterns matching OTHER bridges' own ghost/bot mxid namespaces
    # sharing a room with this one (e.g. "@bsky_.*:yourdomain" for a
    # Bluesky bridge's ghosts, "@nostr:yourdomain" for its bot) -- each
    # matched with a full match, not a search, so write a pattern that
    # describes the ENTIRE mxid. Lets this bridge recognize that a
    # message/reaction/vote/membership-event came from an ENTITY THAT CAN
    # NEVER ACT ON A REPLY (a puppet account, not a real human), so it's
    # never mistaken for "a genuine local Matrix user who just hasn't
    # linked a profile yet" -- without this, every post/reaction/vote from
    # another bridge's ghost in a shared room would spam a "link a profile
    # first" notice that ghost obviously can't do anything about. Distinct
    # from other_bot_prefixes above (command-prefix recognition): this is
    # about recognizing GHOSTS, not commands. Matches the same convention
    # already used for this by the sibling Bluesky/Nostr bridges sharing
    # this same homeserver, for exactly the same reason. Empty (the
    # default) if this room isn't shared with anything else.
    other_bridge_users: list[str] = field(default_factory=list)
    # The bot's end-to-end encryption, see EncryptionSection.
    encryption: EncryptionSection = field(default_factory=EncryptionSection)

    def resolved_internal_base_url(self) -> str:
        return self.internal_base_url or f"http://{self.listen_host}:{self.listen_port}"


@dataclass(frozen=True)
class SynapseSection:
    base_url: str
    server_name: str
    # Required (see load_config's own validation) only when
    # bridge.use_synapse_admin_api is on -- the two features it gates
    # (bridge.BridgeSection.use_synapse_admin_api's own docstring has the
    # full list) are the only things in this whole codebase that ever use
    # it. Optional here, not just defaulted, so a config that omits it
    # entirely reads as a deliberate choice rather than an accident this
    # dataclass papers over.
    admin_token: str | None = None


@dataclass(frozen=True)
class AppserviceSection:
    registration_path: str
    id: str
    hs_token: str
    as_token: str
    user_prefix: str = "ap_"
    bot_localpart: str = "bridgebot"
    # Optional display name / avatar for the bot's own Matrix profile,
    # applied idempotently at startup and again immediately whenever either
    # changes -- including live via the widget's Admin -> Settings page/API
    # (see bridge.bridge_settings), not just a config.yaml edit + restart.
    # Leave unset to not manage either; unsetting never clears an existing
    # value on the bot's profile, it just stops updating it.
    bot_display_name: str | None = None
    # An mxc:// URI -- upload an image with any Matrix client (or reuse one
    # already on your server) and use its mxc:// URI here.
    bot_avatar_mxc: str | None = None
    # Exact MXIDs of sibling bridges' bots sharing rooms with this one. They
    # count as other bridges' users, and in a Profile Room this bridge runs,
    # one its owner invited is given the power to set the room's profile.
    other_bot_users: tuple[str, ...] = ()


@dataclass(frozen=True)
class PostgresSection:
    """Connection details for ``storage.backend: postgresql``.

    Either ``dsn`` (a full ``postgresql://user:pass@host:port/dbname``
    connection string) or the discrete fields below may be given -- ``dsn``
    wins if both are present. The discrete form exists mainly so a secret
    password doesn't have to be hand-assembled into a URL-escaped DSN string
    in the config file.
    """

    dsn: str | None = None
    host: str = "localhost"
    port: int = 5432
    database: str = "matrix_appservice_activitypub"
    user: str = "matrix_appservice_activitypub"
    password: str = ""
    min_pool_size: int = 1
    max_pool_size: int = 10

    def resolved_dsn(self) -> str:
        if self.dsn:
            return self.dsn
        return (
            f"postgresql://{quote(self.user, safe='')}:{quote(self.password, safe='')}"
            f"@{self.host}:{self.port}/{quote(self.database, safe='')}"
        )


@dataclass(frozen=True)
class StorageSection:
    # "sqlite" (default -- a single file under data_dir) or "postgresql".
    backend: str = "sqlite"
    data_dir: str = "./data"
    postgres: PostgresSection = field(default_factory=PostgresSection)


@dataclass(frozen=True)
class FederationSection:
    request_timeout: float = 15.0
    actor_key_cache_ttl: int = 3600
    max_clock_skew: int = 3600
    # How far in the past a mirrored post's own "published" time is trusted
    # for Matrix "timestamp massaging" (bridge.note_mirroring.resolve_event_ts)
    # before falling back to "now" instead. This is NOT primarily about
    # trusting the remote server -- it's a safety margin against Synapse's
    # own retention.default_policy.max_lifetime (if the homeserver has one
    # configured): confirmed live that a custom origin_server_ts older than
    # that policy's max_lifetime is silently accepted (200 OK, a real
    # event_id) but then never actually reachable -- not via a later GET,
    # not via /messages, nothing -- effectively a silent post-drop, which is
    # a strictly worse outcome than just showing "now" as this bridge has
    # always done. There is no Client-Server API to discover a homeserver's
    # own retention policy, so this must be set (comfortably below) it by
    # hand if one is configured; leave generous (or raise) if the homeserver
    # has no retention policy limiting history at all.
    max_backdate_days: int = 730
    # Let outbound requests reach private, loopback and link-local addresses
    # (see bridge.safe_network).
    allow_private_addresses: bool = False
    # The largest image, video or other file downloaded, in MB.
    max_media_mb: int = 200


@dataclass(frozen=True)
class LoggingSection:
    level: str = "INFO"


@dataclass(frozen=True)
class EncryptedMediaSection:
    """Encrypted attachments shared with the sibling bridges on this server
    (see ``bridge.shared_encrypted_media``). ``bridges``: their bot MXIDs,
    this one included, in the order they ask the sender to confirm. Empty:
    this bridge asks on its own, as it always has."""

    bridges: tuple[str, ...] = ()
    wait_seconds: float = 5.0


@dataclass(frozen=True)
class BridgeConfig:
    bridge: BridgeSection
    synapse: SynapseSection
    appservice: AppserviceSection
    storage: StorageSection
    federation: FederationSection
    logging: LoggingSection
    encrypted_media: EncryptedMediaSection = EncryptedMediaSection()


def _require(section: dict[str, Any], key: str, section_name: str) -> Any:
    if key not in section or section[key] in (None, ""):
        raise ConfigError(f"Missing required config field: {section_name}.{key}")
    return section[key]


def _additional_domains(bridge_raw: dict[str, Any], primary_domain: str, primary_base_url: str) -> tuple[AdditionalDomain, ...]:
    try:
        return additional_domains.parse(
            bridge_raw.get("additional_domains"), primary_domain=str(primary_domain), primary_base_url=str(primary_base_url),
        )
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def _encryption_section(bridge_raw: dict[str, Any]) -> EncryptionSection:
    raw = bridge_raw.get("encryption") or {}
    if not isinstance(raw, dict):
        raise ConfigError("bridge.encryption must be a mapping (enabled, pickle_key, device_display_name).")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ConfigError(f"bridge.encryption.enabled must be true or false, got {enabled!r}")
    pickle_key = raw.get("pickle_key") or None
    if enabled and not pickle_key:
        raise ConfigError("bridge.encryption.pickle_key is required when bridge.encryption.enabled is true.")
    return EncryptionSection(
        enabled=enabled,
        pickle_key=str(pickle_key) if pickle_key else None,
        device_display_name=raw.get("device_display_name") or None,
    )



def _video_conversion_max_mb(raw) -> float:
    """``bridge.video_conversion_max_mb``: null or blank turns it off, like 0."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return 0.0
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError("bridge.video_conversion_max_mb must be a number of MB (0 turns it off)") from exc
    if value < 0:
        raise ConfigError("bridge.video_conversion_max_mb can't be negative")
    return value

def _invite_level(bridge_raw: dict[str, Any], key: str) -> int:
    """``bridge.profile_room_invite_level``/``bridge.ghost_room_invite_level``:
    a power level from 0 to 100, default 10."""
    raw = bridge_raw.get(key, 10)
    if isinstance(raw, bool) or not isinstance(raw, int) or not 0 <= raw <= 100:
        raise ConfigError(f"bridge.{key} must be a whole number from 0 to 100, got {raw!r}")
    return raw


def load_config(path: str | os.PathLike[str] | None = None) -> BridgeConfig:
    """Load and validate ``config.yaml``.

    Resolution order for the path: explicit ``path`` argument, then the
    ``BRIDGE_CONFIG`` environment variable, then ``./config.yaml``.
    """
    resolved = Path(path or os.environ.get(CONFIG_PATH_ENV_VAR, DEFAULT_CONFIG_PATH))
    if not resolved.is_file():
        raise ConfigError(
            f"Config file not found at {resolved}. Copy config.example.yaml to "
            f"{DEFAULT_CONFIG_PATH} and fill in your values."
        )

    with resolved.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    if not isinstance(raw, dict):
        raise ConfigError(f"{resolved} must contain a YAML mapping at the top level")

    try:
        bridge_raw = raw["bridge"]
        synapse_raw = raw["synapse"]
        appservice_raw = raw["appservice"]
    except KeyError as exc:
        raise ConfigError(f"Missing required top-level config section: {exc}") from exc

    internal_base_url = bridge_raw.get("internal_base_url")
    quote_import_policy = bridge_raw.get("quote_import_policy", "known")
    if quote_import_policy not in ("always", "known", "never"):
        raise ConfigError(
            f"bridge.quote_import_policy must be 'always', 'known', or 'never', got {quote_import_policy!r}"
        )
    _valid_join_rules = ("public", "invite", "knock")
    ghost_room_join_rule = bridge_raw.get("ghost_room_join_rule", "knock")
    if ghost_room_join_rule not in _valid_join_rules:
        raise ConfigError(
            f"bridge.ghost_room_join_rule must be one of {_valid_join_rules}, got {ghost_room_join_rule!r}"
        )
    local_profile_room_join_rule = bridge_raw.get("local_profile_room_join_rule", "knock")
    if local_profile_room_join_rule not in _valid_join_rules:
        raise ConfigError(
            f"bridge.local_profile_room_join_rule must be one of {_valid_join_rules}, "
            f"got {local_profile_room_join_rule!r}"
        )
    msc4503_external_handle = bridge_raw.get("msc4503_external_handle", "off")
    if msc4503_external_handle not in ("off", "profile", "events", "both"):
        raise ConfigError(
            "bridge.msc4503_external_handle must be one of 'off', 'profile', 'events', 'both', "
            f"got {msc4503_external_handle!r}"
        )
    follow_video_media_mode = bridge_raw.get("follow_video_media_mode", "link")
    if follow_video_media_mode not in ("link", "embed"):
        raise ConfigError(
            f"bridge.follow_video_media_mode must be 'link' or 'embed', got {follow_video_media_mode!r}"
        )
    reply_cross_post_mode = bridge_raw.get("reply_cross_post_mode", "followed")
    if reply_cross_post_mode not in ("off", "followed", "always"):
        raise ConfigError(
            "bridge.reply_cross_post_mode must be one of 'off', 'followed', 'always', "
            f"got {reply_cross_post_mode!r}"
        )
    command_prefix = bridge_raw.get("command_prefix", ";")
    if not command_prefix:
        raise ConfigError("bridge.command_prefix cannot be empty -- it would match every message.")
    # Blank/whitespace-only entries are dropped rather than rejected outright --
    # harmless either way, no reason to make a stray trailing comma in a YAML
    # list a hard startup failure.
    other_bot_prefixes = [p for p in (bridge_raw.get("other_bot_prefixes") or []) if p and p.strip()]
    other_bridge_users = [p for p in (bridge_raw.get("other_bridge_users") or []) if p and p.strip()]
    for pattern in other_bridge_users:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ConfigError(f"bridge.other_bridge_users entry {pattern!r} isn't a valid regex: {exc}") from exc
    notifications_room_as_dm = bridge_raw.get("notifications_room_as_dm", True)
    if not isinstance(notifications_room_as_dm, bool):
        raise ConfigError(
            f"bridge.notifications_room_as_dm must be true or false, got {notifications_room_as_dm!r}"
        )
    bridge_section = BridgeSection(
        domain=_require(bridge_raw, "domain", "bridge"),
        public_base_url=_require(bridge_raw, "public_base_url", "bridge").rstrip("/"),
        listen_host=bridge_raw.get("listen_host", "127.0.0.1"),
        listen_port=int(bridge_raw.get("listen_port", 8090)),
        internal_base_url=internal_base_url.rstrip("/") if internal_base_url else None,
        accept_federated_knocks=bool(bridge_raw.get("accept_federated_knocks", False)),
        notifications_room_as_dm=notifications_room_as_dm,
        backfill_default_count=int(bridge_raw.get("backfill_default_count", 15)),
        set_msc4501_profile_room=bool(bridge_raw.get("set_msc4501_profile_room", False)),
        msc4503_external_handle=msc4503_external_handle,
        msc4027_custom_reactions=bool(bridge_raw.get("msc4027_custom_reactions", False)),
        msc4144_per_message_profiles=bool(bridge_raw.get("msc4144_per_message_profiles", True)),
        use_msc4589_formatted_displayname=bool(bridge_raw.get("use_msc4589_formatted_displayname", False)),
        use_msc4069_inhibit_propagation=bool(bridge_raw.get("use_msc4069_inhibit_propagation", False)),
        set_msc4501_relates_to=bool(bridge_raw.get("set_msc4501_relates_to", True)),
        use_msc4501_content_inline=bool(bridge_raw.get("use_msc4501_content_inline", True)),
        quote_import_policy=quote_import_policy,
        repost_reaction_grace_seconds=min(max(float(bridge_raw.get("repost_reaction_grace_seconds", 3.0)), 0.0), 10.0),
        use_msc4501_post_event_type=bool(bridge_raw.get("use_msc4501_post_event_type", False)),
        ghost_room_join_rule=ghost_room_join_rule,
        local_profile_room_join_rule=local_profile_room_join_rule,
        world_readable_remote_rooms=bool(bridge_raw.get("world_readable_remote_rooms", False)),
        third_party_access=bool(bridge_raw.get("third_party_access", True)),
        legacy_third_party_access_mode=bridge_raw.get("third_party_access_mode"),
        poll_default_duration_days=int(bridge_raw.get("poll_default_duration_days", 7)),
        video_conversion_max_mb=_video_conversion_max_mb(bridge_raw.get("video_conversion_max_mb", 10)),
        posts_from_other_apps=bool(bridge_raw.get("posts_from_other_apps", True)),
        post_counts=bool(bridge_raw.get("post_counts", True)),
        post_counts_refresh_seconds=max(0, int(bridge_raw.get("post_counts_refresh_seconds", 300))),
        profile_sync_interval_minutes=max(0, int(bridge_raw.get("profile_sync_interval_minutes", 20))),
        profile_room_invite_level=_invite_level(bridge_raw, "profile_room_invite_level"),
        ghost_room_invite_level=_invite_level(bridge_raw, "ghost_room_invite_level"),
        admins=list(bridge_raw.get("admins", []) or []),
        use_synapse_admin_api=bool(bridge_raw.get("use_synapse_admin_api", True)),
        peertube_channels_enabled=bool(bridge_raw.get("peertube_channels_enabled", False)),
        follow_video_media_mode=follow_video_media_mode,
        follow_video_max_embed_mb=int(bridge_raw.get("follow_video_max_embed_mb", 100)),
        reply_cross_post_mode=reply_cross_post_mode,
        instance_admin_username=bridge_raw.get("instance_admin_username") or None,
        lemmy_communities_enabled=bool(bridge_raw.get("lemmy_communities_enabled", False)),
        lemmy_community_resync_min_interval_seconds=int(
            bridge_raw.get("lemmy_community_resync_min_interval_seconds", 60)
        ),
        lemmy_community_hosting_enabled=bool(bridge_raw.get("lemmy_community_hosting_enabled", False)),
        groups_enabled=bool(bridge_raw.get("groups_enabled", False)),
        backstage_space_enabled=bool(bridge_raw.get("backstage_space_enabled", False)),
        widget_requests_per_minute=int(bridge_raw.get("widget_requests_per_minute", 120)),
        widget_other_homeservers=bool(bridge_raw.get("widget_other_homeservers", False)),
        additional_domains=_additional_domains(bridge_raw, bridge_raw.get("domain") or "", _require(bridge_raw, "public_base_url", "bridge")),
        max_instance_logins=int(bridge_raw.get("max_instance_logins", 10)),
        custom_identities_enabled=bool(bridge_raw.get("custom_identities_enabled", False)),
        max_identities_per_user=int(bridge_raw.get("max_identities_per_user", 5)),
        reserved_usernames=[
            u.strip().lower()
            for u in (bridge_raw["reserved_usernames"] if "reserved_usernames" in bridge_raw else DEFAULT_RESERVED_USERNAMES)
            or []
            if u and u.strip()
        ],
        default_timeline_domains=[d for d in (bridge_raw.get("default_timeline_domains") or []) if d and d.strip()],
        command_prefix=command_prefix,
        other_bot_prefixes=other_bot_prefixes,
        other_bridge_users=other_bridge_users,
        encryption=_encryption_section(bridge_raw),
    )

    synapse_section = SynapseSection(
        base_url=_require(synapse_raw, "base_url", "synapse").rstrip("/"),
        server_name=_require(synapse_raw, "server_name", "synapse"),
        admin_token=synapse_raw.get("admin_token") or None,
    )
    if bridge_section.use_synapse_admin_api and not synapse_section.admin_token:
        raise ConfigError(
            "synapse.admin_token is required when bridge.use_synapse_admin_api is on (the default) -- "
            "either set it, or explicitly turn bridge.use_synapse_admin_api off (see its own docstring "
            "in bridge/config.py for what that trades away)."
        )

    appservice_section = AppserviceSection(
        registration_path=_require(appservice_raw, "registration_path", "appservice"),
        id=_require(appservice_raw, "id", "appservice"),
        hs_token=_require(appservice_raw, "hs_token", "appservice"),
        as_token=_require(appservice_raw, "as_token", "appservice"),
        user_prefix=appservice_raw.get("user_prefix", "ap_"),
        bot_localpart=appservice_raw.get("bot_localpart", "bridgebot"),
        bot_display_name=appservice_raw.get("bot_display_name"),
        bot_avatar_mxc=appservice_raw.get("bot_avatar_mxc"),
        other_bot_users=_other_bot_users(appservice_raw),
    )

    storage_raw = raw.get("storage", {}) or {}
    backend = storage_raw.get("backend", "sqlite")
    if backend not in ("sqlite", "postgresql"):
        raise ConfigError(f"storage.backend must be 'sqlite' or 'postgresql', got {backend!r}")
    postgres_raw = storage_raw.get("postgres", {}) or {}
    postgres_section = PostgresSection(
        dsn=postgres_raw.get("dsn"),
        host=postgres_raw.get("host", "localhost"),
        port=int(postgres_raw.get("port", 5432)),
        database=postgres_raw.get("database", "matrix_appservice_activitypub"),
        user=postgres_raw.get("user", "matrix_appservice_activitypub"),
        password=postgres_raw.get("password", ""),
        min_pool_size=int(postgres_raw.get("min_pool_size", 1)),
        max_pool_size=int(postgres_raw.get("max_pool_size", 10)),
    )
    storage_section = StorageSection(
        backend=backend,
        data_dir=storage_raw.get("data_dir", "./data"),
        postgres=postgres_section,
    )
    if bridge_section.encryption.enabled and backend != "postgresql":
        raise ConfigError(
            "bridge.encryption needs the Postgres storage backend (storage.backend: postgresql); "
            "turn encryption off or switch backends."
        )

    federation_raw = raw.get("federation", {}) or {}
    federation_section = FederationSection(
        request_timeout=float(federation_raw.get("request_timeout", 15.0)),
        actor_key_cache_ttl=int(federation_raw.get("actor_key_cache_ttl", 3600)),
        max_clock_skew=int(federation_raw.get("max_clock_skew", 3600)),
        max_backdate_days=int(federation_raw.get("max_backdate_days", 730)),
        allow_private_addresses=bool(federation_raw.get("allow_private_addresses", False)),
        max_media_mb=int(federation_raw.get("max_media_mb", 200)),
    )

    logging_raw = raw.get("logging", {}) or {}
    logging_section = LoggingSection(level=logging_raw.get("level", "INFO"))

    encrypted_raw = raw.get("encrypted_media", {}) or {}
    shared_bridges = encrypted_raw.get("bridges") or []
    if not isinstance(shared_bridges, list) or not all(
        isinstance(b, str) and b.startswith("@") and ":" in b for b in shared_bridges
    ):
        raise ConfigError('encrypted_media.bridges must be a list of bot MXIDs (e.g. "@fediverse:example.org")')
    wait_seconds = float(encrypted_raw.get("wait_seconds", 5))
    if not 0 <= wait_seconds <= 60:
        raise ConfigError("encrypted_media.wait_seconds must be between 0 and 60")
    encrypted_media_section = EncryptedMediaSection(bridges=tuple(shared_bridges), wait_seconds=wait_seconds)

    loaded = BridgeConfig(
        bridge=bridge_section,
        synapse=synapse_section,
        appservice=appservice_section,
        storage=storage_section,
        federation=federation_section,
        logging=logging_section,
        encrypted_media=encrypted_media_section,
    )
    # Anything that loads the config (the bridge, a one-off script) gets
    # local actors' URLs and handles on their own domains (bridge.domains).
    from bridge import domains as actor_domains

    actor_domains.configure(loaded)
    return loaded
