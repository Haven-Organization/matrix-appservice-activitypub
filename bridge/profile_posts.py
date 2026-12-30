"""Converts messages posted in a linked Profile Room into ActivityPub
``Create`` activities and distributes them to the local actor's followers.

Triggered for every ``m.room.message`` AppService transaction event that
wasn't a bot command (see ``bridge.commands``) and wasn't already handled as
a reply to a previously-federated post (see ``bridge.reply_bridge``) -- i.e.
fresh, top-level posts made by a Matrix user in their own linked Profile Room.

Media (images/video/audio/files) is attached to the Note as a link through
the bridge's own ``/media/{server}/{id}`` proxy (see
``bridge.activitypub.routes.get_media``) rather than Synapse's media API
directly -- Matrix media downloads require an access token (MSC3916) that
remote fediverse servers don't have. The bridge never stores media itself,
per the project's data-sovereignty constraint; it only proxies. Profile
Rooms must be unencrypted for this to work -- an encrypted room sends
``m.room.encrypted`` events the ghosted bridge users can't decrypt, which
this module (matching on ``m.room.message``) naturally never sees.

``maybe_handle_topic_change``/``maybe_handle_room_name_change``/
``maybe_handle_room_avatar_change`` are the other things this module watches
for in a Profile Room: its ``m.room.topic``/``m.room.name``/``m.room.avatar``
double as the local actor's ActivityPub bio/display name/avatar -- room
creation no longer seeds a placeholder topic (see ``bridge.commands``'s
``create profile``/``replace room``), so these are genuinely theirs to set,
and whatever they're set to here is kept in sync one-way (Matrix -> AP)
automatically: both in ``ActorRepository`` (so a fresh fetch of the actor
document already reflects it) and pushed out as a signed ``Update`` to every
follower (so an already-cached copy on their server actually refreshes too,
rather than silently going stale until whenever that server next decides to
re-fetch it on its own).
"""

from __future__ import annotations

import asyncio
import dataclasses
import html
import logging
import uuid
from datetime import datetime, timezone

import httpx
from fastapi import Request

from bridge import domains
from bridge.activitypub.models import AS_PUBLIC, Activity, Note
from bridge.activitypub.sanitize import matrix_body_to_note_html
from bridge.activitypub.urls import actor_url, followers_url, main_key_id, media_url
from bridge.commands import (
    is_foreign_bot_command,
    is_foreign_bridge_user,
    message_addresses_bot,
)
from bridge.shadow_identity import effective_identity_tier, ensure_shadow_actor, is_matrix_only, shadow_created_notice
from bridge.allowed_posters import poster_identity
from bridge.custom_emoji import extract_outbound_emoji_tags
from bridge.converted_video import prepare as prepare_video
from bridge.media import (
    OUTBOUND_EVENT_TYPES,
    build_ap_attachment,
    media_caption,
    normalized_message_content,
    resolve_attachment_or_request_confirmation,
)
from bridge.inbox_dispatch import _notify_post_owner
from bridge.mentions import resolve_pill_mentions, resolve_plaintext_mentions, resolve_plaintext_mxid_mentions
from bridge.note_mirroring import (
    PER_MESSAGE_PROFILE_FIELD,
    PROFILE_BANNER_STATE_TYPE,
    SOCIAL_REL_TYPE_REPOST,
    SOCIAL_RELATES_TO_FIELD,
    build_repost_note_content,
    deliver_to_actor_or_followers,
    push_profile_update,
)
from bridge.msc4501_records import (
    ACT_BOOST,
    ACT_PLAIN_RECORD,
    ACT_QUOTE,
    RECORD_NONE,
    RECORD_PLAIN,
    RECORD_QUOTE,
    RECORD_REPLY,
    Msc4501Record,
    claim_reply_copy,
    classify_msc4501_record,
    msc4501_render_content,
    hold_record_repost,
    note_repost_act,
    repost_already_published,
    repost_reaction_grace_seconds,
)
from bridge.social_chat import is_chat_message
from bridge.post_counts import refresh_counts
from bridge.reaction_bridge import note_msc4501_native_repost, send_repost
from bridge.repository import FederatedEvent
from bridge.domain_bots import is_own_bot
from bridge.posted_elsewhere import posted_elsewhere_by

logger = logging.getLogger(__name__)



async def _maybe_repost_forwarded_post(
    request: Request, *, actor_record, room_id: str, matrix_event_id: str, external_url: str
) -> bool:
    """Turn a mirrored fediverse post FORWARDED into the owner's Profile Room
    (Element's "forward message", which copies the source event's content
    verbatim into the target room) into a repost of the original post.

    Detection is ``external_url``: the bridge stamps it on every mirrored
    fediverse post (see ``bridge.note_mirroring.source_post_url``), no
    Matrix client puts one on a hand-typed message, and a forward copies it
    along with everything else -- so a Profile Room message carrying one is
    the owner putting someone else's mirrored post on their own timeline.
    Fediverse-wise that act is an ``Announce`` (repost) of the original --
    NOT authorship of a byte-identical new post, which is what falling
    through to the ordinary fresh-post path would publish in their name.

    Returns True if this was handled as a repost -- ``send_repost`` does the
    full job (delivers the Announce, posts the standard "\U0001F501 X
    reposted Y's post" card, records the ``ReactionRecord``), with THIS
    forwarded event recorded as the repost's trigger, so redacting the
    forward un-reposts exactly like redacting a repost reaction/command
    would. Returns False to let the caller fall through to the ordinary
    fresh-post path: the URL doesn't resolve to any post we track, or the
    tracked post lives in a private DM/Chat room -- a repost would publicly
    ``Announce`` an object our own serving route (correctly) refuses to
    serve (see ``bridge.activitypub.routes.get_note``'s privacy check), so
    the forward stays what it always was, content the owner chose to
    repost as their own.
    """
    repository = request.app.state.repository

    if await repository.get_reaction_by_matrix_event(matrix_event_id) is not None:
        return True  # redelivered transaction -- this exact forward already reposted

    parent = await repository.get_federated_event_by_ap_object(external_url)
    if parent is None:
        # external_url is the post's human permalink (source_post_url
        # prefers the Note's `url` over its bare `id`), but tracking is
        # keyed by AP object id -- when they differ, content-negotiating
        # the permalink (Pleroma/Mastodon/Misskey all serve or redirect it
        # as activity+json) recovers the id to look up by.
        try:
            response = await request.app.state.http_client.get(
                external_url, headers={"Accept": "application/activity+json"}
            )
            obj = response.json() if response.status_code < 400 else None
        except (httpx.HTTPError, ValueError):
            obj = None
        obj_id = obj.get("id") if isinstance(obj, dict) else None
        if isinstance(obj_id, str) and obj_id and obj_id != external_url:
            parent = await repository.get_federated_event_by_ap_object(obj_id)
    if parent is None:
        return False

    if await repository.is_ghost_dm_room(parent.room_id) or await repository.is_ghost_chat_room(parent.room_id):
        return False

    await send_repost(
        request,
        actor_record=actor_record,
        parent=parent,
        matrix_event_id=matrix_event_id,
        room_id=room_id,
        reactor_matrix_user_id=actor_record.matrix_user_id,
    )
    return True


