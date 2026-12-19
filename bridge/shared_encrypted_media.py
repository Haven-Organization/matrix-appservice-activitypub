"""Encrypted attachments shared with the sibling bridges on this server.

``bridge.media``'s encrypted-attachment confirmation asks the sender before
decrypting a forwarded file and uploading a plaintext copy. matrix-appservice-
nostr and matrix-appservice-atproto do the same; on one server, configured
with the same ``encrypted_media.bridges`` list, they share it so the sender
is asked once and the file is decrypted once:

- **Turns.** The bridges ask in list order. This one usually comes first;
  when it doesn't, it waits ``wait_seconds`` per place in the list, then reads
  the post's relations: a question (``PROMPT_FIELD`` on a thread reply) or an
  announced copy from a bridge before it, and it leaves it to that.
- **Confirming.** A "confirm" reply (``bridge.appservice_routes.
  maybe_handle_encrypted_attachment_confirmation``) or a 👍 in any skin tone
  on the question (``maybe_handle_shared_encrypted_media``), from the post's
  own sender. Only the bridge that asked acts on it.
- **Never asking again.** Reacting with 🔓 instead confirms and also turns
  on the sender's ``auto_decrypt_media`` preference (``bridge.
  identity_settings``, on their main identity). Every listed bridge that sees
  the reaction turns on its own. For such a sender, the bridge whose turn it
  is makes the copy straight away, in the background. It first announces,
  without a ``url``, that it is on it, so a later bridge neither asks nor
  makes a second copy meanwhile.
- **The copy.** The bridge that asked decrypts and uploads once, then
  announces it: an ``ANNOUNCE_TYPE`` event related to the post (``rel_type``
  the same), with ``url``, ``encrypted_url`` and ``info``. Clients don't show
  it. A bridge that already had the copy (the same file forwarded again)
  announces it for the new post, unless someone already has.
- **Trust.** A bridge using another's copy re-encrypts it with the post's
  own key and IV (AES-CTR gives back the original ciphertext) and checks it
  against the post's ``hashes.sha256``, so no bridge takes another's word.

The encrypted -> plaintext mapping is the same cache ``bridge.media`` already
keeps (``record_custom_emoji_mxc``), so a copy announced by another bridge
is used here exactly like one this bridge made.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from fastapi import Request

from bridge.domain_bots import is_own_bot
from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)

# On a bridge's question: {"prompt_for": "<the post's event id>"}.
PROMPT_FIELD = "software.haven.encrypted_media"
# A decrypted copy, announced by the bridge that made it.
ANNOUNCE_TYPE = "software.haven.decrypted_media"
# A thumbs up in any skin tone confirms, compared without the emoji
# variation selector (U+FE0F).
CONFIRM_REACTIONS = frozenset({"👍", "👍🏻", "👍🏼", "👍🏽", "👍🏾", "👍🏿"})

# Confirms, and never asks this sender again.
ALWAYS_REACTION = "🔓"
AUTO_SETTING = "auto_decrypt_media"

_RUNNING: set[asyncio.Task] = set()
# Posts being sent without asking (a retried transaction brings them again).
_SENDING: set[str] = set()


def is_confirm_reaction(key: str) -> bool:
    return key.replace("️", "").strip() in CONFIRM_REACTIONS


def is_always_reaction(key: str) -> bool:
    return key.replace("\ufe0f", "").strip() == ALWAYS_REACTION


async def never_ask_again(request: Request, matrix_user_id: str) -> bool:
    """Turn on ``auto_decrypt_media`` for the user's main identity. False if
    they have none here."""
    from bridge.identity_settings import apply_set

    repository = request.app.state.repository
    active = await repository.get_active_local_actor(matrix_user_id)
    if active is None:
        return False
    await apply_set(repository, active.username, "profile", AUTO_SETTING, "on")
    return True


def _bot(config) -> str:
    return f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"


def _bridges(config) -> tuple[str, ...]:
    return config.encrypted_media.bridges


def _rank(config) -> int:
    bridges, bot = _bridges(config), _bot(config)
    return bridges.index(bot) if bot in bridges else 0


def _b64(value: str, *, urlsafe: bool) -> bytes:
    padded = value + "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(padded) if urlsafe else base64.b64decode(padded)


def _encrypt(encrypted_file: dict, plaintext: bytes) -> bytes:
    worker = Cipher(
        algorithms.AES(_b64(encrypted_file["key"]["k"], urlsafe=True)),
        modes.CTR(_b64(encrypted_file["iv"], urlsafe=False)),
    ).encryptor()
    return worker.update(plaintext) + worker.finalize()


def _in_background(coro) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)


async def _related(request: Request, room_id: str, event_id: str, *, ours: bool = False) -> list[dict[str, Any]]:
    """The post's thread replies and announcements from the other listed
    bridges (and this one's own, with ``ours``)."""
    config = request.app.state.config
    senders = set(_bridges(config)) - (set() if ours else {_bot(config)})
    found: list[dict[str, Any]] = []
    for rel_type in (ANNOUNCE_TYPE, "m.thread"):
        try:
            found += await request.app.state.synapse.get_relations(
                room_id, event_id, rel_type=rel_type, as_user_id=_bot(config)
            )
        except SynapseError:
            continue
    return [e for e in found if e.get("sender") in senders]


# -- asking, in turn -------------------------------------------------------------------------


async def ask_in_turn(request: Request, *, room_id: str, sender: str, trigger_event_id: str) -> None:
    """In place of asking straight away: this bridge's turn, if it gets
    one. First in the list (or no list), it asks now."""
    rank = _rank(request.app.state.config)
    if rank == 0:
        await _ask_or_send(request, room_id=room_id, sender=sender, trigger_event_id=trigger_event_id)
        return
    _in_background(_wait_then_ask(request, rank, room_id=room_id, sender=sender, trigger_event_id=trigger_event_id))


async def _ask_or_send(request: Request, *, room_id: str, sender: str, trigger_event_id: str) -> None:
    """Ask, or, for a sender who chose not to be asked, send it (in the
    background)."""
    from bridge.media import _send_encrypted_attachment_confirmation_request
    from bridge.notifications import notification_preference

    if not await notification_preference(request.app.state.repository, sender, AUTO_SETTING):
        await _send_encrypted_attachment_confirmation_request(
            request, room_id=room_id, sender=sender, trigger_event_id=trigger_event_id,
        )
    else:
        send_without_asking(request, room_id=room_id, trigger_event_id=trigger_event_id)


def send_without_asking(request: Request, *, room_id: str, trigger_event_id: str) -> None:
    """Make the copy and send the post on in the background, saying nothing
    unless it fails: for a sender who chose not to be asked, or a room
    where nobody is (see ``resolve_attachment_or_request_confirmation``)."""
    if trigger_event_id not in _SENDING:
        _SENDING.add(trigger_event_id)
        _in_background(_send_without_asking(request, room_id=room_id, trigger_event_id=trigger_event_id))


async def _send_without_asking(request: Request, *, room_id: str, trigger_event_id: str) -> None:
    from bridge.appservice_routes import send_decrypted_attachment

    config = request.app.state.config
    try:
        post = await request.app.state.synapse.get_event(room_id, trigger_event_id, as_user_id=_bot(config))
        content = post.get("content") or {}
        new_content = content.get("m.new_content")
        if set(_bridges(config)) - {_bot(config)}:
            await announce(
                request, room_id=room_id, post_event_id=trigger_event_id,
                content=new_content if isinstance(new_content, dict) else content, plaintext_mxc=None,
            )
        await send_decrypted_attachment(request, room_id=room_id, original_event=post, quiet=True)
    except Exception:
        logger.exception("Sending the encrypted attachment in %s failed", trigger_event_id)
    finally:
        _SENDING.discard(trigger_event_id)


async def _wait_then_ask(request: Request, rank: int, *, room_id: str, sender: str, trigger_event_id: str) -> None:
    from bridge.media import ENCRYPTED_ATTACHMENT_WARNING_MARKER

    try:
        await asyncio.sleep(rank * request.app.state.config.encrypted_media.wait_seconds)
        found = await _related(request, room_id, trigger_event_id)
        announces = [e for e in found if e.get("type") == ANNOUNCE_TYPE]
        if announces:
            # One without a url only says a copy is being made.
            done = next((e for e in announces if (e.get("content") or {}).get("url")), None)
            if done is not None:
                await handle_announcement(request, done)
            return
        for related in found:
            content = related.get("content") or {}
            if (content.get(PROMPT_FIELD) or {}).get("prompt_for") == trigger_event_id or (
                ENCRYPTED_ATTACHMENT_WARNING_MARKER in str(content.get("body") or "")
            ):
                return  # a bridge before this one asked
        await _ask_or_send(request, room_id=room_id, sender=sender, trigger_event_id=trigger_event_id)
    except Exception:
        logger.exception("Waiting to ask about the encrypted attachment in %s failed", trigger_event_id)


# -- announcing a copy -----------------------------------------------------------------------


async def announce(request: Request, *, room_id: str, post_event_id: str, content: dict, plaintext_mxc: str | None) -> None:
    """Tell the other listed bridges about the decrypted copy of the post's
    file, or, without ``plaintext_mxc``, that one is being made. Nothing
    without a list."""
    config = request.app.state.config
    encrypted_file = content.get("file") if isinstance(content.get("file"), dict) else None
    if not _bridges(config) or encrypted_file is None or not isinstance(encrypted_file.get("url"), str):
        return
    info = {
        k: v for k, v in (content.get("info") or {}).items()
        if not k.startswith("thumbnail_") and k != "xyz.amorgan.blurhash"
    }
    try:
        await request.app.state.synapse.send_message_event(
            room_id,
            {
                "m.relates_to": {"rel_type": ANNOUNCE_TYPE, "event_id": post_event_id},
                **({"url": plaintext_mxc} if plaintext_mxc is not None else {}), "encrypted_url": encrypted_file["url"], "info": info,
            },
            event_type=ANNOUNCE_TYPE,
            as_user_id=_bot(config),
        )
    except SynapseError:
        logger.warning("Could not announce the decrypted copy for %s", post_event_id, exc_info=True)


def announce_if_needed(request: Request, *, room_id: str, post_event_id: str, content: dict, plaintext_mxc: str) -> None:
    """A copy this bridge already had, used for a new post: announced unless
    a bridge already did, so the others needn't ask. In the background."""
    if not _bridges(request.app.state.config) or not post_event_id:
        return

    async def run() -> None:
        try:
            if any(e.get("type") == ANNOUNCE_TYPE for e in await _related(request, room_id, post_event_id, ours=True)):
                return
            await announce(request, room_id=room_id, post_event_id=post_event_id, content=content,
                           plaintext_mxc=plaintext_mxc)
        except Exception:
            logger.exception("Announcing the decrypted copy for %s failed", post_event_id)

    _in_background(run())


async def handle_announcement(request: Request, event: dict) -> None:
    """Another listed bridge's decrypted copy: checked against the post's own
    file, cached, and the post sent on as if it had been confirmed here."""
    from bridge.appservice_routes import _dispatch_outbound_send
    from bridge.media import unresolvable_encrypted_attachment_mxc

    config = request.app.state.config
    sender = event.get("sender", "")
    if sender not in _bridges(config) or is_own_bot(sender, config):
        return
    content = event.get("content") or {}
    relation = content.get("m.relates_to") or {}
    room_id, post_event_id, plaintext_mxc = event.get("room_id", ""), relation.get("event_id"), content.get("url")
    if relation.get("rel_type") != ANNOUNCE_TYPE or not isinstance(post_event_id, str):
        return
    if not isinstance(plaintext_mxc, str) or not plaintext_mxc.startswith("mxc://"):
        return
    synapse = request.app.state.synapse
    try:
        post = await synapse.get_event(room_id, post_event_id, as_user_id=_bot(config))
    except SynapseError:
        return
    post_content = post.get("content") or {}
    new_content = post_content.get("m.new_content")
    effective = new_content if isinstance(new_content, dict) else post_content
    encrypted_mxc = unresolvable_encrypted_attachment_mxc(effective)
    if encrypted_mxc is None or encrypted_mxc != content.get("encrypted_url"):
        return

    repository = request.app.state.repository
    if await repository.get_custom_emoji_mxc(encrypted_mxc) is None:
        server_name, media_id = plaintext_mxc.removeprefix("mxc://").split("/", 1)
        try:
            download = await synapse.download_media(server_name, media_id)
            ciphertext = await asyncio.to_thread(_encrypt, effective["file"], download.content)
            matches = hashlib.sha256(ciphertext).digest() == _b64(effective["file"]["hashes"]["sha256"], urlsafe=False)
        except (SynapseError, KeyError, TypeError, ValueError):
            matches = False
        if not matches:
            logger.warning("%s announced a copy of %s that isn't the same file; ignored", sender, encrypted_mxc)
            return
        await repository.record_custom_emoji_mxc(encrypted_mxc, plaintext_mxc)
    if await repository.get_federated_event_by_matrix_event(post_event_id) is not None:
        return  # announced twice, or seen both live and on looking back
    # Its usual path finds the copy in the cache (resolve_attachment_or_request_confirmation),
    # and every usual check applies.
    await _dispatch_outbound_send(request, post)
    if await repository.get_federated_event_by_matrix_event(post_event_id) is not None:
        await _sent_after_sibling(request, room_id, post_event_id)


async def _sent_after_sibling(request: Request, room_id: str, post_event_id: str) -> None:
    """Sent with a copy another bridge made after its question was answered:
    say so too, under that question, so each bridge's outcome shows. A file
    that was simply known already (nobody asked) stays quiet, as it does at
    the bridge that made the copy."""
    prompt = next((e for e in await _related(request, room_id, post_event_id)
                   if e.get("type") == "m.room.message"
                   and ((e.get("content") or {}).get(PROMPT_FIELD) or {}).get("prompt_for") == post_event_id), None)
    if prompt is None:
        return
    try:
        await request.app.state.synapse.send_message_event(
            room_id,
            {
                "msgtype": "m.notice",
                "body": "✅ Sent.",
                "m.relates_to": {"rel_type": "m.thread", "event_id": post_event_id, "is_falling_back": True,
                                 "m.in_reply_to": {"event_id": prompt["event_id"]}},
            },
            as_user_id=_bot(request.app.state.config),
        )
    except SynapseError:
        logger.warning("Failed to send sent-confirmation notice to %s", room_id, exc_info=True)


# -- the chain hook --------------------------------------------------------------------------


async def maybe_handle_shared_encrypted_media(request: Request, event: dict) -> bool:
    """Early in the dispatch chain (before reactions are federated): another
    bridge's announced copy, or a 👍 or 🔓 confirming one of this bridge's own
    encrypted-attachment questions. Returns True if the event was one of
    those."""
    from bridge.commands import _reply_target_event_id
    from bridge.media import ENCRYPTED_ATTACHMENT_WARNING_MARKER
    from bridge.activitypub.sanitize import strip_reply_fallback

    if event.get("type") == ANNOUNCE_TYPE:
        await handle_announcement(request, event)
        return True
    content = event.get("content") or {}
    reaction = event.get("type") == "m.reaction"
    always = False
    if reaction:
        relation = content.get("m.relates_to") or {}
        key = str(relation.get("key") or "")
        always = is_always_reaction(key)
        if relation.get("rel_type") != "m.annotation" or not (always or is_confirm_reaction(key)):
            return False
        target = relation.get("event_id")
    elif event.get("type") == "m.room.message" and strip_reply_fallback(content.get("body") or "").strip().lower() == "confirm":
        target = _reply_target_event_id(content)
    else:
        return False
    room_id, sender = event.get("room_id", ""), event.get("sender", "")
    if not isinstance(target, str) or not room_id or not sender:
        return False
    config = request.app.state.config
    try:
        warning = await request.app.state.synapse.get_event(room_id, target, as_user_id=_bot(config))
    except SynapseError:
        return False
    warning_content = warning.get("content") or {}
    asked = PROMPT_FIELD in warning_content or ENCRYPTED_ATTACHMENT_WARNING_MARKER in str(warning_content.get("body") or "")
    if warning.get("sender") in set(_bridges(config)) - {_bot(config)} and asked:
        if always:
            await _never_ask_about(request, room_id, warning_content, sender)
        return True  # answering a sibling bridge's question: it acts on it; never federated from here
    if not reaction:
        return False  # a "confirm" for this bridge: maybe_handle_encrypted_attachment_confirmation
    if not is_own_bot(warning.get("sender"), config) or PROMPT_FIELD not in warning_content:
        return False  # a 👍 on anything else is just a reaction
    from bridge.appservice_routes import resume_encrypted_attachment

    return await resume_encrypted_attachment(
        request, room_id=room_id, sender=sender, warning_event_id=target, confirm_event_id=event.get("event_id") or "",
        always=always,
    )


async def _never_ask_about(request: Request, room_id: str, warning_content: dict, sender: str) -> None:
    """A 🔓 on a sibling bridge's question: this bridge doesn't ask its
    sender again either, if the post asked about is theirs."""
    field = warning_content.get(PROMPT_FIELD)
    post_event_id = field.get("prompt_for") if isinstance(field, dict) else None
    if not isinstance(post_event_id, str):
        return
    try:
        post = await request.app.state.synapse.get_event(room_id, post_event_id, as_user_id=_bot(request.app.state.config))
    except SynapseError:
        return
    if post.get("sender") == sender:
        await never_ask_again(request, sender)
