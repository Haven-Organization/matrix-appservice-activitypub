"""Repository abstraction over actor/follower/federation bookkeeping.

Per the project's data-sovereignty constraint, the bridge does not keep a
separate database of posts -- those live in Matrix rooms. It does, however,
need to answer cheap, frequent questions ("does this username exist as a
linked profile?", "who follows them?", "what Matrix event mirrors this
fediverse post?") without round-tripping to the Matrix Client-Server API on
every ActivityPub request.

``ActorRepository`` is the seam: two durable implementations share this same
protocol, selected via ``storage.backend`` (see ``bridge.config.StorageSection``
and ``bridge.server._create_repository``) --
``bridge.sqlite_repository.SqliteActorRepository`` (the default) persists
everything to a sqlite file under ``storage.data_dir``, and
``bridge.postgres_repository.PostgresActorRepository`` to a Postgres database
instead, for a deployment that would rather not manage a separate sqlite
file. Either way linked profiles, follows, ghost/room mappings, and the
post/event map all survive a restart. ``InMemoryActorRepository`` here is a
third, process-local implementation of the same protocol kept for tests and
quick local runs; it is **not durable**.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Protocol


@dataclass(frozen=True)
class ActorRecord:
    """Everything the ActivityPub layer needs to know about a local actor.

    A local actor is either a Matrix user's linked "Profile Room" (``room_id``
    is that room, ``matrix_user_id`` its owner) or the bridge's own
    persistent service actor used for inbound following (``room_id`` is
    empty -- it isn't tied to any single room). ``private_key_pem`` is
    present because the bridge controls this actor and must sign outgoing
    activities on its behalf.
    """

    username: str
    matrix_user_id: str
    room_id: str
    public_key_pem: str
    private_key_pem: str
    display_name: str = ""
    summary: str = ""
    icon_url: str | None = None
    banner_url: str | None = None
    # True for an actor whose owning Matrix user is on a DIFFERENT
    # homeserver than this bridge's own. Never set for a local user or the
    # bridge's own service actor. This is the ONLY per-identity state this
    # feature stores -- deliberately NOT a "current tier" (full/shadow),
    # which is always computed live from this flag + whether room_id is set
    # + the CURRENT third-party allow-list grant for this mxid/homeserver
    # (see bridge.shadow_identity.effective_identity_tier), never cached, so
    # an admin changing a grant or the global bridge.third_party_access
    # switch never requires migrating or mutating any existing record.
    is_third_party: bool = False
    # ISO-8601 UTC timestamp, stamped once at insert time by the repository
    # implementation (never by a caller) and never changed afterward, even
    # by a later re-registration (room replace, display-field edit, unlink).
    # Exists solely to give multiple identities owned by the same
    # ``matrix_user_id`` a stable creation order -- see
    # ``ActorRepository.list_local_actors_by_matrix_id`` and the ``;id list``
    # command's numbering (bridge.commands). Empty string for any row
    # written before this field existed and never since re-registered;
    # callers that need a real ordering should treat an empty value as
    # "oldest" (sorts first) rather than erroring.
    created_at: str = ""


@dataclass(frozen=True)
class PeerTubeChannelRecord:
    """A PeerTube-compatible video channel: a ``Group``-typed ActivityPub
    actor owned by a local Profile, with its own Matrix room, own RSA
    keypair, and own ActivityPub identity (see ``bridge.commands``'s
    ``;create channel``).

    Named with the ``PeerTube`` prefix (unlike most record types here)
    specifically to avoid colliding with this codebase's existing,
    unrelated ``ChannelRoom``/``GuildChannel`` (Shoot's own guild-channel
    feature); "channel" alone is already a loaded, ambiguous term here.

    Deliberately its own record/table rather than a reuse of
    ``ActorRecord``: a channel's identity is keyed by its own username
    exactly like a profile's, but its "owner" is another local actor's
    ``username``, not a ``matrix_user_id`` directly, and one profile can
    own several channels; ``ActorRecord.matrix_user_id`` is uniquely
    1:1 with a single profile, which a channel's owner relationship
    doesn't fit without loosening that constraint on a table everything
    else already depends on.
    """

    username: str
    owner_username: str
    room_id: str
    public_key_pem: str
    private_key_pem: str
    display_name: str = ""
    summary: str = ""
    icon_url: str | None = None
    banner_url: str | None = None


@dataclass(frozen=True)
class LemmyCommunityRecord:
    """A real, federating Lemmy-compatible community HOSTED by this bridge
    (see ``bridge.commands``'s ``;create community``/``;link community``) --
    this bridge is the authoritative home instance for it, unlike
    ``LemmyCommunityRoom`` (``bridge.repository``), which mirrors a REMOTE
    community we don't own. Same ``Group``-typed-actor-with-its-own-keypair
    shape as ``PeerTubeChannelRecord``, and for the same reason gets its own
    table rather than reusing ``ActorRecord`` -- ``owner_username`` here
    names the CREATOR (the first moderator, for bookkeeping, e.g. who ";link
    community"/room-settings commands trust by default) not a single
    all-powerful owner; Lemmy communities have no such role, see
    ``moderator_actor_ids`` below.

    ``moderator_actor_ids`` is the real, authoritative moderator list for
    this community (AP actor ids -- a moderator can be any fediverse user,
    local or remote, exactly like a real Lemmy community's own mod list is
    never Matrix-account-only) -- unlike the read-only mirror of a REMOTE
    community's moderators collection (``LemmyCommunityRoom`` has no
    equivalent field: it only ever reads, never writes, someone else's real
    list), a grant/revoke here is a genuine authoritative change this
    bridge itself must persist and announce out to followers. Stored as a
    plain tuple rather than a join table: realistically never more than a
    handful of entries, and every other list-shaped field in this bridge
    (``tags``, etc.) already goes through the same plain-serialized-column
    treatment rather than a relational one.
    """

    username: str
    owner_username: str
    room_id: str
    public_key_pem: str
    private_key_pem: str
    display_name: str = ""
    summary: str = ""
    icon_url: str | None = None
    banner_url: str | None = None
    moderator_actor_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class GroupRecord:
    """A real, federating FEP-1b12 ``Group`` HOSTED by this bridge (see
    ``bridge.commands``'s ``;create group``/``;link group``) -- a plain
    chat room mirrored out as a flat-``Note`` Group actor, this bridge
    being its authoritative home. Same ``Group``-typed-actor-with-its-own-
    keypair shape as ``PeerTubeChannelRecord``/``LemmyCommunityRecord``
    (and shares their global username namespace), but structurally closer
    to ``PeerTubeChannelRecord``: FEP-1b12 itself defines no moderator-
    collection concept, so there's no ``moderator_actor_ids`` equivalent --
    ``owner_username`` here is bookkeeping (the creator) only, since (like
    a community, unlike a channel) any room member with a linked profile
    can post, not just the owner. Its room gets the MSC4501 group room
    type, like a ``LemmyCommunityRecord``'s (see ``bridge.group_bridge``'s
    own module docstring)."""

    username: str
    owner_username: str
    room_id: str
    public_key_pem: str
    private_key_pem: str
    display_name: str = ""
    summary: str = ""
    icon_url: str | None = None
    banner_url: str | None = None


@dataclass(frozen=True)
class ThirdPartyAllowRecord:
    """One admin-granted allowlist entry letting a user/homeserver/room on a
    DIFFERENT Matrix homeserver use the bridge (see the ";allow"/";disallow"/
    ";allowed" commands and ``ActorRecord.is_third_party``).

    ``rule_type`` is ``"mxid"`` (an exact ``@user:server``), ``"homeserver"``
    (any user on this domain), or ``"room"`` (any third party, from ANY
    homeserver, whose event arrives from this specific already-bridged
    room -- membership is never separately queried, "the bot received this
    event from this room" IS the check). A ``room`` grant covers ONLY
    passive content federated out of that room (posts, reactions, replies)
    -- it deliberately does NOT satisfy the command-dispatch gate
    (``bridge.commands.maybe_handle_command``), so a room-allowed third
    party still can't run ``;follow`` or anything else there without an
    ``mxid``/``homeserver`` grant of their own; ``;follow`` in particular
    would hand them a signed `Follow` under this bridge's own reputation
    and continue into a brand new Remote User Room this one room's grant
    was never meant to cover.

    ``tier`` is ``"full"``, ``"shadow"`` or ``"matrix-only"`` (room access
    only, no bridge identity, nothing bridged out: see
    ``bridge.shadow_identity.MATRIX_ONLY``) for ``mxid``/``homeserver`` rows,
    or ``"banned"`` -- ``mxid`` rows only -- an explicit, persisted override
    that blocks this one user outright regardless of what their homeserver
    OR the current room is granted. A ``room`` row is always ``"shadow"``
    (there's no way to self-provision a full profile "by virtue of a
    room"), and the room-level grant is evaluated per-ACTION against
    whichever room that action is actually happening in, never cached on
    the identity -- getting a shadow identity via one allowed room grants
    nothing in any other room. Precedence, most to least specific: a
    ``mxid`` row (any tier, including ``banned``) always wins outright;
    else a ``homeserver`` row; else, ONLY for actions that consult it at
    all (not command dispatch), a ``room`` row for the room the action is
    in. See ``ActorRepository.resolve_third_party_tier``. ``granted_by``/
    ``granted_at`` are audit-trail only, never read for any permission
    decision.

    ``domain`` (``mxid``/``homeserver`` rows only) is the bridge domain
    (``bridge.domain`` or one of ``bridge.additional_domains``) the granted
    user's NEW identities are created on; ``None`` means the primary
    domain. See ``bridge.domains.user_domain`` for the precedence.
    """

    rule_type: str
    value: str
    tier: str
    granted_by: str
    granted_at: str
    domain: str | None = None


@dataclass(frozen=True)
class InstanceLoginRecord:
    """One bridge user's login to a remote Mastodon-API-compatible
    instance, used by the widget's Browse feature to view timelines/
    profiles that instance requires authentication for (see
    ``bridge/instance_auth.py``).

    Keyed by ``(matrix_user_id, instance_domain)`` -- a bridge user can be
    logged into any number of different instances, one login each. Looking
    this up by the bridge's own ``matrix_user_id`` (rather than a browser
    cookie) is deliberate: it's already how every widget session resolves
    identity (``_session_user``'s OpenID-verified Matrix session), so a
    login done once is available from any device/browser the user opens
    the widget from, not just the one that completed the OAuth flow.

    ``auth_method`` is ``"oauth"`` or ``"password"`` (the password grant --
    offered as a fallback since several instances still support it, but
    OAuth is steered towards first wherever available). ``refresh_token``/
    ``expires_at`` are ``None`` when the instance issued a non-expiring
    token (the common case for Mastodon's own authorization-code grant).
    Tokens are stored in plaintext, consistent with this repository's
    existing handling of ``ActorRecord.private_key_pem`` -- the database
    file/connection's own access control is the trust boundary here, not a
    separate application-level encryption layer.
    """

    matrix_user_id: str
    instance_domain: str
    auth_method: str
    access_token: str
    refresh_token: str | None
    token_type: str
    scope: str
    account_handle: str
    expires_at: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class RemoteActorRoom:
    """Maps a remote (fediverse) actor to the Matrix "Remote User Room" mirroring them.

    ``display_name``/``icon_url``/``banner_url`` mirror the actor's AP-side
    name, avatar, and banner (``image``) as of the last sync, so an inbound
    ``Update`` activity can tell whether any of them actually changed
    before re-uploading/re-setting anything.
    """

    actor_id: str
    room_id: str
    ghost_user_id: str
    inbox_url: str
    display_name: str = ""
    icon_url: str | None = None
    # Mirrors the actor's AP-side ``image`` (their profile banner/header),
    # same "as of last sync" purpose as icon_url -- see set_ghost_room_banner.
    banner_url: str | None = None
    # True only for the brief window between this room being freshly
    # created (the first-ever follow of this actor on this server -- see
    # bridge.commands._establish_remote_follow) and the follower actually
    # joining it, at which point bridge.membership.maybe_handle_join
    # consumes it (mark_backfill_pending_done) to trigger a one-time
    # ";backfill"-equivalent auto-backfill. False for every other room
    # (already-followed accounts reusing an existing room, room replace,
    # mention-triggered imports, ...) -- those never got a "first follow"
    # moment to hang this off of.
    pending_backfill: bool = False


@dataclass(frozen=True)
class MappedRoomRecord:
    """One Matrix room this bridge has mapped to something ActivityPub-side,
    for the widget's admin "Rooms" view (``ActorRepository.list_all_mapped_rooms``)
    -- everything EXCEPT the four identity-owning kinds (Profile, PeerTube
    Channel, hosted Lemmy Community, hosted Group), which already have
    their own bridge-wide list methods (``list_all_local_actors`` etc.)
    reused directly by that same view, since each of THOSE rooms IS an
    identity's own room, not a separate mapping.

    ``kind`` is a short, human-readable label for display, e.g.
    ``"Lemmy Community (mirrored)"``, ``"Group (mirrored)"``,
    ``"Shoot Channel"``, ``"Guild Space"``, ``"Personal Space"``,
    ``"Remote User Room"``, ``"DM"``, ``"Chat"``, ``"Notifications"``.
    ``maps_to`` is the AP actor/object id (or guild id) the room
    represents, as plain text for display -- never a Matrix identifier.
    ``owner_matrix_id`` is the ONE local Matrix user this room belongs to,
    or ``None`` for a room with no single owner BY DESIGN -- a Remote User
    Room, Shoot Channel, Guild Space, or mirrored Lemmy/Group room can all
    have many different local or remote members involved, with no single
    "owner" column in their own source table at all (see each one's own
    record type, e.g. ``ChannelRoom``, for why)."""

    room_id: str
    kind: str
    maps_to: str
    owner_matrix_id: str | None


@dataclass(frozen=True)
class PendingDelivery:
    """An activity a server couldn't take yet (see
    ``bridge.activitypub.delivery_queue``). ``target`` is the inbox, or the
    actor's ID if ``unresolved``. The key is kept with it because a deleted
    profile's own ``Delete`` outlives the profile."""

    id: int
    host: str
    target: str
    unresolved: bool
    activity: str
    key_id: str
    private_key_pem: str
    created_at: float
    attempts: int


@dataclass(frozen=True)
class PendingGuildFollow:
    """An outstanding FEP-bebd guild-join Follow, between sending it and the
    guild's Accept/Reject arriving back over the inbox -- unlike an ordinary
    Follow (which this bridge always treats as accepted optimistically), a
    guild join is genuinely gated on the invite code's validity, so it can't
    resolve synchronously the way ``;follow`` does. Consumed (removed) the
    moment the matching Accept/Reject arrives -- see
    ``bridge.inbox_dispatch``'s ``_handle_accept``/``_handle_reject``.
    """

    follow_id: str
    guild_actor_id: str
    username: str
    matrix_user_id: str
    invite_code: str
    created_at: float


@dataclass(frozen=True)
class GuildMembership:
    """One local actor's membership in a joined Shoot guild -- recorded once
    its ``Follow<Organization>`` is actually Accepted (see
    ``PendingGuildFollow``). The guild's own Matrix Space (shared across
    every local member, not per-membership) is tracked separately -- see
    ``ActorRepository.get_guild_space``/``set_guild_space``."""

    username: str
    guild_actor_id: str


@dataclass(frozen=True)
class GuildChannel:
    """One entry from a joined guild's own ``channels`` collection, cached
    once right after the join Accept (see ``_handle_guild_accept``) so an
    inbound ``Announce`` can recognize its actor as a known channel via a
    plain table lookup instead of a live fetch per message -- see
    ``bridge.inbox_dispatch._handle_announce_locked``'s own disambiguation
    branch."""

    channel_actor_id: str
    guild_actor_id: str
    name: str = ""


@dataclass(frozen=True)
class ChannelRoom:
    """Maps a Shoot Channel (``Group`` actor) to the Matrix room mirroring
    it. Deliberately has no single ``ghost_user_id`` the way
    ``RemoteActorRoom`` does -- a channel's messages come from many
    different guild-member ghosts, not one, resolved per-message (see
    ``bridge.channel_bridge``)."""

    channel_actor_id: str
    room_id: str
    guild_actor_id: str
    display_name: str = ""


@dataclass(frozen=True)
class LemmyCommunityRoom:
    """Maps a mirrored Lemmy community (a ``Group`` actor with its own
    ``moderators`` collection) to the Matrix room fanning its posts/comments
    out to many different ghosts -- deliberately has no single
    ``ghost_user_id``, same reasoning as ``ChannelRoom``: a community's
    content comes from many different remote Lemmy users, resolved
    per-post/comment (see ``bridge.lemmy_bridge``), not from the community
    acting as a single poster the way a PeerTube channel's own ``Group``
    actor does. Member-ghost tracking reuses ``channel_room_members``/
    ``is_channel_member_known``/``record_channel_member`` as-is -- that
    table is already keyed purely by ``(room_id, member_actor_id)`` with no
    Shoot-specific column, so nothing new was needed for it."""

    community_actor_id: str
    room_id: str
    display_name: str = ""
    icon_url: str | None = None
    banner_url: str | None = None
    # The community's own ``moderators`` OrderedCollection URL, as last seen
    # on its Actor document -- cached so a resync doesn't need to re-fetch
    # the Actor document itself just to find this again.
    moderators_url: str | None = None
    # True only for the room's first-ever creation (nobody on this server
    # had followed this community before) -- same "one-time auto-backfill"
    # mechanism as RemoteActorRoom.pending_backfill, consumed by
    # bridge.membership.maybe_handle_join the first time anyone actually
    # joins.
    pending_backfill: bool = False


@dataclass(frozen=True)
class GroupRoom:
    """Maps a mirrored REMOTE FEP-1b12 ``Group`` (one we follow but don't
    own) to the Matrix room fanning its members' messages out to many
    different ghosts -- the mirroring counterpart of ``GroupRecord``
    (hosting), same relationship ``LemmyCommunityRoom`` has to
    ``LemmyCommunityRecord``. No ``moderators_url`` equivalent (FEP-1b12
    defines no moderator collection to track). Member-ghost tracking
    reuses ``channel_room_members``/``is_channel_member_known``/
    ``record_channel_member`` as-is, same reasoning as
    ``LemmyCommunityRoom``'s own docstring."""

    group_actor_id: str
    room_id: str
    display_name: str = ""
    icon_url: str | None = None
    banner_url: str | None = None
    # Same one-time auto-backfill mechanism as LemmyCommunityRoom's own
    # field -- see that docstring.
    pending_backfill: bool = False


@dataclass(frozen=True)
class FederatedEvent:
    """Bidirectional link between a Matrix event and the AP object it represents.

    Recorded both when an inbound ``Create`` is mirrored into a Remote User
    Room, and when a local reply is sent out as a new AP ``Note`` -- so reply
    chains resolve in either direction without a second data model.

    ``thread_root_event_id`` is the Matrix event at the root of this event's
    reply chain (None if this event *is* the root) -- AP's ``inReplyTo`` only
    ever names the immediate parent, but a Matrix thread relation needs the
    root of the whole chain, so it's threaded through here rather than
    re-walked on every reply.

    For a mirrored repost (an inbound ``Announce``), ``ap_object_id`` and
    ``author_actor_id`` deliberately name the *Announce activity itself* and
    its reposter -- not the reposted post or its original author -- since
    that's the key an inbound ``Undo(Announce)`` and Announce redelivery
    dedup both need to look this record up by. ``reposted_object_id``/
    ``reposted_author_actor_id`` separately record the reposted post's own AP
    id and its real author, so a *reaction* to the repost message (a Like or
    EmojiReact someone sends on the Matrix side) can be addressed to the
    actual post and delivered to its actual author, instead of nonsensically
    "liking" a reposter's Announce activity and notifying the wrong account.
    Both None for anything that isn't a mirrored repost.
    """

    event_id: str
    room_id: str
    ap_object_id: str
    author_actor_id: str
    thread_root_event_id: str | None = None
    reposted_object_id: str | None = None
    reposted_author_actor_id: str | None = None


@dataclass(frozen=True)
class GhostProfile:
    """The remote (http) display name/avatar URL last actually applied to a
    ghost's Matrix profile, keyed by the AP actor IRI -- independent of
    whether that actor has a Remote User Room at all (a third party just
    replying to something, never followed by anyone, still gets a ghost).

    Lets a ghost's profile sync be a no-op when nothing's actually changed:
    without this, every single interaction from a given remote actor (a
    reply, a reaction, ...) would re-fetch and re-upload their avatar image
    fresh and call ``set_avatar_url``/``set_display_name`` unconditionally,
    which Synapse renders as a "changed their profile picture/name" event in
    every room the ghost is in -- flooding rooms for accounts that interact
    often even though nothing about them actually changed between calls.

    ``mxid``/``handle`` additionally make this the reverse index from a
    ghost's Matrix user ID back to the fediverse actor it represents (and
    its ``@user@instance.org`` handle) -- used to turn a Matrix mention of a
    ghost into a proper ActivityPub mention when federating a post, since a
    ghost's localpart isn't reliably reversible by parsing it back apart.
    """

    actor_id: str
    display_name: str | None = None
    icon_url: str | None = None
    mxid: str | None = None
    handle: str | None = None


@dataclass(frozen=True)
class ReactionRecord:
    """Bidirectional link between an AP ``Like``/``EmojiReact``/``Announce``
    activity and the Matrix ``m.reaction`` event mirroring it.

    Lets an inbound ``Undo`` find and redact the specific reaction (not the
    post itself -- a past bug here), and lets a local Matrix redaction of an
    outbound reaction find the right ``Undo`` to send. Exactly one of
    ``reactor_ghost_mxid`` (inbound: redact as the same ghost that sent it,
    always permitted since you can redact your own event) or
    ``reactor_matrix_user_id`` (outbound: sign the eventual Undo as the same
    local user who reacted) is set, depending on direction.

    ``secondary_event_id`` is a SECOND Matrix event that also undoes this
    same activity if redacted -- used for an outbound repost specifically
    (see ``bridge.reaction_bridge.send_repost``): the reposter's own reaction/
    ``;repost`` command message is ``event_id``, and the "you reposted so-and-
    so's post" record posted into their Profile Room is
    ``secondary_event_id``, so redacting EITHER one works, matching how a
    repost's own Profile Room record (an ordinary ``FederatedEvent``, not a
    reaction at all) is already independently redactable through the
    regular post-delete path.

    A local user's reaction sent from the widget straight to a post that
    isn't mirrored into Matrix has no Matrix event and no room: ``room_id``
    and ``event_id`` are None, and ``activity_type`` and ``reaction_key``
    hold what a Matrix-backed row leaves to its Matrix event (which kind of
    activity it was, and the emoji). The row is what the ``Undo`` is signed
    from and what tells the widget the user already reacted. If the post
    is mirrored later, its own like/repost counts already include this one,
    so nothing is sent again.
    """

    activity_id: str
    room_id: str | None
    event_id: str | None
    target_ap_object_id: str
    reactor_ghost_mxid: str | None = None
    reactor_matrix_user_id: str | None = None
    secondary_event_id: str | None = None
    # The custom emoji's own mxc:// (see ActorRepository.get_custom_emoji_mxc),
    # if this reaction's key was a custom-emoji shortcode with a resolvable
    # image -- None for a plain unicode/like reaction, or a custom emoji
    # whose image couldn't be fetched. Recorded per-reaction (not just per
    # shortcode) since the same shortcode text means different images on
    # different remote instances.
    custom_emoji_mxc: str | None = None
    # "Like", "EmojiReact" or "Announce", and the emoji (unicode, or a
    # custom emoji's mxc:// as its Matrix reaction's key would be) of an
    # EmojiReact. Set on rows with no
    # Matrix event; a Matrix-backed row's own event says both.
    activity_type: str | None = None
    reaction_key: str | None = None


@dataclass(frozen=True)
class PollVoteRecord:
    """Bidirectional idempotency record for one poll vote -- either an
    inbound remote vote mirrored as a ghost's ``org.matrix.msc3381.poll.response``
    (``voter_actor_id``/``matrix_event_id`` set, ``matrix_user_id`` None), or
    an outbound local vote federated as a private ``Create{Note}`` to a
    mirrored poll's real author (``matrix_user_id`` set, ``voter_actor_id``/
    ``matrix_event_id`` None).

    Deliberately never stores WHICH option was chosen -- matching this
    module's own data-sovereignty rule (see its docstring below): the choice
    always lives in Matrix's own poll.response/poll.start event content,
    re-read live wherever it's needed (see
    ``bridge.inbox_dispatch._maybe_handle_poll_vote`` /
    ``bridge.poll_bridge.maybe_federate_poll_vote``), never duplicated here.

    ``vote_activity_id`` is the vote's own AP id (the inbound Create's own
    id for a mirrored remote vote, or a freshly minted one for an outbound
    vote) -- same "key off the source-side id" idempotency convention as
    ``federated_events``/``processed_transactions``/``reactions``.
    """

    vote_activity_id: str
    question_ap_object_id: str
    room_id: str
    voter_actor_id: str | None = None
    matrix_user_id: str | None = None
    matrix_event_id: str | None = None


class ActorRepository(Protocol):
    """Read/write access to local actors, remote actor rooms, and the post/event map."""

    async def get_local_actor(self, username: str) -> ActorRecord | None: ...

    async def get_local_actor_by_matrix_id(self, matrix_user_id: str) -> ActorRecord | None:
        """The one ``ActorRecord`` for ``matrix_user_id``, IF this user has
        exactly one. Historically (and still true when
        ``bridge.custom_identities_enabled`` is off) a Matrix user has at
        most one local identity, which is what every existing call site of
        this method was written assuming. Now that a user MAY own several
        (see ``list_local_actors_by_matrix_id``), this method's behavior at
        >1 identity is implementation-defined (each backend picks something
        reasonable, e.g. the oldest) rather than a real answer -- it exists
        for backward compatibility and for genuinely single-identity
        contexts (service actors, tests), not as the general "who is
        acting" resolver. New code resolving a Matrix user's acting
        identity should go through ``bridge.identity_resolution.resolve_acting_identity``
        (which itself calls ``list_local_actors_by_matrix_id``/
        ``get_active_local_actor``), not this method."""
        ...

    async def list_local_actors_by_matrix_id(self, matrix_user_id: str) -> list[ActorRecord]:
        """Every ``ActorRecord`` ``matrix_user_id`` owns, oldest first (by
        ``ActorRecord.created_at``, empty-string values sorting first).
        Empty list if they have none. This is the real multi-identity
        counterpart of ``get_local_actor_by_matrix_id`` -- callers that need
        "all of this user's identities" (``;id list``, ``;leave unfollowed``,
        ``;create channel``/``;create community`` owner disambiguation, the
        per-user identity count check against
        ``config.bridge.max_identities_per_user``) use this; callers that
        need "whichever identity is acting right now" use
        ``bridge.identity_resolution.resolve_acting_identity`` instead,
        which falls back to ``get_active_local_actor``, not to the first
        entry of this list."""
        ...

    async def list_all_local_actors(self) -> list[ActorRecord]:
        """Every ``ActorRecord`` on the whole bridge, regardless of owner --
        bridge-wide counterpart of ``list_local_actors_by_matrix_id``, for
        the widget's admin "Identities" view (``bridge.widget``). Includes
        every tier (shadow and full) and both first- and third-party
        identities, plus the bridge's own service actor."""
        ...

    async def get_active_local_actor(self, matrix_user_id: str) -> ActorRecord | None:
        """``matrix_user_id``'s current Active identity -- the one used for
        any outgoing action that doesn't already have an implicit identity
        bound to it (see ``bridge.identity_resolution.resolve_acting_identity``,
        which is almost always the right thing to call instead of this
        method directly, since it also handles the room-bound cases this
        method knows nothing about).

        Reads the sparse ``active_identity`` sidecar row if one exists.
        If there isn't one -- the common case, since a row is only ever
        written on an actual multi-identity event (a second identity
        created, or an explicit ``;id`` switch) -- falls back to
        ``list_local_actors_by_matrix_id``: if it returns exactly one
        identity, that one is implicitly Active (no row needed); if it
        returns zero or more than one with no explicit row, returns None
        (zero identities genuinely has no Active; more than one with no
        row set is a state the rest of this feature's invariants should
        prevent from persisting, but this method does not repair it --
        callers that create a user's first identity, or that delete their
        currently-Active one while others remain, are what's responsible
        for calling ``set_active_identity`` to keep that invariant true,
        not this read path)."""
        ...

    async def set_active_identity(self, matrix_user_id: str, username: str) -> None:
        """Upsert ``matrix_user_id``'s Active identity to ``username``.
        Does not validate that ``username`` is actually one of
        ``matrix_user_id``'s own identities -- callers (the ``;id <n|username>``
        command, and the auto-promotion logic on deleting the current
        Active identity) are expected to have already confirmed that via
        ``list_local_actors_by_matrix_id``."""
        ...

    async def clear_active_identity(self, matrix_user_id: str) -> None:
        """Remove ``matrix_user_id``'s ``active_identity`` row entirely --
        called when their last remaining identity is deleted, so a
        zero-identity user has no stale Active pointer left over for a
        future identity to silently inherit. No-op if there wasn't one."""
        ...

    async def get_local_actor_by_room_id(self, room_id: str) -> ActorRecord | None:
        """Look up the actor whose linked Profile Room is ``room_id`` (never matches
        the service actor, which has no room)."""
        ...

    async def get_profile_room_owner(self, room_id: str) -> str | None:
        """The ``matrix_user_id`` of whichever local user ``room_id`` is or
        EVER WAS linked to as their Profile Room -- unlike
        ``get_local_actor_by_room_id``, this survives a ``replace room``
        (which moves ``local_actors.room_id`` on to the new room, but the old
        room genuinely was theirs too). Returns None if ``room_id`` was never
        anyone's Profile Room, current or past."""
        ...

    async def get_profile_room_history(self, username: str) -> list[str]:
        """Every room_id ``username``'s Profile Room has ever been, current
        one included -- the reverse of ``get_profile_room_owner``. Used by
        the outbox so posts made before a ``replace room`` stay discoverable
        instead of vanishing once ``local_actors.room_id`` moves on."""
        ...

    async def register_local_actor(self, record: ActorRecord) -> None:
        """Create or replace a local actor (service actor at startup, or a freshly
        linked Profile Room)."""
        ...

    async def unregister_local_actor(self, username: str) -> None:
        """Remove a local actor entirely, along with its follower/following
        relationships -- used when a user unlinks their profile. No-op if the
        username doesn't exist."""
        ...

    async def get_peertube_channel(self, username: str) -> PeerTubeChannelRecord | None: ...

    async def get_peertube_channel_by_room_id(self, room_id: str) -> PeerTubeChannelRecord | None: ...

    async def list_peertube_channels_by_owner(self, owner_username: str) -> list[PeerTubeChannelRecord]:
        """Every channel ``owner_username`` (a local Profile's own
        username, never a bare ``matrix_user_id``) owns, current or newly
        created -- a single profile can own several."""
        ...

    async def list_all_peertube_channels(self) -> list[PeerTubeChannelRecord]:
        """Every hosted PeerTube channel on the whole bridge, regardless of
        owner -- bridge-wide counterpart of ``list_peertube_channels_by_owner``,
        for the widget's admin "Identities" view."""
        ...

    async def register_peertube_channel(self, record: PeerTubeChannelRecord) -> None:
        """Create or replace a channel (freshly created, or updated display
        fields via the same generic actor-field commands a Profile Room
        already reuses)."""
        ...

    async def unregister_peertube_channel(self, username: str) -> None:
        """Remove a hosted channel entirely (";delete channel"), along with
        its follower rows -- same scope as ``unregister_local_actor``, just
        for a channel instead of a Profile. No-op if the username doesn't
        exist."""
        ...

    async def get_lemmy_community(self, username: str) -> LemmyCommunityRecord | None: ...

    async def get_lemmy_community_by_room_id(self, room_id: str) -> LemmyCommunityRecord | None: ...

    async def list_lemmy_communities_by_owner(self, owner_username: str) -> list[LemmyCommunityRecord]:
        """Every community ``owner_username`` owns -- the Lemmy-side
        equivalent of ``list_peertube_channels_by_owner``, same reasoning."""
        ...

    async def list_all_lemmy_communities(self) -> list[LemmyCommunityRecord]:
        """Every HOSTED Lemmy community on the whole bridge, regardless of
        owner (never mirrored/remote ones -- those have no owner concept
        at all, see ``LemmyCommunityRoom``/``list_all_mapped_rooms``) --
        bridge-wide counterpart of ``list_lemmy_communities_by_owner``, for
        the widget's admin "Identities" view."""
        ...

    async def register_lemmy_community(self, record: LemmyCommunityRecord) -> None:
        """Create or replace a hosted Lemmy community (freshly created, or
        updated display fields / moderator list)."""
        ...

    async def unregister_lemmy_community(self, username: str) -> None:
        """Remove a hosted community entirely (";delete community"), along
        with its follower rows -- same scope as ``unregister_local_actor``.
        No-op if the username doesn't exist."""
        ...

    async def get_group(self, username: str) -> GroupRecord | None: ...

    async def get_group_by_room_id(self, room_id: str) -> GroupRecord | None: ...

    async def list_groups_by_owner(self, owner_username: str) -> list[GroupRecord]:
        """Every hosted Group ``owner_username`` owns -- same reasoning as
        ``list_peertube_channels_by_owner``/``list_lemmy_communities_by_owner``."""
        ...

    async def list_all_groups(self) -> list[GroupRecord]:
        """Every HOSTED Group on the whole bridge, regardless of owner
        (never mirrored/remote ones -- see ``GroupRoom``/
        ``list_all_mapped_rooms``) -- bridge-wide counterpart of
        ``list_groups_by_owner``, for the widget's admin "Identities" view."""
        ...

    async def register_group(self, record: GroupRecord) -> None:
        """Create or replace a hosted Group (freshly created, or updated
        display fields)."""
        ...

    async def unregister_group(self, username: str) -> None:
        """Remove a hosted Group entirely (";delete group"), along with its
        follower rows -- same scope as ``unregister_local_actor``. No-op if
        the username doesn't exist."""
        ...

    async def list_followers(self, username: str) -> list[str]:
        """Return the AP actor IRIs following ``username``."""
        ...

    async def list_following(self, username: str) -> list[str]:
        """Return the AP actor IRIs ``username`` follows."""
        ...

    async def is_following(self, username: str, remote_actor_id: str) -> bool:
        """Whether ``username`` (locally) follows ``remote_actor_id``."""
        ...

    async def is_anyone_following(self, remote_actor_id: str) -> bool:
        """Whether *any* local actor follows ``remote_actor_id`` -- following is
        tracked per local actor (each user follows under their own identity),
        but a Remote User Room mirrors posts for whoever's still following it
        at all, regardless of which specific local inbox a given delivery
        happened to arrive at."""
        ...

    async def add_follower(self, username: str, remote_actor_id: str) -> None: ...

    async def remove_follower(self, username: str, remote_actor_id: str) -> None: ...

    async def add_following(self, username: str, remote_actor_id: str) -> None: ...

    async def remove_following(self, username: str, remote_actor_id: str) -> None: ...

    async def get_identity_settings(self, username: str) -> dict[str, str]:
        """Every stored per-identity setting OVERRIDE for ``username`` (an
        ``ActorRecord`` or ``PeerTubeChannelRecord`` username; the two
        share one global namespace, see ``_handle_create_channel``), as raw
        strings. Sparse: only a setting that differs from its code default
        (see ``bridge.identity_settings``) ever has a row here at all;
        everything else is the registry's own default, not stored. Typed
        parsing happens in ``bridge.identity_settings``, not here. A
        Matrix user ID (which starts with "@", as no identity's username
        does) is the widget's row for that user (``bridge.widget_prefs``)."""
        ...

    async def set_identity_setting(self, username: str, key: str, value: str) -> None:
        """Upsert one setting override for ``username``. Callers (see
        ``bridge.identity_settings.apply_set``) are expected to have already
        confirmed ``value`` actually differs from the default. Storing a
        redundant override that matches the default is the caller's bug to
        avoid, not something this method itself guards against."""
        ...

    async def clear_identity_setting(self, username: str, key: str) -> None:
        """Remove one setting override, reverting ``username`` back to that
        key's code default. No-op if no override was stored."""
        ...

    async def get_bridge_settings(self) -> dict[str, str]:
        """Every stored bridge-wide setting OVERRIDE (see
        ``bridge.bridge_settings``), as raw strings. Sparse, same
        convention as ``get_identity_settings`` above, just global instead
        of per-identity. Typed parsing/merging happens in
        ``bridge.bridge_settings``, not here."""
        ...

    async def set_bridge_setting(self, key: str, value: str) -> None:
        """Upsert one bridge-wide setting override."""
        ...

    async def clear_bridge_setting(self, key: str) -> None:
        """Remove one bridge-wide setting override, reverting ``key`` back
        to its config.yaml value. No-op if no override was stored."""
        ...

    async def list_shadow_tier_actors(self) -> list[ActorRecord]:
        """Every ``ActorRecord`` currently resolving to the "shadow" tier
        (see ``bridge.shadow_identity.effective_identity_tier``) -- i.e.
        every identity eligible for the periodic live-profile-mirroring
        sync (``bridge.third_party_sync``). This covers THREE cases, not
        just one: any record with an empty ``room_id`` (first- or
        third-party, never graduated to a real profile room yet), AND any
        third-party record WITH a room_id whose current allow-list grant
        has been demoted away from "full" (a parked, previously-full
        identity). A genuine local full profile, or a third-party identity
        still actively granted "full", is excluded -- its own Profile Room
        is authoritative for it right now."""
        ...

    async def list_local_usernames(self) -> list[str]:
        """Every genuine local user with a real Profile Room (``room_id``
        set) -- NOT the inverse of ``list_shadow_tier_actors`` (a local user
        with an empty ``room_id`` -- i.e. only a shadow identity so far --
        is excluded from both). Used by ``bridge.outage_recovery`` to find
        who to DM a summary to."""
        ...

    async def add_third_party_allow(
        self, rule_type: str, value: str, tier: str, *, granted_by: str, domain: str | None = None
    ) -> None:
        """Grant third-party access to ``value`` (an MXID, homeserver
        domain, or room ID depending on ``rule_type``) at ``tier``
        (``"full"``, ``"shadow"`` or ``"matrix-only"`` for ``mxid``/``homeserver``; always
        ``"shadow"`` for ``room"``, there's nothing else a room grant could
        mean). Idempotent -- granting the same ``(rule_type, value)`` again
        just overwrites ``tier`` and refreshes ``granted_by``/``granted_at``
        (this is also how an existing ``"banned"`` mxid row gets
        un-banned -- allowing them again overwrites it).

        ``domain``: ``None`` keeps the row's stored domain (none for a new
        row), ``""`` clears it (the primary domain), anything else sets it.
        Callers check it is one of the bridge's domains."""
        ...

    async def remove_third_party_allow(self, rule_type: str, value: str) -> None:
        """Revoke a grant by deleting the row entirely -- the ``;disallow``
        path for ``rule_type="homeserver"``/``"room"`` (neither has a
        "banned" tier; removal from the list IS the disallow). For
        ``rule_type="mxid"``, ``;disallow`` calls ``set_third_party_ban``
        instead, not this method (see its docstring for why). The widget's
        per-row Revoke/Unban (``/widget/api/admin/revoke``) calls this for
        any row, a banned mxid row included. Never tears
        down any ``ActorRecord`` already provisioned under this grant --
        see this feature's design note in ``bridge.shadow_identity`` for why
        revocation is deliberately non-destructive."""
        ...

    async def set_third_party_ban(self, mxid: str, *, granted_by: str) -> None:
        """Upsert a ``rule_type="mxid"`` row for ``mxid`` with ``tier="banned"``.
        This is a STORED NEGATIVE OVERRIDE, not a deletion -- unlike
        disallowing a homeserver (plain removal), banning one user has to
        persist and outrank any ``homeserver``-level grant for that same
        user (more-specific-wins), including one added or widened later.
        To un-ban, grant them ``full``/``shadow`` again via
        ``add_third_party_allow``, or delete the row with
        ``remove_third_party_allow`` (the widget's Unban button) so they go
        back to inheriting whatever homeserver or room grant applies."""
        ...

    async def list_third_party_allows(self, rule_type: str | None = None) -> list[ThirdPartyAllowRecord]:
        """Every current grant, optionally filtered to one ``rule_type`` --
        used by the ";allowed" command."""
        ...

    async def resolve_third_party_tier(self, *, mxid: str, homeserver: str, room_id: str) -> str | None:
        """``"full"``, ``"shadow"``, ``"matrix-only"``, or ``None`` (no access at all) for this
        mxid right now. Precedence, most to least specific: a ``mxid`` row
        (ANY tier, including ``"banned"``) always wins outright -- so
        ``"banned"`` itself is never returned to a caller, it resolves to
        ``None`` here (an explicit ban IS "no access", just stored
        differently than absence). Else a ``homeserver`` row. Else, if
        ``room_id`` names a currently room-allowed room, ``"shadow"`` --
        pass ``room_id=""`` to skip this fallback entirely (see below).
        Only consulted when ``config.bridge.third_party_access`` is already
        on -- this method itself doesn't know about that global switch.

        The room fallback is deliberately NOT consulted by the
        command-dispatch gate (``bridge.commands.maybe_handle_command``,
        which always passes ``room_id=""``) -- see ``ThirdPartyAllowRecord``'s
        docstring for why a room grant covers passive content only, never
        commands. Every outbound-federation re-validation point that DOES
        pass a real ``room_id`` (reactions, replies, DM, Chat, post
        distribution -- see ``bridge.shadow_identity.is_third_party_still_allowed``/
        ``ensure_shadow_actor``) gets the fallback, scoped to that specific
        room and re-evaluated on every single action, never cached on the
        identity -- a shadow identity minted via one room's grant has no
        standing in any other room."""
        ...

    async def save_instance_login(self, record: InstanceLoginRecord) -> None:
        """Upsert a login for ``(record.matrix_user_id,
        record.instance_domain)`` -- replaces any existing login to the
        same instance by the same bridge user (re-logging in, or
        refreshing a token, both just call this again)."""
        ...

    async def get_instance_login(
        self, matrix_user_id: str, instance_domain: str
    ) -> InstanceLoginRecord | None:
        """The stored login for this bridge user at this instance, if any.
        ``bridge.widget_browse`` checks this before an unauthenticated
        timeline/search/profile call to decide whether to attach
        ``Authorization: Bearer <access_token>``."""
        ...

    async def list_instance_logins(self, matrix_user_id: str) -> list[InstanceLoginRecord]:
        """Every instance this bridge user is currently logged into --
        backs the widget's "manage your logins" list."""
        ...

    async def delete_instance_login(self, matrix_user_id: str, instance_domain: str) -> None:
        """Log out of (or forget, if the instance itself is unreachable to
        properly revoke) one instance. No-op if no such login exists."""
        ...

    async def is_blocked(self, username: str, remote_actor_id: str) -> bool:
        """Whether ``username`` has blocked ``remote_actor_id`` -- see
        ``bridge.commands``'s ``block``/``unblock`` commands, and
        ``bridge.inbox_dispatch.handle_activity``'s own Follow-specific
        check (a Follow from a blocked actor gets a ``Reject``, never
        recorded as a follower)."""
        ...

    async def add_blocked(self, username: str, remote_actor_id: str) -> None: ...

    async def remove_blocked(self, username: str, remote_actor_id: str) -> None: ...

    async def is_muted(self, username: str, remote_actor_id: str) -> bool:
        """Whether ``username`` has muted ``remote_actor_id`` -- see
        ``bridge.commands``'s ``mute``/``unmute`` commands, and
        ``bridge.note_mirroring.is_silenced`` (checked alongside
        ``is_blocked`` everywhere a notification/auto-invite would
        otherwise fire)."""
        ...

    async def add_muted(self, username: str, remote_actor_id: str) -> None: ...

    async def remove_muted(self, username: str, remote_actor_id: str) -> None: ...

    async def get_remote_actor_room(self, actor_id: str) -> RemoteActorRoom | None: ...

    async def get_remote_actor_room_by_room_id(self, room_id: str) -> RemoteActorRoom | None: ...

    async def register_remote_actor_room(self, record: RemoteActorRoom) -> None: ...

    async def list_all_remote_actor_room_ids(self) -> list[str]:
        """Every Remote User Room this bridge tracks, bridge-wide -- unlike
        a DM/Chat room, a Remote User Room has no single owning local
        user (anyone following, or who's ever had a post imported from,
        that same remote actor can be a member), so there's no per-user
        query to make here the way ``list_ghost_dm_rooms_for_user`` can.
        Used only by ``bridge.commands._list_bridge_managed_rooms``'s
        no-Synapse-Admin-API fallback, which pairs this with a live
        ``get_joined_members`` check per room (the bot is already a
        member of every one of these, see ``ensure_remote_actor_room``) --
        expensive at real scale (bridge-wide room count instead of just
        one user's rooms), so never called at all when
        ``bridge.use_synapse_admin_api`` is on."""
        ...

    async def list_all_mapped_rooms(self) -> list[MappedRoomRecord]:
        """Every Matrix room this bridge has mapped to something
        ActivityPub-side, EXCEPT the four identity-owning kinds (Profile,
        PeerTube Channel, hosted Lemmy Community, hosted Group) -- those
        are each already covered by their own bridge-wide list method
        (``list_all_local_actors`` etc.), reused directly by the same
        caller, since each of those rooms IS that identity's own room, not
        a separate mapping to union in here. Covers: mirrored Lemmy
        Community rooms, mirrored Group rooms, Shoot Channel rooms, Shoot
        Guild Spaces, personal "Fediverse" Spaces, Remote User Rooms, DM
        rooms, Chat rooms, and the bot DM/Notifications room -- see
        ``MappedRoomRecord``'s own docstring for the exact ``kind`` labels
        and which of these have no single ``owner_matrix_id`` by design.
        Built purely for the widget's admin "Rooms" view
        (``bridge.widget``); no other caller should depend on this
        touching every one of these tables in one call, since that's an
        implementation detail of what the admin view happens to need, not
        a stable contract."""
        ...

    async def get_remote_actor_room_history_actor_id(self, room_id: str) -> str | None:
        """The fediverse actor ``room_id`` is OR EVER WAS the Remote User
        Room for -- unlike ``get_remote_actor_room_by_room_id``, this
        survives a ``replace room`` (whose upsert moves
        ``remote_actor_rooms.room_id`` on to the new room, overwriting the
        old pointer with no history kept there). Returns None if
        ``room_id`` was never a Remote User Room, current or past. Backed
        by a permanent, append-only history table -- see
        ``bridge.note_mirroring.resolve_old_remote_actor_room``, which
        falls back to reading the room's own state back out of Synapse
        only for a room old enough to predate this table."""
        ...

    async def mark_backfill_pending_done(self, room_id: str) -> None:
        """Clear ``RemoteActorRoom.pending_backfill`` for ``room_id`` --
        called once, by ``bridge.membership.maybe_handle_join``, the moment
        it consumes the flag to trigger the one-time auto-backfill. A
        no-op if the room has no pending backfill (already consumed, or
        never set in the first place)."""
        ...

    async def record_pending_guild_follow(self, record: PendingGuildFollow) -> None:
        """Record a just-sent guild-join Follow, to be matched against its
        Accept/Reject when it arrives."""
        ...

    async def get_pending_guild_follow(self, follow_id: str) -> PendingGuildFollow | None:
        """The pending guild-join Follow matching ``follow_id`` (the Follow
        activity's own id), or None if there isn't one -- either it was
        never one of ours, or it's already been resolved."""
        ...

    async def remove_pending_guild_follow(self, follow_id: str) -> None:
        """Consume a pending guild-join Follow once its Accept/Reject has
        been handled."""
        ...

    async def record_guild_membership(self, username: str, guild_actor_id: str) -> None:
        """Record ``username`` as a member of ``guild_actor_id`` -- called
        once their guild-join Follow is Accepted."""
        ...

    async def get_guild_membership(self, username: str, guild_actor_id: str) -> GuildMembership | None:
        """``username``'s membership record for ``guild_actor_id``, or None
        if they aren't (or never were) a member."""
        ...

    async def list_guild_memberships(self, username: str) -> list[GuildMembership]:
        """Every guild ``username`` is currently a member of -- the widget's
        own Guilds list (``bridge.widget.widget_guilds``), the inverse of
        ``list_guild_members`` above (which lists members of ONE guild,
        not guilds of one member)."""
        ...

    async def is_guild_member(self, guild_actor_id: str) -> bool:
        """Whether ANY local actor is currently a member of
        ``guild_actor_id`` -- guards against a redundant ``;joinguild`` for
        a guild this bridge has already joined (same "tracked per local
        actor, checked in aggregate" convention as ``is_anyone_following``)."""
        ...

    async def list_guild_members(self, guild_actor_id: str) -> list[str]:
        """Every local username currently a member of ``guild_actor_id`` --
        used to invite each of them into a Channel room the first time it's
        created (see ``bridge.channel_bridge``)."""
        ...

    async def remove_guild_membership(self, username: str, guild_actor_id: str) -> None:
        """Drop ``username``'s membership record for ``guild_actor_id`` --
        see ``bridge.commands._handle_leaveguild``. Purely local bookkeeping:
        Shoot's own ``Undo(Follow)`` handler is currently a no-op stub
        (confirmed by reading its source, ``src/util/activitypub/inbox/
        handlers/undo.ts`` -- validates the object is Follow-shaped, then
        does nothing else at all), so this is the only side of "leaving" a
        guild that actually takes effect anywhere right now."""
        ...

    async def set_guild_space(self, guild_actor_id: str, space_room_id: str) -> None:
        """Record ``space_room_id`` as ``guild_actor_id``'s Matrix Space --
        shared by every local member of that guild, unlike the per-user
        ``user_spaces``/``get_user_space`` (see ``bridge.spaces``)."""
        ...

    async def get_guild_space(self, guild_actor_id: str) -> str | None:
        """The room ID of ``guild_actor_id``'s Matrix Space (see
        ``bridge.spaces.ensure_guild_space``), or None if it doesn't exist
        yet."""
        ...

    async def get_guild_by_space_room_id(self, space_room_id: str) -> str | None:
        """The inverse of ``get_guild_space`` -- which guild (if any)
        ``space_room_id`` is the Matrix Space for. Used by
        ``bridge.membership.maybe_handle_join`` to recognize a guild
        Space's own join event (as opposed to one of its Channel rooms',
        already resolved separately via ``get_channel_room_by_room_id``)."""
        ...

    async def record_guild_channels(self, guild_actor_id: str, channels: list[tuple[str, str]]) -> None:
        """Cache ``guild_actor_id``'s own ``channels`` collection (each a
        ``(channel_actor_id, name)`` pair) -- see ``_handle_guild_accept``.
        Replaces any previously cached list for the same guild."""
        ...

    async def get_guild_channel(self, channel_actor_id: str) -> GuildChannel | None:
        """Whether ``channel_actor_id`` is a channel of a guild this bridge
        has joined -- the disambiguation lookup
        ``bridge.inbox_dispatch._handle_announce_locked`` uses to recognize
        a Shoot channel message before falling through to its ordinary
        repost-Announce logic."""
        ...

    async def get_channel_room(self, channel_actor_id: str) -> ChannelRoom | None:
        """The Matrix room mirroring ``channel_actor_id``, or None if
        nothing's arrived in it yet -- Channel rooms are created lazily, on
        a channel's first message (see ``bridge.channel_bridge``)."""
        ...

    async def get_channel_room_by_room_id(self, room_id: str) -> ChannelRoom | None:
        """The reverse of ``get_channel_room`` -- which Channel ``room_id``
        mirrors, or None if it isn't a channel room at all. Used by
        ``bridge.membership``'s join/leave gates and outbound channel-message
        federation to recognize the room."""
        ...

    async def register_channel_room(self, record: ChannelRoom) -> None:
        """Record a freshly created Channel room."""
        ...

    async def is_channel_member_known(self, room_id: str, member_actor_id: str) -> bool:
        """Whether ``member_actor_id`` has already been seen (and so
        already has a ghost invited) in the channel room ``room_id`` --
        pure optimization to skip a redundant resolve+invite, not a
        correctness dependency (``resolve_and_invite_ghost`` is already
        idempotent on its own)."""
        ...

    async def record_channel_member(self, room_id: str, member_actor_id: str) -> None:
        """Record that ``member_actor_id`` has now been seen speaking in
        the channel room ``room_id``."""
        ...

    async def get_lemmy_community_room(self, community_actor_id: str) -> LemmyCommunityRoom | None:
        """The Matrix room mirroring ``community_actor_id``, or None if we
        don't follow/mirror that Lemmy community at all."""
        ...

    async def get_lemmy_community_room_by_room_id(self, room_id: str) -> LemmyCommunityRoom | None:
        """The reverse of ``get_lemmy_community_room`` -- which Lemmy
        community ``room_id`` mirrors, or None if it isn't one at all."""
        ...

    async def register_lemmy_community_room(self, record: LemmyCommunityRoom) -> None:
        """Record a freshly created (or updated, e.g. a changed
        ``display_name``/``moderators_url``) Lemmy community room. Must
        never clobber an existing row's ``pending_backfill`` -- only
        ``mark_lemmy_community_backfill_pending_done`` may change it after
        the row's first creation."""
        ...

    async def mark_lemmy_community_backfill_pending_done(self, room_id: str) -> None:
        """Consume ``room_id``'s one-time ``pending_backfill`` flag."""
        ...

    async def get_group_room(self, group_actor_id: str) -> GroupRoom | None:
        """The Matrix room mirroring ``group_actor_id``, or None if we
        don't follow/mirror that Group at all."""
        ...

    async def get_group_room_by_room_id(self, room_id: str) -> GroupRoom | None:
        """The reverse of ``get_group_room`` -- which Group ``room_id``
        mirrors, or None if it isn't one at all."""
        ...

    async def register_group_room(self, record: GroupRoom) -> None:
        """Record a freshly created (or updated) mirrored Group room. Must
        never clobber an existing row's ``pending_backfill`` -- only
        ``mark_group_room_backfill_pending_done`` may change it after the
        row's first creation."""
        ...

    async def mark_group_room_backfill_pending_done(self, room_id: str) -> None:
        """Consume ``room_id``'s one-time ``pending_backfill`` flag."""
        ...

    async def record_federated_event(self, record: FederatedEvent, *, is_primary: bool = True) -> None:
        """Record ``record``. ``ap_object_id`` is only required to be unique
        among ``is_primary=True`` rows -- not, as it might look, because
        anything currently records more than one ``FederatedEvent`` for the
        same AP object. It briefly did: a multi-attachment post used to send
        each extra attachment as its own separate Matrix event, each getting
        its own non-primary row sharing the post's ``ap_object_id`` so
        reacting to any of them resolved to the same underlying object. That
        was reverted -- an ActivityPub post now always maps to exactly one
        Matrix event (see ``bridge.note_mirroring.attach_media_to_content``)
        -- but the historical non-primary rows it already wrote are still
        sitting in the repository, so the schema keeps accommodating them
        rather than un-migrating past data for no benefit. Nothing should
        pass ``is_primary=False`` going forward; the parameter stays mainly
        so old rows keep meaning what they always meant.
        ``get_federated_event_by_ap_object`` only ever returns the primary
        row for a given ``ap_object_id``; ``get_federated_event_by_matrix_event``
        finds either kind, keyed by its own always-unique ``event_id``."""
        ...

    async def get_federated_event_by_matrix_event(self, event_id: str) -> FederatedEvent | None: ...

    async def get_federated_event_by_ap_object(self, ap_object_id: str) -> FederatedEvent | None:
        """The PRIMARY ``FederatedEvent`` for ``ap_object_id`` -- see
        ``record_federated_event``'s docstring for what "primary" means."""
        ...

    async def delete_federated_event(self, event_id: str) -> None:
        """Remove the record tying Matrix event ``event_id`` to whatever AP
        object it mapped to. Every other feature that creates a
        ``FederatedEvent`` treats it as permanent (an ordinary post's
        redaction stays deleted forever, so there's never a reason to
        un-map it); this exists only for ``;unpublish`` (see
        ``bridge.commands``), which deliberately does NOT redact the
        underlying Matrix video message, specifically so the same
        still-existing message can be cleanly ``;publish``ed again
        afterward as a fresh AP object. A no-op if ``event_id`` isn't
        tracked."""
        ...

    async def record_reaction(self, record: ReactionRecord) -> None: ...

    async def claim_reaction(self, record: ReactionRecord) -> bool:
        """Atomically inserts ``record`` iff no row for its ``event_id``
        exists yet -- True if this call won the claim, False if one
        already exists (a concurrent or Synapse-retried duplicate got
        there first). Callers with slow work between "decide to federate
        this reaction" and their own eventual ``record_reaction`` call
        (delivery to many followers can take minutes -- see
        ``bridge.reaction_bridge.send_repost``) should call this FIRST,
        before doing any of that work, and bail out entirely on a False
        return -- a plain check-then-``record_reaction``-later has a race
        exactly as wide as that slow work, confirmed live 2026-08-10 (a
        single 🔁 produced two duplicate Announces/repost cards, exactly
        the failure mode ``maybe_federate_reaction``'s own existing
        redelivery guard was supposed to prevent, undermined by how late
        its ``record_reaction`` call happened). The caller's own final
        ``record_reaction`` call (attaching ``secondary_event_id`` etc.
        once known) then just updates the already-claimed row, matching
        on the same ``activity_id``."""
        ...

    async def get_reaction_by_activity_id(self, activity_id: str) -> ReactionRecord | None: ...

    async def get_reaction_by_matrix_event(self, event_id: str) -> ReactionRecord | None:
        """Matches EITHER ``event_id`` or ``secondary_event_id`` -- see
        ``ReactionRecord.secondary_event_id``'s own docstring for why
        there's two."""
        ...

    async def remove_reaction(self, activity_id: str) -> None: ...

    async def list_local_reactions(
        self, matrix_user_id: str, target_ap_object_ids: list[str]
    ) -> list[ReactionRecord]:
        """Every reaction and repost ``matrix_user_id`` sent to any of
        ``target_ap_object_ids``, with or without a Matrix event: what the
        widget shows as already liked, reacted or reposted."""
        ...

    async def list_reactions_on(self, target_ap_object_id: str) -> list[ReactionRecord]:
        """Every recorded reaction and repost of ``target_ap_object_id``."""
        ...

    async def record_poll_vote(self, record: PollVoteRecord) -> None: ...

    async def get_poll_vote_by_activity_id(self, vote_activity_id: str) -> PollVoteRecord | None:
        """Inbound redelivery dedup -- have we already mirrored this exact vote?"""
        ...

    async def get_poll_vote_by_matrix_user(
        self, question_ap_object_id: str, matrix_user_id: str
    ) -> PollVoteRecord | None:
        """Outbound no-revote check -- has this local user already sent a
        vote out for this externally-owned poll? (Mastodon-family software
        doesn't support changing a vote once cast.)"""
        ...

    async def get_custom_emoji_mxc(self, source_url: str) -> str | None:
        """The ``mxc://`` a custom emoji's remote image ``source_url`` was
        already uploaded to Synapse's media repo as, if any -- checked
        before ever fetching+uploading one, so the exact same emoji image is
        never downloaded/stored twice no matter how many reactions use it.
        None on a cache miss."""
        ...

    async def record_custom_emoji_mxc(self, source_url: str, mxc_url: str, name: str | None = None) -> None:
        """Record that ``source_url`` has been uploaded as ``mxc_url``.
        ``mxc_url`` itself is fixed forever once a ``source_url`` row
        exists (a second call for the same ``source_url`` never changes
        it), matching every other dedup-by-insert pattern in this module.
        ``name`` (the emoji's own AP shortcode, ``tag[].name`` as the
        source instance declared it) is backfilled onto an existing row
        that doesn't have one yet rather than ignored, since a row cached
        before this bridge started tracking names at all would otherwise
        stay nameless forever. Never overwrites an already-recorded name
        with a different one. ``get_custom_emoji_source`` is this method's
        reverse lookup."""
        ...

    async def get_custom_emoji_source(self, mxc_url: str) -> tuple[str, str | None] | None:
        """Reverse of ``get_custom_emoji_mxc``: given an already-downloaded
        emoji's local ``mxc_url``, returns ``(source_url, name)`` from
        whichever ``record_custom_emoji_mxc`` call first produced it, or
        None if ``mxc_url`` has never been recorded that way at all.
        ``name`` alone may be None if the row predates this bridge tracking
        names, or otherwise never got backfilled. Callers should treat
        that as "this mxc's real source/icon is already known, its
        readable name just still needs deriving (and ideally backfilling
        via a further ``record_custom_emoji_mxc`` call)," never as license
        to mint a brand new, separately-hosted identity for an mxc that's
        already tied to a real source. Covers both an inbound-imported
        emoji's own remote image (``source_url`` is the remote instance's
        URL) and a self-published Matrix image-pack sticker this bridge has
        already federated once before (``source_url`` is this bridge's own
        ``media_url`` for it, recorded by ``bridge.reaction_bridge`` the
        first time it's sent out). Lets a Matrix reaction that reuses
        EITHER kind's own mxc (clicking an existing reaction pill, rather
        than picking a fresh image pack entry) federate back out under its
        already-settled (or now-derivable) shortcode and image, instead of
        minting a brand new, differently-named copy under this bridge's own
        domain. Confirmed live (2026-10-12) that skipping this check for a
        nameless-but-known row did exactly that."""
        ...

    # Plain key-value access to the same table the two methods above use
    # (custom_emoji: key = source_url, value = mxc_url). Other features keep
    # prefixed keys there ("converted_video:<mxc>", "pinned_actor_key:<keyId>"),
    # so no feature needs a table of its own for a handful of small records.
    # Unlike record_custom_emoji_mxc, set_kv_value overwrites.

    async def get_kv_value(self, key: str) -> str | None:
        """The value stored under ``key``, or None."""
        ...

    async def set_kv_value(self, key: str, value: str) -> None:
        """Store ``value`` under ``key``, replacing any existing value."""
        ...

    async def delete_kv_value(self, key: str) -> bool:
        """Remove ``key``. True if it existed."""
        ...

    async def list_kv_values(self, prefix: str, limit: int = 1000) -> dict[str, str]:
        """Every ``key -> value`` whose key starts with ``prefix`` (exact
        prefix match, no wildcards), at most ``limit`` of them."""
        ...

    async def get_custom_emoji_mxc_by_source_prefix_and_name(self, source_prefix: str, name: str) -> str | None:
        """The ``mxc_url`` already recorded under AP shortcode ``name``,
        restricted to rows whose ``source_url`` starts with
        ``source_prefix``: used to scope a collision check to emoji this
        bridge itself federated under its own identity (a self-published
        image-pack sticker, whose ``source_url`` is always this bridge's
        own ``media_url``), never matching an inbound-imported emoji that
        happens to reuse the same shortcode text on some other instance,
        which isn't a collision this bridge created or could resolve. None
        if ``name`` isn't in use by any such row yet."""
        ...

    async def get_custom_emoji_by_reaction_event_ids(self, event_ids: list[str]) -> dict[str, str]:
        """Batch lookup (one query, not N+1) of which of ``event_ids`` (a
        post's ``m.reaction`` events) carried a custom emoji, mapping each
        such ``event_id`` to that reaction's ``custom_emoji_mxc`` -- used by
        the public profile/post HTML pages (bridge.web_views.summarize_reactions)
        to render custom-emoji images alongside unicode reaction chips."""
        ...

    async def record_resolved_emoji(self, subject_id: str, shortcode: str, mxc_url: str) -> None:
        """Records that ``shortcode`` (e.g. ``":blobcat:"``), as used
        specifically by ``subject_id``, resolved to ``mxc_url`` -- so a
        later re-render (the public HTML page rebuilding a post's content
        from its stored plain-text body, or a ghost's byline from its
        cached display name -- neither of which keeps the original AP
        ``tag`` data around) can still show the right image without
        re-fetching it. ``subject_id`` is deliberately opaque -- either a
        post's ``ap_object_id`` (content emoji) or a remote actor's own
        ``actor_id`` (display-name emoji): scoping by subject, not just
        shortcode, is what keeps two different servers' same-named-but-
        different emoji from colliding (see ``bridge.custom_emoji``).
        Idempotent, same as every other dedup-by-insert pattern here."""
        ...

    async def get_resolved_emoji(self, subject_id: str) -> dict[str, str]:
        """Every shortcode -> ``mxc_url`` previously recorded for
        ``subject_id`` via ``record_resolved_emoji``."""
        ...

    async def has_processed_transaction(self, txn_id: str) -> bool:
        """Whether this AppService transaction ID has already been handled.

        Synapse retries a transaction it didn't get a 200 for; this check
        (together with ``mark_transaction_processed``) makes that safe even
        across a bridge restart between the original attempt and the retry.

        NOT safe to use as the sole gate before even looking at a
        transaction's own events, despite how it reads -- a Synapse
        instance backed by sqlite resets its own ``txn_id`` counter to 1
        after a SYNAPSE restart (a different event from the bridge restart
        above), so a brand new transaction can be handed a ``txn_id`` that
        collides with an ancient one already recorded here, well outside
        any genuine retry window. Confirmed as a real, silent bug in the
        sibling matrix-appservice-nostr bridge (same dedup shape, found and
        fixed there first): gating on this alone discarded every event in
        the colliding transaction with no error and no retry.
        ``bridge.appservice_routes._handle_transaction`` no longer uses
        this as an early-return gate for exactly that reason --
        ``has_processed_matrix_event``/``mark_matrix_event_processed``
        below, keyed by each event's own never-reused ``event_id``, is
        what actually guards against reprocessing now. This method/table
        stay for the genuine retry-dedup value they still have once a
        transaction's events are being looked at anyway, not removed since
        nothing here is unsafe to keep, just unsafe to use as the ONLY
        check before parsing a transaction's own events."""
        ...

    async def mark_transaction_processed(self, txn_id: str) -> None: ...

    async def has_processed_matrix_event(self, event_id: str) -> bool:
        """Whether this specific Matrix event has already been handled --
        see ``has_processed_transaction``'s docstring for why this exists
        as the real idempotency guard, checked PER EVENT, rather than
        trusting the transaction-level check alone. ``event_id`` is a
        content-derived identifier Synapse never reuses, restart or not,
        unlike a transaction's own small, restart-resettable counter."""
        ...

    async def mark_matrix_event_processed(self, event_id: str) -> None: ...

    async def add_pending_delivery(self, record: PendingDelivery) -> None:
        """Queue it last; its ``id`` is assigned here."""
        ...

    async def list_pending_deliveries(self, host: str, after_id: int, limit: int) -> list[PendingDelivery]:
        """Oldest first."""
        ...

    async def pending_delivery_hosts(self) -> list[str]: ...

    async def set_pending_delivery_attempts(self, delivery_id: int, attempts: int) -> None: ...

    async def delete_pending_delivery(self, delivery_id: int) -> None: ...

    async def is_media_published(self, mxc_uri: str) -> bool:
        """Whether ``mxc_uri`` is one the bridge has actually published as public
        ActivityPub-facing content (a local actor's avatar, or a Profile Room
        post's attachment).

        This is the allowlist the public media proxy (``GET /media/{server}/{id}``)
        checks before serving anything -- without it, the proxy would be an open,
        unauthenticated gateway to *any* media on the homeserver, defeating
        Synapse's own authenticated-media protections for every other room.
        """
        ...

    async def mark_media_published(self, mxc_uri: str) -> None: ...

    async def get_last_outage_recovery_at(self) -> float | None:
        """Wall-clock ``time.time()`` this bridge process last recorded an
        automatic outage-recovery sweep (see ``bridge.outage_recovery``), or
        None if it never has. The recovery loop's own cooldown check against
        this, not the detected outage's own timing -- see that module."""
        ...

    async def record_outage_recovery(
        self, *, detected_at: float, outage_started_at: int, destinations_affected: int
    ) -> None: ...

    async def get_ghost_profile(self, actor_id: str) -> GhostProfile | None:
        """The display name/avatar URL last synced to this actor's ghost, or
        None if we've never synced one (a brand new ghost)."""
        ...

    async def get_ghost_profile_by_mxid(self, mxid: str) -> GhostProfile | None:
        """The reverse lookup: which fediverse actor (and handle) a ghost's
        Matrix user ID represents, or None if it isn't a ghost we've ever
        synced a profile for."""
        ...

    async def record_ghost_profile(self, profile: GhostProfile) -> None:
        """Record what was just synced to an actor's ghost, replacing any
        previous record for the same ``actor_id``."""
        ...

    async def get_user_space(self, matrix_user_id: str) -> str | None:
        """The room ID of ``matrix_user_id``'s personal "Fediverse" space
        (see ``bridge.spaces``), or None if they don't have one yet."""
        ...

    async def register_user_space(self, matrix_user_id: str, space_room_id: str) -> None:
        """Record ``space_room_id`` as ``matrix_user_id``'s Fediverse space."""
        ...

    async def get_backstage_space(self) -> str | None:
        """The room ID of the bridge's single, global backstage space (see
        ``bridge.backstage_space``), or None if it hasn't been created yet."""
        ...

    async def register_backstage_space(self, space_room_id: str) -> None:
        """Record ``space_room_id`` as the bridge's backstage space."""
        ...

    async def get_bot_dm_room(self, matrix_user_id: str) -> str | None:
        """The room ID of the bot's 1:1 direct-message room with
        ``matrix_user_id`` (see ``bridge.notifications``), or None if one
        hasn't been created yet."""
        ...

    async def register_bot_dm_room(self, matrix_user_id: str, room_id: str) -> None:
        """Record ``room_id`` as the bot's DM room with ``matrix_user_id``."""
        ...

    async def get_bot_dm_room_owner(self, room_id: str) -> str | None:
        """The reverse of ``get_bot_dm_room``: which ``matrix_user_id`` this
        is the bot's notifications DM room with, or None if it isn't one --
        used by ``;replace room`` to find out whose Notifications room this
        is and check they're the one running the command (or an admin)."""
        ...

    async def get_bot_dm_room_owners(self, room_id: str) -> list[str]:
        """Every ``matrix_user_id`` whose notifications room ``room_id`` is:
        one room may be shared by several users (the same person's accounts,
        say). Empty if it is nobody's."""
        ...

    async def get_ghost_dm_room(self, actor_id: str, matrix_user_id: str) -> str | None:
        """The room ID of the 1:1 direct-message room between the ghost for
        ``actor_id`` and ``matrix_user_id`` (see
        ``bridge.note_mirroring.mirror_direct_message``), or None if one
        hasn't been created yet."""
        ...

    async def register_ghost_dm_room(
        self, actor_id: str, matrix_user_id: str, room_id: str, local_username: str
    ) -> None:
        """Record ``room_id`` as the DM room between the ghost for
        ``actor_id`` and ``matrix_user_id``, started under the local
        identity ``local_username``. ``local_username`` is stamped ONCE,
        at creation, and never changed by a later call for the same
        ``room_id`` -- per the confirmed multi-identity design, a DM/Chat
        room binds permanently to whichever identity was acting when it
        was first started, independent of any later ``;id`` Active switch
        (a remote contact should never see who they're talking to change
        mid-conversation). See ``get_ghost_dm_room_local_username``."""
        ...

    async def get_ghost_dm_room_local_username(self, room_id: str) -> str | None:
        """The local identity ``room_id`` (a ghost DM room) is permanently
        bound to, as stamped by ``register_ghost_dm_room`` -- used by
        ``bridge.identity_resolution.resolve_acting_identity`` to resolve
        the acting identity for a message sent in this room without
        consulting Active. None if ``room_id`` isn't a ghost DM room, or
        predates this column (a pre-multi-identity row backfilled during
        migration to that matrix_user_id's one identity at the time, so in
        practice this should only be None for the former case)."""
        ...

    async def is_ghost_dm_room(self, room_id: str) -> bool:
        """Whether ``room_id`` is a ghost-to-local-user direct-message room
        (as opposed to a Remote User Room, a Profile Room, or anything
        else) -- used to decide whether a Matrix reply sent in it should be
        federated out as a private reply instead of a public one (see
        ``bridge.reply_bridge``)."""
        ...

    async def get_ghost_dm_room_actor_id(self, room_id: str) -> str | None:
        """The reverse of ``get_ghost_dm_room``: the fediverse actor ID
        ``room_id`` is a direct-message room with, or None if it isn't a
        ghost DM room at all. Used to address a fresh (non-reply) message
        sent in one -- there's no reply target to derive the recipient
        from in that case, only the room itself (see
        ``bridge.reply_bridge.maybe_federate_reply``)."""
        ...

    async def get_ghost_dm_room_matrix_user_id(self, room_id: str) -> str | None:
        """The other half of ``get_ghost_dm_room_actor_id``: which local
        user ``room_id`` is a direct-message room with, or None if it isn't
        a ghost DM room at all -- used by ``;replace room`` to check the
        command runner is that same local user (or an admin)."""
        ...

    async def get_ghost_dm_room_history(self, room_id: str) -> tuple[str, str] | None:
        """The ``(actor_id, matrix_user_id)`` pair ``room_id`` is OR EVER
        WAS a ghost DM room for -- survives a ``replace room`` the same way
        ``get_remote_actor_room_history_actor_id`` does for Remote User
        Rooms (``ghost_dm_rooms``' upsert moves ``room_id`` on to the new
        room with no history kept there). None if ``room_id`` was never a
        ghost DM room, current or past. Backed by a permanent, append-only
        history table -- see ``bridge.note_mirroring.resolve_old_ghost_room_owner``,
        the state-reading fallback for a room old enough to predate it."""
        ...

    async def get_ghost_dm_room_ids_for_actor(self, actor_id: str) -> list[str]:
        """Every DM room ID the ghost for ``actor_id`` has, across every
        local user that's ever started one with them -- used to keep a
        room's avatar in sync when that actor changes their profile
        picture (see ``bridge.ghosts.sync_ghost_profile``), since a single
        remote actor can have more than one DM room open at once (one per
        local user who's DMed them)."""
        ...

    async def get_ghost_chat_room_ids_for_actor(self, actor_id: str) -> list[str]:
        """The ``ChatMessage`` counterpart of ``get_ghost_dm_room_ids_for_actor``."""
        ...

    async def list_ghost_dm_rooms_for_user(self, matrix_user_id: str) -> list[str]:
        """Every DM room ID ``matrix_user_id`` (a LOCAL user, not a remote
        actor) currently has open, across every ghost they've ever DMed --
        the reverse of ``get_ghost_dm_room_ids_for_actor``. Used by
        ``bridge.commands._list_bridge_managed_rooms`` (see its own
        docstring) as a direct, exact, no-Synapse-API alternative to
        asking Synapse "what rooms is this user in" and filtering --
        unlike a Remote User Room, a DM room already has exactly one
        owning local user recorded against it, so no live membership
        check is even needed here."""
        ...

    async def list_ghost_chat_rooms_for_user(self, matrix_user_id: str) -> list[str]:
        """The ``ChatMessage`` counterpart of ``list_ghost_dm_rooms_for_user``."""
        ...

    async def get_ghost_chat_room(self, actor_id: str, matrix_user_id: str) -> str | None:
        """The room ID of the 1:1 ``ChatMessage`` room between the ghost
        for ``actor_id`` and ``matrix_user_id`` (see
        ``bridge.note_mirroring.mirror_chat_message``), or None if one
        hasn't been created yet. A DELIBERATELY SEPARATE table/lifecycle
        from ``get_ghost_dm_room`` -- ActivityPub ``ChatMessage`` (Pleroma's
        "Chats", a distinct instant-messaging concept from a Mastodon-style
        Note-based direct message, shown in its own UI section on software
        that supports it) and a Note-based DM are different wire formats a
        room's outgoing messages commit to for its whole lifetime, so the
        same (ghost, local user) pair can have up to one of EACH kind of
        room, never one room serving both."""
        ...

    async def register_ghost_chat_room(
        self, actor_id: str, matrix_user_id: str, room_id: str, local_username: str
    ) -> None:
        """Record ``room_id`` as the ``ChatMessage`` room between the ghost
        for ``actor_id`` and ``matrix_user_id``, started under the local
        identity ``local_username``. Same permanent-binding-at-creation
        semantics as ``register_ghost_dm_room``'s ``local_username`` --
        see its docstring and ``get_ghost_chat_room_local_username``."""
        ...

    async def get_ghost_chat_room_local_username(self, room_id: str) -> str | None:
        """The ``ChatMessage`` counterpart of ``get_ghost_dm_room_local_username``."""
        ...

    async def is_ghost_chat_room(self, room_id: str) -> bool:
        """Whether ``room_id`` is a ghost-to-local-user ``ChatMessage`` room
        -- used to decide whether a Matrix message sent in it should be
        federated out as a chat message instead of a reply/DM/public post
        (see ``bridge.chat_bridge``)."""
        ...

    async def get_ghost_chat_room_actor_id(self, room_id: str) -> str | None:
        """The reverse of ``get_ghost_chat_room``: the fediverse actor ID
        ``room_id`` is a chat room with, or None if it isn't a ghost chat
        room at all."""
        ...

    async def get_ghost_chat_room_matrix_user_id(self, room_id: str) -> str | None:
        """The other half of ``get_ghost_chat_room_actor_id``: which local
        user ``room_id`` is a chat room with -- used by ``;replace room`` to
        check the command runner is that same local user (or an admin)."""
        ...

    async def get_ghost_chat_room_history(self, room_id: str) -> tuple[str, str] | None:
        """The ``ChatMessage`` counterpart of ``get_ghost_dm_room_history``."""
        ...


@dataclass
class _LocalActorState:
    record: ActorRecord


# Shared bound for both the transaction-id and the matrix-event-id
# in-memory dedup sets below -- this implementation isn't durable anyway
# (see InMemoryActorRepository's own docstring), so one generic cap is
# fine for both.
_MAX_TRACKED_TRANSACTIONS = 10_000


class InMemoryActorRepository:
    """Process-local ``ActorRepository`` implementation.

    Not durable: all state (linked profiles, follows, the post/event map) is
    lost on restart. Useful for tests and quick local runs; production
    deployments get ``SqliteActorRepository`` by default (see
    ``bridge.server.create_app``).
    """

    def __init__(self) -> None:
        self._actors: dict[str, _LocalActorState] = {}
        # One Matrix user can now own several identities -- list, not a
        # single username, in creation order (also re-sorted by created_at
        # wherever it's read, so insertion order is a convenience, not the
        # source of truth).
        self._actors_by_matrix_id: dict[str, list[str]] = {}
        self._active_identity: dict[str, str] = {}  # matrix_user_id -> username
        self._actors_by_room_id: dict[str, str] = {}
        self._room_history: dict[str, str] = {}  # room_id -> matrix_user_id, never popped
        self._remote_rooms: dict[str, RemoteActorRoom] = {}
        self._remote_rooms_by_room_id: dict[str, RemoteActorRoom] = {}
        self._remote_room_history: dict[str, str] = {}  # room_id -> actor_id, never popped
        self._federated_by_matrix_event: dict[str, FederatedEvent] = {}
        self._federated_by_ap_object: dict[str, FederatedEvent] = {}
        self._processed_txn_ids: set[str] = set()
        self._processed_txn_order: deque[str] = deque()
        self._processed_event_ids: set[str] = set()
        self._processed_event_order: deque[str] = deque()
        self._published_media: set[str] = set()
        self._outage_recoveries: list[tuple[float, int, int]] = []
        self._reactions_by_activity: dict[str, ReactionRecord] = {}
        self._reactions_by_matrix_event: dict[str, ReactionRecord] = {}
        self._poll_votes_by_activity: dict[str, PollVoteRecord] = {}
        self._custom_emoji: dict[str, str] = {}  # source_url -> mxc_url
        self._custom_emoji_source: dict[str, tuple[str, str]] = {}  # mxc_url -> (source_url, name)
        self._resolved_emoji: dict[str, dict[str, str]] = {}  # subject_id -> {shortcode: mxc_url}
        self._ghost_profiles: dict[str, GhostProfile] = {}
        self._user_spaces: dict[str, str] = {}
        self._backstage_space: str | None = None
        self._bot_dm_rooms: dict[str, str] = {}
        self._ghost_dm_rooms: dict[tuple[str, str], str] = {}
        self._ghost_dm_room_ids: set[str] = set()
        self._ghost_dm_room_history: dict[str, tuple[str, str]] = {}  # room_id -> (actor_id, matrix_user_id)
        self._ghost_dm_room_local_username: dict[str, str] = {}  # room_id -> local_username
        self._ghost_chat_rooms: dict[tuple[str, str], str] = {}
        self._ghost_chat_room_ids: set[str] = set()
        self._ghost_chat_room_history: dict[str, tuple[str, str]] = {}  # room_id -> (actor_id, matrix_user_id)
        self._ghost_chat_room_local_username: dict[str, str] = {}  # room_id -> local_username
        self._third_party_allows: dict[tuple[str, str], ThirdPartyAllowRecord] = {}
        self._instance_logins: dict[tuple[str, str], InstanceLoginRecord] = {}
        self._pending_guild_follows: dict[str, PendingGuildFollow] = {}
        self._pending_deliveries: dict[int, PendingDelivery] = {}
        self._last_delivery_id = 0
        self._guild_memberships: dict[tuple[str, str], GuildMembership] = {}
        self._guild_spaces: dict[str, str] = {}
        self._guild_channels: dict[str, GuildChannel] = {}
        self._channel_rooms: dict[str, ChannelRoom] = {}
        self._channel_rooms_by_room_id: dict[str, ChannelRoom] = {}
        self._channel_room_members: set[tuple[str, str]] = set()
        self._lemmy_community_rooms: dict[str, LemmyCommunityRoom] = {}
        self._lemmy_community_rooms_by_room_id: dict[str, LemmyCommunityRoom] = {}
        self._peertube_channels: dict[str, PeerTubeChannelRecord] = {}
        self._peertube_channels_by_room_id: dict[str, str] = {}  # room_id -> channel username
        self._lemmy_communities: dict[str, LemmyCommunityRecord] = {}
        self._lemmy_communities_by_room_id: dict[str, str] = {}  # room_id -> community username
        self._groups: dict[str, GroupRecord] = {}
        self._groups_by_room_id: dict[str, str] = {}  # room_id -> group username
        self._group_rooms: dict[str, GroupRoom] = {}
        self._group_rooms_by_room_id: dict[str, GroupRoom] = {}
        # Keyed by plain username, independent of ``_actors`` -- matches the
        # real sqlite/postgres ``followers``/``following``/``blocked_actors``/
        # ``muted_actors`` tables, which have no foreign key onto
        # ``local_actors`` either. This is what lets a PeerTubeChannelRecord's
        # username have its own real followers (a channel is its own
        # independent Actor, see PeerTubeChannelRecord's docstring) without
        # needing an ``_actors`` entry to exist, and also matches the real
        # backends in keeping this state around across an ``unregister_local_actor``
        # (unlink profile doesn't drop a since-regained identity's followers there either).
        self._followers: dict[str, set[str]] = {}
        self._following: dict[str, set[str]] = {}
        self._blocked: dict[str, set[str]] = {}
        self._muted: dict[str, set[str]] = {}
        # Keyed by plain username same as _followers/_following above. A
        # channel's settings live independently of any _actors entry too.
        self._identity_settings: dict[str, dict[str, str]] = {}
        # Global, not keyed by username -- see bridge.bridge_settings.
        self._bridge_settings: dict[str, str] = {}

    async def get_local_actor(self, username: str) -> ActorRecord | None:
        state = self._actors.get(username)
        return state.record if state else None

    async def get_local_actor_by_matrix_id(self, matrix_user_id: str) -> ActorRecord | None:
        usernames = self._actors_by_matrix_id.get(matrix_user_id)
        if not usernames:
            return None
        if len(usernames) == 1:
            return await self.get_local_actor(usernames[0])
        # Ambiguous (>1 identity) -- see this method's Protocol docstring:
        # implementation-defined, picks the oldest, never an error. New
        # code should use list_local_actors_by_matrix_id/
        # get_active_local_actor instead of landing here at all.
        records = sorted(
            (self._actors[u].record for u in usernames if u in self._actors), key=lambda r: r.created_at
        )
        return records[0] if records else None

    async def list_local_actors_by_matrix_id(self, matrix_user_id: str) -> list[ActorRecord]:
        usernames = self._actors_by_matrix_id.get(matrix_user_id, [])
        records = [self._actors[u].record for u in usernames if u in self._actors]
        return sorted(records, key=lambda r: r.created_at)

    async def list_all_local_actors(self) -> list[ActorRecord]:
        return [state.record for state in self._actors.values()]

    async def get_active_local_actor(self, matrix_user_id: str) -> ActorRecord | None:
        username = self._active_identity.get(matrix_user_id)
        if username is not None:
            record = await self.get_local_actor(username)
            if record is not None:
                return record
        identities = await self.list_local_actors_by_matrix_id(matrix_user_id)
        return identities[0] if len(identities) == 1 else None

    async def set_active_identity(self, matrix_user_id: str, username: str) -> None:
        self._active_identity[matrix_user_id] = username

    async def clear_active_identity(self, matrix_user_id: str) -> None:
        self._active_identity.pop(matrix_user_id, None)

    async def get_local_actor_by_room_id(self, room_id: str) -> ActorRecord | None:
        username = self._actors_by_room_id.get(room_id) if room_id else None
        return await self.get_local_actor(username) if username else None

    async def get_profile_room_owner(self, room_id: str) -> str | None:
        return self._room_history.get(room_id) if room_id else None

    async def register_local_actor(self, record: ActorRecord) -> None:
        existing = self._actors.get(record.username)
        # An unlink (room_id cleared) or a room replacement/relink moves
        # which room this actor is bound to -- drop the old reverse mapping
        # so a stale room_id doesn't keep resolving to this actor.
        if existing is not None and existing.record.room_id and existing.record.room_id != record.room_id:
            self._actors_by_room_id.pop(existing.record.room_id, None)
        if not record.created_at:
            # Preserve an existing row's created_at across a mere field
            # update (display-name edit, room replace, unlink); stamp a
            # genuinely new identity's created_at the first time it's seen.
            preserved = existing.record.created_at if existing is not None else ""
            record = replace(record, created_at=preserved or datetime.now(timezone.utc).isoformat())
        self._actors[record.username] = _LocalActorState(record=record)
        usernames = self._actors_by_matrix_id.setdefault(record.matrix_user_id, [])
        other_usernames_before_this_insert = [u for u in usernames if u != record.username]
        is_first_identity_ever = not other_usernames_before_this_insert and record.username not in usernames
        if record.username not in usernames:
            usernames.append(record.username)
        if record.room_id:
            self._actors_by_room_id[record.room_id] = record.username
            # Unlike the reverse index above, this is never popped -- a room
            # that was genuinely someone's Profile Room stays "theirs" for
            # ownership checks even after a `replace room` moves them on.
            self._room_history.setdefault(record.room_id, record.matrix_user_id)
        if is_first_identity_ever:
            # Always has an Active identity once it has at least one --
            # see bridge.repository.ActorRepository.get_active_local_actor.
            self._active_identity.setdefault(record.matrix_user_id, record.username)
        elif other_usernames_before_this_insert and record.matrix_user_id not in self._active_identity:
            # An additional identity, not the first. If no explicit Active
            # has ever been set, the previously-only identity was Active
            # purely through get_active_local_actor's "exactly one ->
            # implicit" fallback, which stops applying the moment there's
            # >1 -- make it explicit now, to the oldest pre-existing
            # identity, never this brand new one.
            oldest = min(
                (self._actors[u].record for u in other_usernames_before_this_insert if u in self._actors),
                key=lambda r: r.created_at,
                default=None,
            )
            if oldest is not None:
                self._active_identity[record.matrix_user_id] = oldest.username

    async def unregister_local_actor(self, username: str) -> None:
        state = self._actors.pop(username, None)
        if state is None:
            return
        self._identity_settings.pop(username, None)
        matrix_user_id = state.record.matrix_user_id
        remaining_usernames: list[str] = []
        if matrix_user_id in self._actors_by_matrix_id:
            remaining_usernames = [u for u in self._actors_by_matrix_id[matrix_user_id] if u != username]
            if remaining_usernames:
                self._actors_by_matrix_id[matrix_user_id] = remaining_usernames
            else:
                del self._actors_by_matrix_id[matrix_user_id]
        if state.record.room_id and self._actors_by_room_id.get(state.record.room_id) == username:
            del self._actors_by_room_id[state.record.room_id]
        if self._active_identity.get(matrix_user_id) == username:
            if remaining_usernames:
                # Promote the oldest remaining identity -- always has an
                # Active identity once it has at least one.
                remaining_records = sorted(
                    (self._actors[u].record for u in remaining_usernames if u in self._actors),
                    key=lambda r: r.created_at,
                )
                if remaining_records:
                    self._active_identity[matrix_user_id] = remaining_records[0].username
                else:
                    del self._active_identity[matrix_user_id]
            else:
                del self._active_identity[matrix_user_id]

    async def get_peertube_channel(self, username: str) -> PeerTubeChannelRecord | None:
        return self._peertube_channels.get(username)

    async def get_peertube_channel_by_room_id(self, room_id: str) -> PeerTubeChannelRecord | None:
        username = self._peertube_channels_by_room_id.get(room_id) if room_id else None
        return self._peertube_channels.get(username) if username else None

    async def list_peertube_channels_by_owner(self, owner_username: str) -> list[PeerTubeChannelRecord]:
        return [c for c in self._peertube_channels.values() if c.owner_username == owner_username]

    async def list_all_peertube_channels(self) -> list[PeerTubeChannelRecord]:
        return list(self._peertube_channels.values())

    async def register_peertube_channel(self, record: PeerTubeChannelRecord) -> None:
        existing = self._peertube_channels.get(record.username)
        if existing is not None and existing.room_id and existing.room_id != record.room_id:
            self._peertube_channels_by_room_id.pop(existing.room_id, None)
        self._peertube_channels[record.username] = record
        if record.room_id:
            self._peertube_channels_by_room_id[record.room_id] = record.username

    async def unregister_peertube_channel(self, username: str) -> None:
        existing = self._peertube_channels.pop(username, None)
        if existing is not None and existing.room_id:
            self._peertube_channels_by_room_id.pop(existing.room_id, None)
        self._followers.pop(username, None)

    async def get_lemmy_community(self, username: str) -> LemmyCommunityRecord | None:
        return self._lemmy_communities.get(username)

    async def get_lemmy_community_by_room_id(self, room_id: str) -> LemmyCommunityRecord | None:
        username = self._lemmy_communities_by_room_id.get(room_id) if room_id else None
        return self._lemmy_communities.get(username) if username else None

    async def list_lemmy_communities_by_owner(self, owner_username: str) -> list[LemmyCommunityRecord]:
        return [c for c in self._lemmy_communities.values() if c.owner_username == owner_username]

    async def list_all_lemmy_communities(self) -> list[LemmyCommunityRecord]:
        return list(self._lemmy_communities.values())

    async def register_lemmy_community(self, record: LemmyCommunityRecord) -> None:
        existing = self._lemmy_communities.get(record.username)
        if existing is not None and existing.room_id and existing.room_id != record.room_id:
            self._lemmy_communities_by_room_id.pop(existing.room_id, None)
        self._lemmy_communities[record.username] = record
        if record.room_id:
            self._lemmy_communities_by_room_id[record.room_id] = record.username

    async def unregister_lemmy_community(self, username: str) -> None:
        existing = self._lemmy_communities.pop(username, None)
        if existing is not None and existing.room_id:
            self._lemmy_communities_by_room_id.pop(existing.room_id, None)
        self._followers.pop(username, None)

    async def get_group(self, username: str) -> GroupRecord | None:
        return self._groups.get(username)

    async def get_group_by_room_id(self, room_id: str) -> GroupRecord | None:
        username = self._groups_by_room_id.get(room_id) if room_id else None
        return self._groups.get(username) if username else None

    async def list_groups_by_owner(self, owner_username: str) -> list[GroupRecord]:
        return [g for g in self._groups.values() if g.owner_username == owner_username]

    async def list_all_groups(self) -> list[GroupRecord]:
        return list(self._groups.values())

    async def register_group(self, record: GroupRecord) -> None:
        existing = self._groups.get(record.username)
        if existing is not None and existing.room_id and existing.room_id != record.room_id:
            self._groups_by_room_id.pop(existing.room_id, None)
        self._groups[record.username] = record
        if record.room_id:
            self._groups_by_room_id[record.room_id] = record.username

    async def unregister_group(self, username: str) -> None:
        existing = self._groups.pop(username, None)
        if existing is not None and existing.room_id:
            self._groups_by_room_id.pop(existing.room_id, None)
        self._followers.pop(username, None)

    async def list_followers(self, username: str) -> list[str]:
        return sorted(self._followers.get(username, ()))

    async def list_following(self, username: str) -> list[str]:
        return sorted(self._following.get(username, ()))

    async def is_following(self, username: str, remote_actor_id: str) -> bool:
        return remote_actor_id in self._following.get(username, ())

    async def is_anyone_following(self, remote_actor_id: str) -> bool:
        return any(remote_actor_id in following for following in self._following.values())

    async def add_follower(self, username: str, remote_actor_id: str) -> None:
        self._followers.setdefault(username, set()).add(remote_actor_id)

    async def remove_follower(self, username: str, remote_actor_id: str) -> None:
        self._followers.get(username, set()).discard(remote_actor_id)

    async def add_following(self, username: str, remote_actor_id: str) -> None:
        self._following.setdefault(username, set()).add(remote_actor_id)

    async def remove_following(self, username: str, remote_actor_id: str) -> None:
        self._following.get(username, set()).discard(remote_actor_id)

    async def get_identity_settings(self, username: str) -> dict[str, str]:
        return dict(self._identity_settings.get(username, {}))

    async def set_identity_setting(self, username: str, key: str, value: str) -> None:
        self._identity_settings.setdefault(username, {})[key] = value

    async def clear_identity_setting(self, username: str, key: str) -> None:
        self._identity_settings.get(username, {}).pop(key, None)

    async def get_bridge_settings(self) -> dict[str, str]:
        return dict(self._bridge_settings)

    async def set_bridge_setting(self, key: str, value: str) -> None:
        self._bridge_settings[key] = value

    async def clear_bridge_setting(self, key: str) -> None:
        self._bridge_settings.pop(key, None)

    def _resolve_third_party_tier_sync(self, *, mxid: str, homeserver: str, room_id: str = "") -> str | None:
        mxid_row = self._third_party_allows.get(("mxid", mxid))
        if mxid_row is not None:
            return None if mxid_row.tier == "banned" else mxid_row.tier
        homeserver_row = self._third_party_allows.get(("homeserver", homeserver))
        if homeserver_row is not None:
            return homeserver_row.tier
        if room_id and ("room", room_id) in self._third_party_allows:
            return "shadow"
        return None

    async def list_shadow_tier_actors(self) -> list[ActorRecord]:
        results = []
        for state in self._actors.values():
            record = state.record
            if not record.room_id:
                results.append(record)
                continue
            if not record.is_third_party:
                continue
            # Room-unaware on purpose, matching effective_identity_tier --
            # whether a PARKED identity (one that already has a Profile
            # Room) is still full is a question about its mxid/homeserver
            # grant alone; a room grant can never produce a full identity
            # in the first place, so it has nothing to say here.
            homeserver = record.matrix_user_id.split(":", 1)[1] if ":" in record.matrix_user_id else ""
            tier = self._resolve_third_party_tier_sync(mxid=record.matrix_user_id, homeserver=homeserver)
            if tier != "full":
                results.append(record)
        return results

    async def list_local_usernames(self) -> list[str]:
        return [username for username, state in self._actors.items() if state.record.room_id]

    async def add_third_party_allow(
        self, rule_type: str, value: str, tier: str, *, granted_by: str, domain: str | None = None
    ) -> None:
        if domain is None:
            existing = self._third_party_allows.get((rule_type, value))
            domain = existing.domain if existing is not None else None
        self._third_party_allows[(rule_type, value)] = ThirdPartyAllowRecord(
            rule_type=rule_type,
            value=value,
            tier=tier,
            granted_by=granted_by,
            granted_at=datetime.now(timezone.utc).isoformat(),
            domain=domain or None,
        )

    async def remove_third_party_allow(self, rule_type: str, value: str) -> None:
        self._third_party_allows.pop((rule_type, value), None)

    async def set_third_party_ban(self, mxid: str, *, granted_by: str) -> None:
        self._third_party_allows[("mxid", mxid)] = ThirdPartyAllowRecord(
            rule_type="mxid",
            value=mxid,
            tier="banned",
            granted_by=granted_by,
            granted_at=datetime.now(timezone.utc).isoformat(),
        )

    async def list_third_party_allows(self, rule_type: str | None = None) -> list[ThirdPartyAllowRecord]:
        records = self._third_party_allows.values()
        if rule_type is not None:
            records = [r for r in records if r.rule_type == rule_type]
        return sorted(records, key=lambda r: (r.rule_type, r.value))

    async def resolve_third_party_tier(self, *, mxid: str, homeserver: str, room_id: str) -> str | None:
        return self._resolve_third_party_tier_sync(mxid=mxid, homeserver=homeserver, room_id=room_id)

    async def save_instance_login(self, record: InstanceLoginRecord) -> None:
        self._instance_logins[(record.matrix_user_id, record.instance_domain)] = record

    async def get_instance_login(
        self, matrix_user_id: str, instance_domain: str
    ) -> InstanceLoginRecord | None:
        return self._instance_logins.get((matrix_user_id, instance_domain))

    async def list_instance_logins(self, matrix_user_id: str) -> list[InstanceLoginRecord]:
        return sorted(
            (r for (uid, _), r in self._instance_logins.items() if uid == matrix_user_id),
            key=lambda r: r.instance_domain,
        )

    async def delete_instance_login(self, matrix_user_id: str, instance_domain: str) -> None:
        self._instance_logins.pop((matrix_user_id, instance_domain), None)

    async def is_blocked(self, username: str, remote_actor_id: str) -> bool:
        return remote_actor_id in self._blocked.get(username, ())

    async def add_blocked(self, username: str, remote_actor_id: str) -> None:
        self._blocked.setdefault(username, set()).add(remote_actor_id)

    async def remove_blocked(self, username: str, remote_actor_id: str) -> None:
        self._blocked.get(username, set()).discard(remote_actor_id)

    async def is_muted(self, username: str, remote_actor_id: str) -> bool:
        return remote_actor_id in self._muted.get(username, ())

    async def add_muted(self, username: str, remote_actor_id: str) -> None:
        self._muted.setdefault(username, set()).add(remote_actor_id)

    async def remove_muted(self, username: str, remote_actor_id: str) -> None:
        self._muted.get(username, set()).discard(remote_actor_id)

    async def get_remote_actor_room(self, actor_id: str) -> RemoteActorRoom | None:
        return self._remote_rooms.get(actor_id)

    async def get_remote_actor_room_by_room_id(self, room_id: str) -> RemoteActorRoom | None:
        return self._remote_rooms_by_room_id.get(room_id)

    async def list_all_remote_actor_room_ids(self) -> list[str]:
        return list(self._remote_rooms_by_room_id.keys())

    async def list_all_mapped_rooms(self) -> list[MappedRoomRecord]:
        rows: list[MappedRoomRecord] = []
        for r in self._lemmy_community_rooms.values():
            rows.append(MappedRoomRecord(r.room_id, "Lemmy Community (mirrored)", r.community_actor_id, None))
        for r in self._group_rooms.values():
            rows.append(MappedRoomRecord(r.room_id, "Group (mirrored)", r.group_actor_id, None))
        for r in self._channel_rooms.values():
            rows.append(MappedRoomRecord(r.room_id, "Shoot Channel", r.channel_actor_id, None))
        for guild_actor_id, space_room_id in self._guild_spaces.items():
            rows.append(MappedRoomRecord(space_room_id, "Guild Space", guild_actor_id, None))
        for matrix_user_id, space_room_id in self._user_spaces.items():
            rows.append(MappedRoomRecord(space_room_id, "Personal Space", matrix_user_id, matrix_user_id))
        for r in self._remote_rooms.values():
            rows.append(MappedRoomRecord(r.room_id, "Remote User Room", r.actor_id, None))
        for (actor_id, matrix_user_id), room_id in self._ghost_dm_rooms.items():
            rows.append(MappedRoomRecord(room_id, "DM", actor_id, matrix_user_id))
        for (actor_id, matrix_user_id), room_id in self._ghost_chat_rooms.items():
            rows.append(MappedRoomRecord(room_id, "Chat", actor_id, matrix_user_id))
        for matrix_user_id, room_id in self._bot_dm_rooms.items():
            rows.append(MappedRoomRecord(room_id, "Notifications", "(bridge bot)", matrix_user_id))
        return rows

    async def register_remote_actor_room(self, record: RemoteActorRoom) -> None:
        # Same reasoning as register_local_actor: a room replacement moves
        # this actor to a new room_id -- drop the old reverse mapping.
        previous = self._remote_rooms.get(record.actor_id)
        if previous is not None and previous.room_id != record.room_id:
            self._remote_rooms_by_room_id.pop(previous.room_id, None)
        if previous is not None:
            # An ordinary re-registration (profile sync, room replace) must
            # never clobber pending_backfill -- only mark_backfill_pending_done
            # is allowed to change it after the row's first creation. See
            # PostgresActorRepository.register_remote_actor_room's identical
            # reasoning.
            record = replace(record, pending_backfill=previous.pending_backfill)
        self._remote_rooms[record.actor_id] = record
        self._remote_rooms_by_room_id[record.room_id] = record
        # Permanent, unlike the two dicts above -- see
        # get_remote_actor_room_history_actor_id's docstring.
        self._remote_room_history[record.room_id] = record.actor_id

    async def get_remote_actor_room_history_actor_id(self, room_id: str) -> str | None:
        return self._remote_room_history.get(room_id)

    async def mark_backfill_pending_done(self, room_id: str) -> None:
        record = self._remote_rooms_by_room_id.get(room_id)
        if record is None:
            return
        updated = replace(record, pending_backfill=False)
        self._remote_rooms[record.actor_id] = updated
        self._remote_rooms_by_room_id[room_id] = updated

    async def record_pending_guild_follow(self, record: PendingGuildFollow) -> None:
        self._pending_guild_follows[record.follow_id] = record

    async def get_pending_guild_follow(self, follow_id: str) -> PendingGuildFollow | None:
        return self._pending_guild_follows.get(follow_id)

    async def remove_pending_guild_follow(self, follow_id: str) -> None:
        self._pending_guild_follows.pop(follow_id, None)

    async def record_guild_membership(self, username: str, guild_actor_id: str) -> None:
        self._guild_memberships[(username, guild_actor_id)] = GuildMembership(
            username=username, guild_actor_id=guild_actor_id
        )

    async def get_guild_membership(self, username: str, guild_actor_id: str) -> GuildMembership | None:
        return self._guild_memberships.get((username, guild_actor_id))

    async def list_guild_memberships(self, username: str) -> list[GuildMembership]:
        return [m for (u, _gid), m in self._guild_memberships.items() if u == username]

    async def is_guild_member(self, guild_actor_id: str) -> bool:
        return any(gid == guild_actor_id for _, gid in self._guild_memberships)

    async def list_guild_members(self, guild_actor_id: str) -> list[str]:
        return [u for (u, gid) in self._guild_memberships if gid == guild_actor_id]

    async def remove_guild_membership(self, username: str, guild_actor_id: str) -> None:
        self._guild_memberships.pop((username, guild_actor_id), None)

    async def set_guild_space(self, guild_actor_id: str, space_room_id: str) -> None:
        self._guild_spaces[guild_actor_id] = space_room_id

    async def get_guild_space(self, guild_actor_id: str) -> str | None:
        return self._guild_spaces.get(guild_actor_id)

    async def get_guild_by_space_room_id(self, space_room_id: str) -> str | None:
        for guild_actor_id, room_id in self._guild_spaces.items():
            if room_id == space_room_id:
                return guild_actor_id
        return None

    async def record_guild_channels(self, guild_actor_id: str, channels: list[tuple[str, str]]) -> None:
        for channel_actor_id, name in channels:
            self._guild_channels[channel_actor_id] = GuildChannel(
                channel_actor_id=channel_actor_id, guild_actor_id=guild_actor_id, name=name
            )

    async def get_guild_channel(self, channel_actor_id: str) -> GuildChannel | None:
        return self._guild_channels.get(channel_actor_id)

    async def get_channel_room(self, channel_actor_id: str) -> ChannelRoom | None:
        return self._channel_rooms.get(channel_actor_id)

    async def get_channel_room_by_room_id(self, room_id: str) -> ChannelRoom | None:
        return self._channel_rooms_by_room_id.get(room_id)

    async def register_channel_room(self, record: ChannelRoom) -> None:
        self._channel_rooms[record.channel_actor_id] = record
        self._channel_rooms_by_room_id[record.room_id] = record

    async def is_channel_member_known(self, room_id: str, member_actor_id: str) -> bool:
        return (room_id, member_actor_id) in self._channel_room_members

    async def record_channel_member(self, room_id: str, member_actor_id: str) -> None:
        self._channel_room_members.add((room_id, member_actor_id))

    async def get_lemmy_community_room(self, community_actor_id: str) -> LemmyCommunityRoom | None:
        return self._lemmy_community_rooms.get(community_actor_id)

    async def get_lemmy_community_room_by_room_id(self, room_id: str) -> LemmyCommunityRoom | None:
        return self._lemmy_community_rooms_by_room_id.get(room_id)

    async def register_lemmy_community_room(self, record: LemmyCommunityRoom) -> None:
        previous = self._lemmy_community_rooms.get(record.community_actor_id)
        if previous is not None:
            # Never clobber pending_backfill on an ordinary re-registration
            # (a resync) -- same reasoning as register_remote_actor_room's
            # identical guard.
            record = replace(record, pending_backfill=previous.pending_backfill)
        self._lemmy_community_rooms[record.community_actor_id] = record
        self._lemmy_community_rooms_by_room_id[record.room_id] = record

    async def mark_lemmy_community_backfill_pending_done(self, room_id: str) -> None:
        record = self._lemmy_community_rooms_by_room_id.get(room_id)
        if record is None:
            return
        updated = replace(record, pending_backfill=False)
        self._lemmy_community_rooms[record.community_actor_id] = updated
        self._lemmy_community_rooms_by_room_id[room_id] = updated

    async def get_group_room(self, group_actor_id: str) -> GroupRoom | None:
        return self._group_rooms.get(group_actor_id)

    async def get_group_room_by_room_id(self, room_id: str) -> GroupRoom | None:
        return self._group_rooms_by_room_id.get(room_id)

    async def register_group_room(self, record: GroupRoom) -> None:
        previous = self._group_rooms.get(record.group_actor_id)
        if previous is not None:
            record = replace(record, pending_backfill=previous.pending_backfill)
        self._group_rooms[record.group_actor_id] = record
        self._group_rooms_by_room_id[record.room_id] = record

    async def mark_group_room_backfill_pending_done(self, room_id: str) -> None:
        record = self._group_rooms_by_room_id.get(room_id)
        if record is None:
            return
        updated = replace(record, pending_backfill=False)
        self._group_rooms[record.group_actor_id] = updated
        self._group_rooms_by_room_id[room_id] = updated

    async def record_federated_event(self, record: FederatedEvent, *, is_primary: bool = True) -> None:
        self._federated_by_matrix_event[record.event_id] = record
        if is_primary:
            self._federated_by_ap_object[record.ap_object_id] = record

    async def get_federated_event_by_matrix_event(self, event_id: str) -> FederatedEvent | None:
        return self._federated_by_matrix_event.get(event_id)

    async def get_federated_event_by_ap_object(self, ap_object_id: str) -> FederatedEvent | None:
        return self._federated_by_ap_object.get(ap_object_id)

    async def delete_federated_event(self, event_id: str) -> None:
        record = self._federated_by_matrix_event.pop(event_id, None)
        if record is not None and self._federated_by_ap_object.get(record.ap_object_id) is record:
            del self._federated_by_ap_object[record.ap_object_id]

    async def has_processed_transaction(self, txn_id: str) -> bool:
        return txn_id in self._processed_txn_ids

    async def mark_transaction_processed(self, txn_id: str) -> None:
        self._processed_txn_ids.add(txn_id)
        self._processed_txn_order.append(txn_id)
        while len(self._processed_txn_order) > _MAX_TRACKED_TRANSACTIONS:
            self._processed_txn_ids.discard(self._processed_txn_order.popleft())

    async def has_processed_matrix_event(self, event_id: str) -> bool:
        return event_id in self._processed_event_ids

    async def mark_matrix_event_processed(self, event_id: str) -> None:
        self._processed_event_ids.add(event_id)
        self._processed_event_order.append(event_id)
        while len(self._processed_event_order) > _MAX_TRACKED_TRANSACTIONS:
            self._processed_event_ids.discard(self._processed_event_order.popleft())

    async def add_pending_delivery(self, record: PendingDelivery) -> None:
        self._last_delivery_id += 1
        self._pending_deliveries[self._last_delivery_id] = replace(record, id=self._last_delivery_id)

    async def list_pending_deliveries(self, host: str, after_id: int, limit: int) -> list[PendingDelivery]:
        return [r for r in self._pending_deliveries.values() if r.host == host and r.id > after_id][:limit]

    async def pending_delivery_hosts(self) -> list[str]:
        return sorted({r.host for r in self._pending_deliveries.values()})

    async def set_pending_delivery_attempts(self, delivery_id: int, attempts: int) -> None:
        if delivery_id in self._pending_deliveries:
            self._pending_deliveries[delivery_id] = replace(self._pending_deliveries[delivery_id], attempts=attempts)

    async def delete_pending_delivery(self, delivery_id: int) -> None:
        self._pending_deliveries.pop(delivery_id, None)

    async def is_media_published(self, mxc_uri: str) -> bool:
        return mxc_uri in self._published_media

    async def mark_media_published(self, mxc_uri: str) -> None:
        self._published_media.add(mxc_uri)

    async def get_last_outage_recovery_at(self) -> float | None:
        return max((row[0] for row in self._outage_recoveries), default=None)

    async def record_outage_recovery(
        self, *, detected_at: float, outage_started_at: int, destinations_affected: int
    ) -> None:
        self._outage_recoveries.append((detected_at, outage_started_at, destinations_affected))

    async def record_reaction(self, record: ReactionRecord) -> None:
        self._reactions_by_activity[record.activity_id] = record
        if record.event_id:
            self._reactions_by_matrix_event[record.event_id] = record
        if record.secondary_event_id:
            self._reactions_by_matrix_event[record.secondary_event_id] = record

    async def claim_reaction(self, record: ReactionRecord) -> bool:
        if record.event_id and record.event_id in self._reactions_by_matrix_event:
            return False
        await self.record_reaction(record)
        return True

    async def get_reaction_by_activity_id(self, activity_id: str) -> ReactionRecord | None:
        return self._reactions_by_activity.get(activity_id)

    async def get_reaction_by_matrix_event(self, event_id: str) -> ReactionRecord | None:
        return self._reactions_by_matrix_event.get(event_id)

    async def remove_reaction(self, activity_id: str) -> None:
        record = self._reactions_by_activity.pop(activity_id, None)
        if record is not None:
            if record.event_id:
                self._reactions_by_matrix_event.pop(record.event_id, None)
            if record.secondary_event_id:
                self._reactions_by_matrix_event.pop(record.secondary_event_id, None)

    async def list_local_reactions(
        self, matrix_user_id: str, target_ap_object_ids: list[str]
    ) -> list[ReactionRecord]:
        targets = set(target_ap_object_ids)
        return [
            record for record in self._reactions_by_activity.values()
            if record.reactor_matrix_user_id == matrix_user_id and record.target_ap_object_id in targets
        ]

    async def list_reactions_on(self, target_ap_object_id: str) -> list[ReactionRecord]:
        return [r for r in self._reactions_by_activity.values() if r.target_ap_object_id == target_ap_object_id]

    async def record_poll_vote(self, record: PollVoteRecord) -> None:
        self._poll_votes_by_activity[record.vote_activity_id] = record

    async def get_poll_vote_by_activity_id(self, vote_activity_id: str) -> PollVoteRecord | None:
        return self._poll_votes_by_activity.get(vote_activity_id)

    async def get_poll_vote_by_matrix_user(
        self, question_ap_object_id: str, matrix_user_id: str
    ) -> PollVoteRecord | None:
        for record in self._poll_votes_by_activity.values():
            if record.question_ap_object_id == question_ap_object_id and record.matrix_user_id == matrix_user_id:
                return record
        return None

    async def get_custom_emoji_mxc(self, source_url: str) -> str | None:
        return self._custom_emoji.get(source_url)

    async def record_custom_emoji_mxc(self, source_url: str, mxc_url: str, name: str | None = None) -> None:
        self._custom_emoji.setdefault(source_url, mxc_url)
        existing = self._custom_emoji_source.get(mxc_url)
        if existing is None:
            self._custom_emoji_source[mxc_url] = (source_url, name)
        elif existing[1] is None and name:
            self._custom_emoji_source[mxc_url] = (existing[0], name)

    async def get_custom_emoji_source(self, mxc_url: str) -> tuple[str, str | None] | None:
        return self._custom_emoji_source.get(mxc_url)

    async def get_kv_value(self, key: str) -> str | None:
        return self._custom_emoji.get(key)

    async def set_kv_value(self, key: str, value: str) -> None:
        self._custom_emoji[key] = value

    async def delete_kv_value(self, key: str) -> bool:
        return self._custom_emoji.pop(key, None) is not None

    async def list_kv_values(self, prefix: str, limit: int = 1000) -> dict[str, str]:
        found = {k: v for k, v in sorted(self._custom_emoji.items()) if k.startswith(prefix)}
        return dict(list(found.items())[:limit])

    async def get_custom_emoji_mxc_by_source_prefix_and_name(self, source_prefix: str, name: str) -> str | None:
        for mxc_url, (source_url, stored_name) in self._custom_emoji_source.items():
            if source_url.startswith(source_prefix) and stored_name == name:
                return mxc_url
        return None

    async def get_custom_emoji_by_reaction_event_ids(self, event_ids: list[str]) -> dict[str, str]:
        result = {}
        for event_id in event_ids:
            record = self._reactions_by_matrix_event.get(event_id)
            if record is not None and record.custom_emoji_mxc:
                result[event_id] = record.custom_emoji_mxc
        return result

    async def record_resolved_emoji(self, subject_id: str, shortcode: str, mxc_url: str) -> None:
        self._resolved_emoji.setdefault(subject_id, {}).setdefault(shortcode, mxc_url)

    async def get_resolved_emoji(self, subject_id: str) -> dict[str, str]:
        return dict(self._resolved_emoji.get(subject_id, {}))

    async def get_ghost_profile(self, actor_id: str) -> GhostProfile | None:
        return self._ghost_profiles.get(actor_id)

    async def get_ghost_profile_by_mxid(self, mxid: str) -> GhostProfile | None:
        for profile in self._ghost_profiles.values():
            if profile.mxid == mxid:
                return profile
        return None

    async def record_ghost_profile(self, profile: GhostProfile) -> None:
        self._ghost_profiles[profile.actor_id] = profile

    async def get_user_space(self, matrix_user_id: str) -> str | None:
        return self._user_spaces.get(matrix_user_id)

    async def register_user_space(self, matrix_user_id: str, space_room_id: str) -> None:
        self._user_spaces[matrix_user_id] = space_room_id

    async def get_backstage_space(self) -> str | None:
        return self._backstage_space

    async def register_backstage_space(self, space_room_id: str) -> None:
        self._backstage_space = space_room_id

    async def get_bot_dm_room(self, matrix_user_id: str) -> str | None:
        return self._bot_dm_rooms.get(matrix_user_id)

    async def register_bot_dm_room(self, matrix_user_id: str, room_id: str) -> None:
        self._bot_dm_rooms[matrix_user_id] = room_id

    async def get_bot_dm_room_owner(self, room_id: str) -> str | None:
        for matrix_user_id, dm_room_id in self._bot_dm_rooms.items():
            if dm_room_id == room_id:
                return matrix_user_id
        return None

    async def get_bot_dm_room_owners(self, room_id: str) -> list[str]:
        return sorted(user for user, dm_room_id in self._bot_dm_rooms.items() if dm_room_id == room_id)

    async def get_ghost_dm_room(self, actor_id: str, matrix_user_id: str) -> str | None:
        return self._ghost_dm_rooms.get((actor_id, matrix_user_id))

    async def register_ghost_dm_room(
        self, actor_id: str, matrix_user_id: str, room_id: str, local_username: str
    ) -> None:
        self._ghost_dm_rooms[(actor_id, matrix_user_id)] = room_id
        self._ghost_dm_room_ids.add(room_id)
        self._ghost_dm_room_history[room_id] = (actor_id, matrix_user_id)
        # Stamped once, never changed by a later call for the same room_id.
        self._ghost_dm_room_local_username.setdefault(room_id, local_username)

    async def get_ghost_dm_room_local_username(self, room_id: str) -> str | None:
        return self._ghost_dm_room_local_username.get(room_id)

    async def get_ghost_dm_room_history(self, room_id: str) -> tuple[str, str] | None:
        return self._ghost_dm_room_history.get(room_id)

    async def is_ghost_dm_room(self, room_id: str) -> bool:
        return room_id in self._ghost_dm_room_ids

    async def get_ghost_dm_room_actor_id(self, room_id: str) -> str | None:
        for (actor_id, _matrix_user_id), dm_room_id in self._ghost_dm_rooms.items():
            if dm_room_id == room_id:
                return actor_id
        return None

    async def get_ghost_dm_room_matrix_user_id(self, room_id: str) -> str | None:
        for (_actor_id, matrix_user_id), dm_room_id in self._ghost_dm_rooms.items():
            if dm_room_id == room_id:
                return matrix_user_id
        return None

    async def get_ghost_dm_room_ids_for_actor(self, actor_id: str) -> list[str]:
        return [
            dm_room_id
            for (room_actor_id, _matrix_user_id), dm_room_id in self._ghost_dm_rooms.items()
            if room_actor_id == actor_id
        ]

    async def list_ghost_dm_rooms_for_user(self, matrix_user_id: str) -> list[str]:
        return [
            dm_room_id
            for (_actor_id, room_matrix_user_id), dm_room_id in self._ghost_dm_rooms.items()
            if room_matrix_user_id == matrix_user_id
        ]

    async def get_ghost_chat_room(self, actor_id: str, matrix_user_id: str) -> str | None:
        return self._ghost_chat_rooms.get((actor_id, matrix_user_id))

    async def register_ghost_chat_room(
        self, actor_id: str, matrix_user_id: str, room_id: str, local_username: str
    ) -> None:
        self._ghost_chat_rooms[(actor_id, matrix_user_id)] = room_id
        self._ghost_chat_room_ids.add(room_id)
        self._ghost_chat_room_history[room_id] = (actor_id, matrix_user_id)
        self._ghost_chat_room_local_username.setdefault(room_id, local_username)

    async def get_ghost_chat_room_local_username(self, room_id: str) -> str | None:
        return self._ghost_chat_room_local_username.get(room_id)

    async def get_ghost_chat_room_history(self, room_id: str) -> tuple[str, str] | None:
        return self._ghost_chat_room_history.get(room_id)

    async def is_ghost_chat_room(self, room_id: str) -> bool:
        return room_id in self._ghost_chat_room_ids

    async def get_ghost_chat_room_actor_id(self, room_id: str) -> str | None:
        for (actor_id, _matrix_user_id), chat_room_id in self._ghost_chat_rooms.items():
            if chat_room_id == room_id:
                return actor_id
        return None

    async def get_ghost_chat_room_matrix_user_id(self, room_id: str) -> str | None:
        for (_actor_id, matrix_user_id), chat_room_id in self._ghost_chat_rooms.items():
            if chat_room_id == room_id:
                return matrix_user_id
        return None

    async def get_ghost_chat_room_ids_for_actor(self, actor_id: str) -> list[str]:
        return [
            chat_room_id
            for (room_actor_id, _matrix_user_id), chat_room_id in self._ghost_chat_rooms.items()
            if room_actor_id == actor_id
        ]

    async def list_ghost_chat_rooms_for_user(self, matrix_user_id: str) -> list[str]:
        return [
            chat_room_id
            for (_actor_id, room_matrix_user_id), chat_room_id in self._ghost_chat_rooms.items()
            if room_matrix_user_id == matrix_user_id
        ]
