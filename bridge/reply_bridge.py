"""Federates Matrix replies/thread-replies (in Remote User Rooms or Profile
Rooms) out to the fediverse post they're responding to.

Triggered for every ``m.room.message`` event the AppService receives: if the
event is a reply -- a rich reply or a thread reply, Matrix's two relation
shapes -- to a Matrix event that mirrors, or is itself chained from, a
fediverse post (tracked via ``ActorRepository.record_federated_event``),
this builds a ``Create{Note}`` activity addressed to that post's author and
delivers it to their inbox, signed with the replying Matrix user's own
linked Profile Room actor. Media attachments are handled exactly like
``bridge.profile_posts`` (via the same ``build_ap_attachment``), so a reply
that's a photo/video/audio/file -- with or without accompanying text --
attaches it rather than silently dropping it.

The reply's *immediate* Matrix parent might be one of our OWN local actors'
earlier messages -- most commonly, continuing your own thread by replying
to your own prior reply, but also just as validly a DIFFERENT local bridge
user's post (e.g. replying inside their Profile Room, which you can be a
member of without being its owner). Only the "continuing your own thread"
case has no fediverse party to deliver to via that immediate parent:
self-delivering would just loop the activity back into our own inbound
handler, which refuses to do anything with it (see
``bridge.note_mirroring.resolve_and_invite_ghost``'s docstring). So the
actual delivery target is resolved separately -- walking up to the thread
root's author only when the immediate parent's author IS the sender
themselves -- while ``inReplyTo`` still correctly references the immediate
parent either way. A DIFFERENT local user's post is treated exactly like a
remote one: the reply is addressed to them and delivered to THEIR real
followers (see ``deliver_to_actor_or_followers``), not self-delivered,
since they already see it live in Matrix and have no inbox of their own
worth POSTing to.

A message sent in a ghost DM room (``bridge.note_mirroring.mirror_direct_message``)
that ISN'T a reply at all still goes out -- as a fresh, unthreaded message to
that same conversation partner (see ``_send_outbound_dm``) rather than being
dropped or rejected, since the room only ever has one fediverse party to
address it to regardless of whether a specific message was picked to reply
to. A notice tells the sender it went out that way (not as a reply), so they
know to reply directly to a specific message next time if they want it
threaded there instead.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from urllib.parse import urlsplit

from fastapi import Request

from bridge import domains
from bridge.activitypub.models import AS_PUBLIC, Activity, Note
from bridge.activitypub.nodeinfo import remote_software_name
from bridge.activitypub.sanitize import matrix_body_to_note_html, strip_reply_fallback, strip_reply_fallback_html
from bridge.activitypub.urls import actor_url, followers_url, main_key_id, username_from_actor_url
from bridge.commands import (
    is_foreign_bot_command,
    is_foreign_bridge_user,
    message_addresses_bot,
)
from bridge.allowed_posters import ensure_posting_actor
from bridge.shadow_identity import ensure_shadow_actor, is_third_party_still_allowed, shadow_created_notice
from bridge.custom_emoji import extract_outbound_emoji_tags
from bridge.converted_video import prepare as prepare_video
from bridge.media import (
    OUTBOUND_EVENT_TYPES,
    build_ap_attachment,
    media_caption,
    normalized_message_content,
    resolve_attachment_or_request_confirmation,
)
from bridge.mentions import (
    collect_reply_participants,
    resolve_pill_mentions,
    resolve_plaintext_mentions,
    resolve_plaintext_mxid_mentions,
)
from bridge.msc4501_records import claim_reply_copy
from bridge.social_chat import is_chat_message
from bridge.note_mirroring import deliver_to_actor_or_followers
from bridge.post_counts import refresh_counts
from bridge.repository import FederatedEvent
from bridge.synapse_client import SynapseError
from bridge.domain_bots import is_own_bot

logger = logging.getLogger(__name__)


def _effective_ap_object_id(fe: FederatedEvent) -> str:
    """The AP object id a reply's ``inReplyTo`` should actually name.

    For an ordinary mirrored post/reply this is just its own
    ``ap_object_id`` -- but for a mirrored repost (an inbound ``Announce``),
    ``ap_object_id`` deliberately names the Announce *activity itself* (see
    ``FederatedEvent``'s docstring), which isn't a real Note/Object at all;
    naming it in ``inReplyTo`` produces a reply most fediverse software
    can't properly thread (or even accept) since it doesn't resolve to an
    actual post. ``reposted_object_id`` is the real reposted Note's own id.
    """
    return fe.reposted_object_id or fe.ap_object_id


def _effective_author_actor_id(fe: FederatedEvent) -> str:
    """The actor a reply should actually be addressed/delivered to.

    Same reasoning as ``_effective_ap_object_id``: a mirrored repost's own
    ``author_actor_id`` is the reposter, who merely reshared the post --
    replying should reach the post's actual original author instead.
    """
    return fe.reposted_author_actor_id or fe.author_actor_id


async def _resolve_remote_recipient(
    request: Request, parent: FederatedEvent, *, sender_username: str
) -> FederatedEvent | None:
    """Find who a reply should actually be addressed/delivered to.

    Returns ``parent`` itself unless its (effective -- see
    ``_effective_author_actor_id``) author is ``sender_username``
    THEMSELVES -- i.e. they're continuing their own earlier thread. That's
    the only case with no fediverse party to reach via this specific
    parent: a genuinely remote author is obviously a real recipient, but so
    is a DIFFERENT local bridge user -- they have real fediverse followers
    of their own who need this reply delivered to them (see
    ``bridge.note_mirroring.deliver_to_actor_or_followers``), exactly as if
    they were a remote account, even though the person themselves already
    sees it live in Matrix and needs no delivery for their own sake.

    When it IS the sender's own earlier post, walks up to the thread
    root's author instead -- almost always the actual other party the
    thread is with -- and returns None only if that's ALSO the sender
    themselves (or untracked), meaning this is an entirely local
    self-thread with no other party to reach at all.
    """
    base = request.app.state.config.bridge.public_base_url
    parent_author_username = username_from_actor_url(base, _effective_author_actor_id(parent))
    if parent_author_username != sender_username:
        return parent  # remote, or a DIFFERENT local bridge user -- both are real recipients

    if not parent.thread_root_event_id or parent.thread_root_event_id == parent.event_id:
        return None  # no further ancestor -- this is a fully local self-thread

    repository = request.app.state.repository
    root = await repository.get_federated_event_by_matrix_event(parent.thread_root_event_id)
    if root is None:
        return None
    root_author_username = username_from_actor_url(base, _effective_author_actor_id(root))
    if root_author_username == sender_username:
        return None  # the root is also the sender's own -- nothing else to reach

    return root


async def derive_in_reply_to(repository, content: dict) -> str | None:
    """Re-derive the ``inReplyTo`` the original delivery sent for an
    already-mirrored reply, from its Matrix event ``content`` alone.

    Exists for the AP serving routes (``bridge.activitypub.routes``'
    ``get_note``/outbox): they reconstruct a Note fresh from its Matrix
    event, and a reconstruction without ``inReplyTo`` reads as a standalone
    post to any instance that learns of the post by FETCHING it rather
    than receiving the delivered ``Create`` -- confirmed live (2026-07-03)
    as a reply threading correctly on an instance that got the delivery
    but rendering standalone on one that dereferenced it. Mirrors exactly
    how ``maybe_federate_reply`` resolved the parent at send time
    (including the thread-root fallback for an untracked immediate
    parent), so the served copy can't disagree with what was delivered.
    """
    target_event_id = _extract_reply_target_event_id(content)
    if not target_event_id:
        return None
    parent = await repository.get_federated_event_by_matrix_event(target_event_id)
    if parent is None:
        relates_to = content.get("m.relates_to") or {}
        if relates_to.get("rel_type") == "m.thread":
            root_event_id = relates_to.get("event_id")
            if root_event_id and root_event_id != target_event_id:
                parent = await repository.get_federated_event_by_matrix_event(root_event_id)
    if parent is None:
        return None
    return _effective_ap_object_id(parent)


def _extract_reply_target_event_id(content: dict) -> str | None:
    """Find the event being replied to, covering both Matrix relation shapes.

    Rich replies put it directly at ``m.relates_to.m.in_reply_to.event_id``.
    Thread replies use ``rel_type: m.thread`` with their own nested
    ``m.in_reply_to`` pointing at the specific event being replied to within
    the thread (falling back to the thread root for clients that omit it).
    """
    relates_to = content.get("m.relates_to") or {}
    if relates_to.get("rel_type") == "m.thread":
        in_reply_to = relates_to.get("m.in_reply_to") or {}
        return in_reply_to.get("event_id") or relates_to.get("event_id")
    in_reply_to = relates_to.get("m.in_reply_to") or {}
    return in_reply_to.get("event_id")


async def _send_outbound_dm(
    request: Request,
    *,
    event: dict,
    content: dict,
    room_id: str,
    actor_record,
    recipient_actor_id: str,
    in_reply_to: str | None,
    thread_root_event_id: str | None,
) -> bool:
    """Build, deliver, and record a ``Create{Note}`` addressed privately to
    ``recipient_actor_id`` ONLY (never ``AS_PUBLIC``) -- shared by both a
    genuine reply within a ghost DM room and a fresh, unthreaded message in
    one (see ``maybe_federate_reply``), which differ only in whether the
    resulting Note has an ``inReplyTo`` and what ``thread_root_event_id`` the
    recorded ``FederatedEvent`` inherits. Mirrors the equivalent portion of
    ``maybe_federate_reply``'s own public-reply handling -- kept separate
    (rather than folded into one generic function covering both) since the
    public case's ``to``/``cc`` addressing and recipient resolution are
    different enough that sharing would need more branching than it'd save.

    ``content``'s HTML wrapping (``matrix_body_to_note_html`` -- every other
    outbound Note, DM or public, gets this) assumes a Mastodon-family
    recipient that renders ``content`` as sanitized HTML. Confirmed live
    2026-07-14: Shoot (github.com/MaddyUnderStars/shoot) stores AND
    displays a message's ``content`` completely raw, no HTML parsing at
    all (its own transformer just does ``content: note.content``/
    ``content: message.content`` in both directions, verbatim) -- so the
    ``<p>...</p>`` tags show up as literal, visible text in its UI instead
    of ever being rendered as paragraphs. Detected via NodeInfo (see
    ``bridge.activitypub.nodeinfo.remote_software_name`` -- nothing in a
    Shoot actor DOCUMENT itself is distinguishable from an ordinary
    Mastodon ``Person``), and only applied here (DM/Chat delivery to a
    single known fediverse party) -- ordinary public replies keep the HTML
    convention unconditionally, since Shoot's own channel/guild model
    doesn't interact with that path at all yet (see GitHub issue #3).

    Returns whether it actually proceeded to send anything: False means
    an encrypted attachment blocked it pending confirmation (see
    bridge.media.resolve_attachment_or_request_confirmation), which
    callers need to know so they don't send a follow-up notice describing
    something that was never actually sent.
    """
    repository = request.app.state.repository
    config = request.app.state.config
    base = config.bridge.public_base_url

    if not await resolve_attachment_or_request_confirmation(
        request, content=content, room_id=room_id, sender=event.get("sender", ""),
        trigger_event_id=event.get("event_id") or "",
    ):
        return False  # an encrypted attachment, confirmation requested, nothing federates yet

    attachment = build_ap_attachment(domains.base_of(actor_record.username, base), content)
    # A media message's `body` is its real caption only under the caption
    # convention (separate differing `filename`); otherwise it's just the
    # filename, not message text -- see bridge.media.media_caption.
    raw_body = strip_reply_fallback(content.get("body") or "")
    body = strip_reply_fallback(media_caption(content)) if attachment is not None else raw_body
    if not body and attachment is None:
        return True

    if attachment is not None:
        await repository.mark_media_published(content["url"])

    # A Matrix mention of a ghost user should read as a real fediverse
    # mention on the other end -- see bridge.mentions. A remote handle typed
    # out by hand (never touching m.mentions at all) needs its own,
    # separate resolution pass.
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
    mention_links = {tag["name"]: tag["href"] for tag in mention_tags if tag.get("name") and tag.get("href")}
    emoji_tags = await extract_outbound_emoji_tags(repository, base, content.get("formatted_body"))

    note_id = f"{actor_url(base, actor_record.username)}/notes/{uuid.uuid4().hex}"
    published = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    recipient_domain = urlsplit(recipient_actor_id).hostname or ""
    software = await remote_software_name(request, recipient_domain) if recipient_domain else None
    # See this function's own docstring -- Shoot renders `content` completely
    # raw, so the usual HTML wrapping shows up as literal tag text there.
    formatted_body = strip_reply_fallback_html(content.get("formatted_body") or "")
    content_html = (
        body if software == "shoot" else matrix_body_to_note_html(body, formatted_body, mention_links)
    )

    note = Note(
        id=note_id,
        attributed_to=actor_url(base, actor_record.username),
        content=content_html if body else "",
        published=published,
        to=[recipient_actor_id],
        cc=mention_cc,
        in_reply_to=in_reply_to,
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

    # Someone else mentioned in the text isn't necessarily the DM partner,
    # and has no other route to receive this activity -- deliver to them
    # directly too, or the mention would never actually reach them. Fanned
    # out (asyncio.gather) rather than one recipient at a time -- see
    # bridge.profile_posts.maybe_distribute_profile_post's own fan-out
    # comment for why a sequential loop here would scale with recipient
    # count instead of with the slowest single delivery.
    recipients = list(dict.fromkeys([recipient_actor_id, *mention_cc]))
    await asyncio.gather(*(
        deliver_to_actor_or_followers(
            request,
            target_actor_id=target_actor_id,
            activity=create_activity.to_dict(),
            key_id=main_key_id(base, actor_record.username),
            private_key_pem=actor_record.private_key_pem,
        )
        for target_actor_id in recipients
    ))

    matrix_event_id = event.get("event_id")
    if matrix_event_id:
        await repository.record_federated_event(
            FederatedEvent(
                event_id=matrix_event_id,
                room_id=room_id,
                ap_object_id=note_id,
                author_actor_id=actor_url(base, actor_record.username),
                thread_root_event_id=thread_root_event_id,
            )
        )
    return True


async def maybe_federate_reply(request: Request, event: dict) -> bool:
    """Returns True if this event was a reply to a federated post (handled,
    successfully or not), OR if it's a reply to something that was NEVER
    federated at all -- a purely-local Matrix message with no corresponding
    AP object -- in which case it's swallowed outright rather than falling
    through to a later dispatch stage (e.g. ``bridge.profile_posts``) and
    being published as a decontextualized fresh top-level post. Either way,
    callers should not also treat it as a fresh post."""
    if event.get("type") not in OUTBOUND_EVENT_TYPES:
        return False
    content = normalized_message_content(event)

    if message_addresses_bot(content, request.app.state.config) or is_foreign_bot_command(
        content, request.app.state.config
    ):
        # bridge.commands.maybe_handle_command runs earlier in the dispatch
        # chain and normally intercepts anything tagging the bot before
        # we're ever even reached -- this is a second, independent
        # guarantee of our own: a reply that's actually addressed to the
        # bot (e.g. tagging it while replying in a thread) -- or to a
        # DIFFERENT bot/bridge sharing this room, see
        # bridge.commands.is_foreign_bot_command -- must never be mistaken
        # for a real reply and federated out. Bot bookkeeping stays in
        # Matrix, full stop.
        return True
    if is_chat_message(content):
        # Marked as chat: not a reply to federate. Later stages decide
        # what it is (bridge.profile_posts never posts it either).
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
        # Never re-federate our own ghosts'/bot's own messages -- or, via
        # is_foreign_bridge_user, a SIBLING bridge's own ghost mirroring a
        # reply into a room this bridge also tracks. Without this, a
        # foreign ghost's reply (an entity that could never act on it)
        # would reach the "link a profile first" notice further down and
        # spam it into a room shared with that other bridge.
        return False

    repository = request.app.state.repository
    if await repository.get_lemmy_community_room_by_room_id(room_id) is not None:
        # A mirrored Lemmy community room's own FederatedEvent records
        # (one per mirrored post/comment) are otherwise indistinguishable
        # from an ordinary Remote User Room's to get_federated_event_by_matrix_event
        # below -- without this, a reply here would get resolved and
        # delivered with the WRONG addressing (as if replying to that
        # comment's author directly, not the community, with none of
        # Lemmy's own audience/cc conventions). Always deferred entirely to
        # bridge.lemmy_bridge.maybe_distribute_community_message instead,
        # which runs later in bridge.appservice_routes' own dispatch chain.
        return False
    if await repository.get_lemmy_community_by_room_id(room_id) is not None:
        # Same reasoning as the mirrored-community guard just above, for a
        # community we HOST ourselves instead -- deferred entirely to
        # bridge.lemmy_bridge.maybe_distribute_owned_community_message,
        # which additionally has to build a real Create+Announce pair
        # (never just a plain Create) this generic reply path has no way
        # to know about.
        return False
    if await repository.get_channel_room_by_room_id(room_id) is not None:
        # A Shoot guild Channel room: a reply there belongs in the channel,
        # so bridge.channel_bridge.maybe_distribute_channel_message sends
        # it. Sent from here it went to the parent's author alone, and
        # Shoot opened a new DM with them for it.
        return False

    target_event_id = _extract_reply_target_event_id(content)
    if not target_event_id:
        # A ghost DM room (bridge.note_mirroring.mirror_direct_message) has
        # no reply target to derive `inReplyTo` from -- but unlike a Profile
        # Room it also isn't its own local identity with a public outbox to
        # post a fresh Create from either. Every message in it is inherently
        # part of one specific fediverse DM conversation, so this still
        # sends it -- just as a fresh, unthreaded message to that same
        # conversation partner rather than dropping it -- and tells the
        # sender it went out that way instead of as a reply, so they know to
        # reply directly to a specific message next time if they want it
        # threaded there instead.
        if not await repository.is_ghost_dm_room(room_id):
            return False

        recipient_actor_id = await repository.get_ghost_dm_room_actor_id(room_id)
        if recipient_actor_id is None:
            return False  # shouldn't happen, but nothing to address this to

        resolution = await ensure_shadow_actor(request, sender=sender, room_id=room_id)
        actor_record = resolution.record
        if actor_record is None:
            try:
                await request.app.state.synapse.send_message_event(
                    room_id,
                    {
                        "msgtype": "m.notice",
                        "body": f"This message wasn't sent to the fediverse: link a profile first by "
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

        if not await is_third_party_still_allowed(request, actor_record, room_id=room_id):
            return True

        sent = await _send_outbound_dm(
            request,
            event=event,
            content=content,
            room_id=room_id,
            actor_record=actor_record,
            recipient_actor_id=recipient_actor_id,
            in_reply_to=None,
            thread_root_event_id=None,
        )
        if not sent:
            return True  # an encrypted attachment blocked it, see _send_outbound_dm's own docstring

        # This notice exists to steer a Mastodon/Pleroma-style DM partner
        # toward proper inReplyTo threading, which THEIR own UI benefits
        # from -- but Shoot's chat UI has no equivalent concept at all
        # (every message is just an ordinary sequential chat message, never
        # "should have been a reply"), so for a Shoot recipient specifically
        # this fired on every single message with nothing to actually warn
        # about (confirmed live 2026-07-14 -- a normal back-and-forth chat
        # produced this notice constantly). Same NodeInfo detection as
        # _send_outbound_dm's own content-format check.
        recipient_domain = urlsplit(recipient_actor_id).hostname or ""
        software = await remote_software_name(request, recipient_domain) if recipient_domain else None
        if software != "shoot":
            try:
                offending_event_id = event.get("event_id")
                notice_content: dict = {
                    "msgtype": "m.notice",
                    "body": "Your message was sent to the fediverse as a new direct message, not a "
                    "reply -- reply directly to a specific message next time to keep it in that thread.",
                }
                # Same reasoning as the link-profile notice above: a real reply
                # to the message it's talking about, so it's obvious which one.
                if offending_event_id:
                    notice_content["m.relates_to"] = {"m.in_reply_to": {"event_id": offending_event_id}}
                await request.app.state.synapse.send_message_event(room_id, notice_content, as_user_id=bot_mxid)
            except Exception:
                logger.warning("Failed to send new-DM notice to %s", room_id, exc_info=True)
        return True

    parent = await repository.get_federated_event_by_matrix_event(target_event_id)
    if parent is None:
        # The immediate parent (e.g. an earlier reply in the same thread)
        # might itself be untracked -- it may predate some change to what we
        # track, or federating it may have failed or been refused for its
        # own reasons. A Matrix thread reply also carries the thread's ROOT
        # event id (`m.relates_to.event_id`, distinct from the specific
        # ancestor in `m.in_reply_to`) -- falling back to it, if IT is
        # tracked, means a thread doesn't permanently stop federating just
        # because one link in the middle has no record. It's also the more
        # correct target regardless: the untracked immediate parent was
        # never published as an AP object of its own, so there'd be nothing
        # valid to thread `inReplyTo` against even if we could find it.
        relates_to = content.get("m.relates_to") or {}
        if relates_to.get("rel_type") == "m.thread":
            root_event_id = relates_to.get("event_id")
            if root_event_id and root_event_id != target_event_id:
                parent = await repository.get_federated_event_by_matrix_event(root_event_id)
        if parent is None:
            # Still untracked -- but the immediate target might be a
            # SIBLING bridge's own ghost mirroring in native Bluesky/Nostr
            # content, which this bridge never tracks a FederatedEvent for
            # by definition. Without this check, the reply would fall
            # through all the way to maybe_distribute_profile_post and get
            # published as a decontextualized fresh top-level post instead
            # -- see bridge.reaction_bridge.send_cross_bridge_quote, the
            # same cross-bridge path a 🔁-react/";repost" of foreign
            # content uses, reused here with the reply's own text as the
            # caption instead of a repost's optional one.
            target_sender: str | None = None
            try:
                target_event = await request.app.state.synapse.get_event(
                    room_id, target_event_id, as_user_id=bot_mxid
                )
                target_sender = target_event.get("sender")
            except SynapseError:
                pass
            if target_sender and is_foreign_bridge_user(target_sender, config):
                reply_resolution = await ensure_posting_actor(request, sender=sender, room_id=room_id)
                if reply_resolution is None:
                    return True  # an allowed poster of a parked identity (";posters")
                reply_actor_record = reply_resolution.record
                if reply_actor_record is None:
                    try:
                        await request.app.state.synapse.send_message_event(
                            room_id,
                            {
                                "msgtype": "m.notice",
                                "body": f"This reply wasn't sent to the fediverse: link a profile first by "
                                f'tagging me with "{bot_mxid} link profile".',
                            },
                            as_user_id=bot_mxid,
                        )
                    except Exception:
                        logger.warning("Failed to send link-profile notice to %s", room_id, exc_info=True)
                elif await is_third_party_still_allowed(request, reply_actor_record, room_id=room_id):
                    if reply_resolution.created:
                        try:
                            await request.app.state.synapse.send_message_event(
                                room_id,
                                {"msgtype": "m.notice", "body": await shadow_created_notice(request, reply_actor_record)},
                                as_user_id=bot_mxid,
                            )
                        except Exception:
                            logger.warning("Failed to send shadow-identity-created notice to %s", room_id, exc_info=True)
                    from bridge.reaction_bridge import send_cross_bridge_quote

                    own_media = build_ap_attachment(config.bridge.public_base_url, content) is not None
                    caption = strip_reply_fallback(media_caption(content) if own_media else content.get("body") or "")
                    # An MSC4501 client also posts a cross-posted copy of
                    # this reply into the replier's Profile Room (see
                    # bridge.profile_posts): whichever of the two arrives
                    # first publishes, the other nothing.
                    if claim_reply_copy(sender, target_event_id, caption, "thread") and (
                        not own_media or await prepare_video(
                            request, content=content, room_id=room_id, post_event_id=event.get("event_id") or "",
                        )
                    ):
                        await send_cross_bridge_quote(
                            request, actor_record=reply_actor_record, target_room_id=room_id,
                            target_event_id=target_event_id, caption=caption, reactor_matrix_user_id=sender,
                            matrix_event_id=event.get("event_id"), is_reply=True,
                            own_media_content=content if own_media else None,
                        )
                return True
            # Still untracked and not a cross-bridge quote either -- an
            # ordinary reply to a purely-local Matrix message (e.g. someone
            # chatting in a Profile/Channel/Group room without an AP
            # identity of their own). Swallow it outright: returning False
            # here would let it cascade all the way down to
            # bridge.profile_posts' catch-all and get published as a fresh,
            # decontextualized top-level post, which is never what a reply
            # to non-post content should become.
            return True

    # An allowed poster (";posters") replies from a Profile Room as its identity.
    resolution = await ensure_posting_actor(request, sender=sender, room_id=room_id)
    if resolution is None:
        return True  # an allowed poster of a parked identity
    actor_record = resolution.record
    if actor_record is None:
        try:
            await request.app.state.synapse.send_message_event(
                room_id,
                {
                    "msgtype": "m.notice",
                    "body": f"This reply wasn't sent to the fediverse: link a profile first by "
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

    if not await is_third_party_still_allowed(request, actor_record, room_id=room_id):
        return True

    recipient = await _resolve_remote_recipient(request, parent, sender_username=actor_record.username)
    is_dm_room = await repository.is_ghost_dm_room(room_id)
    if recipient is None and is_dm_room:
        # Unlike a public thread, a DM room has exactly one fixed fediverse
        # party (see bridge.repository's ghost_dm_rooms), known regardless
        # of who authored the ancestor chain -- there's no "self-thread,
        # nothing to reach" case here the way there is publicly.
        # _resolve_remote_recipient returning None just means every tracked
        # ancestor up to the root happened to be the sender's OWN earlier
        # messages, which is the completely ordinary case of continuing
        # your own side of an active DM (e.g. a follow-up thought before
        # the other party has replied within this specific thread yet) --
        # confirmed live (2026-07-03) that this was silently dropping such
        # replies instead of delivering them to the room's own known
        # partner. Falls through to the same `_send_outbound_dm` call the
        # "not a reply at all" DM case already uses, just with this reply's
        # actual `in_reply_to`/`thread_root_event_id` instead of None/None.
        recipient_actor_id = await repository.get_ghost_dm_room_actor_id(room_id)
        if recipient_actor_id is None:
            return True  # shouldn't happen, but nothing to address this to
        reply_cc_target = recipient_actor_id
    elif recipient is None:
        # A public self-thread: no remote or different-local-user party to
        # reach via the parent or its thread root, but our own followers --
        # already watching this thread publicly -- should still see it
        # continue rather than the thread just silently stopping for them.
        # Addressing `deliver_to_actor_or_followers` at our OWN actor id
        # resolves to exactly our own real followers (see its docstring),
        # the same as an ordinary top-level post, rather than self-POSTing
        # to our own inbox -- so, like a reply to a genuinely different
        # local user, this can never loop back into our own inbound handler
        # the way the local-actor self-follow redaction storm did.
        recipient_actor_id = actor_url(config.bridge.public_base_url, actor_record.username)
        reply_cc_target = followers_url(config.bridge.public_base_url, actor_record.username)
    else:
        recipient_actor_id = _effective_author_actor_id(recipient)
        reply_cc_target = recipient_actor_id

    # A reply sent in a ghost DM room (see bridge.note_mirroring's
    # mirror_direct_message) is itself a continuation of that same private
    # conversation -- it must go out addressed only to the specific
    # recipient, never to AS_PUBLIC, or the reply (and by extension the
    # DM's existence) would be visible to anyone able to see the sender's
    # public posts, defeating the whole point of it being a direct message.
    if is_dm_room:
        await _send_outbound_dm(
            request,
            event=event,
            content=content,
            room_id=room_id,
            actor_record=actor_record,
            recipient_actor_id=recipient_actor_id,
            in_reply_to=_effective_ap_object_id(parent),
            thread_root_event_id=parent.thread_root_event_id or parent.event_id,
        )
        return True

    if not await resolve_attachment_or_request_confirmation(
        request, content=content, room_id=room_id, sender=sender, trigger_event_id=event.get("event_id") or "",
    ):
        return True  # an encrypted attachment, confirmation requested, nothing federates yet

    base = config.bridge.public_base_url
    attachment = build_ap_attachment(domains.base_of(actor_record.username, base), content)
    # A media message's `body` is its real caption only under the caption
    # convention (separate differing `filename`); otherwise it's just the
    # filename, not reply text -- see bridge.media.media_caption.
    raw_body = strip_reply_fallback(content.get("body") or "")
    body = strip_reply_fallback(media_caption(content)) if attachment is not None else raw_body
    if not body and attachment is None:
        return True

    if attachment is not None:
        await repository.mark_media_published(content["url"])

    # A Matrix mention of a ghost user should read as a real fediverse
    # mention on the other end -- see bridge.mentions. A remote handle typed
    # out by hand (never touching m.mentions at all) needs its own,
    # separate resolution pass.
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

    # Replying to a post keeps the whole conversation on the thread (see
    # collect_reply_participants) -- a Mention for the parent's author,
    # then the parent's other participants, minus the sender themselves
    # and anyone their own text already tags. Runs regardless of `body`:
    # a media-only reply is just as much part of the conversation.
    participant_tags, participant_cc = await collect_reply_participants(
        request,
        _effective_ap_object_id(parent),
        exclude_actor_ids={
            actor_url(base, actor_record.username),
            *(tag["href"] for tag in mention_tags if tag.get("href")),
        },
        already_tagged={tag["name"].lstrip("@").lower() for tag in mention_tags if tag.get("name")},
    )
    mention_tags += participant_tags
    mention_cc += participant_cc

    # Real fediverse clients write a mention's <a> into their post's HTML
    # themselves; a hand-typed plain mention needs its own anchor added
    # here too -- see bridge.activitypub.sanitize.matrix_body_to_note_html.
    mention_links = {tag["name"]: tag["href"] for tag in mention_tags if tag.get("name") and tag.get("href")}
    emoji_tags = await extract_outbound_emoji_tags(repository, base, content.get("formatted_body"))
    formatted_body = strip_reply_fallback_html(content.get("formatted_body") or "")

    note_id = f"{actor_url(base, actor_record.username)}/notes/{uuid.uuid4().hex}"
    published = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    note = Note(
        id=note_id,
        attributed_to=actor_url(base, actor_record.username),
        content=matrix_body_to_note_html(body, formatted_body, mention_links) if body else "",
        published=published,
        to=[AS_PUBLIC],
        # Deduped: someone can arrive here twice over -- e.g. as the reply
        # target AND a typed mention, or via the parent's participant list.
        cc=list(dict.fromkeys([reply_cc_target, *mention_cc])),
        in_reply_to=_effective_ap_object_id(parent),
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

    # deliver_to_actor_or_followers handles the recipient turning out to be
    # ANOTHER LOCAL bridge user itself (see its own docstring): delivers to
    # their real followers instead of a self-HTTP round trip to their own
    # inbox, which would just loop back into our own inbound handler and be
    # dropped there. Best-effort throughout -- never raises.
    #
    # Someone else mentioned in the reply's text isn't necessarily the
    # person being replied to, and has no other route to receive this
    # activity (no follow relationship to fall back on) -- deliver to them
    # directly too, or the mention would never actually reach them. Fanned
    # out (asyncio.gather) rather than one recipient at a time -- see
    # bridge.profile_posts.maybe_distribute_profile_post's own fan-out
    # comment for why a sequential loop here would scale with recipient
    # count instead of with the slowest single delivery.
    recipients = list(dict.fromkeys([recipient_actor_id, *mention_cc]))
    await asyncio.gather(*(
        deliver_to_actor_or_followers(
            request,
            target_actor_id=target_actor_id,
            activity=create_activity.to_dict(),
            key_id=main_key_id(base, actor_record.username),
            private_key_pem=actor_record.private_key_pem,
        )
        for target_actor_id in recipients
    ))

    matrix_event_id = event.get("event_id")
    if matrix_event_id:
        # Same reasoning as bridge.inbox_dispatch's own reply mirroring:
        # inherit the parent's thread root if it has one (it's itself a
        # reply), otherwise the parent -- which we're a direct reply to --
        # *is* the root, so later replies to us resolve to the same thread.
        await repository.record_federated_event(
            FederatedEvent(
                event_id=matrix_event_id,
                room_id=room_id,
                ap_object_id=note_id,
                author_actor_id=actor_url(base, actor_record.username),
                thread_root_event_id=parent.thread_root_event_id or parent.event_id,
            )
        )
    refresh_counts(request, _effective_ap_object_id(parent))
    return True
