"""Like, repost, reply and reaction counts of mirrored posts, as the
post's own server reports them.

A mirrored post's Matrix reactions only show what Matrix users did; the
server the post comes from knows everyone's. Those numbers are kept in a
hidden ``COUNTS_EVENT_TYPE`` event the bot sends with an ``m.reference``
relation to the mirrored post, the newest one being current. Clients
don't show the type; a reader asks for the post's newest one
(``/relations/{post}/m.reference/software.haven.post_counts?dir=b&limit=1``).

Content: ``likes``, ``reposts``, ``replies`` and ``quotes`` (each only when
the server says), ``reactions`` (a list of ``{"key", "count"}``, with
``"mxc"`` for a custom emoji's image), ``source`` (where they came from)
and ``fetched_at`` (Unix ms).

- **When.** Once when a post is imported, and again each time a local user
  likes, reacts to, reposts or replies to it, at most once per
  ``bridge.post_counts_refresh_seconds`` per post. An interaction inside
  that wait is picked up by one refresh at its end. An interaction's
  refresh waits ``SETTLE_SECONDS`` first, for the count to include it. A brand new post
  arriving live isn't asked about: it has nothing to count yet.
- **Net of what Matrix shows.** The post's own Matrix reactions already
  show some of the same people: a local user's 👍, 🔁 or emoji the bridge
  sent out, and the network's reactions a ghost mirrored in. Each of those
  is taken off the matching number (👍 in any skin tone from ``likes``, 🔁
  from ``reposts``, any other emoji from its own entry in ``reactions``),
  floored at 0; a local user's repost shown only by its repost record
  counts too. ``matrix_excluded`` lists the numbers this applies to,
  so a client shows Matrix's count plus this one. A Matrix reaction the
  bridge never sent isn't in the server's count, so it isn't taken off.
  Replies aren't netted yet.
- **Only what's worth storing.** Nothing is sent while a post has no
  counts at all, nor when they haven't changed since the last event.
- **Where from.** A Mastodon-API server's own ``/api/v1/statuses/{id}``
  (Pleroma and Akkoma add emoji reactions; their ``/objects/<uuid>`` posts
  are looked up by the ``/notice/<id>`` their page redirects to), a Misskey-family server's
  ``/api/notes/show``, otherwise the ``likes``/``shares``/``replies``
  collection counts on the post itself.

``bridge.post_counts`` off turns all of it off. No database state: the
cooldown is kept in memory, and after a restart read back from the newest
event's ``fetched_at``.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from fastapi import Request

from bridge.domain_bots import is_own_bot
from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)

COUNTS_EVENT_TYPE = "software.haven.post_counts"

_NUMBER_FIELDS = ("likes", "reposts", "replies", "quotes")
# At most this many emoji reactions kept per post, the most used first.
_MAX_REACTIONS = 30

# ap_object_id -> time.monotonic() of the last refresh started.
_last_refresh: dict[str, float] = {}
# Posts with a refresh already waiting for their cooldown to end.
_waiting: set[str] = set()
_RUNNING: set[asyncio.Task] = set()
# How long an interaction's refresh waits first: the post's server (or
# Bluesky's AppView) takes a moment to count what was just sent to it.
SETTLE_SECONDS = 15.0
# Remote servers are asked a few posts at a time, so a backfill or a
# thread import doesn't fire dozens of requests at once.
_FETCHING = asyncio.Semaphore(3)


def _in_background(coroutine: Any) -> None:
    task = asyncio.create_task(coroutine)
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)


def _enabled(config: Any) -> bool:
    return bool(getattr(config.bridge, "post_counts", True))


def _cooldown(config: Any) -> float:
    return float(getattr(config.bridge, "post_counts_refresh_seconds", 300))


def _is_local(config: Any, ap_object_id: str) -> bool:
    host = (urlsplit(ap_object_id).hostname or "").lower()
    bases = [config.bridge.public_base_url, *(d.public_base_url for d in config.bridge.additional_domains or ())]
    return any(host == (urlsplit(base).hostname or "").lower() for base in bases)


# -- asking the post's server -----------------------------------------------------------------


def _number(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


async def _custom_emoji_mxc(request: Request, name: str, url: Any) -> str | None:
    if not isinstance(url, str) or not url.startswith("https://"):
        return None
    from bridge.custom_emoji import resolve_custom_emoji_image

    state = request.app.state
    tag = [{"type": "Emoji", "name": name, "icon": {"url": url}}]
    try:
        return await resolve_custom_emoji_image(state.http_client, state.synapse, state.repository, tag, name)
    except Exception:
        logger.info("Could not fetch the custom emoji %s at %s", name, url, exc_info=True)
        return None


async def _reaction_list(request: Request, found: list[tuple[str, int, Any]]) -> list[dict[str, Any]]:
    """``found``: (key, count, image url or None). Custom emoji keys are
    kept as ``:name:``, without the ``@host`` Pleroma and Akkoma give one
    from another server, so a local user's reaction nets against it.
    Entries that end up with the same key are merged."""
    merged: dict[str, list[Any]] = {}
    for key, count, url in found:
        if not key or count <= 0:
            continue
        if url:
            key = key.strip(":").partition("@")[0]
            if not key:
                continue
        entry = merged.setdefault(key, [key, 0, None, 0])
        entry[1] += count
        if url and count > entry[3]:
            entry[2], entry[3] = url, count
    reactions = []
    for key, count, url, _ in sorted(merged.values(), key=lambda r: -r[1])[:_MAX_REACTIONS]:
        entry: dict[str, Any] = {"key": key, "count": count}
        if url:
            entry["key"] = f":{key}:"
            mxc = await _custom_emoji_mxc(request, key, url)
            if mxc:
                entry["mxc"] = mxc
        reactions.append(entry)
    return reactions


async def _from_mastodon_api(request: Request, uri: str, origin: str, status_id: str) -> dict[str, Any] | None:
    try:
        response = await request.app.state.http_client.get(
            f"{origin}/api/v1/statuses/{quote(status_id, safe='')}", headers={"Accept": "application/json"}
        )
        status = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(status, dict) or status.get("uri") != uri:
        return None
    pleroma = status.get("pleroma") if isinstance(status.get("pleroma"), dict) else {}
    found = [
        (str(r.get("name") or ""), _number(r.get("count")) or 0, r.get("url"))
        for r in pleroma.get("emoji_reactions") or []
        if isinstance(r, dict)
    ]
    return {
        "likes": _number(status.get("favourites_count")),
        "reposts": _number(status.get("reblogs_count")),
        "replies": _number(status.get("replies_count")),
        "quotes": _number(status.get("quotes_count")),
        "reactions": await _reaction_list(request, found),
    }


async def _pleroma_status_id(request: Request, uri: str) -> str | None:
    """A Pleroma or Akkoma post's API id. Its AP id is ``/objects/<uuid>``,
    which the API doesn't take; the page for it redirects to
    ``/notice/<id>``, which is."""
    try:
        response = await request.app.state.http_client.get(
            uri, headers={"Accept": "text/html"}, follow_redirects=False
        )
    except httpx.HTTPError:
        return None
    if response.status_code not in (301, 302, 303, 307, 308):
        return None
    path = urlsplit(response.headers.get("location", "")).path.rstrip("/")
    head, _, status_id = path.rpartition("/")
    return status_id if head.endswith("/notice") and status_id else None


async def _from_misskey_api(request: Request, uri: str, origin: str, note_id: str) -> dict[str, Any] | None:
    try:
        response = await request.app.state.http_client.post(f"{origin}/api/notes/show", json={"noteId": note_id})
        note = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None
    # A note of the server's own has no uri; one it only knows a copy of
    # does, and then it's not the one asked about.
    if not isinstance(note, dict) or note.get("uri") not in (None, uri):
        return None
    images = note.get("reactionEmojis") if isinstance(note.get("reactionEmojis"), dict) else {}
    found: list[tuple[str, int, Any]] = []
    reactions = note.get("reactions") if isinstance(note.get("reactions"), dict) else {}
    for key, count in reactions.items():
        if not (isinstance(key, str) and key.startswith(":") and key.endswith(":") and len(key) > 2):
            found.append((str(key), _number(count) or 0, None))
            continue
        # ":name@.:" is the server's own custom emoji (served at
        # /emoji/<name>.webp), ":name@host:" one from another server.
        name, _, host = key.strip(":").partition("@")
        url = images.get(f"{name}@{host}") if host and host != "." else f"{origin}/emoji/{quote(name)}.webp"
        found.append((name, _number(count) or 0, url))
    return {
        "reposts": _number(note.get("renoteCount")),
        "replies": _number(note.get("repliesCount")),
        "reactions": await _reaction_list(request, found),
    }


async def _from_collections(request: Request, uri: str, doc: dict | None) -> dict[str, Any] | None:
    if doc is None:
        from bridge.activitypub.remote_actor import RemoteActorFetchError, fetch_actor

        try:
            doc = await fetch_actor(request, uri)
        except RemoteActorFetchError:
            return None

    def total(name: str) -> int | None:
        value = doc.get(name)
        return _number(value.get("totalItems")) if isinstance(value, dict) else None

    counts = {"likes": total("likes"), "reposts": total("shares"), "replies": total("replies")}
    return counts if any(v is not None for v in counts.values()) else None


async def fetch_counts(request: Request, uri: str, doc: dict | None = None) -> dict[str, Any] | None:
    """The post's counts as its server reports them, or None if it can't
    say. ``doc``: the post's own AS2 document, if already at hand."""
    from bridge.activitypub.nodeinfo import remote_software_name
    from bridge.widget_browse import _COMPATIBLE_SOFTWARE, _MISSKEY_FAMILY_SOFTWARE

    parts = urlsplit(uri)
    if parts.scheme != "https" or not parts.netloc:
        return None
    origin = f"https://{parts.netloc}"
    local_id = parts.path.rstrip("/").rsplit("/", 1)[-1]
    try:
        software = await remote_software_name(request, parts.netloc)
    except Exception:
        software = None
    counts = None
    if local_id and software in _COMPATIBLE_SOFTWARE and "/objects/" in parts.path:
        local_id = await _pleroma_status_id(request, uri) or ""
    if local_id and software in _COMPATIBLE_SOFTWARE:
        counts = await _from_mastodon_api(request, uri, origin, local_id)
    elif local_id and software in _MISSKEY_FAMILY_SOFTWARE:
        counts = await _from_misskey_api(request, uri, origin, local_id)
    if counts is None:
        counts = await _from_collections(request, uri, doc)
    if counts is None:
        return None
    result: dict[str, Any] = {k: counts[k] for k in _NUMBER_FIELDS if counts.get(k) is not None}
    if counts.get("reactions"):
        result["reactions"] = counts["reactions"]
    return result


