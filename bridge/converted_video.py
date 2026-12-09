"""Videos converted to MP4 before they're published, shared with the sibling
bridges on this server. The converter itself is ``bridge.video_conversion``
(the same file in all three bridges); this is how this bridge uses it.

A user's new post with a video the fediverse can't play (``playable``) is
held, like an encrypted attachment waiting for confirmation, and goes out
later with an MP4 copy:

- **A known copy.** "source mxc -> MP4 mxc" is kept under ``RECORD_KEY`` in
  the same cache ``bridge.media`` keeps decrypted copies in
  (``record_custom_emoji_mxc``), so the post goes out with it straight away.
- **Turns.** Otherwise, when ``bridge.video_conversion_max_mb`` allows it,
  this bridge waits ``encrypted_media.wait_seconds`` per place in
  ``encrypted_media.bridges``, then reads the post's ``ANNOUNCE_TYPE``
  relations from the other listed bridges: a copy is used, a failure means
  the original goes out, and one in progress is waited for (at most 10
  minutes). With none, this bridge says it's on it, converts, uploads the
  MP4 as its bot and announces it (or that it failed).
- **The post** then goes through its usual handlers again
  (``_dispatch_outbound_send``), which find the copy here.
- **Unconverted.** A video that goes out as it is (setting off, too large,
  conversion failed) gets one thread notice from the bot, never for an edit.

Edits use a known copy if there is one, and never convert.
"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from typing import Any

from fastapi import Request

from bridge.domain_bots import is_own_bot
from bridge.synapse_client import SynapseError
from bridge.video_conversion import (
    ANNOUNCE_TYPE,
    MP4,
    RECORD_KEY,
    convert_to_mp4,
    is_video,
    max_bytes,
    mp4_filename,
    notice_text,
    playable,
    should_convert,
)

logger = logging.getLogger(__name__)

NETWORK = "fediverse"
# How long a sibling bridge's conversion in progress is waited for.
SIBLING_WAIT_SECONDS = 600
_KEEP = 2000

_RUNNING: set[asyncio.Task] = set()
# Posts held here until their copy is ready.
_HOLDING: set[str] = set()
# Held posts waiting on a sibling bridge's announcement: its MP4 mxc, or None if it failed.
_WAITING: dict[str, asyncio.Future] = {}
# One conversion per source at a time: (MP4 mxc, info) or None.
_CONVERTING: dict[str, asyncio.Task] = {}
# Posts that go out with the original video, and posts already told so.
_ORIGINAL: OrderedDict[str, None] = OrderedDict()
_NOTICED: OrderedDict[str, None] = OrderedDict()
# Posts whose notice is sent once they've gone out: post -> (room, thread root).
_NOTICE_PENDING: OrderedDict[str, tuple[str, str]] = OrderedDict()
# MP4 mxc -> its info, for copies made or announced while running.
_INFO: OrderedDict[str, dict] = OrderedDict()


def _remember(store: OrderedDict, key: str, value: Any = None) -> None:
    store[key] = value
    store.move_to_end(key)
    while len(store) > _KEEP:
        store.popitem(last=False)


def _bot(config) -> str:
    return f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"


def _rank(config) -> int:
    bridges, bot = config.encrypted_media.bridges, _bot(config)
    return bridges.index(bot) if bot in bridges else 0


def _others(config) -> set[str]:
    return {b for b in config.encrypted_media.bridges if not is_own_bot(b, config)}


def _in_background(coro) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)


def _is_mxc(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("mxc://")


def _source(content: dict) -> str | None:
    """The post's plain video mxc, if it's a video the fediverse can't play."""
    if not is_video(content) or not _is_mxc(content.get("url")):
        return None
    info = content.get("info") if isinstance(content.get("info"), dict) else {}
    if playable(NETWORK, info.get("mimetype")):
        return None
    return content["url"]


def _apply(content: dict, mp4_mxc: str) -> None:
    """``content`` pointing at the MP4 copy, in place."""
    info = content.get("info") if isinstance(content.get("info"), dict) else {}
    kept = {k: v for k, v in info.items() if k not in ("mimetype", "size", "w", "h", "duration")}
    content["url"] = mp4_mxc
    content["info"] = {**kept, **(_INFO.get(mp4_mxc) or {"mimetype": MP4})}
    content["msgtype"] = "m.video"


async def use_known_copy(repository, content: dict) -> bool:
    """Points ``content`` at a known MP4 copy of its video, if there is one."""
    source = _source(content)
    if source is None:
        return False
    mp4_mxc = await repository.get_custom_emoji_mxc(RECORD_KEY.format(source))
    if not mp4_mxc:
        return False
    _apply(content, mp4_mxc)
    return True


