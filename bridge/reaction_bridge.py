"""Federates Matrix reactions (and their removal) out to the fediverse post
they're annotating.

Triggered for every ``m.reaction`` event the AppService receives: if it
annotates a Matrix event that mirrors, or is itself chained from, a
fediverse post (tracked via ``ActorRepository.record_federated_event``),
this builds a ``Like`` (a bare "favorite", maximally Mastodon-compatible --
sent for a thumbs up in any skin tone, since that's the one Matrix reaction
that most directly maps to what a favorite/like button conventionally
means, regardless of which specific tone was picked) or ``EmojiReact``
(Pleroma/Misskey/Akkoma extension, carries the actual emoji in ``content``,
for every other emoji, so those clients still show the specific emoji
reacted with instead of it being silently collapsed into a generic
favorite) activity addressed to that post's author, signed with the
reacting Matrix user's own linked Profile Room actor. Reacting with the
clockwise-arrows emoji (see ``_REPOST_EMOJIS``) specifically is
this bridge's repost shorthand instead -- sent as a real ``Announce`` (see
``send_repost``, also shared with the ``;repost`` command in
``bridge.commands``) rather than a Like/EmojiReact, fanned out to the
reposter's own followers AND delivered directly to the original author.

Also handles the reverse: a Matrix redaction of a reaction the bridge itself
sent out earlier is federated as an ``Undo``, so un-reacting (or un-reposting)
works too. Both directions record a ``ReactionRecord`` (see
``bridge.repository``) so the two can find each other -- this applies just
as well to a repost recorded via the ``;repost`` command, keyed to that
command message's own event id instead of a reaction event's, so redacting
either one undoes it.

The reacted-to post's author might be a DIFFERENT local bridge user rather
than a genuinely remote account (reacting inside their Profile Room, which
you can be a member of without owning it) -- delivered via
``bridge.note_mirroring.deliver_to_actor_or_followers``, which reaches
THEIR real followers instead of a self-HTTP round trip to their own inbox
(which would just loop back into our own inbound handler and be dropped
there; see that function's docstring). Delivery is accordingly always
best-effort now rather than gating on a single success/failure, so both a
reaction and its later removal always record their own bookkeeping
regardless of how delivery went.
"""

from __future__ import annotations

import html
import logging
import time
import uuid
from datetime import datetime, timezone

from fastapi import Request

from bridge.activitypub.models import AS_PUBLIC, Activity, Note
from bridge.activitypub.urls import actor_url, followers_url, main_key_id, media_url
from bridge.commands import is_foreign_bridge_user
from bridge.allowed_posters import poster_identity
from bridge.shadow_identity import is_third_party_still_allowed, shadow_created_notice
from bridge.inbox_dispatch import _fetch_post_preview, _notify_post_owner, build_preview_media_content, quote_block_html
from bridge.matrix_links import matrix_to_link
from bridge.media import build_ap_attachment
from bridge.msc4501_records import (
    cancel_held_reaction_repost,
    forget_reaction_repost,
    hold_reaction_repost,
    repost_reaction_grace_seconds,
)
from bridge.note_mirroring import (
    PER_MESSAGE_PROFILE_FIELD,
    SOCIAL_BODY_FIELD,
    SOCIAL_FORMATTED_BODY_FIELD,
    SOCIAL_REL_TYPE_REPLY,
    SOCIAL_REL_TYPE_REPOST,
    SOCIAL_RELATES_TO_FIELD,
    actor_html_with_avatar,
    build_sibling_note,
    deliver_to_actor_or_followers,
    resolve_actor_matrix_identity,
    resolve_cross_bridge_handle,
    sibling_author_name,
    social_relates_to,
)
from bridge.post_counts import refresh_counts
from bridge.repository import ActorRecord, FederatedEvent, ReactionRecord
from bridge.synapse_client import SynapseError
from bridge.domain_bots import is_own_bot

logger = logging.getLogger(__name__)

# The ONLY emoji sent as a plain `Like` (for maximum compatibility with
# software, e.g. Mastodon, that only understands a bare favorite with no
# choice of emoji) rather than an `EmojiReact` carrying the actual emoji --
# deliberately narrow (everything else is a distinct reaction and should be
# sent as one instead of being silently collapsed into a generic favorite),
# but a thumbs up is still recognized as this same one favorite regardless
# of skin tone -- user-requested 2026-09-26: the tone is a rendering choice
# on top of "thumbs up", not a different reaction, so a toned one should
# federate as a Like exactly like the plain one already does, not as a
# distinct EmojiReact. See _SKIN_TONE_MODIFIERS below.
_THUMBS_UP = "\U0001F44D"
# Only ever a distinct reaction (a real ``Dislike``, see
# maybe_federate_reaction) when the target is a PeerTube-channel video.
# For an ordinary post, a plain thumbs-down still goes out as an EmojiReact
# same as before, since there's no "dislike a post" concept anywhere else
# in this bridge or the wider fediverse convention it follows.
_THUMBS_DOWN = "\U0001F44E"
_VARIATION_SELECTOR_16 = "️"
# Unicode's 5 Fitzpatrick skin-tone modifiers (light to dark) -- appended
# directly after a base emoji like a plain thumbs up to pick its rendered
# tone, e.g. "\U0001F44D\U0001F3FD" for a medium-toned one. Stripped in
# _is_favorite_emoji so every tone of thumbs up is recognized as the same
# favorite, same as the bare variation selector already is.
_SKIN_TONE_MODIFIERS = "\U0001F3FB\U0001F3FC\U0001F3FD\U0001F3FE\U0001F3FF"

# The clockwise-arrows symbol reposts -- a common "retweet/boost" convention
# across other Matrix<->fediverse bridges and clients' own quick-react
# suggestions, and also the emoji this bridge's own repost renderings
# are prefixed with (see bridge.commands._handle_repost,
# bridge.reaction_bridge.send_repost), so reacting with the same symbol the
# bridge itself already uses to mean "reposted" reads as the more
# discoverable/obvious choice. The recycling symbol (♻) used to also work
# here but was dropped -- keeping just one canonical repost emoji avoids any
# ambiguity about which reaction "really" means repost.
_REPOST_EMOJIS = ("\U0001F501",)


def _is_favorite_emoji(key: str) -> bool:
    """Whether ``key`` is a thumbs up in any skin tone (or none) --
    optionally followed by the emoji-presentation variation selector
    (harmless, some clients append it even where it isn't needed) and/or a
    Fitzpatrick skin-tone modifier (see ``_SKIN_TONE_MODIFIERS``), both
    stripped before comparing so every tone counts as the same favorite."""
    stripped = key.replace(_VARIATION_SELECTOR_16, "")
    for modifier in _SKIN_TONE_MODIFIERS:
        stripped = stripped.replace(modifier, "")
    return stripped == _THUMBS_UP


def _is_thumbs_down_emoji(key: str) -> bool:
    """Same check as ``_is_favorite_emoji``, for the plain (non-skin-toned)
    thumbs down."""
    return key.replace(_VARIATION_SELECTOR_16, "") == _THUMBS_DOWN


def _is_repost_emoji(key: str) -> bool:
    """Whether ``key`` is one of ``_REPOST_EMOJIS`` (optionally followed by
    the variation selector -- see ``_is_favorite_emoji``), this bridge's
    reaction shorthand for reposting a post instead of merely reacting to
    it."""
    return key.replace(_VARIATION_SELECTOR_16, "") in _REPOST_EMOJIS


