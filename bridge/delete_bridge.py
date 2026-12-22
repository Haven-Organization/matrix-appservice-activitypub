"""Federates a Matrix redaction of a local user's own distributed post (or
reply) out to the fediverse as a signed ``Delete``, so followers' servers
actually remove it instead of being left with a post that silently
disappeared only on the Matrix side.

Triggered for every ``m.room.redaction`` event the AppService receives:
looks the redacted event up in ``ActorRepository``'s federated-event map (the
same one ``bridge.profile_posts``/``bridge.reply_bridge`` populate when
distributing a post). Only fires for posts attributed to one of our own
local actors -- a redaction of a *mirrored* post from a followed account
(tracked the same way, just with a remote ``author_actor_id``) is left
alone, since that's not our content to delete via AP; the remote account's
own ``Delete`` (already handled in ``bridge.inbox_dispatch``) is what
actually removes those. A reaction's redaction is a separate concern (see
``bridge.reaction_bridge``) and never appears in this map at all, so there's
no overlap between the two.

The one exception to "a remote-authored post is never ours to delete" is a
Matrix mod redacting someone ELSE's post/comment inside a mirrored Lemmy
community room (see ``bridge.lemmy_bridge``) -- confirmed against Lemmy's
own federation docs (join-lemmy.org) that a mod removing another user's
content there is signed as a ``Delete`` by the MOD's own actor (not the
original author), with an optional ``summary`` reason, not a ``Remove``.
Synapse enforces the room's own ``redact`` power level before this event
ever reaches the AppService, so the sender's authority is already verified
by the time ``_maybe_federate_community_mod_delete`` runs.
"""

from __future__ import annotations

import asyncio
import logging
import uuid

from fastapi import Request

from bridge.activitypub.delivery import DeliveryError, deliver_activity
from bridge.activitypub.models import Activity
from bridge.activitypub.remote_actor import resolve_actor_inbox
from bridge.activitypub.urls import actor_url, main_key_id, username_from_actor_url
from bridge.allowed_posters import poster_identity
from bridge.note_mirroring import _DELIVERY_SEMAPHORE
from bridge.repository import FederatedEvent
from bridge.shadow_identity import is_matrix_only
from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)


async def maybe_federate_delete(request: Request, event: dict) -> bool:
    """Returns True if this event was a redaction of a post we distributed
    (handled, regardless of whether it was ours to delete via AP)."""
    if event.get("type") != "m.room.redaction":
        return False
    redacted_event_id = event.get("redacts") or (event.get("content") or {}).get("redacts")
    if not redacted_event_id:
        return False

    repository = request.app.state.repository
    federated = await repository.get_federated_event_by_matrix_event(redacted_event_id)
    if federated is None:
        return False  # not a post/reply we ever distributed at all

    config = request.app.state.config
    base = config.bridge.public_base_url
    username = username_from_actor_url(base, federated.author_actor_id)
    # A matrix-only sender (bridge.shadow_identity.MATRIX_ONLY) may only take
    # down a post of their own identity, from an earlier tier: nothing else.
    redaction_sender = event.get("sender", "")
    matrix_only = await is_matrix_only(config, repository, redaction_sender)
    if username is None:
        if matrix_only:
            return True
        await _maybe_federate_community_mod_delete(request, event=event, federated=federated)
        return True  # a mirrored REMOTE account's post -- not ours to delete via AP (unless handled just above)

    actor_record = await repository.get_local_actor(username)
    if actor_record is None:
        return True  # the actor has since been unlinked -- nothing to sign a Delete with
    if matrix_only and actor_record.matrix_user_id != redaction_sender:
        return True

    # An allowed poster (";posters") deletes only a post they sent
    # themselves; the owner (and anyone else Matrix lets redact) any.
    poster = await poster_identity(request, sender=redaction_sender, room_id=federated.room_id)
    if poster is not None and poster.record.username == username:
        try:
            redacted_event = await request.app.state.synapse.get_event(
                federated.room_id, redacted_event_id,
                as_user_id=f"@{config.appservice.bot_localpart}:{config.synapse.server_name}",
            )
        except SynapseError:
            return True
        if redacted_event.get("sender") != redaction_sender:
            return True

    delete_activity = Activity(
        id=f"{federated.author_actor_id}/deletes/{uuid.uuid4().hex}",
        type="Delete",
        actor=federated.author_actor_id,
        object=federated.ap_object_id,
    )
    http_client = request.app.state.http_client

    # A top-level post made BY a member of one of OUR OWN hosted Lemmy
    # communities (bridge.lemmy_bridge.maybe_distribute_owned_community_
    # message) is only ever pushed to THAT community's own followers at
    # post time -- never to the poster's own personal profile followers,
    # who may have no overlap with it at all. Deleting it must reach the
    # same audience the post itself actually reached, or a server that
    # never gets this Delete just keeps showing it forever -- confirmed
    # live 2026-10-20: a real redacted Haven-community post stayed up on
    # poa.st because this only ever notified q's own 54 personal followers,
    # not haven's one real follower who'd actually received it.
    followers = set(await repository.list_followers(username))
    owned_community = await repository.get_lemmy_community_by_room_id(federated.room_id)
    if owned_community is not None:
        followers |= set(await repository.list_followers(owned_community.username))
    # The same for a post in one of OUR OWN hosted Groups: it reached only
    # the Group's followers, through the Group's Announce
    # (bridge.group_bridge.maybe_distribute_group_message).
    owned_group = await repository.get_group_by_room_id(federated.room_id)
    if owned_group is not None:
        followers |= set(await repository.list_followers(owned_group.username))

    async def _deliver_one(follower_actor_id: str) -> None:
        async with _DELIVERY_SEMAPHORE:
            inbox = await resolve_actor_inbox(request, follower_actor_id)
            if inbox is None:
                return
            try:
                await deliver_activity(
                    http_client,
                    inbox_url=inbox,
                    activity=delete_activity.to_dict(),
                    key_id=main_key_id(base, username),
                    private_key_pem=actor_record.private_key_pem,
                )
            except DeliveryError:
                logger.warning("Failed to deliver Delete(post) to follower %s", follower_actor_id, exc_info=True)

    # Fanned out (bounded by the shared _DELIVERY_SEMAPHORE, same as
    # bridge.note_mirroring.deliver_to_actor_or_followers) rather than one
    # follower at a time -- a sequential loop here scales this function's
    # own wall-clock time linearly with follower count, which for a post
    # with many followers can run well past Synapse's AS-transaction retry
    # window and get the SAME transaction redelivered mid-flight (confirmed
    # live 2026-10-24: a 53-follower Delete fanout stalled the whole
    # appservice transaction queue -- every later event, including unrelated
    # commands, silently queued behind it for hours since Synapse won't
    # attempt the next transaction until this one's HTTP response returns).
    # note_mirroring's own sequential-loop version of this exact bug was
    # already fixed the same way back in 2026-08-10; this module just never
    # got the same fix applied to it.
    await asyncio.gather(*(_deliver_one(follower_actor_id) for follower_actor_id in followers))
    return True