async def _maybe_suppress_msc4501_repost_record(
    request: Request, *, relates_to: dict, reposter_matrix_user_id: str, native: bool = True,
) -> bool:
    """Recognizes -- and consumes, WITHOUT itself reposting anything -- the
    ``org.matrix.msc4501.social.relates_to`` record an MSC4501-aware client
    (e.g. Haven) posts into the reposter's own Profile Room for a
    caption-less repost (a "boost" in Mastodon's terms): ``rel_type:
    "org.matrix.msc4501.social.repost"`` read as a plain repost by
    ``bridge.msc4501_records.classify_msc4501_record`` (``content_inline``,
    empty ``social.body``, or, on older events, a body reduced to nothing
    but a matrix.to/matrix: permalink).

    Per MSC4501, a caption-less repost is the 🔁 reaction on the original
    post TOGETHER WITH this record -- two Matrix events for one logical
    repost, not two independent ones. The reaction ALONE already triggers
    a real AP ``Announce`` on its own (``maybe_federate_reaction`` ->
    ``send_repost``, pre-existing, unrelated to this function). This
    function's only job is stopping THIS record from falling through to
    the ordinary fresh-post path and being published as a new post
    containing nothing but the bare permalink text (confirmed live
    2026-07-09: that's exactly what happened before this existed) --
    deliberately does NOT also call ``send_repost`` itself: doing so
    double-reposted (two "you reposted" cards, two Announces) for the exact
    same repost, confirmed live the same day this was first added, since
    the reaction was already independently doing it.

    Also tells ``send_repost`` (via ``note_msc4501_native_repost``) that a
    native record for this exact repost now exists, so its own "you
    reposted" card -- redundant with this native record when both land in
    the SAME Profile Room, e.g. Haven's own social page and this bridge's
    Profile Room being the same room -- gets skipped (or retroactively
    redacted if the reaction happened to arrive first and already posted
    it). See that function's own docstring for the arrival-order handling.

    A repost WITH a real added caption is a genuine quote-post, not a
    plain repost -- still paired with the same 🔁 reaction (confirmed live
    2026-07-13: an earlier version of this docstring wrongly assumed
    otherwise), but handled by ``_maybe_handle_msc4501_quote_post``
    instead, which -- unlike this function -- DOES itself federate
    something (a ``Create``/``quote_uri``, not an ``Announce``) -- the
    caller only invokes THIS function for a record classified as plain.

    Also marks the act for ``bridge.msc4501_records.hold_reaction_repost``:
    the paired 🔁 reaction, held or still to come, is what publishes this
    one boost. If none comes, the caller publishes it from the record (see
    ``_publish_repost_record_without_reaction``).

    ``native`` False: the record is another bridge's repost card, not a
    client's, so this bridge's own card is neither skipped nor redacted
    for it (each bridge's card shows that network's repost)."""
    reposted_event_id = relates_to.get("event_id")
    if not reposted_event_id:
        return False
    note_repost_act(reposter_matrix_user_id, reposted_event_id, ACT_PLAIN_RECORD)
    if not native:
        return True
    await note_msc4501_native_repost(
        request, reposter_matrix_user_id=reposter_matrix_user_id, reposted_event_id=reposted_event_id,
    )
    return True


async def _publish_repost_record_without_reaction(
    request: Request, *, original_event_id: str, actor_record, room_id: str, matrix_event_id: str,
    reposter_matrix_user_id: str,
) -> None:
    """Boosts the original of a plain repost record whose 🔁 reaction never
    comes: a client can only react in rooms its user has joined, while the
    record goes into their own Profile Room. Waits for the reaction first
    (``hold_record_repost``), so a repost with both still goes out once.

    The record is what triggered the repost then, so redacting it undoes
    the boost. Nothing is sent for a post this bridge doesn't track, or one
    in a private DM/Chat room (see ``_maybe_repost_forwarded_post``)."""
    repository = request.app.state.repository
    parent = await repository.get_federated_event_by_matrix_event(original_event_id)
    if parent is None:
        return
    if await repository.is_ghost_dm_room(parent.room_id) or await repository.is_ghost_chat_room(parent.room_id):
        return

    async def publish() -> None:
        await send_repost(
            request, actor_record=actor_record, parent=parent, matrix_event_id=matrix_event_id,
            room_id=room_id, reactor_matrix_user_id=reposter_matrix_user_id,
        )

    await hold_record_repost(
        reposter=reposter_matrix_user_id, original_event_id=original_event_id, record_event_id=matrix_event_id,
        grace_seconds=repost_reaction_grace_seconds(request.app.state.config), publish=publish,
    )


