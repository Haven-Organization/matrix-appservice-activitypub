"""Federates Matrix message edits (``m.replace`` relations) of
already-distributed posts/replies out as ActivityPub ``Update`` activities.

Runs ahead of ``bridge.reply_bridge``/``bridge.profile_posts`` in the
dispatch chain and CONSUMES every ``m.replace`` event, whether or not it
federates anything: an edit event's own top-level ``body`` is the ``"* ..."``
fallback rendering, and before this module existed one falling through to
the fresh-post path went out as a brand-new, malformed post -- confirmed
live (2026-07-04) with an edit of a reply that was already part of an AP
thread.

Edits federate as ``Update`` -- the SAME object id with replaced content and
an ``updated`` timestamp -- rather than a ``Delete`` + new ``Create``. This
is deliberate, and not just because it's what every mainstream
implementation (Mastodon, Pleroma, Misskey) does for its own edits: the
object id is what every remote reply's ``inReplyTo``, every Like, and every
Announce out there points at. Delete+recreate would orphan all of those and
knock the post out of its thread, the exact opposite of what an edit should
do. The updated Note also re-carries its ``inReplyTo`` and mention/
participant tags (rebuilt the same way the original delivery built them), so
implementations that replace the object wholesale don't lose threading or
the "reply to @a @b" participant line.

A ghost DM/Chat room's messages are deliberately NOT covered yet: their
original Notes went out privately addressed, and a correct private Update
needs that same addressing rather than this module's public one -- until
that's built, an edit of a DM simply stays Matrix-only (the old behavior).
"""

from __future__ import annotations

import asyncio
import html
import logging
import uuid
from datetime import datetime, timezone

from fastapi import Request

from bridge import domains
from bridge.activitypub.models import AS_PUBLIC, Activity, Note
from bridge.activitypub.sanitize import matrix_body_to_note_html, strip_reply_fallback, strip_reply_fallback_html
from bridge.activitypub.urls import actor_url, followers_url, main_key_id
from bridge.allowed_posters import poster_identity
from bridge.custom_emoji import extract_outbound_emoji_tags
from bridge.converted_video import use_known_copy
from bridge.media import build_ap_attachment, media_caption, resolve_attachment_or_request_confirmation
from bridge.mentions import (
    collect_reply_participants,
    resolve_pill_mentions,
    resolve_plaintext_mentions,
    resolve_plaintext_mxid_mentions,
)
from bridge.commands import is_foreign_bridge_user
from bridge.msc4501_records import (
    RECORD_NONE,
    RECORD_PLAIN,
    RECORD_QUOTE,
    RECORD_REPLY,
    Msc4501Record,
    classify_msc4501_record,
    msc4501_render_content,
)
from bridge.note_mirroring import (
    PER_MESSAGE_PROFILE_FIELD,
    SOCIAL_RELATES_TO_FIELD,
    build_repost_note_content,
    build_sibling_note,
    deliver_to_actor_or_followers,
    sibling_author_name,
)
from bridge.reply_bridge import derive_in_reply_to
from bridge.synapse_client import SynapseError
from bridge.domain_bots import is_own_bot

logger = logging.getLogger(__name__)