# -- keeping the event current ----------------------------------------------------------------


def _comparable(content: dict | None) -> dict[str, Any]:
    content = content or {}
    return {k: content[k] for k in (*_NUMBER_FIELDS, "reactions", "matrix_excluded") if k in content}


# The numbers netted against the post's Matrix reactions.
MATRIX_EXCLUDED = ["likes", "reposts", "reactions"]
_VARIATION_SELECTOR_16 = "\ufe0f"
_SKIN_TONES = "\U0001F3FB\U0001F3FC\U0001F3FD\U0001F3FE\U0001F3FF"
# What a like shows as on a server with emoji reactions but no likes
# (Misskey and kin), tried in this order.
_LIKE_AS_REACTION = ("❤", "❤\ufe0f", "👍")


def _bare_emoji(key: str) -> str:
    key = key.replace(_VARIATION_SELECTOR_16, "")
    for tone in _SKIN_TONES:
        key = key.replace(tone, "")
    return key


async def _already_counted(request: Request, target: Any, bot: str) -> list[tuple[str, str | None]]:
    """The post's Matrix reactions the server's counts already include, as
    (key, custom emoji shortcode or None): the ghosts' (mirrored from the
    network) and the ones this bridge sent out for a local user, plus a
    "🔁" for each local user's repost shown only by a repost record."""
    config = request.app.state.config
    repository = request.app.state.repository
    ghost_prefix = f"@{config.appservice.user_prefix}"
    try:
        events = await request.app.state.synapse.get_relations(
            target.room_id, target.event_id, rel_type="m.annotation", event_type="m.reaction", as_user_id=bot
        )
    except SynapseError:
        events = []
    found = []
    # A like or repost counts once per person, as servers count them,
    # however many skin tones they reacted with.
    seen: set[tuple[str, str]] = set()
    for event in events:
        content = event.get("content") or {}
        key = (content.get("m.relates_to") or {}).get("key")
        if not isinstance(key, str) or not key:
            continue
        sender = event.get("sender") or ""
        kind = _bare_emoji(key)
        if kind in ("👍", "🔁") and (sender, kind) in seen:
            continue
        if not sender.startswith(ghost_prefix) and await repository.get_reaction_by_matrix_event(event.get("event_id") or "") is None:
            continue
        seen.add((sender, kind))
        shortcode = content.get("shortcode") or content.get("com.beeper.reaction.shortcode")
        found.append((key, shortcode if isinstance(shortcode, str) else None))
    # A local user's repost made some other way (a repost record, the
    # repost command, the widget) still shows in Matrix: its card in their
    # Profile Room carries a repost record of the post.
    for record in await repository.list_reactions_on(target.ap_object_id):
        reposter = record.reactor_matrix_user_id
        if "/announces/" in record.activity_id and reposter and record.event_id and (reposter, "🔁") not in seen:
            seen.add((reposter, "🔁"))
            found.append(("🔁", None))
    return found