# MSC4027 (custom images in reactions): a supporting client reacts with an
# m.relates_to.key that's an mxc:// URI (the image itself) instead of a
# unicode emoji/shortcode, plus a top-level shortcode field for alt text --
# stable "shortcode", falling back to Beeper's older unstable
# "com.beeper.reaction.shortcode" (both confirmed against Element's own
# current source, matrix-react-sdk's reactionShortcode.ts/
# ReactionsRowButtonViewModel.ts: `content.startsWith("mxc://")` is
# literally how it decides whether to render an image). No config gate on
# this (outbound) direction -- unlike the inbound one in
# bridge.inbox_dispatch, which changes what OTHER Matrix clients render for
# an existing reaction and so defaults off, this only ever fires for a
# reaction a Matrix user chose to send using an image pack in the first
# place; there's no plain-emoji reaction this could regress instead.
_REACTION_SHORTCODE_FIELD = "shortcode"
_REACTION_SHORTCODE_FIELD_LEGACY = "com.beeper.reaction.shortcode"


def _is_custom_image_reaction_key(key: str) -> bool:
    return key.startswith("mxc://")


def _reaction_shortcode(content: dict, key: str) -> str:
    """The AP-side custom-emoji shortcode (``:name:``) for a Matrix
    MSC4027 custom-image reaction's own ``content`` -- from the event's
    own ``shortcode``/``com.beeper.reaction.shortcode`` field if the
    sending client set one (Element always does), else derived from the
    image's own media id so the fediverse side still gets SOME
    distinguishing text rather than a blank/meaningless one."""
    shortcode = content.get(_REACTION_SHORTCODE_FIELD) or content.get(_REACTION_SHORTCODE_FIELD_LEGACY)
    text = shortcode.strip() if isinstance(shortcode, str) and shortcode.strip() else key.rsplit("/", 1)[-1]
    return text if text.startswith(":") and text.endswith(":") else f":{text.strip(':')}:"


# Per MSC4501, a caption-less repost is TWO Matrix events for one logical
# action: the 🔁 reaction (which alone already triggers send_repost below)
# and a separate org.matrix.msc4501.social.relates_to record an MSC4501
# client posts into the reposter's OWN Profile Room (see
# bridge.profile_posts._maybe_suppress_msc4501_repost_record). When that
# record lands in the SAME room send_repost would post its own "you
# reposted" card into, the two are redundant -- Haven's own native record
# already shows the reposted content there. Arrival order between the two
# isn't guaranteed, so this coordinates both directions with a short-lived
# in-process dict (not persisted -- losing it across a restart just means
# one redundant card slips through right after, harmless): keyed by
# (reposter's own matrix user id, the REPOSTED post's own matrix event id --
# available as ``parent.event_id`` in send_repost, and directly as
# ``relates_to["event_id"]`` on the native record, so no extra lookup is
# needed on either side to agree on the same key).
_REPOST_CARD_DEDUP_WINDOW_SECONDS = 15.0
_native_repost_record_seen_at: dict[tuple[str, str], tuple[float, bool]] = {}  # -> (seen_at, is_quote)
_pending_repost_card: dict[tuple[str, str], tuple[str, str, float]] = {}  # -> (room_id, card_event_id, posted_at)


async def note_msc4501_native_repost(
    request: Request, *, reposter_matrix_user_id: str, reposted_event_id: str, is_quote: bool = False,
) -> None:
    """Called by ``bridge.profile_posts`` when an MSC4501-native repost
    record lands in the reposter's own Profile Room -- either a
    caption-less one (``is_quote=False``, see
    ``_maybe_suppress_msc4501_repost_record``) or a captioned quote-post
    (``is_quote=True``, see ``_maybe_handle_msc4501_quote_post``, which
    already fully federates its own ``Create``/``quote_uri`` for this
    repost). Records that this exact repost now has a native record
    covering it -- ``send_repost`` checks ``is_quote`` itself to decide
    whether its OWN Announce should even fire at all (never, for a quote --
    see that function's own reasoning) or just skip its redundant "you
    reposted" notice card (a caption-less repost -- the Announce is still
    the only actual federated action for that case).
    Retroactively redacts send_repost's own "you reposted" card if it
    already got posted moments earlier (the reaction having arrived
    first) -- either way, only one of the two Matrix-side records ever
    ends up visible. Can't retroactively un-send an Announce that already
    went out over federation by the time this runs, though -- see
    send_repost's own docstring for that residual, accepted race."""
    key = (reposter_matrix_user_id, reposted_event_id)
    now = time.monotonic()
    _native_repost_record_seen_at[key] = (now, is_quote)
    pending = _pending_repost_card.pop(key, None)
    if pending is None:
        return
    room_id, card_event_id, posted_at = pending
    if now - posted_at > _REPOST_CARD_DEDUP_WINDOW_SECONDS:
        return  # too long ago to safely assume it's the SAME repost action
    config = request.app.state.config
    bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    try:
        await request.app.state.synapse.redact_event(
            room_id, card_event_id, reason="Redundant with MSC4501 native repost record", as_user_id=bot_mxid,
        )
    except SynapseError:
        logger.warning("Failed to redact redundant repost card %s", card_event_id, exc_info=True)


async def _build_per_message_profile(request: Request, actor_record: ActorRecord) -> dict | None:
    """MSC4144 ``com.beeper.per_message_profile`` (unstable prefix, since
    the MSC isn't accepted yet) for a message the bridge sends as itself
    on behalf of ``actor_record``'s own identity, like ``send_repost``'s
    "you reposted" card. Reads the Profile Room's live
    ``m.room.name``/``m.room.avatar`` state, so it always matches their
    real profile. ``id`` is their real MXID, per the MSC's own grouping
    semantics.

    Returns None if the setting is off or ``actor_record`` has no room.
    Best-effort otherwise: a failed state fetch just omits that field."""
    config = request.app.state.config
    if not config.bridge.msc4144_per_message_profiles or not actor_record.room_id:
        return None

    synapse = request.app.state.synapse
    bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    profile: dict = {"id": actor_record.matrix_user_id}

    try:
        name_state = await synapse.get_room_state(actor_record.room_id, "m.room.name", "", as_user_id=bot_mxid)
    except SynapseError:
        name_state = {}
    name = name_state.get("name")
    if name:
        profile["displayname"] = name

    try:
        avatar_state = await synapse.get_room_state(actor_record.room_id, "m.room.avatar", "", as_user_id=bot_mxid)
    except SynapseError:
        avatar_state = {}
    avatar_mxc = avatar_state.get("url")
    if avatar_mxc:
        profile["avatar_url"] = avatar_mxc

    return profile