async def _maybe_handle_msc4501_quote_post(
    request: Request, *, relates_to: dict, record: Msc4501Record, content: dict, actor_record, room_id: str,
    matrix_event_id: str, reposter_matrix_user_id: str,
) -> bool:
    """Recognizes -- and itself fully federates -- the
    ``org.matrix.msc4501.social.relates_to`` record an MSC4501-aware client
    (e.g. Haven) posts into the reposter's own Profile Room for a repost
    WITH added commentary (a "quote-post" in Fediverse terms): same
    ``rel_type: "org.matrix.msc4501.social.repost"`` as a caption-less one
    (see ``_maybe_suppress_msc4501_repost_record``), but with real text in
    ``body`` rather than a bare permalink.

    Confirmed live 2026-07-13: without this, such a record fell all the way
    through to the ordinary fresh-post path below, which published the
    caption alone as a context-free new post with no relation to the
    original AT ALL -- while the paired 🔁 reaction, unaware any of this was
    happening, still fired its own bare, caption-less ``Announce``
    (``send_repost``). Two wrong federated actions for one logical
    quote-post, and neither of them an actual quote.

    Builds the exact same shape ``bridge.commands._handle_repost``'s own
    captioned branch does (a ``Create`` of a fresh ``Note`` with
    ``quote_uri`` set to the original, content = the caption plus an
    ``RT:`` link fallback -- see ``build_repost_note_content``, and
    ``bridge.activitypub.routes``'s own ``reposted_object_id``-gated
    reconstruction for why that FederatedEvent field has to be set below
    too), but doesn't need that command's own separate bot-authored "echo"
    message: the client's own message (``matrix_event_id``) IS already the
    visible record in the room, so it's recorded directly against this
    Note instead of a second synthetic one.

    The caption is ``record``'s (see ``bridge.msc4501_records``), never
    the event's ``body``, which carries a header, the quoted lines and a
    permalink for clients without MSC4501 support. The event's own media,
    if any, is the quoter's attachment (a media-only quote has no caption
    at all).

    Also tells ``send_repost`` (via ``note_msc4501_native_repost``,
    ``is_quote=True``) and the held 🔁 reaction (see
    ``bridge.msc4501_records.hold_reaction_repost``) that this repost is
    now fully handled, so no Announce ALSO fires for it."""
    reposted_event_id = relates_to.get("event_id")
    if not reposted_event_id:
        return False

    repository = request.app.state.repository
    parent = await repository.get_federated_event_by_matrix_event(reposted_event_id)
    if parent is None:
        return False  # not a post we're tracking -- can't build a quote_uri for it

    config = request.app.state.config
    base = config.bridge.public_base_url
    target_object_id = parent.reposted_object_id or parent.ap_object_id
    target_author_actor_id = parent.reposted_author_actor_id or parent.author_actor_id
    own_actor_id = actor_url(base, actor_record.username)

    note_repost_act(reposter_matrix_user_id, reposted_event_id, ACT_QUOTE)
    if record.own_media and not await prepare_video(
        request, content=content, room_id=room_id, post_event_id=matrix_event_id,
    ):
        return True  # held while its video is converted, see bridge.converted_video
    caption_content = msc4501_render_content(content, relates_to)
    caption = record.caption
    mention_tags: list[dict] = []
    mention_cc: list[str] = []
    if caption:
        caption, mention_tags, mention_cc = await resolve_pill_mentions(request, caption, caption_content)
    already_tagged = {tag["name"].lstrip("@").lower() for tag in mention_tags if tag.get("name")}
    plaintext_tags, plaintext_cc = await resolve_plaintext_mentions(request, caption, already_tagged=already_tagged)
    mention_tags += plaintext_tags
    mention_cc += plaintext_cc
    already_tagged = {tag["name"].lstrip("@").lower() for tag in mention_tags if tag.get("name")}
    caption, mxid_tags, mxid_cc = await resolve_plaintext_mxid_mentions(request, caption, already_tagged=already_tagged)
    mention_tags += mxid_tags
    mention_cc += mxid_cc
    mention_links = {tag["name"]: tag["href"] for tag in mention_tags if tag.get("name") and tag.get("href")}
    emoji_tags = await extract_outbound_emoji_tags(repository, base, record.caption_html)
    attachment = (
        build_ap_attachment(domains.base_of(actor_record.username, base), content) if record.own_media else None
    )
    if attachment is not None:
        await repository.mark_media_published(content["url"])

    note_id = f"{own_actor_id}/notes/{uuid.uuid4().hex}"
    published = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    note = Note(
        id=note_id,
        attributed_to=own_actor_id,
        content=build_repost_note_content(caption, target_object_id, mention_links),
        published=published,
        to=[AS_PUBLIC],
        cc=[followers_url(base, actor_record.username), target_author_actor_id, *mention_cc],
        attachment=[attachment] if attachment else [],
        tag=mention_tags + emoji_tags,
        quote_uri=target_object_id,
    )
    create_activity = Activity(
        id=f"{note_id}/activity", type="Create", actor=own_actor_id, object=note,
        published=published, to=note.to, cc=note.cc,
    )
    activity_dict = create_activity.to_dict()

    await repository.record_federated_event(
        FederatedEvent(
            event_id=matrix_event_id, room_id=room_id, ap_object_id=note_id, author_actor_id=own_actor_id,
            reposted_object_id=target_object_id, reposted_author_actor_id=target_author_actor_id,
        )
    )

    # Fanned out (asyncio.gather) rather than one recipient at a time -- see
    # maybe_distribute_profile_post's own fan-out comment below for why a
    # sequential loop here would scale with recipient count instead of with
    # the slowest single delivery.
    recipients = list(dict.fromkeys([own_actor_id, target_author_actor_id, *mention_cc]))
    recipients = [r for r in recipients if r]
    await asyncio.gather(*(
        deliver_to_actor_or_followers(
            request, target_actor_id=target_actor_id, activity=activity_dict,
            key_id=main_key_id(base, actor_record.username), private_key_pem=actor_record.private_key_pem,
        )
        for target_actor_id in recipients
    ))

    # Only ever reaches a real inbox to notify through when the target is
    # genuinely remote -- a LOCAL target's "delivery" above loops back into
    # our own inbound handler and is dropped (see
    # deliver_to_actor_or_followers's own docstring), same reasoning as
    # bridge.reaction_bridge.send_repost's own identical call.
    # _notify_post_owner already no-ops for anything but a genuinely local
    # target, so this is safe to call unconditionally.
    if target_author_actor_id and target_author_actor_id != own_actor_id:
        target_post = await repository.get_federated_event_by_ap_object(target_object_id) or parent
        await _notify_post_owner(
            request, target=target_post, actor_id=own_actor_id, actor_doc={}, verb_phrase="reposted your post",
        )

    await note_msc4501_native_repost(
        request, reposter_matrix_user_id=reposter_matrix_user_id, reposted_event_id=reposted_event_id,
        is_quote=True,
    )
    refresh_counts(request, target_object_id)
    return True


