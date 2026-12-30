"""Reading the MSC4501 repost, quote and cross-posted reply records an
MSC4501 client posts into a user's Profile Room, and making sure each one
goes out to the fediverse exactly once.

An MSC4501 client sends a ``m.room.message`` carrying
``org.matrix.msc4501.social.relates_to`` (``SOCIAL_RELATES_TO_FIELD``) for
three different acts, and ``classify_msc4501_record`` tells them apart:

- a plain repost (a boost): ``relates_to.content_inline`` is true (the
  event's own media is then a copy of the original's, and ``social.body``
  is the ORIGINAL's text), or ``social.body`` and ``social.formatted_body``
  are both empty strings, or (older events) the body is nothing but a
  permalink to the reposted event;
- a quote: any other repost record. The quoter's words are ``social.body``
  (``social.formatted_body`` for HTML); ``body`` carries a header, quoted
  lines and a permalink for clients without MSC4501 support, so it is only
  read when ``social.body`` is absent (a media-only quote, or an event sent
  before clients set ``social.body``). The event's own media is the
  quoter's attachment;
- a cross-posted reply: ``rel_type`` reply. A feed copy of a real thread
  reply the client also sends in the original's room. The text is
  ``social.body``, ``body`` only when that is absent.

The client also reacts with 🔁 on the original for every repost AND every
quote, so one act arrives as two events, in either order. The second half
of this module coordinates them, in memory only (no table): the reaction's
repost is held for ``bridge.repost_reaction_grace_seconds`` and published
only if no record by the same user for the same original was handled
meanwhile, and a record that finds the act already published by the
reaction publishes nothing. A client can't always send the reaction (its
user may not be in the original's room), so a plain repost record waits
the same time for it and then publishes the boost itself. Each Matrix
event is also marked processed once handled (see
``bridge.appservice_routes``), and the reaction, quote and reply paths
keep their own per-event claims, so a redelivered transaction never
publishes twice either. A restart in the middle of a grace period loses
that one held repost: the transaction was already acknowledged."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable
from urllib.parse import unquote

from bridge.media import media_caption
from bridge.note_mirroring import (
    REPOST_CAPTION_MARKER,
    SOCIAL_BODY_FIELD,
    SOCIAL_FORMATTED_BODY_FIELD,
    SOCIAL_REL_TYPE_REPLY,
    SOCIAL_REL_TYPE_REPOST,
    SOCIAL_RELATES_TO_FIELD,
    split_repost_caption,
)

logger = logging.getLogger(__name__)

RECORD_NONE = "none"
RECORD_PLAIN = "plain"
RECORD_QUOTE = "quote"
RECORD_REPLY = "reply"

_MEDIA_MSGTYPES = ("m.image", "m.video", "m.audio", "m.file")
_BARE_PERMALINK_RE = re.compile(r"^(https://matrix\.to/#/\S+|matrix:\S+)$")
_TRAILING_PERMALINK_RE = re.compile(r"\s*(?:https://matrix\.to/#/|matrix:)\S+\s*$")
# The first line of a bridge-made repost card with nothing written above
# it (this bridge's own cross-bridge echo, a sibling bridge's card):
# "🔁 reposted X's post:" or "🔁 <name> reposted X's post:".
_REPOST_CARD_HEADER_RE = re.compile(r"^\U0001F501 .*reposted .*'s post:$")
_REPLY_HEADER = "⤵️ Reply to "
_REPLY_HEADER_RE = re.compile(r"^⤵️ Reply to .*'s post:$")


@dataclass(frozen=True)
class Msc4501Record:
    """What a ``SOCIAL_RELATES_TO_FIELD`` record means (see this module's
    docstring). ``kind`` is one of ``RECORD_NONE``/``RECORD_PLAIN``/
    ``RECORD_QUOTE``/``RECORD_REPLY``. ``caption``/``caption_html`` are the
    poster's own words (empty for a plain repost; ``caption_html`` None when
    the event has no HTML for them). ``own_media`` says the event's media,
    if any, is the poster's own attachment rather than a copy of the
    original's."""

    kind: str
    caption: str = ""
    caption_html: str | None = None
    own_media: bool = False
    relation: dict = field(default_factory=dict)


def _has_media(content: dict) -> bool:
    return content.get("msgtype") in _MEDIA_MSGTYPES and bool(content.get("url") or content.get("file"))


def _is_permalink_to(body: str, relation: dict) -> bool:
    if not _BARE_PERMALINK_RE.match(body):
        return False
    event_id = relation.get("event_id")
    return not event_id or event_id in unquote(body)