async def send_repost(
    request: Request,
    *,
    actor_record: ActorRecord,
    parent: FederatedEvent,
    matrix_event_id: str | None,
    room_id: str,
    reactor_matrix_user_id: str,
) -> str:
    """Builds, delivers, and records an ``Announce`` of ``parent`` (a
    "repost"/"boost" in Mastodon's own terms) signed as ``actor_record``.

    Shared by both ways of triggering one: reacting to a federated post with
    the clockwise-arrows emoji (see ``maybe_federate_reaction``)
    and a caption-less ``;repost``/``;boost`` command (see
    ``bridge.commands._handle_repost``) -- they only differ in what
    ``matrix_event_id`` ends up being (the reaction event itself, vs. the
    command message that triggered it).

    Also posts a "X reposted Y's post" rendering (bold names, pills -- see
    ``actor_html_with_avatar`` and ``bridge.commands._handle_repost``'s
    identical reasoning) into ``actor_record``'s OWN Profile Room,
    regardless of which room the repost was actually triggered from --
    reacting with the emoji happens wherever the post itself lives (often
    someone else's Remote User Room), which isn't the reposter's own
    timeline and has none of their own followers watching it. That card
    also carries a real MSC4144 per-message profile (see
    ``_build_per_message_profile``), so it reads as ``actor_record``'s own
    action rather than the generic bridge bot.

    Both of those -- ``matrix_event_id`` AND this Profile Room rendering's
    own event id -- are recorded together as a SINGLE ``ReactionRecord``
    (``event_id``/``secondary_event_id`` respectively, see that field's own
    docstring), so redacting EITHER one works to undo the repost: this is
    deliberate, not a shortcut, since a Profile Room follower has no way to
    redact a reaction/command message that happened in a different room
    entirely, and the person who reposted may not remember/still have
    access to it either. ``maybe_federate_reaction_removal`` un-does *any*
    tracked reaction purely by matrix event id, without needing to know it
    was actually an Announce.

    Returns the ``Announce`` activity's own id, or ``""`` if it was skipped
    entirely (see the quote-post check immediately below).
    """
    repository = request.app.state.repository
    config = request.app.state.config
    base = config.bridge.public_base_url

    # A genuine MSC4501-native QUOTE-post (caption + relates_to) for this
    # exact repost already went out as its own Create/quote_uri (see
    # bridge.profile_posts._maybe_handle_msc4501_quote_post) -- an Announce
    # on top would be a second, redundant (and caption-less) federated
    # action for one logical repost, not a legitimate additional one. Only
    # short-circuits for a captioned (is_quote=True) native record; a bare
    # one is Matrix-only bookkeeping with no AP action of its own (see
    # _maybe_suppress_msc4501_repost_record), so THIS function's Announce
    # remains the only actual federated action for that case and must
    # still fire.
    #
    # If the paired 🔁 reaction happens to arrive BEFORE the quote-post's
    # own relates_to record, this check misses (nothing recorded yet) and
    # an incorrect bare Announce goes out before the quote-post code ever
    # runs -- note_msc4501_native_repost still redacts this function's own
    # Matrix-side notice card retroactively in that case, but the Announce
    # itself, once delivered, can't be un-sent. Same class of unfixable
    # ordering race as this module's other two-events-one-action
    # coordination; left as a known, accepted gap rather than guessed-at.
    repost_dedup_key = (reactor_matrix_user_id, parent.event_id)
    seen = _native_repost_record_seen_at.get(repost_dedup_key)
    already_has_native_record = seen is not None and time.monotonic() - seen[0] < _REPOST_CARD_DEDUP_WINDOW_SECONDS
    if already_has_native_record and seen[1]:
        return ""

    # Same reasoning as maybe_federate_reaction: a mirrored repost's own
    # ap_object_id/author_actor_id name the Announce activity and its
    # reposter, not the actual post being reposted -- reposting THAT
    # message again should still reach (and re-repost) the original
    # post/author, not the intermediate repost.
    target_object_id = parent.reposted_object_id or parent.ap_object_id
    target_author_actor_id = parent.reposted_author_actor_id or parent.author_actor_id

    own_actor_id = actor_url(base, actor_record.username)
    activity_id = f"{own_actor_id}/announces/{uuid.uuid4().hex}"

    # Claimed HERE, before any of the slow work below (delivery to a
    # many-follower reposter can take minutes -- see
    # deliver_to_actor_or_followers), not just recorded at the end --
    # see ActorRepository.claim_reaction's own docstring for the
    # duplicate-Announce race this closes. matrix_event_id is always set
    # by both real callers (the reaction event itself, or the ;repost
    # command message), so this is never skipped.
    if matrix_event_id and not await repository.claim_reaction(
        ReactionRecord(
            activity_id=activity_id, room_id=room_id, event_id=matrix_event_id,
            target_ap_object_id=target_object_id, reactor_matrix_user_id=reactor_matrix_user_id,
        )
    ):
        return ""

    announce_activity = Activity(
        id=activity_id,
        type="Announce",
        actor=own_actor_id,
        object=target_object_id,
        published=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        to=[followers_url(base, actor_record.username)],
        cc=[AS_PUBLIC, target_author_actor_id],
    )
    activity_dict = announce_activity.to_dict()

    # A visible record of the repost in the reposter's OWN Profile Room --
    # not just the (otherwise silent, for the emoji-reaction trigger) AP
    # side -- so anyone following that room (see the room's own purpose:
    # it doubles as this user's public timeline) sees it happened, same
    # reasoning as bridge.commands._handle_repost's own profile notice.
    # Sent BEFORE record_reaction below so its own event id can be recorded
    # as ReactionRecord.secondary_event_id -- redacting THIS message undoes
    # the repost exactly like redacting the original reaction/command
    # message would.
    #
    # Deliberately built and sent BEFORE the two deliver_to_actor_or_followers
    # calls below, not after -- delivery is sequential, one HTTP POST per
    # recipient, each allowed up to config.federation.request_timeout before
    # giving up, so with several followers (or a slow/unreachable inbox) it
    # can easily take a minute or more. already_has_native_record's whole
    # point is catching an MSC4501 native record (see
    # note_msc4501_native_repost) that arrived moments earlier in the SAME
    # room -- if this check only ran after delivery finished, it would miss
    # native records well outside _REPOST_CARD_DEDUP_WINDOW_SECONDS purely
    # because delivery took too long, not because the two were ever
    # unrelated (confirmed live 2026-07-12: a repost with several followers
    # took ~74s to reach this point, so a native record posted seconds
    # earlier had already aged out of the window by the time this ran).
    # Delivery's own success/failure never gated the notice anyway (see
    # deliver_to_actor_or_followers's docstring -- best-effort throughout),
    # so nothing about correctness depends on this order.
    notice_event_id: str | None = None
    if actor_record.room_id and not already_has_native_record:
        preview_target = await repository.get_federated_event_by_ap_object(target_object_id) or parent
        # preview_full_content otherwise unused here -- content_inline=True
        # below means this card's own attached media stands in for it, no
        # separate copy needed (see that assignment's own comment) -- EXCEPT
        # for the external_url read right below, which needs whatever the
        # original mirrored post's own content carried.
        preview_text, preview_full_content, preview_image, preview_video = await _fetch_post_preview(
            request, preview_target
        )
        post_link = matrix_to_link(preview_target.room_id, preview_target.event_id, via=[config.synapse.server_name])

        # preview_text alongside preview media means the post had BOTH
        # media and a real caption (_fetch_post_preview only returns
        # caption-worthy text for media posts) -- quote the caption AND
        # attach the media preview, so neither half of the post vanishes
        # from the card (confirmed live 2026-07-03: a captioned image's
        # repost card showed neither the caption nor a working embed).
        quote_html = quote_block_html(preview_text, preview_full_content)

        _, reposter_html = await actor_html_with_avatar(request, own_actor_id)
        original_handle, original_author_html = await actor_html_with_avatar(request, target_author_actor_id)
        original_sender: str | None = None
        original_displayname: str | None = None
        if target_author_actor_id:
            _, original_displayname, original_sender = await resolve_actor_matrix_identity(
                request, target_author_actor_id
            )

        plain_body_full = f"\U0001F501 reposted {original_handle}'s post:"
        if preview_text:
            plain_body_full += f"\n> {preview_text}"
        plain_body_full += f"\n{post_link}"

        post_pill_html = f'<a href="{html.escape(post_link, quote=True)}">post</a>'
        formatted_caption = (
            f"<p>\U0001F501 {reposter_html} reposted {original_author_html}'s {post_pill_html}:</p>{quote_html}"
        )

        # Used to deliberately never set org.matrix.msc4501.social.relates_to
        # on this notice at all, since relates_to's whole point is telling an
        # MSC4501-aware client "here's the reposted post's own real content,
        # go render that instead of duplicating it inline" -- but this
        # notice's own body/formatted_body already embeds a full copy, so a
        # NAIVE relates_to just made ordinary (non-MSC4501) clients render
        # the same post twice (confirmed live 2026-07-09).
        #
        # Since then, MSC4501 gained SOCIAL_BODY_FIELD/SOCIAL_FORMATTED_BODY_FIELD:
        # a compliant client renders THOSE in body/formatted_body's place
        # instead of duplicating anything, so there's no longer a reason to
        # withhold relates_to here -- same combo _build_repost_message
        # already uses for a mirrored repost (user-requested, 2026-10-02:
        # this notice card was the one remaining repost rendering without
        # MSC4501 info at all). Per the MSC, body becomes nothing but the
        # bare permalink once relates_to is actually attached (formatted_body
        # keeps the full "🔁 reposted X's post" card regardless -- only an
        # MSC4501-aware client parses plain body for this at all).
        #
        # content_inline=True (not a separate content= copy) -- per the
        # MSC's own example and _build_repost_message's already-working
        # identical convention: it tells a compliant client to treat THIS
        # event's own content (the preview_image/preview_video attached via
        # build_preview_media_content below, genuinely sourced from the
        # reposted post itself, just scaled down for a compact card) as the
        # repost's real content, rather than expecting a separate
        # relates_to.content copy. A first attempt at this (2026-10-02)
        # used content= instead, on the theory that this card's own preview
        # was too condensed to assert as "the full copy" -- confirmed
        # against a real MSC4501 client that content= (not content_inline)
        # was the actual cause of the client showing the reposted text
        # twice, not social.body carrying real text (a second, wrong
        # theory tried immediately after, also reverted the same day).
        use_relates_to = config.bridge.set_msc4501_relates_to and original_sender is not None
        plain_body = post_link if use_relates_to else plain_body_full
        notice_content = build_preview_media_content(
            plain_body=plain_body,
            formatted_caption=formatted_caption,
            preview_image=preview_image, preview_video=preview_video,
        )
        # A real web permalink for the ORIGINAL post, same field/convention
        # as every mirrored post already carries (bridge.note_mirroring.
        # source_post_url) -- a sibling bridge sharing this room (e.g. the
        # Bluesky bridge mirroring an AP-side repost back out) reads this
        # to build its own link card, without needing its own separate
        # fetch of the original event (which only works at all while the
        # room it lives in is world-readable). Set regardless of whether
        # social.relates_to is attached -- a non-MSC4501-aware sibling
        # bridge has no other way to find this. Prefers whatever the
        # ORIGINAL mirrored post's own content already carried (set when
        # IT was first mirrored in) over target_object_id, since many AP
        # implementations' real human-viewable permalink differs from
        # their bare object id.
        notice_content["external_url"] = preview_full_content.get("external_url") or target_object_id
        if use_relates_to:
            notice_content[SOCIAL_RELATES_TO_FIELD] = social_relates_to(
                SOCIAL_REL_TYPE_REPOST,
                event_id=preview_target.event_id, room_id=preview_target.room_id,
                sender=original_sender, displayname=original_displayname,
                via=[config.synapse.server_name], content_inline=True,
            )
            # The reposted post's own real caption (not this message's own
            # commentary -- there never is any on this path) -- omitted
            # entirely for a caption-less/media-only repost, same as
            # _build_repost_message's identical guard: an empty
            # social.body/formatted_body would be pure noise, not a
            # disambiguation a compliant client actually needs.
            #
            # preview_text (used above for the human-readable quote_block_html/
            # plain_body_full blockquote) is deliberately truncated to
            # _PREVIEW_TEXT_LIMIT -- fine for a glanceable card, but a
            # compliant MSC4501 client treating social.body/formatted_body as
            # the reposted post's real content needs the genuine full text,
            # not "…"-cut-off mid-word/mid-link (reported live: a verifier
            # compared this snapshot against the real post and flagged the
            # truncation as a possible forgery). preview_full_content is the
            # reposted event's own untouched content dict (see
            # _fetch_post_preview's docstring), so prefer ITS OWN
            # SOCIAL_BODY_FIELD/SOCIAL_FORMATTED_BODY_FIELD when it has one --
            # that's already exactly the quoter's own comment with any
            # "RT: <link>" quote-post fallback line stripped out (see
            # _strip_quote_tail/_strip_quote_tail_html), so reusing it here
            # keeps this snapshot and the original in sync instead of
            # re-deriving (and risking re-diverging from) that same stripping
            # logic. Only an ordinary, non-quote post -- which never had a
            # reason to set those fields itself -- falls back to its own
            # plain body/formatted_body, still the full untruncated text.
            if SOCIAL_BODY_FIELD in preview_full_content:
                social_body = preview_full_content.get(SOCIAL_BODY_FIELD) or ""
                social_formatted_body = preview_full_content.get(SOCIAL_FORMATTED_BODY_FIELD) or (
                    html.escape(social_body) if social_body else ""
                )
            else:
                social_body = (preview_full_content.get("body") or "").strip()
                social_formatted_body = preview_full_content.get("formatted_body") or (
                    html.escape(social_body) if social_body else ""
                )
            if social_body:
                notice_content[SOCIAL_BODY_FIELD] = social_body
                notice_content[SOCIAL_FORMATTED_BODY_FIELD] = social_formatted_body
        per_message_profile = await _build_per_message_profile(request, actor_record)
        if per_message_profile is not None:
            notice_content[PER_MESSAGE_PROFILE_FIELD] = per_message_profile
        bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
        try:
            notice_event_id = await request.app.state.synapse.send_message_event(
                actor_record.room_id, notice_content, as_user_id=bot_mxid,
            )
            # If the MSC4501 native record for this SAME repost shows up in
            # the next few seconds (see this module's own dedup-window
            # comment above), note_msc4501_native_repost finds this and
            # redacts it as redundant.
            _pending_repost_card[repost_dedup_key] = (actor_record.room_id, notice_event_id, time.monotonic())
        except SynapseError:
            logger.warning("Failed to post repost notice in %s", actor_record.room_id, exc_info=True)

    # Fans out to the reposter's OWN followers -- deliver_to_actor_or_followers
    # resolves a local actor id to exactly that (see its docstring) -- since
    # a repost is a public act that should show up for them, same as an
    # ordinary top-level post.
    await deliver_to_actor_or_followers(
        request,
        target_actor_id=own_actor_id,
        activity=activity_dict,
        key_id=main_key_id(base, actor_record.username),
        private_key_pem=actor_record.private_key_pem,
    )
    # Separately reaches the original author directly, so they're notified
    # of the repost even if they don't already follow the reposter back (the
    # common case) -- deliver_to_actor_or_followers again handles the
    # original author turning out to be another local bridge user instead
    # of a genuinely remote one.
    if target_author_actor_id and target_author_actor_id != own_actor_id:
        await deliver_to_actor_or_followers(
            request,
            target_actor_id=target_author_actor_id,
            activity=activity_dict,
            key_id=main_key_id(base, actor_record.username),
            private_key_pem=actor_record.private_key_pem,
        )
        # When the reposted post is itself a LOCAL user's own post, the
        # delivery above never reaches a real inbox to notify them through
        # -- it loops back into our own inbound handler and is dropped
        # (see deliver_to_actor_or_followers's own docstring), so unlike a
        # remote repost (notified via the ordinary inbound Announce path,
        # _handle_announce_locked's own _notify_post_owner call) a local
        # target needs this called directly. _notify_post_owner already
        # no-ops for anything but a genuinely local target, so this is
        # safe to call unconditionally rather than re-deriving that check.
        target_post = await repository.get_federated_event_by_ap_object(target_object_id)
        if target_post is not None:
            await _notify_post_owner(
                request, target=target_post, actor_id=own_actor_id, actor_doc={}, verb_phrase="reposted your post",
            )

    if matrix_event_id or notice_event_id:
        await repository.record_reaction(
            ReactionRecord(
                activity_id=activity_id,
                room_id=room_id,
                event_id=matrix_event_id or notice_event_id,
                target_ap_object_id=target_object_id,
                reactor_matrix_user_id=reactor_matrix_user_id,
                secondary_event_id=notice_event_id if matrix_event_id else None,
            )
        )

    refresh_counts(request, target_object_id)
    return activity_id


