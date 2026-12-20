"""Matrix Application Service transaction receiver.

This is the homeserver -> bridge half of the AS API: Synapse PUTs batches of
Matrix room events here whenever something happens in a room the bridge (or
one of its ghosted users) is a member of, authenticating itself with the
shared ``hs_token`` from the registration file.

It authenticates, deduplicates by transaction ID via ``ActorRepository``
(required for idempotency per the AS spec, since Synapse retries on
timeout/error -- persisted, so it's safe across a bridge restart too), then
for each event tries, in order: auto-accepting invites extended to our
ghosts/bot; auto-accepting a knock on a room the bridge manages, by
inviting the knocker (every fediverse-bridged room uses the knock join rule
rather than invite-only, precisely so this is possible); reacting to a
human leaving a Remote User Room (unfollowing, and dropping it from their
personal Fediverse space); reacting to a human joining a room the bridge
manages for them (adding it to that same space -- see
``bridge.membership``/``bridge.spaces``); reacting to a Profile Room's
topic/name/avatar changing (keeping the local actor's AP bio/display
name/avatar in sync with it, and pushing a signed ``Update`` out to
followers so an already-cached copy on their server refreshes too -- see
``bridge.profile_posts.maybe_handle_topic_change``/
``maybe_handle_room_name_change``/``maybe_handle_room_avatar_change``);
federating a reaction (or its removal) on a previously-mirrored post;
federating a vote cast on a mirrored (externally-owned) poll, or that poll
being closed (see ``bridge.poll_bridge``); federating a redaction of one of
our own distributed posts as a signed
``Delete`` (see ``bridge.delete_bridge``); a bare "confirm" reply to one of
our own ``delete profile``/``leave unfollowed``/``allow homeserver``/
encrypted-attachment warnings (see ``bridge.commands.maybe_handle_delete_confirmation``
and friends, and this module's own ``maybe_handle_encrypted_attachment_confirmation``,
deliberately checked before bot-tagged commands below, since they're
recognized by reply target/content rather than being tagged/prefixed at
all); bot-tagged command handling (see ``bridge.commands``); then, via
``_dispatch_outbound_send``: federating it as a chat message (see
``bridge.chat_bridge``) if the room is a ghost chat room; federating it as
a reply to one; distributing a fresh post (or a new poll) in a linked
Profile Room to followers as a new ActivityPub ``Create``; and, if none of
the above claimed it, distributing it as a Shoot guild-Channel message
(see ``bridge.channel_bridge.maybe_distribute_channel_message``) if the
room is one. An outbound send whose attachment turns out to be encrypted
(``bridge.media.resolve_attachment_or_request_confirmation``) sends a
confirmation request instead of federating anything, until answered by
the "confirm" reply above.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response

from bridge.activitypub.sanitize import strip_reply_fallback
from bridge.channel_bridge import maybe_distribute_channel_message
from bridge.chat_bridge import maybe_federate_chat_message
from bridge.commands import (
    _reply_target_event_id,
    maybe_handle_allow_homeserver_confirmation,
    maybe_handle_command,
    maybe_handle_delete_channel_confirmation,
    maybe_handle_delete_community_confirmation,
    maybe_handle_delete_confirmation,
    maybe_handle_delete_group_confirmation,
    maybe_handle_leave_unfollowed_confirmation,
    maybe_handle_link_community_confirmation,
    maybe_handle_link_group_confirmation,
    maybe_handle_link_profile_confirmation,
    maybe_handle_replace_ghost_room_confirmation,
    maybe_handle_replace_room_confirmation,
    maybe_handle_unlink_profile_confirmation,
)
from bridge.delete_bridge import maybe_federate_delete
from bridge.domain_bots import is_domain_bot, is_own_bot, registration_for_hs_token, track_membership
from bridge.edit_bridge import maybe_federate_edit
from bridge.group_bridge import (
    maybe_distribute_group_message,
    maybe_distribute_group_room_message,
    maybe_handle_owned_group_avatar_change,
    maybe_handle_owned_group_banner_change,
    maybe_handle_owned_group_name_change,
    maybe_handle_owned_group_power_level_change,
    maybe_handle_owned_group_topic_change,
)
from bridge.ghosts import maybe_add_formatted_displayname_on_join, maybe_add_formatted_room_name
from bridge.lemmy_bridge import (
    maybe_distribute_community_message,
    maybe_distribute_owned_community_message,
    maybe_handle_community_ban,
    maybe_handle_owned_community_avatar_change,
    maybe_handle_owned_community_ban,
    maybe_handle_owned_community_banner_change,
    maybe_handle_owned_community_name_change,
    maybe_handle_owned_community_power_level_change,
    maybe_handle_owned_community_topic_change,
)
from bridge.media import ENCRYPTED_ATTACHMENT_WARNING_MARKER, decrypt_and_reupload_encrypted_attachment
from bridge.converted_video import after_dispatch as after_converted_video_dispatch
from bridge.converted_video import maybe_handle_announcement as maybe_handle_converted_video
from bridge.shared_encrypted_media import maybe_handle_shared_encrypted_media
from bridge.shadow_identity import is_matrix_only
from bridge import invite_levels, profile_sync
from bridge.membership import maybe_accept_invite, maybe_handle_join, maybe_handle_knock, maybe_handle_leave
from bridge.poll_bridge import maybe_distribute_profile_poll, maybe_federate_poll_close, maybe_federate_poll_vote
from bridge.peertube import (
    maybe_handle_channel_avatar_change,
    maybe_handle_channel_name_change,
    maybe_handle_channel_topic_change,
)
from bridge.pinned_posts import maybe_handle_pinned_events_change
from bridge.profile_posts import (
    maybe_distribute_profile_post,
    maybe_handle_room_avatar_change,
    maybe_handle_room_banner_change,
    maybe_handle_room_name_change,
    maybe_handle_topic_change,
)
from bridge.reaction_bridge import maybe_federate_reaction, maybe_federate_reaction_removal
from bridge.reply_bridge import maybe_federate_reply
from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)

router = APIRouter()

_EMPTY_JSON_RESPONSE_KWARGS = {"status_code": 200, "content": "{}", "media_type": "application/json"}


def _check_hs_token(request: Request, authorization: str | None, access_token: str | None) -> str:
    """Verify the request is from our homeserver (per the AS API auth scheme).

    Synapse may present hs_token either as a Bearer Authorization header
    (current spec) or an ``access_token`` query parameter (older homeservers).
    The primary registration's hs_token is accepted, and so is that of any
    additional domain's own bot (see ``bridge.domain_bots``). Returns which
    registration it was: ``""`` for the primary one, else the domain.
    """
    presented: str | None = None
    if authorization and authorization.lower().startswith("bearer "):
        presented = authorization[len("bearer "):]
    elif access_token:
        presented = access_token

    registration = registration_for_hs_token(request.app.state.config, presented)
    if registration is None:
        raise HTTPException(status_code=403, detail="Invalid or missing hs_token")
    return registration


# Event IDs handed to this process recently. A room both the primary bot
# and a domain bot are in gets each event once per registration, at the
# same time, so the persisted processed-event check (an await away from
# the mark that follows the whole handler chain) can't stop the second
# copy on its own; claiming the ID here, with no await in between, does.
_RECENT_EVENTS_LIMIT = 20000


def _claim_event(request: Request, event_id: str) -> bool:
    """Whether this is the first time this process sees ``event_id``
    (bounded memory: the oldest IDs are dropped first)."""
    state = request.app.state
    recent = getattr(state, "recent_matrix_events", None)
    if recent is None:
        recent = state.recent_matrix_events = OrderedDict()
    if event_id in recent:
        return False
    recent[event_id] = None
    while len(recent) > _RECENT_EVENTS_LIMIT:
        recent.popitem(last=False)
    return True


async def _dispatch_outbound_send(request: Request, event: dict) -> None:
    """The inner half of the outbound chain: edit, chat message,
    reply-or-DM, poll start, channel message, fresh profile post, in that
    order. Extracted out of ``_handle_transaction``'s own per-event loop
    so ``maybe_handle_encrypted_attachment_confirmation`` below can replay
    it against a historical event once its sender confirms, without
    duplicating this exact chain a second time. Each handler independently
    decides whether ``event`` is even relevant to it (room type, sender,
    ...), so replaying the whole chain against an arbitrary historical
    event is always safe: at most one of them will actually do anything.
    Nothing a matrix-only sender sends goes out (see ``_is_matrix_only_sender``),
    nor chat in a hosted Group's or community's room (``bridge.social_posting``)."""
    if await _is_matrix_only_sender(request, event):
        return
    from bridge.social_posting import is_chat_in_hosted_room

    if await is_chat_in_hosted_room(request, event):
        return  # chat in a hosted Group's or community's room (bridge.social_posting)
    handled_as_edit = await maybe_federate_edit(request, event)
    if not handled_as_edit:
        handled_as_chat = await maybe_federate_chat_message(request, event)
        if not handled_as_chat:
            handled_as_reply = await maybe_federate_reply(request, event)
            if not handled_as_reply:
                handled_as_poll_start = await maybe_distribute_profile_poll(request, event)
                if not handled_as_poll_start:
                    handled_as_channel_message = await maybe_distribute_channel_message(request, event)
                    if not handled_as_channel_message:
                        handled_as_community_message = await maybe_distribute_community_message(request, event)
                        if not handled_as_community_message:
                            handled_as_owned_community_message = await maybe_distribute_owned_community_message(
                                request, event
                            )
                            if not handled_as_owned_community_message:
                                handled_as_group_room_message = await maybe_distribute_group_room_message(
                                    request, event
                                )
                                if not handled_as_group_room_message:
                                    handled_as_owned_group_message = await maybe_distribute_group_message(
                                        request, event
                                    )
                                    if not handled_as_owned_group_message:
                                        await maybe_distribute_profile_post(request, event)
    # A video that went out unconverted gets its notice now it's out.
    await after_converted_video_dispatch(request, event)


async def maybe_handle_encrypted_attachment_confirmation(request: Request, event: dict) -> bool:
    """Returns True if this event was a "confirm" reply to one of our own
    encrypted-attachment warnings (see
    ``bridge.media.resolve_attachment_or_request_confirmation``), handled
    whether or not it actually matched one, same stateless marker-based
    pattern as ``bridge.commands.maybe_handle_delete_confirmation`` (the
    original triggering event is recovered from the warning's OWN thread
    relation, since it was sent as a real thread reply to it, rather than
    any separately persisted "pending confirmation" state). Must run
    before ``maybe_handle_command``/``_dispatch_outbound_send`` in the
    dispatch chain, same reasoning as the other ``*_confirmation`` handlers.

    Restricted to the ORIGINAL event's own sender confirming, not whoever
    happens to reply "confirm" in the room: the action this triggers
    (decrypting and re-publishing someone's forwarded file to the
    fediverse) is sensitive enough that it shouldn't be triggerable by a
    bystander.

    Posts a plain "Sent." notice in the same thread once
    ``_dispatch_outbound_send`` returns, so the sender has clear,
    immediate confirmation it actually went out, matching the "Couldn't
    decrypt/upload" notice on the failure branch above it."""
    if event.get("type") != "m.room.message":
        return False
    content = event.get("content") or {}
    if strip_reply_fallback(content.get("body") or "").strip().lower() != "confirm":
        return False
    target_event_id = _reply_target_event_id(content)
    if not target_event_id:
        return False

    room_id = event.get("room_id", "")
    sender = event.get("sender", "")
    if not room_id or not sender:
        return False
    return await resume_encrypted_attachment(
        request, room_id=room_id, sender=sender, warning_event_id=target_event_id,
        confirm_event_id=event.get("event_id") or "",
    )