def _ts_to_iso(origin_server_ts: int | None) -> str:
    return datetime.fromtimestamp((origin_server_ts or 0) / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sent_by(original: dict | None, sender: str, config, carried_by_bot: bool) -> bool:
    """Whether ``original`` is ``sender``'s: sent by them, or, for an edit
    the widget asked for (``carried_by_bot``), a reply the bot sent for
    them with their MSC4144 profile (``bridge.widget_actions``)."""
    if original is None:
        return False
    if original.get("sender") == sender:
        return True
    if not carried_by_bot or not is_own_bot(original.get("sender"), config):
        return False
    profile = (original.get("content") or {}).get(PER_MESSAGE_PROFILE_FIELD)
    return isinstance(profile, dict) and profile.get("id") == sender


async def maybe_federate_edit(request: Request, event: dict, *, carried_by_bot: bool = False) -> bool:
    """Returns True if this event was an ``m.replace`` edit (ALWAYS handled,
    even when nothing federates -- see module docstring for why an edit
    event must never fall through to the fresh-post/reply paths).

    ``carried_by_bot``: the widget's edit of a reply the bot sent for
    ``event``'s sender (never set for an event from the homeserver)."""
    if event.get("type") != "m.room.message":
        return False
    content = event.get("content") or {}
    relates_to = content.get("m.relates_to") or {}
    if relates_to.get("rel_type") != "m.replace":
        return False

    # Everything from here on returns True: this IS an edit event, and the
    # only question is whether there's a federated Update to send for it.
    target_event_id = relates_to.get("event_id")
    new_content = content.get("m.new_content")
    if not target_event_id or not isinstance(new_content, dict):
        return True

    config = request.app.state.config
    sender = event.get("sender", "")
    bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    if is_own_bot(sender, config) or sender.startswith(f"@{config.appservice.user_prefix}"):
        return True  # the bot's/a ghost's own edits (e.g. card fixups) never federate

    repository = request.app.state.repository
    federated = await repository.get_federated_event_by_matrix_event(target_event_id)
    if federated is None:
        return True  # editing a message that was never federated -- stays Matrix-only

    # An allowed poster (";posters") edits as the Profile Room's identity,
    # and only a post they sent themselves.
    poster = await poster_identity(request, sender=sender, room_id=federated.room_id)
    if poster is not None:
        if poster.parked:
            return True
        try:
            edited_event = await request.app.state.synapse.get_event(
                federated.room_id, federated.event_id, as_user_id=bot_mxid
            )
        except SynapseError:
            return True
        if edited_event.get("sender") != sender:
            return True
        actor_record = poster.record
    else:
        actor_record = await repository.get_local_actor_by_matrix_id(sender)
    if actor_record is None:
        return True  # no linked profile -- nothing to sign an Update with
    base = config.bridge.public_base_url
    own_actor_id = actor_url(base, actor_record.username)
    if federated.author_actor_id != own_actor_id:
        return True  # only the post's own author can edit it (Matrix PLs permitting others is irrelevant AP-side)
    if await repository.is_ghost_dm_room(federated.room_id) or await repository.is_ghost_chat_room(federated.room_id):
        return True  # see module docstring -- private edits not federated yet

    # An MSC4501 client's quote or cross-posted reply (see
    # bridge.msc4501_records): its m.new_content has the same shape as the
    # original, so the edit is rebuilt the way the original went out --
    # never from body, which carries a header and a permalink.
    try:
        record_event = await request.app.state.synapse.get_event(
            federated.room_id, federated.event_id, as_user_id=bot_mxid
        )
    except SynapseError:
        record_event = None
    record_relation = ((record_event or {}).get("content") or {}).get(SOCIAL_RELATES_TO_FIELD)
    if not isinstance(record_relation, dict):
        record_relation = None
    record = classify_msc4501_record(new_content, record_relation)
    if record.kind != RECORD_NONE and not _sent_by(record_event, sender, config, carried_by_bot):
        return True  # only the record's own sender edits it (Matrix ignores anyone else's edit)
    if record.kind == RECORD_PLAIN:
        return True  # a boost has no words of its own to edit
    if record.kind in (RECORD_QUOTE, RECORD_REPLY) and is_foreign_bridge_user(
        record.relation.get("sender") or "", config
    ):
        await _federate_sibling_record_edit(
            request, federated=federated, record=record, new_content=new_content, actor_record=actor_record,
            published=_ts_to_iso(record_event.get("origin_server_ts")),
        )
        return True
    if federated.reposted_object_id:
        if record.kind == RECORD_QUOTE:
            await _federate_quote_edit(
                request, federated=federated, record=record, new_content=new_content, actor_record=actor_record,
                published=_ts_to_iso(record_event.get("origin_server_ts")),
            )
        return True  # a ;repost echo's AP content isn't derived from its Matrix body, so it's not editable this way
    if record.kind in (RECORD_QUOTE, RECORD_REPLY):
        # A quote of a post this bridge doesn't track went out as an
        # ordinary post of the quoter's own words (see bridge.profile_posts).
        new_content = msc4501_render_content(new_content, record_relation)

    from bridge.lemmy_bridge import maybe_federate_owned_community_edit

    if await maybe_federate_owned_community_edit(
        request, federated=federated, actor_record=actor_record, new_content=new_content,
        matrix_event_id=event.get("event_id") or federated.event_id,
    ):
        return True  # one of OUR OWN hosted Lemmy communities -- handled via its own Announce choreography

    from bridge.group_bridge import maybe_federate_owned_group_edit

    if await maybe_federate_owned_group_edit(
        request, federated=federated, actor_record=actor_record, new_content=new_content,
        matrix_event_id=event.get("event_id") or federated.event_id,
    ):
        return True  # the same for one of our own hosted Groups

    if not await resolve_attachment_or_request_confirmation(
        request, content=new_content, room_id=federated.room_id, sender=sender,
        trigger_event_id=event.get("event_id") or federated.event_id, edit=True,
    ):
        return True  # an encrypted attachment, confirmation requested, nothing federates yet

    attachment = build_ap_attachment(domains.base_of(actor_record.username, base), new_content)
    raw_body = strip_reply_fallback(new_content.get("body") or "")
    # Same convention as the original send paths: a media message's body
    # is a real caption only when a separate differing `filename` exists --
    # see bridge.media.media_caption.
    body = strip_reply_fallback(media_caption(new_content)) if attachment is not None else raw_body
    if not body and attachment is None:
        return True
    if attachment is not None:
        await repository.mark_media_published(new_content["url"])

    mention_tags: list[dict] = []
    mention_cc: list[str] = []
    if body:
        body, mention_tags, mention_cc = await resolve_pill_mentions(request, body, new_content)
        already_tagged = {tag["name"].lstrip("@").lower() for tag in mention_tags if tag.get("name")}
        plaintext_tags, plaintext_cc = await resolve_plaintext_mentions(request, body, already_tagged=already_tagged)
        mention_tags += plaintext_tags
        mention_cc += plaintext_cc
        already_tagged = {tag["name"].lstrip("@").lower() for tag in mention_tags if tag.get("name")}
        body, mxid_tags, mxid_cc = await resolve_plaintext_mxid_mentions(request, body, already_tagged=already_tagged)
        mention_tags += mxid_tags
        mention_cc += mxid_cc

    formatted_body = strip_reply_fallback_html(new_content.get("formatted_body") or "")

    # A guest post's owner-mention tack (see bridge.profile_posts) is part
    # of the delivered content, so the edited content owes it too -- same
    # rule as the serving routes' _guest_post_owner_mention.
    room_owner = await repository.get_local_actor_by_room_id(federated.room_id)
    if room_owner is not None and actor_url(base, room_owner.username) != own_actor_id:
        owner_handle = domains.handle(room_owner.username)
        owner_actor_id = actor_url(base, room_owner.username)
        if owner_actor_id not in {tag.get("href") for tag in mention_tags} and owner_handle not in body:
            body = f"{owner_handle} {body}".strip()
            if formatted_body:
                formatted_body = f"{html.escape(owner_handle)} {formatted_body}"
            mention_tags.insert(0, {"type": "Mention", "href": owner_actor_id, "name": owner_handle})
            mention_cc.insert(0, owner_actor_id)

    # The edited object must keep its place in its thread: inReplyTo comes
    # from the ORIGINAL event's own relations (m.new_content never carries
    # them), resolved exactly like the original delivery resolved it.
    published = None
    in_reply_to = None
    try:
        original_event = await request.app.state.synapse.get_event(
            federated.room_id, federated.event_id, as_user_id=bot_mxid
        )
    except SynapseError:
        original_event = None
    if original_event is not None and not _sent_by(original_event, sender, config, carried_by_bot):
        # Matrix ignores an edit of someone else's message, so this never
        # federates either: e.g. the owner "editing" an allowed poster's post.
        return True
    if original_event is not None:
        published = _ts_to_iso(original_event.get("origin_server_ts"))
        in_reply_to = await derive_in_reply_to(repository, original_event.get("content") or {})
    if in_reply_to:
        participant_tags, participant_cc = await collect_reply_participants(
            request,
            in_reply_to,
            exclude_actor_ids={own_actor_id, *(tag["href"] for tag in mention_tags if tag.get("href"))},
            already_tagged={tag["name"].lstrip("@").lower() for tag in mention_tags if tag.get("name")},
        )
        mention_tags += participant_tags
        mention_cc += participant_cc

    mention_links = {tag["name"]: tag["href"] for tag in mention_tags if tag.get("name") and tag.get("href")}
    emoji_tags = await extract_outbound_emoji_tags(repository, base, new_content.get("formatted_body"))
    updated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    note = Note(
        id=federated.ap_object_id,  # SAME id -- this is an edit, not a new post
        attributed_to=own_actor_id,
        content=matrix_body_to_note_html(body, formatted_body, mention_links) if body else "",
        published=published or updated,
        updated=updated,
        to=[AS_PUBLIC],
        cc=list(dict.fromkeys([followers_url(base, actor_record.username), *mention_cc])),
        in_reply_to=in_reply_to,
        attachment=[attachment] if attachment else [],
        tag=mention_tags + emoji_tags,
    )
    update_activity = Activity(
        id=f"{federated.ap_object_id}#updates/{uuid.uuid4().hex}",
        type="Update",
        actor=own_actor_id,
        object=note,
        published=updated,
        to=note.to,
        cc=note.cc,
    )

    # Same audience the original went to: own followers (via own actor id --
    # deliver_to_actor_or_followers resolves a local actor to exactly that)
    # plus everyone mentioned/carried on the thread. Best-effort throughout.
    # Fanned out (asyncio.gather) rather than one recipient at a time -- see
    # bridge.profile_posts.maybe_distribute_profile_post's own fan-out
    # comment for why a sequential loop here would scale with recipient
    # count instead of with the slowest single delivery.
    recipients = list(dict.fromkeys([own_actor_id, *mention_cc]))
    await asyncio.gather(*(
        deliver_to_actor_or_followers(
            request,
            target_actor_id=recipient_actor_id,
            activity=update_activity.to_dict(),
            key_id=main_key_id(base, actor_record.username),
            private_key_pem=actor_record.private_key_pem,
        )
        for recipient_actor_id in recipients
    ))
    return True


async def _deliver_update(request: Request, *, note: Note, actor_record, recipients: list[str]) -> None:
    """Sends ``note`` as an ``Update`` to ``recipients`` (own actor id: its
    followers), fanned out the same way ``maybe_federate_edit`` does."""
    base = request.app.state.config.bridge.public_base_url
    update_activity = Activity(
        id=f"{note.id}#updates/{uuid.uuid4().hex}", type="Update", actor=note.attributed_to, object=note,
        published=note.updated, to=note.to, cc=note.cc,
    )
    await asyncio.gather(*(
        deliver_to_actor_or_followers(
            request, target_actor_id=recipient_actor_id, activity=update_activity.to_dict(),
            key_id=main_key_id(base, actor_record.username), private_key_pem=actor_record.private_key_pem,
        )
        for recipient_actor_id in dict.fromkeys(r for r in recipients if r)
    ))


async def _federate_quote_edit(
    request: Request, *, federated, record: Msc4501Record, new_content: dict, actor_record, published: str,
) -> None:
    """An edit of an MSC4501 client's quote of a tracked AP post (see
    ``bridge.profile_posts._maybe_handle_msc4501_quote_post``): the same
    Note rebuilt from the new caption, ``quote_uri`` and all."""
    repository = request.app.state.repository
    base = request.app.state.config.bridge.public_base_url
    own_actor_id = actor_url(base, actor_record.username)
    caption = record.caption
    caption_content = msc4501_render_content(new_content, record.relation)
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
    if record.own_media:
        await use_known_copy(repository, new_content)  # a video's MP4 copy, if one was made
    attachment = (
        build_ap_attachment(domains.base_of(actor_record.username, base), new_content) if record.own_media else None
    )
    if attachment is not None:
        await repository.mark_media_published(new_content["url"])
    updated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    target_author_actor_id = federated.reposted_author_actor_id
    note = Note(
        id=federated.ap_object_id,
        attributed_to=own_actor_id,
        content=build_repost_note_content(caption, federated.reposted_object_id, mention_links),
        published=published or updated,
        updated=updated,
        to=[AS_PUBLIC],
        cc=list(dict.fromkeys(
            c for c in [followers_url(base, actor_record.username), target_author_actor_id, *mention_cc] if c
        )),
        attachment=[attachment] if attachment else [],
        tag=mention_tags + emoji_tags,
        quote_uri=federated.reposted_object_id,
    )
    await _deliver_update(
        request, note=note, actor_record=actor_record, recipients=[own_actor_id, target_author_actor_id, *mention_cc],
    )


async def _federate_sibling_record_edit(
    request: Request, *, federated, record: Msc4501Record, new_content: dict, actor_record, published: str,
) -> None:
    """An edit of an MSC4501 client's quote of, or cross-posted reply to,
    a sibling bridge's post (see ``bridge.profile_posts``): the same Note
    rebuilt with ``build_sibling_note`` from the new words, exactly as the
    original was built (reply/repost card shape kept)."""
    from bridge.inbox_dispatch import _fetch_post_preview
    from bridge.repository import FederatedEvent

    repository = request.app.state.repository
    config = request.app.state.config
    base = config.bridge.public_base_url
    own_actor_id = actor_url(base, actor_record.username)
    room_id, event_id = record.relation.get("room_id"), record.relation.get("event_id")
    if not room_id or not event_id:
        return
    _text, original, _image, _video = await _fetch_post_preview(
        request, FederatedEvent(event_id=event_id, room_id=room_id, ap_object_id="", author_actor_id="")
    )
    if not original:
        inline = record.relation.get("content")
        original = inline if isinstance(inline, dict) else {}
    own_media = new_content if record.own_media else None
    content_html, attachment, _link = build_sibling_note(
        base, original_content=original, target_room_id=room_id, target_event_id=event_id,
        server_name=config.synapse.server_name, caption=record.caption, is_reply=record.kind == RECORD_REPLY,
        own_media_content=own_media, author_name=await sibling_author_name(request, room_id, event_id),
    )
    if attachment is not None and own_media is not None and build_ap_attachment(base, own_media) is not None:
        await repository.mark_media_published(own_media["url"])
    updated = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    note = Note(
        id=federated.ap_object_id,
        attributed_to=own_actor_id,
        content=content_html,
        published=published or updated,
        updated=updated,
        to=[AS_PUBLIC],
        cc=[followers_url(base, actor_record.username)],
        attachment=[attachment] if attachment else [],
    )
    await _deliver_update(request, note=note, actor_record=actor_record, recipients=[own_actor_id])