async def send_cross_bridge_quote(
    request: Request,
    *,
    actor_record: ActorRecord,
    target_room_id: str,
    target_event_id: str,
    caption: str,
    reactor_matrix_user_id: str,
    matrix_event_id: str | None,
    is_reply: bool = False,
    skip_echo: bool = False,
    own_media_content: dict | None = None,
) -> bool:
    """Represents reposting (🔁-react, or ``;repost``) or replying to a
    message authored by a DIFFERENT bridge's own ghost (see
    ``bridge.commands.is_foreign_bridge_user``) sensibly on the
    ActivityPub side, for a room shared with a sibling bridge (Bluesky/
    Nostr) -- the target is native, non-ActivityPub content a sibling
    bridge mirrored into Matrix, never anything THIS bridge itself
    federated or tracked, so there is no real foreign AP object to
    ``Announce`` (a repost/boost) or set ``Note.quote_uri`` against at
    all (see ``send_repost``'s own docstring for what that real path
    does when one DOES exist).

    Always sent as a plain, standalone ``Create<Note>`` instead -- never
    an ``Announce`` -- quoting the target's own Matrix body text and, if
    present, its ``external_url`` (the real web permalink both the
    Bluesky and Nostr bridges already stamp on everything they mirror in,
    same convention this bridge's own ``source_post_url`` uses) as a real
    working link, plus whatever MSC4503 ``external_handle`` attribution
    the target's own content carries (see ``resolve_cross_bridge_handle``,
    the same field this bridge uses for its own ghosts, confirmed deployed
    by both sibling bridges too) -- falling back to a bare matrix.to
    permalink and a generic "a post" attribution if neither is present.
    Does NOT resolve Matrix mention pills in ``caption`` into AP
    ``Mention`` tags (unlike ``bridge.commands._handle_repost``'s
    captioned path) -- a deliberate simplification for this first pass,
    since the caption itself still renders correctly either way, just
    without AP-side tag-mentions.

    ``caption`` is the reposter's/replier's own added text -- "" for a
    bare repost, the reply's own body for a reply. Either way this is
    recorded and delivered exactly like an ordinary standalone post (see
    ``bridge.profile_posts``), so redacting it later sends a real
    ``Delete`` -- there is no ``Announce``/``Undo`` bookkeeping to
    maintain here, since nothing is actually being boosted.

    ``is_reply`` (False for a repost/``;repost``, True for an actual
    reply) switches the Note's own content from "🔁 reposted <handle>'s
    post:" (``build_sibling_repost_note_content``) to "⤵️ Reply to
    <handle>'s post:" (``build_sibling_reply_note_content``) -- same
    distinction the echo card's own wording below makes, and the same
    canonical wording/emoji every other repost/reply rendering in this
    bridge uses (one MSC4501 ``social.relates_to``/``social.body`` pair is
    also attached to the echo card now, same convention as those other
    renderings -- see the echo-card code below).

    Posts the usual "🔁 reposted X's post"/"⤵️ Reply to X's
    post" echo card into ``actor_record``'s own Profile Room, same
    convention as ``send_repost``/``bridge.commands._handle_repost``'s
    identical cards (including their own ``external_url``, for the same
    reason those carry it) -- UNLESS ``skip_echo`` is set, for a caller
    whose own triggering ``matrix_event_id`` already lives in
    ``actor_record.room_id`` and so is ALREADY the visible Matrix-side
    record (see ``bridge.profile_posts._maybe_handle_sibling_bridge_reply``,
    the one caller that passes it -- same reasoning
    ``_maybe_handle_msc4501_quote_post``'s own docstring gives for not
    posting a second synthetic echo on top of a client's own message).
    Callers are responsible for their own "Reposted."/thread
    acknowledgement notice wherever the triggering command actually ran
    from, if anywhere -- this function only ever touches
    ``actor_record.room_id``.

    ``own_media_content`` is the reposter's/replier's own message content
    when it carries media of its own (a quote's or reply's own image, see
    ``bridge.msc4501_records``): that media is attached instead of the
    target's.

    Returns False only if the target event couldn't be fetched at all
    (e.g. already redacted, or a transient homeserver error) -- nothing
    sent in that case. True otherwise, even if some step below failed
    best-effort."""
    repository = request.app.state.repository
    config = request.app.state.config
    synapse = request.app.state.synapse
    base = config.bridge.public_base_url
    bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"

    # _fetch_post_preview only ever reads .room_id/.event_id off its
    # `target` argument -- the other FederatedEvent fields are irrelevant
    # here (there's no real tracked record for this target at all, by
    # definition), so a throwaway one with empty placeholders is safe.
    preview_target = FederatedEvent(
        event_id=target_event_id, room_id=target_room_id, ap_object_id="", author_actor_id="",
    )
    preview_text, preview_full_content, preview_image, preview_video = await _fetch_post_preview(
        request, preview_target
    )
    if not preview_full_content and not preview_text and preview_image is None and preview_video is None:
        return False

    post_link = matrix_to_link(target_room_id, target_event_id, via=[config.synapse.server_name])

    original_handle = resolve_cross_bridge_handle(preview_full_content, fallback="a post")

    own_actor_id = actor_url(base, actor_record.username)
    note_id = f"{own_actor_id}/notes/{uuid.uuid4().hex}"

    # Claimed BEFORE any of the slow delivery work below, same reasoning as
    # send_repost's own identical claim_reaction call (see its docstring
    # for the live 2026-08-10 duplicate-Announce incident this pattern
    # exists to prevent) -- a redelivered AppService transaction for the
    # SAME triggering reaction/command/reply must never produce a second
    # duplicate quote-post. target_ap_object_id/activity_id are synthetic
    # here (there's no real Announce to key this on) -- this ReactionRecord
    # exists purely for the atomic claim, not for Undo-matching; un-quoting
    # is handled by ordinary post-redaction on the echo FederatedEvent (or,
    # with skip_echo, the caller's own triggering event) recorded further
    # down instead. Claimed against actor_record.room_id when skip_echo is
    # set -- the triggering matrix_event_id lives THERE, not in
    # target_room_id, for that caller (see this function's own docstring).
    claim_room_id = actor_record.room_id if skip_echo else target_room_id
    if matrix_event_id and not await repository.claim_reaction(
        ReactionRecord(
            activity_id=note_id, room_id=claim_room_id, event_id=matrix_event_id,
            target_ap_object_id=note_id, reactor_matrix_user_id=reactor_matrix_user_id,
        )
    ):
        return True

    # The target's own real media (not just this function's scaled-down
    # preview_image/preview_video, which only ever fed the Matrix-side echo
    # card below) -- attached to the actual federated Note, not merely
    # described in its text, so a remote follower sees the reposted/
    # replied-to image or video inline rather than having to follow
    # the link to see it at all (confirmed live 2026-10-30: neither a
    # cross-bridge repost nor reply ever attached anything, text-only, even
    # for an original post that was entirely a video with no caption).
    # build_ap_attachment only recognizes a plain content.url -- an
    # encrypted sibling-bridge attachment nobody's ever confirmed through
    # THIS bridge's own confirm flow is skipped here, same best-effort
    # fallback as everywhere else in this module; real-world sibling-bridge
    # media observed live is unencrypted. The poster's own media, when
    # there is any, replaces it (see build_sibling_note).
    note_html, attachment, link_for_note = build_sibling_note(
        base, original_content=preview_full_content, target_room_id=target_room_id,
        target_event_id=target_event_id, server_name=config.synapse.server_name,
        caption=caption, is_reply=is_reply, own_media_content=own_media_content,
        author_name=await sibling_author_name(request, target_room_id, target_event_id),
    )
    if attachment is not None:
        uses_own_media = bool(own_media_content) and build_ap_attachment(base, own_media_content) is not None
        await repository.mark_media_published((own_media_content if uses_own_media else preview_full_content)["url"])

    published = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    handle = None if original_handle == "a post" else original_handle
    note = Note(
        id=note_id, attributed_to=own_actor_id, content=note_html, published=published,
        to=[AS_PUBLIC], cc=[followers_url(base, actor_record.username)],
        attachment=[attachment] if attachment else [],
    )
    create_activity = Activity(
        id=f"{note_id}/activity", type="Create", actor=own_actor_id, object=note,
        published=published, to=note.to, cc=note.cc,
    )
    await deliver_to_actor_or_followers(
        request, target_actor_id=own_actor_id, activity=create_activity.to_dict(),
        key_id=main_key_id(base, actor_record.username), private_key_pem=actor_record.private_key_pem,
    )

    if skip_echo:
        # The caller's own triggering matrix_event_id already lives in
        # actor_record.room_id and IS the visible Matrix-side record (see
        # this function's own docstring) -- record it directly instead of
        # posting a second, synthetic bot-authored copy on top of it.
        if matrix_event_id:
            await repository.record_federated_event(
                FederatedEvent(
                    event_id=matrix_event_id, room_id=actor_record.room_id, ap_object_id=note_id,
                    author_actor_id=own_actor_id,
                )
            )
        return True

    # "Reply to"/"reposted" -- same canonical header wording as every other
    # repost/reply rendering in this bridge (_build_repost_message,
    # _echo_reply_in_own_room, send_repost, bridge.commands._handle_repost),
    # so a cross-bridge echo looks the same as a native one.
    header_phrase = "Reply to" if is_reply else "reposted"
    emoji = "⤵️" if is_reply else "\U0001F501"
    quote_html = quote_block_html(preview_text, preview_full_content)
    plain_body = f"{emoji} {header_phrase} {original_handle}'s post:"
    if preview_text:
        plain_body += f"\n> {preview_text}"
    plain_body += f"\n{post_link}"
    if caption:
        plain_body = f"{caption}\n\n{plain_body}"
    post_pill_html = f'<a href="{html.escape(post_link, quote=True)}">post</a>'
    caption_html = f"<p>{html.escape(caption)}</p>" if caption else ""
    formatted_caption = (
        caption_html
        + f"<p>{emoji} {header_phrase} {html.escape(original_handle)}'s {post_pill_html}:</p>{quote_html}"
    )
    echo_content = build_preview_media_content(
        plain_body=plain_body, formatted_caption=formatted_caption,
        preview_image=preview_image, preview_video=preview_video,
    )
    echo_content["external_url"] = link_for_note

    # MSC4501 structured relation -- every other repost/reply path in this
    # bridge already sets this on its own echo card; this cross-bridge one
    # was the sole exception (confirmed 2026-11-27). ``sender`` is the
    # relation's one mandatory field, so this is skipped entirely (same
    # convention as every other caller of social_relates_to) when the
    # target event's own sender can't be refetched.
    target_sender = None
    if config.bridge.set_msc4501_relates_to:
        try:
            target_event = await synapse.get_event(target_room_id, target_event_id, as_user_id=bot_mxid)
        except SynapseError:
            target_event = None
        target_sender = target_event.get("sender") if target_event else None
    if target_sender:
        echo_content[SOCIAL_RELATES_TO_FIELD] = social_relates_to(
            SOCIAL_REL_TYPE_REPLY if is_reply else SOCIAL_REL_TYPE_REPOST,
            event_id=target_event_id, room_id=target_room_id, sender=target_sender,
            content=preview_full_content, displayname=handle, via=[config.synapse.server_name],
        )
        # A compliant client's replacement for body/formatted_body: just the
        # reposter's/replier's own real commentary, no header -- same
        # SOCIAL_BODY_FIELD convention as every native-AP path. For a
        # caption-less repost there's no commentary of its own, so this
        # carries the reposted post's own text instead, same as
        # _build_repost_message's identical caption-less case.
        social_text = caption if caption else ("" if is_reply else preview_text)
        if social_text:
            echo_content[SOCIAL_BODY_FIELD] = social_text
            echo_content[SOCIAL_FORMATTED_BODY_FIELD] = (
                caption_html if caption else f"<p>{html.escape(social_text)}</p>"
            )
    echo_event_id: str | None = None
    if actor_record.room_id:
        try:
            echo_event_id = await synapse.send_message_event(actor_record.room_id, echo_content, as_user_id=bot_mxid)
        except SynapseError:
            logger.warning("Failed to post cross-bridge quote echo in %s", actor_record.room_id, exc_info=True)

    if echo_event_id:
        # The echo card IS this quote-post's own real Matrix representation
        # (same as an ordinary top-level post's own event) -- recording it
        # as a normal, primary FederatedEvent means redacting it already
        # sends a real Delete through the existing generic post-redaction
        # path, with no separate Announce/Undo bookkeeping to maintain
        # (there never was a real Announce here at all -- see this
        # function's own docstring).
        await repository.record_federated_event(
            FederatedEvent(
                event_id=echo_event_id, room_id=actor_record.room_id, ap_object_id=note_id,
                author_actor_id=own_actor_id,
            )
        )
    return True