async def resume_encrypted_attachment(
    request: Request, *, room_id: str, sender: str, warning_event_id: str, confirm_event_id: str, always: bool = False,
) -> bool:
    """The confirmed half of ``maybe_handle_encrypted_attachment_confirmation``,
    shared with a 👍 or 🔓 reaction on the same warning (``always`` is the
    latter: the sender is never asked again) (see
    ``bridge.shared_encrypted_media.maybe_handle_shared_encrypted_media``).
    Returns False if ``warning_event_id`` isn't one of our own encrypted-
    attachment warnings, True otherwise (handled, or claimed and ignored).
    With ``encrypted_media.bridges`` set, the decrypted copy is also
    announced in the room for the sibling bridges to use."""
    target_event_id = warning_event_id
    config = request.app.state.config
    bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    synapse = request.app.state.synapse
    try:
        warning_event = await synapse.get_event(room_id, target_event_id, as_user_id=bot_mxid)
    except SynapseError:
        return False
    if not is_own_bot(warning_event.get("sender"), config):
        return False
    warning_content = warning_event.get("content") or {}
    if ENCRYPTED_ATTACHMENT_WARNING_MARKER not in (warning_content.get("body") or ""):
        return False

    original_event_id = _reply_target_event_id(warning_content)
    if not original_event_id:
        return True  # our own warning, but somehow missing its own thread link, nothing to resume
    try:
        original_event = await synapse.get_event(room_id, original_event_id, as_user_id=bot_mxid)
    except SynapseError:
        return True

    if original_event.get("sender") != sender:
        return True  # someone else's file, claimed (never falls through to ordinary handling), but ignored

    if always:
        from bridge.shared_encrypted_media import never_ask_again

        always = await never_ask_again(request, sender)

    repository = request.app.state.repository
    if await repository.get_federated_event_by_matrix_event(original_event_id) is not None:
        # Already confirmed and dispatched by an earlier processing of this
        # SAME "confirm" reply -- a Synapse-retried AS transaction, same
        # underlying cause as ActorRepository.claim_reaction's own
        # docstring (decrypt_and_reupload_encrypted_attachment/
        # _dispatch_outbound_send below can easily take long enough to
        # trigger one). _dispatch_outbound_send's own downstream dedup
        # (e.g. maybe_distribute_profile_post's identical
        # get_federated_event_by_matrix_event check) already stops the
        # file being posted to the fediverse a second time, but nothing
        # stopped THIS function from re-running its own "Sent." notice on
        # every retry -- confirmed live 2026-08-10, two duplicate "Sent."
        # notices ~17s apart for one confirmed video.
        return True

    await send_decrypted_attachment(
        request, room_id=room_id, original_event=original_event, reply_to=confirm_event_id, always=always,
    )
    return True