def _net(counts: dict[str, Any], seen: list[tuple[str, str | None]]) -> dict[str, Any]:
    """``counts`` less the reactions ``seen`` on the Matrix side."""
    counts = {**counts, "reactions": [dict(r) for r in counts.get("reactions") or []]}
    reactions = counts["reactions"]

    def take_reaction(*keys: str) -> bool:
        for want in keys:
            for entry in reactions:
                if entry["count"] > 0 and want in (entry["key"], entry.get("mxc")):
                    entry["count"] -= 1
                    return True
        return False

    for key, shortcode in seen:
        bare = _bare_emoji(key)
        if bare == "👍" and "likes" in counts:
            counts["likes"] = max(0, counts["likes"] - 1)
        elif bare == "👍":
            take_reaction(*_LIKE_AS_REACTION)
        elif bare == "🔁":
            if "reposts" in counts:
                counts["reposts"] = max(0, counts["reposts"] - 1)
        else:
            names = [key, bare] + ([f":{shortcode.strip(':')}:"] if shortcode else [])
            take_reaction(*names)
    counts["reactions"] = [r for r in reactions if r["count"] > 0]
    if not counts["reactions"]:
        del counts["reactions"]
    return counts


def _worth_storing(counts: dict[str, Any]) -> bool:
    return any(counts.get(k) for k in _NUMBER_FIELDS) or bool(counts.get("reactions"))



