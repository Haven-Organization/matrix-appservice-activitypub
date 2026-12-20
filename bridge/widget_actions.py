"""The widget's post buttons: reply, repost, quote, like and react.

What the user can send in Matrix themselves, the widget sends through the
widget API as them, and the bridge federates it as it does any of their
events: a 👍 or emoji reaction in a room they're in, a thread reply there,
a repost or quote record in a room of theirs. These routes do the rest:

- ``POST /widget/api/post/mine`` ``{uris}``: per post, what the user
  already did to it (``like``, ``repost``: null or ``{events}``, the
  Matrix events (``{room_id, event_id}``) to redact to undo it;
  ``reactions``: ``[{key, events, url?, name?}]``, a custom emoji's
  image as the fediverse has it and its name), whether its server takes emoji
  reactions (``reacts``) and, for one
  mirrored into Matrix, where (``room_id``, ``event_id``) and whether
  they are in that room (``member``).
- ``POST /widget/api/post/prepare`` ``{uri, purpose, seen_on?, local_id?}``: makes sure the
  post is in Matrix, importing it if need be, and says where, with its
  event (for a record of it) and the user's Profile Room. ``purpose``
  "reply" may import with any identity (a shadow one included); "repost"
  and "quote" need a Profile Room, as importing does.
- ``POST /widget/api/post/react`` ``{uri, key, shortcode?, undo?}``: a
  Like (👍 in any skin tone) or EmojiReact straight over federation, for a
  post the user won't react to in Matrix. Kept in the reactions table
  without a Matrix event (``room_id``/``event_id`` None), so ``mine``
  knows of it. ``key`` may also be a custom emoji's image as another
  server has it (``https://``, with its ``shortcode``): one already on the
  post, picked from its reactions. It goes out as that emoji, by that
  address, and the bridge never fetches it.
- ``POST /widget/api/post/emoji`` ``{url}``: the Matrix copy (``mxc``,
  or null) the bridge already has of a custom emoji it saw elsewhere, for
  reacting with it in Matrix.
- ``POST /widget/api/post/reply`` ``{uri, content}``: a reply where the
  user isn't in the post's room. The bot sends it in the post's thread
  with an MSC4144 per-message profile naming the user, and it federates
  as their identity, as if they had sent it.
- ``POST /widget/api/post/own`` ``{uri}`` or ``{room_id, event_id}``: one
  of the user's own posts in Matrix, to edit or delete: who sent it
  (``by``: "user", which the user's client changes itself, or "bridge", a
  reply the bot sent for them) and its words as they stand.
- ``POST /widget/api/post/edit`` ``{uri | room_id + event_id, content}``
  and ``POST /widget/api/post/delete`` (same, without content): a reply
  the bot sent for the user, edited or redacted, and the fediverse told
  (Update, Delete) as for the user's own events. Haven calls these too,
  signed in the way the widget is (``/widget/api/session``).
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from bridge.activitypub.nodeinfo import MAX_POST_CHARACTERS, remote_software_name
from bridge.activitypub.remote_actor import RemoteActorFetchError, fetch_actor
from bridge.activitypub.urls import actor_url
from bridge.commands import IMPORT_NEEDS_PROFILE, import_from_public_api, import_quietly, may_import
from bridge.identity_resolution import resolve_acting_identity
from bridge.note_mirroring import PER_MESSAGE_PROFILE_FIELD
from bridge.post_counts import refresh_counts
from bridge.reaction_bridge import (
    _is_favorite_emoji,
    _is_repost_emoji,
    build_reaction_activity,
    send_reaction_undo,
)
from bridge.delete_bridge import maybe_federate_delete
from bridge.domain_bots import is_own_bot
from bridge.edit_bridge import maybe_federate_edit
from bridge.reply_bridge import maybe_federate_reply
from bridge.repository import ActorRecord, FederatedEvent, ReactionRecord
from bridge.shadow_identity import ensure_shadow_actor, has_full_profile, is_third_party_still_allowed
from bridge.synapse_client import SynapseError
from bridge.widget import _session_user, require_grant, require_room
from bridge.widget_answers import AnsweringRoute, said

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(require_grant), Depends(require_room)], route_class=AnsweringRoute)

_MAX_URIS = 100
_MAX_BODY = MAX_POST_CHARACTERS
_PURPOSES = ("reply", "repost", "quote")


def _bot(config: Any) -> str:
    return f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"


async def _json(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise HTTPException(400, "Send a JSON object.")
    return body


def _uri(body: dict[str, Any]) -> str:
    uri = body.get("uri")
    if not isinstance(uri, str) or not uri.startswith("https://") or len(uri) > 2000:
        raise HTTPException(400, "uri must be the post's https address.")
    return uri


async def _acting(request: Request, user: str) -> ActorRecord:
    """The identity the user acts as, minting a shadow one if they have none
    and may."""
    resolution = await ensure_shadow_actor(request, sender=user, room_id="")
    record = resolution.record
    if record is None or not await is_third_party_still_allowed(request, record, room_id=""):
        raise HTTPException(403, "You don't have a fediverse identity on this bridge.")
    return record


async def _is_member(request: Request, user: str, room_id: str) -> bool:
    try:
        member = await request.app.state.synapse.get_room_state(
            room_id, "m.room.member", user, as_user_id=_bot(request.app.state.config)
        )
    except SynapseError:
        return False
    return (member or {}).get("membership") == "join"


async def _reaction_key(request: Request, record: ReactionRecord) -> str | None:
    """The emoji of one of the user's reactions: kept on the row when it has
    no Matrix event, otherwise read from that event."""
    if record.event_id is None or record.room_id is None:
        if record.activity_type == "Like":
            return "👍"
        return record.reaction_key
    try:
        event = await request.app.state.synapse.get_event(
            record.room_id, record.event_id, as_user_id=_bot(request.app.state.config)
        )
    except SynapseError:
        return None
    if event.get("type") != "m.reaction":
        return None
    relation = (event.get("content") or {}).get("m.relates_to") or {}
    key = relation.get("key")
    return key if isinstance(key, str) else None


# Servers that take emoji reactions (EmojiReact or Misskey's), so the like
# button offers the reaction picker for their posts even outside Matrix.
_REACTING_SOFTWARE = frozenset({
    "pleroma", "akkoma", "misskey", "sharkey", "calckey", "firefish", "iceshrimp", "foundkey", "cherrypick",
})


async def _emoji_source(request: Request, key: str) -> dict[str, str]:
    """A custom emoji reaction's image as the fediverse has it, and its
    name, so the widget can tell it among a post's reactions."""
    if key.startswith("https://"):
        return {"url": key}
    if not key.startswith("mxc://"):
        return {}
    source = await request.app.state.repository.get_custom_emoji_source(key)
    if not source:
        return {}
    url, name = source
    return {"url": url, "name": name} if name else {"url": url}