async def send_decrypted_attachment(
    request: Request, *, room_id: str, original_event: dict, reply_to: str = "", always: bool = False,
    quiet: bool = False,
) -> None:
    """Make the decrypted copy of ``original_event``'s file, announce it, and
    send the event on. Says so in its thread, unless ``quiet`` (the sender
    wasn't asked: only a failure is said). ``always``: they just chose never
    to be asked again."""
    config = request.app.state.config
    bot_mxid = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    synapse = request.app.state.synapse
    repository = request.app.state.repository
    original_event_id = original_event["event_id"]
    original_content = original_event.get("content") or {}
    new_content = original_content.get("m.new_content")
    effective_content = new_content if isinstance(new_content, dict) else original_content
    resolved_mxc = await decrypt_and_reupload_encrypted_attachment(
        request.app.state.http_client, synapse, repository, effective_content,
    )
    if resolved_mxc is None:
        try:
            await synapse.send_message_event(
                room_id,
                {
                    "msgtype": "m.notice",
                    "body": "Couldn't decrypt/upload that file, nothing was sent to the fediverse.",
                    "m.relates_to": {
                        "rel_type": "m.thread",
                        "event_id": original_event_id,
                        "is_falling_back": True,
                        "m.in_reply_to": {"event_id": reply_to or original_event_id},
                    },
                },
                as_user_id=bot_mxid,
            )
        except SynapseError:
            logger.warning("Failed to send decrypt-failure notice to %s", room_id, exc_info=True)
        return

    effective_content["url"] = resolved_mxc
    from bridge.shared_encrypted_media import announce

    await announce(request, room_id=room_id, post_event_id=original_event_id,
                   content=effective_content, plaintext_mxc=resolved_mxc)
    await _dispatch_outbound_send(request, original_event)
    if quiet:
        return
    body = "✅ Sent."
    if always:
        body += (
            f' Encrypted files are now sent without asking. "{config.bridge.command_prefix}set auto_decrypt_media '
            'off" to be asked again.'
        )
    try:
        await synapse.send_message_event(
            room_id,
            {
                "msgtype": "m.notice",
                "body": body,
                "m.relates_to": {
                    "rel_type": "m.thread",
                    "event_id": original_event_id,
                    "is_falling_back": True,
                    "m.in_reply_to": {"event_id": reply_to or original_event_id},
                },
            },
            as_user_id=bot_mxid,
        )
    except SynapseError:
        logger.warning("Failed to send sent-confirmation notice to %s", room_id, exc_info=True)