async def build_reaction_activity(
    request: Request, *, key: str, content: dict, activity_id: str, own_actor_id: str,
    target_object_id: str, video_room_id: str | None,
) -> Activity:
    """The Like, Dislike or EmojiReact a local user's reaction ``key`` to
    ``target_object_id`` goes out as. ``content``: the Matrix reaction's
    content, for a custom emoji's shortcode ({} without one).
    ``video_room_id``: the room the post is mirrored in, if it is (a 👎
    there is a Dislike when that's a video channel's room)."""
    repository = request.app.state.repository
    config = request.app.state.config
    base = config.bridge.public_base_url
    if key.startswith("https://"):
        # Another server's custom emoji, by its own image (the widget's
        # reaction pills): sent as that emoji, as its server named it.
        shortcode = content.get("shortcode") or ""
        return Activity(
            id=activity_id, type="EmojiReact", actor=own_actor_id, object=target_object_id, content=shortcode,
            tag=[{"type": "Emoji", "name": shortcode, "icon": {"type": "Image", "url": key}}],
        )
    if _is_custom_image_reaction_key(key):
        # An MSC4027 custom-image reaction -- never a bare Like (there's no
        # "favorite" analog for an arbitrary image pack sticker), always an
        # EmojiReact carrying a real Emoji tag, same shape Pleroma/Misskey/
        # Akkoma already use for their own custom-emoji reactions (see
        # bridge.custom_emoji.resolve_custom_emoji_image, which resolves
        # this exact tag shape on the INBOUND side).
        #
        # `key` here is often an mxc:// this bridge itself downloaded for an
        # INBOUND reaction (see resolve_custom_emoji_image), reused by this
        # Matrix user clicking that same reaction's pill rather than picking
        # a fresh image pack entry (a click like that carries no shortcode
        # of its own in the Matrix event, confirmed against a real one,
        # unlike picking a fresh entry from an image pack). When that's the
        # case (get_custom_emoji_source finds it), federate back out under
        # the emoji's own original shortcode and source image instead of
        # minting a brand new, differently-named copy hosted under this
        # bridge's own domain, which a real user report (2026-10-12) showed
        # Pleroma/Akkoma treating as an entirely separate emoji from the one
        # already on the post.
        remembered = await repository.get_custom_emoji_source(key)
        if remembered:
            # Either an inbound-imported emoji's own remote identity, or
            # (see the else branch below) a self-published sticker this
            # bridge has already federated once before under its own
            # settled name. Either way, this mxc's real source is already
            # known, so icon_url is settled regardless of name.
            source_url, remembered_name = remembered
            if remembered_name:
                shortcode = (
                    remembered_name if remembered_name.startswith(":") and remembered_name.endswith(":")
                    else f":{remembered_name.strip(':')}:"
                )
            else:
                # Confirmed live (2026-10-12): a row cached before this
                # bridge started tracking names at all (an inbound import
                # from before today) has a real source_url but no name yet.
                # Derive the best available text and backfill it onto this
                # SAME row, rather than falling through to the else branch
                # below and minting a second, wrongly self-published
                # identity for an mxc that's already tied to a real source.
                shortcode = _reaction_shortcode(content, key)
                await repository.record_custom_emoji_mxc(source_url, key, shortcode)
            icon_url = source_url
        else:
            # A genuinely local image-pack sticker, never seen before: has
            # to be published through the bridge's own public media proxy
            # first, since an ordinary Matrix image-pack upload was never
            # exposed publicly before now, unlike an avatar/attachment mxc
            # that's already been through mark_media_published by the time
            # it's federated.
            await repository.mark_media_published(key)
            icon_url = media_url(base, key)
            shortcode = _reaction_shortcode(content, key)
            # The Matrix event's own shortcode (used above) is already
            # readable, unlike the media-id fallback _reaction_shortcode
            # falls back to when a client reuses an existing pill with no
            # shortcode field of its own. That fallback only still fires
            # here on a mxc this bridge has truly never recorded before,
            # since every later reuse of the SAME mxc hits the `remembered`
            # branch above instead. If a DIFFERENT sticker already settled
            # on this exact shortcode text under this bridge's own domain,
            # append a short random suffix so the two don't collide under
            # one AP identity for whoever receives both.
            colliding_mxc = await repository.get_custom_emoji_mxc_by_source_prefix_and_name(
                f"{base}/media/", shortcode
            )
            if colliding_mxc and colliding_mxc != key:
                shortcode = f":{shortcode.strip(':')}_{uuid.uuid4().hex[:6]}:"
            await repository.record_custom_emoji_mxc(icon_url, key, shortcode)
        reaction_activity = Activity(
            id=activity_id,
            type="EmojiReact",
            actor=own_actor_id,
            object=target_object_id,
            content=shortcode,
            tag=[{"type": "Emoji", "name": shortcode, "icon": {"type": "Image", "url": icon_url}}],
        )
    else:
        if _is_favorite_emoji(key):
            activity_type = "Like"
        elif _is_thumbs_down_emoji(key) and video_room_id and await repository.get_peertube_channel_by_room_id(video_room_id):
            # A real Dislike: a video-specific special case (see
            # _THUMBS_DOWN's own comment): only when the reacted-to message
            # lives in a channel room (so it's a published video, not an
            # ordinary post), never otherwise.
            activity_type = "Dislike"
        else:
            activity_type = "EmojiReact"
        reaction_activity = Activity(
            id=activity_id,
            type=activity_type,
            actor=own_actor_id,
            object=target_object_id,
            content=key if activity_type == "EmojiReact" else None,
        )
    return reaction_activity