async def prepare(request: Request, *, content: dict, room_id: str, post_event_id: str, edit: bool = False) -> bool:
    """Called right before a user's media is published (after any decryption).
    True: go ahead, with ``content`` pointing at an MP4 copy if there is one.
    False: the post is held while a copy is made, and published later."""
    source = _source(content)
    if source is None:
        return True
    if await use_known_copy(request.app.state.repository, content):
        return True
    if edit or not post_event_id:
        return True
    if post_event_id in _HOLDING:
        return False
    if post_event_id not in _ORIGINAL:
        config = request.app.state.config
        info = content.get("info") if isinstance(content.get("info"), dict) else {}
        size = info.get("size") if isinstance(info.get("size"), int) and not isinstance(info.get("size"), bool) else None
        max_mb = config.bridge.video_conversion_max_mb
        # An unknown size is checked once the video is downloaded.
        if size is None:
            wanted = bool(max_bytes(max_mb))
        else:
            wanted = should_convert(NETWORK, info.get("mimetype"), size, max_mb)
        if wanted:
            _HOLDING.add(post_event_id)
            _WAITING[post_event_id] = asyncio.get_running_loop().create_future()
            filename = content.get("filename") or content.get("body")
            _in_background(_in_turn(
                request, room_id=room_id, post_event_id=post_event_id, source=source,
                mime=info.get("mimetype"), size=size, filename=filename if isinstance(filename, str) else None,
            ))
            return False
    if post_event_id not in _NOTICED:
        relation = content.get("m.relates_to") if isinstance(content.get("m.relates_to"), dict) else {}
        root = relation.get("event_id") if relation.get("rel_type") == "m.thread" else None
        _remember(_NOTICE_PENDING, post_event_id, (room_id, root if isinstance(root, str) else post_event_id))
    return True


async def after_dispatch(request: Request, event: dict) -> None:
    """After the outbound handlers ran: the notice for a video that went
    out unconverted, once per post."""
    post_event_id = event.get("event_id") or ""
    pending = _NOTICE_PENDING.pop(post_event_id, None)
    if pending is None or post_event_id in _NOTICED:
        return
    _remember(_NOTICED, post_event_id)
    room_id, root = pending
    try:
        await request.app.state.synapse.send_message_event(
            room_id,
            {
                "msgtype": "m.notice",
                "body": notice_text(NETWORK),
                "m.relates_to": {"rel_type": "m.thread", "event_id": root, "is_falling_back": True,
                                 "m.in_reply_to": {"event_id": post_event_id}},
            },
            as_user_id=_bot(request.app.state.config),
        )
    except SynapseError:
        logger.warning("Failed to send the unconverted-video notice to %s", room_id, exc_info=True)


# Taking turns with the sibling bridges.


async def _in_turn(
    request: Request, *, room_id: str, post_event_id: str, source: str, mime: str | None, size: int | None,
    filename: str | None,
) -> None:
    config = request.app.state.config
    mp4_mxc: str | None = None
    try:
        await asyncio.sleep(_rank(config) * config.encrypted_media.wait_seconds)
        announces = await _sibling_announcements(request, room_id, post_event_id)
        done = next((c for c in announces if _is_mxc(c.get("url"))), None)
        if done is not None:
            await _record(request, done.get("source_url") or source, done["url"], done.get("info"))
            mp4_mxc = done["url"]
        elif any(c.get("failed") is True for c in announces):
            pass
        elif announces:
            try:
                mp4_mxc = await asyncio.wait_for(asyncio.shield(_WAITING[post_event_id]), SIBLING_WAIT_SECONDS)
            except asyncio.TimeoutError:
                logger.info("No converted copy of %s from a sibling bridge in time", post_event_id)
        else:
            mp4_mxc = await _convert_here(
                request, room_id=room_id, post_event_id=post_event_id, source=source, mime=mime, size=size,
                filename=filename,
            )
    except Exception:
        logger.exception("Converting the video in %s failed", post_event_id)
    finally:
        _WAITING.pop(post_event_id, None)
        _HOLDING.discard(post_event_id)
    await _publish(request, room_id, post_event_id, converted=mp4_mxc is not None)


async def _sibling_announcements(request: Request, room_id: str, post_event_id: str) -> list[dict]:
    """The contents of the other listed bridges' announcements for the post."""
    config = request.app.state.config
    others = _others(config)
    if not others:
        return []
    try:
        found = await request.app.state.synapse.get_relations(
            room_id, post_event_id, rel_type=ANNOUNCE_TYPE, as_user_id=_bot(config)
        )
    except SynapseError:
        return []
    return [
        e.get("content") or {} for e in found
        if e.get("type") == ANNOUNCE_TYPE and e.get("sender") in others
    ]


async def _record(request: Request, source: str, mp4_mxc: str, info: Any) -> None:
    if isinstance(info, dict):
        _remember(_INFO, mp4_mxc, {**info, "mimetype": MP4})
    if _is_mxc(source):
        await request.app.state.repository.record_custom_emoji_mxc(RECORD_KEY.format(source), mp4_mxc)