def _fallback_text(content: dict) -> str:
    """The event's own text when it has no ``social.body``: its caption
    for a media message (empty when ``body`` is the filename), else its
    body."""
    if _has_media(content):
        return media_caption(content)
    body = content.get("body")
    return body.strip() if isinstance(body, str) else ""


def _quote_fallback_caption(text: str) -> str:
    """A quote's own words from a body without ``social.body``: what comes
    before a "🔁 reposted X's post:" card, without a trailing permalink."""
    text = split_repost_caption(text)
    if _REPOST_CARD_HEADER_RE.match(text.split("\n", 1)[0]):
        return ""
    return _TRAILING_PERMALINK_RE.sub("", text).strip()


def _reply_fallback_text(text: str) -> str:
    """A cross-posted reply's own words from a body without
    ``social.body``: an MSC4501 client's "⤵️ Reply to X's post:" header,
    blank line, text, blank line, permalink; or a bridge echo card's
    "text" above its own "⤵️ Reply to X's post:" lines."""
    first, _, rest = text.partition("\n")
    if _REPLY_HEADER_RE.match(first):
        if not rest.startswith("\n"):
            return ""  # a bridge card with nothing written above it
        text = rest
    else:
        text = text.split("\n\n" + _REPLY_HEADER, 1)[0]
    return _TRAILING_PERMALINK_RE.sub("", text).strip()


def classify_msc4501_record(content: dict, relation: dict | None = None) -> Msc4501Record:
    """Reads a Profile Room message as an MSC4501 record (see this
    module's docstring). ``relation`` overrides the content's own
    ``SOCIAL_RELATES_TO_FIELD``: an edit's ``m.new_content`` may not carry
    it, so callers pass the original event's."""
    if relation is None:
        relation = content.get(SOCIAL_RELATES_TO_FIELD)
    if not isinstance(relation, dict):
        return Msc4501Record(RECORD_NONE)
    rel_type = relation.get("rel_type")
    social_body = content.get(SOCIAL_BODY_FIELD)
    social_html = content.get(SOCIAL_FORMATTED_BODY_FIELD)
    body = content.get("body")
    body = body.strip() if isinstance(body, str) else ""
    own_media = _has_media(content)

    if rel_type == SOCIAL_REL_TYPE_REPLY:
        if isinstance(social_body, str):
            html = social_html if isinstance(social_html, str) and social_html.strip() else None
            return Msc4501Record(RECORD_REPLY, social_body.strip(), html, own_media, relation)
        return Msc4501Record(RECORD_REPLY, _reply_fallback_text(_fallback_text(content)), None, own_media, relation)

    if rel_type != SOCIAL_REL_TYPE_REPOST:
        return Msc4501Record(RECORD_NONE)

    if (
        relation.get("content_inline") is True
        or (social_body == "" and social_html == "")
        or _is_permalink_to(body, relation)
        or (not isinstance(social_body, str) and body.startswith(REPOST_CAPTION_MARKER.lstrip()))
        or _REPOST_CARD_HEADER_RE.match(body.split("\n", 1)[0])
    ):
        return Msc4501Record(RECORD_PLAIN, relation=relation)

    if isinstance(social_body, str):
        html = social_html if isinstance(social_html, str) and social_html.strip() else None
        return Msc4501Record(RECORD_QUOTE, social_body.strip(), html, own_media, relation)
    return Msc4501Record(RECORD_QUOTE, _quote_fallback_caption(_fallback_text(content)), None, own_media, relation)


def msc4501_render_content(content: dict, relation: dict | None = None) -> dict:
    """``content`` with ``body``/``formatted_body`` replaced by a quote's or
    cross-posted reply's own words, for every path that renders the post
    from those two fields (a quote of a plain Matrix post goes out as an
    ordinary post, and is served back the same way). Any other message is
    returned unchanged."""
    record = classify_msc4501_record(content, relation)
    if record.kind not in (RECORD_QUOTE, RECORD_REPLY):
        return content
    rendered = dict(content)
    if _has_media(content):
        # media_caption's convention: a filename distinct from body makes
        # body the caption; an empty caption leaves body the filename.
        filename = content.get("filename") or content.get("body") or ""
        rendered["filename"] = filename
        rendered["body"] = record.caption or filename
    else:
        rendered["body"] = record.caption
    if record.caption_html:
        rendered["formatted_body"] = record.caption_html
        rendered["format"] = "org.matrix.custom.html"
    else:
        rendered.pop("formatted_body", None)
        rendered.pop("format", None)
    return rendered


