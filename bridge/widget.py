"""A Matrix room widget for this bridge -- the same actions ``;follow``,
``;block``, ``;replace room``, etc. offer as chat commands, as a small
web UI any widget-capable Matrix client can embed in a room.

Authentication never trusts the widget's own URL parameters (a client
substitutes ``$matrix_user_id`` into the widget URL, but nothing stops a hand-crafted URL from claiming to be anyone) -- the
widget instead performs the standard Matrix Widget API "get_openid_token"
handshake with its host client, then this module verifies that token
against Synapse's own federation ``openid/userinfo`` endpoint
(``SynapseClient.verify_openid_token``) to get a real, server-vouched
``@user:server`` before establishing a session. Every ``/widget/api/*``
action endpoint below requires that session (``Authorization: Bearer
<session_id>``).

The widget is the same wherever it is opened, in a room or not. What is
about a room (backfilling it, replacing it, linking it) asks the user to
choose one, checks they are in it, and derives what it is from the bridge's
own repository -- never from anything the client-side JS asserts about
itself.

Every action reuses the exact same ``bridge.commands`` handler a chat
command would call (``_handle_follow``, ``_handle_block``, ...) -- same
validation, same room notices posted as user-facing feedback, same
dedup/rate-limit behavior. The widget itself only ever renders state and
triggers these; it holds no independent bridge logic of its own.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

from bridge import domains
from bridge.activitypub.sanitize import plain_text_to_note_html
from bridge.activitypub.urls import actor_url, media_url
from bridge.backstage_space import ensure_backstage_space
from bridge.bridge_settings import (
    SettingError,
    apply_override,
    apply_runtime_settings,
    clear_override,
    effective_config,
    known_settings,
    value_of,
)
from bridge.domain_bots import domain_bots
from bridge.ghosts import sync_bot_profile
from bridge.commands import (
    _ALLOW_RULE_TYPES,
    _bot_mxid,
    _COMMAND_PREFIX,
    configure_command_prefix,
    _handle_allow,
    _handle_backfill,
    _handle_banner,
    _handle_block,
    _handle_chat,
    _execute_delete_hosted_entity,
    _handle_create_channel,
    _handle_create_community,
    _handle_create_group,
    _handle_create_profile,
    _is_owner_or_admin_of_hosted_entity,
    _execute_leave_unfollowed,
    _handle_delete_profile,
    _handle_disallow,
    _handle_dm,
    _handle_follow,
    _handle_id,
    _handle_import,
    IMPORT_NEEDS_PROFILE,
    may_import,
    _handle_joinguild,
    _handle_link_profile,
    _handle_mute,
    _list_unfollowed_ghost_rooms,
    _rejoin_invite,
    _RoomListingUnreliable,
    _handle_replace_room,
    _handle_set,
    _handle_unblock,
    _handle_unfollow,
    _handle_unlink_profile,
    _handle_unmute,
    _is_matrix_admin,
    _parse_follows_export,
    _run_follows_import,
    _RUNNING_FOLLOWS_IMPORTS,
    widget_edit_video,
    widget_leave_guild,
    widget_list_guilds,
    widget_publish_video,
    widget_set_guild_invite_code,
    widget_unpublish_video,
)
from bridge.identity_settings import GENERAL_KEYS, NOTIFICATION_KEYS, apply_set, get_effective_settings
from bridge.identity_settings import known_settings as known_identity_settings
from bridge.notifications import notification_preference
from bridge.shadow_identity import default_actor_username, effective_identity_tier, homeserver_of, resolve_third_party_tier
from bridge.spaces import get_guild_invite_code, replace_user_space
from bridge.peertube import (
    COMMON_LANGUAGES,
    VIDEO_CATEGORIES,
    VIDEO_LICENCES,
    VIDEO_METADATA_STATE_TYPE,
    get_video_index,
)
from bridge.synapse_client import SynapseError
from bridge import widget_outsiders
from bridge.widget_answers import AnsweringRoute, asked_by, needs_room, room_in, rooms_of
from bridge.widget_limits import limit
from bridge.widget_ui import API_MIN, API_VERSION, Page, add_bundle_routes, build_page, font_response

logger = logging.getLogger(__name__)

# Reading, and signing in to instances, is for anyone who may open the widget.
_OPEN_TO_ALL = ("/widget/api/session", "/widget/api/browse/", "/widget/api/known/", "/widget/api/direct_login/")
# What a third party may do at shadow tier, as with the commands
# (bridge.commands); anything not named here takes a full grant.
_SHADOW_TIER = frozenset(f"/widget/api/{name}" for name in (
    "follow", "unfollow", "block", "unblock", "mute", "unmute", "import", "import_follows", "leave_unfollowed/execute",
    "rejoin_room", "identities/switch", "visibility", "general_settings", "notification_settings", "guilds/join", "guilds/leave",
))


async def _tier(request: Request, user: str) -> str | None:
    """What a third party has been granted, if anything."""
    if not request.app.state.config.bridge.third_party_access:
        return None
    return await resolve_third_party_tier(request.app.state.repository, mxid=user, homeserver=homeserver_of(user))


def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    return auth[len("bearer "):].strip() if auth.lower().startswith("bearer ") else ""


async def require_grant(request: Request) -> None:
    """Every action here is one a command does, so it is for whom the
    command is: a user of this homeserver, or a third party with a grant
    for it. Checked for all of them in one place, as the handlers they
    share don't check (``maybe_handle_command`` does, before them)."""
    path = request.url.path
    if request.method in ("GET", "HEAD", "OPTIONS") or path.startswith(_OPEN_TO_ALL):
        return
    entry = _sessions.get(_bearer(request))
    if entry is None:
        return  # refused by the route itself
    user, config = entry[0], request.app.state.config
    # Taking an identity down is always up to its owner.
    if homeserver_of(user) == config.synapse.server_name or path == "/widget/api/delete_profile":
        return
    tier = await _tier(request, user)
    if tier is None:
        raise HTTPException(403, f"This is only for users of {config.synapse.server_name}.")
    if tier != "full" and path not in _SHADOW_TIER:
        raise HTTPException(403, "Your access to this bridge doesn't include that.")


# About the room they name, which the user chose.
_ROOM_ACTIONS = frozenset(f"/widget/api/{name}" for name in (
    "replace_room", "backfill", "link_profile", "unlink_profile", "delete_profile",
))


async def require_room(request: Request) -> None:
    """Every room a request names has to be one the user is in: the bot
    answers there. None at all is fine, except for what is about one."""
    entry = _sessions.get(_bearer(request))
    if entry is None:
        return  # refused by whatever needs a session
    if _bearer(request) in _outsiders:
        widget_outsiders.check(request, entry[0])
    await needs_room(request, _ROOM_ACTIONS)
    for room_id in {room for room in await rooms_of(request) if room}:
        await _check_member(request, entry[0], room_id)


async def _check_member(request: Request, user: str, room_id: str) -> None:
    if room_in(room_id) != room_id:
        raise HTTPException(400, "That isn't a room.")
    config = request.app.state.config
    bot = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    try:
        member = await request.app.state.synapse.get_room_state(room_id, "m.room.member", user, as_user_id=bot)
    except SynapseError as exc:
        if exc.errcode not in ("M_FORBIDDEN", "M_NOT_FOUND"):
            raise HTTPException(503, "Couldn't check that you are in that room. Try again in a moment.") from exc
        member = {}  # the bot isn't there, or the user never was
    if (member or {}).get("membership") != "join":
        raise HTTPException(403, f"You and {bot} both need to be in that room.")


router = APIRouter(dependencies=[Depends(require_grant), Depends(require_room)], route_class=AnsweringRoute)

# -- sessions ---------------------------------------------------------------
#
# In-memory only (same tradeoff as InMemoryActorRepository/_RUNNING_BACKFILLS
# elsewhere): a restart just makes every open widget silently re-auth on its
# next action, which is a non-issue since the OpenID handshake is fast and
# invisible to the user. Never persisted -- there is no reason a widget
# session should outlive the process, and keeping it that way means a leaked
# session id is only ever useful for as long as this process has been up
# since the session was minted.
_SESSION_TTL_SECONDS = 3600
_sessions: dict[str, tuple[str, float]] = {}  # session_id -> (matrix_user_id, expires_at)


# Sessions of outsiders: users of other homeservers without a grant.
_outsiders: set[str] = set()


def _new_session(matrix_user_id: str, *, outsider: bool = False) -> str:
    now = time.monotonic()
    for old in [s for s, entry in _sessions.items() if entry[1] < now]:
        del _sessions[old]
    _outsiders.intersection_update(_sessions)
    if outsider and len(_outsiders) >= widget_outsiders.MAX_SESSIONS:
        raise HTTPException(429, "Too many users of other homeservers are signed in right now. Try again later.")
    session_id = secrets.token_urlsafe(32)
    if outsider:
        _outsiders.add(session_id)
    _sessions[session_id] = (matrix_user_id, time.monotonic() + _SESSION_TTL_SECONDS)
    return session_id