async def _maybe_handle_sibling_bridge_reply(
    request: Request, *, relates_to: dict, record: Msc4501Record, content: dict, actor_record, room_id: str,
    matrix_event_id: str,
) -> bool:
    """Publishes a real AP Note for a Profile-Room reply whose
    ``SOCIAL_RELATES_TO_FIELD`` ``sender`` is a SIBLING BRIDGE's own ghost
    (Bluesky via ``matrix-appservice-atproto``, Nostr via
    ``matrix-appservice-nostr`` -- see ``bridge.commands.
    is_foreign_bridge_user``, ``bridge.other_bridge_users``), per
    FEATURES.md's documented sibling-bridge feature. Distinct from a reply
    to one of THIS bridge's own (native AP) ghosts, which stays suppressed
    by the caller -- that case already has a real reply thread elsewhere
    (the ghost's own Remote User Room conversation, see
    ``bridge.reply_bridge``), so a second copy here would be purely
    redundant. A sibling-bridge ghost's content isn't ActivityPub at all,
    so there's no thread for it to join anywhere else -- this Profile Room
    post is the ONLY path it has to reach the fediverse, confirmed live
    2026-10-24 (a reply to a Bluesky-mirrored ghost's post, with no
    equivalent native-AP thread to redirect to).

    Delegates to ``bridge.reaction_bridge.send_cross_bridge_quote`` (the
    SAME mechanism a 🔁-react/``;repost``/genuine-same-room-reply to a
    sibling bridge's ghost already uses, see ``bridge.reply_bridge``'s own
    call site) rather than reimplementing Note-building/delivery here --
    one proven attribution/external_url/dedup implementation, not three
    independently-drifting ones. ``skip_echo=True`` because, unlike those
    other two callers, the triggering ``matrix_event_id`` here is already
    sitting in ``actor_record.room_id`` as the user's own real message
    (Haven posted it directly into the Profile Room) -- a second,
    synthetic echo card on top of it would just be a duplicate.
    ``target_room_id``/``target_event_id`` come straight from
    ``relates_to`` itself (MSC4501's own "room_id"/"event_id" fields,
    mandatory per the MSC) -- ``send_cross_bridge_quote`` re-fetches that
    event's CURRENT content live rather than trusting the possibly-stale
    snapshot under ``relates_to["content"]``.

    The reply's text is ``record``'s (see ``bridge.msc4501_records``),
    never the event's ``body``, which carries a "⤵️ Reply to" header and a
    permalink for clients without MSC4501 support.

    Returns ``False`` (falls through to the caller's existing suppression)
    only if the referenced event itself can no longer be fetched at all
    (see ``send_cross_bridge_quote``'s own return-False case) -- nothing
    coherent to publish in that case either."""
    target_room_id = relates_to.get("room_id")
    target_event_id = relates_to.get("event_id")
    if not target_room_id or not target_event_id:
        return False

    from bridge.reaction_bridge import send_cross_bridge_quote

    return await send_cross_bridge_quote(
        request, actor_record=actor_record, target_room_id=target_room_id, target_event_id=target_event_id,
        caption=record.caption, reactor_matrix_user_id=actor_record.matrix_user_id, matrix_event_id=matrix_event_id,
        is_reply=True, skip_echo=True, own_media_content=content if record.own_media else None,
    )


async def _maybe_handle_sibling_bridge_repost(
    request: Request, *, relates_to: dict, record: Msc4501Record, content: dict, actor_record, room_id: str,
    matrix_event_id: str, own_media: bool,
) -> bool:
    """Publishes a real AP ``Create<Note>`` for a Profile-Room ``org.matrix.
    msc4501.social.relates_to`` repost record whose ``sender`` is a SIBLING
    BRIDGE's own ghost (Bluesky/Nostr -- see ``bridge.commands.
    is_foreign_bridge_user``), the exact repost-side counterpart of
    ``_maybe_handle_sibling_bridge_reply`` above.

    Distinct from reposting one of THIS bridge's own (native AP) posts,
    which stays on the ``_maybe_suppress_msc4501_repost_record``/
    ``_maybe_handle_msc4501_quote_post`` path below (a real tracked
    ``FederatedEvent`` exists there, so an ``Announce``/``quote_uri`` makes
    sense) -- a sibling bridge's mirrored content is never ActivityPub, so
    there's no foreign object to ``Announce`` or quote, same reasoning
    ``_maybe_handle_sibling_bridge_reply`` already gives for the reply
    case.

    The record arrives here two different ways, both ending up with the
    same shape: a genuine Matrix client (e.g. Haven) reposting a sibling
    ghost's post FROM INSIDE Matrix sends it as the room owner directly;
    the sibling bridge's own app (Bluesky's/Nostr's native UI) reposting
    something mirrors the action back in as the SIBLING BRIDGE'S OWN bot,
    tagged with a ``com.beeper.per_message_profile`` naming the owner --
    ``maybe_distribute_profile_post``'s own sender-routing carve-out
    (confirmed live 2026-10-30, a Bluesky-native repost that otherwise
    never reached this function at all, see that carve-out's own comment)
    is what lets the second shape reach here as the owner's own post in
    the first place.

    Delegates to ``send_cross_bridge_quote`` exactly like the reply case --
    one proven attribution/external_url/media-attachment/dedup
    implementation. The caption is the reposter's own words for a quote
    (``record``, see ``bridge.msc4501_records``), none for a plain repost;
    ``own_media`` attaches a quote's own media instead of the original's.
    ``skip_echo=True`` for the same reason ``_maybe_handle_sibling_bridge_
    reply`` passes it: the triggering ``matrix_event_id`` is already
    sitting in the room as a real, visible record (either the client's own
    message, or the sibling bridge's own mirrored repost record) -- a
    second synthetic echo on top would just be a duplicate.

    Returns ``False`` only if the reposted event itself can no longer be
    fetched at all (see ``send_cross_bridge_quote``'s own return-False
    case) -- nothing coherent to publish in that case either."""
    target_room_id = relates_to.get("room_id")
    target_event_id = relates_to.get("event_id")
    if not target_room_id or not target_event_id:
        return False

    from bridge.reaction_bridge import send_cross_bridge_quote

    caption = record.caption if record.kind == RECORD_QUOTE else ""
    return await send_cross_bridge_quote(
        request, actor_record=actor_record, target_room_id=target_room_id, target_event_id=target_event_id,
        caption=caption, reactor_matrix_user_id=actor_record.matrix_user_id, matrix_event_id=matrix_event_id,
        is_reply=False, skip_echo=True, own_media_content=content if own_media else None,
    )