# One published act per (user, original event).

ACT_PLAIN_RECORD = "plain_record"  # a plain repost record was seen; nothing published by it yet
ACT_BOOST = "boost"  # a boost (Announce, or a sibling-bridge repost note) went out
ACT_QUOTE = "quote"  # a quote went out

# How long a handled act still stops a late paired event: long enough to
# cover a slow transaction, short enough that a deliberate repost of the
# same post later on (after undoing the first) still goes out.
_ACT_TTL_SECONDS = 300.0
_DEFAULT_GRACE_SECONDS = 3.0
_MAX_GRACE_SECONDS = 10.0

_acts: dict[tuple[str, str], tuple[float, str]] = {}
_act_key_by_reaction: dict[str, tuple[str, str]] = {}
_pending_reactions: dict[tuple[str, str], tuple[str, asyncio.Task]] = {}
_pending_key_by_reaction: dict[str, tuple[str, str]] = {}
_pending_records: dict[tuple[str, str], tuple[str, asyncio.Task]] = {}
_record_tasks: set[asyncio.Task] = set()  # keeps a record's task alive while it publishes
_reply_copies: dict[tuple[str, str, str], list[tuple[float, str]]] = {}


def repost_reaction_grace_seconds(config) -> float:
    """``bridge.repost_reaction_grace_seconds``, clamped to 0..10."""
    value = getattr(config.bridge, "repost_reaction_grace_seconds", _DEFAULT_GRACE_SECONDS)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        value = _DEFAULT_GRACE_SECONDS
    return min(max(float(value), 0.0), _MAX_GRACE_SECONDS)


def _prune(now: float) -> None:
    for key in [k for k, (at, _) in _acts.items() if now - at > _ACT_TTL_SECONDS]:
        del _acts[key]
    for key in [k for k, entries in _reply_copies.items() if all(now - at > _ACT_TTL_SECONDS for at, _ in entries)]:
        del _reply_copies[key]


def repost_act(reposter: str, original_event_id: str) -> str | None:
    """The act already handled for this user and original, if any."""
    now = time.monotonic()
    _prune(now)
    seen = _acts.get((reposter, original_event_id))
    return seen[1] if seen else None


def note_repost_act(reposter: str, original_event_id: str, act: str) -> None:
    """Records ``act`` for this user and original. A plain record never
    replaces a published boost or quote."""
    if not reposter or not original_event_id:
        return
    current = repost_act(reposter, original_event_id)
    if act == ACT_PLAIN_RECORD and current in (ACT_BOOST, ACT_QUOTE):
        return
    _acts[(reposter, original_event_id)] = (time.monotonic(), act)


def repost_already_published(reposter: str, original_event_id: str) -> bool:
    return repost_act(reposter, original_event_id) in (ACT_BOOST, ACT_QUOTE)


async def _publish_reaction_repost(
    key: tuple[str, str], reaction_event_id: str, publish: Callable[[], Awaitable[object]],
) -> None:
    # Recorded before publishing: delivery can take a while, and a record
    # landing meanwhile must already see the boost as taken.
    _drop_pending_record(key)
    _acts[key] = (time.monotonic(), ACT_BOOST)
    _act_key_by_reaction[reaction_event_id] = key
    await publish()


async def hold_reaction_repost(
    *,
    reposter: str,
    original_event_id: str,
    reaction_event_id: str,
    grace_seconds: float,
    publish: Callable[[], Awaitable[object]],
) -> None:
    """The 🔁 reaction half of a repost: publishes it (``publish``) unless
    a repost or quote record by the same user for the same original has
    already gone out, or does within ``grace_seconds``. The wait runs as a
    background task, so the transaction handler isn't blocked; with no
    grace, or a plain repost record already seen (the same act, which only
    the reaction publishes), it publishes right away."""
    key = (reposter, original_event_id)
    if key in _pending_reactions:
        return  # the same act is already waiting
    act = repost_act(*key)
    if act in (ACT_BOOST, ACT_QUOTE):
        return
    if grace_seconds <= 0 or act == ACT_PLAIN_RECORD:
        await _publish_reaction_repost(key, reaction_event_id, publish)
        return

    async def _run() -> None:
        try:
            await asyncio.sleep(grace_seconds)
            if repost_act(*key) in (ACT_BOOST, ACT_QUOTE):
                return
            await _publish_reaction_repost(key, reaction_event_id, publish)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Failed to publish the held repost for reaction %s", reaction_event_id)
        finally:
            if _pending_reactions.get(key, (None,))[0] == reaction_event_id:
                del _pending_reactions[key]
            _pending_key_by_reaction.pop(reaction_event_id, None)

    task = asyncio.get_running_loop().create_task(_run())
    _pending_reactions[key] = (reaction_event_id, task)
    _pending_key_by_reaction[reaction_event_id] = key