# A custom emoji of another server's, reacted with from its pill: its
# image's address and its name.
_REMOTE_EMOJI_URL_MAX = 1000
_SHORTCODE_RE = re.compile(r"^:[A-Za-z0-9_+\-]{1,100}:$")


def _remote_emoji(key: str, shortcode: Any) -> bool:
    """Whether ``key`` is a custom emoji by its image's address, as a pill
    gives it. Anything else that looks like a link is refused."""
    if not key.startswith(("https://", "http://")):
        return False
    try:
        parts = urlsplit(key)
    except ValueError:
        parts = None
    if (parts is None or parts.scheme != "https" or not parts.hostname or len(key) > _REMOTE_EMOJI_URL_MAX
            or not isinstance(shortcode, str) or not _SHORTCODE_RE.match(shortcode)):
        raise HTTPException(400, "That emoji can't be sent.")
    return True


async def _undo_events(request: Request, record: ReactionRecord) -> list[dict[str, str]]:
    """The Matrix events whose redaction undoes ``record``, with their rooms:
    the reaction (or record) itself and, for a repost, its card in the
    reposter's Profile Room. None for one sent without Matrix, which
    /post/react undoes."""
    events = []
    if record.event_id and record.room_id:
        events.append({"room_id": record.room_id, "event_id": record.event_id})
    if record.secondary_event_id:
        card = await request.app.state.repository.get_federated_event_by_matrix_event(record.secondary_event_id)
        if card is not None:
            events.append({"room_id": card.room_id, "event_id": record.secondary_event_id})
    return events