# The room's list of whose counts events to count (Haven reads only those):
# room state, so only someone allowed to change it can add a sender, and
# where this bridge's bot can, it locks the event to power level 100.
SENDERS_EVENT_TYPE = "software.haven.post_counts.senders"
_SENDERS_LEVEL = 100
# Rooms whose list had the bot when last checked, and when. Another bridge
# writing the list at the same moment can drop it again, so it's checked
# anew after a while.
_LISTED: dict[str, float] = {}
_LISTED_TTL = 3600


async def ensure_listed(homeserver: Any, room_id: str, bot: str, ghost_prefix: str) -> bool:
    """Make sure ``room_id``'s senders list names ``bot``, leaving any
    other bridge's entry in it. True if it does. Where the bot can't change
    the room's state, its creator does if that's one of this bridge's
    ghosts (a ghost's own profile room)."""
    now = time.monotonic()
    if now - _LISTED.get(room_id, -_LISTED_TTL) < _LISTED_TTL:
        return True
    try:
        listed = await _list_bot(homeserver, room_id, bot, ghost_prefix)
    except SynapseError:
        logger.info("Could not list %s as a counts sender in %s", bot, room_id, exc_info=True)
        return False
    if len(_LISTED) > 50000:
        _LISTED.clear()
    _LISTED[room_id] = now
    return listed