async def maybe_federate_reaction(request: Request, event: dict) -> bool:
    """Returns True if this event was a reaction to a federated post (handled,
    successfully or not) -- callers should not process it any further."""
    if event.get("type") != "m.reaction":
        return False
    content = event.get("content") or {}
    relates_to = content.get("m.relates_to") or {}
    if relates_to.get("rel_type") != "m.annotation":
        return False
    target_event_id = relates_to.get("event_id")
    key = relates_to.get("key")
    if not target_event_id or not key:
        return False

    config = request.app.state.config
    sender = event.get("sender", "")
    room_id = event.get("room_id", "")
    bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    if (
        is_own_bot(sender, config)
        or sender.startswith(f"@{config.appservice.user_prefix}")
        or is_foreign_bridge_user(sender, config)
    ):
        # Never re-federate our own ghosts'/bot's own reactions -- or a
        # sibling bridge's own ghost mirroring one in, same reasoning as
        # bridge.reply_bridge's identical guard.
        return False

    repository = request.app.state.repository
    parent = await repository.get_federated_event_by_matrix_event(target_event_id)
    target_sender: str | None = None
    if parent is None:
        # Not a federated post we track -- but it might still be a
        # SIBLING bridge's own ghost mirroring in native Bluesky/Nostr
        # content, which has no FederatedEvent record here by definition
        # (this bridge never touched it) but is still worth reacting to
        # sensibly for the one reaction that has a meaningful cross-bridge
        # equivalent -- a repost (see the _is_repost_emoji branch below,
        # which calls send_cross_bridge_quote instead of bailing out).
        # Any other reaction key still has nothing sensible to federate
        # (there's no real foreign AP actor to Like/EmojiReact at all).
        try:
            target_event = await request.app.state.synapse.get_event(room_id, target_event_id, as_user_id=bot_mxid)
            target_sender = target_event.get("sender")
        except SynapseError:
            pass
        if not (target_sender and is_foreign_bridge_user(target_sender, config)):
            return False  # reacting to a purely-local Matrix message; nothing to federate

    matrix_event_id = event.get("event_id")
    if matrix_event_id and await repository.get_reaction_by_matrix_event(matrix_event_id) is not None:
        # A redelivered AS transaction for a reaction we already fully
        # handled -- confirmed live 2026-07-12: a slow/erroring delivery
        # attempt made Synapse retry the whole transaction ~74s and ~136s
        # later, and this function had no guard against re-running (unlike
        # e.g. _maybe_repost_forwarded_post's identical check), so a single
        # 🔁 reaction produced two duplicate real Announces and two
        # duplicate "you reposted" cards. Same reasoning applies to a plain
        # Like/EmojiReact, not just a repost, so this guards the whole
        # function rather than just the repost branch below.
        return True

    # A reaction is the reactor's own, even in a Profile Room whose owner
    # lets them post as it (";posters"): only their posts and replies are its.
    from bridge.shadow_identity import ensure_shadow_actor

    resolution = await ensure_shadow_actor(request, sender=sender, room_id=room_id)
    actor_record = resolution.record
    if actor_record is None:
        try:
            await request.app.state.synapse.send_message_event(
                room_id,
                {
                    "msgtype": "m.notice",
                    "body": f"This reaction wasn't sent to the fediverse: link a profile first by "
                    f'tagging me with "{bot_mxid} link profile".',
                },
                as_user_id=bot_mxid,
            )
        except Exception:
            logger.warning("Failed to send link-profile notice to %s", room_id, exc_info=True)
        return True
    if resolution.created:
        try:
            await request.app.state.synapse.send_message_event(
                room_id,
                {"msgtype": "m.notice", "body": await shadow_created_notice(request, actor_record)},
                as_user_id=bot_mxid,
            )
        except Exception:
            logger.warning("Failed to send shadow-identity-created notice to %s", room_id, exc_info=True)

    # A local user's ActorRecord existing is enough (it could only have
    # come from an already-gated ;create/;link profile) -- but a
    # third-party identity's continued right to federate depends on still
    # being allowlisted RIGHT NOW, since revocation deliberately never
    # tears down an already-provisioned identity. Drop silently, same as
    # the "no linked profile" case, rather than erroring.
    if not await is_third_party_still_allowed(request, actor_record, room_id=room_id):
        return True

    if _is_repost_emoji(key):
        reaction_event_id = event.get("event_id")
        repost_parent = parent

        async def publish() -> None:
            if repost_parent is None:
                # A sibling bridge's own ghost content: see this function's
                # own earlier comment. No real Announce is possible (there's
                # no foreign AP object to boost); send_cross_bridge_quote
                # sends a plain standalone quote-post instead.
                await send_cross_bridge_quote(
                    request, actor_record=actor_record, target_room_id=room_id, target_event_id=target_event_id,
                    caption="", reactor_matrix_user_id=sender, matrix_event_id=reaction_event_id,
                )
                return
            # A repost is its own activity type (Announce), not a Like/EmojiReact
            # variant: see send_repost, shared with a caption-less ";repost"
            # (or its ";boost" alias). send_repost already posts a visible "you
            # reposted so-and-so's post" record into the reposter's own Profile
            # Room; no separate confirmation here on top of that.
            await send_repost(
                request,
                actor_record=actor_record,
                parent=repost_parent,
                matrix_event_id=reaction_event_id,
                room_id=room_id,
                reactor_matrix_user_id=sender,
            )

        # An MSC4501 client sends this 🔁 together with a repost or quote
        # record in the reposter's Profile Room: one act, two events, either
        # order. Held briefly so only one of them goes out; see
        # bridge.msc4501_records.
        await hold_reaction_repost(
            reposter=sender, original_event_id=target_event_id, reaction_event_id=reaction_event_id or "",
            grace_seconds=repost_reaction_grace_seconds(config), publish=publish,
        )
        return True

    if parent is None:
        # A non-repost reaction (Like/EmojiReact) to a sibling bridge's own
        # ghost content -- no real foreign AP actor to address one to at
        # all, so there's nothing sensible to federate; same as reacting
        # to a purely-local Matrix message.
        return True

    # A mirrored repost's own ap_object_id/author_actor_id deliberately name
    # the Announce activity and its reposter (see FederatedEvent's
    # docstring) -- a reaction to that message needs to target the actual
    # reposted post and reach its actual author, not "like" someone's repost
    # of it and notify the wrong account entirely.
    target_object_id = parent.reposted_object_id or parent.ap_object_id
    target_author_actor_id = parent.reposted_author_actor_id or parent.author_actor_id

    base = config.bridge.public_base_url
    own_actor_id = actor_url(base, actor_record.username)
    activity_id = f"{own_actor_id}/reacts/{uuid.uuid4().hex}"

    # Claimed before delivery, not just recorded after -- same
    # duplicate-Announce race send_repost's own identical claim guards
    # against (see ActorRepository.claim_reaction's docstring):
    # deliver_to_actor_or_followers below fans out to every follower
    # whenever target_author_actor_id turns out to be another LOCAL
    # actor, which is exactly the slow case a Synapse transaction retry
    # can race against.
    matrix_event_id = event.get("event_id")
    if matrix_event_id and not await repository.claim_reaction(
        ReactionRecord(
            activity_id=activity_id, room_id=room_id, event_id=matrix_event_id,
            target_ap_object_id=target_object_id, reactor_matrix_user_id=sender,
        )
    ):
        return True

    reaction_activity = await build_reaction_activity(
        request, key=key, content=content, activity_id=activity_id, own_actor_id=own_actor_id,
        target_object_id=target_object_id, video_room_id=parent.room_id,
    )

    await deliver_to_actor_or_followers(
        request,
        target_actor_id=target_author_actor_id,
        activity=reaction_activity.to_dict(),
        key_id=main_key_id(base, actor_record.username),
        private_key_pem=actor_record.private_key_pem,
    )

    if matrix_event_id:
        # target_object_id, not parent.ap_object_id -- for a mirrored
        # repost this is the reposted post's own id (see above), so a later
        # Undo (maybe_federate_reaction_removal) looks up the right
        # FederatedEvent (the reposted post's own, from its ALSO having
        # been actually imported -- see _handle_announce) and re-derives
        # the same real author, not the reposter.
        await repository.record_reaction(
            ReactionRecord(
                activity_id=activity_id,
                room_id=room_id,
                event_id=matrix_event_id,
                target_ap_object_id=target_object_id,
                reactor_matrix_user_id=sender,
            )
        )
    refresh_counts(request, target_object_id)
    return True