async def _import(request: Request, user: str, uri: str, body: dict, *, public_api: bool = False) -> Any:
    """Imports the post, as ``;import`` would but without inviting the user
    to its room (they act on it from the widget), and returns where it is
    now. A slow or failing homeserver is an error the widget can show.

    ``public_api``: if its server won't give it to the bridge, read it
    from a public Mastodon API instead (``import_from_public_api``), the
    instance the widget showed it from (``body``'s ``seen_on`` and
    ``local_id``) or its own. Only to quote or repost it: what is sent
    back to its author would be refused all the same."""
    seen_on = body.get("seen_on") if isinstance(body.get("seen_on"), str) else None
    local_id = body.get("local_id") if isinstance(body.get("local_id"), str) else None
    repository = request.app.state.repository
    try:
        await import_quietly(request, sender=user, url=uri, seen_on=seen_on)
        existing = await repository.get_federated_event_by_ap_object(uri)
        if existing is None and public_api and await import_from_public_api(
            request, sender=user, uri=uri, seen_on=seen_on, local_id=local_id
        ):
            existing = await repository.get_federated_event_by_ap_object(uri)
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver rejected that action. Try again.") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(504, "The homeserver was too slow bringing that post in. Try again in a moment.") from exc
    if existing is None:
        await _refuse_if_blocked(request, uri)
        # The import's own notice says why.
        why = " ".join(said()[-1:])
        raise HTTPException(502, why or "Couldn't bring that post into Matrix.")
    return existing


async def _refuse_if_blocked(request: Request, uri: str) -> None:
    """A 403 the widget knows (``blocked_by``) if the post's server blocks
    this bridge: nothing sent to its author would arrive."""
    host = urlsplit(uri).hostname or ""
    if await _blocks_us(request, host):
        raise HTTPException(403, {
            "message": f"{host} blocks {_our_domain(request)}, so its posts can't be answered or liked from here.",
            "blocked_by": host,
        })


def _our_domain(request: Request) -> str:
    return urlsplit(request.app.state.config.bridge.public_base_url).hostname or ""