async def _download(request: Request, mxc: str) -> bytes | None:
    server_name, _, media_id = mxc.removeprefix("mxc://").partition("/")
    try:
        return (await request.app.state.synapse.download_media(server_name, media_id)).content
    except SynapseError:
        logger.warning("Could not download %s to convert it", mxc, exc_info=True)
        return None


async def _convert_here(
    request: Request, *, room_id: str, post_event_id: str, source: str, mime: str | None, size: int | None,
    filename: str | None,
) -> str | None:
    """Converts the video (no sibling has), announcing as it goes. The MP4
    mxc, or None if it went out unconverted."""
    config = request.app.state.config
    data = None
    if size is None:
        data = await _download(request, source)
        if data is None or not should_convert(NETWORK, mime, len(data), config.bridge.video_conversion_max_mb):
            return None  # too large after all: nothing announced, the others decide for themselves
    if _others(config):
        await _announce(request, room_id=room_id, post_event_id=post_event_id, source=source)
    task = _CONVERTING.get(source)
    if task is None:
        task = asyncio.get_running_loop().create_task(_convert_and_upload(request, source, filename, data))
        _CONVERTING[source] = task
        task.add_done_callback(lambda _: _CONVERTING.pop(source, None))
    result = await asyncio.shield(task)
    if result is None:
        await _announce(request, room_id=room_id, post_event_id=post_event_id, source=source, failed=True)
        return None
    mp4_mxc, info = result
    await _announce(request, room_id=room_id, post_event_id=post_event_id, source=source, url=mp4_mxc, info=info)
    return mp4_mxc


async def _convert_and_upload(
    request: Request, source: str, filename: str | None, data: bytes | None,
) -> tuple[str, dict] | None:
    if data is None:
        data = await _download(request, source)
        if data is None:
            return None
    converted = await convert_to_mp4(data)  # None also when the queue is full
    if converted is None:
        return None
    try:
        mp4_mxc = await request.app.state.synapse.upload_media(
            converted.data, MP4, mp4_filename(filename), as_user_id=_bot(request.app.state.config)
        )
    except SynapseError:
        logger.warning("Could not upload the converted copy of %s", source, exc_info=True)
        return None
    info = converted.info()
    await _record(request, source, mp4_mxc, info)
    return mp4_mxc, info


async def _announce(
    request: Request, *, room_id: str, post_event_id: str, source: str, url: str | None = None,
    info: dict | None = None, failed: bool = False,
) -> None:
    """Tells the other bridges about the copy: in progress (no ``url``),
    done, or ``failed``."""
    content: dict[str, Any] = {
        "m.relates_to": {"rel_type": ANNOUNCE_TYPE, "event_id": post_event_id},
        "source_url": source,
    }
    if url is not None:
        content["url"] = url
    if failed:
        content["failed"] = True
    if info is not None:
        content["info"] = info
    try:
        await request.app.state.synapse.send_message_event(
            room_id, content, event_type=ANNOUNCE_TYPE, as_user_id=_bot(request.app.state.config),
        )
    except SynapseError:
        logger.warning("Could not announce the converted copy for %s", post_event_id, exc_info=True)


async def _publish(request: Request, room_id: str, post_event_id: str, *, converted: bool) -> None:
    """The held post, sent on through its usual handlers: with the copy now
    known, or else as it is (then with the notice)."""
    from bridge.appservice_routes import _dispatch_outbound_send

    try:
        if await request.app.state.repository.get_federated_event_by_matrix_event(post_event_id) is not None:
            return  # already published
        post = await request.app.state.synapse.get_event(
            room_id, post_event_id, as_user_id=_bot(request.app.state.config)
        )
        if not converted:
            _remember(_ORIGINAL, post_event_id)
        await _dispatch_outbound_send(request, post)
    except Exception:
        logger.exception("Publishing the held video post %s failed", post_event_id)


# The chain hook.


async def maybe_handle_announcement(request: Request, event: dict) -> bool:
    """A converted-video announcement (anyone's, so it's never handled as
    anything else). A listed sibling's copy is remembered, and a post held
    here waiting on it goes out."""
    if event.get("type") != ANNOUNCE_TYPE:
        return False
    config = request.app.state.config
    sender = event.get("sender", "")
    if sender not in _others(config):
        return True
    content = event.get("content") or {}
    relation = content.get("m.relates_to") or {}
    post_event_id = relation.get("event_id")
    if relation.get("rel_type") != ANNOUNCE_TYPE or not isinstance(post_event_id, str):
        return True
    url = content.get("url")
    if _is_mxc(url) and _is_mxc(content.get("source_url")):
        await _record(request, content["source_url"], url, content.get("info"))
    waiter = _WAITING.get(post_event_id)
    if waiter is not None and not waiter.done():
        if _is_mxc(url):
            waiter.set_result(url)
        elif content.get("failed") is True:
            waiter.set_result(None)
    return True