async def _list_bot(homeserver: Any, room_id: str, bot: str, ghost_prefix: str) -> bool:
    state = await homeserver.get_full_room_state(room_id, as_user_id=bot)
    current = _state_content(state, SENDERS_EVENT_TYPE)
    levels = _state_content(state, "m.room.power_levels")
    events = levels.get("events") if isinstance(levels.get("events"), dict) else {}
    senders = [s for s in current.get("senders") or [] if isinstance(s, str) and s]
    locked = events.get(SENDERS_EVENT_TYPE) == _SENDERS_LEVEL
    if bot in senders and locked:
        return True
    power, creators = _power(state, levels)
    server = bot.partition(":")[2]
    actors = [bot, *(c for c in creators if c.startswith(ghost_prefix) and c.endswith(f":{server}"))]
    state_default = levels.get("state_default", 50)
    if not locked:
        needed = events.get("m.room.power_levels", state_default)
        actor = next((a for a in actors if power(a) >= max(_level(needed), _SENDERS_LEVEL)), None)
        if actor:
            content = {**levels, "events": {**events, SENDERS_EVENT_TYPE: _SENDERS_LEVEL}}
            await homeserver.send_state_event(room_id, "m.room.power_levels", "", content, as_user_id=actor)
            events = content["events"]
    if bot in senders:
        return True
    needed = _level(events.get(SENDERS_EVENT_TYPE, state_default))
    actor = next((a for a in actors if power(a) >= needed), None)
    if actor is None:
        return False
    await homeserver.send_state_event(
        room_id, SENDERS_EVENT_TYPE, "", {**current, "senders": [*senders, bot]}, as_user_id=actor
    )
    return True


# Room versions whose creators hold no special power; from version 12 on,
# the creators outrank everyone and aren't in the power levels' users.
_PLAIN_CREATOR_VERSIONS = frozenset(str(v) for v in range(1, 12))


def _state_content(state: list[dict], event_type: str) -> dict:
    for event in state:
        if event.get("type") == event_type and event.get("state_key") == "":
            content = event.get("content")
            return content if isinstance(content, dict) else {}
    return {}


def _level(value: Any) -> int | float:
    return value if isinstance(value, int) and not isinstance(value, bool) else math.inf


def _power(state: list[dict], levels: dict) -> tuple[Any, list[str]]:
    """A user's power level in the room, and the room's creators."""
    create = next((e for e in state if e.get("type") == "m.room.create" and e.get("state_key") == ""), {})
    content = create.get("content") if isinstance(create.get("content"), dict) else {}
    extra = content.get("additional_creators") if isinstance(content.get("additional_creators"), list) else []
    creators = [c for c in [create.get("sender"), *extra] if isinstance(c, str) and c]
    supreme = set() if str(content.get("room_version") or "1") in _PLAIN_CREATOR_VERSIONS else set(creators)
    users = levels.get("users") if isinstance(levels.get("users"), dict) else {}
    default = levels.get("users_default", 0)

    def power(user: str) -> int | float:
        if user in supreme:
            return math.inf
        value = users.get(user, default)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    return power, creators