async def _maybe_federate_community_mod_delete(request: Request, *, event: dict, federated: FederatedEvent) -> None:
    """``federated`` names a remote-authored post/comment -- if it lives in
    a mirrored OR a hosted Lemmy community room, the redaction's SENDER
    (not ``federated.author_actor_id``) may be a local Matrix mod
    exercising real moderation power. See this module's own docstring."""
    repository = request.app.state.repository
    community_room = await repository.get_lemmy_community_room_by_room_id(federated.room_id)
    owned_community = None if community_room is not None else await repository.get_lemmy_community_by_room_id(
        federated.room_id
    )
    if community_room is None and owned_community is None:
        return

    sender = event.get("sender", "")
    if not sender:
        return
    actor_record = await repository.get_local_actor_by_matrix_id(sender)
    if actor_record is None:
        return  # no local AP identity to sign a Delete with

    config = request.app.state.config
    base = config.bridge.public_base_url
    own_actor_id = actor_url(base, actor_record.username)
    delete_activity = Activity(
        id=f"{own_actor_id}/deletes/{uuid.uuid4().hex}", type="Delete", actor=own_actor_id,
        object=federated.ap_object_id,
    )
    http_client = request.app.state.http_client

    if owned_community is not None:
        # No remote "community inbox" to deliver one copy to -- we ARE the
        # community, so this reaches its own followers the same way every
        # other owned-community broadcast does (see
        # bridge.lemmy_bridge._reannounce_owned_community_content).
        for follower_actor_id in await repository.list_followers(owned_community.username):
            inbox = await resolve_actor_inbox(request, follower_actor_id)
            if inbox is None:
                continue
            try:
                await deliver_activity(
                    http_client, inbox_url=inbox, activity=delete_activity.to_dict(),
                    key_id=main_key_id(base, actor_record.username), private_key_pem=actor_record.private_key_pem,
                )
            except DeliveryError:
                logger.warning(
                    "Failed to deliver mod Delete(%s) to %s", federated.ap_object_id, follower_actor_id,
                    exc_info=True,
                )
        return

    inbox = await resolve_actor_inbox(request, community_room.community_actor_id)
    if inbox is None:
        return
    try:
        await deliver_activity(
            http_client, inbox_url=inbox, activity=delete_activity.to_dict(),
            key_id=main_key_id(base, actor_record.username), private_key_pem=actor_record.private_key_pem,
        )
    except DeliveryError:
        logger.warning(
            "Failed to deliver mod Delete(%s) to community %s", federated.ap_object_id,
            community_room.community_actor_id, exc_info=True,
        )