async def maybe_distribute_profile_post(request: Request, event: dict) -> bool:
    """Returns True if this event belonged to a linked Profile Room (handled,
    successfully distributed or not) -- callers shouldn't process it further."""
    if event.get("type") not in OUTBOUND_EVENT_TYPES:
        return False

    content = normalized_message_content(event)
    if message_addresses_bot(content, request.app.state.config) or is_foreign_bot_command(
        content, request.app.state.config
    ):
        # bridge.commands.maybe_handle_command runs earlier in the dispatch
        # chain and normally intercepts anything tagging the bot before we're
        # ever even reached -- this is a second, independent guarantee of
        # our own: whatever happens upstream, a message addressed to the bot
        # -- or to a DIFFERENT bot/bridge sharing this room, see
        # bridge.commands.is_foreign_bot_command -- must never be mistaken
        # for ordinary post content and federated out to followers. Bot
        # bookkeeping stays in Matrix, full stop.
        return True

    if is_chat_message(content):
        return True  # said in the Profile Room's chat, not posted

    if (content.get("m.relates_to") or {}).get("rel_type") == "m.replace":
        # bridge.edit_bridge runs earlier in the dispatch chain and
        # consumes every edit -- this is a second, independent guarantee
        # of our own (same pattern as the bot-address check above): an
        # edit event's "* ..." fallback body must never federate as a
        # fresh post, which is exactly what happened before edit handling
        # existed (2026-07-04).
        return True

    room_id = event.get("room_id", "")
    sender = event.get("sender", "")
    matrix_event_id = event.get("event_id")
    if not room_id or not sender or not matrix_event_id:
        return False

    repository = request.app.state.repository
    config = request.app.state.config
    actor_record = await repository.get_local_actor_by_room_id(room_id)
    if actor_record is None:
        return False  # not a linked Profile Room
    room_owner = actor_record
    posted_elsewhere = False
    # Someone the owner allowed to post as this identity (";posters"): their
    # message goes out exactly as the owner's would, as this room's identity.
    poster = await poster_identity(request, sender=sender, room_id=room_id)
    if poster is not None and poster.parked:
        return True
    if actor_record.matrix_user_id != sender and poster is None:
        # A sibling bridge's OWN bot (not a puppeted ghost) posting its
        # native MSC4501 repost record into the room OWNER's own Profile
        # Room, under a com.beeper.per_message_profile naming the owner
        # themselves: this is the sibling bridge mirroring the owner's OWN
        # repost action, done on Bluesky/Nostr's own app, not a stray
        # message from an unrelated bot (confirmed live 2026-10-30: a
        # Bluesky repost of another account's post showed up this way,
        # sender=@bluesky's own bot mxid, per_message_profile.id=the owner's
        # own mxid). Without this carve-out, is_foreign_bridge_user below
        # treated it exactly like any other sibling-bridge bot message and
        # bailed out before ever reaching the SOCIAL_REL_TYPE_REPOST
        # handling further down -- confirmed live the same day, nothing
        # federated at all for this kind of repost. actor_record stays the
        # room owner's own record (no reassignment needed, unlike the real
        # guest-post case below).
        sibling_repost_for_owner = (
            is_foreign_bridge_user(sender, config)
            and (content.get(PER_MESSAGE_PROFILE_FIELD) or {}).get("id") == actor_record.matrix_user_id
            and (content.get(SOCIAL_RELATES_TO_FIELD) or {}).get("rel_type") == SOCIAL_REL_TYPE_REPOST
        )
        # A post or reply the owner made in another network's app, shown
        # here by a sibling bridge's bot with the posted-elsewhere marker
        # (see bridge.posted_elsewhere for every check, which only an
        # exactly listed sibling bot can pass): published as the owner's own.
        posted_elsewhere = posted_elsewhere_by(config, event, actor_record.matrix_user_id)
        if posted_elsewhere:
            if await is_matrix_only(config, repository, actor_record.matrix_user_id):
                return True  # nothing a matrix-only owner sends goes out, see appservice_routes
            from bridge.reply_bridge import _extract_reply_target_event_id, maybe_federate_reply

            if _extract_reply_target_event_id(content):
                # The owner's reply goes down the owner's reply path, as
                # the owner, on a copy of the event: event["sender"] itself
                # stays the bot's, and commands never run (they're caught
                # above, and maybe_federate_reply checks them again).
                if await maybe_federate_reply(request, {**event, "sender": actor_record.matrix_user_id}):
                    return True
        elif sibling_repost_for_owner:
            pass
        elif (
            is_own_bot(sender, config)
            or sender.startswith(f"@{config.appservice.user_prefix}")
            or is_foreign_bridge_user(sender, config)
        ):
            return False  # the bot's / a ghost's own messages -- ours or a sibling bridge's -- are never guest posts
        else:
            guest_resolution = await ensure_shadow_actor(request, sender=sender, room_id=room_id)
            guest_record = guest_resolution.record
            if guest_record is None:
                return False  # not eligible for even a shadow identity (access off, or not allowlisted)
            if guest_resolution.created:
                try:
                    await request.app.state.synapse.send_message_event(
                        room_id,
                        {"msgtype": "m.notice", "body": await shadow_created_notice(request, guest_record)},
                        as_user_id=f"@{config.appservice.bot_localpart}:{config.synapse.server_name}",
                    )
                except Exception:
                    logger.warning("Failed to send shadow-identity-created notice to %s", room_id, exc_info=True)
            # A DIFFERENT local user posting in someone else's Profile Room
            # (user-requested, 2026-07-04): federate it as the GUEST's own post
            # -- minted under their actor, signed by them, on their outbox --
            # with the room owner's mention tacked on the front (below), the
            # nearest fediverse equivalent of walking into someone's room to
            # talk to them. Without this, the message stayed Matrix-only, so
            # the owner's later on-Matrix replies to it federated as fresh
            # context-free posts instead of replies.
            actor_record = guest_record

    # A leftover Profile Room from a past full period (the room owner's own
    # post) or a shadow-tier THIRD-PARTY identity posting as a GUEST in
    # someone else's room (the guest_record reassignment just above) must
    # not distribute while the poster is currently effective-shadow -- per
    # this feature's truth table, the room stays exactly as-is on the
    # Matrix side, it just stops being cross-posted to the fediverse.
    # First-party is deliberately excluded from this check (unlike the
    # command-dispatch gate, which also only ever restricted third
    # parties) -- a first-party guest who just got auto-provisioned a
    # brand new shadow identity (room_id == "") above still gets their
    # post distributed under it normally; shadow is their default state,
    # not a restriction. See effective_identity_tier's docstring.
    if actor_record.is_third_party and await effective_identity_tier(request, actor_record) == "shadow":
        return True

    if await repository.get_federated_event_by_matrix_event(matrix_event_id) is not None:
        return True  # already distributed (e.g. a redelivered transaction) -- nothing to do

    # A Profile Room message carrying an MSC4501 social.relates_to record:
    # a plain repost, a quote, or a cross-posted reply, read the same way
    # everywhere (see bridge.msc4501_records.classify_msc4501_record). Only
    # the classified caption is ever published: the event's own body
    # carries a header, quoted lines and a permalink for clients without
    # MSC4501 support. ``reposter`` keys the one-act-per-post bookkeeping
    # the same way the paired 🔁 reaction does (its Matrix sender).
    relates_to = content.get(SOCIAL_RELATES_TO_FIELD)
    record = classify_msc4501_record(content)
    reposter = sender if poster is not None else actor_record.matrix_user_id
    original_event_id = relates_to.get("event_id") if isinstance(relates_to, dict) else None

    # A genuine reply typed from inside the Profile Room itself (e.g.
    # hitting "reply" on a ghost's mirrored message there) previously fell
    # straight through to the ordinary fresh-post path below with no
    # in_reply_to ever set -- federating as a context-free standalone post
    # with no sign it was ever a reply to anything (confirmed live
    # 2026-10-24, a reply to a ghost's post appearing as an unrelated top-
    # level post on a remote instance).
    #
    # Two cases, discriminated by whether the referenced ghost belongs to
    # a SIBLING bridge (see is_foreign_bridge_user/bridge.
    # other_bridge_users): a reply to one of THIS bridge's own native AP
    # ghosts is suppressed -- that ghost already has a real reply thread
    # elsewhere (its own Remote User Room conversation, see
    # bridge.reply_bridge), so a Profile Room copy is purely redundant
    # (confirmed 2026-10-24: a reply to a native AP ghost going out as a
    # second, context-free standalone post was exactly this redundancy,
    # not a missing feature). A reply to a SIBLING bridge's ghost (Bluesky/
    # Nostr content mirrored in) is NOT redundant -- that content isn't
    # ActivityPub at all, so this Profile Room post is the only path it
    # ever has to reach the fediverse (see FEATURES.md's documented
    # sibling-bridge behavior, and _maybe_handle_sibling_bridge_reply) --
    # unless the same reply already went out from the original's own
    # thread (bridge.reply_bridge): an MSC4501 client sends both, and only
    # the first of the two publishes (see claim_reply_copy).
    if record.kind == RECORD_REPLY:
        reply_sender = relates_to.get("sender") or ""
        if is_foreign_bridge_user(reply_sender, config):
            if not claim_reply_copy(reposter, original_event_id or "", record.caption, "copy"):
                return True
            if record.own_media and not await prepare_video(
                request, content=content, room_id=room_id, post_event_id=matrix_event_id,
            ):
                return True  # held while its video is converted
            if await _maybe_handle_sibling_bridge_reply(
                request, relates_to=relates_to, record=record, content=content,
                actor_record=actor_record, room_id=room_id, matrix_event_id=matrix_event_id,
            ):
                return True
            # No external_url to link back to -- nothing coherent to
            # publish, so this falls through to the same suppression as a
            # native-ghost reply rather than a context-free post.
        return True

    if record.kind in (RECORD_PLAIN, RECORD_QUOTE):
        repost_target_sender = relates_to.get("sender") or ""
        if is_foreign_bridge_user(repost_target_sender, config):
            if record.kind == RECORD_PLAIN and repost_already_published(reposter, original_event_id or ""):
                return True  # the paired 🔁 already published this boost
            note_repost_act(reposter, original_event_id or "", ACT_QUOTE if record.kind == RECORD_QUOTE else ACT_BOOST)
            own_media = record.own_media and not is_foreign_bridge_user(sender, config)
            if own_media and not await prepare_video(
                request, content=content, room_id=room_id, post_event_id=matrix_event_id,
            ):
                return True  # held while its video is converted
            if await _maybe_handle_sibling_bridge_repost(
                request, relates_to=relates_to, record=record, content=content,
                actor_record=actor_record, room_id=room_id, matrix_event_id=matrix_event_id,
                # A sibling bridge's own card (sibling_repost_for_owner) carries
                # a preview of the original's media, never media of its own.
                own_media=own_media,
            ):
                return True
            # Couldn't fetch the reposted event at all -- nothing coherent
            # to publish, so this falls through to the same suppression a
            # native-ghost repost record already gets below.
        if record.kind == RECORD_PLAIN:
            # A genuine MSC4501-native caption-less repost (a real MSC4501
            # client, not Element's own "forward message") is published by
            # its paired 🔁 reaction (see maybe_federate_reaction), or by
            # this record if no reaction comes (the reposter may not be in
            # the original's room; see
            # _publish_repost_record_without_reaction). This also keeps this accompanying record from publishing the
            # permalink text as a new post in the owner's name; see
            # _maybe_suppress_msc4501_repost_record for the full reasoning.
            # Another bridge's card (sent by its bot after the same 🔁
            # reaction) isn't a native record: this bridge's own card stays.
            native = not is_foreign_bridge_user(sender, config)
            if await _maybe_suppress_msc4501_repost_record(
                request, relates_to=relates_to, reposter_matrix_user_id=reposter, native=native,
            ) and native:
                await _publish_repost_record_without_reaction(
                    request, original_event_id=original_event_id, actor_record=actor_record, room_id=room_id,
                    matrix_event_id=matrix_event_id, reposter_matrix_user_id=reposter,
                )
            return True
        # A genuine quote-post (repost + real commentary), which needs its
        # OWN Create/quote_uri sent out (see _maybe_handle_msc4501_quote_post)
        # rather than falling through to the ordinary fresh-post path below,
        # which has no way to attach a quote_uri. Falls through only if the
        # quoted post isn't one we're tracking (a plain Matrix user's post,
        # say): then the quoter's own words (and media) go out as an
        # ordinary post, never the quote card's header, quoted lines or
        # permalink.
        if await _maybe_handle_msc4501_quote_post(
            request, relates_to=relates_to, record=record, content=content,
            actor_record=actor_record, room_id=room_id, matrix_event_id=matrix_event_id,
            reposter_matrix_user_id=reposter,
        ):
            return True
        content = msc4501_render_content(content)

    # A forwarded mirrored post becomes a repost of the original, not a new
    # post published in the owner's name -- see _maybe_repost_forwarded_post.
    # Never for an MSC4501 record, whose own external_url (if any) is the
    # quoted post's, not a sign of a forward.
    external_url = content.get("external_url")
    # A marked post from another app links to itself there, not to a post
    # forwarded here.
    if record.kind == RECORD_NONE and isinstance(external_url, str) and external_url and not posted_elsewhere:
        if await _maybe_repost_forwarded_post(
            request,
            actor_record=actor_record,
            room_id=room_id,
            matrix_event_id=matrix_event_id,
            external_url=external_url,
        ):
            return True

    if not await resolve_attachment_or_request_confirmation(
        request, content=content, room_id=room_id, sender=sender, trigger_event_id=matrix_event_id,
    ):
        return True  # an encrypted attachment, confirmation requested, nothing federates yet

    raw_body = (content.get("body") or "").strip()
    base = config.bridge.public_base_url
    attachment = build_ap_attachment(domains.base_of(actor_record.username, base), content)
    # A media message's `body` is its real caption only under the caption
    # convention (separate differing `filename` -- how Element X posts an
    # image with text); otherwise it's just the filename, not post text.
    body = media_caption(content) if attachment is not None else raw_body
    if not body and attachment is None:
        return False

    if attachment is not None:
        await repository.mark_media_published(content["url"])

    # A Matrix mention of a ghost user (a fediverse account mirrored here)
    # should read as a real fediverse mention on the other end, not the
    # ghost's Matrix display name or raw MXID -- see bridge.mentions. A
    # remote handle typed out by hand (never touching m.mentions at all)
    # needs its own, separate resolution pass.
    mention_tags: list[dict] = []
    mention_cc: list[str] = []
    if body:
        body, mention_tags, mention_cc = await resolve_pill_mentions(request, body, content)
        already_tagged = {tag["name"].lstrip("@").lower() for tag in mention_tags if tag.get("name")}
        plaintext_tags, plaintext_cc = await resolve_plaintext_mentions(request, body, already_tagged=already_tagged)
        mention_tags += plaintext_tags
        mention_cc += plaintext_cc
        already_tagged = {tag["name"].lstrip("@").lower() for tag in mention_tags if tag.get("name")}
        body, mxid_tags, mxid_cc = await resolve_plaintext_mxid_mentions(request, body, already_tagged=already_tagged)
        mention_tags += mxid_tags
        mention_cc += mxid_cc

    formatted_body = content.get("formatted_body")
    if actor_record is not room_owner:
        # Guest post: tack the room owner's mention onto the front (unless
        # the guest already mentioned them themselves -- no double-tagging,
        # same rule as reply participant carryover), so the fediverse side
        # reads it as directed at the profile's owner and notifies them.
        owner_actor_id = actor_url(base, room_owner.username)
        owner_handle = domains.handle(room_owner.username)
        already_mentioned = owner_actor_id in {tag.get("href") for tag in mention_tags} or owner_handle in body
        if not already_mentioned:
            body = f"{owner_handle} {body}".strip()
            # formatted_body owes the same tack-on, or it'd build content
            # missing the owner mention entirely once matrix_body_to_note_html
            # prefers it over the (correctly updated) plain body below.
            if isinstance(formatted_body, str) and formatted_body.strip():
                formatted_body = f"{html.escape(owner_handle)} {formatted_body}"
            mention_tags.insert(0, {"type": "Mention", "href": owner_actor_id, "name": owner_handle})
            mention_cc.insert(0, owner_actor_id)

    # Real fediverse clients write a mention's <a> into their post's HTML
    # themselves; a hand-typed plain mention needs its own anchor added
    # here too -- see bridge.activitypub.sanitize.matrix_body_to_note_html.
    mention_links = {tag["name"]: tag["href"] for tag in mention_tags if tag.get("name") and tag.get("href")}
    emoji_tags = await extract_outbound_emoji_tags(repository, base, content.get("formatted_body"))

    note_id = f"{actor_url(base, actor_record.username)}/notes/{uuid.uuid4().hex}"
    published = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    note = Note(
        id=note_id,
        attributed_to=actor_url(base, actor_record.username),
        content=matrix_body_to_note_html(body, formatted_body, mention_links) if body else "",
        published=published,
        to=[AS_PUBLIC],
        cc=[followers_url(base, actor_record.username), *mention_cc],
        attachment=[attachment] if attachment else [],
        tag=mention_tags + emoji_tags,
    )
    create_activity = Activity(
        id=f"{note_id}/activity",
        type="Create",
        actor=actor_url(base, actor_record.username),
        object=note,
        published=published,
        to=note.to,
        cc=note.cc,
    )

    await repository.record_federated_event(
        FederatedEvent(
            event_id=matrix_event_id,
            room_id=room_id,
            ap_object_id=note_id,
            author_actor_id=actor_url(base, actor_record.username),
        )
    )

    followers = await repository.list_followers(actor_record.username)
    # A mentioned account isn't necessarily a follower -- without delivering
    # to it directly too, it would never actually receive (and so never be
    # notified of) a post that only reaches people already following this
    # actor. dict.fromkeys de-dupes while preserving order, for anyone who's
    # both. deliver_to_actor_or_followers handles a recipient being ANOTHER
    # LOCAL bridge user (a guest post's mention of the room owner, most
    # notably): their real followers get the delivery instead of a useless
    # "no inbox" warning -- the same convention bridge.reply_bridge already
    # uses for exactly this situation. Best-effort throughout, never raises.
    #
    # Fanned out (asyncio.gather) rather than one recipient at a time: each
    # call here targets exactly ONE remote actor, so deliver_to_actor_or_followers'
    # own internal concurrency (see its docstring) never kicks in for more
    # than a single delivery at once -- a sequential await loop over a
    # popular local actor's real follower list made the overall wall-clock
    # time scale with follower count instead of with the slowest single
    # delivery, which is exactly what left a "Sent." confirmation lagging
    # tens of seconds behind the post already being live on the fediverse
    # side (confirmed live 2026-10-17, ~50s for an ordinary follower count).
    # Already bounded app-wide by deliver_to_actor_or_followers' own
    # semaphore, so gathering here doesn't reintroduce the unbounded-
    # concurrent-connections problem a plain non-semaphored gather would.
    recipients = list(dict.fromkeys([*followers, *mention_cc]))
    await asyncio.gather(*(
        deliver_to_actor_or_followers(
            request,
            target_actor_id=recipient_actor_id,
            activity=create_activity.to_dict(),
            key_id=main_key_id(base, actor_record.username),
            private_key_pem=actor_record.private_key_pem,
        )
        for recipient_actor_id in recipients
    ))

    return True