def _drop_pending_record(key: tuple[str, str]) -> None:
    pending = _pending_records.pop(key, None)
    if pending is not None:
        pending[1].cancel()


async def hold_record_repost(
    *,
    reposter: str,
    original_event_id: str,
    record_event_id: str,
    grace_seconds: float,
    publish: Callable[[], Awaitable[object]],
) -> None:
    """The record half of a plain repost: its paired 🔁 reaction publishes
    the boost, so this one does (``publish``) only if no reaction has by
    the end of ``grace_seconds``, as when the reposter isn't in the
    original's room and so can't react there. Waits as a background task,
    like ``hold_reaction_repost``."""
    key = (reposter, original_event_id)
    if key in _pending_records or repost_already_published(*key):
        return

    async def _run() -> None:
        try:
            await asyncio.sleep(grace_seconds)
            if _pending_records.get(key, (None,))[0] == record_event_id:
                del _pending_records[key]
            if key in _pending_reactions or repost_already_published(*key):
                return
            _acts[key] = (time.monotonic(), ACT_BOOST)
            _act_key_by_reaction[record_event_id] = key
            await publish()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Failed to publish the repost for record %s", record_event_id)

    task = asyncio.get_running_loop().create_task(_run())
    _record_tasks.add(task)
    task.add_done_callback(_record_tasks.discard)
    _pending_records[key] = (record_event_id, task)


def cancel_held_repost(event_id: str) -> bool:
    """Drops the held repost of a 🔁 reaction or plain repost record that
    is redacted before it went out. Taking back either one takes back the
    whole act. True if one was waiting."""
    for key, (record_event_id, _) in list(_pending_records.items()):
        if record_event_id == event_id or _pending_key_by_reaction.get(event_id) == key:
            _drop_pending_record(key)
            _acts.pop(key, None)
            if record_event_id == event_id:
                pending = _pending_reactions.pop(key, None)
                if pending is not None:
                    _pending_key_by_reaction.pop(pending[0], None)
                    pending[1].cancel()
                return True
    key = _pending_key_by_reaction.pop(event_id, None)
    if key is None:
        return False
    pending = _pending_reactions.pop(key, None)
    if pending is not None:
        pending[1].cancel()
    return True


def forget_reaction_repost(reaction_event_id: str) -> None:
    """Forgets the boost a 🔁 reaction (or a record) published once it is
    undone, so reposting the same post again later goes out normally."""
    key = _act_key_by_reaction.pop(reaction_event_id, None)
    if key is not None and _acts.get(key, (0, None))[1] == ACT_BOOST:
        del _acts[key]


def _reply_text_key(text: str) -> str:
    return " ".join(text.split()).casefold()


def claim_reply_copy(replier: str, original_event_id: str, text: str, path: str) -> bool:
    """Pairs a reply sent in the original's thread (``path`` "thread")
    with its cross-posted copy in the replier's Profile Room (``path``
    "copy"): the first of the two publishes (True), the other finds it and
    publishes nothing (False). Paired by text, so two different replies
    to the same post both go out."""
    now = time.monotonic()
    _prune(now)
    key = (replier, original_event_id, _reply_text_key(text))
    entries = [(at, p) for at, p in _reply_copies.get(key, []) if now - at <= _ACT_TTL_SECONDS]
    other = "copy" if path == "thread" else "thread"
    for index, (_, seen_path) in enumerate(entries):
        if seen_path == other:
            del entries[index]
            _reply_copies[key] = entries
            return False
    entries.append((now, path))
    _reply_copies[key] = entries
    return True


# Haven's mark on a message sent in a Profile Room's chat: the sender
# meant to talk there, not to post, so no bridge publishes it.
HAVEN_CHAT_FIELD = "software.haven.social.chat"


def is_chat_message(content: dict) -> bool:
    """Whether a message is marked as chat (``HAVEN_CHAT_FIELD``), never a
    post or a reply on another network."""
    return isinstance(content, dict) and content.get(HAVEN_CHAT_FIELD) is True