async def _is_matrix_only_sender(request: Request, event: dict) -> bool:
    """Whether ``event``'s sender is a user of another homeserver whose
    grant is matrix-only (``bridge.shadow_identity.MATRIX_ONLY``): they get
    into the bridge's rooms like any granted user, but nothing they do is
    bridged out. No lookup at all for a local sender."""
    return await is_matrix_only(request.app.state.config, request.app.state.repository, event.get("sender") or "")


async def _dispatch_single_event(request: Request, event: dict) -> None:
    """Runs the full handler chain for one event, returning as soon as
    something claims it.

    Split out from ``_handle_transaction`` (2026-10-24) so that marking an
    event processed, in that function's own per-event loop, always runs
    after this returns or raises. When this chain lived inline in that
    loop's own ``try`` block, every ``continue`` below doubled as "skip the
    mark-as-processed step too" -- ``continue`` jumps to the top of the
    *loop*, not just out of the ``try``. That meant the per-event
    idempotency table was only ever populated for events that fell through
    this entire chain unclaimed, or that raised -- NOT for the vast
    majority of real events, which get claimed by one of the ``maybe_*``
    handlers below well before reaching the end. Confirmed live: Synapse
    retried the same transaction (one redaction, itself slow to deliver for
    an unrelated reason -- see ``bridge.delete_bridge``'s own fix from the
    same incident) repeatedly for hours; nothing here remembered any
    already-completed attempt, so the real work -- a Delete fanned out to
    every follower -- would have re-run in full on every single retry once
    that other bug stopped making delivery fail outright.
    """
    # Never claims the event: a ghost's join just gets its MSC4589
    # formatted displayname copied onto the new member event.
    await maybe_add_formatted_displayname_on_join(request.app.state.synapse, request.app.state.config, event)
    # Same for a ghost naming a room after itself: MSC4591 formatted name.
    await maybe_add_formatted_room_name(request.app.state.synapse, request.app.state.config, event)
    # Never claim the event either: profile sync after the owner's own
    # member update, and power for a sibling bridge's bot the owner invited.
    try:
        await profile_sync.maybe_sync_on_member_event(request, event)
        await profile_sync.maybe_grant_sibling_power(request, event)
    except Exception:
        logger.warning("Profile sync handling failed for %s", event.get("event_id"), exc_info=True)
    # Never claims the event: a person's membership change in a Profile Room
    # or Remote User Room starts a background check of its invite level.
    await invite_levels.maybe_resync_invite_level(request.app, event)
    handled_as_invite = await maybe_accept_invite(request, event)
    if handled_as_invite:
        return
    # Before reactions are federated: a 👍 or 🔓 confirming an encrypted-attachment
    # question, or a sibling bridge's announced decrypted copy.
    handled_as_shared_encrypted_media = await maybe_handle_shared_encrypted_media(request, event)
    if handled_as_shared_encrypted_media:
        return
    # A sibling bridge's converted video (see bridge.converted_video).
    handled_as_converted_video = await maybe_handle_converted_video(request, event)
    if handled_as_converted_video:
        return
    handled_as_knock = await maybe_handle_knock(request, event)
    if handled_as_knock:
        return
    handled_as_leave = await maybe_handle_leave(request, event)
    if handled_as_leave:
        return
    # A matrix-only sender got this far with invites, knocks and leaves
    # (Matrix-side room access). Of the rest, only their joins, redactions
    # (maybe_federate_delete lets through only a takedown of their own
    # identity's post) and what is addressed to the bot run (commands refuse
    # all but ;help and ;delete profile): no ban, room change, reaction,
    # vote, edit or message of theirs is bridged out, whatever room it is in.
    if await _is_matrix_only_sender(request, event):
        if not await maybe_handle_join(request, event) and not await maybe_federate_delete(request, event):
            await _dispatch_addressed_to_bot(request, event)
        return
    handled_as_community_ban = await maybe_handle_community_ban(request, event)
    if handled_as_community_ban:
        return
    handled_as_owned_community_ban = await maybe_handle_owned_community_ban(request, event)
    if handled_as_owned_community_ban:
        return
    handled_as_join = await maybe_handle_join(request, event)
    if handled_as_join:
        return
    handled_as_topic_change = await maybe_handle_topic_change(request, event)
    if handled_as_topic_change:
        return
    handled_as_name_change = await maybe_handle_room_name_change(request, event)
    if handled_as_name_change:
        return
    handled_as_avatar_change = await maybe_handle_room_avatar_change(request, event)
    if handled_as_avatar_change:
        return
    handled_as_banner_change = await maybe_handle_room_banner_change(request, event)
    if handled_as_banner_change:
        return
    handled_as_pinned_events_change = await maybe_handle_pinned_events_change(request, event)
    if handled_as_pinned_events_change:
        return
    handled_as_channel_topic_change = await maybe_handle_channel_topic_change(request, event)
    if handled_as_channel_topic_change:
        return
    handled_as_channel_name_change = await maybe_handle_channel_name_change(request, event)
    if handled_as_channel_name_change:
        return
    handled_as_channel_avatar_change = await maybe_handle_channel_avatar_change(request, event)
    if handled_as_channel_avatar_change:
        return
    handled_as_owned_community_name_change = await maybe_handle_owned_community_name_change(request, event)
    if handled_as_owned_community_name_change:
        return
    handled_as_owned_community_topic_change = await maybe_handle_owned_community_topic_change(request, event)
    if handled_as_owned_community_topic_change:
        return
    handled_as_owned_community_avatar_change = await maybe_handle_owned_community_avatar_change(request, event)
    if handled_as_owned_community_avatar_change:
        return
    handled_as_owned_community_banner_change = await maybe_handle_owned_community_banner_change(request, event)
    if handled_as_owned_community_banner_change:
        return
    handled_as_owned_community_power_level_change = await maybe_handle_owned_community_power_level_change(
        request, event
    )
    if handled_as_owned_community_power_level_change:
        return
    handled_as_owned_group_name_change = await maybe_handle_owned_group_name_change(request, event)
    if handled_as_owned_group_name_change:
        return
    handled_as_owned_group_topic_change = await maybe_handle_owned_group_topic_change(request, event)
    if handled_as_owned_group_topic_change:
        return
    handled_as_owned_group_avatar_change = await maybe_handle_owned_group_avatar_change(request, event)
    if handled_as_owned_group_avatar_change:
        return
    handled_as_owned_group_banner_change = await maybe_handle_owned_group_banner_change(request, event)
    if handled_as_owned_group_banner_change:
        return
    if await maybe_handle_owned_group_power_level_change(request, event):
        return
    handled_as_reaction = await maybe_federate_reaction(request, event)
    if handled_as_reaction:
        return
    handled_as_reaction_removal = await maybe_federate_reaction_removal(request, event)
    if handled_as_reaction_removal:
        return
    handled_as_poll_vote = await maybe_federate_poll_vote(request, event)
    if handled_as_poll_vote:
        return
    handled_as_poll_close = await maybe_federate_poll_close(request, event)
    if handled_as_poll_close:
        return
    handled_as_delete = await maybe_federate_delete(request, event)
    if handled_as_delete:
        return
    handled_as_delete_confirmation = await maybe_handle_delete_confirmation(request, event)
    if handled_as_delete_confirmation:
        return
    handled_as_delete_channel_confirmation = await maybe_handle_delete_channel_confirmation(request, event)
    if handled_as_delete_channel_confirmation:
        return
    handled_as_delete_community_confirmation = await maybe_handle_delete_community_confirmation(request, event)
    if handled_as_delete_community_confirmation:
        return
    handled_as_delete_group_confirmation = await maybe_handle_delete_group_confirmation(request, event)
    if handled_as_delete_group_confirmation:
        return
    handled_as_link_profile_confirmation = await maybe_handle_link_profile_confirmation(request, event)
    if handled_as_link_profile_confirmation:
        return
    handled_as_link_community_confirmation = await maybe_handle_link_community_confirmation(request, event)
    if handled_as_link_community_confirmation:
        return
    handled_as_link_group_confirmation = await maybe_handle_link_group_confirmation(request, event)
    if handled_as_link_group_confirmation:
        return
    handled_as_unlink_profile_confirmation = await maybe_handle_unlink_profile_confirmation(request, event)
    if handled_as_unlink_profile_confirmation:
        return
    handled_as_replace_room_confirmation = await maybe_handle_replace_room_confirmation(request, event)
    if handled_as_replace_room_confirmation:
        return
    handled_as_replace_ghost_room_confirmation = await maybe_handle_replace_ghost_room_confirmation(request, event)
    if handled_as_replace_ghost_room_confirmation:
        return
    handled_as_leave_unfollowed_confirmation = await maybe_handle_leave_unfollowed_confirmation(request, event)
    if handled_as_leave_unfollowed_confirmation:
        return
    handled_as_allow_homeserver_confirmation = await maybe_handle_allow_homeserver_confirmation(request, event)
    if handled_as_allow_homeserver_confirmation:
        return
    handled_as_encrypted_attachment_confirmation = await maybe_handle_encrypted_attachment_confirmation(
        request, event
    )
    if handled_as_encrypted_attachment_confirmation:
        return
    handled_as_command = await maybe_handle_command(request, event)
    if not handled_as_command:
        # Edits MUST be intercepted before the chat/reply/post paths: an
        # m.replace event's own body is the "* ..." fallback text, and any
        # of those paths would federate it as a fresh malformed post --
        # see bridge.edit_bridge.
        await _dispatch_outbound_send(request, event)