async def maybe_handle_topic_change(request: Request, event: dict) -> bool:
    """Returns True if this event was an ``m.room.topic`` change in a linked
    Profile Room (handled -- keeps the local actor's AP ``summary`` in sync
    with it, and pushes the change out to followers -- see
    ``push_profile_update``). Matrix's own power levels already gated who
    could set the topic in the first place, so this doesn't separately
    check who sent it -- same trust level as the room's name/avatar, which
    anyone sufficiently-powered in the room can already set."""
    if event.get("type") != "m.room.topic":
        return False
    content = event.get("content") or {}
    topic = content.get("topic")
    if not isinstance(topic, str):
        return False

    room_id = event.get("room_id", "")
    if not room_id:
        return False

    repository = request.app.state.repository
    actor_record = await repository.get_local_actor_by_room_id(room_id)
    if actor_record is None:
        return False  # not a linked Profile Room

    if actor_record.summary != topic:
        actor_record = dataclasses.replace(actor_record, summary=topic)
        await repository.register_local_actor(actor_record)
        await push_profile_update(request, actor_record)
    return True


async def maybe_handle_room_name_change(request: Request, event: dict) -> bool:
    """Returns True if this event was an ``m.room.name`` change in a linked
    Profile Room (handled -- keeps the local actor's AP display name in
    sync with it, and pushes the change out to followers). Same trust
    model as ``maybe_handle_topic_change``."""
    if event.get("type") != "m.room.name":
        return False
    content = event.get("content") or {}
    name = content.get("name")
    if not isinstance(name, str) or not name:
        return False

    room_id = event.get("room_id", "")
    if not room_id:
        return False

    repository = request.app.state.repository
    actor_record = await repository.get_local_actor_by_room_id(room_id)
    if actor_record is None:
        return False  # not a linked Profile Room

    if actor_record.display_name != name:
        actor_record = dataclasses.replace(actor_record, display_name=name)
        await repository.register_local_actor(actor_record)
        await push_profile_update(request, actor_record)
    return True