async def send_reaction_undo(
    request: Request, actor_record: ActorRecord, activity_id: str, target_author_actor_id: str
) -> None:
    """Undo ``activity_id`` (a Like, EmojiReact or Announce ``actor_record``
    sent), to the post's author and, for an Announce, the reposter's own
    followers."""
    config = request.app.state.config
    base = config.bridge.public_base_url
    own_actor_id = actor_url(base, actor_record.username)
    undo = Activity(
        id=f"{own_actor_id}/undos/{uuid.uuid4().hex}",
        type="Undo",
        actor=own_actor_id,
        object=activity_id,
    )
    undo_dict = undo.to_dict()
    await deliver_to_actor_or_followers(
        request,
        target_actor_id=target_author_actor_id,
        activity=undo_dict,
        key_id=main_key_id(base, actor_record.username),
        private_key_pem=actor_record.private_key_pem,
    )
    # An Announce (see send_repost) is ALSO fanned out to the reposter's own
    # followers, unlike a Like/EmojiReact (only ever delivered privately to
    # the target author), so undoing one has to reach them too. Told apart
    # by send_repost's own "/announces/" minting convention.
    if "/announces/" in activity_id and target_author_actor_id != own_actor_id:
        await deliver_to_actor_or_followers(
            request,
            target_actor_id=own_actor_id,
            activity=undo_dict,
            key_id=main_key_id(base, actor_record.username),
            private_key_pem=actor_record.private_key_pem,
        )