async def _dispatch_decrypted_event(request: Request, event: dict) -> None:
    """A message the bot decrypted (``bridge.e2ee``, when
    ``bridge.encryption`` is on). Only what's addressed to the bot runs:
    "confirm" replies to its own warnings, then commands. Nothing from an
    encrypted room is ever federated, so the outbound chain, reactions,
    votes, redactions and encrypted-attachment confirmations are skipped."""
    await _dispatch_addressed_to_bot(request, event)


async def _dispatch_addressed_to_bot(request: Request, event: dict) -> None:
    """"confirm" replies to the bot's own warnings, then commands. All of
    an encrypted message that runs (``_dispatch_decrypted_event``), and all
    of a matrix-only sender's messages that does."""
    for handler in (
        maybe_handle_delete_confirmation,
        maybe_handle_delete_channel_confirmation,
        maybe_handle_delete_community_confirmation,
        maybe_handle_delete_group_confirmation,
        maybe_handle_link_profile_confirmation,
        maybe_handle_link_community_confirmation,
        maybe_handle_link_group_confirmation,
        maybe_handle_unlink_profile_confirmation,
        maybe_handle_replace_room_confirmation,
        maybe_handle_replace_ghost_room_confirmation,
        maybe_handle_leave_unfollowed_confirmation,
        maybe_handle_allow_homeserver_confirmation,
        maybe_handle_command,
    ):
        if await handler(request, event):
            return