async def maybe_handle_room_avatar_change(request: Request, event: dict) -> bool:
    """Returns True if this event was an ``m.room.avatar`` change in a
    linked Profile Room (handled -- keeps the local actor's AP avatar in
    sync with it, and pushes the change out to followers). Same trust
    model as ``maybe_handle_topic_change``.

    The new avatar is published through the bridge's own media proxy (see
    ``bridge.activitypub.routes.get_media``), same as an avatar set at
    ``create profile``/``link profile`` time -- a remote fediverse server
    has no access token to fetch Matrix media directly, and the mxc URI
    has to be added to the publish allowlist before the proxy will ever
    serve it (an unpublished mxc:// isn't otherwise exposed)."""
    if event.get("type") != "m.room.avatar":
        return False
    content = event.get("content") or {}
    avatar_mxc = content.get("url")
    if avatar_mxc is not None and not isinstance(avatar_mxc, str):
        return False

    room_id = event.get("room_id", "")
    if not room_id:
        return False

    repository = request.app.state.repository
    actor_record = await repository.get_local_actor_by_room_id(room_id)
    if actor_record is None:
        return False  # not a linked Profile Room

    if not avatar_mxc:
        # Removed from the room (profile sync, or by hand): removed from the profile too.
        if actor_record.icon_url is not None:
            actor_record = dataclasses.replace(actor_record, icon_url=None)
            await repository.register_local_actor(actor_record)
            await push_profile_update(request, actor_record)
        return True

    config = request.app.state.config
    try:
        icon_url = media_url(domains.base_of(actor_record.username, config.bridge.public_base_url), avatar_mxc)
    except ValueError:
        logger.info("Room avatar %r for %s is not an mxc:// URI; ignoring", avatar_mxc, room_id)
        return True

    if actor_record.icon_url != icon_url:
        await repository.mark_media_published(avatar_mxc)
        actor_record = dataclasses.replace(actor_record, icon_url=icon_url)
        await repository.register_local_actor(actor_record)
        await push_profile_update(request, actor_record)
    return True