async def maybe_federate_reaction_removal(request: Request, event: dict) -> bool:
    """Returns True if this event was a redaction of a reaction we know about
    (handled, successfully or not) -- callers should not process it further."""
    if event.get("type") != "m.room.redaction":
        return False
    redacted_event_id = event.get("redacts") or (event.get("content") or {}).get("redacts")
    if not redacted_event_id:
        return False

    if cancel_held_reaction_repost(redacted_event_id):
        return True  # a 🔁 still waiting out its grace period: it never went out, nothing to undo
    repository = request.app.state.repository
    reaction = await repository.get_reaction_by_matrix_event(redacted_event_id)
    if reaction is None:
        return False  # not a reaction we're tracking at all

    if reaction.reactor_matrix_user_id is None:
        # An inbound-mirrored reaction was redacted locally only (e.g. room
        # moderation) -- nothing to tell the fediverse side, which never
        # asked for that.
        await repository.remove_reaction(reaction.activity_id)
        return True

    # Only the reactor's OWN redaction of their own reaction (or, per
    # send_repost's docstring, of the "you reposted" notice card sent into
    # their OWN Profile Room -- redacting that one is sent by the reactor
    # too, since they're the one with permission to redact the bot's post
    # there) means "undo this." A redaction from anyone ELSE must never be
    # read as the reactor's own intent -- confirmed live 2026-10-26: a
    # sibling bridge's own bot (e.g. @nostr:example.org, sharing the room for
    # its own cross-bridge mirroring) redacted a user's 🔁 reaction event
    # for reasons unrelated to that user's wishes, and this function, with
    # no sender check at all, treated it exactly like the user un-reacting
    # -- sending a real Undo over federation and deleting the repost's own
    # bookkeeping, even though the user never asked for either.
    redaction_sender = event.get("sender", "")
    if redaction_sender != reaction.reactor_matrix_user_id:
        logger.warning(
            "Ignoring a redaction of %s's own reaction/repost (%s) sent by someone else (%s) -- "
            "not treating this as an undo.",
            reaction.reactor_matrix_user_id, redacted_event_id, redaction_sender,
        )
        return True

    # An allowed poster's (";posters") reaction went out as the Profile Room's identity.
    poster = await poster_identity(request, sender=reaction.reactor_matrix_user_id, room_id=reaction.room_id)
    if poster is not None and poster.parked:
        await repository.remove_reaction(reaction.activity_id)
        return True
    if poster is not None and reaction.activity_id.startswith(
        actor_url(request.app.state.config.bridge.public_base_url, poster.record.username) + "/"
    ):
        actor_record = poster.record
    else:
        actor_record = await repository.get_local_actor_by_matrix_id(reaction.reactor_matrix_user_id)
    if actor_record is None:
        await repository.remove_reaction(reaction.activity_id)
        return True

    # Same live re-validation as maybe_federate_reaction -- a revoked
    # third-party sender's Undo doesn't go out either, just drop the local
    # record same as the "no linked profile" case above.
    if not await is_third_party_still_allowed(request, actor_record, room_id=reaction.room_id):
        await repository.remove_reaction(reaction.activity_id)
        return True

    parent = await repository.get_federated_event_by_ap_object(reaction.target_ap_object_id)
    if parent is None:
        await repository.remove_reaction(reaction.activity_id)
        return True

    # Same reasoning as maybe_federate_reaction: a repost's own
    # author_actor_id is the reposter, not the reposted post's real author
    # who actually received the original reaction and needs the Undo.
    target_author_actor_id = parent.reposted_author_actor_id or parent.author_actor_id

    await send_reaction_undo(request, actor_record, reaction.activity_id, target_author_actor_id)

    await repository.remove_reaction(reaction.activity_id)
    forget_reaction_repost(reaction.event_id)
    refresh_counts(request, reaction.target_ap_object_id)
    return True