async def dispatch_late_decrypted(app: Any, event: dict) -> None:
    """``bridge.e2ee``'s ``on_late_decrypt``: an encrypted event whose room
    key only arrived in a later transaction. Already marked processed (as
    the encrypted event it arrived as), so it runs once, here."""
    from starlette.requests import Request as StarletteRequest

    request = StarletteRequest({"type": "http", "app": app, "method": "PUT", "path": "/", "headers": []})
    try:
        await _dispatch_decrypted_event(request, event)
    except Exception:
        logger.exception("Error handling late-decrypted event %s in %s", event.get("event_id"), event.get("room_id"))


async def _maybe_decrypt(request: Request, event: dict) -> dict | None:
    """``event`` decrypted when the bot's encryption is on and it's an
    encrypted message from someone else in a room the bot is in."""
    e2ee = getattr(request.app.state, "e2ee", None)
    if e2ee is None or event.get("type") != "m.room.encrypted" or event.get("sender") == e2ee.bot_mxid:
        return None
    return await e2ee.decrypt(event)


async def _handle_transaction(
    request: Request, txn_id: str, authorization: str | None, access_token: str | None
) -> Response:
    registration = _check_hs_token(request, authorization, access_token)
    repository = request.app.state.repository
    config = request.app.state.config

    try:
        body: dict[str, Any] = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Malformed transaction body: {exc}") from exc

    e2ee = getattr(request.app.state, "e2ee", None)
    if e2ee is not None:
        # Room keys and device updates first, so this transaction's own
        # encrypted events can already be decrypted below.
        await e2ee.handle_transaction(body)

    for event in body.get("events", []):
        # Per-event idempotency, not the transaction-level check this used
        # to gate on before even parsing the body -- see
        # ActorRepository.has_processed_transaction's own docstring for why
        # that was a real, silent event-dropping bug (confirmed first in
        # the sibling matrix-appservice-nostr bridge): a Synapse instance
        # backed by sqlite resets its own txn_id counter to 1 after a
        # Synapse restart, so a brand new transaction can collide with an
        # ancient already-processed txn_id -- event_id never gets reused
        # that way. A missing event_id (shouldn't normally happen for a
        # real persistent room event) just skips dedup entirely rather
        # than blocking on it.
        event_id = event.get("event_id")
        # A domain bot's own membership: keep the client's record of its rooms right.
        track_membership(request.app.state.synapse, config, event)
        if event_id and await repository.has_processed_matrix_event(event_id):
            logger.debug("Ignoring already-processed event %s", event_id)
            continue
        if event_id and not _claim_event(request, event_id):
            logger.debug("Ignoring event %s, already being handled", event_id)
            continue
        if is_domain_bot(event.get("sender") or "", config):
            # Our own domain bot's echo: never acted on, same as the primary bot's.
            if event_id:
                await repository.mark_matrix_event_processed(event_id)
            continue
        try:
            decrypted = await _maybe_decrypt(request, event) if e2ee is not None else None
            if decrypted is not None:
                await _dispatch_decrypted_event(request, decrypted)
            else:
                await _dispatch_single_event(request, event)
        except Exception:
            logger.exception(
                "Error handling event %s (%s) in %s",
                event.get("event_id"),
                event.get("type"),
                event.get("room_id"),
            )
        if event_id:
            # Marked regardless of whether _dispatch_single_event raised --
            # same "attempted it, move on" semantics mark_transaction_processed
            # already had for the whole transaction (an exception here is
            # already logged and swallowed, never surfaced as a non-200
            # that would make Synapse retry this transaction anyway).
            await repository.mark_matrix_event_processed(event_id)

    # Transaction IDs are per registration.
    await repository.mark_transaction_processed(f"{registration}/{txn_id}" if registration else txn_id)
    return Response(**_EMPTY_JSON_RESPONSE_KWARGS)


@router.put("/_matrix/app/v1/transactions/{txn_id}")
async def put_transaction_v1(
    request: Request,
    txn_id: str,
    authorization: str | None = Header(default=None),
    access_token: str | None = Query(default=None),
) -> Response:
    return await _handle_transaction(request, txn_id, authorization, access_token)


@router.put("/transactions/{txn_id}")
async def put_transaction_legacy(
    request: Request,
    txn_id: str,
    authorization: str | None = Header(default=None),
    access_token: str | None = Query(default=None),
) -> Response:
    """Unprefixed pre-v1 path, kept for compatibility with older homeserver configs."""
    return await _handle_transaction(request, txn_id, authorization, access_token)