def _session_user(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HTTPException(401, "Missing session -- call /widget/api/session first.")
    session_id = auth[len("bearer "):].strip()
    entry = _sessions.get(session_id)
    if entry is None:
        raise HTTPException(401, "Session expired or unknown -- re-authenticate.")
    matrix_user_id, expires_at = entry
    if time.monotonic() > expires_at:
        del _sessions[session_id]
        raise HTTPException(401, "Session expired -- re-authenticate.")
    if session_id in _outsiders:
        widget_outsiders.check(request, matrix_user_id)
    limit(request, matrix_user_id)
    asked_by(matrix_user_id)
    return matrix_user_id


# -- auth --------------------------------------------------------------------


@router.post("/widget/api/session")
async def widget_session(request: Request) -> JSONResponse:
    body: dict[str, Any] = await request.json()
    access_token = body.get("access_token")
    matrix_server_name = body.get("matrix_server_name")
    if not access_token or not matrix_server_name:
        raise HTTPException(400, "access_token and matrix_server_name are required")

    config = request.app.state.config
    outsider = False
    if matrix_server_name == config.synapse.server_name:
        matrix_user_id = await request.app.state.synapse.verify_openid_token(access_token)
        if matrix_user_id is None or homeserver_of(matrix_user_id) != config.synapse.server_name:
            raise HTTPException(403, "Could not verify your identity with the homeserver.")
    elif config.bridge.widget_other_homeservers:
        matrix_user_id = await widget_outsiders.verify(request, matrix_server_name, access_token)
        outsider = await _tier(request, matrix_user_id) is None
    else:
        raise HTTPException(403, "This widget only works for accounts on this homeserver.")

    session_id = _new_session(matrix_user_id, outsider=outsider)
    return JSONResponse({
        "session_id": session_id, "matrix_user_id": matrix_user_id, "outsider": outsider,
        "api": API_VERSION, "api_min": API_MIN,
    })


async def _default_profile(request: Request, user: str) -> dict[str, Any]:
    """What ``;create profile`` would give the user, and whether they may:
    ``access`` is "eligible", "shadow" (a third party whose grant doesn't
    include a profile) or "none"."""
    config = request.app.state.config
    server = homeserver_of(user)
    third_party = server != config.synapse.server_name
    access = "eligible"
    if third_party:
        tier = await _tier(request, user)
        access = {"full": "eligible", "shadow": "shadow"}.get(tier or "", "none")
    localpart = user.lstrip("@").split(":", 1)[0]
    # Someone who can't have one here would have one on their own server.
    handle = (
        f"@{localpart}@{server}" if access == "none"
        else domains.handle(default_actor_username(user, is_third_party=third_party))
    )
    name = None
    if access != "none":  # no asking other homeservers for those who only browse
        try:
            name = (await request.app.state.synapse.get_profile(user)).get("displayname")
        except SynapseError:
            pass
    return {
        "access": access, "handle": handle, "display_name": name or localpart,
        "custom": access == "eligible" and config.bridge.custom_identities_enabled,
    }


# -- context -------------------------------------------------------------------


@router.get("/widget/api/context")
async def widget_context(request: Request) -> JSONResponse:
    matrix_user_id = _session_user(request)
    config = request.app.state.config
    repository = request.app.state.repository

    own_actor = await repository.get_local_actor_by_matrix_id(matrix_user_id)
    is_admin = _bearer(request) not in _outsiders and await _is_matrix_admin(request, matrix_user_id)

    return JSONResponse(
        {
            "matrix_user_id": matrix_user_id,
            "domain": domains.user_domain(matrix_user_id),
            "is_admin": is_admin,
            "has_profile": own_actor is not None,
            "can_import": await may_import(request, matrix_user_id),
            "profile": await _default_profile(request, matrix_user_id),
            "own_username": own_actor.username if own_actor else None,
            "backfill_default_count": config.bridge.backfill_default_count,
            "command_prefix": _COMMAND_PREFIX,
            "custom_identities_enabled": config.bridge.custom_identities_enabled,
            "peertube_channels_enabled": config.bridge.peertube_channels_enabled,
            "lemmy_community_hosting_enabled": config.bridge.lemmy_community_hosting_enabled,
            "groups_enabled": config.bridge.groups_enabled,
            # Admin-curated Browse-instance shortlist (bridge.default_timeline_domains) --
            # the Browse domain dropdown merges this with the user's own
            # locally-remembered instances (see renderHomeTimeline's own
            # domainSelect, which is the only consumer of this field).
            "default_timeline_domains": config.bridge.default_timeline_domains,
        },
        headers={"Cache-Control": "no-store"},
    )


async def _room_details(request: Request, matrix_user_id: str, room_id: str) -> dict[str, Any]:
    """What a room is to the bridge, for the actions there are for it."""
    repository = request.app.state.repository
    base = request.app.state.config.bridge.public_base_url
    own_actor = await repository.get_local_actor_by_matrix_id(matrix_user_id)
    room: dict[str, Any] = {"kind": "unmanaged"}

    profile_owner = await repository.get_profile_room_owner(room_id)
    remote_room = await repository.get_remote_actor_room_by_room_id(room_id)
    dm_actor_id = await repository.get_ghost_dm_room_actor_id(room_id)
    chat_actor_id = await repository.get_ghost_chat_room_actor_id(room_id)
    notification_owner = await repository.get_bot_dm_room_owner(room_id)

    if profile_owner is not None:
        is_owner = profile_owner == matrix_user_id
        owner_record = (
            own_actor if is_owner and own_actor is not None
            else await repository.get_local_actor_by_matrix_id(profile_owner)
        )
        owner_settings = (
            await get_effective_settings(repository, owner_record.username, "profile")
            if owner_record else {}
        )
        room = {
            "kind": "profile",
            "is_owner": is_owner,
            "owner_matrix_user_id": profile_owner,
            "username": owner_record.username if owner_record else None,
            "display_name": owner_record.display_name if owner_record else None,
            "hide_followers": owner_settings.get("hide_followers", False),
            "hide_following": owner_settings.get("hide_following", False),
            "public_url": actor_url(base, owner_record.username) if owner_record else None,
        }
    elif remote_room is not None:
        handle_domain = urlsplit(remote_room.actor_id).hostname or ""
        is_following = await repository.is_following(own_actor.username, remote_room.actor_id) if own_actor else False
        is_blocked = await repository.is_blocked(own_actor.username, remote_room.actor_id) if own_actor else False
        is_muted = await repository.is_muted(own_actor.username, remote_room.actor_id) if own_actor else False
        room = {
            "kind": "remote_actor",
            "actor_id": remote_room.actor_id,
            "display_name": remote_room.display_name,
            "handle_domain": handle_domain,
            "is_following": is_following,
            "is_blocked": is_blocked,
            "is_muted": is_muted,
        }
    elif dm_actor_id is not None:
        room = {"kind": "dm", "actor_id": dm_actor_id}
    elif chat_actor_id is not None:
        room = {"kind": "chat", "actor_id": chat_actor_id}
    elif notification_owner is not None:
        room = {"kind": "notifications", "is_owner": notification_owner == matrix_user_id}
    return room


async def _room_label(request: Request, actor_id: str) -> str:
    """The handle of a remote actor, as far as it is known."""
    ghost = await request.app.state.repository.get_ghost_profile(actor_id)
    return (ghost.handle if ghost else None) or f"@{actor_id.rstrip('/').rsplit('/', 1)[-1]}@{urlsplit(actor_id).hostname}"


@router.get("/widget/api/rooms")
async def widget_rooms(request: Request) -> JSONResponse:
    """The bridged rooms the user can choose from, for what is about one.
    Whether they are in it is checked once it is chosen."""
    matrix_user_id = _session_user(request)
    repository = request.app.state.repository
    rooms: list[dict[str, str]] = []
    followed: dict[str, None] = {}
    for actor in await repository.list_local_actors_by_matrix_id(matrix_user_id):
        if actor.room_id:
            rooms.append({"room_id": actor.room_id, "name": domains.handle(actor.username), "kind": "Your profile"})
        followed.update(dict.fromkeys(await repository.list_following(actor.username)))
    notifications = await repository.get_bot_dm_room(matrix_user_id)
    if notifications:
        rooms.append({"room_id": notifications, "name": "Notifications", "kind": "Notifications"})
    for kind, room_ids, actor_of in (
        ("Direct message", await repository.list_ghost_dm_rooms_for_user(matrix_user_id), repository.get_ghost_dm_room_actor_id),
        ("Chat", await repository.list_ghost_chat_rooms_for_user(matrix_user_id), repository.get_ghost_chat_room_actor_id),
    ):
        for room_id in room_ids:
            actor_id = await actor_of(room_id)
            if actor_id:
                rooms.append({"room_id": room_id, "name": await _room_label(request, actor_id), "kind": kind})
    for actor_id in followed:
        remote = await repository.get_remote_actor_room(actor_id)
        if remote is not None:
            label = await _room_label(request, actor_id)
            name = f"{remote.display_name} ({label})" if remote.display_name else label
            rooms.append({"room_id": remote.room_id, "name": name, "kind": "Account you follow"})
    return JSONResponse({"rooms": rooms}, headers={"Cache-Control": "no-store"})


@router.get("/widget/api/room")
async def widget_room(request: Request, room: str) -> JSONResponse:
    """A room the user chose, by its ID, address or a link to it."""
    matrix_user_id = _session_user(request)
    synapse = request.app.state.synapse
    room_id = room_in(room)
    if room_id is None:
        raise HTTPException(400, "That isn't a room's ID, address or link.")
    if room_id.startswith("#"):
        try:
            room_id = str(await synapse.resolve_room_alias(room_id))
        except SynapseError as exc:
            raise HTTPException(404, "There is no room with that address.") from exc
    await _check_member(request, matrix_user_id, room_id)
    try:
        named = await synapse.get_room_state(room_id, "m.room.name", as_user_id=_bot_mxid(request.app.state.config))
    except SynapseError:
        named = None
    details = await _room_details(request, matrix_user_id, room_id)
    return JSONResponse(
        {**details, "room_id": room_id, "name": str((named or {}).get("name") or "") or details.get("display_name") or room_id},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/widget/api/following")
async def widget_following(request: Request) -> JSONResponse:
    matrix_user_id = _session_user(request)
    repository = request.app.state.repository
    own_actor = await repository.get_local_actor_by_matrix_id(matrix_user_id)
    if own_actor is None:
        return JSONResponse({"following": []}, headers={"Cache-Control": "no-store"})
    entries = []
    for actor_id in await repository.list_following(own_actor.username):
        remote_room = await repository.get_remote_actor_room(actor_id)
        ghost_profile = await repository.get_ghost_profile(actor_id)
        # A WebFinger-resolvable "@user@domain" handle, never the raw
        # actor_id URL -- _handle_unfollow's `handle` argument always goes
        # through resolve_remote_actor_id (WebFinger), which expects
        # exactly this shape, not a URL. Falls back to deriving one from
        # the actor_id itself (same convention used when a Remote User
        # Room is first created) if this actor's ghost profile was never
        # synced for some reason.
        handle = (ghost_profile.handle if ghost_profile else None) or (
            f"@{actor_id.rstrip('/').rsplit('/', 1)[-1]}@{urlsplit(actor_id).hostname}"
        )
        entries.append(
            {
                "actor_id": actor_id,
                "handle": handle,
                "display_name": remote_room.display_name if remote_room else None,
                "room_id": remote_room.room_id if remote_room else None,
            }
        )
    return JSONResponse({"following": entries}, headers={"Cache-Control": "no-store"})


@router.get("/widget/api/identities")
async def widget_identities(request: Request) -> JSONResponse:
    """Every ActivityPub identity the session's Matrix user owns, and which
    one is Active -- the widget's own equivalent of ``;id list``, global
    (not room-scoped) same as the command itself. Works, and lists exactly
    one entry, even for an account that's never touched
    ``custom_identities_enabled`` at all."""
    matrix_user_id = _session_user(request)
    repository = request.app.state.repository
    identities = await repository.list_local_actors_by_matrix_id(matrix_user_id)
    active = await repository.get_active_local_actor(matrix_user_id)
    active_username = active.username if active is not None else None
    entries = [
        {
            "username": a.username,
            "display_name": a.display_name,
            "handle": domains.handle(a.username),
            "is_active": a.username == active_username,
        }
        for a in identities
    ]
    return JSONResponse({"identities": entries}, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/identities/switch")
async def widget_identities_switch(request: Request) -> JSONResponse:
    body = await request.json()
    username = body.get("username", "")
    if not isinstance(username, str) or not username:
        raise HTTPException(400, "username is required")
    # _handle_id doesn't use room_id for anything but posting its own
    # confirmation notice -- any room this session's widget happens to be
    # in works; it's never consulted to resolve WHICH identity, unlike
    # _handle_set below.
    return await _dispatch(request, "", _handle_id, argument=username)


@router.get("/widget/api/identities/settings")
async def widget_identity_settings(request: Request, username: str) -> JSONResponse:
    """One identity's own profile-level settings + public info, keyed by
    username rather than room -- the Identity tab isn't tied to any one
    Profile Room the way the Home tab's room-kind view is."""
    matrix_user_id = _session_user(request)
    repository = request.app.state.repository
    config = request.app.state.config
    actor = await repository.get_local_actor(username)
    if actor is None or actor.matrix_user_id != matrix_user_id:
        raise HTTPException(404, "No such identity on this account")
    settings = await get_effective_settings(repository, actor.username, "profile")
    followers = await repository.list_followers(actor.username)
    following = await repository.list_following(actor.username)
    return JSONResponse(
        {
            "username": actor.username,
            "display_name": actor.display_name,
            # actor.summary is stored as plain text (the Profile Room's
            # topic, verbatim) -- the real AP actor document only ever
            # gets an HTML version of it via plain_text_to_note_html at
            # serve time (see bridge.note_mirroring's own actor-building
            # code), never pre-rendered into the stored field itself.
            # Reuse that exact conversion here so the widget's bio
            # rendering matches what a remote viewer actually sees.
            "summary": plain_text_to_note_html(actor.summary) if actor.summary else actor.summary,
            "handle": domains.handle(actor.username),
            "actor_id": actor_url(config.bridge.public_base_url, actor.username),
            "icon_url": actor.icon_url,
            "banner_url": actor.banner_url,
            "public_url": actor_url(config.bridge.public_base_url, actor.username),
            "room_id": actor.room_id,
            "followers_count": len(followers),
            "following_count": len(following),
            "hide_followers": settings.get("hide_followers", False),
            "hide_following": settings.get("hide_following", False),
            "discoverable": settings.get("discoverable", True),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/widget/api/leave_unfollowed/preview")
async def widget_leave_unfollowed_preview(request: Request) -> JSONResponse:
    """Read-only half of ";leave unfollowed"'s two-step confirm flow --
    the widget shows this list itself and gets its own explicit confirm
    click, so it calls _execute_leave_unfollowed directly below rather
    than going through _handle_leave_unfollowed's chat-reply-based
    "confirm" mechanic, which the widget has no way to satisfy."""
    matrix_user_id = _session_user(request)
    repository = request.app.state.repository
    identities = await repository.list_local_actors_by_matrix_id(matrix_user_id)
    if not identities:
        return JSONResponse({"rooms": [], "unreliable": False}, headers={"Cache-Control": "no-store"})
    try:
        unfollowed = await _list_unfollowed_ghost_rooms(
            request, sender=matrix_user_id, usernames=[i.username for i in identities]
        )
    except _RoomListingUnreliable as exc:
        # str(exc) is _RoomListingUnreliable's own str(SynapseError) --
        # "Synapse error <status> <errcode>: <error>" -- safe to show
        # directly (no secrets, just the homeserver's own error shape) and
        # genuinely useful: distinguishes "the bridge's Synapse admin token
        # is stale/invalid" from a transient network blip, which "try again
        # shortly" alone can't (confirmed live 2026-10-24: a stale
        # synapse.admin_token produced exactly this generic message with no
        # way to tell what was actually wrong).
        return JSONResponse(
            {"rooms": [], "unreliable": True, "reason": str(exc)}, headers={"Cache-Control": "no-store"}
        )
    return JSONResponse(
        {"rooms": [{"handle": handle} for _room_id, _actor_id, handle in unfollowed], "unreliable": False},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/widget/api/leave_unfollowed/execute")
async def widget_leave_unfollowed_execute(request: Request) -> JSONResponse:
    return await _dispatch(request, "", _execute_leave_unfollowed)


_RECOVERY_ROOM_KINDS = ("profile", "notifications", "space")


async def _resolve_recovery_room_id(request: Request, *, matrix_user_id: str, kind: str) -> str | None:
    """The room id for one of the three Room-recovery row kinds, always
    re-resolved server-side (never trusted from the client) -- shared by
    widget_recovery_rooms (status) and widget_rejoin_room (the actual
    invite) so they can never disagree about which room a row means.
    "profile" is the CURRENTLY ACTIVE identity's Profile Room specifically
    (not every identity's, unlike ";rejoin profile"/the old blanket
    "Rejoin my rooms" button this replaces) -- it's shown per-identity in
    the widget, so its Rejoin button should only ever touch that one row's
    room. "notifications"/"space" are account-wide, same as the bot DM
    room and Fediverse space always have been."""
    repository = request.app.state.repository
    if kind == "profile":
        active = await repository.get_active_local_actor(matrix_user_id)
        return active.room_id if active is not None else None
    if kind == "notifications":
        return await repository.get_bot_dm_room(matrix_user_id)
    if kind == "space":
        return await repository.get_user_space(matrix_user_id)
    raise HTTPException(400, "Unknown room kind")


@router.get("/widget/api/recovery_rooms")
async def widget_recovery_rooms(request: Request) -> JSONResponse:
    """Status (room id + open/rejoin/not_created) for the three bridge-
    managed rooms tied to this account -- the ACTIVE identity's Profile
    Room, the account-wide Notifications (bot DM) room, and the account-
    wide Fediverse Space -- backing the Settings tab's Room recovery
    section. "Currently in it" is checked live via a joined_members call
    (the bot is always a member of all three once created, so this never
    needs the Synapse Admin API the way a bridge-wide room sweep would)
    rather than trusted from any bridge bookkeeping, since the whole point
    of this panel is recovering from exactly the kind of state where
    bookkeeping and reality have diverged (a force-leave, a bad knock
    rule, ...)."""
    matrix_user_id = _session_user(request)
    synapse = request.app.state.synapse
    bot_mxid = _bot_mxid(request.app.state.config)

    async def status_for(kind: str) -> dict:
        room_id = await _resolve_recovery_room_id(request, matrix_user_id=matrix_user_id, kind=kind)
        if room_id is None:
            return {"room_id": None, "status": "not_created"}
        try:
            members = await synapse.get_joined_members(room_id, as_user_id=bot_mxid)
        except SynapseError:
            # Recorded, but couldn't confirm live membership right now
            # (room gone, transient error, ...) -- treat the same as "not
            # currently in it" rather than failing the whole panel; a
            # Rejoin click's own error will surface anything genuinely
            # wrong.
            return {"room_id": room_id, "status": "rejoin"}
        return {"room_id": room_id, "status": "open" if matrix_user_id in members else "rejoin"}

    out = {kind: await status_for(kind) for kind in _RECOVERY_ROOM_KINDS}
    active = await request.app.state.repository.get_active_local_actor(matrix_user_id)
    if active is not None:
        out["profile"]["identity"] = domains.handle(active.username)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/rejoin_room")
async def widget_rejoin_room(request: Request) -> JSONResponse:
    """Re-invite the session's own Matrix user into exactly one of the
    three Room-recovery rows' rooms -- the per-row "Rejoin" button.
    Never targets anyone but the caller (no `[@other]` support here) --
    that admin-only escape hatch stays chat-only, same scoping decision
    as the rest of this widget's recovery tools."""
    matrix_user_id = _session_user(request)
    body = await request.json()
    kind = body.get("kind", "")
    target_room_id = await _resolve_recovery_room_id(request, matrix_user_id=matrix_user_id, kind=kind)
    if target_room_id is None:
        raise HTTPException(404, "That room hasn't been created yet")
    try:
        await _rejoin_invite(
            request, room_id="", target_room_id=target_room_id,
            target_mxid=matrix_user_id, as_user_id=_bot_mxid(request.app.state.config),
        )
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver rejected that action -- try again.") from exc
    return JSONResponse({"ok": True})


async def _replace_space(request: Request, user: str) -> JSONResponse:
    try:
        new_space = await replace_user_space(request, matrix_user_id=user)
    except LookupError as exc:
        raise HTTPException(404, "There is no space to replace yet.") from exc
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver rejected that action -- try again.") from exc
    return JSONResponse({"ok": True, "room_id": new_space})


@router.post("/widget/api/replace_space")
async def widget_replace_space(request: Request) -> JSONResponse:
    """Replace the session user's own Fediverse space (see
    ``replace_user_space``). The page asks first: a space has no timeline
    for the bot to ask in."""
    return await _replace_space(request, _session_user(request))


@router.post("/widget/api/admin/replace_space")
async def widget_admin_replace_space(request: Request) -> JSONResponse:
    """Replace someone's Fediverse space, for an admin. Same admin-gating
    pattern as ``widget_admin_grants``."""
    matrix_user_id = _session_user(request)
    if not await _is_matrix_admin(request, matrix_user_id):
        raise HTTPException(403, "Only a Matrix server admin can do this.")
    body = await request.json()
    user = body.get("user")
    if not isinstance(user, str) or not user.startswith("@"):
        raise HTTPException(400, "Whose space?")
    return await _replace_space(request, user)


@router.get("/widget/api/guilds")
async def widget_guilds(request: Request) -> JSONResponse:
    matrix_user_id = _session_user(request)
    guilds = await widget_list_guilds(request, matrix_user_id=matrix_user_id)
    is_admin = await _is_matrix_admin(request, matrix_user_id)
    return JSONResponse({"guilds": guilds, "is_admin": is_admin}, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/guilds/join")
async def widget_guilds_join(request: Request) -> JSONResponse:
    body = await request.json()
    code = (body.get("code") or "").strip()
    domain = (body.get("domain") or "").strip()
    if not code or not domain:
        raise HTTPException(400, "Both a code and a domain are required")
    return await _dispatch(
        request, "", _handle_joinguild, argument=f"{code}@{domain}",
    )


@router.post("/widget/api/guilds/leave")
async def widget_guilds_leave(request: Request) -> JSONResponse:
    matrix_user_id = _session_user(request)
    body = await request.json()
    guild_actor_id = (body.get("guild_actor_id") or "").strip()
    if not guild_actor_id:
        raise HTTPException(400, "guild_actor_id is required")
    try:
        ok, message = await widget_leave_guild(request, matrix_user_id=matrix_user_id, guild_actor_id=guild_actor_id)
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver rejected that action -- try again.") from exc
    return JSONResponse({"ok": ok, "message": message}, headers={"Cache-Control": "no-store"})


@router.get("/widget/api/guilds/invite_code")
async def widget_guild_invite_code(request: Request, guild_actor_id: str) -> JSONResponse:
    """Admin-only, same gate as setting one -- the code itself isn't
    secret to EVERY member (Shoot's own invite codes are deliberately
    shareable, that's the point), but surfacing "here's the stored code"
    as a widget read is still scoped to admins only, matching
    ``;refresh guild invite``'s own write-side gate, rather than
    inventing a separate, looser read policy for the exact same data."""
    matrix_user_id = _session_user(request)
    if not await _is_matrix_admin(request, matrix_user_id):
        raise HTTPException(403, "Only a Matrix server admin can view a guild's stored invite code.")
    repository = request.app.state.repository
    space_room_id = await repository.get_guild_space(guild_actor_id)
    if space_room_id is None:
        return JSONResponse({"code": None, "domain": None}, headers={"Cache-Control": "no-store"})
    stored = await get_guild_invite_code(request, space_room_id)
    code, domain = stored if stored is not None else (None, None)
    return JSONResponse({"code": code, "domain": domain}, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/guilds/invite_code")
async def widget_guild_set_invite_code(request: Request) -> JSONResponse:
    matrix_user_id = _session_user(request)
    body = await request.json()
    guild_actor_id = (body.get("guild_actor_id") or "").strip()
    code = (body.get("code") or "").strip()
    domain = (body.get("domain") or "").strip()
    if not guild_actor_id or not code or not domain:
        raise HTTPException(400, "guild_actor_id, code, and domain are all required")
    ok, message = await widget_set_guild_invite_code(
        request, matrix_user_id=matrix_user_id, guild_actor_id=guild_actor_id, code=code, domain=domain,
    )
    return JSONResponse({"ok": ok, "message": message}, headers={"Cache-Control": "no-store"})


@router.get("/widget/api/admin/grants")
async def widget_admin_grants(request: Request) -> JSONResponse:
    """Every current third-party access grant -- the widget's own
    equivalent of ``;allowed``, read directly from the repository (same
    ``widget_following``-style pattern) rather than parsing a chat notice.
    Admin-gated here too, not just client-side by hiding the tab -- same
    defense in depth every other admin-only widget read/action already
    has via the handler it calls, since nothing stops a crafted request
    straight at this endpoint."""
    matrix_user_id = _session_user(request)
    if not await _is_matrix_admin(request, matrix_user_id):
        raise HTTPException(403, "Only a Matrix server admin can view third-party access grants.")
    repository = request.app.state.repository
    config = request.app.state.config
    grants = await repository.list_third_party_allows()
    return JSONResponse(
        {
            "third_party_access": config.bridge.third_party_access,
            # What a grant's "domain" may be, the primary one first.
            "domains": domains.all_domains(),
            "grants": [
                {
                    "rule_type": g.rule_type, "value": g.value, "tier": g.tier,
                    "granted_by": g.granted_by, "granted_at": g.granted_at,
                    "domain": g.domain,
                }
                for g in grants
            ],
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/widget/api/admin/allow")
async def widget_admin_allow(request: Request) -> JSONResponse:
    body = await request.json()
    rule_type = body.get("rule_type", "")
    value = body.get("value", "")
    tier = body.get("tier", "")
    domain = body.get("domain", "")
    if rule_type not in _ALLOW_RULE_TYPES or not isinstance(value, str) or not value.strip():
        raise HTTPException(400, f"rule_type must be one of {_ALLOW_RULE_TYPES} and value is required")
    argument = f"{rule_type} {value.strip()}"
    if isinstance(tier, str) and tier.strip():
        argument += f" {tier.strip()}"
    # Optional: which of the bridge's domains their new identities go on
    # (checked by _handle_allow like the command's "domain <d>").
    if isinstance(domain, str) and domain.strip():
        argument += f" domain {domain.strip().split()[0]}"
    return await _dispatch(request, "", _handle_allow, argument=argument)


@router.post("/widget/api/admin/disallow")
async def widget_admin_disallow(request: Request) -> JSONResponse:
    body = await request.json()
    rule_type = body.get("rule_type", "")
    value = body.get("value", "")
    if rule_type not in _ALLOW_RULE_TYPES or not isinstance(value, str) or not value.strip():
        raise HTTPException(400, f"rule_type must be one of {_ALLOW_RULE_TYPES} and value is required")
    return await _dispatch(request, "", _handle_disallow, argument=f"{rule_type} {value.strip()}")


@router.get("/widget/api/admin/identities")
async def widget_admin_identities(request: Request) -> JSONResponse:
    """Every ActivityPub identity this bridge hosts -- Profiles (full or
    shadow), PeerTube Channels, hosted Lemmy Communities, hosted Groups --
    for the Admin page's Identities view. Never serializes
    ``public_key_pem``/``private_key_pem``, even though the records this
    reads from carry them; this endpoint is admin-gated, not
    secret-safe-by-design, so the private keys are simply never put on the
    wire here at all. Same admin-gating pattern as ``widget_admin_grants``."""
    matrix_user_id = _session_user(request)
    if not await _is_matrix_admin(request, matrix_user_id):
        raise HTTPException(403, "Only a Matrix server admin can view bridge identities.")
    repository = request.app.state.repository

    actors = await repository.list_all_local_actors()
    channels = await repository.list_all_peertube_channels()
    communities = await repository.list_all_lemmy_communities()
    groups = await repository.list_all_groups()
    # Resolves a channel/community/group's owner_username (another local
    # identity's username) back to the real matrix_user_id it belongs to,
    # from the actors list already fetched above -- no extra DB round trip.
    owner_matrix_id_by_username = {a.username: a.matrix_user_id for a in actors}

    identities: list[dict] = []
    for a in actors:
        identities.append({
            "username": a.username,
            "kind": "profile",
            "display_name": a.display_name,
            "handle": domains.handle(a.username, at=False),
            "owner_matrix_id": a.matrix_user_id,
            "room_id": a.room_id,
            "tier": await effective_identity_tier(request, a),
            "is_third_party": a.is_third_party,
        })
    for kind, records in (("channel", channels), ("community", communities), ("group", groups)):
        for r in records:
            identities.append({
                "username": r.username,
                "kind": kind,
                "display_name": r.display_name,
                "handle": domains.handle(r.username, at=False),
                "owner_matrix_id": owner_matrix_id_by_username.get(r.owner_username) or f"(owner: {r.owner_username})",
                "room_id": r.room_id,
                "tier": None,
                "is_third_party": False,
            })
    return JSONResponse({"identities": identities}, headers={"Cache-Control": "no-store"})


@router.get("/widget/api/admin/rooms")
async def widget_admin_rooms(request: Request) -> JSONResponse:
    """Every Matrix room this bridge has mapped to something
    ActivityPub-side -- for the Admin page's Rooms view. Combines each
    identity's own room (Profile/Channel/Community/Group, reusing the
    same four bridge-wide identity lists ``widget_admin_identities`` uses)
    with everything ``ActorRepository.list_all_mapped_rooms`` covers (DM,
    Chat, Remote User Room, Guild Space, Personal Space, mirrored
    Lemmy/Group/Shoot rooms, Notifications) into one flat list. Same
    admin-gating pattern as ``widget_admin_grants``."""
    matrix_user_id = _session_user(request)
    if not await _is_matrix_admin(request, matrix_user_id):
        raise HTTPException(403, "Only a Matrix server admin can view bridge-mapped rooms.")
    repository = request.app.state.repository

    actors = await repository.list_all_local_actors()
    channels = await repository.list_all_peertube_channels()
    communities = await repository.list_all_lemmy_communities()
    groups = await repository.list_all_groups()
    mapped = await repository.list_all_mapped_rooms()
    owner_matrix_id_by_username = {a.username: a.matrix_user_id for a in actors}

    rooms: list[dict] = []
    for a in actors:
        if not a.room_id:
            continue
        rooms.append({
            "room_id": a.room_id, "kind": "Profile",
            "maps_to": domains.handle(a.username, at=False), "owner_matrix_id": a.matrix_user_id,
        })
    for kind_label, records in (
        ("Channel (PeerTube)", channels), ("Community (hosted)", communities), ("Group (hosted)", groups),
    ):
        for r in records:
            if not r.room_id:
                continue
            rooms.append({
                "room_id": r.room_id, "kind": kind_label, "maps_to": domains.handle(r.username, at=False),
                "owner_matrix_id": owner_matrix_id_by_username.get(r.owner_username) or f"(owner: {r.owner_username})",
            })
    for m in mapped:
        rooms.append({
            "room_id": m.room_id, "kind": m.kind, "maps_to": m.maps_to, "owner_matrix_id": m.owner_matrix_id,
        })
    return JSONResponse({"rooms": rooms}, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/admin/room_invite")
async def widget_admin_room_invite(request: Request) -> JSONResponse:
    """Invite the calling admin into one of the bridge's rooms (``room``,
    not ``room_id``: they aren't in it yet), so they can act on it there.
    Same admin-gating pattern as ``widget_admin_grants``."""
    matrix_user_id = _session_user(request)
    if not await _is_matrix_admin(request, matrix_user_id):
        raise HTTPException(403, "Only a Matrix server admin can do this.")
    body = await request.json()
    room_id = room_in(str(body.get("room") or ""))
    if room_id is None or not room_id.startswith("!"):
        raise HTTPException(400, "That isn't a room ID.")
    try:
        await _rejoin_invite(
            request, room_id="", target_room_id=room_id,
            target_mxid=matrix_user_id, as_user_id=_bot_mxid(request.app.state.config),
        )
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver rejected that action -- try again.") from exc
    return JSONResponse({"ok": True})


@router.get("/widget/api/admin/backstage_space")
async def widget_admin_backstage_space(request: Request) -> JSONResponse:
    """The bridge's single backstage space (see ``bridge.backstage_space``)
    for the Admin page's Rooms view, its room ID (created on first call if
    the feature is enabled and it doesn't exist yet) plus whether
    ``bridge.backstage_space_enabled`` is currently on. Same admin-gating
    pattern as ``widget_admin_grants``."""
    matrix_user_id = _session_user(request)
    if not await _is_matrix_admin(request, matrix_user_id):
        raise HTTPException(403, "Only a Matrix server admin can view the backstage space.")
    config = request.app.state.config
    repository = request.app.state.repository
    room_id = (
        await ensure_backstage_space(request.app.state.synapse, repository, config)
        if config.bridge.backstage_space_enabled
        else await repository.get_backstage_space()
    )
    return JSONResponse(
        {"enabled": config.bridge.backstage_space_enabled, "room_id": room_id},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/widget/api/admin/backstage_space/invite")
async def widget_admin_backstage_space_invite(request: Request) -> JSONResponse:
    """Invite the calling admin into the backstage space, on request only,
    never done automatically, since membership there grants direct join
    access to every room that trusts the space, not just visibility into
    it (the widget's own button spells that consequence out before calling
    this). Same admin-gating pattern as ``widget_admin_grants``."""
    matrix_user_id = _session_user(request)
    if not await _is_matrix_admin(request, matrix_user_id):
        raise HTTPException(403, "Only a Matrix server admin can do this.")
    config = request.app.state.config
    repository = request.app.state.repository
    synapse = request.app.state.synapse
    room_id = await ensure_backstage_space(synapse, repository, config)
    if room_id is None:
        raise HTTPException(409, "The backstage space doesn't exist yet, enable bridge.backstage_space_enabled first.")
    try:
        await synapse.invite_user(room_id, matrix_user_id, as_user_id=_bot_mxid(config))
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver rejected that invite, try again.") from exc
    return JSONResponse({"ok": True, "room_id": room_id})


async def _refresh_effective_config(request: Request) -> None:
    """Rebuild ``app.state.config`` from ``app.state.base_config`` plus
    whatever's now stored, after a settings mutation. Also re-applies the
    handful of settings that otherwise only ever take effect at startup
    (not just re-read live off ``app.state.config`` like everything
    else): ``bridge.command_prefix`` (a module-level global in
    ``bridge.commands``) and the bot's own Matrix profile
    (``appservice.bot_display_name``/``bot_avatar_mxc``, see
    ``bridge.ghosts.sync_bot_profile`` -- same call ``bridge.server``'s
    own startup makes, safe to repeat any time either field changes)."""
    config = request.app.state.config = await effective_config(request.app.state.base_config, request.app.state.repository)
    configure_command_prefix(config.bridge.command_prefix)
    apply_runtime_settings(request.app.state, config)
    await sync_bot_profile(
        request.app.state.synapse,
        server_name=config.synapse.server_name,
        localpart=config.appservice.bot_localpart,
        display_name=config.appservice.bot_display_name,
        avatar_mxc=config.appservice.bot_avatar_mxc,
    )
    for entry in domain_bots(config).values():
        await sync_bot_profile(
            request.app.state.synapse,
            server_name=entry.matrix_server_name,
            localpart=config.appservice.bot_localpart,
            display_name=config.appservice.bot_display_name,
            avatar_mxc=config.appservice.bot_avatar_mxc,
        )


@router.get("/widget/api/admin/settings")
async def widget_admin_settings(request: Request) -> JSONResponse:
    """Every registered bridge-wide setting (see ``bridge.bridge_settings``)
    -- for the Admin page's Settings view, which doubles as live
    documentation of every setting this bridge has, not just the ones it
    can change from here. A ``sensitive`` setting's value is never put on
    the wire by this route, at all, regardless of its ``editable`` state.
    Same admin-gating pattern as ``widget_admin_grants``."""
    matrix_user_id = _session_user(request)
    if not await _is_matrix_admin(request, matrix_user_id):
        raise HTTPException(403, "Only a Matrix server admin can view bridge settings.")
    repository = request.app.state.repository
    base_config = request.app.state.base_config
    config = request.app.state.config
    overrides_enabled = base_config.bridge.allow_db_setting_overrides
    stored = await repository.get_bridge_settings() if overrides_enabled else {}

    settings = [
        {
            "key": definition.key,
            "section": definition.section,
            "label": definition.label,
            "description": definition.description,
            "type": definition.value_type,
            "enum_choices": list(definition.enum_choices) if definition.enum_choices else None,
            # Forced false deployment-wide, regardless of the registry's own
            # value, while the lockdown switch is off -- see overrides_enabled.
            "editable": definition.editable and overrides_enabled,
            "sensitive": definition.sensitive,
            "source": "database" if definition.key in stored else "config",
            "value": None if definition.sensitive else value_of(config, definition),
        }
        for definition in known_settings()
    ]
    return JSONResponse(
        {"settings": settings, "overrides_enabled": overrides_enabled},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/widget/api/admin/settings/{key}")
async def widget_admin_set_setting(request: Request, key: str) -> JSONResponse:
    """Store one setting override. Same admin-gating pattern as
    ``widget_admin_grants``; the lockdown check below runs before any
    key lookup, so turning ``bridge.allow_db_setting_overrides`` off
    rejects every key uniformly, not just the ones it would otherwise
    recognize."""
    matrix_user_id = _session_user(request)
    if not await _is_matrix_admin(request, matrix_user_id):
        raise HTTPException(403, "Only a Matrix server admin can change bridge settings.")
    if not request.app.state.base_config.bridge.allow_db_setting_overrides:
        raise HTTPException(
            400,
            "Database setting overrides are disabled -- set bridge.allow_db_setting_overrides: "
            "true in config.yaml to re-enable this.",
        )
    body = await request.json()
    try:
        value = await apply_override(request.app.state.repository, key, body.get("value"))
    except SettingError as exc:
        raise HTTPException(400, str(exc)) from exc
    await _refresh_effective_config(request)
    logger.info("Bridge setting %r set to %r by %s.", key, value, matrix_user_id)
    return JSONResponse({"key": key, "value": value, "source": "database"})


@router.post("/widget/api/admin/settings/{key}/reset")
async def widget_admin_reset_setting(request: Request, key: str) -> JSONResponse:
    """Clear one stored override, reverting ``key`` to its config.yaml
    value. Same gating/lockdown-check pattern as ``widget_admin_set_setting``."""
    matrix_user_id = _session_user(request)
    if not await _is_matrix_admin(request, matrix_user_id):
        raise HTTPException(403, "Only a Matrix server admin can change bridge settings.")
    if not request.app.state.base_config.bridge.allow_db_setting_overrides:
        raise HTTPException(
            400,
            "Database setting overrides are disabled -- set bridge.allow_db_setting_overrides: "
            "true in config.yaml to re-enable this.",
        )
    try:
        await clear_override(request.app.state.repository, key)
    except SettingError as exc:
        raise HTTPException(400, str(exc)) from exc
    await _refresh_effective_config(request)
    logger.info("Bridge setting %r reset to its config.yaml value by %s.", key, matrix_user_id)
    definition = next(d for d in known_settings() if d.key == key)
    return JSONResponse({"key": key, "value": value_of(request.app.state.config, definition), "source": "config"})


# -- actions -------------------------------------------------------------------
#
# Every action below reuses its chat-command counterpart verbatim (same
# validation, same room notice as user-facing feedback) and just returns
# {"ok": true} unconditionally -- the widget re-fetches /widget/api/context
# right after to reflect whatever actually happened, and shows what the bot
# would have said (bridge.widget_answers).


async def _dispatch(request: Request, room_id: str, handler, /, **kwargs) -> JSONResponse:
    matrix_user_id = _session_user(request)
    try:
        await handler(request, sender=matrix_user_id, room_id=room_id, **kwargs)
    except SynapseError as exc:
        logger.warning("Widget action failed in %s: %s", room_id, exc, exc_info=True)
        raise HTTPException(502, "The homeserver rejected that action -- try again.") from exc
    except _RoomListingUnreliable as exc:
        # Same underlying failure widget_leave_unfollowed_preview surfaces
        # with a reason string -- this is the EXECUTE side (e.g. the admin
        # API went stale again in the gap between a successful Preview and
        # clicking Confirm), which would otherwise propagate as a raw,
        # unexplained 500 instead of a clean error naming the real cause.
        logger.warning("Widget action's room listing was unreliable: %s", exc, exc_info=True)
        raise HTTPException(502, f"Couldn't reliably list your rooms: {exc}") from exc
    return JSONResponse({"ok": True})


@router.post("/widget/api/follow")
async def widget_follow(request: Request) -> JSONResponse:
    body = await request.json()
    return await _dispatch(
        request, "", _handle_follow, handle=body.get("handle", ""), content={},
    )


@router.post("/widget/api/unfollow")
async def widget_unfollow(request: Request) -> JSONResponse:
    body = await request.json()
    return await _dispatch(
        request, "", _handle_unfollow, handle=body.get("handle", ""), content={},
    )


@router.post("/widget/api/block")
async def widget_block(request: Request) -> JSONResponse:
    body = await request.json()
    return await _dispatch(
        request, "", _handle_block, handle=body.get("handle", ""), content={},
    )


@router.post("/widget/api/unblock")
async def widget_unblock(request: Request) -> JSONResponse:
    body = await request.json()
    return await _dispatch(
        request, "", _handle_unblock, handle=body.get("handle", ""), content={},
    )


@router.post("/widget/api/mute")
async def widget_mute(request: Request) -> JSONResponse:
    body = await request.json()
    return await _dispatch(
        request, "", _handle_mute, handle=body.get("handle", ""), content={},
    )


@router.post("/widget/api/unmute")
async def widget_unmute(request: Request) -> JSONResponse:
    body = await request.json()
    return await _dispatch(
        request, "", _handle_unmute, handle=body.get("handle", ""), content={},
    )


@router.post("/widget/api/dm")
async def widget_dm(request: Request) -> JSONResponse:
    body = await request.json()
    return await _dispatch(
        request, "", _handle_dm, handle=body.get("handle", ""), content={},
    )


@router.post("/widget/api/chat")
async def widget_chat(request: Request) -> JSONResponse:
    body = await request.json()
    return await _dispatch(
        request, "", _handle_chat, handle=body.get("handle", ""), content={},
    )


@router.post("/widget/api/import")
async def widget_import(request: Request) -> JSONResponse:
    """``_handle_import`` itself only ever posts a matrix.to link into a
    Matrix room notice -- it has no return value for an API caller. A
    Browse-tab post card needs the resulting room/event id immediately
    (to flip its own "Imported" badge into a working matrix.to link
    without waiting for a full context/timeline reload), so look it up
    the same way the timeline's own already-imported badging does
    (``_mark_imported`` in ``bridge/widget_browse.py``): by AP object id,
    which for a browsed post is exactly the ``uri`` the card was built
    from and passes back here unchanged as ``url``."""
    body = await request.json()
    url = body.get("url", "")
    if not isinstance(url, str) or not url:
        raise HTTPException(400, "url is required")
    matrix_user_id = _session_user(request)
    if not await may_import(request, matrix_user_id):
        raise HTTPException(403, IMPORT_NEEDS_PROFILE)
    try:
        await _handle_import(request, sender=matrix_user_id, room_id="", url=url)
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver rejected that action -- try again.") from exc
    repository = request.app.state.repository
    federated = await repository.get_federated_event_by_ap_object(url)
    return JSONResponse({
        "ok": True,
        "room_id": federated.room_id if federated is not None else None,
        "event_id": federated.event_id if federated is not None else None,
    })


@router.post("/widget/api/replace_room")
async def widget_replace_room(request: Request) -> JSONResponse:
    body = await request.json()
    return await _dispatch(request, body["room_id"], _handle_replace_room)


@router.post("/widget/api/backfill")
async def widget_backfill(request: Request) -> JSONResponse:
    body = await request.json()
    count = body.get("count")
    argument = str(int(count)) if isinstance(count, (int, float)) and count else ""
    return await _dispatch(
        request, body["room_id"], _handle_backfill, argument=argument, content={},
    )


@router.post("/widget/api/create_profile")
async def widget_create_profile(request: Request) -> JSONResponse:
    """Creates a brand-new identity -- the bare form (no ``custom_id``)
    for a first-ever profile, or an additional one when
    ``custom_identities_enabled``. ``_handle_create_profile`` only uses a
    room for its own notice, so it is given none.

    Bespoke, not the generic ``_dispatch`` (which always returns
    ``{"ok": true}`` and leaves failure reasons in a room notice) --
    ``_handle_create_profile`` now returns ``(ok, message)`` specifically
    so the widget's own "create identity" page (see its own comment) can
    show the REAL rejection reason (reserved name, already taken, a real
    Matrix user's own name, ...) inline, since it has nowhere else to
    surface a room notice from."""
    body = await request.json()
    custom_id = (body.get("custom_id") or "").strip()
    matrix_user_id = _session_user(request)
    try:
        ok, message = await _handle_create_profile(
            request, sender=matrix_user_id, room_id="", custom_id=custom_id,
        )
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver rejected that action -- try again.") from exc
    return JSONResponse({"ok": ok, "message": message})


@router.post("/widget/api/link_profile")
async def widget_link_profile(request: Request) -> JSONResponse:
    body = await request.json()
    return await _dispatch(request, body["room_id"], _handle_link_profile)


@router.post("/widget/api/unlink_profile")
async def widget_unlink_profile(request: Request) -> JSONResponse:
    body = await request.json()
    return await _dispatch(request, body["room_id"], _handle_unlink_profile)


@router.post("/widget/api/delete_profile")
async def widget_delete_profile(request: Request) -> JSONResponse:
    body = await request.json()
    return await _dispatch(request, body["room_id"], _handle_delete_profile)


# -- Publish tab: PeerTube channels + Lemmy communities -----------------------
#
# Create + list only -- publish/unpublish/edit a video/post and
# replace-video all require replying to an already-uploaded Matrix media
# event INSIDE the channel/community's own room (_handle_publish etc. take
# a Matrix `content` dict, not a free-form argument), which needs a real
# Matrix media upload the widget has no access token to drive itself. Those
# stay "manage in the room" -- see the channel/community's own room_id,
# surfaced below for a plain matrix.to deep link.


def _build_create_argument(identifier: str, as_identity: str, display_name: str) -> str:
    parts = [identifier]
    if as_identity:
        parts += ["as", as_identity]
    if display_name:
        parts.append(display_name)
    return " ".join(parts)


@router.get("/widget/api/video_options")
async def widget_video_options(request: Request) -> JSONResponse:
    """Static reference data for the Publish-video form's dropdowns --
    the exact same name strings ``;publish``/``;edit``'s own ``resolve_category``/
    ``resolve_licence`` accept as the raw ``category``/``license`` field
    value, so a widget-published video validates identically to a chat-
    command-published one. No language list -- see ``COMMON_LANGUAGES``'s
    own docstring for why that one stays a free-text ISO code input with
    just a placeholder hint instead of a dropdown that can't name every
    valid value anyway."""
    _session_user(request)
    return JSONResponse(
        {
            "categories": list(VIDEO_CATEGORIES.values()),
            "licences": list(VIDEO_LICENCES.values()),
            "common_languages": [{"code": k, "name": v} for k, v in COMMON_LANGUAGES.items()],
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/widget/api/channels")
async def widget_channels(request: Request) -> JSONResponse:
    matrix_user_id = _session_user(request)
    config = request.app.state.config
    if not config.bridge.peertube_channels_enabled:
        return JSONResponse({"enabled": False, "channels": []}, headers={"Cache-Control": "no-store"})
    repository = request.app.state.repository
    identities = await repository.list_local_actors_by_matrix_id(matrix_user_id)
    channels = [
        {
            "username": channel.username,
            "display_name": channel.display_name,
            "owner_username": channel.owner_username,
            "room_id": channel.room_id,
            "icon_url": channel.icon_url,
            "banner_url": channel.banner_url,
            "handle": domains.handle(channel.username, at=False),
        }
        for identity in identities
        for channel in await repository.list_peertube_channels_by_owner(identity.username)
    ]
    return JSONResponse({"enabled": True, "channels": channels}, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/channels/create")
async def widget_create_channel(request: Request) -> JSONResponse:
    body = await request.json()
    channel_id = (body.get("id") or "").strip()
    if not channel_id:
        raise HTTPException(400, "id is required")
    argument = _build_create_argument(
        channel_id, (body.get("as_identity") or "").strip(), (body.get("display_name") or "").strip()
    )
    return await _dispatch(request, "", _handle_create_channel, argument=argument)


@router.get("/widget/api/channels/{username}")
async def widget_channel_detail(request: Request, username: str) -> JSONResponse:
    """A single channel's own page -- avatar/name/summary plus whether the
    calling user is its owner (gates the management controls the page
    itself renders; this bridge double-checks ownership server-side again
    on every actual write below regardless, the same way every other
    owner-gated widget action already does)."""
    matrix_user_id = _session_user(request)
    config = request.app.state.config
    repository = request.app.state.repository
    channel = await repository.get_peertube_channel(username)
    if channel is None:
        raise HTTPException(404, "No such channel.")
    base = config.bridge.public_base_url
    owner = await repository.get_local_actor(channel.owner_username)
    return JSONResponse(
        {
            "username": channel.username,
            "display_name": channel.display_name,
            "handle": domains.handle(channel.username, at=False),
            "summary": channel.summary,
            "icon_url": channel.icon_url,
            "banner_url": channel.banner_url,
            "room_id": channel.room_id,
            "owner_username": channel.owner_username,
            "is_owner": owner is not None and owner.matrix_user_id == matrix_user_id,
            "public_url": actor_url(base, channel.username),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/widget/api/channels/{username}/videos")
async def widget_channel_videos(request: Request, username: str) -> JSONResponse:
    """Video tiles for a channel's own page -- reads the SAME
    ``VIDEO_INDEX_STATE_TYPE``/``VIDEO_METADATA_STATE_TYPE`` room state
    ``;publish``/``;edit`` themselves already maintain (``bridge.peertube.
    get_video_index``), no separate tracking of its own. ``ap_object_id``
    is reconstructed deterministically from each video's own id shape
    (``_handle_publish``'s own ``video_id`` format), not stored again here,
    so a lookup against ``federated_events`` can resolve the matrix room/
    event a tile's "View in room"/management actions need."""
    _session_user(request)
    config = request.app.state.config
    repository = request.app.state.repository
    synapse = request.app.state.synapse
    channel = await repository.get_peertube_channel(username)
    if channel is None:
        raise HTTPException(404, "No such channel.")
    base = config.bridge.public_base_url
    video_ids = await get_video_index(synapse, room_id=channel.room_id)
    videos = []
    for local_video_id in video_ids:
        try:
            meta = await synapse.get_room_state(channel.room_id, VIDEO_METADATA_STATE_TYPE, local_video_id)
        except SynapseError:
            continue
        ap_object_id = f"{actor_url(base, channel.username)}/videos/{local_video_id}"
        federated = await repository.get_federated_event_by_ap_object(ap_object_id)
        thumbnail_mxc = meta.get("thumbnail_mxc")
        videos.append({
            "id": local_video_id,
            "name": meta.get("name") or "(untitled)",
            "thumbnail_url": media_url(base, thumbnail_mxc) if thumbnail_mxc else None,
            "published": meta.get("published"),
            "tags": meta.get("tags") or [],
            "sensitive": bool(meta.get("sensitive")),
            "description": meta.get("description") or "",
            "category": meta.get("category") or "",
            "license": meta.get("license") or "",
            "language": meta.get("language") or "",
            "comments_enabled": bool(meta.get("commentsEnabled", True)),
            "matrix_room_id": federated.room_id if federated else None,
            "matrix_event_id": federated.event_id if federated else None,
        })
    videos.sort(key=lambda v: v.get("published") or "", reverse=True)
    return JSONResponse({"videos": videos}, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/channels/{username}/upload_video")
async def widget_upload_video(request: Request, username: str) -> JSONResponse:
    """Raw video bytes straight from the widget's own ``<input
    type=file>`` -- same shape as ``widget_upload_banner``, uploaded as
    the bot (the AS token can never upload "as" an arbitrary real human
    user), returning the resulting ``mxc://`` for the caller to then pass
    to ``/widget/api/channels/{username}/publish``. Ownership isn't
    checked here (uploading media commits nothing on its own); ``publish``
    below re-checks it before doing anything real."""
    _session_user(request)
    config = request.app.state.config
    data = await request.body()
    if not data:
        raise HTTPException(400, "No video data received")
    content_type = request.headers.get("content-type") or "video/mp4"
    try:
        mxc = await request.app.state.synapse.upload_media(
            data, content_type, f"{username}-video", as_user_id=_bot_mxid(config),
        )
    except SynapseError as exc:
        raise HTTPException(502, "Could not upload that video to the homeserver.") from exc
    return JSONResponse(
        {"mxc": mxc, "mimetype": content_type, "size": len(data)}, headers={"Cache-Control": "no-store"}
    )


@router.post("/widget/api/channels/{username}/upload_thumbnail")
async def widget_upload_thumbnail(request: Request, username: str) -> JSONResponse:
    """Same shape as ``widget_upload_video`` right above, for a video's
    thumbnail image instead -- either one the user picked by hand, or one
    the widget generated itself client-side from a frame of the video
    (see ``extractVideoThumbnail``), uploaded here exactly the same way
    either way. The resulting ``mxc://`` goes in ``thumbnail_mxc`` on
    ``/widget/api/channels/{username}/publish``, which
    ``_handle_publish`` already reads as a first-class thumbnail source
    (``info.get(\"thumbnail_url\")``) -- nothing new needed on that end,
    publishing from the widget just never had a way to set it before."""
    _session_user(request)
    config = request.app.state.config
    data = await request.body()
    if not data:
        raise HTTPException(400, "No image data received")
    content_type = request.headers.get("content-type") or "image/jpeg"
    try:
        mxc = await request.app.state.synapse.upload_media(
            data, content_type, f"{username}-thumbnail", as_user_id=_bot_mxid(config),
        )
    except SynapseError as exc:
        raise HTTPException(502, "Could not upload that thumbnail to the homeserver.") from exc
    return JSONResponse({"mxc": mxc}, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/channels/{username}/publish")
async def widget_channel_publish(request: Request, username: str) -> JSONResponse:
    matrix_user_id = _session_user(request)
    body = await request.json()
    mxc = (body.get("mxc") or "").strip()
    if not mxc.startswith("mxc://"):
        raise HTTPException(400, "mxc must be a mxc:// URI -- upload a video or paste one first")
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "name is required")
    try:
        ok, message = await widget_publish_video(
            request,
            matrix_user_id=matrix_user_id,
            channel_username=username,
            mxc=mxc,
            filename=(body.get("filename") or "").strip(),
            mimetype=(body.get("mimetype") or "").strip(),
            size=body.get("size") if isinstance(body.get("size"), int) else None,
            name=name,
            category=(body.get("category") or "").strip(),
            licence=(body.get("license") or "").strip(),
            language=(body.get("language") or "").strip(),
            tags=(body.get("tags") or "").strip(),
            sensitive=bool(body.get("sensitive")),
            comments_enabled=body.get("comments_enabled", True) is not False,
            description=(body.get("description") or "").strip(),
            thumbnail_mxc=(body.get("thumbnail_mxc") or "").strip(),
            duration_ms=body.get("duration_ms") if isinstance(body.get("duration_ms"), (int, float)) else None,
            width=body.get("width") if isinstance(body.get("width"), (int, float)) else None,
            height=body.get("height") if isinstance(body.get("height"), (int, float)) else None,
        )
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver rejected that action -- try again.") from exc
    return JSONResponse({"ok": ok, "message": message}, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/channels/{username}/videos/{video_id}/edit")
async def widget_channel_edit_video(request: Request, username: str, video_id: str) -> JSONResponse:
    matrix_user_id = _session_user(request)
    body = await request.json()
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "name is required")
    try:
        ok, message = await widget_edit_video(
            request,
            matrix_user_id=matrix_user_id,
            channel_username=username,
            local_video_id=video_id,
            name=name,
            category=(body.get("category") or "").strip(),
            licence=(body.get("license") or "").strip(),
            language=(body.get("language") or "").strip(),
            tags=(body.get("tags") or "").strip(),
            sensitive=bool(body.get("sensitive")),
            comments_enabled=body.get("comments_enabled", True) is not False,
            description=(body.get("description") or "").strip(),
            thumbnail_mxc=(body.get("thumbnail_mxc") or "").strip(),
        )
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver rejected that action -- try again.") from exc
    return JSONResponse({"ok": ok, "message": message}, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/channels/{username}/videos/{video_id}/unpublish")
async def widget_channel_unpublish_video(request: Request, username: str, video_id: str) -> JSONResponse:
    matrix_user_id = _session_user(request)
    try:
        ok, message = await widget_unpublish_video(
            request, matrix_user_id=matrix_user_id, channel_username=username, local_video_id=video_id,
        )
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver rejected that action -- try again.") from exc
    return JSONResponse({"ok": ok, "message": message}, headers={"Cache-Control": "no-store"})


@router.get("/widget/api/communities")
async def widget_communities(request: Request) -> JSONResponse:
    matrix_user_id = _session_user(request)
    config = request.app.state.config
    if not config.bridge.lemmy_community_hosting_enabled:
        return JSONResponse({"enabled": False, "communities": []}, headers={"Cache-Control": "no-store"})
    repository = request.app.state.repository
    identities = await repository.list_local_actors_by_matrix_id(matrix_user_id)
    communities = [
        {
            "username": community.username,
            "display_name": community.display_name,
            "owner_username": community.owner_username,
            "room_id": community.room_id,
            "icon_url": community.icon_url,
            "banner_url": community.banner_url,
            "handle": domains.handle(community.username, at=False),
        }
        for identity in identities
        for community in await repository.list_lemmy_communities_by_owner(identity.username)
    ]
    return JSONResponse({"enabled": True, "communities": communities}, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/communities/create")
async def widget_create_community(request: Request) -> JSONResponse:
    body = await request.json()
    community_id = (body.get("id") or "").strip()
    if not community_id:
        raise HTTPException(400, "id is required")
    argument = _build_create_argument(
        community_id, (body.get("as_identity") or "").strip(), (body.get("display_name") or "").strip()
    )
    return await _dispatch(request, "", _handle_create_community, argument=argument)


@router.get("/widget/api/communities/{username}")
async def widget_community_detail(request: Request, username: str) -> JSONResponse:
    matrix_user_id = _session_user(request)
    config = request.app.state.config
    repository = request.app.state.repository
    community = await repository.get_lemmy_community(username)
    if community is None:
        raise HTTPException(404, "No such community.")
    base = config.bridge.public_base_url
    owner = await repository.get_local_actor(community.owner_username)
    return JSONResponse(
        {
            "username": community.username,
            "display_name": community.display_name,
            "handle": domains.handle(community.username, at=False),
            "summary": community.summary,
            "icon_url": community.icon_url,
            "banner_url": community.banner_url,
            "room_id": community.room_id,
            "owner_username": community.owner_username,
            "is_owner": owner is not None and owner.matrix_user_id == matrix_user_id,
            "moderator_count": len(community.moderator_actor_ids),
            "public_url": actor_url(base, community.username),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/widget/api/groups")
async def widget_groups(request: Request) -> JSONResponse:
    """Lists BOTH groups this account hosts (own identities' own
    ``;create group``/``;link group`` rooms) and groups it follows/mirrors
    (resolved the same way ``;follow`` discovers one -- any of this
    account's ``following`` rows that happen to be a ``GroupRoom``, see
    ``bridge.group_bridge.ensure_group_room``) -- unlike Channels/
    Communities (hosted-only today), "join a remote group" is a
    first-class part of this feature, see the "Join a group" modal."""
    matrix_user_id = _session_user(request)
    config = request.app.state.config
    repository = request.app.state.repository
    identities = await repository.list_local_actors_by_matrix_id(matrix_user_id)

    hosted = []
    if config.bridge.groups_enabled:
        hosted = [
            {
                "username": group.username, "display_name": group.display_name,
                "owner_username": group.owner_username, "room_id": group.room_id,
                "icon_url": group.icon_url, "banner_url": group.banner_url, "handle": domains.handle(group.username, at=False),
                "kind": "hosted",
            }
            for identity in identities
            for group in await repository.list_groups_by_owner(identity.username)
        ]

    followed = []
    if config.bridge.groups_enabled:
        seen: set[str] = set()
        for identity in identities:
            for actor_id in await repository.list_following(identity.username):
                if actor_id in seen:
                    continue
                group_room = await repository.get_group_room(actor_id)
                if group_room is None:
                    continue
                seen.add(actor_id)
                remote_username = group_room.display_name or actor_id.rstrip("/").rsplit("/", 1)[-1]
                domain = urlsplit(actor_id).hostname or ""
                followed.append({
                    "username": None, "display_name": group_room.display_name,
                    "owner_username": None, "room_id": group_room.room_id,
                    "icon_url": group_room.icon_url, "banner_url": group_room.banner_url, "handle": f"{remote_username}@{domain}" if domain else remote_username,
                    "kind": "followed",
                })

    return JSONResponse(
        {
            "enabled": config.bridge.groups_enabled,
            "groups": hosted + followed,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/widget/api/groups/create")
async def widget_create_group(request: Request) -> JSONResponse:
    body = await request.json()
    group_id = (body.get("id") or "").strip()
    if not group_id:
        raise HTTPException(400, "id is required")
    argument = _build_create_argument(
        group_id, (body.get("as_identity") or "").strip(), (body.get("display_name") or "").strip()
    )
    return await _dispatch(request, "", _handle_create_group, argument=argument)


@router.get("/widget/api/groups/{username}")
async def widget_group_detail(request: Request, username: str) -> JSONResponse:
    matrix_user_id = _session_user(request)
    config = request.app.state.config
    repository = request.app.state.repository
    group = await repository.get_group(username)
    if group is None:
        raise HTTPException(404, "No such group.")
    base = config.bridge.public_base_url
    owner = await repository.get_local_actor(group.owner_username)
    return JSONResponse(
        {
            "username": group.username,
            "display_name": group.display_name,
            "handle": domains.handle(group.username, at=False),
            "summary": group.summary,
            "icon_url": group.icon_url,
            "banner_url": group.banner_url,
            "room_id": group.room_id,
            "owner_username": group.owner_username,
            "is_owner": owner is not None and owner.matrix_user_id == matrix_user_id,
            "public_url": actor_url(base, group.username),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/widget/api/groups/{username}/delete")
async def widget_delete_group(request: Request, username: str) -> JSONResponse:
    """Unlike ;delete profile's own widget shortcut (which just re-sends
    the chat warning, still needing a "confirm" reply in the room), this
    goes straight to the real, irreversible deletion -- the widget's own
    modal (see openDeleteGroupModal) IS the confirmation step here, so
    there's nothing left to confirm afterward. Permission (owner-or-admin)
    is re-verified fresh inside _execute_delete_hosted_entity regardless
    of what the frontend already decided to show a Delete button for."""
    matrix_user_id = _session_user(request)
    repository = request.app.state.repository
    group = await repository.get_group(username)
    if group is None:
        raise HTTPException(404, "No such group.")
    if not await _is_owner_or_admin_of_hosted_entity(request, entity=group, sender=matrix_user_id):
        raise HTTPException(403, "You don't own that group, and you're not a bridge admin.")
    await _execute_delete_hosted_entity(
        request, sender=matrix_user_id, room_id=group.room_id, username=username, kind="group",
    )
    return JSONResponse({"ok": True})


@router.post("/widget/api/banner")
async def widget_banner(request: Request) -> JSONResponse:
    body = await request.json()
    mxc = body.get("mxc", "")
    if not isinstance(mxc, str) or not mxc.startswith("mxc://"):
        raise HTTPException(400, "mxc must be a mxc:// URI")
    return await _dispatch(request, body["room_id"], _handle_banner, argument=mxc)


@router.post("/widget/api/upload_banner")
async def widget_upload_banner(request: Request, room_id: str) -> JSONResponse:
    """Like ``/widget/api/banner``, but takes the raw image bytes directly
    (the widget's own ``<input type=file>``) instead of requiring the user
    to already have an ``mxc://`` URI in hand -- the bot's own account
    uploads it (``upload_media``'s ``as_user_id=bot_mxid``; the AS token
    can impersonate the bot but not an arbitrary local human, so it can
    never upload "as" the profile owner) and ``_handle_banner`` doesn't
    care who uploaded the underlying media, only that the URI resolves."""
    matrix_user_id = _session_user(request)
    config = request.app.state.config
    data = await request.body()
    if not data:
        raise HTTPException(400, "No image data received")
    content_type = request.headers.get("content-type") or "application/octet-stream"
    try:
        mxc = await request.app.state.synapse.upload_media(
            data, content_type, "banner", as_user_id=_bot_mxid(config),
        )
    except SynapseError as exc:
        raise HTTPException(502, "Could not upload that image to the homeserver.") from exc
    try:
        await _handle_banner(request, sender=matrix_user_id, room_id=room_id, argument=mxc)
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver rejected that action -- try again.") from exc
    return JSONResponse({"ok": True})


@router.post("/widget/api/import_follows")
async def widget_import_follows(request: Request) -> JSONResponse:
    """Like ``;import follows``, minus the "must be a reply to an
    already-uploaded file" mechanic -- a widget can just hand over the raw
    file bytes directly, so there's no need to fake a Matrix reply chain
    to satisfy that requirement."""
    matrix_user_id = _session_user(request)
    repository = request.app.state.repository
    actor_record = await repository.get_local_actor_by_matrix_id(matrix_user_id)
    if actor_record is None:
        raise HTTPException(400, "You need a linked profile before importing follows.")
    data = await request.body()
    handles = _parse_follows_export(data.decode("utf-8", errors="replace"))
    if not handles:
        raise HTTPException(
            400,
            "That file doesn't look like a follows export -- expected one @user@instance.org "
            'handle per line (Pleroma/Akkoma), or a CSV with an "Account address" column (Mastodon).',
        )
    task = asyncio.get_running_loop().create_task(
        _run_follows_import(
            request, sender=matrix_user_id, room_id="", actor_record=actor_record, handles=handles,
        )
    )
    _RUNNING_FOLLOWS_IMPORTS.add(task)
    task.add_done_callback(_RUNNING_FOLLOWS_IMPORTS.discard)
    return JSONResponse({"ok": True, "count": len(handles)})


@router.post("/widget/api/visibility")
async def widget_visibility(request: Request) -> JSONResponse:
    # Reuses _handle_set, the exact same handler ";set hide_followers on"
    # dispatches to. See this module's own docstring on why every widget
    # action goes through bridge.commands's real handlers rather than
    # talking to the repository directly.
    #
    # _handle_set resolves WHICH identity from room context alone (see
    # _resolve_owned_identity in bridge.commands) -- it has no explicit
    # selector argument the way _handle_id does. For a multi-identity
    # account the Identity tab isn't bound to any one identity's own room,
    # so an optional `username` here is resolved to THAT identity's own
    # Profile Room and used as the dispatch room_id instead of the widget's
    # embedding room -- a legitimate use of the exact same room-ownership
    # check _resolve_owned_identity already does, not a workaround of it.
    body = await request.json()
    which = body.get("which")
    target_room_id = ""
    username = body.get("username")
    if username:
        repository = request.app.state.repository
        identity = await repository.get_local_actor(username)
        if identity is not None and identity.room_id:
            target_room_id = identity.room_id
    if which == "discoverable":
        value = "on" if body.get("value") else "off"
        return await _dispatch(request, target_room_id, _handle_set, argument=f"discoverable {value}")
    if which not in ("followers", "following"):
        raise HTTPException(400, "which must be 'followers', 'following', or 'discoverable'")
    key = "hide_followers" if which == "followers" else "hide_following"
    value = "on" if body.get("hidden") else "off"
    return await _dispatch(request, target_room_id, _handle_set, argument=f"{key} {value}")


# -- notification settings ------------------------------------------------------


@router.get("/widget/api/general_settings")
async def widget_general_settings(request: Request) -> JSONResponse:
    """The Settings > General tab's preferences, as the Notifications tab's."""
    return await _preferences(request, GENERAL_KEYS)


@router.post("/widget/api/general_settings")
async def widget_set_general_setting(request: Request) -> JSONResponse:
    return await _set_preference(request, GENERAL_KEYS)


@router.get("/widget/api/notification_settings")
async def widget_notification_settings(request: Request) -> JSONResponse:
    """The Settings > Notifications tab: each notification preference
    (``bridge.identity_settings``, read from the main identity as the bot
    reads them), with its label, description and value."""
    return await _preferences(request, NOTIFICATION_KEYS)


async def _preferences(request: Request, keys: tuple[str, ...]) -> JSONResponse:
    matrix_user_id = _session_user(request)
    repository = request.app.state.repository
    definitions = {d.key: d for d in known_identity_settings("profile")}
    settings = [
        {
            "key": key, "label": definitions[key].label, "description": definitions[key].description,
            "value": await notification_preference(repository, matrix_user_id, key),
        }
        for key in keys
    ]
    has_identity = await repository.get_active_local_actor(matrix_user_id) is not None
    return JSONResponse({"settings": settings, "has_identity": has_identity}, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/notification_settings")
async def widget_set_notification_setting(request: Request) -> JSONResponse:
    """Turn one notification preference on or off (``{"key", "value"}``),
    on the main identity, as ``;set`` does from the Notifications room."""
    return await _set_preference(request, NOTIFICATION_KEYS)


async def _set_preference(request: Request, keys: tuple[str, ...]) -> JSONResponse:
    matrix_user_id = _session_user(request)
    body = await request.json()
    key = body.get("key") if isinstance(body, dict) else None
    if key not in keys:
        raise HTTPException(400, "Unknown setting")
    repository = request.app.state.repository
    active = await repository.get_active_local_actor(matrix_user_id)
    if active is None:
        raise HTTPException(404, "You don't have a fediverse profile yet.")
    message = await apply_set(repository, active.username, "profile", key, "on" if body.get("value") else "off")
    return JSONResponse({"ok": True, "message": message})


# -- icon ----------------------------------------------------------------------


_AVATAR_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp", "image/avif")


@router.get("/widget/api/my_avatar")
async def my_avatar(request: Request) -> Response:
    """The user's Matrix avatar, for the page to show what their profile
    would look like."""
    user = _session_user(request)
    synapse = request.app.state.synapse
    try:
        mxc = str((await synapse.get_profile(user)).get("avatar_url") or "")
        server, _, media_id = mxc.removeprefix("mxc://").partition("/")
        download = await synapse.download_media(server, media_id) if mxc.startswith("mxc://") and media_id and "/" not in media_id else None
    except SynapseError:
        download = None
    if download is None or download.content_type.split(";", 1)[0].strip().lower() not in _AVATAR_TYPES:
        raise HTTPException(404, "No avatar")
    return Response(download.content, media_type=download.content_type, headers={
        "Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff",
    })


@router.get("/widget/icon")
async def widget_icon(request: Request) -> Response:
    """The bridge bot's own avatar, proxied so it can be used as the
    widget's favicon -- ``config.appservice.bot_avatar_mxc`` points at
    Synapse's internal ``base_url`` (often ``http://localhost:8008``),
    unreachable from a browser loading this page directly, so it has to
    be fetched server-side and streamed back rather than linked to
    directly."""
    config = request.app.state.config
    avatar_mxc = config.appservice.bot_avatar_mxc
    if not avatar_mxc or not avatar_mxc.startswith("mxc://"):
        raise HTTPException(404, "No bot avatar configured")
    server_name, _, media_id = avatar_mxc.removeprefix("mxc://").partition("/")
    try:
        download = await request.app.state.synapse.download_media(server_name, media_id)
    except SynapseError as exc:
        raise HTTPException(502, "Could not fetch the bot's avatar") from exc
    return Response(content=download.content, media_type=download.content_type)


@router.get("/widget/font/{name}")
async def widget_font(name: str) -> FileResponse:
    return font_response(name)


# -- the widget page itself ----------------------------------------------------


@router.get("/widget")
async def widget_page() -> HTMLResponse:
    return _PAGE.response()


@router.get("/widget/page/{name}")
async def widget_file(request: Request, name: str) -> Response:
    """The page's styles and script."""
    return _PAGE.file_response(request, name)


_PAGE = Page(build_page(r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Fediverse</title>
<link rel="icon" href="/widget/icon">
<style>
/*UI_CSS*/
  /* ActivityPub: Haven's green. */
  :root { --accent: #007a61; --accent-hover: #006b52; --accent-pressed: #005c45; --accent-subtle: #e3f7ed; --accent-line: #98e1c1; }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) { --accent: #129a78; --accent-hover: #17ac84; --accent-pressed: #1fc090; --accent-subtle: #002e1b; --accent-line: #003d29; }
  }
  :root[data-theme="dark"] { --accent: #129a78; --accent-hover: #17ac84; --accent-pressed: #1fc090; --accent-subtle: #002e1b; --accent-line: #003d29; }

  /* -- PeerTube video tiles -- */
  .video-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: 16px; }
  .video-tile { border: 1px solid var(--line); border-radius: 12px; overflow: hidden; display: flex; flex-direction: column; }
  .video-tile-thumb { position: relative; aspect-ratio: 16/9; background: var(--line); color: var(--text-3); display: flex; align-items: center; justify-content: center; }
  .video-tile-thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .video-tile-thumb > .icon { width: 32px; height: 32px; }
  .video-tile-badge { position: absolute; top: 8px; right: 8px; background: rgba(0,0,0,.65); color: #fff; font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: 999px; }
  .video-tile-info { padding: 12px; display: flex; flex-direction: column; gap: 4px; flex: 1; }
  .video-tile-info .name { font-weight: 600; overflow-wrap: anywhere; }
  .video-tile-info .meta { font-size: 13px; color: var(--text-2); }
  .video-tile-info a { font-size: 13px; }
  .video-tile-info .row { margin: auto 0 0; padding-top: 8px; }
</style>
</head>
<body>
  <div id="shell">
    <nav id="sidebar"><div id="sidebar-nav"></div></nav>
    <main id="content"><div id="app"></div></main>
  </div>
  <div id="toast" class="toast" role="status"></div>
  <button id="scroll-top-btn" class="round-btn scroll-top-btn" type="button" title="Scroll to top" aria-label="Scroll to top"></button>
  <button id="mobile-menu-btn" class="round-btn mobile-menu-btn" type="button" title="Menu" aria-label="Menu"></button>

<script>
(function () {
  "use strict";
  const params = new URLSearchParams(location.search);
  const widgetId = params.get("widgetId") || "";
  const theme = params.get("theme") || "";
  if (theme.indexOf("dark") !== -1) document.documentElement.setAttribute("data-theme", "dark");
  else if (theme.indexOf("light") !== -1) document.documentElement.setAttribute("data-theme", "light");

/*UI_JS*/

/*DIRECT_JS*/

  // -- Matrix Widget API (postMessage) -- minimal hand-rolled client.
  // Every bridge action still goes through our own backend API
  // (authenticated via the verified OpenID identity), never through a
  // widget room read/write capability -- the one capability this widget
  // DOES request, MSC2931 navigate, only ever lets the host jump to a
  // matrix.to link on the user's behalf (see matrixToUrl's click
  // handling below), nothing else.
  const NAVIGATE_CAPABILITY = "org.matrix.msc2931.navigate";
  let reqCounter = 0;
  const pending = {};

  window.addEventListener("message", (event) => {
    const msg = event.data;
    if (!msg || typeof msg !== "object") return;
    if (msg.widgetId && widgetId && msg.widgetId !== widgetId) return;

    if (msg.api === "fromWidget" && msg.requestId && pending[msg.requestId] && "response" in msg) {
      const resolve = pending[msg.requestId];
      delete pending[msg.requestId];
      resolve(msg.response);
      return;
    }
    if (msg.api === "toWidget" && msg.action === "capabilities") {
      window.parent.postMessage(Object.assign({}, msg, { response: { capabilities: [NAVIGATE_CAPABILITY] } }), "*");
      return;
    }
    if (msg.api === "toWidget" && msg.action === "openid_credentials") {
      window.parent.postMessage(Object.assign({}, msg, { response: {} }), "*");
      if (openIdResolve) {
        const resolve = openIdResolve;
        openIdResolve = null;
        resolve(msg.data);
      }
      return;
    }
    if (msg.api === "toWidget" && msg.requestId) {
      // Acknowledge anything else we don't specifically handle so the
      // client doesn't sit waiting on a reply that'll never come.
      window.parent.postMessage(Object.assign({}, msg, { response: {} }), "*");
    }
  });

  // timeoutMs is optional -- without it this can hang forever if the host
  // never replies at all (confirmed live: stuck on "Connecting…" with no
  // way back into the widget, after navigating away via MSC2931 navigate
  // and back to the room -- whatever the host's own reason, OUR side
  // should never have an unbounded wait with no recovery). Resolves
  // `null` on timeout rather than rejecting, so a caller that doesn't
  // pass one keeps today's exact behavior.
  function sendFromWidget(action, data, timeoutMs) {
    return new Promise((resolve) => {
      const requestId = "req-" + (reqCounter++) + "-" + Date.now();
      let settled = false;
      pending[requestId] = (response) => {
        if (settled) return;
        settled = true;
        resolve(response);
      };
      window.parent.postMessage({ api: "fromWidget", widgetId, requestId, action, data: data || {} }, "*");
      if (timeoutMs) {
        setTimeout(() => {
          if (settled) return;
          settled = true;
          delete pending[requestId];
          resolve(null);
        }, timeoutMs);
      }
    });
  }

  // MSC2931 navigate -- resolves {} on success, {error:{...}} if the host
  // rejected it (capability not approved, or it just doesn't support the
  // action), null on timeout.
  function navigateViaWidgetApi(uri) {
    return sendFromWidget(NAVIGATE_CAPABILITY, { uri }, 2000);
  }

  // One delegated listener for every matrix.to link in the widget (post
  // cards' "Imported" badge, "Open" on Publish, ...) instead of
  // wiring each one individually -- asks the host to jump straight to it
  // (room, or room+event when there is one) via MSC2931 navigate, falling
  // back to opening it in a new browser tab/window exactly as before if
  // the host doesn't support/approve navigate or the call times out.
  document.addEventListener("click", (e) => {
    const anchor = e.target.closest('a[href^="https://matrix.to/#"]');
    if (!anchor) return;
    e.preventDefault();
    const uri = anchor.href;
    navigateViaWidgetApi(uri).then((response) => {
      if (!response || response.error) window.open(uri, "_blank", "noopener");
    });
  });

  let openIdResolve = null;

  async function getOpenIdToken() {
    // This first request previously had NO timeout at all -- confirmed
    // live: after navigating away via MSC2931 navigate and back to the
    // room, the client sometimes never answers it again, leaving the
    // widget stuck on "Connecting…" forever with nothing to even show an
    // error, let alone retry. 15s is generous for what should be a
    // near-instant reply.
    const first = await sendFromWidget("get_openid", {}, 15000);
    if (first === null) throw new Error("Timed out waiting for the client to respond. Try Cancel below, or closing and reopening this widget.");
    if (first.state === "allowed") return first;
    if (first.state === "blocked") throw new Error("This client denied the identity request.");
    // state === "request" -- the client is asking the user now; the
    // actual credentials arrive later as an unsolicited toWidget message.
    return new Promise((resolve, reject) => {
      openIdResolve = resolve;
      setTimeout(() => {
        if (openIdResolve) { openIdResolve = null; reject(new Error("Timed out waiting for approval.")); }
      }, 60000);
    });
  }

  // Also send content_loaded, per the widget API convention, so clients
  // that gate anything on it (loading spinners, etc.) know we're up.
  sendFromWidget("content_loaded", {});

  // -- bridge backend API -----------------------------------------------

  let sessionId = null;
  // Someone of another homeserver without a grant here: the bridge loads
  // nothing for them, so only these are asked of it.
  let outsider = false;
  const FOR_OUTSIDERS = /^\/widget\/api\/(session|context|ping|my_avatar$|direct_login\/)/;

  // Establishes (or re-establishes) this widget's own session with the
  // bridge backend -- the same OpenID handshake start() runs at launch,
  // pulled out so api() can also call it on demand when the session it
  // already has goes stale mid-use.
  async function establishSession() {
    const creds = await getOpenIdToken();
    const session = await api("/widget/api/session", {
      method: "POST",
      body: { access_token: creds.access_token, matrix_server_name: creds.matrix_server_name },
    });
    if (tooOld(session) || !acceptSession(session)) throw new Error(NO_BRIDGE);
    sessionId = session.session_id; outsider = !!session.outsider;
  }

  // A bundled copy older than its bridge has to do without it.
  function tooOld(session) {
    if (!(session.api_min > WIDGET_API)) return false;
    bridge.absent = true;
    bridge.why = "old";
    sessionId = null;
    return true;
  }

  // Shared across every concurrent 401 so a burst of calls failing at
  // once (e.g. several in-flight timeline/identity/context requests)
  // triggers exactly one re-auth, not one per call.
  let sessionRefreshPromise = null;
  function refreshSession() {
    if (!sessionRefreshPromise) {
      sessionRefreshPromise = establishSession().finally(() => { sessionRefreshPromise = null; });
    }
    return sessionRefreshPromise;
  }

  // Requests made before sign-in finishes wait for it, so the page can be
  // drawn meanwhile. Set by start().
  let signIn = null;

  async function api(path, opts, _isRetry) {
    opts = opts || {};
    if (!sessionId && signIn && path !== "/widget/api/session") await signIn.done;
    if (bridge.absent) throw new Error(NO_BRIDGE);
    if (outsider && !FOR_OUTSIDERS.test(path)) throw new Error("That needs a profile.");
    const headers = Object.assign(opts.raw ? {} : { "Content-Type": "application/json" }, opts.headers || {});
    if (sessionId) headers["Authorization"] = "Bearer " + sessionId;
    const body = opts.raw ? opts.raw : (opts.body ? JSON.stringify(opts.body) : undefined);
    const res = await fetch(bridge.url(path), { method: opts.method || "GET", headers, body });
    // A stale widget session (the 1h TTL on OUR OWN session, not the
    // fediverse instance being browsed) previously surfaced as a dead-end
    // "Session expired or unknown" error on whatever action happened to
    // hit it, or silently as an empty "Nothing to show yet" wherever the
    // caller's own error handling swallowed it (confirmed live 2026-10-25:
    // this is what a Browse timeline load, a sign-in attempt, and opening
    // a post link all looked like once the widget had been open long
    // enough for its session to expire -- three different-looking
    // symptoms, one root cause). Transparently re-run the same OpenID
    // handshake start() does and retry this exact call once before
    // actually giving up -- excluding /widget/api/session itself, so a
    // genuinely broken session-establishment call fails directly instead
    // of recursing into itself.
    if (res.status === 401 && !_isRetry && path !== "/widget/api/session") {
      try {
        await refreshSession();
        return api(path, opts, true);
      } catch (e) { /* fall through to the normal error handling below */ }
    }
    let data = {};
    try { data = await res.json(); } catch (e) {}
    if (!res.ok) throw new Error(errorMessage(data, res.status));
    // What the bot says of it, after any "Done."
    if (Array.isArray(data.messages)) setTimeout(() => toast(data.messages.join("\n\n"), true), 50);
    return data;
  }

  // A FastAPI error body's "detail" is usually a plain string, but a 422
  // validation failure makes it a LIST of {loc, msg, type} objects instead
  // -- new Error(thatArray) previously coerced straight to
  // "[object Object],[object Object]" via Array's own toString, shown to
  // the user verbatim (observed live opening a thread). Handle every
  // shape it can actually take.
  function errorMessage(data, status) {
    const detail = data && data.detail;
    if (typeof detail === "string" && detail) return detail;
    if (Array.isArray(detail) && detail.length) {
      return detail.map((d) => (d && typeof d === "object" && d.msg) ? d.msg : JSON.stringify(d)).join("; ");
    }
    if (detail && typeof detail === "object") {
      try { return JSON.stringify(detail); } catch (e) {}
    }
    return "Request failed (" + status + ")";
  }

  async function doAction(path, body, busyBtn) {
    if (busyBtn) busyBtn.disabled = true;
    try {
      await api(path, { method: "POST", body: body || {} });
      toast("Done.", true);
      await loadContext();
    } catch (e) {
      toast(e.message, false);
    } finally {
      // busyBtn may already be a detached node by now if the action's own
      // loadContext() re-render replaced it -- touching a detached node is
      // harmless (a silent no-op), so no extra guard needed here.
      if (busyBtn) busyBtn.disabled = false;
    }
  }

  // roomId/eventId go straight into the URL fragment per the matrix.to
  // spec -- encodeURIComponent each part separately (not the URL as a
  // whole) so a literal "/" inside, say, a room alias can't be confused
  // with the roomId/eventId separator.
  function matrixToUrl(roomId, eventId) {
    let url = "https://matrix.to/#/" + encodeURIComponent(roomId);
    if (eventId) url += "/" + encodeURIComponent(eventId);
    return url;
  }

  let ctx = null;
  // Until ctx arrives, the parts of the last visit's that the page is drawn with.
  const HINTS_STORAGE_KEY = "fediverse-bridge-hints";
  const hints = recall(HINTS_STORAGE_KEY);
  function known() { return ctx || hints; }

  const NO_BRIDGE = "That needs a Fediverse bridge, and there's none for your homeserver here.";
  // What the bridge would say of someone it doesn't serve, said by the page
  // itself where there is no bridge.
  function localContext() {
    const user = userFromAddress(params);
    const localpart = user.slice(1, user.indexOf(":")), server = user.slice(user.indexOf(":") + 1);
    return {
      matrix_user_id: user, domain: "", is_admin: false, has_profile: false, can_import: false,
      profile: { access: "none", handle: user ? "@" + localpart + "@" + server : "", display_name: localpart, custom: false },
      own_username: null, backfill_default_count: 0, command_prefix: ";", custom_identities_enabled: false,
      peertube_channels_enabled: false, lemmy_community_hosting_enabled: false, groups_enabled: false,
      default_timeline_domains: bundleList("instances"), no_bridge: bridge.why || "none",
    };
  }
  function rememberHints() {
    remember(HINTS_STORAGE_KEY, { is_admin: ctx.is_admin, can_import: ctx.can_import, domain: ctx.domain, default_timeline_domains: ctx.default_timeline_domains, peertube_channels_enabled: ctx.peertube_channels_enabled, lemmy_community_hosting_enabled: ctx.lemmy_community_hosting_enabled, groups_enabled: ctx.groups_enabled });
  }
  const NAV_ITEMS = [
    { id: "home", label: "Home", icon: "public" },
    { id: "channels", label: "Channels", icon: "video-call" },
    { id: "communities", label: "Communities", icon: "group" },
    { id: "groups", label: "Groups", icon: "chat" },
    { id: "guilds", label: "Guilds", icon: "host" },
    { id: "profile", label: "Profile", icon: "user-profile-solid" },
    { id: "settings", label: "Settings", icon: "settings" },
    { id: "admin", label: "Admin", icon: "admin" },
  ];
  let currentTab = "home";
  // Non-null while a full-page profile (own or remote) is drilled into --
  // overrides currentTab's own content in render() without changing which
  // sidebar item is "active", so "Back" returns to exactly where you were.
  let profileView = null;
  // Same idea as profileView, for a post's thread (ancestors + the post +
  // its immediate replies). Mutually exclusive with profileView -- opening
  // one clears the other.
  let threadView = null;
  // Same idea again, for the "create a new identity" form -- was a cramped
  // inline row in the sidebar's identity dropdown; moved to a real page so
  // there's room for a real error message (reserved name, already taken,
  // belongs to a real Matrix user, ...) instead of a toast easy to miss.
  let createIdentityView = false;
  // Same idea again, for a single channel's/community's own full page --
  // mutually exclusive with everything else above (opening one clears the
  // others, same convention as profileView/threadView).
  let channelView = null;
  let communityView = null;
  let groupView = null;
  // Which Admin sub-tab is showing -- module-level (not local to
  // renderAdminTab) so it survives the re-render doAction() triggers after
  // every grant/revoke action (loadContext() -> render() re-runs the whole
  // tree; a local var would silently reset back to "access" each time).
  let adminSubTab = "access";
  let settingsSubTab = "general";
  // Below the mobile breakpoint the sidebar is a full-page menu; whether
  // it's showing. Always starts closed.
  let mobileMenuOpen = false;

  // -- identity (sidebar card + "My Profile") --------------------------------

  let identityState = { identities: [], active: null };

  async function loadIdentityState() {
    if (!ctx.has_profile) { identityState = { identities: [], active: null }; return; }
    const data = await api("/widget/api/identities");
    identityState.identities = data.identities;
    const active = data.identities.find((i) => i.is_active) || data.identities[0];
    identityState.active = active ? await api("/widget/api/identities/settings?username=" + encodeURIComponent(active.username)) : null;
  }


  function renderIdentityCard(bar) {
    if (!ctx) return;
    if (!ctx.has_profile) {
      bar.appendChild(identityCard(icon("plus"), ctx.profile.access === "eligible" ? "Create profile" : "No profile", "", openProfileTab));
      return;
    }
    const active = identityState.active;
    const otherIdentities = identityState.identities.filter((i) => !i.is_active);
    // Nothing to put in the dropdown when there's only this one identity
    // and this bridge doesn't allow creating more -- showing the chevron
    // (and an empty popover when clicked) would just be a dead end.
    const hasDropdownContent = otherIdentities.length > 0 || ctx.custom_identities_enabled;
    bar.appendChild(identityCard(
      avatarEl(active && active.icon_url, active && (active.display_name || active.handle)),
      active ? (active.display_name || active.handle) : "…",
      active ? active.handle : "",
      hasDropdownContent ? () => openIdentitySwitchModal(otherIdentities) : null,
    ));
  }

  function openIdentitySwitchModal(otherIdentities) {
    const body = modalBody("Switch identity");
    const list = el("div", { class: "menu-list" });
    otherIdentities.forEach((i) => {
      list.appendChild(el("button", {
        class: "nav-item", type: "button",
        onclick: () => {
          closeModal();
          api("/widget/api/identities/switch", { method: "POST", body: { username: i.username } })
            .then(() => loadContext()).catch((e2) => toast(e2.message, false));
        },
      }, [icon("user-profile"), el("span", { class: "label", text: i.display_name || i.handle })]));
    });
    if (ctx.custom_identities_enabled) {
      list.appendChild(el("button", {
        class: "nav-item", type: "button",
        onclick: () => { closeModal(); openCreateIdentity(); },
      }, [icon("plus"), el("span", { class: "label", text: "New identity" })]));
    }
    body.appendChild(list);
    openModal(body);
  }

  function createNewIdentity(customId) {
    const needsId = ctx.has_profile; // the very first identity uses the bare form (your Matrix localpart)
    if (needsId && !customId.trim()) return Promise.reject(new Error("Choose an id first."));
    return api("/widget/api/create_profile", { method: "POST", body: { custom_id: customId.trim() } });
  }

  function openCreateIdentity() {
    createIdentityView = true;
    profileView = null;
    threadView = null;
    render();
  }

  function renderCreateIdentityPage(app) {
    const page = bleedPage(() => { createIdentityView = false; render(); });
    const error = errorBox();
    const input = el("input", {
      type: "text",
      onkeydown: (e) => { if (e.key === "Enter") { e.preventDefault(); submitBtn.click(); } },
    });
    const submitBtn = primaryButton("Create", () => {
      error.hide();
      submitBtn.disabled = true;
      createNewIdentity(input.value)
        .then((data) => {
          if (data && data.ok === false) { error.show(data.message || "Could not create that identity."); return; }
          toast("Identity created.", true);
          createIdentityView = false;
          return loadContext();
        })
        .catch((e) => error.show(e.message))
        .finally(() => { submitBtn.disabled = false; });
    });
    page.appendChild(el("div", { class: "pad" }, [
      el("h2", { text: "New identity" }),
      el("div", { class: "sub", text: "Pick an id for this identity: letters, numbers, and underscores only. This becomes your fediverse handle: id@" + (ctx.domain || "") + "." }),
      el("div", { class: "row" }, [field("id", input), submitBtn]),
      error,
    ]));
    app.appendChild(page);
    setTimeout(() => input.focus(), 0);
  }

  function renderSidebar() {
    document.getElementById("shell").classList.toggle("mobile-menu-open", mobileMenuOpen);
    const bar = document.getElementById("sidebar-nav");
    bar.innerHTML = "";
    bar.appendChild(navItem("close", "Close", false, () => { mobileMenuOpen = false; render(); }, "menu-close"));
    const anyOverlayShowing = !!(profileView || threadView || createIdentityView || channelView || communityView || groupView);
    NAV_ITEMS.forEach((t) => {
      if (t.id === "admin" && !known().is_admin) return;
      if (t.id === "channels" && !known().peertube_channels_enabled) return;
      if (t.id === "communities" && !known().lemmy_community_hosting_enabled) return;
      if (t.id === "groups" && !known().groups_enabled) return;
      bar.appendChild(navItem(t.icon, t.label, !anyOverlayShowing && t.id === currentTab, () => {
        currentTab = t.id;
        profileView = null; threadView = null; createIdentityView = false; channelView = null; communityView = null;
        groupView = null;
        mobileMenuOpen = false;
        render();
      }));
    });
    renderIdentityCard(bar);
  }

  function placeholder(app, text) {
    app.appendChild(el("div", { class: "placeholder", text: text }));
  }

  function render() {
    renderSidebar();
    const app = document.getElementById("app");
    app.innerHTML = "";
    if (connectError) { renderConnectError(app); return; }

    // The Home scroll listener (set up inside renderHomeTimeline) only
    // belongs attached while Home's own timeline is actually showing --
    // otherwise it would keep recording THIS page's scroll position into
    // homeState.scrollY, corrupting what "Back" should restore.
    const goingToHome = !profileView && !threadView && !createIdentityView && !channelView && !communityView && !groupView && currentTab === "home";
    if (!goingToHome && window.__homeScrollHandler) {
      window.removeEventListener("scroll", window.__homeScrollHandler);
      window.__homeScrollHandler = null;
    }

    if (goingToHome && homeReady()) { renderHomeTimeline(app); return; }
    if (!ctx) { app.appendChild(connectingNode()); return; }
    if (createIdentityView) { renderCreateIdentityPage(app); return; }
    if (profileView) { renderProfilePage(app, profileView); return; }
    if (threadView) { renderThreadPage(app, threadView); return; }
    if (channelView) { renderChannelPage(app, channelView); return; }
    if (communityView) { renderCommunityPage(app, communityView); return; }
    if (groupView) { renderGroupPage(app, groupView); return; }
    if (currentTab === "channels") renderChannelsTab(app);
    else if (currentTab === "communities") renderCommunitiesTab(app);
    else if (currentTab === "groups") renderGroupsTab(app);
    else if (currentTab === "guilds") renderGuildsTab(app);
    else if (currentTab === "profile") renderOwnProfileTab(app);
    else if (currentTab === "settings") renderSettingsTab(app);
    else if (currentTab === "admin") renderAdminTab(app);
  }

  // -- Home: fediverse timeline -------------------------------------------

  function importPost(post, btn, onDone) {
    if (btn) btn.disabled = true;
    api("/widget/api/import", { method: "POST", body: { url: post.uri } })
      .then((data) => {
        toast("Imported.", true);
        post.already_imported = true;
        // Without these the "View on Matrix" link that replaces the Import
        // button would point at matrix.to/#/null until the next full
        // reload re-fetches this post with its real ids (see
        // widget_import's own docstring for why these come back here).
        post.matrix_room_id = data.room_id;
        post.matrix_event_id = data.event_id;
        if (onDone) onDone();
      })
      .catch((e) => { toast(e.message, false); })
      .finally(() => { if (btn) btn.disabled = false; });
  }

  // A standalone card (a profile's own post list, a thread's ancestors/
  // replies) has nowhere to delegate a real re-render to the way the Home
  // feed's own cards do (passing renderFeedList as onChange -- see its own
  // call site -- rebuilds that whole list). Those callers used to pass a
  // no-op instead, so importPost's own post.already_imported/matrix_room_id/
  // matrix_event_id updates (see its own comment) never reached the DOM:
  // the button kept reading "Import" until the next full page load, even
  // though the import itself had already succeeded (reported live:
  // importing from a thread's focused post left the button unchanged until
  // navigating away and back). This swaps just that one card's own node in
  // place instead, independent of whatever page it's sitting in.
  function renderLiveCard(post, opts) {
    const holder = { node: null };
    function onChange() {
      const fresh = renderLiveCard(post, opts);
      holder.node.replaceWith(fresh);
      holder.node = fresh;
    }
    holder.node = renderPostCard(post, onChange, opts);
    return holder.node;
  }

  // Cards drawn before the context came, which says who may import.
  let drawnEarly = [];
  function contextKnown() {
    const early = drawnEarly;
    drawnEarly = [];
    if (ctx.can_import !== hints.can_import) early.forEach((redraw) => redraw());
  }
  function renderPostCard(post, onChange, opts) {
    if (!ctx) drawnEarly.push(onChange);
    if (post.lookup) {
      const lookup = post.lookup;
      post.lookup = null;
      lookup.then((found) => { if (found) onChange(); });
    }
    const focused = !!(opts && opts.focused);
    const open = () => openThreadView(post.uri, opts && opts.knownChildUri, post.local_id, post.local_domain, post.reactions);
    // A Misskey-family author has no actor id in a timeline (see
    // _misskey_actor_id): openAccountProfile looks it up from the handle.
    const opener = (who) => (who.actor_id || who.handle || who.local) ? () => openAccountProfile(who.actor_id, who.handle, who.local) : null;
    const relations = [];
    if (post.in_reply_to) {
      const hint = post.reply_hint_display_name || post.reply_hint_handle;
      relations.push(relationLine("↩", "reply to", hint || "", post.reply_hint_display_name ? post.reply_hint_display_name_html : "", hint ? "'s post" : " a post", open));
    }
    const counts = post.counts || { replies: 0, reblogs: 0, favourites: 0 };
    const b = post.boosted_by;
    return postCard({
      avatar: post.author.avatar_url, name: post.author.display_name, nameHtml: post.author.display_name_html,
      handle: post.author.handle, onAuthor: opener(post.author),
      repostedBy: b ? { avatar: b.avatar_url, name: b.display_name || b.handle, nameHtml: b.display_name_html, handle: b.handle, onclick: opener(b) } : null,
      time: post.created_at, url: post.url, openTitle: "Open on " + (post.instance || "their instance"),
      relations: relations, html: post.content_html, focused: focused, onOpen: open,
      // full_url is the full-resolution file; url may be a smaller preview.
      media: (post.media || []).map((m) => ({ type: m.type, url: m.url, full: m.full_url, description: m.description })),
      counts: [
        { icon: "reply", count: counts.replies, title: "Replies" },
        { icon: "restart", count: counts.reblogs, title: "Reposts" },
        { icon: "thumb-up", count: counts.favourites, title: "Favourites" },
      ],
      reactions: post.reactions,
      // A real link: the matrix.to click listener (MSC2931 navigate) only
      // handles those.
      actions: [post.already_imported
        ? postActionLink("View on Matrix", matrixToUrl(post.matrix_room_id, post.matrix_event_id))
        : known().can_import
          ? postAction("download", "Import", "Import", (e) => importPost(post, e.currentTarget, onChange))
          : postActionLink("Open on " + (post.instance || "their instance"), post.url)],
    });
  }

  // -- where posts come from: the instance itself if the user allows it, or else the bridge --

  const permission = sourcePermission("fediverse-bridge-sources", "Load posts straight from these instances?",
    () => "Their posts, threads and profiles can come straight from the instances below. Each then sees your IP address, as they already do for the pictures and videos you see. " + (outsider ? "They can't be shown here otherwise." : "Otherwise this bridge's server loads them for you."),
    () => outsider ? "Don't load" : "Use this server",
    (skipped) => { skipped.forEach((d) => instances.set(d, false)); if (refreshHomeMenu) refreshHomeMenu(); },
    { title: "Continue without any?", text: "None of these instances will be used. You can switch them back on in the list on Home, or add the ones you want there with Add instance." });

  // Instances the user is signed in to through the bridge, which then loads
  // them, unless they are signed in from this browser too.
  const BRIDGE_LOGINS_KEY = "fediverse-bridge-bridge-logins";
  function loadBridgeLogins() {
    return api("/widget/api/browse/login/list").then((data) => {
      remember(BRIDGE_LOGINS_KEY, { domains: data.logins.map((l) => l.domain) });
      return data.logins;
    });
  }
  let bridgeLoginsAsked = null;
  async function bridgeLoginDomains() {
    if (!bridgeLoginsAsked) bridgeLoginsAsked = loadBridgeLogins().catch(() => { bridgeLoginsAsked = null; });
    const last = recall(BRIDGE_LOGINS_KEY).domains;
    if (Array.isArray(last)) return last;
    await bridgeLoginsAsked;
    return list(recall(BRIDGE_LOGINS_KEY).domains);
  }

  // Which instances there are is in the context, or what the last visit left.
  let contextLoaded;
  const contextReady = new Promise((resolve) => { contextLoaded = resolve; });
  async function instancesKnown() { if (!Array.isArray(known().default_timeline_domains)) await contextReady; }

  // Which of domains the page may load itself, asking about new ones.
  async function directDomains(domains) {
    await instancesKnown();
    const others = domains.filter((d) => isDomain(d) && d !== known().domain);
    if (!others.length) return [];
    const viaBridge = await bridgeLoginDomains();
    const able = others.filter((d) => browserLogins.token(d) || !viaBridge.includes(d));
    const unanswered = able.filter((d) => permission.choice([d]) === null);
    if (unanswered.length) {
      await signedIn(); // what is asked depends on who they are
      await permission.ask(unanswered);
    }
    return able.filter((d) => permission.choice([d]) === true);
  }
  async function signedIn() { if (!sessionId && signIn) await signIn.done.catch(() => {}); }
  const bridgeSoftware = (domain) => api("/widget/api/browse/software?domain=" + encodeURIComponent(domain));

  // {supported, needs_login, posts, next_max_id}; throws DirectFailure.
  async function directTimeline(domain, scope, cursor, timeout) {
    const family = await familyOf(domain, bridgeSoftware);
    if (!family) return { supported: false, needs_login: false, posts: [], next_max_id: "" };
    const token = browserLogins.token(domain);
    try {
      const page = await direct.timeline(domain, family, scope === "local", cursor, token, timeout);
      lookUpInMatrix(page.posts);
      return { supported: true, needs_login: false, posts: page.posts, next_max_id: page.next };
    } catch (e) {
      if (!(e instanceof NeedsLogin)) throw e;
      if (token && e.status === 401) browserLogins.drop(domain);
      return { supported: true, needs_login: true, posts: [], next_max_id: "" };
    }
  }
  async function loadTimeline(domain, scope, cursor) {
    if ((await directDomains([domain])).length) {
      try { return await directTimeline(domain, scope, cursor); } catch (e) { /* the bridge may do better */ }
    }
    return api("/widget/api/browse/timeline?domain=" + encodeURIComponent(domain) + "&scope=" + scope + (cursor ? "&max_id=" + encodeURIComponent(cursor) : ""));
  }

  // All Instances: what the page may load itself and what the bridge does,
  // merged as browse_home merges.
  async function loadHome(cursorMap) {
    await instancesKnown();
    let cursors = {};
    try { cursors = cursorMap ? JSON.parse(cursorMap) : {}; } catch (e) {}
    const usable = () => instances.enabled().filter((d) => d !== known().domain && (!cursorMap || cursors[d]));
    const own = await directDomains(usable());
    const wanted = usable(); // less any just switched off
    const out = { supported: false, none: !wanted.length, needs_login_domains: [], timed_out_domains: [], posts: [], next: {} };
    async function viaBridge(domains) {
      if (!domains.length) return;
      await signedIn();
      if (outsider) {
        if (!own.length) throw new Error("Posts load straight from the instances you allow. Allow some in Settings to see them.");
        out.timed_out_domains.push(...domains.filter((d) => own.includes(d)));
        return;
      }
      const data = await api("/widget/api/browse/home?domains=" + encodeURIComponent(domains.join(",")) + "&max_id_map=" + encodeURIComponent(JSON.stringify(cursors)));
      out.supported = out.supported || data.supported;
      out.needs_login_domains.push(...data.needs_login_domains);
      out.timed_out_domains.push(...data.timed_out_domains);
      out.posts.push(...data.posts);
      Object.assign(out.next, data.next_max_id_map ? JSON.parse(data.next_max_id_map) : {});
    }
    const failed = [];
    const bridged = viaBridge(wanted.filter((d) => !own.includes(d)));
    bridged.catch(() => {});
    await Promise.all(own.filter((d) => wanted.includes(d)).map(async (d) => {
      try {
        const page = await directTimeline(d, "federated", cursors[d] || "", 8000);
        out.supported = out.supported || page.supported;
        if (page.needs_login) out.needs_login_domains.push(d);
        out.posts.push(...page.posts);
        if (page.next_max_id) out.next[d] = page.next_max_id;
      } catch (e) { failed.push(d); }
    }));
    await bridged;
    await viaBridge(failed);
    out.posts.sort((a, b) => (a.created_at || "") < (b.created_at || "") ? 1 : -1);
    return Object.assign(out, { next_max_id_map: Object.keys(out.next).length ? JSON.stringify(out.next) : "" });
  }

  // Which of posts are in Matrix isn't waited for: each card is told
  // (renderPostCard) if its post turns out to be.
  function lookUpInMatrix(posts) {
    if (!posts.length) return;
    const answer = api("/widget/api/known/posts", { method: "POST", body: { uris: posts.map((p) => p.uri) } })
      .then((data) => data.known, () => ({}));
    posts.forEach((post) => {
      post.lookup = answer.then((found) => {
        const there = Object.prototype.hasOwnProperty.call(found, post.uri) ? found[post.uri] : null;
        if (there) Object.assign(post, { already_imported: true, matrix_room_id: there.room_id, matrix_event_id: there.event_id });
        return !!there;
      });
    });
  }

  async function loadThread(view, query) {
    const viaBridge = () => api("/widget/api/browse/thread?" + query);
    if (!view.localId || !view.localDomain || !(await directDomains([view.localDomain])).length) return viaBridge();
    let thread;
    try { thread = await direct.thread(view.localDomain, view.localId, browserLogins.token(view.localDomain)); } catch (e) { return viaBridge(); }
    // The bridge also asks the post's own instance.
    if (thread.missing) { try { return await viaBridge(); } catch (e) {} }
    lookUpInMatrix(thread.ancestors.concat([thread.post], thread.replies, thread.replies.map((r) => r.op_reply)).filter(Boolean));
    return thread;
  }

  // local: {id, domain} of an account of the instance's own.
  async function loadProfile(actorId, local) {
    if (local && (await directDomains([local.domain])).length) {
      try {
        const profile = await direct.profile(local.domain, local.id, browserLogins.token(local.domain));
        return Object.assign(profile, await api("/widget/api/known/account?actor_id=" + encodeURIComponent(profile.actor_id)).catch((e) => { if (!outsider) throw e; return {}; }));
      } catch (e) { /* the bridge may do better */ }
    }
    if (!actorId) throw new Error("Couldn't load that profile.");
    return api("/widget/api/browse/profile?actor_id=" + encodeURIComponent(actorId));
  }

  async function loadSearch(q, domain) {
    if ((outsider || !q.replace(/^@/, "").includes("@")) && (await directDomains([domain])).length) {
      try {
        const family = await familyOf(domain, bridgeSoftware);
        return { accounts: family ? await direct.search(domain, family, q, browserLogins.token(domain)) : [] };
      } catch (e) { /* the bridge may do better */ }
    }
    return api("/widget/api/browse/search?q=" + encodeURIComponent(q) + "&domain=" + encodeURIComponent(domain));
  }

  let homeState = null;
  let refreshHome = null; // redraws the Home feed on screen
  let refreshHomeMenu = null; // and its menu, once ctx is there

  // -- Browse instance picker: homeserver + admin shortlist + the user's
  // own remembered instances, persisted in localStorage (per-browser,
  // never sent to or read from the server -- purely a per-viewer
  // convenience, same category as sidebarCollapsed above). ----------------

  const BROWSE_INSTANCES_STORAGE_KEY = "fediverse-bridge-browse-instances";

  const instances = sourceList(BROWSE_INSTANCES_STORAGE_KEY, "fediverse-bridge-instance-state",
    () => (known().default_timeline_domains || []).filter((d) => typeof d === "string" && d));
  function normalizeDomain(raw) {
    return (raw || "").trim().replace(/^https?:\/\//i, "").replace(/\/.*$/, "");
  }

  // Remembers which dropdown option was last picked -- "" for Whole Known
  // Network, a domain otherwise -- so it's restored on the next visit
  // instead of always resetting. Distinct from BROWSE_INSTANCES_STORAGE_KEY
  // (the instance LIST): this is just the one currently-selected value.
  // localStorage.getItem returns null (not "") for a key that was never
  // set at all, which is exactly how loadBrowseChoice tells "nothing
  // chosen yet, use the given default" apart from "explicitly chose Whole
  // Known Network" (stored as the empty string, not absent).
  const BROWSE_CHOICE_STORAGE_KEY = "fediverse-bridge-browse-domain";

  function loadBrowseChoice(defaultDomain) {
    try {
      const raw = localStorage.getItem(BROWSE_CHOICE_STORAGE_KEY);
      return raw === null ? defaultDomain : raw;
    } catch (e) { return defaultDomain; }
  }
  function saveBrowseChoice(domain) {
    try { localStorage.setItem(BROWSE_CHOICE_STORAGE_KEY, domain); } catch (e) {}
  }

  // The homeserver, the admin's shortlist (bridge.default_timeline_domains)
  // and the user's own instances, then "Add instance".
  // Ticked ones are in All Instances.
  let instancesChanged = false;
  function browseInstanceOptions(selectedDomain, onAdded, onRemoved) {
    const options = [{ value: "", label: "All Instances" }];
    if (known().domain && !outsider) options.push({ value: known().domain, label: known().domain, note: "Your homeserver" });
    const listed = instances.all().filter((d) => d !== known().domain);
    listed.forEach((d) => options.push({
      value: d, label: d, checked: instances.isOn(d),
      oncheck: (on) => { instances.set(d, on); instancesChanged = true; },
      ondelete: (close) => removeBrowseInstance(d, close, () => onRemoved(d)),
    }));
    // One picked but not in the list still shows as chosen.
    if (selectedDomain && selectedDomain !== known().domain && !listed.includes(selectedDomain)) options.push({ value: selectedDomain, label: selectedDomain });
    options.push({ value: "__add__", label: "Add instance…", separated: true, action: () => openAddBrowseInstanceModal(onAdded) });
    options.push({ value: "__reset__", label: "Reset to default…", action: () => openResetInstancesModal(() => onAdded("")) });
    return options;
  }

  function openAddBrowseInstanceModal(onAdded) {
    const body = modalBody("Add an instance to browse");
    const domainInput = el("input", { type: "text", placeholder: "instance.example" });
    body.appendChild(el("div", { class: "row" }, [field("Instance", domainInput)]));
    function submit() {
      const domain = normalizeDomain(domainInput.value);
      if (!domain) return;
      instances.add(domain);
      closeModal();
      onAdded(domain);
    }
    domainInput.addEventListener("keydown", (e) => { if (e.key === "Enter") submit(); });
    body.appendChild(modalActions([primaryButton("Add", submit)]));
    openModal(body);
    setTimeout(() => domainInput.focus(), 0);
  }

  // Deleting an instance signs the user out of it, which they are warned of
  // first. before() runs if a dialog is about to open.
  async function signedInTo(domains) {
    let viaBridge = list(recall(BRIDGE_LOGINS_KEY).domains);
    try { viaBridge = (await loadBridgeLogins()).map((l) => l.domain); } catch (e) {}
    return domains.filter((d) => browserLogins.token(d) || viaBridge.includes(d));
  }
  function signOutOf(domains) {
    return Promise.all(domains.map((d) => {
      browserLogins.signOut(d);
      return api("/widget/api/browse/login/logout", { method: "POST", body: { domain: d } }).catch(() => {}); // best effort: it's leaving the list either way
    })).then(() => loadBridgeLogins().catch(() => {}));
  }
  async function removeBrowseInstance(domain, before, onRemoved) {
    if (!(await signedInTo([domain])).length) { instances.remove(domain); onRemoved(); return; }
    before();
    const body = modalBody("Remove " + domain + "?");
    body.appendChild(el("div", { class: "sub", text: "You're signed in to " + domain + ". Removing it also removes your sign-in data for it: you'd have to sign in again if you add it back." }));
    body.appendChild(modalActions([
      plainButton("Cancel", closeModal),
      dangerButton("Remove and sign out", (e) => {
        e.target.disabled = true;
        instances.remove(domain);
        signOutOf([domain]).finally(() => { closeModal(); onRemoved(); });
      }),
    ]));
    openModal(body);
  }
  async function openResetInstancesModal(onReset) {
    const own = instances.own(), leaving = await signedInTo(own);
    const body = modalBody("Reset to default?");
    body.appendChild(el("div", { class: "sub", text: "Your list goes back to this bridge's own: those you deleted come back, all are switched on, and those you added are removed" + (own.length ? " (" + own.join(", ") + ")." : ".") }));
    if (leaving.length) body.appendChild(el("div", { class: "sub", text: "This also removes your sign-in data for " + leaving.join(", ") + "." }));
    body.appendChild(modalActions([
      plainButton("Cancel", closeModal),
      dangerButton(leaving.length ? "Reset and sign out" : "Reset", (e) => {
        e.target.disabled = true;
        instances.reset();
        signOutOf(leaving).finally(() => { closeModal(); onReset(); });
      }),
    ]));
    openModal(body);
  }

  // Without a remembered choice, Home opens on the homeserver: ctx says which.
  function homeReady() { return !!(homeState || typeof loadBrowseChoice(known().domain) === "string"); }

  function renderHomeTimeline(app) {
    if (!homeState) {
      // First visit ever (nothing in BROWSE_CHOICE_STORAGE_KEY yet)
      // defaults to the user's own homeserver, not Whole Known Network --
      // see loadBrowseChoice's own comment for how it tells that apart
      // from an explicit, remembered choice of Whole Known Network
      // (stored as "").
      const initialDomain = loadBrowseChoice(outsider ? "" : known().domain);
      homeState = {
        mode: initialDomain ? "instance" : "home", domain: initialDomain,
        scope: "federated", cursor: "", homeCursorMap: "", posts: [], loading: false, done: false,
        unsupported: false, needsLogin: false, needsLoginDomains: [], timedOutDomains: [], scrollY: 0,
      };
    }
    const state = homeState;

    const search = searchField("Search @user@instance.org, a name, or paste a post link to import", () => runSearchOrImport());
    const searchInput = search.input;
    const searchResults = el("div", { class: "list" });
    // A new state, so a page of the old feed still loading goes nowhere.
    function restart(changes) {
      homeState = Object.assign({}, state, {
        posts: [], cursor: "", homeCursorMap: "", loading: false, done: false, failed: null, unsupported: false,
        needsLogin: false, needsLoginDomains: [], timedOutDomains: [], scrollY: 0,
      }, changes);
      render();
    }
    function switchToDomain(d) {
      saveBrowseChoice(d);
      restart({ mode: d ? "instance" : "home", domain: d });
    }
    // Deleting the one on screen leaves it; deleting another redraws the menu.
    function removed(d) {
      if (state.domain === d) { switchToDomain(""); return; }
      instancesChanged = true;
      refreshHomeMenu();
      if (!document.querySelector(".dropdown-menu")) applyChanges();
    }
    function applyChanges() {
      if (!instancesChanged) return;
      instancesChanged = false;
      if (state.mode === "home") restart({});
    }
    const domainSelect = dropdown(browseInstanceOptions(state.domain, switchToDomain, removed), state.domain || "", switchToDomain, "Instance");
    domainSelect.addEventListener("close", applyChanges);
    refreshHomeMenu = () => domainSelect.setOptions(browseInstanceOptions(state.domain, switchToDomain, removed));
    function setScope(value) {
      if (state.scope === value) return;
      restart({ scope: value });
    }

    async function runSearchOrImport() {
      const q = searchInput.value.trim();
      if (!q) return;
      searchResults.innerHTML = "";
      if (/^https?:\/\//i.test(q)) {
        // Open it in the widget (the same thread view a post click uses)
        // instead of importing it sight unseen -- lets the user look at
        // what they're about to pull in and decide for themselves.
        searchInput.value = "";
        openThreadView(q);
        return;
      }
      try {
        const data = await loadSearch(q, state.domain || (outsider ? instances.enabled()[0] : known().domain) || "");
        if (!data.accounts.length) { searchResults.appendChild(el("div", { class: "muted", text: "No accounts found." })); return; }
        data.accounts.forEach((a) => {
          searchResults.appendChild(el("div", { class: "list-item clickable", onclick: () => openAccountProfile(a.actor_id) }, [
            avatarEl(a.avatar_url, a.display_name),
            el("div", { class: "meta" }, [
              nameNode("div", "name", a.display_name, a.display_name_html),
              el("div", { class: "handle", text: a.handle }),
            ]),
          ]));
        });
      } catch (err) { if (err.undecided) searchResults.appendChild(loadFailed(err, runSearchOrImport)); else toast(err.message, false); }
    }
    // One box, two jobs: a handle or name looks accounts up, a pasted link
    // opens that post.
    const browseRow = [domainSelect];
    if (state.mode === "instance" && instances.all().includes(state.domain) && state.domain !== known().domain) {
      browseRow.push(dangerButton("Remove", () => removeBrowseInstance(state.domain, () => {}, () => switchToDomain(""))));
    }
    app.appendChild(el("div", { class: "row" }, [search, primaryButton("Go", runSearchOrImport)]));
    app.appendChild(searchResults);
    app.appendChild(el("div", { class: "row" }, browseRow));
    if (state.mode === "instance") {
      app.appendChild(el("div", { class: "sub small" }, [
        "Browsing " + state.domain + " (" + state.scope + "). ",
        el("button", { class: "link-btn", type: "button", text: "Back to All Instances", onclick: () => switchToDomain("") }),
      ]));
    }
    app.appendChild(lineTabs([
      { label: "Local", active: state.scope === "local", onclick: () => setScope("local") },
      { label: "Federated", active: state.scope === "federated", onclick: () => setScope("federated") },
    ]));

    const feed = el("div", { class: "feed" });
    app.appendChild(feed);
    const sentinel = el("div");
    app.appendChild(sentinel);

    const cards = new Map();
    function feedNodes() {
      const nodes = [];
      // A single explicitly-browsed instance (state.mode === "instance")
      // needing sign-in really does mean "nothing can show here at all" --
      // there's only the one source. Whole Known Network ("home") is
      // different: several sources are merged, so one needing sign-in (or
      // timing out -- see _HOME_FEED_SOURCE_TIMEOUT's own comment) must
      // never hide the posts the OTHER sources already returned. Its
      // banner(s) render unconditionally, above whatever post list there
      // is (even an empty one, while still loading), instead of only
      // appearing in the old "nothing to show at all" branch below.
      if (state.needsLogin && state.mode === "instance") {
        const retry = () => { state.done = false; state.failed = null; state.needsLogin = false; loadMore(); };
        nodes.push(el("div", { class: "placeholder" }, [
          el("div", { class: "sub", text: state.domain + " needs you to be signed in to view this." }),
          el("div", { class: "row" }, [
            primaryButton("Sign in with OAuth", (e) => startOAuthLogin(state.domain, e.currentTarget, retry)),
            plainButton("Use username/password instead", () => openPasswordLoginForm(state.domain, retry)),
          ]),
        ]));
        return nodes;
      }
      let sourceNoticeShown = false;
      if (state.mode === "home" && state.needsLoginDomains.length) {
        sourceNoticeShown = true;
        const retry = () => { state.done = false; state.failed = null; state.needsLoginDomains = []; loadMore(); };
        nodes.push(el("div", { class: "source-notice" }, [
          el("div", { class: "sub", text: "Some of your feed sources need you to be signed in:" }),
          ...state.needsLoginDomains.map((d) => el("div", { class: "list-item" }, [
            el("span", { class: "grow name", text: d }),
            small(primaryButton("Sign in", () => openSignInModal(d, retry))),
          ])),
        ]));
      }
      if (state.mode === "home" && state.timedOutDomains.length) {
        sourceNoticeShown = true;
        const retry = () => { state.done = false; state.failed = null; state.timedOutDomains = []; loadMore(); };
        nodes.push(el("div", { class: "source-notice" }, [
          el("div", {
            class: "sub",
            text: (state.timedOutDomains.length === 1
              ? state.timedOutDomains[0] + " didn't respond in time."
              : "These sources didn't respond in time: " + state.timedOutDomains.join(", ")),
          }),
          small(plainButton("Retry", retry)),
        ]));
      }
      if (!state.posts.length && !state.loading && !state.failed) {
        if (sourceNoticeShown) return nodes; // already explained why there's nothing (yet)
        nodes.push(el("div", {
          class: "placeholder",
          text: state.mode === "home" && state.none
            ? "No instances are switched on. Tick some in the list above, or add one with Add instance."
            : state.unsupported
            ? "Browsing isn't available there (it doesn't run compatible software, or public preview is turned off)."
            : "Nothing to show yet.",
        }));
        return nodes;
      }
      state.posts.forEach((p) => {
        if (!cards.has(p)) cards.set(p, renderPostCard(p, () => { cards.delete(p); renderFeedList(); }));
        nodes.push(cards.get(p));
      });
      if (state.loading && !sessionId && !bridge.absent && (state.mode !== "instance" || permission.choice([state.domain]) !== true)) nodes.push(connectingNode());
      else if (state.loading) { for (let i = 0; i < 3; i++) nodes.push(skeletonCard()); }
      else if (state.failed) nodes.push(loadFailed(state.failed, retryLoad));
      return nodes;
    }
    function renderFeedList() { syncChildren(feed, feedNodes()); }
    refreshHome = renderFeedList;
    function retryLoad() { state.failed = null; loadMore(); }
    // Answered meanwhile, in Settings.
    if (state.failed && state.failed.undecided && state.failed.answered()) state.failed = null;

    async function loadMore() {
      if (state.loading || state.done || state.failed) return;
      state.loading = true;
      renderFeedList();
      try {
        let data;
        if (state.mode === "home") {
          data = await loadPage(() => loadHome(state.homeCursorMap));
          state.homeCursorMap = data.next_max_id_map || "";
          state.done = !data.next_max_id_map;
          state.unsupported = !data.supported;
          state.none = !!data.none;
          state.needsLoginDomains = data.needs_login_domains || [];
          state.timedOutDomains = data.timed_out_domains || [];
        } else {
          data = await loadPage(() => loadTimeline(state.domain, state.scope, state.cursor));
          state.cursor = data.next_max_id || "";
          state.done = !data.next_max_id;
          state.unsupported = !data.supported;
          state.needsLogin = !!data.needs_login;
        }
        // "home" mode merges each configured/added instance's OWN
        // federated timeline (see browse_home's own docstring) with no
        // dedup on the backend -- the exact same post, posted or boosted
        // into view by more than one of those instances, previously
        // showed up as two adjacent identical cards (confirmed live
        // 2026-10-29, both carrying the same uri). Drop anything whose
        // uri is already in this feed, checked against every post loaded
        // so far (not just this page), so a duplicate can't resurface a
        // few pages later either -- state.posts always holds the real
        // current URIs across however many times loadMore has already
        // run, regardless of which source(s) ever sent it.
        const seenUris = new Set(state.posts.map((p) => p.uri));
        const freshPosts = data.posts.filter((p) => {
          if (!p.uri || !seenUris.has(p.uri)) { if (p.uri) seenUris.add(p.uri); return true; }
          return false;
        });
        state.posts = state.posts.concat(freshPosts);
      } catch (e) {
        // Previously silent -- a failed load (e.g. this bridge's own
        // widget session expiring mid-use, before api()'s own retry-once
        // fix existed/if that retry also fails) just marked the feed
        // "done" with zero explanation, rendering as a bare "Nothing to
        // show yet" indistinguishable from an instance that's genuinely
        // empty (confirmed live 2026-10-25). Not "done" either: one failed
        // page would end the feed for good. The list ends with the reason
        // and a Try again button instead.
        state.failed = e;
      } finally {
        state.loading = false;
        if (state === homeState) refreshHome();
      }
    }

    renderFeedList();

    function restoreScroll() {
      if (!state.scrollY) return;
      // Double rAF: the freshly-rendered posts need a layout pass before
      // the page is even tall enough to scroll to a saved position.
      requestAnimationFrame(() => requestAnimationFrame(() => window.scrollTo(0, state.scrollY)));
    }
    if (!state.posts.length) {
      loadMore().then(restoreScroll);
    } else {
      restoreScroll();
    }

    if (window.__homeScrollHandler) window.removeEventListener("scroll", window.__homeScrollHandler);
    window.__homeScrollHandler = () => { state.scrollY = window.scrollY; };
    window.addEventListener("scroll", window.__homeScrollHandler);

    if (window.__timelineObserver) window.__timelineObserver.disconnect();
    window.__timelineObserver = new IntersectionObserver((entries) => { if (entries[0].isIntersecting) loadMore(); });
    window.__timelineObserver.observe(sentinel);
  }

  // -- full-page profile (own identity, or any browsed/followed account) ----
  //
  // Takes over the content area like an ordinary social-app profile page
  // (not a popup) -- opened from a Browse search result, a post author/
  // booster, a Following-list entry, or the sidebar identity card.
  // currentTab itself never changes while this is showing (see render()),
  // so "Back" always returns to wherever you came from.

  // local: set when the profile was loaded from its instance, as its posts are then.
  function renderProfilePostFeed(page, actorId, author, local) {
    const feed = el("div", { class: "feed" });
    const sentinel = el("div");
    page.appendChild(el("div", { class: "profile-body" }, [feed, sentinel]));
    let cursor = "", loading = false, done = false, failure = null;
    function loadMorePosts(retry) {
      if (loading || done || (failure && !retry)) return;
      loading = true;
      if (failure) { failure.remove(); failure = null; }
      const viaBridge = () => api("/widget/api/browse/profile/timeline?actor_id=" + encodeURIComponent(actorId) + (cursor ? "&cursor=" + encodeURIComponent(cursor) : ""));
      // The two page differently: once one has begun, it goes on.
      loadPage(() => !local ? viaBridge() : direct.profilePosts(local.domain, local.id, cursor, browserLogins.token(local.domain)).catch((e) => {
        if (cursor) throw e;
        local = null;
        return viaBridge();
      }))
        .then((data) => {
          if (local) lookUpInMatrix(data.posts);
          data.posts.forEach((post) => { if (!local) post.author = author; feed.appendChild(renderLiveCard(post)); });
          cursor = data.next_cursor || "";
          done = !cursor;
        })
        .catch((e) => {
          failure = loadFailed(e, () => loadMorePosts(true));
          feed.appendChild(failure);
        })
        .finally(() => { loading = false; });
    }
    loadMorePosts();
    const observer = new IntersectionObserver((entries) => { if (entries[0].isIntersecting) loadMorePosts(); });
    observer.observe(sentinel);
  }

  function openImportFollowsModal() {
    const fileInput = el("input", { type: "file", accept: ".csv,.txt" });
    const body = modalBody("Import a follows list");
    body.appendChild(el("div", { class: "sub", text: "A Pleroma/Akkoma export (one @user@instance.org per line) or a Mastodon follows CSV." }));
    body.appendChild(el("div", { class: "row" }, [fileInput]));
    body.appendChild(modalActions([
        primaryButton("Import follows", async (e) => {
          const file = fileInput.files[0];
          if (!file) { toast("Choose a file first.", false); return; }
          e.target.disabled = true;
          try {
            const result = await api("/widget/api/import_follows", {
              method: "POST", headers: { "Content-Type": "text/plain" }, raw: file,
            });
            toast("Importing " + result.count + " follows -- a summary will be posted to your notifications room when it's done.", true);
            closeModal();
          } catch (err) {
            toast(err.message, false);
          } finally {
            e.target.disabled = false;
          }
        }),
    ]));
    openModal(body);
  }

  function openAccountProfile(actorId, handle, local) {
    if (!actorId && !handle && !local) return;
    profileView = { mode: "remote", actorId: actorId || null, handle: handle || null, local: local || null };
    threadView = null;
    render();
  }

  function openThreadView(uri, knownChildUri, localId, localDomain, reactions) {
    if (!uri) return;
    // knownChildUri: when navigating UP to an ancestor from a thread
    // already open, we just walked its own inReplyTo chain to get here,
    // so we already KNOW at least this one reply exists -- see
    // renderThreadPage's own chain.forEach, which supplies it. Passed
    // straight through to the backend so it's never at the mercy of
    // whatever reply-discovery happens to work (or doesn't) on that
    // instance (confirmed live 2026-10-25: a Pleroma post's own
    // Mastodon-API-context-search fallback can come up completely empty
    // even though a reply definitely exists, when the canonical AS2 id
    // clicked into isn't the same id its Mastodon API actually indexes
    // by -- see _fetch_context_descendant_pool's own comment).
    //
    // localId: this post's own Mastodon-API status id, when the post we
    // clicked from already knew it (a timeline card's own "local_id", or
    // one the PREVIOUS thread view's own counts resolution found for it
    // -- see _resolve_thread_counts). Lets the backend fetch guaranteed-
    // accurate reply/like/repost counts for this whole thread instead of
    // guessing an id from the URL, which only works for a pretty/flake-
    // id permalink, not a bare canonical AS2 id. localDomain: the instance
    // that id is of, which is asked for replies too.
    //
    // reactions: the ones already shown, for an instance (Misskey) that
    // can't be asked for them here.
    threadView = { uri: uri, knownChildUri: knownChildUri || null, localId: localId || null, localDomain: localDomain || null, reactions: reactions || [] };
    profileView = null;
    render();
  }

  // The "Profile" sidebar tab -- was reached by clicking the identity
  // card itself (now that whole button toggles the identity-switcher
  // dropdown instead, see renderIdentityCard), so this is a real tab
  // (dispatched from render() like Settings/Admin), not an overlay --
  // no "← Back", nowhere to go back TO from a top-level tab.
  // -- without a profile -----------------------------------------------------------

  const REPOSITORY = "https://github.com/Haven-Organization/matrix-appservice-activitypub";
  function openProfileTab() { currentTab = "profile"; profileView = null; threadView = null; createIdentityView = false; channelView = null; communityView = null; groupView = null; mobileMenuOpen = false; render(); }
  let myAvatar = null;
  function loadMyAvatar() {
    if (!myAvatar) {
      myAvatar = bridge.absent ? Promise.resolve("") : fetch(bridge.url("/widget/api/my_avatar"), { headers: { Authorization: "Bearer " + sessionId } })
        .then((res) => res.ok ? res.blob().then((data) => URL.createObjectURL(data)) : "").catch(() => "");
    }
    return myAvatar;
  }
  function renderNoProfile(app, options) {
    const p = ctx.profile;
    app.appendChild(profileAd(Object.assign({
      network: "fediverse", place: "the fediverse", name: p.display_name, handle: p.handle, avatar: loadMyAvatar(), access: p.access, problem: p.problem, custom: p.custom,
      domain: ctx.domain, server: (ctx.matrix_user_id || ctx.user || "").replace(/^[^:]*:/, ""), pitch: "With an ActivityPub bridge, you can post to Matrix and the fediverse all with one account.", repository: REPOSITORY,
    }, options)));
  }
  function renderSectionAd(app, p) {
    app.appendChild(sectionAd(Object.assign({
      action: primaryButton(ctx.profile.access === "eligible" ? "Create your profile first" : "How to get a profile", openProfileTab),
    }, p)));
  }

  function openCustomProfile() {
    const body = modalBody("Choose another name");
    const error = errorBox();
    const input = el("input", { type: "text", placeholder: "name" });
    const create = primaryButton("Create Profile", (e) => {
      if (!input.value.trim()) { error.show("Choose a name first."); return; }
      error.hide();
      createProfile(e.currentTarget, input.value.trim(), error.show).then((ok) => { if (ok) closeModal(); });
    });
    body.appendChild(el("div", { class: "sub", text: "Letters, numbers and underscores. Your handle will be @name@" + ctx.domain + "." }));
    body.appendChild(el("div", { class: "row" }, [input]));
    body.appendChild(error);
    body.appendChild(modalActions([plainButton("Cancel", closeModal), create]));
    openModal(body);
    setTimeout(() => input.focus(), 0);
  }
  // Resolves to whether it was made.
  function createProfile(btn, customId, onError) {
    if (btn) btn.disabled = true;
    return api("/widget/api/create_profile", { method: "POST", body: { custom_id: customId } })
      .then((data) => {
        if (data && data.ok === false) throw new Error(data.message || "Couldn't create a profile.");
        toast("Profile created.", true);
        return loadContext().then(() => true);
      })
      .catch((e) => { onError(e.message); return false; })
      .finally(() => { if (btn) btn.disabled = false; });
  }

  function renderOwnProfileTab(app) {
    if (!ctx.can_import) {
      renderNoProfile(app, { onDefault: (e) => createProfile(e.currentTarget, "", (message) => toast(message, false)), onCustom: openCustomProfile });
      return;
    }
    const page = bleedPage(null);
    page.appendChild(loadingNote());
    app.appendChild(page);

    function refresh() {
      return loadIdentityState().then(() => renderOwn(identityState.active));
    }
    function renderOwn(s) {
      page.innerHTML = "";
      if (!s) { page.appendChild(loadingNote("No identity yet.")); return; }
      function visibility(which, body, input) {
        input.disabled = true;
        api("/widget/api/visibility", { method: "POST", body: Object.assign({ username: s.username, which: which }, body) })
          .then(() => { toast("Done.", true); return refresh(); })
          .catch((e) => { toast(e.message, false); input.checked = !input.checked; })
          .finally(() => { input.disabled = false; });
      }
      const extra = [
        toggleRow("Hide followers", "", s.hide_followers, (on, input) => visibility("followers", { hidden: on }, input)),
        toggleRow("Hide following", "", s.hide_following, (on, input) => visibility("following", { hidden: on }, input)),
        toggleRow("Discoverable", "", s.discoverable, (on, input) => visibility("discoverable", { value: on }, input)),
      ];
      if (s.public_url) extra.push(el("a", { href: s.public_url, target: "_blank", rel: "noopener", text: "View public profile" }));
      page.appendChild(profileHeader({
        banner: s.banner_url, avatar: s.icon_url, name: s.display_name || s.handle, handle: s.handle, bio: s.summary, extra: extra,
        onBanner: async (file) => {
          try {
            await api("/widget/api/upload_banner?room_id=" + encodeURIComponent(s.room_id), {
              method: "POST", headers: { "Content-Type": file.type || "application/octet-stream" }, raw: file,
            });
            toast("Banner updated.", true);
            refresh();
          } catch (err) { toast(err.message, false); }
        },
        top: [el("div", { class: "profile-stats" }, [
          el("div", { class: "profile-stat", text: "Followers: " + s.followers_count }),
          el("div", { class: "profile-stat clickable", text: "Following: " + s.following_count, title: "Following", onclick: openFollowingList }),
        ])],
      }));
      renderProfilePostFeed(page, s.actor_id, { actor_id: s.actor_id, display_name: s.display_name || s.handle, handle: s.handle, avatar_url: s.icon_url, url: s.public_url });
    }
    refresh().catch(() => {
      page.innerHTML = "";
      page.appendChild(loadingNote("Couldn't load your profile."));
    });
  }

  function renderProfilePage(app, view) {
    const page = bleedPage(() => { profileView = null; render(); });
    const content = el("div", {}, [loadingNote()]);
    page.appendChild(content);
    app.appendChild(page);

    // remote account
    let actorId = view.actorId;
    function profileAction(path, p, btn) {
      if (btn) btn.disabled = true;
      api(path, { method: "POST", body: { handle: p.handle } })
        .then(() => { toast("Done.", true); return refresh(); })
        .catch((e) => { toast(e.message, false); if (btn && btn.type === "checkbox") btn.checked = !btn.checked; })
        .finally(() => { if (btn) btn.disabled = false; });
    }
    function renderRemote(p) {
      content.innerHTML = "";
      content.appendChild(profileHeader({
        banner: p.banner_url, avatar: p.avatar_url, name: p.display_name, nameHtml: p.display_name_html, handle: p.handle, bio: p.bio_html,
        top: ctx.profile.access === "none" ? [] : [
          small(plainButton("DM", (e) => profileAction("/widget/api/dm", p, e.currentTarget))),
          small(plainButton("Chat", (e) => profileAction("/widget/api/chat", p, e.currentTarget))),
          small(p.is_following
            ? dangerButton("Unfollow", (e) => profileAction("/widget/api/unfollow", p, e.currentTarget))
            : primaryButton("Follow", (e) => profileAction("/widget/api/follow", p, e.currentTarget))),
          p.room_id && ctx.is_admin ? moreMenu([{ label: "Replace room", confirm: REPLACE_ROOM, run: (btn) => roomAction("/widget/api/replace_room", p.room_id, null, btn) }], "More") : null,
        ].filter(Boolean),
        extra: (ctx.profile.access === "none" ? [] : [
          toggleRow("Mute", "", p.is_muted, (on, input) => profileAction(on ? "/widget/api/mute" : "/widget/api/unmute", p, input)),
          el("div", { class: "row" }, [
            small(p.is_blocked
              ? plainButton("Unblock", (e) => profileAction("/widget/api/unblock", p, e.currentTarget))
              : dangerButton("Block", withConfirm(
                  "Block this account? This cuts any follow and kicks you from their rooms.",
                  (btn) => profileAction("/widget/api/block", p, btn)
                ))),
          ]),
          p.room_id && (p.is_following || ctx.is_admin) ? el("div", { class: "row" }, backfillItems(p.room_id).filter(Boolean).map((it) => small(plainButton(it.label.replace("…", ""), (e) => it.run(e.currentTarget))))) : null,
        ]).concat([el("a", { href: p.url, target: "_blank", rel: "noopener", text: "View on their instance" })]),
      }));
      if (p.has_posts) {
        renderProfilePostFeed(content, p.actor_id, { actor_id: p.actor_id, display_name: p.display_name, display_name_html: p.display_name_html, handle: p.handle, avatar_url: p.avatar_url, url: p.url }, p.local);
      }
    }
    function refresh() {
      return loadProfile(actorId, view.local).then((p) => { renderRemote(p); return p; });
    }
    // No actor id up front -- just a handle, from a source that can't
    // give us a cross-instance actor id of its own (a Misskey-family
    // remote author; see renderPostCard's own comment). Resolve one via
    // the same live WebFinger lookup the search box's exact "@user@host"
    // search already does, then load the profile normally -- the
    // "Loading…" placeholder above covers this extra round trip too.
    function resolveThenRefresh() {
      return api("/widget/api/browse/search?q=" + encodeURIComponent(view.handle)).then((data) => {
        const account = data.accounts && data.accounts[0];
        if (!account || !account.actor_id) throw new Error("Couldn't find that account.");
        actorId = account.actor_id;
        return refresh();
      });
    }
    (view.local ? refresh().catch((e) => { if (e.undecided || actorId || !view.handle) throw e; view.local = null; return resolveThenRefresh(); }) : actorId ? refresh() : resolveThenRefresh()).catch((e) => {
      content.innerHTML = "";
      content.appendChild(e.undecided ? loadFailed(e, render) : loadingNote("Couldn't load that profile."));
    });
  }

  // -- thread view (ancestors up to the root, the post, its replies) -------

  function renderThreadPage(app, view) {
    const page = bleedPage(() => { threadView = null; render(); });
    const content = el("div", {}, [loadingNote()]);
    page.appendChild(content);
    app.appendChild(page);

    const qs = "uri=" + encodeURIComponent(view.uri) +
      (view.knownChildUri ? "&known_child_uri=" + encodeURIComponent(view.knownChildUri) : "") +
      (view.localId ? "&local_id=" + encodeURIComponent(view.localId) : "") +
      (view.localId && view.localDomain ? "&local_domain=" + encodeURIComponent(view.localDomain) : "");
    loadThread(view, qs).then((data) => {
      content.innerHTML = "";
      if (!data.post) { content.appendChild(loadingNote("Couldn't load that post.")); return; }
      if (!(data.post.reactions || []).length) data.post.reactions = view.reactions;
      // Ancestors + the focused post form one connected chain, up to the
      // thread root (or as far back as this bridge could resolve).
      const chain = (data.ancestors || []).concat([data.post]);
      const cards = [];
      chain.forEach((p, i) => {
        const isFocus = i === chain.length - 1;
        // The next link down this SAME chain is a real, already-known
        // reply to p -- see openThreadView's own comment for why this
        // gets threaded through on click instead of trusting reply-
        // discovery alone once p becomes the new focus.
        const knownChildUri = !isFocus && chain[i + 1] ? chain[i + 1].uri : null;
        // Defensive floor, on top of the backend's own more accurate
        // counts resolution (_resolve_thread_counts): if THAT couldn't
        // resolve real counts for this ancestor either, the chain itself
        // still proves at least one reply exists (the next link down),
        // so the displayed count should never read lower than that.
        if (knownChildUri && p.counts && (p.counts.replies || 0) < 1) {
          p.counts = Object.assign({}, p.counts, { replies: 1 });
        }
        cards.push(renderLiveCard(p, { focused: isFocus, knownChildUri: knownChildUri }));
      });
      const focus = cards.pop();
      content.appendChild(threadLayout(cards, focus, (data.replies || []).map((reply) => ({
        post: renderLiveCard(reply),
        // The focused post's author went on answering this reply.
        answer: reply.op_reply ? renderLiveCard(reply.op_reply) : null,
      }))));
    }).catch((e) => {
      content.innerHTML = "";
      content.appendChild(pageFailed(e, "Couldn't load that thread.", render));
    });
  }

  function openFollowingList() {
    const body = modalBody("Following");
    const content = el("div", {}, [el("div", { class: "muted", text: "Loading…" })]);
    body.appendChild(content);
    openModal(body);
    function load() {
      api("/widget/api/following").then((data) => {
        content.innerHTML = "";
        content.appendChild(el("div", { class: "row" }, [
          small(plainButton("Import Follows", () => openImportFollowsModal())),
        ]));
        if (!data.following.length) { content.appendChild(el("div", { class: "muted", text: "Not following anyone yet." })); return; }
        content.appendChild(el("div", { class: "list" }, data.following.map((f) =>
          el("div", { class: "list-item" }, [
            el("span", { class: "grow name clickable", text: f.display_name || f.handle, onclick: () => { closeModal(); openAccountProfile(f.actor_id); } }),
            small(plainButton("Unfollow", (e) => doAction("/widget/api/unfollow", { handle: f.handle }, e.currentTarget).then(load))),
          ])
        )));
      }).catch(() => { content.innerHTML = ""; content.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }
    load();
  }

  // -- instance sign-in (OAuth + password fallback) --------------------------

  // Where the page loads an instance itself, it signs in there itself too,
  // and the token stays in this browser.
  function signsInDirectly(domain) { return isDomain(domain) && (outsider || permission.choice([domain]) === true); }

  function startOAuthLogin(domain, btn, onDone) {
    if (!domain) { toast("Enter an instance domain first.", false); return; }
    if (btn) btn.disabled = true;
    if (signsInDirectly(domain)) {
      familyOf(domain, bridgeSoftware).then((family) => {
        if (!family) throw new Error("Sign-in isn't available for " + domain + ".");
        return browserLogins.withOAuth(domain, family,
          () => api("/widget/api/direct_login/start", { method: "POST" }).then((d) => d.state),
          (state) => api("/widget/api/direct_login/code?state=" + encodeURIComponent(state)),
          (url) => window.open(url, "fediverse-bridge-login", "width=500,height=700"));
      }).then(() => { toast("Signed in.", true); if (onDone) onDone(); })
        .catch((e) => toast(e.message, false))
        .finally(() => { if (btn) btn.disabled = false; });
      return;
    }
    api("/widget/api/browse/login/start", { method: "POST", body: { domain: domain } })
      .then((data) => {
        window.open(data.authorize_url, "fediverse-bridge-login", "width=500,height=700");
        let settled = false;
        let pollTimer = null;
        function finish(ok) {
          if (settled) return;
          settled = true;
          window.removeEventListener("message", onMessage);
          if (pollTimer) clearInterval(pollTimer);
          if (btn) btn.disabled = false;
          if (ok) { toast("Signed in.", true); if (onDone) onDone(); }
        }
        function onMessage(ev) {
          if (!ev.data || ev.data.type !== "fediverse-bridge-login") return;
          if (ev.data.ok) finish(true);
          else { toast("Sign-in failed or was cancelled.", false); finish(false); }
        }
        window.addEventListener("message", onMessage);
        // The OAuth tab posts a message back on success, but that relies
        // on window.opener/postMessage surviving a sandboxed widget
        // iframe, which isn't always reliable -- observed live: the tab
        // closed itself but the timeline never refreshed until Browse was
        // clicked again. Poll for the login actually landing as a
        // fallback instead of only ever waiting to be told.
        let attempts = 0;
        pollTimer = setInterval(() => {
          attempts++;
          if (attempts > 60) { finish(false); return; }
          api("/widget/api/browse/login/list").then((d) => {
            if ((d.logins || []).some((l) => l.domain === domain)) finish(true);
          }).catch(() => {});
        }, 2000);
      })
      .catch((e) => { toast(e.message, false); if (btn) btn.disabled = false; });
  }

  // The one-click "Sign in" a Whole Known Network source notice offers
  // (see renderFeedList's own needsLoginDomains branch) has no room to
  // show both OAuth and username/password inline the way the single-
  // instance "needs sign-in" placeholder does -- this is that same choice
  // in a popup instead, reusing startOAuthLogin/openPasswordLoginForm
  // verbatim rather than a second, parallel sign-in implementation.
  async function openSignInModal(domain, onDone) {
    if (isDomain(domain) && domain !== known().domain && permission.choice([domain]) === null) {
      try { await permission.ask([domain], true); } catch (e) { return; } // closed without an answer
    }
    const body = modalBody("Sign in to " + domain);
    if (signsInDirectly(domain)) body.appendChild(el("div", { class: "sub", text: "You'll be signed in from this browser only: the bridge never sees the token." }));
    body.appendChild(modalActions([
      primaryButton("Sign in with OAuth", (e) => startOAuthLogin(domain, e.target, () => { closeModal(); if (onDone) onDone(); })),
    ]));
    body.appendChild(modalActions([
      plainButton("Use username/password instead", () => { closeModal(); openPasswordLoginForm(domain, onDone); }),
    ]));
    openModal(body);
  }

  function openPasswordLoginForm(domain, onDone) {
    const body = modalBody("Sign in with username & password");
    const domainInput = el("input", { type: "text", value: domain || "", placeholder: "instance.example" });
    const userInput = el("input", { type: "text", placeholder: "username" });
    const passInput = el("input", { type: "password", placeholder: "password" });
    body.appendChild(el("div", { class: "sub", text: "Prefer OAuth above when the instance supports it -- your password goes directly to that instance over HTTPS and is never stored here, only the resulting access token is." }));
    body.appendChild(el("div", { class: "row" }, [field("Instance", domainInput)]));
    body.appendChild(el("div", { class: "row" }, [field("Username", userInput), field("Password", passInput)]));
    body.appendChild(modalActions([
      primaryButton("Sign in", (e) => {
        if (!domainInput.value.trim() || !userInput.value || !passInput.value) return;
        e.target.disabled = true;
        const where = domainInput.value.trim();
        (signsInDirectly(where) ? browserLogins.withPassword(where, userInput.value, passInput.value) : api("/widget/api/browse/login/password", {
          method: "POST",
          body: { domain: where, username: userInput.value, password: passInput.value },
        }))
          .then(() => { toast("Signed in.", true); closeModal(); if (onDone) onDone(); })
          .catch((err) => toast(err.message, false))
          .finally(() => { e.target.disabled = false; });
      }),
    ]));
    openModal(body);
  }

  function renderSourcesCard(app) {
    const domains = [...new Set(instances.all().concat(Object.keys(permission.answered())))]
      .filter((d) => isDomain(d) && d !== known().domain);
    if (!domains.length) return;
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Where posts come from" }),
      el("div", { class: "sub", text: "Instances whose posts this page loads itself: faster, and they see your IP address. " + (outsider ? "The others aren't shown." : "The bridge's server loads the others for you, and any you're signed in to through it.") }),
      ...domains.map((d) => toggleRow("Load straight from " + d, "", permission.choice([d]) === true, (on) => permission.choose([d], on))),
    ]));
  }

  function renderInstanceLoginsCard(app) {
    const list = el("div", { class: "list" }, [el("div", { class: "muted", text: "Loading…" })]);
    const domainInput = el("input", { type: "text", placeholder: "instance.example" });
    function loadLogins() {
      (outsider ? Promise.resolve([]) : loadBridgeLogins()).then((logins) => {
        const own = Object.entries(browserLogins.all());
        list.innerHTML = "";
        if (!logins.length && !own.length) list.appendChild(el("div", { class: "muted", text: "Not signed into any instance yet." }));
        own.forEach(([domain, l]) => list.appendChild(el("div", { class: "list-item" }, [
          el("div", { class: "meta" }, [
            el("div", { class: "name", text: domain }),
            el("div", { class: "handle", text: (l.handle ? l.handle + " · " : "") + "in this browser" }),
          ]),
          small(plainButton("Log out", (e) => { e.currentTarget.disabled = true; browserLogins.signOut(domain).finally(loadLogins); })),
        ])));
        logins.forEach((l) => {
          list.appendChild(el("div", { class: "list-item" }, [
            el("div", { class: "meta" }, [
              el("div", { class: "name", text: l.domain }),
              el("div", { class: "handle", text: (l.account_handle ? l.account_handle + " · " : "") + l.auth_method }),
            ]),
            browserLogins.token(l.domain) ? null : small(plainButton("Sign in here", () => openSignInModal(l.domain, loadLogins))),
            small(plainButton("Log out", (e) => doAction("/widget/api/browse/login/logout", { domain: l.domain }, e.currentTarget).then(loadLogins))),
          ]));
        });
        list.appendChild(el("div", { class: "list-item" }, [
          domainInput,
          primaryButton("Sign in", () => {
            const domain = domainInput.value.trim();
            if (!domain) { toast("Enter an instance domain first.", false); return; }
            openSignInModal(domain, () => { domainInput.value = ""; loadLogins(); });
          }),
        ]));
      }).catch(() => {});
    }
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Instance sign-ins" }),
      el("div", { class: "sub", text: "Sign in to view a locked-down instance's timeline or search in the Browse/Home tabs." }),
      list,
    ]));
    loadLogins();
  }

  // -- Room recovery -------------------------------------------------------
  //
  // Per-room-type status (Open/Rejoin/Not Created) for the three bridge-
  // managed rooms tied to this account, replacing the old single blanket
  // "Rejoin my rooms" button -- see widget_recovery_rooms' own docstring
  // for why "profile" here means the ACTIVE identity specifically.

  const _RECOVERY_ROWS = [
    { kind: "profile", label: "Profile Room" },
    { kind: "notifications", label: "Notifications Room" },
    { kind: "space", label: "Space" },
  ];

  // What else there is to do with one of these rooms.
  function recoveryMenu(row, info, reload) {
    const replace = (question) => ({ label: "Replace room", confirm: question, run: (btn) => roomAction("/widget/api/replace_room", info.room_id, null, btn, reload) });
    if (row.kind === "profile" && info.status === "not_created") {
      return moreMenu([{ label: "Link a room", run: (btn) => rooms.pick("Link a room", "What you post in it is then published on the fediverse. You and the bot have to be in it, and the bot asks you to confirm there.")
        .then((room) => { if (room) roomAction("/widget/api/link_profile", room.room_id, null, btn, reload); }) }], row.label + " actions");
    }
    if (row.kind === "space" && info.room_id) return moreMenu([replaceSpace("/widget/api/replace_space", {}, reload)], row.label + " actions");
    if (info.status !== "open") return null;
    if (row.kind === "profile") {
      return moreMenu([
        replace(REPLACE_ROOM),
        { label: "Unlink profile", danger: true, confirm: unlinkProfile(info.identity), run: (btn) => roomAction("/widget/api/unlink_profile", info.room_id, null, btn, reload) },
        { label: "Delete profile", danger: true, confirm: deleteProfile(info.identity), run: (btn) => roomAction("/widget/api/delete_profile", info.room_id, null, btn, reload) },
      ], row.label + " actions");
    }
    if (row.kind === "notifications") return moreMenu([replace(REPLACE_NOTIFICATIONS)], row.label + " actions");
    return null;
  }

  function renderRoomRecoveryCard(app) {
    const list = el("div", { class: "list" }, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Room recovery" }),
      el("div", { class: "sub", text: "Locked out of one of these? Re-invite yourself. Each one's … menu has advanced options for managing it." }),
      list,
    ]));

    function load() {
      api("/widget/api/recovery_rooms").then((data) => {
        list.innerHTML = "";
        _RECOVERY_ROWS.forEach((row) => {
          const info = data[row.kind] || { room_id: null, status: "not_created" };
          const meta = el("div", { class: "meta" }, [
            el("div", { class: "name", text: row.label }),
            info.identity ? el("div", { class: "note", text: "For " + info.identity }) : null,
            info.room_id ? el("div", { class: "mono muted", text: info.room_id }) : null,
          ]);
          let actionBtn;
          if (info.status === "open") {
            actionBtn = linkButton("Open", matrixToUrl(info.room_id, null));
          } else if (info.status === "not_created") {
            actionBtn = plainButton("Not Created");
            actionBtn.disabled = true;
          } else {
            actionBtn = plainButton("Rejoin", (e) => {
              e.target.disabled = true;
              api("/widget/api/rejoin_room", { method: "POST", body: { kind: row.kind } })
                .then(() => { toast("Invited -- check your rooms.", true); load(); })
                .catch((err) => { toast(err.message, false); e.target.disabled = false; });
            });
          }
          list.appendChild(el("div", { class: "list-item" }, [meta, small(actionBtn), recoveryMenu(row, info, load)]));
        });
      }).catch(() => {
        list.innerHTML = "";
        list.appendChild(el("div", { class: "muted", text: "Couldn't load." }));
      });
    }
    load();
  }

  // -- Settings ---------------------------------------------------------------
  //
  // Everything left over once identity switching/creation moved to the
  // sidebar card and profile display/visibility/banner moved to "My
  // Profile": account-wide, not-room-bound, not identity-display tools.

  function renderSettingsTab(app) {
    if (!ctx.has_profile) { // only what's for anyone browsing
      renderSourcesCard(app);
      renderInstanceLoginsCard(app);
      return;
    }
    app.appendChild(pillTabs([
      { label: "General", icon: "settings", active: settingsSubTab === "general", onclick: () => { settingsSubTab = "general"; render(); } },
      { label: "Notifications", icon: "notifications", active: settingsSubTab === "notifications", onclick: () => { settingsSubTab = "notifications"; render(); } },
    ]));
    if (settingsSubTab === "notifications") renderNotificationSettings(app);
    else renderGeneralSettings(app);
  }

  // Settings > Notifications: which of the bot's notifications you get,
  // and whether they mention you. One toggle per preference, as ";set".
  function renderNotificationSettings(app) {
    const card = el("div", { class: "section" }, [
      el("h2", { text: "Notifications" }),
      el("div", { class: "sub", text: "What the bot tells you about in your Fediverse Notifications room. The same settings as \"" + (ctx.command_prefix || ";") + "set\"." }),
      el("div", { class: "muted", text: "Loading…" }),
    ]);
    app.appendChild(card);
    renderToggles(card, "/widget/api/notification_settings", 2, "Couldn't load your notification settings.");
  }

  // Settings > General: preferences that aren't about notifications.
  function renderPreferencesCard(app) {
    const card = el("div", { class: "section" }, [el("h2", { text: "Posting" })]);
    app.appendChild(card);
    renderToggles(card, "/widget/api/general_settings", 1, "Couldn't load your settings.");
  }

  // One toggle per preference, below the card's first ``keep`` nodes.
  function renderToggles(card, path, keep, failed) {
    function clear() { while (card.childNodes.length > keep) card.removeChild(card.lastChild); }
    function load() {
      api(path).then((data) => {
        clear();
        if (!data.has_identity) {
          card.appendChild(el("div", { class: "muted", text: "Create your fediverse profile first (General)." }));
          return;
        }
        for (const s of data.settings) {
          card.appendChild(toggleRow(s.label, s.description, s.value, (on, input) => {
            input.disabled = true;
            api(path, { method: "POST", body: { key: s.key, value: on } })
              .then(() => toast("Done.", true))
              .catch((err) => { toast(err.message, false); input.checked = !on; })
              .finally(() => { input.disabled = false; });
          }));
        }
      }).catch((e) => {
        clear();
        card.appendChild(el("div", { class: "muted", text: e.message || failed }));
      });
    }
    load();
  }

  function renderGeneralSettings(app) {
    renderPreferencesCard(app);
    renderSourcesCard(app);
    renderInstanceLoginsCard(app);
    renderRoomRecoveryCard(app);

    const leaveCard = el("div", { class: "section" }, [
      el("h2", { text: "Leave unfollowed rooms" }),
      el("div", { class: "sub", text: "Remove yourself from every Remote User Room for an account none of your identities follow." }),
      el("div", { class: "row" }, [
        plainButton("Preview", async (e) => {
          e.target.disabled = true;
          try {
            const data = await api("/widget/api/leave_unfollowed/preview");
            const old = leaveCard.querySelector("#leave-unfollowed-result");
            if (old) old.remove();
            const result = el("div", { id: "leave-unfollowed-result" });
            if (data.unreliable) {
              const reasonText = data.reason
                ? "Couldn't reliably check right now: " + data.reason + " (ask the bridge operator to look into this -- it's not something you can fix yourself)."
                : "Couldn't reliably check right now -- try again shortly.";
              result.appendChild(el("div", { class: "muted", text: reasonText }));
            } else if (!data.rooms.length) {
              result.appendChild(el("div", { class: "muted", text: "Nothing to leave." }));
            } else {
              const shown = data.rooms.slice(0, 10);
              result.appendChild(el("div", { class: "list" }, shown.map((r) =>
                el("div", { class: "list-item" }, [el("span", { text: r.handle })])
              )));
              if (data.rooms.length > shown.length) {
                result.appendChild(el("div", { class: "muted", text: "...and " + (data.rooms.length - shown.length) + " more" }));
              }
              result.appendChild(el("div", { class: "row" }, [
                dangerButton("Leave " + data.rooms.length + " unfollowed room" + (data.rooms.length === 1 ? "" : "s"),
                  withConfirm(
                    "Remove yourself from " + data.rooms.length + " room(s)? This cannot be undone.",
                    async (btn) => {
                      btn.disabled = true;
                      try {
                        await api("/widget/api/leave_unfollowed/execute", {
                          method: "POST", body: {},
                        });
                        toast("Done.", true);
                        // Replace the now-stale room list + button directly --
                        // this panel is built outside the normal render()
                        // cycle, so loadContext() alone wouldn't touch it and
                        // it would otherwise keep showing the pre-leave list,
                        // looking exactly like the click had done nothing
                        // (confirmed live 2026-10-24).
                        result.innerHTML = "";
                        result.appendChild(el("div", { class: "muted", text: "Left " + data.rooms.length + " room(s)." }));
                      } catch (err) {
                        toast(err.message, false);
                        btn.disabled = false;
                      }
                    }
                  )
                ),
              ]));
            }
            leaveCard.appendChild(result);
          } catch (err) {
            toast(err.message, false);
          } finally {
            e.target.disabled = false;
          }
        }),
      ]),
    ]);
    app.appendChild(leaveCard);
  }

  // -- Publish (PeerTube channels + Lemmy communities) ------------------------

  // -- Channels / Communities: shared list+create pattern ---------------

  function openCreateEntityModal(title, sub, createPath, onCreated) {
    const idInput = el("input", { type: "text", placeholder: "id (e.g. my-show)" });
    const nameInput = el("input", { type: "text", placeholder: "Display name (optional)" });
    const identitySelect = identityState.identities.length > 1
      ? dropdown(identityState.identities.map((i) => ({ value: i.username, label: i.display_name || i.handle })), identityState.identities[0].username, null, "Identity")
      : null;
    const row = [idInput, nameInput];
    if (identitySelect) row.push(identitySelect);
    const body = modalBody(title);
    body.appendChild(el("div", { class: "sub", text: sub }));
    body.appendChild(el("div", { class: "row" }, row));
    body.appendChild(modalActions([
      primaryButton("Create", (e) => {
        if (!idInput.value.trim()) return;
        doAction(createPath, {
          id: idInput.value.trim(),
          display_name: nameInput.value.trim(),
          as_identity: identitySelect ? identitySelect.value : "",
        }, e.target).then(() => { closeModal(); if (onCreated) onCreated(); });
      }),
    ]));
    openModal(body);
    setTimeout(() => idInput.focus(), 0);
  }

  function entityTile(e, onOpen) {
    return tile({
      avatar: e.icon_url, banner: e.banner_url, name: e.display_name || e.username || e.handle, handle: "@" + e.handle,
      foot: e.foot, action: small(linkButton("Open", matrixToUrl(e.room_id, null))),
    }, onOpen);
  }

  function renderChannelsTab(app) {
    if (!ctx.peertube_channels_enabled) { placeholder(app, "PeerTube channels aren't enabled on this bridge."); return; }
    const ad = { icon: "video-call", title: "Channels", text: "Host your own video channel, followed from PeerTube and the rest of the fediverse.", points: ["Upload videos from the widget, and edit or unpublish them later", "Anyone on the fediverse can follow and comment", "Its comments and likes arrive in your room"] };
    if (!ctx.has_profile) { renderSectionAd(app, ad); return; }
    const list = el("div", { class: "tile-grid" }, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(el("div", { class: "section" }, [
      sectionHead("PeerTube Channels", [
        primaryButton("Create Channel", () => openCreateEntityModal(
          "Create a channel", "Hosts a PeerTube-compatible video channel as a Matrix room.",
          "/widget/api/channels/create", () => render(),
        )),
      ]),
      list,
    ]));
    api("/widget/api/channels").then((data) => {
      list.innerHTML = "";
      if (!data.channels.length) { if (!ctx.can_import) { app.innerHTML = ""; renderSectionAd(app, ad); return; } list.appendChild(el("div", { class: "muted", text: "No channels yet." })); return; }
      data.channels.forEach((c) => {
        list.appendChild(entityTile(c, () => openChannelPage(c.username)));
      });
    }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
  }

  function renderCommunitiesTab(app) {
    if (!ctx.lemmy_community_hosting_enabled) { placeholder(app, "Lemmy communities aren't enabled on this bridge."); return; }
    const ad = { icon: "group", title: "Communities", text: "Run a forum-style community that people on Lemmy and the fediverse can join.", points: ["Posts and comments, threaded in a Matrix room", "Subscribers from any Lemmy instance", "You moderate it from Matrix"] };
    if (!ctx.has_profile) { renderSectionAd(app, ad); return; }
    const list = el("div", { class: "tile-grid" }, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(el("div", { class: "section" }, [
      sectionHead("Lemmy Communities", [
        primaryButton("Create Community", () => openCreateEntityModal(
          "Create a community", "Hosts a Lemmy-compatible community as a Matrix room.",
          "/widget/api/communities/create", () => render(),
        )),
      ]),
      list,
    ]));
    api("/widget/api/communities").then((data) => {
      list.innerHTML = "";
      if (!data.communities.length) { if (!ctx.can_import) { app.innerHTML = ""; renderSectionAd(app, ad); return; } list.appendChild(el("div", { class: "muted", text: "No communities yet." })); return; }
      data.communities.forEach((c) => {
        list.appendChild(entityTile(c, () => openCommunityPage(c.username)));
      });
    }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
  }

  // -- Groups (FEP-1b12 flat-chat groups) -- unlike Channels/Communities,
  // this list combines groups this account HOSTS with ones it FOLLOWS/
  // mirrors (see widget_groups' own docstring); "Join a group" reuses
  // the exact same /widget/api/follow endpoint the ordinary "Follow"
  // button elsewhere already calls, since _handle_follow itself is what
  // recognizes a remote FEP-1b12 Group and mirrors it.

  function openJoinGroupModal(onJoined) {
    const body = modalBody("Join a group");
    const handleInput = el("input", { type: "text", placeholder: "@user@instance.example or a group URL" });
    body.appendChild(el("div", { class: "sub", text: "Paste the group's fediverse handle or profile URL." }));
    body.appendChild(el("div", { class: "row" }, [field("Group", handleInput)]));
    body.appendChild(modalActions([
      primaryButton("Join", (e) => {
        if (!handleInput.value.trim()) return;
        doAction("/widget/api/follow", { handle: handleInput.value.trim() }, e.target)
          .then(() => { closeModal(); if (onJoined) onJoined(); });
      }),
    ]));
    openModal(body);
    setTimeout(() => handleInput.focus(), 0);
  }

  function renderGroupsTab(app) {
    if (!ctx.groups_enabled) { placeholder(app, "Groups aren't enabled on this bridge."); return; }
    const ad = { icon: "chat", title: "Groups", text: "Create or join group chats that work across the fediverse.", points: ["Everyone in the group sees every message", "Members from other instances take part", "It's an ordinary Matrix room on your side"] };
    if (!ctx.has_profile) { renderSectionAd(app, ad); return; }
    const list = el("div", { class: "tile-grid" }, [el("div", { class: "muted", text: "Loading…" })]);
    const headerButtons = [
      primaryButton("Create Group", () => openCreateEntityModal(
        "Create a group", "Hosts a flat-chat FEP-1b12 group as a Matrix room -- just post a message to send it.",
        "/widget/api/groups/create", () => render(),
      )),
      primaryButton("Join a Group", () => openJoinGroupModal(() => render())),
    ];
    app.appendChild(el("div", { class: "section" }, [
      sectionHead("Groups", [
        ...headerButtons,
      ]),
      list,
    ]));
    api("/widget/api/groups").then((data) => {
      list.innerHTML = "";
      if (!data.groups.length) { if (!ctx.can_import) { app.innerHTML = ""; renderSectionAd(app, ad); return; } list.appendChild(el("div", { class: "muted", text: "No groups yet." })); return; }
      data.groups.forEach((g) => {
        list.appendChild(entityTile(
          Object.assign({ foot: g.kind === "hosted" ? "Hosted here" : "Joined" }, g),
          g.kind === "hosted" ? () => openGroupPage(g.username) : null,
        ));
      });
    }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
  }

  function openGroupPage(username) {
    groupView = { username: username };
    profileView = null; threadView = null; createIdentityView = false; channelView = null; communityView = null;
    render();
  }

  function renderGroupPage(app, view) {
    const page = bleedPage(() => { groupView = null; currentTab = "groups"; render(); });
    const content = el("div", {}, [loadingNote()]);
    page.appendChild(content);
    app.appendChild(page);
    api("/widget/api/groups/" + encodeURIComponent(view.username)).then((g) => {
      const extra = [];
      if (g.is_owner) {
        extra.push(el("div", { class: "sub", text: "You created this group. Just post a message in its room to send it: no title, no special formatting." }));
      }
      if (g.is_owner || ctx.is_admin) {
        extra.push(small(dangerButton("Delete group", () => openDeleteGroupModal(g, () => { groupView = null; currentTab = "groups"; render(); }))));
      }
      content.innerHTML = "";
      content.appendChild(profileHeader({
        banner: g.banner_url, avatar: g.icon_url, name: g.display_name || g.handle, handle: "@" + g.handle, bio: g.summary,
        top: [
          small(linkButton("View public page", g.public_url)),
          small(linkButton("Open", matrixToUrl(g.room_id, null))),
        ],
        extra: extra,
      }));
    }).catch((e) => {
      content.innerHTML = "";
      content.appendChild(loadingNote(e.message || "Couldn't load that group."));
    });
  }

  function openDeleteGroupModal(group, onDeleted) {
    const body = modalBody("Delete " + (group.display_name || group.handle) + "?");
    body.appendChild(el("div", { class: "sub" }, [
      el("p", { text: "This cannot be undone. Deleting this group will:" }),
      el("ul", {}, [
        el("li", { text: "Notify its followers with a signed Delete, so their side actually cleans up." }),
        el("li", { text: "Rename its room to end in \" (Deleted)\"." }),
        el("li", { text: "Permanently erase its fediverse identity -- keys, followers, all of it." }),
      ]),
      el("p", { text: "The room itself is left alone -- it can keep being used as an ordinary Matrix room, or be left whenever you like." }),
    ]));
    body.appendChild(modalActions([
      plainButton("Cancel", closeModal),
      dangerButton("Delete permanently", (e) => {
        e.target.disabled = true;
        api("/widget/api/groups/" + encodeURIComponent(group.username) + "/delete", { method: "POST", body: {} })
          .then(() => { toast("Group deleted.", true); })
          .catch((err) => { toast(err.message || "Could not delete that group.", false); e.target.disabled = false; })
          .finally(() => { closeModal(); if (onDeleted) onDeleted(); });
      }),
    ]));
    openModal(body);
  }

  // -- Guilds (Shoot guild bridging): join via invite code, list joined
  //    guilds, leave, and (admin-only) manage each guild's own stored
  //    invite code -- the widget equivalent of ;joinguild/;leaveguild/
  //    ;refresh guild invite. ----------------------------------------

  function openJoinGuildModal(onJoined) {
    const body = modalBody("Join a guild");
    const codeInput = el("input", { type: "text", placeholder: "Invite code" });
    const domainInput = el("input", { type: "text", placeholder: "guild.example.com" });
    body.appendChild(el("div", { class: "sub", text: "Paste the invite code someone shared with you, and the guild's own domain." }));
    body.appendChild(el("div", { class: "row" }, [codeInput]));
    body.appendChild(el("div", { class: "row" }, [field("Guild domain", domainInput)]));
    const error = errorBox();
    body.appendChild(error);
    const submitBtn = primaryButton("Join", () => {
      error.hide();
      const code = codeInput.value.trim();
      const domain = domainInput.value.trim();
      if (!code || !domain) { error.show("Both a code and a domain are required."); return; }
      submitBtn.disabled = true;
      api("/widget/api/guilds/join", { method: "POST", body: { code: code, domain: domain } })
        .then(() => { toast("Join request sent -- you'll be notified once it's confirmed.", true); closeModal(); if (onJoined) onJoined(); })
        .catch((e) => { error.show(e.message); })
        .finally(() => { submitBtn.disabled = false; });
    });
    body.appendChild(modalActions([submitBtn]));
    openModal(body);
    setTimeout(() => codeInput.focus(), 0);
  }

  function openLeaveGuildModal(guild, onLeft) {
    const body = modalBody("Leave " + guild.name + "?");
    body.appendChild(el("div", { class: "sub", text: "This drops it on this bridge's own side. Its Space and Channel rooms are untouched -- leave them yourself in Matrix if you don't want them anymore." }));
    body.appendChild(modalActions([
      plainButton("Cancel", closeModal),
      dangerButton("Leave", (e) => {
        e.target.disabled = true;
        api("/widget/api/guilds/leave", { method: "POST", body: { guild_actor_id: guild.guild_actor_id } })
          .then((data) => { toast((data && data.message) || "Left.", true); })
          .catch((err) => { toast(err.message || "Could not leave that guild.", false); })
          .finally(() => { closeModal(); if (onLeft) onLeft(); });
      }),
    ]));
    openModal(body);
  }

  function openGuildInviteCodeModal(guild) {
    const body = modalBody("Invite code: " + guild.name);
    body.appendChild(el("div", { class: "sub", text: "Setting this lets anyone who joins this guild's Matrix Space (or one of its Channel rooms) join the guild over ActivityPub automatically -- no “Join Guild” needed from them. Also resyncs any current member who hasn't joined yet." }));
    const codeInput = el("input", { type: "text", placeholder: "Invite code" });
    const domainInput = el("input", { type: "text", placeholder: "guild.example.com", value: guild.guild_actor_id ? (new URL(guild.guild_actor_id)).hostname : "" });
    const loadingNote = el("div", { class: "sub", text: "Loading current code…" });
    body.appendChild(loadingNote);
    body.appendChild(el("div", { class: "row" }, [codeInput]));
    body.appendChild(el("div", { class: "row" }, [field("Guild domain", domainInput)]));
    api("/widget/api/guilds/invite_code?guild_actor_id=" + encodeURIComponent(guild.guild_actor_id))
      .then((data) => {
        loadingNote.remove();
        if (data.code) { codeInput.value = data.code; domainInput.value = data.domain || domainInput.value; }
      })
      .catch(() => { loadingNote.textContent = "Couldn't load the current code."; });
    const error = errorBox();
    body.appendChild(error);
    const submitBtn = primaryButton("Save", () => {
      error.hide();
      const code = codeInput.value.trim();
      const domain = domainInput.value.trim();
      if (!code || !domain) { error.show("Both a code and a domain are required."); return; }
      submitBtn.disabled = true;
      api("/widget/api/guilds/invite_code", {
        method: "POST", body: { guild_actor_id: guild.guild_actor_id, code: code, domain: domain },
      }).then((data) => {
        if (data && data.ok === false) { error.show(data.message || "Could not set that invite code."); return; }
        toast(data.message || "Saved.", true);
        closeModal();
      }).catch((e) => { error.show(e.message); })
        .finally(() => { submitBtn.disabled = false; });
    });
    body.appendChild(modalActions([submitBtn]));
    openModal(body);
  }

  function renderGuildsTab(app) {
    const ad = { icon: "host", title: "Guilds", text: "Join guilds on Shoot, with their channels as Matrix rooms.", points: ["Join with an invite", "Every channel in one Matrix space", "Chat from your own account"] };
    if (!ctx.has_profile) { renderSectionAd(app, ad); return; }
    const list = el("div", { class: "list" }, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(el("div", { class: "section" }, [
      sectionHead("Guilds", [
        primaryButton("Join Guild", () => openJoinGuildModal(loadGuilds)),
      ]),
      list,
    ]));
    function loadGuilds() {
      list.innerHTML = "";
      list.appendChild(el("div", { class: "muted", text: "Loading…" }));
      api("/widget/api/guilds").then((data) => {
        list.innerHTML = "";
        if (!data.guilds.length) { if (!ctx.can_import) { app.innerHTML = ""; renderSectionAd(app, ad); return; } list.appendChild(el("div", { class: "muted", text: "Not a member of any guilds yet." })); return; }
        data.guilds.forEach((g) => {
          const actions = [small(plainButton("Leave", () => openLeaveGuildModal(g, loadGuilds)))];
          if (data.is_admin) actions.unshift(small(plainButton("Invite Code", () => openGuildInviteCodeModal(g))));
          if (g.space_room_id) actions.unshift(small(linkButton("Open", matrixToUrl(g.space_room_id, null))));
          list.appendChild(el("div", { class: "list-item stack" }, [
            avatarEl(g.icon_url, g.name),
            el("div", { class: "meta" }, [el("div", { class: "name", text: g.name })]),
            el("div", { class: "actions" }, actions),
          ]));
        });
      }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }
    loadGuilds();
  }

  // -- Channel page: avatar/name/summary, owner controls, video tiles ---

  function openChannelPage(username) {
    channelView = { username: username };
    profileView = null; threadView = null; createIdentityView = false; communityView = null; groupView = null;
    render();
  }

  function renderVideoTile(v, channelUsername, isOwner, onChanged) {
    const metaBits = [];
    if (v.published) metaBits.push(timeAgo(v.published));
    if (v.tags && v.tags.length) metaBits.push(v.tags.slice(0, 3).join(", "));
    return el("div", { class: "video-tile" }, [
      el("div", { class: "video-tile-thumb" }, [
        v.thumbnail_url ? el("img", { src: v.thumbnail_url, alt: "" }) : icon("video-call"),
        v.sensitive ? el("span", { class: "video-tile-badge", text: "Sensitive" }) : null,
      ]),
      el("div", { class: "video-tile-info" }, [
        el("div", { class: "name", text: v.name }),
        el("div", { class: "meta", text: metaBits.join(" · ") }),
        v.matrix_room_id ? el("a", {
          text: "View in room", href: matrixToUrl(v.matrix_room_id, v.matrix_event_id), target: "_blank", rel: "noopener",
        }) : null,
        isOwner ? el("div", { class: "row" }, [
          small(plainButton("Edit", () => openEditVideoModal(channelUsername, v, onChanged))),
          small(dangerButton("Delete", () => openDeleteVideoModal(channelUsername, v, onChanged))),
        ]) : null,
      ]),
    ]);
  }

  function renderChannelPage(app, view) {
    const page = bleedPage(() => { channelView = null; currentTab = "channels"; render(); });
    const content = el("div", {}, [loadingNote()]);
    page.appendChild(content);
    app.appendChild(page);
    api("/widget/api/channels/" + encodeURIComponent(view.username)).then((c) => {
      const extra = c.is_owner ? [primaryButton("Publish Video", () => openPublishVideoModal(c.username, () => { loadVideos(); }))] : [];
      content.innerHTML = "";
      content.appendChild(profileHeader({
        banner: c.banner_url, avatar: c.icon_url, name: c.display_name || c.handle, handle: "@" + c.handle, bio: c.summary,
        top: [
          small(linkButton("View public page", c.public_url)),
          small(linkButton("Open", matrixToUrl(c.room_id, null))),
        ],
        extra: extra,
      }));
      const grid = el("div", { class: "video-grid" }, [el("div", { class: "muted", text: "Loading…" })]);
      content.appendChild(el("div", { class: "profile-body" }, [el("h2", { text: "Videos" }), grid]));
      function loadVideos() {
        grid.innerHTML = "";
        api("/widget/api/channels/" + encodeURIComponent(view.username) + "/videos").then((data) => {
          grid.innerHTML = "";
          if (!data.videos.length) { grid.appendChild(el("div", { class: "muted", text: "No videos published yet." })); return; }
          data.videos.forEach((v) => grid.appendChild(renderVideoTile(v, view.username, c.is_owner, loadVideos)));
        }).catch(() => { grid.innerHTML = ""; grid.appendChild(el("div", { class: "muted", text: "Couldn't load videos." })); });
      }
      loadVideos();
    }).catch((e) => {
      content.innerHTML = "";
      content.appendChild(loadingNote(e.message || "Couldn't load that channel."));
    });
  }

  // -- Community page: avatar/name/summary, owner controls --------------

  function openCommunityPage(username) {
    communityView = { username: username };
    profileView = null; threadView = null; createIdentityView = false; channelView = null; groupView = null;
    render();
  }

  function renderCommunityPage(app, view) {
    const page = bleedPage(() => { communityView = null; currentTab = "communities"; render(); });
    const content = el("div", {}, [loadingNote()]);
    page.appendChild(content);
    app.appendChild(page);
    api("/widget/api/communities/" + encodeURIComponent(view.username)).then((c) => {
      const extra = [el("div", { class: "sub", text: c.moderator_count + " moderator" + (c.moderator_count === 1 ? "" : "s") })];
      if (c.is_owner) {
        extra.push(el("div", { class: "sub", text: "You created this community. Manage posts, moderators, and settings from its room." }));
      }
      content.innerHTML = "";
      content.appendChild(profileHeader({
        banner: c.banner_url, avatar: c.icon_url, name: c.display_name || c.handle, handle: "@" + c.handle, bio: c.summary,
        top: [
          small(linkButton("View public page", c.public_url)),
          small(linkButton("Open", matrixToUrl(c.room_id, null))),
        ],
        extra: extra,
      }));
    }).catch((e) => {
      content.innerHTML = "";
      content.appendChild(loadingNote(e.message || "Couldn't load that community."));
    });
  }

  // -- Publish video modal ------------------------------------------------

  function formatFileSize(bytes) {
    if (!bytes) return "";
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(0) + " KB";
    return (bytes / (1024 * 1024)).toFixed(1) + " MB";
  }

  // Reads duration/width/height off a locally-staged File via an
  // offscreen <video> element, the one piece of real video metadata a
  // raw-bytes upload can't carry on its own (unlike a native Matrix
  // client, which probes the file and sets these on content.info BEFORE
  // sending -- see widget_publish_video's own docstring for why this
  // matters: PeerTube's remote-video import silently discards a video
  // with no duration, the exact same "delivery succeeds, nothing ever
  // appears, no error anywhere" failure class as a missing thumbnail).
  function probeVideoMetadata(videoSrc) {
    return new Promise((resolve, reject) => {
      const video = document.createElement("video");
      video.preload = "metadata";
      video.src = videoSrc;
      video.addEventListener("loadedmetadata", () => {
        resolve({
          durationMs: isFinite(video.duration) ? Math.round(video.duration * 1000) : null,
          width: video.videoWidth || null,
          height: video.videoHeight || null,
        });
      });
      video.addEventListener("error", () => reject(new Error("Could not read that video's metadata.")));
    });
  }

  // Grabs one frame of videoSrc (an object URL for a locally-staged File,
  // or a real https:// media URL) as a JPEG Blob -- used both for the
  // thumbnail preview and the actual upload, so what's previewed is
  // exactly what gets published. Seeks a little way in rather than
  // grabbing frame zero: a video's very first frame is often a black
  // flash/fade-in, so ~1s (or 10% into a very short clip) is the usual
  // convention for an auto-generated thumbnail.
  function extractVideoThumbnail(videoSrc) {
    return new Promise((resolve, reject) => {
      const video = document.createElement("video");
      video.preload = "metadata";
      video.muted = true;
      video.playsInline = true;
      video.src = videoSrc;
      video.addEventListener("loadedmetadata", () => {
        video.currentTime = Math.min(1, (video.duration || 2) * 0.1);
      });
      video.addEventListener("seeked", () => {
        try {
          const canvas = document.createElement("canvas");
          canvas.width = video.videoWidth;
          canvas.height = video.videoHeight;
          canvas.getContext("2d").drawImage(video, 0, 0, canvas.width, canvas.height);
          canvas.toBlob((blob) => {
            if (blob) resolve(blob);
            else reject(new Error("Could not generate a thumbnail from that video."));
          }, "image/jpeg", 0.85);
        } catch (e) { reject(e); }
      });
      video.addEventListener("error", () => reject(new Error("Could not load that video to generate a thumbnail.")));
    });
  }

  function openPublishVideoModal(channelUsername, onDone) {
    const body = modalBody("Publish a video", true);

    // The file picked here is only read into memory and staged -- nothing
    // is sent to the homeserver until Publish is actually clicked (see
    // doPublish below), so changing your mind (or picking a different
    // file) never wastes an upload.
    let selectedFile = null;
    // {durationMs, width, height} or null -- probed the instant a file is
    // chosen (see probeVideoMetadata's own docstring for why this needs
    // to happen at all).
    let selectedFileMeta = null;
    const mxcInput = el("input", { type: "text", placeholder: "mxc://... (paste an existing one)" });
    const fileInput = el("input", { type: "file", accept: "video/*" });
    const filePreview = el("div", { class: "file-preview hidden" });

    function clearFile() {
      selectedFile = null;
      selectedFileMeta = null;
      fileInput.value = "";
      filePreview.classList.add("hidden");
      filePreview.innerHTML = "";
      fileInput.classList.remove("hidden");
      mxcInput.disabled = false;
    }
    function showFilePreview(file) {
      filePreview.innerHTML = "";
      filePreview.classList.remove("hidden");
      filePreview.appendChild(icon("video-call"));
      filePreview.appendChild(el("div", { class: "grow" }, [
        el("div", { class: "name", text: file.name }),
        el("div", { class: "size", text: formatFileSize(file.size) }),
      ]));
      filePreview.appendChild(iconButton("close", "Remove", (e) => { e.preventDefault(); clearFile(); }));
      fileInput.classList.add("hidden");
    }
    fileInput.addEventListener("change", () => {
      const file = fileInput.files[0];
      if (!file) return;
      selectedFile = file;
      mxcInput.value = "";
      mxcInput.disabled = true;
      showFilePreview(file);
      const objectUrl = URL.createObjectURL(file);
      probeVideoMetadata(objectUrl)
        .then((meta) => { if (selectedFile === file) selectedFileMeta = meta; })
        .catch(() => {}) // best-effort -- publishing still proceeds without duration/dimensions
        .finally(() => URL.revokeObjectURL(objectUrl));
    });
    mxcInput.addEventListener("input", () => {
      fileInput.disabled = !!mxcInput.value.trim();
    });

    body.appendChild(el("div", { class: "sub", text: "Paste an mxc:// you already have, or upload a video file." }));
    body.appendChild(el("div", { class: "row" }, [mxcInput]));
    body.appendChild(el("div", { class: "row" }, [fileInput]));
    body.appendChild(filePreview);

    // Thumbnail: pick an image by hand, or leave it and one gets grabbed
    // automatically from a frame of the video at publish time (only
    // possible when uploading a file directly -- there's no client-side
    // way to generate one from a bare pasted mxc:// without fetching it
    // first, so that path stays manual-thumbnail-only or none at all,
    // same as before this feature existed).
    let thumbnailFile = null;
    const thumbnailInput = el("input", { type: "file", accept: "image/*" });
    const thumbnailPreview = el("div", { class: "file-preview hidden" });
    function clearThumbnail() {
      thumbnailFile = null;
      thumbnailInput.value = "";
      thumbnailPreview.classList.add("hidden");
      thumbnailPreview.innerHTML = "";
      thumbnailInput.classList.remove("hidden");
    }
    function showThumbnailPreview(file) {
      thumbnailPreview.innerHTML = "";
      thumbnailPreview.classList.remove("hidden");
      const img = el("img", { src: URL.createObjectURL(file), alt: "" });
      thumbnailPreview.appendChild(img);
      thumbnailPreview.appendChild(el("div", { class: "grow" }, [
        el("div", { class: "name", text: file.name }),
        el("div", { class: "size", text: formatFileSize(file.size) }),
      ]));
      thumbnailPreview.appendChild(iconButton("close", "Remove", (e) => { e.preventDefault(); clearThumbnail(); }));
      thumbnailInput.classList.add("hidden");
    }
    thumbnailInput.addEventListener("change", () => {
      const file = thumbnailInput.files[0];
      if (!file) return;
      thumbnailFile = file;
      showThumbnailPreview(file);
    });
    body.appendChild(el("div", { class: "sub", text: "Thumbnail (optional) -- leave blank to grab one from the video automatically." }));
    body.appendChild(el("div", { class: "row" }, [thumbnailInput]));
    body.appendChild(thumbnailPreview);

    const nameInput = el("input", { type: "text", placeholder: "Title" });
    const descInput = el("textarea", { placeholder: "Description (optional)", rows: "3" });
    const tagsInput = el("input", { type: "text", placeholder: "Tags, comma-separated (optional)" });
    const categorySelect = dropdown([{ value: "", label: "(no category)" }], "", null, "Category");
    const licenseSelect = dropdown([{ value: "", label: "(no license)" }], "", null, "License");
    const languageInput = el("input", { type: "text", placeholder: "Language code, e.g. en (optional)" });
    const sensitiveCheck = checkRow("Sensitive content", false).input;
    const commentsCheck = checkRow("Comments enabled", true).input;

    api("/widget/api/video_options").then((opts) => {
      categorySelect.setOptions([{ value: "", label: "(no category)" }].concat(opts.categories));
      licenseSelect.setOptions([{ value: "", label: "(no license)" }].concat(opts.licences));
    }).catch(() => {});

    body.appendChild(el("div", { class: "row" }, [nameInput]));
    body.appendChild(el("div", { class: "row" }, [descInput]));
    body.appendChild(el("div", { class: "row" }, [tagsInput]));
    body.appendChild(el("div", { class: "row" }, [categorySelect, licenseSelect, languageInput]));
    body.appendChild(sensitiveCheck.closest(".control-row"));
    body.appendChild(commentsCheck.closest(".control-row"));
    const error = errorBox();
    body.appendChild(error);

    const submitBtn = primaryButton("Publish", () => {
      error.hide();
      const pastedMxc = (mxcInput.value || "").trim();
      if (!selectedFile && !pastedMxc.startsWith("mxc://")) {
        error.show("Paste an mxc:// or choose a video file first.");
        return;
      }
      if (!nameInput.value.trim()) { error.show("A title is required."); return; }
      submitBtn.disabled = true;
      const originalTitle = submitBtn.title;

      function uploadThumbnail(blob, filename) {
        return api("/widget/api/channels/" + encodeURIComponent(channelUsername) + "/upload_thumbnail", {
          method: "POST", headers: { "Content-Type": blob.type || "image/jpeg" }, raw: blob,
        }).then((data) => data.mxc);
      }
      function resolveThumbnailMxc() {
        if (thumbnailFile) return uploadThumbnail(thumbnailFile, thumbnailFile.name);
        if (!selectedFile) return Promise.resolve(""); // paste-mxc path -- no local video to grab a frame from
        submitBtn.title = "Generating thumbnail…";
        const objectUrl = URL.createObjectURL(selectedFile);
        return extractVideoThumbnail(objectUrl)
          .then((blob) => uploadThumbnail(blob, "thumbnail.jpg"))
          // Best-effort: a failed auto-thumbnail should never block
          // publishing the video itself -- same "no thumbnail is just a
          // degraded case, not an error" fallback _handle_publish's own
          // confirmation message already describes.
          .catch(() => "")
          .finally(() => URL.revokeObjectURL(objectUrl));
      }

      function doPublish(mxc, filename, mimetype, size, thumbnailMxc, meta) {
        submitBtn.title = "Publishing…";
        return api("/widget/api/channels/" + encodeURIComponent(channelUsername) + "/publish", {
          method: "POST",
          body: {
            mxc: mxc, filename: filename || "", mimetype: mimetype || "", size: size || null,
            thumbnail_mxc: thumbnailMxc || "",
            duration_ms: meta ? meta.durationMs : null,
            width: meta ? meta.width : null,
            height: meta ? meta.height : null,
            name: nameInput.value.trim(),
            description: descInput.value.trim(),
            tags: tagsInput.value.trim(),
            category: categorySelect.value,
            license: licenseSelect.value,
            language: languageInput.value.trim(),
            sensitive: sensitiveCheck.checked,
            comments_enabled: commentsCheck.checked,
          },
        }).then((data) => {
          if (data && data.ok === false) { error.show(data.message || "Could not publish that video."); return; }
          toast(data.message || "Submitted.", true);
          closeModal();
          if (onDone) onDone();
        });
      }

      let publishPromise;
      if (selectedFile) {
        submitBtn.title = "Uploading…";
        // selectedFileMeta is usually already populated (probed the instant
        // the file was chosen -- see fileInput's own change handler), but a
        // Publish click right after picking a file could beat that probe to
        // the punch; re-probing here if it's not ready yet (same function,
        // same file) is cheap and makes sure duration/width/height are
        // never silently skipped just from timing.
        const metaPromise = selectedFileMeta
          ? Promise.resolve(selectedFileMeta)
          : probeVideoMetadata(URL.createObjectURL(selectedFile)).catch(() => null);
        publishPromise = Promise.all([
          api("/widget/api/channels/" + encodeURIComponent(channelUsername) + "/upload_video", {
            method: "POST", headers: { "Content-Type": selectedFile.type || "video/mp4" }, raw: selectedFile,
          }),
          resolveThumbnailMxc(),
          metaPromise,
        ]).then(([data, thumbnailMxc, meta]) => doPublish(data.mxc, selectedFile.name, data.mimetype, data.size, thumbnailMxc, meta));
      } else {
        publishPromise = resolveThumbnailMxc().then((thumbnailMxc) => doPublish(pastedMxc, "", "", null, thumbnailMxc, null));
      }
      publishPromise
        .catch((e) => { error.show(e.message); })
        .finally(() => { submitBtn.disabled = false; submitBtn.title = originalTitle; });
    });
    body.appendChild(modalActions([submitBtn]));
    openModal(body);
  }

  // -- Edit / delete a published video -----------------------------------

  function openEditVideoModal(channelUsername, video, onDone) {
    const body = modalBody("Edit video", true);
    body.appendChild(el("div", { class: "sub", text: "The video file itself can't be changed here -- everything else can." }));

    // Thumbnail: shows the current one (if any); picking a new file
    // replaces it, otherwise it's left exactly as it was (see
    // widget_edit_video's own docstring for why "didn't touch it" must
    // never be read as "clear it").
    let thumbnailFile = null;
    const thumbnailInput = el("input", { type: "file", accept: "image/*" });
    const thumbnailPreview = el("div", { class: "file-preview" + (video.thumbnail_url ? "" : " hidden") });
    function clearThumbnail() {
      thumbnailFile = null;
      thumbnailInput.value = "";
      thumbnailPreview.classList.add("hidden");
      thumbnailPreview.innerHTML = "";
      thumbnailInput.classList.remove("hidden");
    }
    function showThumbnailPreview(srcUrl, label) {
      thumbnailPreview.innerHTML = "";
      thumbnailPreview.classList.remove("hidden");
      thumbnailPreview.appendChild(el("img", { src: srcUrl, alt: "" }));
      thumbnailPreview.appendChild(el("div", { class: "grow" }, [el("div", { class: "name", text: label })]));
      thumbnailPreview.appendChild(iconButton("close", "Remove", (e) => { e.preventDefault(); clearThumbnail(); }));
      thumbnailInput.classList.add("hidden");
    }
    if (video.thumbnail_url) showThumbnailPreview(video.thumbnail_url, "Current thumbnail");
    thumbnailInput.addEventListener("change", () => {
      const file = thumbnailInput.files[0];
      if (!file) return;
      thumbnailFile = file;
      showThumbnailPreview(URL.createObjectURL(file), file.name);
    });
    body.appendChild(el("div", { class: "sub", text: "Thumbnail" }));
    body.appendChild(el("div", { class: "row" }, [thumbnailInput]));
    body.appendChild(thumbnailPreview);

    const nameInput = el("input", { type: "text", placeholder: "Title", value: video.name || "" });
    const descInput = el("textarea", { placeholder: "Description (optional)", rows: "3", text: video.description || "" });
    const tagsInput = el("input", { type: "text", placeholder: "Tags, comma-separated (optional)", value: (video.tags || []).join(", ") });
    const categorySelect = dropdown([{ value: "", label: "(no category)" }], "", null, "Category");
    const licenseSelect = dropdown([{ value: "", label: "(no license)" }], "", null, "License");
    const languageInput = el("input", { type: "text", placeholder: "Language code, e.g. en (optional)", value: video.language || "" });
    const sensitiveCheck = checkRow("Sensitive content", video.sensitive).input;
    const commentsCheck = checkRow("Comments enabled", video.comments_enabled !== false).input;

    api("/widget/api/video_options").then((opts) => {
      categorySelect.setOptions([{ value: "", label: "(no category)" }].concat(opts.categories));
      licenseSelect.setOptions([{ value: "", label: "(no license)" }].concat(opts.licences));
      categorySelect.value = video.category || "";
      licenseSelect.value = video.license || "";
    }).catch(() => {});

    body.appendChild(el("div", { class: "row" }, [nameInput]));
    body.appendChild(el("div", { class: "row" }, [descInput]));
    body.appendChild(el("div", { class: "row" }, [tagsInput]));
    body.appendChild(el("div", { class: "row" }, [categorySelect, licenseSelect, languageInput]));
    body.appendChild(sensitiveCheck.closest(".control-row"));
    body.appendChild(commentsCheck.closest(".control-row"));
    const error = errorBox();
    body.appendChild(error);

    const submitBtn = primaryButton("Save Changes", () => {
      error.hide();
      if (!nameInput.value.trim()) { error.show("A title is required."); return; }
      submitBtn.disabled = true;
      const originalTitle = submitBtn.title;

      function doEdit(thumbnailMxc) {
        submitBtn.title = "Saving…";
        return api("/widget/api/channels/" + encodeURIComponent(channelUsername) + "/videos/" + encodeURIComponent(video.id) + "/edit", {
          method: "POST",
          body: {
            thumbnail_mxc: thumbnailMxc || "",
            name: nameInput.value.trim(),
            description: descInput.value.trim(),
            tags: tagsInput.value.trim(),
            category: categorySelect.value,
            license: licenseSelect.value,
            language: languageInput.value.trim(),
            sensitive: sensitiveCheck.checked,
            comments_enabled: commentsCheck.checked,
          },
        }).then((data) => {
          if (data && data.ok === false) { error.show(data.message || "Could not save those changes."); return; }
          toast(data.message || "Submitted.", true);
          closeModal();
          if (onDone) onDone();
        });
      }

      const editPromise = thumbnailFile
        ? api("/widget/api/channels/" + encodeURIComponent(channelUsername) + "/upload_thumbnail", {
            method: "POST", headers: { "Content-Type": thumbnailFile.type || "image/jpeg" }, raw: thumbnailFile,
          }).then((data) => doEdit(data.mxc))
        : doEdit("");
      editPromise
        .catch((e) => { error.show(e.message); })
        .finally(() => { submitBtn.disabled = false; submitBtn.title = originalTitle; });
    });
    body.appendChild(modalActions([submitBtn]));
    openModal(body);
  }

  function openDeleteVideoModal(channelUsername, video, onDone) {
    const body = modalBody("Delete \"" + video.name + "\"?");
    body.appendChild(el("div", { class: "sub", text: "This retracts the video from federation. The underlying Matrix video message is left untouched, so you can publish it again afterward." }));
    body.appendChild(modalActions([
      plainButton("Cancel", closeModal),
      dangerButton("Delete", (e) => {
        e.target.disabled = true;
        api("/widget/api/channels/" + encodeURIComponent(channelUsername) + "/videos/" + encodeURIComponent(video.id) + "/unpublish", { method: "POST", body: {} })
          .then((data) => { toast((data && data.message) || "Submitted.", true); })
          .catch((err) => { toast(err.message || "Could not delete that video.", false); })
          .finally(() => { closeModal(); if (onDone) onDone(); });
      }),
    ]));
    openModal(body);
  }

  // -- Admin ------------------------------------------------------------------

  function renderAdminTab(app) {
    const tab = (id, label, iconName) => ({ label: label, icon: iconName, active: adminSubTab === id, onclick: () => { adminSubTab = id; render(); } });
    app.appendChild(pillTabs([
      tab("access", "Access", "key"), tab("identities", "Identities", "user-profile"), tab("rooms", "Rooms", "room"), tab("settings", "Settings", "settings"),
    ]));
    if (adminSubTab === "identities") renderAdminIdentitiesSubTab(app);
    else if (adminSubTab === "rooms") renderAdminRoomsSubTab(app);
    else if (adminSubTab === "settings") renderAdminSettingsSubTab(app);
    else renderAdminAccessSubTab(app);
  }

  function renderAdminAccessSubTab(app) {
    const RULE_TYPES = ["mxid", "homeserver", "room"];
    const typeSelect = dropdown(RULE_TYPES, "mxid", () => syncTierVisibility(), "Rule type");
    const tierSelect = dropdown(["shadow", "full"], "shadow", null, "Tier");
    // Which domain a grant puts new identities on: only shown when the
    // bridge has more than one; "" keeps a grant's stored domain.
    const domainSelect = dropdown([{ value: "", label: "Domain: keep" }], "", null, "Domain");
    let hasDomains = false;
    const valueInput = el("input", {
      type: "text",
      placeholder: "@user:example.org, example.org, !room:example.org, or #alias:example.org",
    });

    function syncTierVisibility() {
      tierSelect.classList.toggle("hidden", typeSelect.value === "room");
      domainSelect.classList.toggle("hidden", !hasDomains || typeSelect.value === "room");
    }
    syncTierVisibility();

    const statusLine = el("div", { class: "sub", text: "" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function loadGrants() {
      api("/widget/api/admin/grants").then((data) => {
        statusLine.textContent = "Third-party access is currently " + (data.third_party_access ? "ON" : "OFF") + ".";
        hasDomains = (data.domains || []).length > 1;
        if (hasDomains) domainSelect.setOptions([{ value: "", label: "Domain: keep" }].concat(data.domains.map((d) => ({ value: d, label: d }))));
        syncTierVisibility();
        list.innerHTML = "";
        if (!data.grants.length) {
          list.appendChild(el("div", { class: "muted", text: "No grants yet." }));
          return;
        }
        data.grants.forEach((g) => {
          list.appendChild(el("div", { class: "list-item" }, [
            el("div", { class: "meta" }, [
              el("div", { class: "name", text: g.rule_type + ": " + g.value }),
              el("div", { class: "note", text: "tier: " + g.tier + (g.domain ? " · on " + g.domain : "") + " · granted by " + g.granted_by }),
            ]),
            small(dangerButton("Revoke", (e) =>
              doAction("/widget/api/admin/disallow", { rule_type: g.rule_type, value: g.value }, e.currentTarget).then(loadGrants))),
          ]));
        });
      }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }

    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Third-party access" }),
      el("div", { class: "sub", text: "Let a user, homeserver, or a single already-bridged room's passive content use this bridge." }),
      statusLine,
      el("div", { class: "row" }, [typeSelect, tierSelect, domainSelect]),
      el("div", { class: "row" }, [
        valueInput,
        primaryButton("Grant", (e) => {
          if (!valueInput.value.trim()) return;
          const body = { rule_type: typeSelect.value, value: valueInput.value.trim() };
          if (typeSelect.value !== "room") body.tier = tierSelect.value;
          if (typeSelect.value !== "room" && domainSelect.value) body.domain = domainSelect.value;
          doAction("/widget/api/admin/allow", body, e.target)
            .then(() => { valueInput.value = ""; loadGrants(); });
        }),
        // Free-form, unlike "Revoke" above -- that one only ever acts on an
        // EXISTING grant row. This acts directly on whatever's typed into
        // the same type/value inputs the Grant button uses, so an mxid can
        // be banned (overriding a wider homeserver/room grant --
        // more-specific-wins) before it ever has a grant row of its own.
        // Same /widget/api/admin/disallow endpoint and _handle_disallow
        // logic "Revoke" already uses (mxid -> persisted ban, homeserver/
        // room -> plain removal), just reachable without a row to click.
        dangerButton("Disallow", (e) => {
          if (!valueInput.value.trim()) return;
          const body = { rule_type: typeSelect.value, value: valueInput.value.trim() };
          doAction("/widget/api/admin/disallow", body, e.target)
            .then(() => { valueInput.value = ""; loadGrants(); });
        }),
      ]),
      list,
    ]));
    loadGrants();
  }

  function renderAdminIdentitiesSubTab(app) {
    let allItems = [];
    const filterInput = el("input", { type: "search", placeholder: "Filter by username, owner, display name…" });
    const kindSelect = dropdown(["all", "profile", "channel", "community", "group"].map((k) => ({ value: k, label: k === "all" ? "All kinds" : k })), "all", () => renderList(), "Kind");
    const countLine = el("div", { class: "sub", text: "" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function renderList() {
      const q = filterInput.value.trim().toLowerCase();
      const kind = kindSelect.value;
      const filtered = allItems.filter((it) => {
        if (kind !== "all" && it.kind !== kind) return false;
        if (!q) return true;
        return (it.handle + " " + it.display_name + " " + it.owner_matrix_id + " " + it.room_id).toLowerCase().indexOf(q) !== -1;
      });
      list.innerHTML = "";
      countLine.textContent = filtered.length + " of " + allItems.length + " identities.";
      if (!filtered.length) {
        list.appendChild(el("div", { class: "muted", text: "No matching identities." }));
        return;
      }
      filtered.forEach((it) => {
        const badges = [badge(it.kind, true)];
        if (it.tier) badges.push(badge(it.tier, it.tier !== "shadow"));
        if (it.is_third_party) badges.push(badge("third-party"));
        list.appendChild(el("div", { class: "list-item" }, [
          el("div", { class: "meta" }, [
            el("div", { class: "name wrap" }, badges.concat([el("span", { text: it.handle })])),
            el("div", { class: "note", text: "owner: " + it.owner_matrix_id + (it.room_id ? " · room: " + it.room_id : " · no room yet") }),
          ]),
        ]));
      });
    }

    filterInput.addEventListener("input", renderList);

    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Identities" }),
      el("div", { class: "sub", text: "Every ActivityPub identity this bridge hosts -- profiles, channels, communities, and groups." }),
      el("div", { class: "row" }, [filterInput, kindSelect]),
      countLine,
      list,
    ]));

    api("/widget/api/admin/identities").then((data) => {
      allItems = data.identities;
      renderList();
    }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
  }

  // An admin's actions on one of the bridge's rooms. Those the bot asks
  // about in the room need them in it: "Invite me" gets them there.
  function adminRoomMenu(it) {
    const id = it.room_id;
    const replace = { label: "Replace room", confirm: REPLACE_ROOM, run: (btn) => roomAction("/widget/api/replace_room", id, null, btn) };
    let items = [];
    if (it.kind === "Profile") {
      items = [replace];
      if (it.owner_matrix_id === ctx.matrix_user_id) {
        items.push({ label: "Unlink profile", danger: true, confirm: unlinkProfile(it.maps_to), run: (btn) => roomAction("/widget/api/unlink_profile", id, null, btn) });
        items.push({ label: "Delete profile", danger: true, confirm: deleteProfile(it.maps_to), run: (btn) => roomAction("/widget/api/delete_profile", id, null, btn) });
      }
    } else if (it.kind === "Remote User Room") items = backfillItems(id).concat([replace]);
    else if (it.kind === "Notifications") items = [Object.assign({}, replace, { confirm: REPLACE_NOTIFICATIONS })];
    else if (it.kind === "DM" || it.kind === "Chat") items = [replace];
    else if (it.kind === "Personal Space" && it.owner_matrix_id) items = [replaceSpace("/widget/api/admin/replace_space", { user: it.owner_matrix_id })];
    return moreMenu([{ label: "Invite me", run: (btn) => {
      btn.disabled = true;
      api("/widget/api/admin/room_invite", { method: "POST", body: { room: id } })
        .then(() => toast("Invited, check your invites.", true))
        .catch((e) => toast(e.message, false))
        .finally(() => { btn.disabled = false; });
    } }].concat(items), "Room actions");
  }

  function renderAdminRoomsSubTab(app) {
    let allItems = [];
    const filterInput = el("input", { type: "search", placeholder: "Filter by room id, maps to, owner…" });
    const kindSelect = dropdown([{ value: "all", label: "All kinds" }], "all", () => renderList(), "Kind");
    const countLine = el("div", { class: "sub", text: "" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function renderList() {
      const q = filterInput.value.trim().toLowerCase();
      const kind = kindSelect.value;
      const filtered = allItems.filter((it) => {
        if (kind !== "all" && it.kind !== kind) return false;
        if (!q) return true;
        return (it.room_id + " " + it.kind + " " + it.maps_to + " " + (it.owner_matrix_id || "")).toLowerCase().indexOf(q) !== -1;
      });
      list.innerHTML = "";
      countLine.textContent = filtered.length + " of " + allItems.length + " rooms.";
      if (!filtered.length) {
        list.appendChild(el("div", { class: "muted", text: "No matching rooms." }));
        return;
      }
      filtered.forEach((it) => {
        list.appendChild(el("div", { class: "list-item" }, [
          el("div", { class: "meta" }, [
            el("div", { class: "name wrap" }, [badge(it.kind, true), el("span", { text: it.room_id })]),
            el("div", { class: "note", text: "maps to: " + it.maps_to + " · owner: " + (it.owner_matrix_id || "(shared, no single owner)") }),
          ]),
          adminRoomMenu(it),
        ]));
      });
    }

    filterInput.addEventListener("input", renderList);

    const backstageBody = el("div", {}, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Backstage space" }),
      el("div", { class: "sub", text: "A single shared space every ghost joins once, so eligible rooms (Remote User/Profile/Group/Lemmy community, never DM/Chat/Notifications) can let them self-join instead of being invited every time." }),
      backstageBody,
    ]));

    api("/widget/api/admin/backstage_space").then((data) => {
      backstageBody.innerHTML = "";
      if (!data.enabled) {
        backstageBody.appendChild(el("div", { class: "muted", text: "Disabled (bridge.backstage_space_enabled is off)." + (data.room_id ? " Room ID from before it was disabled: " + data.room_id : "") }));
        return;
      }
      backstageBody.appendChild(el("div", { class: "row" }, [
        el("span", { class: "mono grow", text: data.room_id || "(not created yet)" }),
        plainButton("Receive Invite",
          withConfirm("Receive an invite to the backstage space?", (btn) => {
            return api("/widget/api/admin/backstage_space/invite", { method: "POST", body: {} })
              .then(() => toast("Invited, check your invites.", true))
              .catch((err) => toast(err.message, false))
              .finally(() => { btn.disabled = false; });
          })),
      ]));
    }).catch(() => { backstageBody.innerHTML = ""; backstageBody.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });

    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Mapped rooms" }),
      el("div", { class: "sub", text: "Every Matrix room this bridge has mapped to something ActivityPub-side." }),
      el("div", { class: "row" }, [filterInput, kindSelect]),
      countLine,
      list,
    ]));

    api("/widget/api/admin/rooms").then((data) => {
      allItems = data.rooms;
      const kinds = Array.from(new Set(allItems.map((it) => it.kind))).sort();
      kindSelect.setOptions([{ value: "all", label: "All kinds" }].concat(kinds));
      renderList();
    }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
  }

  function renderAdminSettingsSubTab(app) {
    // Every registered bridge setting, editable or not -- this page
    // doubles as live documentation of all of them (see
    // bridge.bridge_settings), not just the ones it can change. A
    // sensitive setting's value never arrives in `data.settings` at all
    // (see widget_admin_settings), so there's nothing to accidentally
    // render here even by mistake.
    let allItems = [];
    const filterInput = el("input", { type: "search", placeholder: "Filter by key, label, description…" });
    const sectionSelect = dropdown([{ value: "all", label: "All sections" }], "all", () => renderList(), "Section");
    const countLine = el("div", { class: "sub", text: "" });
    const banner = el("div", { class: "source-notice hidden" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function valueControl(item) {
      if (item.sensitive) {
        return el("div", { class: "row note" }, [icon("lock"), el("span", { text: "Set in config.yaml, not shown here." })]);
      }
      if (item.type === "bool") return toggleRow("", "", item.value, null, !item.editable);
      if (item.type === "enum") {
        const choice = dropdown(item.enum_choices || [], item.value, null, item.label);
        choice.disabled = !item.editable;
        return choice;
      }
      if (item.type === "list_str") {
        return el("textarea", { rows: "3", disabled: item.editable ? null : "disabled", text: (item.value || []).join("\n") });
      }
      const inputType = (item.type === "int" || item.type === "float") ? "number" : "text";
      return el("input", Object.assign(
        { type: inputType, value: item.value === null || item.value === undefined ? "" : String(item.value) },
        item.type === "float" ? { step: "any" } : {},
        item.editable ? {} : { disabled: "disabled" },
      ));
    }

    function coerceValue(item, control) {
      if (item.type === "bool") return control.input.checked;
      if (item.type === "int") {
        const n = parseInt(control.value, 10);
        if (Number.isNaN(n)) throw new Error("Enter a whole number.");
        return n;
      }
      if (item.type === "float") {
        const n = parseFloat(control.value);
        if (Number.isNaN(n)) throw new Error("Enter a number.");
        return n;
      }
      if (item.type === "list_str") {
        return control.value.split("\n").map((s) => s.trim()).filter((s) => s.length);
      }
      return control.value;
    }

    function renderList() {
      const q = filterInput.value.trim().toLowerCase();
      const section = sectionSelect.value;
      const filtered = allItems.filter((it) => {
        if (section !== "all" && it.section !== section) return false;
        if (!q) return true;
        return (it.key + " " + it.label + " " + it.description).toLowerCase().indexOf(q) !== -1;
      });
      list.innerHTML = "";
      countLine.textContent = filtered.length + " of " + allItems.length + " settings.";
      if (!filtered.length) {
        list.appendChild(el("div", { class: "muted", text: "No matching settings." }));
        return;
      }
      filtered.forEach((it) => {
        const control = valueControl(it);
        const badges = [badge(it.section, true), badge(
          it.sensitive ? "secret" : !it.editable ? "config.yaml only" : it.source === "database" ? "database override" : "config.yaml")];

        const actions = [];
        if (it.editable) {
          actions.push(small(primaryButton("Save", (e) => {
            let value;
            try { value = coerceValue(it, control); } catch (err) { toast(err.message, false); return; }
            doAction("/widget/api/admin/settings/" + encodeURIComponent(it.key), { value: value }, e.currentTarget).then(loadSettings);
          })));
          if (it.source === "database") {
            actions.push(small(plainButton("Reset to config.yaml value", (e) =>
              doAction("/widget/api/admin/settings/" + encodeURIComponent(it.key) + "/reset", {}, e.currentTarget).then(loadSettings))));
          }
        }

        list.appendChild(el("div", { class: "list-item stack" }, [
          el("div", { class: "meta" }, [
            el("div", { class: "name wrap" }, [el("span", { text: it.label })].concat(badges)),
            el("div", { class: "mono muted", text: it.key }),
            el("div", { class: "note", text: it.description }),
            el("div", { class: "value" }, [control]),
          ]),
          el("div", { class: "actions" }, actions),
        ]));
      });
    }

    function loadSettings() {
      api("/widget/api/admin/settings").then((data) => {
        allItems = data.settings;
        banner.classList.toggle("hidden", !!data.overrides_enabled);
        banner.textContent = data.overrides_enabled ? "" :
          "Database setting overrides are disabled for this deployment (bridge.allow_db_setting_overrides: false): every setting below is config.yaml only.";
        const sections = Array.from(new Set(allItems.map((it) => it.section))).sort();
        sectionSelect.setOptions([{ value: "all", label: "All sections" }].concat(sections));
        renderList();
      }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }

    filterInput.addEventListener("input", renderList);

    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Settings" }),
      el("div", { class: "sub", text: "Every bridge setting, documented here whether or not it can be changed from this page." }),
      banner,
      el("div", { class: "row" }, [filterInput, sectionSelect]),
      countLine,
      list,
    ]));

    loadSettings();
  }

  // What is about a room, in one the user chooses: everything else is the
  // same wherever the widget is opened.
  const rooms = roomChooser({ api: api });

  // What is about a room runs in it: the bot asks and answers there.
  function roomAction(path, roomId, body, btn, after) {
    if (btn) btn.disabled = true;
    return api(path, { method: "POST", body: Object.assign({ room_id: roomId }, body || {}) })
      .then(() => { toast("Done. The bot's answer is in that room.", true); if (after) after(); })
      .catch((e) => toast(e.message, false))
      .finally(() => { if (btn) btn.disabled = false; });
  }
  function backfillItems(roomId) {
    return [
      { label: "Backfill latest " + ctx.backfill_default_count + " posts", run: (btn) => roomAction("/widget/api/backfill", roomId, null, btn) },
      ctx.is_admin ? { label: "Backfill custom amount…", run: (btn) => askNumber("Backfill", "Number of posts").then((n) => { if (n) roomAction("/widget/api/backfill", roomId, { count: n }, btn); }) } : null,
    ];
  }
  // A space has no timeline for the bot to ask in, so this asks here.
  function replaceSpace(path, body, after) {
    return { label: "Replace space", confirm: { title: "Replace this space?", button: "Replace space", points: [
      "A new space is made, and every room in this one is moved into it, in the same order.",
      "This space is emptied and marked as replaced. The rooms themselves don't change.",
      "You're invited to the new space: accept the invite to see it.",
    ] }, run: (btn) => {
      btn.disabled = true;
      return api(path, { method: "POST", body: body })
        .then(() => { toast("Done. Accept the invite to the new space.", true); if (after) after(); })
        .catch((e) => toast(e.message, false))
        .finally(() => { btn.disabled = false; });
    } };
  }
  // What each of these does, said before it is done (see confirmDialog).
  const ASKS_IN_ROOM = "The bot then asks you to confirm in the room. Nothing happens until you do.";
  const REPLACE_ROOM = { title: "Replace this room?", button: "Replace room", danger: true, text: "A new room takes this one's place. Nothing changes on the fediverse.", points: [
    "A new room is made for the same purpose, set up the way the bridge sets rooms up now, and linked to this one.",
    "This room is closed off (tombstoned) and renamed to end in \"(Replaced\" and the date. Nobody is removed from it, and its history stays.",
    "For a Profile Room or an account's room, the other people of this server in it are invited to the new one too.",
    ASKS_IN_ROOM,
  ] };
  const REPLACE_NOTIFICATIONS = { title: "Replace your Notifications room?", button: "Replace room", danger: true, points: [
    "A new Notifications room is made, and the bot's notifications go there from then on.",
    "This one is closed off (tombstoned) and renamed to end in \"(Replaced\" and the date. Its history stays.",
    ASKS_IN_ROOM,
  ] };
  function unlinkProfile(who) {
    return { title: "Unlink " + (who || "this identity") + " from its Profile Room?", button: "Unlink", danger: true, points: [
      "Nothing posted in the room is published any more.",
      "Anyone with enough power in the room could then make it a different identity's Profile Room.",
      "The identity keeps its followers, follows and keys, and nothing is sent to the fediverse. You can link it to a room again later.",
      ASKS_IN_ROOM,
    ] };
  }
  function deleteProfile(who) {
    return { title: "Delete " + (who || "this identity") + "?", button: "Delete identity", danger: true, text: "This can't be undone.", points: [
      "Every follower's instance is told the account is deleted.",
      "Its keys, followers and follows are erased for good.",
      "You're removed from the other rooms the bridge made for it, and from your space if it's your last identity.",
      "The Profile Room stays, renamed to end in \"(Deleted)\", for you to leave when you like.",
      "The bot lists all of this in the room and asks you to confirm there. Nothing happens until you do.",
    ] };
  }

  async function loadContext() {
    const first = !ctx;
    const atHome = () => currentTab === "home" && !(profileView || threadView || createIdentityView || channelView || communityView || groupView);
    ctx = bridge.absent ? localContext() : await api("/widget/api/context");
    contextKnown();
    contextLoaded();
    rememberHints();
    if (!first) {
      await loadIdentityState();
      render();
      return;
    }
    // Home is drawn already: leave its feed and search box alone.
    if (homeState && atHome()) { renderSidebar(); refreshHomeMenu(); } else render();
    loadIdentityState().catch(() => {}).then(() => { if (atHome()) renderSidebar(); else render(); });
  }

  // Bumped on every start() call and on Cancel -- a stale attempt (the
  // get_openid call that already timed out, or one still in flight when
  // the user cancels) checks this before touching the DOM, so a late
  // response from an abandoned attempt can never clobber a newer one.
  let startGeneration = 0;
  let connectError = "";
  let connecting = null;

  function failConnecting(message) {
    startGeneration++;
    connectError = message;
    if (signIn) signIn.fail(new Error(message));
    render();
  }

  function renderConnectError(app) {
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Couldn't connect" }),
      el("div", { class: "sub", text: connectError }),
      el("div", { class: "row" }, [primaryButton("Retry", () => start())]),
    ]));
  }

  // "Connecting…", in place of whatever needs the sign-in.
  function connectingNode() {
    if (!connecting) {
      const cancelBtn = plainButton("Cancel", () => failConnecting("Cancelled."));
      cancelBtn.classList.add("hidden");
      connecting = el("div", { class: "spinner" }, [el("div", { text: "Connecting…" }), cancelBtn]);
      setTimeout(() => { cancelBtn.classList.remove("hidden"); }, 3000);
    }
    return connecting;
  }

  async function start() {
    const myGeneration = ++startGeneration;
    sessionId = null;
    homeState = null;
    connecting = null;
    connectError = "";
    signIn = {};
    signIn.done = new Promise((resolve, reject) => { signIn.ok = resolve; signIn.fail = reject; });
    signIn.done.catch(() => {});
    render();
    try {
      bridge.restart = start; // the Sign In button starts again
      await findBridge(params);
      if (myGeneration !== startGeneration) return;
      if (!bridge.absent) {
        const creds = await getOpenIdToken();
        if (myGeneration !== startGeneration) return; // cancelled, or superseded by a newer attempt
        const session = await api("/widget/api/session", {
          method: "POST",
          body: { access_token: creds.access_token, matrix_server_name: creds.matrix_server_name },
        });
        if (myGeneration !== startGeneration) return;
        if (!tooOld(session) && acceptSession(session)) { sessionId = session.session_id; outsider = !!session.outsider; }
      }
      if (bridge.absent) outsider = true;
      signIn.ok();
      if (refreshHome) refreshHome();
      await loadContext();
    } catch (e) {
      if (myGeneration !== startGeneration) return;
      failConnecting(e.message);
    }
  }

  let collapsedBefore = false;
  try { collapsedBefore = localStorage.getItem("fediverse-bridge-sidebar-collapsed") === "1"; } catch (e) {}
  initSidebar("fediverse-bridge-sidebar-width", collapsedBefore);
  initFloatingButtons(() => { mobileMenuOpen = true; render(); });

  start();
})();
</script>
</body>
</html>
""").replace("/*DIRECT_JS*/", (Path(__file__).parent / "widget_direct.js").read_text(encoding="utf-8")),
             nav=[("public", "Home"), ("user-profile-solid", "Profile"), ("settings", "Settings")])

# What a bundled copy's loader gets the current page from (config.json "live").
add_bundle_routes(router, _PAGE)