async def _refresh(request: Request, ap_object_id: str, doc: dict | None, *, interaction: bool) -> None:
    from bridge.note_mirroring import _bot_mxid

    config = request.app.state.config
    synapse = request.app.state.synapse
    target = await request.app.state.repository.get_federated_event_by_ap_object(ap_object_id)
    if target is None:
        return
    bot = _bot_mxid(config)
    try:
        latest = await synapse.latest_relation(
            target.room_id, target.event_id, rel_type="m.reference", event_type=COUNTS_EVENT_TYPE, as_user_id=bot
        )
    except SynapseError:
        latest = None
    previous = (latest or {}).get("content") if is_own_bot((latest or {}).get("sender"), config) else None
    fetched_at = (previous or {}).get("fetched_at")
    if not interaction and isinstance(fetched_at, (int, float)) and time.time() * 1000 - fetched_at < _cooldown(config) * 1000:
        return  # refreshed recently, before a restart
    async with _FETCHING:
        counts = await fetch_counts(request, ap_object_id, doc)
    if counts is None:
        return
    counts = {**_net(counts, await _already_counted(request, target, bot)), "matrix_excluded": MATRIX_EXCLUDED}
    if _comparable(counts) == _comparable(previous):
        return
    if previous is None and not _worth_storing(counts):
        return
    content = {
        **counts,
        "source": f"https://{urlsplit(ap_object_id).netloc}",
        "fetched_at": int(time.time() * 1000),
        "m.relates_to": {"rel_type": "m.reference", "event_id": target.event_id},
    }
    # The bot that really sends there: a domain bot in its own rooms.
    await ensure_listed(
        synapse, target.room_id, synapse.bot_of_room(target.room_id) or bot, f"@{config.appservice.user_prefix}"
    )
    try:
        await synapse.send_message_event(target.room_id, content, event_type=COUNTS_EVENT_TYPE, as_user_id=bot)
    except SynapseError:
        logger.warning("Could not store the counts of %s", ap_object_id, exc_info=True)


async def _run(request: Request, ap_object_id: str, doc: dict | None, *, interaction: bool, delay: float = 0) -> None:
    if delay > 0:
        await asyncio.sleep(delay)
    try:
        await _refresh(request, ap_object_id, doc, interaction=interaction)
    except Exception:
        logger.exception("Refreshing the counts of %s failed", ap_object_id)


async def _after_cooldown(request: Request, ap_object_id: str, delay: float) -> None:
    await asyncio.sleep(delay)
    _waiting.discard(ap_object_id)
    _last_refresh[ap_object_id] = time.monotonic()
    await _run(request, ap_object_id, None, interaction=True)


def refresh_counts(request: Request, ap_object_id: str | None, *, doc: dict | None = None, interaction: bool = True) -> float | None:
    """Fetch and store the counts of the mirrored post ``ap_object_id``, in
    the background. ``interaction``: a local user just acted on it, so it's
    refreshed even if the newest event is recent (the in-memory cooldown
    still applies); False on import. ``doc``: its AS2 document, if at hand,
    saving a fetch when its server has no API to ask. Returns None if nothing is
    fetched (no post, or the setting is off), 0 if it is fetched now (after
    ``SETTLE_SECONDS`` for an interaction), else the seconds until the
    cooldown ends, when an interaction's refresh runs."""
    config = request.app.state.config
    if not ap_object_id or not _enabled(config) or _is_local(config, ap_object_id):
        return None
    now = time.monotonic()
    if len(_last_refresh) > 10000:
        for key in [k for k, at in _last_refresh.items() if now - at > _cooldown(config)]:
            del _last_refresh[key]
    wait = _cooldown(config) - (now - _last_refresh.get(ap_object_id, float("-inf")))
    if wait > 0:
        if interaction and ap_object_id not in _waiting:
            _waiting.add(ap_object_id)
            _in_background(_after_cooldown(request, ap_object_id, wait))
        return wait
    _last_refresh[ap_object_id] = now
    _in_background(_run(request, ap_object_id, doc, interaction=interaction, delay=SETTLE_SECONDS if interaction else 0))
    return 0.0