_DOMAIN_RE = re.compile(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")

# (host, domain) -> (time.monotonic() asked, whether host blocks domain).
_BLOCKS: dict[tuple[str, str], tuple[float, bool]] = {}


async def _blocks_us(request: Request, host: str) -> bool:
    return await _blocks_domain(request, host, _our_domain(request))


async def _blocks_domain(request: Request, host: str, domain: str) -> bool:
    """Whether ``host`` lists ``domain``, or one it is under, among the ones
    it blocks (its public Mastodon API list, by name or by digest). False
    when it doesn't say."""
    if not host or not domain:
        return False
    known = _BLOCKS.get((host, domain))
    if known is not None and time.monotonic() - known[0] < 3600:
        return known[1]
    labels = domain.split(".")
    names = {".".join(labels[i:]) for i in range(len(labels) - 1)} or {domain}
    digests = {hashlib.sha256(name.encode()).hexdigest() for name in names}
    blocked = False
    try:
        response = await request.app.state.http_client.get(
            f"https://{host}/api/v1/instance/domain_blocks", headers={"Accept": "application/json"}
        )
        blocks = response.json() if response.status_code == 200 else []
    except (httpx.HTTPError, ValueError):
        blocks = []
    if isinstance(blocks, list):
        blocked = any(
            isinstance(b, dict) and b.get("severity") == "suspend" and (b.get("domain") in names or b.get("digest") in digests)
            for b in blocks
        )
    if len(_BLOCKS) > 1000:
        _BLOCKS.clear()
    _BLOCKS[(host, domain)] = (time.monotonic(), blocked)
    return blocked


@router.get("/widget/api/post/blocked")
async def post_blocked(request: Request, uri: str, domain: str) -> JSONResponse:
    """Whether the post's server blocks ``domain``, the instance of an
    account the user is signed in to from their browser."""
    _session_user(request)
    try:
        host = urlsplit(uri).hostname or ""
    except ValueError:
        host = ""
    domain = domain.lower().split(":")[0]
    if not _DOMAIN_RE.fullmatch(host) or not _DOMAIN_RE.fullmatch(domain):
        raise HTTPException(400, "That isn't a post and an instance.")
    return JSONResponse({"blocked": await _blocks_domain(request, host, domain)}, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/post/mine")
async def post_mine(request: Request) -> JSONResponse:
    user = _session_user(request)
    body = await _json(request)
    uris = body.get("uris")
    if not isinstance(uris, list) or len(uris) > _MAX_URIS or not all(isinstance(u, str) for u in uris):
        raise HTTPException(400, "uris must be a list of posts.")
    uris = list(dict.fromkeys(uris))
    repository = request.app.state.repository
    posts: dict[str, dict[str, Any]] = {uri: {"like": None, "repost": None, "reactions": []} for uri in uris}
    for record in await repository.list_local_reactions(user, uris):
        mine = posts.get(record.target_ap_object_id)
        if mine is None:
            continue
        events = await _undo_events(request, record)
        if "/announces/" in record.activity_id:
            mine["repost"] = {"events": events}
            continue
        key = await _reaction_key(request, record)
        if not key:
            continue
        if _is_favorite_emoji(key):
            mine["like"] = {"events": events}
        elif not any(r["key"] == key for r in mine["reactions"]):
            mine["reactions"].append(dict({"key": key, "events": events}, **await _emoji_source(request, key)))
    software: dict[str, bool] = {}
    for uri in uris:
        host = urlsplit(uri).hostname or ""
        if host not in software:
            try:
                software[host] = await remote_software_name(request, host) in _REACTING_SOFTWARE
            except Exception:
                software[host] = False
        posts[uri]["reacts"] = software[host]
    rooms: dict[str, bool] = {}
    actors = await _own_actor_ids(request, user)
    for uri in uris:
        existing = await repository.get_federated_event_by_ap_object(uri)
        if existing is None:
            continue
        if existing.room_id not in rooms:
            rooms[existing.room_id] = await _is_member(request, user, existing.room_id)
        posts[uri].update(room_id=existing.room_id, event_id=existing.event_id, member=rooms[existing.room_id])
        if existing.author_actor_id in actors:
            try:
                event = await request.app.state.synapse.get_event(existing.room_id, existing.event_id, as_user_id=_bot(request.app.state.config))
            except SynapseError:
                continue
            by = _sent_as(request, user, event)
            if by:
                posts[uri]["own"] = by
    return JSONResponse({"posts": posts}, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/post/prepare")
async def post_prepare(request: Request) -> JSONResponse:
    user = _session_user(request)
    body = await _json(request)
    uri = _uri(body)
    purpose = body.get("purpose")
    if purpose not in _PURPOSES:
        raise HTTPException(400, "purpose must be reply, repost or quote.")
    repository = request.app.state.repository
    if purpose == "reply":
        # Even once in Matrix (quoted from a public API): a reply can't reach it.
        await _refuse_if_blocked(request, uri)
    existing = await repository.get_federated_event_by_ap_object(uri)
    if existing is None:
        if purpose == "reply":
            await _acting(request, user)
        elif not await may_import(request, user):
            raise HTTPException(403, IMPORT_NEEDS_PROFILE)
        existing = await _import(request, user, uri, body, public_api=purpose != "reply")
    config = request.app.state.config
    bot = _bot(config)
    synapse = request.app.state.synapse
    try:
        event = await synapse.get_event(existing.room_id, existing.event_id, as_user_id=bot)
    except SynapseError as exc:
        raise HTTPException(502, "Couldn't read that post from Matrix.") from exc
    content = event.get("content") if isinstance(event.get("content"), dict) else {}
    sender = event.get("sender", "")
    profile = content.get(PER_MESSAGE_PROFILE_FIELD)
    displayname = profile.get("displayname") if isinstance(profile, dict) else None
    if not displayname:
        try:
            displayname = (await synapse.get_room_state(existing.room_id, "m.room.member", sender, as_user_id=bot)).get("displayname")
        except SynapseError:
            displayname = None
    acting = await resolve_acting_identity(request, sender=user, room_id="")
    return JSONResponse({
        "room_id": existing.room_id,
        "event_id": existing.event_id,
        "thread_root": existing.thread_root_event_id or existing.event_id,
        "member": await _is_member(request, user, existing.room_id),
        # The post in Matrix, for a repost or quote record of it.
        "sender": sender,
        "displayname": displayname if isinstance(displayname, str) else "",
        "content": content,
        "via": [config.synapse.server_name],
        # Where the user's reposts go: their identity's Profile Room.
        "profile_room": acting.room_id if acting is not None and acting.room_id and await has_full_profile(request, user) else None,
    })


async def _author_of(request: Request, uri: str) -> str:
    existing = await request.app.state.repository.get_federated_event_by_ap_object(uri)
    if existing is not None:
        return existing.reposted_author_actor_id or existing.author_actor_id
    try:
        doc = await fetch_actor(request, uri)
    except RemoteActorFetchError as exc:
        raise HTTPException(502, "Couldn't reach that post's instance right now.") from exc
    author = doc.get("attributedTo")
    if isinstance(author, list):
        author = next((a if isinstance(a, str) else (a or {}).get("id") for a in author), None)
    elif isinstance(author, dict):
        author = author.get("id")
    if not isinstance(author, str) or not author.startswith("https://"):
        raise HTTPException(502, "That post doesn't say who wrote it.")
    return author


@router.post("/widget/api/post/emoji")
async def post_emoji(request: Request) -> JSONResponse:
    _session_user(request)
    body = await _json(request)
    url = body.get("url")
    if not isinstance(url, str) or not url.startswith("https://") or len(url) > _REMOTE_EMOJI_URL_MAX:
        raise HTTPException(400, "url must be an emoji's image.")
    return JSONResponse({"mxc": await request.app.state.repository.get_custom_emoji_mxc(url)})


@router.post("/widget/api/post/react")
async def post_react(request: Request) -> JSONResponse:
    from bridge.activitypub.urls import main_key_id
    from bridge.note_mirroring import deliver_to_actor_or_followers
    import uuid

    user = _session_user(request)
    body = await _json(request)
    uri = _uri(body)
    key = body.get("key")
    shortcode = body.get("shortcode")
    if not isinstance(key, str) or not key or len(key) > _REMOTE_EMOJI_URL_MAX or _is_repost_emoji(key):
        raise HTTPException(400, "key must be an emoji.")
    if _remote_emoji(key, shortcode):
        # As the bridge's own copy where it has one, as a Matrix reaction is.
        key = await request.app.state.repository.get_custom_emoji_mxc(key) or key
    elif len(key) > 300:
        raise HTTPException(400, "key must be an emoji.")
    content: dict[str, Any] = {"shortcode": shortcode} if isinstance(shortcode, str) and shortcode else {}
    undo = bool(body.get("undo"))
    like = _is_favorite_emoji(key)
    repository = request.app.state.repository
    record = await _acting(request, user)
    if not undo:
        await _refuse_if_blocked(request, uri)
    author = await _author_of(request, uri)
    base = request.app.state.config.bridge.public_base_url

    mine = [
        r for r in await repository.list_local_reactions(user, [uri])
        if r.event_id is None and "/announces/" not in r.activity_id
        and ((r.activity_type == "Like") if like else (r.reaction_key == key))
    ]
    if undo:
        for reaction in mine:
            await send_reaction_undo(request, record, reaction.activity_id, author)
            await repository.remove_reaction(reaction.activity_id)
        refresh_counts(request, uri)
        return JSONResponse({"ok": True})
    if mine:
        return JSONResponse({"ok": True})

    own_actor_id = actor_url(base, record.username)
    activity_id = f"{own_actor_id}/reacts/{uuid.uuid4().hex}"
    activity = await build_reaction_activity(
        request, key=key, content=content, activity_id=activity_id, own_actor_id=own_actor_id,
        target_object_id=uri, video_room_id=None,
    )
    if not await repository.claim_reaction(ReactionRecord(
        activity_id=activity_id, room_id=None, event_id=None, target_ap_object_id=uri,
        reactor_matrix_user_id=user, activity_type=activity.type,
        reaction_key=None if like else key,
    )):
        return JSONResponse({"ok": True})
    await deliver_to_actor_or_followers(
        request,
        target_actor_id=author,
        activity=activity.to_dict(),
        key_id=main_key_id(base, record.username),
        private_key_pem=record.private_key_pem,
    )
    refresh_counts(request, uri)
    return JSONResponse({"ok": True})


_MEDIA_MSGTYPES = {"m.image", "m.video", "m.audio"}


def _reply_media(media: Any) -> dict[str, Any] | None:
    """The file the composer attached (uploaded by the user's client): its
    msgtype, mxc and info, or None. Only what an outgoing post can carry."""
    if not isinstance(media, dict):
        return None
    msgtype, url = media.get("msgtype"), media.get("url")
    if msgtype not in _MEDIA_MSGTYPES or not isinstance(url, str) or not url.startswith("mxc://") or len(url) > 255:
        raise HTTPException(400, "That attachment can't be sent.")
    out: dict[str, Any] = {"msgtype": msgtype, "url": url}
    name = media.get("filename")
    if isinstance(name, str) and name.strip():
        out["filename"] = name.strip()[:255]
    info = media.get("info")
    if isinstance(info, dict):
        kept = {k: info[k] for k in ("mimetype", "size", "w", "h", "duration") if isinstance(info.get(k), (str, int)) and not isinstance(info.get(k), bool)}
        if kept:
            out["info"] = kept
    return out


def _reply_content(body: dict[str, Any]) -> dict[str, Any]:
    """The reply as the widget's composer made it: body and, optionally,
    formatted_body and one attached file, its caption the body (MSC2530).
    The relation and profile are the bridge's."""
    content = body.get("content")
    if not isinstance(content, dict):
        raise HTTPException(400, "content is required.")
    media = _reply_media(content.get("media"))
    text = content.get("body")
    if not isinstance(text, str) or len(text) > _MAX_BODY or not (text.strip() or media):
        raise HTTPException(400, "Write something first.")
    if media:
        out: dict[str, Any] = dict(media)
        out.setdefault("filename", "attachment")
        if not text.strip():
            # No caption: the body is the file's name (media_caption).
            out["body"] = out["filename"]
            text = ""
        else:
            out["body"] = text
    else:
        out = {"msgtype": "m.text", "body": text}
    formatted = content.get("formatted_body")
    if text and isinstance(formatted, str) and formatted and len(formatted) <= _MAX_BODY * 4:
        out["format"] = "org.matrix.custom.html"
        out["formatted_body"] = formatted
    mentions = content.get("m.mentions")
    if isinstance(mentions, dict):
        users = mentions.get("user_ids")
        out["m.mentions"] = {"user_ids": [u for u in users if isinstance(u, str)][:50]} if isinstance(users, list) else {}
    else:
        out["m.mentions"] = {}
    return out


async def _profile_of(request: Request, user: str, record: ActorRecord) -> dict[str, Any]:
    """MSC4144 per-message profile for the user: their Profile Room's name
    and avatar, or their Matrix profile's."""
    config = request.app.state.config
    profile: dict[str, Any] = {"id": user}
    name = avatar = None
    if record.room_id:
        synapse = request.app.state.synapse
        try:
            name = (await synapse.get_room_state(record.room_id, "m.room.name", "", as_user_id=_bot(config))).get("name")
        except SynapseError:
            pass
        try:
            avatar = (await synapse.get_room_state(record.room_id, "m.room.avatar", "", as_user_id=_bot(config))).get("url")
        except SynapseError:
            pass
    if not name or not avatar:
        try:
            matrix = await request.app.state.synapse.get_profile(user)
        except SynapseError:
            matrix = {}
        name = name or matrix.get("displayname")
        avatar = avatar or matrix.get("avatar_url")
    if isinstance(name, str) and name:
        profile["displayname"] = name
    if isinstance(avatar, str) and avatar.startswith("mxc://"):
        profile["avatar_url"] = avatar
    return profile


@router.post("/widget/api/post/reply")
async def post_reply(request: Request) -> JSONResponse:
    user = _session_user(request)
    body = await _json(request)
    uri = _uri(body)
    content = _reply_content(body)
    repository = request.app.state.repository
    record = await _acting(request, user)
    await _refuse_if_blocked(request, uri)
    parent = await repository.get_federated_event_by_ap_object(uri)
    if parent is None:
        parent = await _import(request, user, uri, body)
    content["m.relates_to"] = {
        "rel_type": "m.thread",
        "event_id": parent.thread_root_event_id or parent.event_id,
        "is_falling_back": False,
        "m.in_reply_to": {"event_id": parent.event_id},
    }
    if request.app.state.config.bridge.msc4144_per_message_profiles:
        content[PER_MESSAGE_PROFILE_FIELD] = await _profile_of(request, user, record)
    bot = _bot(request.app.state.config)
    try:
        event_id = await request.app.state.synapse.send_message_event(parent.room_id, content, as_user_id=bot)
    except (SynapseError, httpx.HTTPError) as exc:
        raise HTTPException(502, "Couldn't post the reply in Matrix.") from exc
    # Federated as the user's own: the bot only carried it into the room.
    await maybe_federate_reply(request, {
        "type": "m.room.message", "sender": user, "room_id": parent.room_id,
        "event_id": event_id, "content": content,
    })
    return JSONResponse({"room_id": parent.room_id, "event_id": event_id})


async def _own_actor_ids(request: Request, user: str) -> set[str]:
    base = request.app.state.config.bridge.public_base_url
    return {actor_url(base, r.username) for r in await request.app.state.repository.list_local_actors_by_matrix_id(user)}


def _sent_as(request: Request, user: str, event: dict[str, Any]) -> str | None:
    """"user" for the user's own event, "bridge" for a reply the bot sent
    for them (their MSC4144 profile on it), else None."""
    if event.get("sender") == user:
        return "user"
    profile = (event.get("content") or {}).get(PER_MESSAGE_PROFILE_FIELD)
    if is_own_bot(event.get("sender"), request.app.state.config) and isinstance(profile, dict) and profile.get("id") == user:
        return "bridge"
    return None


async def _own_post(request: Request, user: str, body: dict[str, Any]) -> tuple[FederatedEvent, dict[str, Any], str]:
    """The user's post the request names, its Matrix event and who sent it."""
    repository = request.app.state.repository
    if body.get("uri") is not None:
        federated = await repository.get_federated_event_by_ap_object(_uri(body))
    else:
        room_id, event_id = body.get("room_id"), body.get("event_id")
        if not isinstance(room_id, str) or not isinstance(event_id, str) or not event_id.startswith("$"):
            raise HTTPException(400, "Name the post by uri, or by room_id and event_id.")
        federated = await repository.get_federated_event_by_matrix_event(event_id)
        if federated is not None and federated.room_id != room_id:
            federated = None
    if federated is None or federated.author_actor_id not in await _own_actor_ids(request, user):
        raise HTTPException(404, "That isn't one of your posts.")
    try:
        event = await request.app.state.synapse.get_event(federated.room_id, federated.event_id, as_user_id=_bot(request.app.state.config))
    except SynapseError as exc:
        raise HTTPException(404, "That post is gone from Matrix.") from exc
    by = _sent_as(request, user, event)
    if by is None:
        raise HTTPException(403, "That post can't be changed from here.")
    return federated, event, by


async def _current_content(request: Request, federated: FederatedEvent, event: dict[str, Any]) -> dict[str, Any]:
    """The post's content as it stands: its latest edit's, if any."""
    content = event.get("content") or {}
    try:
        edits = await request.app.state.synapse.get_relations(
            federated.room_id, federated.event_id, rel_type="m.replace", as_user_id=_bot(request.app.state.config)
        )
    except (SynapseError, httpx.HTTPError):
        edits = []
    edits = [e for e in edits if e.get("sender") == event.get("sender") and isinstance((e.get("content") or {}).get("m.new_content"), dict)]
    if edits:
        latest = max(edits, key=lambda e: e.get("origin_server_ts") or 0)
        content = latest["content"]["m.new_content"]
    return content


@router.post("/widget/api/post/own")
async def post_own(request: Request) -> JSONResponse:
    user = _session_user(request)
    federated, event, by = await _own_post(request, user, await _json(request))
    content = await _current_content(request, federated, event)
    media = {k: content[k] for k in ("msgtype", "url", "info", "filename") if k in content} if content.get("msgtype") in _MEDIA_MSGTYPES else None
    text = content.get("body") if isinstance(content.get("body"), str) else ""
    if media and not (isinstance(content.get("filename"), str) and content["filename"] != text):
        text = ""  # no caption: the body is the file's name
    # A quote or repost record (MSC4501) is edited from an MSC4501 client;
    # the words of a plain message or a reply, here.
    editable = content.get("msgtype") in ("m.text", "m.notice", *_MEDIA_MSGTYPES) and not any(
        k.startswith("org.matrix.msc4501.") for k in (event.get("content") or {})
    )
    out: dict[str, Any] = {
        "room_id": federated.room_id, "event_id": federated.event_id, "by": by, "body": text,
        "media": media, "editable": editable,
    }
    if text and content.get("format") == "org.matrix.custom.html" and isinstance(content.get("formatted_body"), str):
        out["formatted_body"] = content["formatted_body"]
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


def _bridge_sent(by: str) -> None:
    if by != "bridge":
        raise HTTPException(409, "You sent this one yourself: change it in Matrix.")


@router.post("/widget/api/post/edit")
async def post_edit(request: Request) -> JSONResponse:
    user = _session_user(request)
    body = await _json(request)
    federated, event, by = await _own_post(request, user, body)
    _bridge_sent(by)
    if isinstance(body.get("content"), dict) and isinstance(body["content"].get("media"), dict):
        raise HTTPException(400, "An edit can't change the attachment.")
    current = await _current_content(request, federated, event)
    words = (body.get("content") or {}).get("body") if isinstance(body.get("content"), dict) else None
    edited = _reply_content(body) if isinstance(words, str) and words.strip() else None
    if current.get("msgtype") in _MEDIA_MSGTYPES:
        new_content: dict[str, Any] = {k: current[k] for k in ("msgtype", "url", "info", "filename") if k in current}
        new_content.setdefault("filename", "attachment")
        new_content["body"] = edited["body"] if edited else new_content["filename"]
        for key in ("format", "formatted_body"):
            if edited and key in edited:
                new_content[key] = edited[key]
        new_content["m.mentions"] = (edited or {}).get("m.mentions", {})
    elif edited is None:
        raise HTTPException(400, "Write something first.")
    else:
        new_content = edited
    profile = (event.get("content") or {}).get(PER_MESSAGE_PROFILE_FIELD)
    if isinstance(profile, dict):
        new_content[PER_MESSAGE_PROFILE_FIELD] = profile
    fallback: dict[str, Any] = {k: v for k, v in new_content.items() if k != "m.mentions"}
    fallback["body"] = "* " + new_content["body"]
    if "formatted_body" in new_content:
        fallback["formatted_body"] = "* " + new_content["formatted_body"]
    fallback["m.new_content"] = new_content
    fallback["m.relates_to"] = {"rel_type": "m.replace", "event_id": federated.event_id}
    fallback["m.mentions"] = new_content.get("m.mentions", {})
    try:
        edit_id = await request.app.state.synapse.send_message_event(federated.room_id, fallback, as_user_id=_bot(request.app.state.config))
    except (SynapseError, httpx.HTTPError) as exc:
        raise HTTPException(502, "Couldn't edit the reply in Matrix.") from exc
    await maybe_federate_edit(request, {
        "type": "m.room.message", "sender": user, "room_id": federated.room_id,
        "event_id": edit_id, "content": fallback,
    }, carried_by_bot=True)
    return JSONResponse({"room_id": federated.room_id, "event_id": edit_id})


@router.post("/widget/api/post/delete")
async def post_delete(request: Request) -> JSONResponse:
    user = _session_user(request)
    federated, _event, by = await _own_post(request, user, await _json(request))
    _bridge_sent(by)
    repository = request.app.state.repository
    # The fediverse first: the bot's redaction, coming back from the
    # homeserver, would otherwise be what tells it.
    await maybe_federate_delete(request, {
        "type": "m.room.redaction", "sender": user, "room_id": federated.room_id,
        "redacts": federated.event_id, "content": {"redacts": federated.event_id},
    })
    try:
        redaction = await request.app.state.synapse.redact_event(federated.room_id, federated.event_id, as_user_id=_bot(request.app.state.config))
    except (SynapseError, httpx.HTTPError) as exc:
        raise HTTPException(502, "Deleted on the fediverse, but couldn't remove it from Matrix.") from exc
    await repository.mark_matrix_event_processed(redaction)
    return JSONResponse({"ok": True})