async def maybe_handle_room_banner_change(request: Request, event: dict) -> bool:
    """Returns True if this event was a ``PROFILE_BANNER_STATE_TYPE`` change
    in a linked Profile Room (handled -- keeps the local actor's AP banner
    (``image``) in sync with it, and pushes the change out to followers).
    Banner counterpart of ``maybe_handle_room_avatar_change``."""
    if event.get("type") != PROFILE_BANNER_STATE_TYPE:
        return False
    content = event.get("content") or {}
    banner_mxc = content.get("url")
    if banner_mxc is not None and not isinstance(banner_mxc, str):
        return False

    room_id = event.get("room_id", "")
    if not room_id:
        return False

    repository = request.app.state.repository
    actor_record = await repository.get_local_actor_by_room_id(room_id)
    if actor_record is None:
        return False  # not a linked Profile Room

    if not banner_mxc:
        # Removed from the room (profile sync, or by hand): removed from the profile too.
        if actor_record.banner_url is not None:
            actor_record = dataclasses.replace(actor_record, banner_url=None)
            await repository.register_local_actor(actor_record)
            await push_profile_update(request, actor_record)
        return True

    config = request.app.state.config
    try:
        banner_url = media_url(domains.base_of(actor_record.username, config.bridge.public_base_url), banner_mxc)
    except ValueError:
        logger.info("Room banner %r for %s is not an mxc:// URI; ignoring", banner_mxc, room_id)
        return True

    if actor_record.banner_url != banner_url:
        await repository.mark_media_published(banner_mxc)
        actor_record = dataclasses.replace(actor_record, banner_url=banner_url)
        await repository.register_local_actor(actor_record)
        await push_profile_update(request, actor_record)
    return True
