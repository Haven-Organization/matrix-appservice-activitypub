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
import dataclasses
import re
import logging
import secrets
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

from bridge import domains
from bridge.activitypub import pinned_keys
from bridge.activitypub.sanitize import plain_text_to_note_html
from bridge.activitypub.urls import actor_url, media_url
from bridge.backstage_space import ensure_backstage_space, join_domain_bots_to_backstage_space
from bridge.bridge_settings import (
    SettingError,
    apply_override,
    apply_runtime_settings,
    clear_override,
    effective_config,
    known_settings,
    value_of,
)
from bridge.domain_bots import bot_for_user, domain_bots, primary_bot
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
    _new_profile_username,
    _room_already_bridged_as,
    describe_sync_result,
    link_profile_room,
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
from bridge.shadow_identity import (
    counts_as_third_party, default_actor_username, effective_identity_tier, homeserver_of, is_local_homeserver, is_local_user,
    MATRIX_ONLY, MATRIX_ONLY_NOTICE, resolve_third_party_tier,
)
from bridge.spaces import get_guild_invite_code, replace_user_space
from bridge.peertube import (
    COMMON_LANGUAGES,
    VIDEO_CATEGORIES,
    VIDEO_LICENCES,
    VIDEO_METADATA_STATE_TYPE,
    get_video_index,
)
from bridge.synapse_client import SynapseError
from bridge import profile_sync, widget_outsiders, widget_prefs
from bridge.note_mirroring import SOCIAL_PROFILE_USER_ID_STATE_TYPE, push_profile_update
from bridge.widget_answers import AnsweringRoute, asked_by, needs_room, room_in, rooms_of
from bridge.widget_limits import limit
from bridge.widget_page import PAGE as _PAGE
from bridge.widget_ui import API_MIN, API_VERSION, add_bundle_routes, font_response

logger = logging.getLogger(__name__)

# Reading, signing in to instances and keeping the browse list are for anyone
# who may open the widget.
_OPEN_TO_ALL = (
    "/widget/api/session", "/widget/api/browse/", "/widget/api/known/", "/widget/api/direct_login/", "/widget/api/prefs",
)
# What a third party may do at shadow tier, as with the commands
# (bridge.commands); anything not named here takes a full grant.
_SHADOW_TIER = frozenset(f"/widget/api/{name}" for name in (
    "follow", "unfollow", "block", "unblock", "mute", "unmute", "import", "import_follows", "leave_unfollowed/execute",
    "rejoin_room", "identities/switch", "visibility", "general_settings", "notification_settings", "guilds/join", "guilds/leave",
    # The posts' buttons, as reacting and replying in Matrix: a grant for
    # the user or their homeserver (never a room's, see _tier). Repost and
    # quote check for a Profile Room themselves (post/prepare).
    "post/mine", "post/prepare", "post/react", "post/emoji", "post/reply", "post/own", "post/edit", "post/delete",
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
    if is_local_user(config, user) or path == "/widget/api/delete_profile":
        return
    tier = await _tier(request, user)
    if tier is None:
        raise HTTPException(403, f"This is only for users of {config.synapse.server_name}.")
    # Matrix-only: reading and browsing (above) only, no action at all.
    if tier == MATRIX_ONLY:
        raise HTTPException(403, MATRIX_ONLY_NOTICE)
    if tier != "full" and path not in _SHADOW_TIER:
        raise HTTPException(403, "Your access to this bridge doesn't include that.")


# About the room they name, which the user chose.
_ROOM_ACTIONS = frozenset(f"/widget/api/{name}" for name in (
    "replace_room", "backfill", "link_profile", "unlink_profile", "delete_profile",
))


# Those that check the room themselves: new_profile names a room the bot is
# only invited to (or not yet) when it is asked.
_OWN_ROOM_CHECKS = frozenset(("/widget/api/new_profile",))


async def require_room(request: Request) -> None:
    """Every room a request names has to be one the user is in: the bot
    answers there. None at all is fine, except for what is about one."""
    entry = _sessions.get(_bearer(request))
    if entry is None:
        return  # refused by whatever needs a session
    if _bearer(request) in _outsiders:
        widget_outsiders.check(request, entry[0])
    await needs_room(request, _ROOM_ACTIONS)
    if request.url.path in _OWN_ROOM_CHECKS:
        return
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
    # Any of the homeserver's own server names is verified by the homeserver
    # itself, and the user it vouches for has to be one of its own.
    if is_local_homeserver(config, str(matrix_server_name)):
        server = str(matrix_server_name).lower()
        host = None if server == config.synapse.server_name.lower() else server
        matrix_user_id = await request.app.state.synapse.verify_openid_token(access_token, host=host)
        if matrix_user_id is None or not is_local_user(config, matrix_user_id):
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
    include a profile), "matrix-only" (a third party who may only read and
    browse: no identity, no actions) or "none"."""
    config = request.app.state.config
    server = homeserver_of(user)
    third_party = not is_local_homeserver(config, server)
    access = "eligible"
    if third_party:
        tier = await _tier(request, user)
        access = {"full": "eligible", "shadow": "shadow", MATRIX_ONLY: MATRIX_ONLY}.get(tier or "", "none")
    localpart = user.lstrip("@").split(":", 1)[0]
    # Someone who can't have one here would have one on their own server.
    handle = (
        f"@{localpart}@{server}" if access in ("none", MATRIX_ONLY)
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
        **({"problem": MATRIX_ONLY_NOTICE} if access == MATRIX_ONLY else {}),
    }


async def _create_profile_context(request: Request, user: str) -> dict[str, Any]:
    """``_default_profile`` plus what the combined Create Profile form needs:
    the user's global Matrix profile (only for those who may create one),
    the bot to invite to a room to adopt it, and the form's feature flag."""
    profile = await _default_profile(request, user)
    matrix = None
    if profile["access"] == "eligible":
        found = await profile_sync.read_global_profile(request.app.state.synapse, user)
        if found is not None:
            matrix = {key: found[key] for key in ("display_name", "avatar_mxc", "banner_mxc")}
    config = request.app.state.config
    return {
        # The bot of the user's own domain when it has one (bridge.domain_bots).
        **profile, "matrix": matrix, "link_bot": bot_for_user(config, user), "create_v2": True,
        "sibling_bots": list(getattr(config.appservice, "other_bot_users", None) or ()),
    }


# -- context -------------------------------------------------------------------


async def _profile_room(request: Request, matrix_user_id: str) -> str | None:
    from bridge.identity_resolution import resolve_acting_identity
    from bridge.shadow_identity import has_full_profile

    acting = await resolve_acting_identity(request, sender=matrix_user_id, room_id="")
    if acting is None or not acting.room_id or not await has_full_profile(request, matrix_user_id):
        return None
    return acting.room_id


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
            "profile": await _create_profile_context(request, matrix_user_id),
            "own_username": own_actor.username if own_actor else None,
            # Where the post buttons' reposts go: the acting identity's Profile Room.
            "profile_room": await _profile_room(request, matrix_user_id),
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
    notification_owners = await repository.get_bot_dm_room_owners(room_id)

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
    elif notification_owners:
        room = {"kind": "notifications", "is_owner": matrix_user_id in notification_owners}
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
            "icon_url": a.icon_url,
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
            "profile_sync": profile_sync.is_on(await profile_sync.load_state(repository, actor.username), actor),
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


@router.post("/widget/api/admin/revoke")
async def widget_admin_revoke(request: Request) -> JSONResponse:
    """Delete one existing grant row outright, whatever its rule type and
    tier (a banned mxid row included, which un-bans that user back to
    inheriting any homeserver or room grant). This is what the Access
    list's per-row Revoke/Unban button uses. Unlike ``disallow`` it never
    writes a ban: an admin clearing a row from the list wants it gone."""
    matrix_user_id = _session_user(request)
    if not await _is_matrix_admin(request, matrix_user_id):
        raise HTTPException(403, "Only a Matrix server admin can manage third-party access.")
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "Expected a JSON object")
    rule_type = body.get("rule_type", "")
    value = body.get("value", "")
    if rule_type not in _ALLOW_RULE_TYPES or not isinstance(value, str) or not value.strip():
        raise HTTPException(400, f"rule_type must be one of {_ALLOW_RULE_TYPES} and value is required")
    value = value.strip()
    repository = request.app.state.repository
    rows = await repository.list_third_party_allows(rule_type)
    if not any(r.value == value for r in rows):
        raise HTTPException(404, f"No {rule_type} grant for {value}.")
    await repository.remove_third_party_allow(rule_type, value)
    await domains.refresh_grant_domains(repository)
    return JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})


async def _identity_tier(request: Request, record) -> str:
    """``effective_identity_tier``, or "matrix-only" for a third party's
    identity left unused by a matrix-only grant."""
    config = request.app.state.config
    if counts_as_third_party(config, record) and await _tier(request, record.matrix_user_id) == MATRIX_ONLY:
        return MATRIX_ONLY
    return await effective_identity_tier(request, record)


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
            "tier": await _identity_tier(request, a),
            "is_third_party": counts_as_third_party(request.app.state.config, a),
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
    backstage_was_on = request.app.state.config.bridge.backstage_space_enabled
    config = request.app.state.config = await effective_config(request.app.state.base_config, request.app.state.repository)
    configure_command_prefix(config.bridge.command_prefix)
    if config.bridge.backstage_space_enabled and not backstage_was_on:
        # Switched on live: the domain bots join it, as at startup.
        try:
            await join_domain_bots_to_backstage_space(request.app.state.synapse, request.app.state.repository, config)
        except Exception:
            logger.warning("Could not join the domain bots to the backstage space", exc_info=True)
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


async def _require_key_admin(request: Request) -> str:
    """The admin behind an actor-key route, or 403. Same gating as
    ``widget_admin_grants``, and never a user of another homeserver."""
    matrix_user_id = _session_user(request)
    if _bearer(request) in _outsiders or not await _is_matrix_admin(request, matrix_user_id):
        raise HTTPException(403, "Only a Matrix server admin can manage actor keys.")
    return matrix_user_id


@router.get("/widget/api/admin/actor_keys")
async def widget_admin_actor_keys(request: Request) -> JSONResponse:
    """Senders whose actor key couldn't be fetched, and the keys admins
    pinned for them (see ``bridge.activitypub.pinned_keys``)."""
    await _require_key_admin(request)
    repository = request.app.state.repository
    return JSONResponse(
        {
            "unfetched": await pinned_keys.list_unfetched(repository),
            "pinned": await pinned_keys.list_pins(repository),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/widget/api/admin/actor_keys/pin")
async def widget_admin_pin_actor_key(request: Request) -> JSONResponse:
    """Pin ``{"key_id", "actor_document"}``: the sender's actor document
    (JSON text or object), as an admin got it some other way."""
    matrix_user_id = await _require_key_admin(request)
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "The body must be JSON.") from exc
    if not isinstance(body, dict):
        raise HTTPException(400, "The body must be a JSON object.")
    key_id = body.get("key_id")
    try:
        pin = await pinned_keys.pin_from_document(request.app.state.repository, key_id, body.get("actor_document"))
    except pinned_keys.PinError as exc:
        raise HTTPException(400, str(exc)) from exc
    request.app.state.key_cache.invalidate(key_id)
    logger.info("Actor key %s pinned by %s.", key_id, matrix_user_id)
    return JSONResponse(
        {"ok": True, "key_id": key_id, "actor": pin["actor"], "pinned_at": pin["pinned_at"]},
        headers={"Cache-Control": "no-store"},
    )


@router.delete("/widget/api/admin/actor_keys/pin")
async def widget_admin_unpin_actor_key(request: Request, key_id: str) -> JSONResponse:
    """Drop the pin for ``?key_id=``."""
    matrix_user_id = await _require_key_admin(request)
    removed = await pinned_keys.delete_pin(request.app.state.repository, key_id)
    request.app.state.key_cache.invalidate(key_id)
    if removed:
        logger.info("Actor key %s unpinned by %s.", key_id, matrix_user_id)
    return JSONResponse({"ok": True, "key_id": key_id, "removed": removed}, headers={"Cache-Control": "no-store"})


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
    except httpx.HTTPError as exc:
        raise HTTPException(504, "The homeserver was too slow bringing that post in. Try again in a moment.") from exc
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


# Combined Create Profile

_UPLOAD_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
_MAX_UPLOAD_BYTES = 10 * 1024 * 1024
_ROOM_ID = re.compile(r"![^\s:/?#%]{1,200}:[^\s/?#%]{1,200}")
_MAX_NAME_CHARS = 256
_MAX_BIO_CHARS = 5000


@router.post("/widget/api/upload_image")
async def widget_upload_image(request: Request) -> JSONResponse:
    """The raw image body, uploaded to the homeserver as the bot: for the
    Create Profile form's avatar and banner when the widget can't upload
    itself. Only for those who may have a profile (``require_grant``)."""
    user = _session_user(request)
    content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type not in _UPLOAD_TYPES:
        raise HTTPException(415, "Send a PNG, JPEG, GIF or WebP image.")
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared > _MAX_UPLOAD_BYTES:
        raise HTTPException(413, "That image is larger than 10 MB.")
    data = await request.body()
    if not data:
        raise HTTPException(400, "No image data received")
    if len(data) > _MAX_UPLOAD_BYTES:
        raise HTTPException(413, "That image is larger than 10 MB.")
    try:
        mxc = await request.app.state.synapse.upload_media(
            data, content_type, "profile-image", as_user_id=primary_bot(request.app.state.config),
        )
    except SynapseError as exc:
        raise HTTPException(502, "Could not upload that image to the homeserver.") from exc
    logger.info("Uploaded a profile image for %s", user)
    return JSONResponse({"mxc": mxc})


def _optional_text(body: dict, key: str, limit: int, *, strip: bool) -> str | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(400, f"{key} must be a string or null")
    if strip:
        value = value.strip()
    if len(value) > limit:
        raise HTTPException(400, f"{key} is too long")
    return value


def _optional_mxc(body: dict, key: str) -> str | None:
    value = body.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise HTTPException(400, f"{key} must be an mxc:// URI or null")
    server, _, media_id = value.removeprefix("mxc://").partition("/")
    if not value.startswith("mxc://") or not server or not media_id or "/" in media_id or len(value) > 512:
        raise HTTPException(400, f"{key} must be an mxc:// URI or null")
    return value


def _answer(ok: bool, message: str | None, needs_power: list[str] | None = None) -> JSONResponse:
    body: dict[str, Any] = {"ok": ok, "message": message or ""}
    if needs_power:
        body["needs_power"] = needs_power
    return JSONResponse(body)


async def _eligible_room_problem(request: Request, user: str, room_id: str) -> str | None:
    """Why ``room_id`` can't become ``user``'s Profile Room, read as the bot
    (which has to be in it): None when it can. Never trusts the widget."""
    synapse = request.app.state.synapse
    bot = primary_bot(request.app.state.config)
    try:
        state = await synapse.get_full_room_state(room_id, as_user_id=bot)
    except SynapseError:
        return "I couldn't read that room."
    create: dict = {}
    profile_user: Any = None
    membership = None
    encrypted = False
    for event in state if isinstance(state, list) else []:
        kind, key = event.get("type"), event.get("state_key")
        if kind == "m.room.encryption" and key == "":
            encrypted = True
        elif kind == "m.room.create" and key == "":
            create = event.get("content") or {}
        elif kind == SOCIAL_PROFILE_USER_ID_STATE_TYPE and key == "":
            profile_user = (event.get("content") or {}).get("user_id")
        elif kind == "m.room.member" and key == user:
            membership = (event.get("content") or {}).get("membership")
    if create.get("type") == "m.space":
        return "That room is a space, which can't be a Profile Room."
    if encrypted:
        return _ENCRYPTED_ROOM
    if profile_user != user:
        return "That room isn't marked as your profile room, so it can't become your Profile Room here."
    if membership != "join":
        return "You need to be in that room."
    return None


_ENCRYPTED_ROOM = (
    "That room is end-to-end encrypted, and I can't read encrypted messages, so it can't be your Profile Room. "
    "Choose an unencrypted room or a new one (once a room is encrypted it can't be switched back)."
)


def _record_values(record: Any, base: str, final: dict[str, Any]) -> dict[str, Any]:
    """The ActorRecord fields that ``final`` room values give."""
    def url(mxc: str | None) -> str | None:
        if not mxc:
            return None
        try:
            return media_url(domains.base_of(record.username, base), mxc)
        except ValueError:
            return None
    changes: dict[str, Any] = {}
    if final.get("display_name"):
        changes["display_name"] = final["display_name"]
    if "avatar_mxc" in final:
        changes["icon_url"] = url(final["avatar_mxc"])
    if "banner_mxc" in final:
        changes["banner_url"] = url(final["banner_mxc"])
    if final.get("topic") is not None:
        changes["summary"] = final["topic"]
    return changes


async def _settle_record(request: Request, username: str, room_id: str, desired: dict[str, Any]) -> None:
    """Before the bot sets ``desired`` in the room: make the identity show
    what the room will show (its current state, with the fields the owner
    may set replaced by ``desired``), so the room's own change handlers
    find nothing left to publish and the profile goes out once."""
    repository = request.app.state.repository
    synapse = request.app.state.synapse
    config = request.app.state.config
    record = await repository.get_local_actor(username)
    if record is None:
        return
    bot = primary_bot(config)
    final: dict[str, Any] = {}
    try:
        power = await profile_sync.room_power(synapse, room_id, bot)
        for name in ("display_name", "avatar_mxc", "banner_mxc", "topic"):
            final[name] = await profile_sync.read_room_value(synapse, room_id, name, bot)
    except SynapseError:
        return
    for name, value in desired.items():
        if profile_sync.may_set(power, record.matrix_user_id, profile_sync.EVENT_TYPES[name]):
            final[name] = value
    if final.get("topic") is None and record.summary:
        final.pop("topic", None)
    for mxc in (final.get("avatar_mxc"), final.get("banner_mxc")):
        if mxc:
            await repository.mark_media_published(mxc)
    updated = dataclasses.replace(record, **_record_values(record, config.bridge.public_base_url, final))
    if updated != record:
        await repository.register_local_actor(updated)
        try:
            await push_profile_update(request, updated)
        except Exception:
            logger.warning("Could not push the new profile of %s", username, exc_info=True)


async def _store_sync(
    request: Request, username: str, room_id: str, *, sync: bool, global_profile: dict | None,
    desired: dict[str, Any], result: profile_sync.ApplyResult,
) -> None:
    applied: dict[str, Any] = {}
    if sync and global_profile is not None:
        for name in profile_sync.SYNCED_FIELDS:
            if name in result.done or (name == "display_name" and global_profile[name] is None):
                applied[name] = global_profile[name]
    wanted = {
        name: value for name, value in desired.items()
        if name not in result.done and name not in result.not_allowed and (not sync or name == "topic")
    }
    await profile_sync.save_state(request.app.state.repository, username, {
        "room_id": room_id, "on": sync, "applied": applied, "wanted": wanted,
    })


@router.post("/widget/api/new_profile")
async def widget_new_profile(request: Request) -> JSONResponse:
    """The combined Create Profile form: a new Profile Room, or an existing
    room of the user's adopted as one, with name, avatar, banner and bio
    set and, with ``sync``, kept following the user's global profile
    (``bridge.profile_sync``). ``dry_run`` checks what can be checked
    without changing anything."""
    user = _session_user(request)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "Expected a JSON body")
    if not isinstance(body, dict):
        raise HTTPException(400, "Expected a JSON object")
    custom_id = body.get("custom_id") or ""
    room_id = body.get("room_id") or ""
    sync, dry_run = body.get("sync", False), body.get("dry_run", False)
    if not isinstance(custom_id, str) or not isinstance(room_id, str):
        raise HTTPException(400, "custom_id and room_id must be strings")
    if not isinstance(sync, bool) or not isinstance(dry_run, bool):
        raise HTTPException(400, "sync and dry_run must be true or false")
    room_id = room_id.strip()
    if room_id and not _ROOM_ID.fullmatch(room_id):
        raise HTTPException(400, "room_id must be a room ID")
    display_name = _optional_text(body, "display_name", _MAX_NAME_CHARS, strip=True) or None
    bio = _optional_text(body, "bio", _MAX_BIO_CHARS, strip=False)
    avatar_mxc, banner_mxc = _optional_mxc(body, "avatar_mxc"), _optional_mxc(body, "banner_mxc")
    custom_id = custom_id.strip()

    username, existing, _first, rejection = await _new_profile_username(request, sender=user, custom_id=custom_id)
    if rejection is not None:
        return _answer(False, rejection)
    if existing is not None and existing.room_id:
        return _answer(False, f"You already have {domains.handle(existing.username, at=False)}, in another room.")

    config = request.app.state.config
    synapse = request.app.state.synapse
    bot = bot_for_user(config, user)
    if room_id:
        used_as = await _room_already_bridged_as(request, room_id)
        if used_as is not None:
            return _answer(False, f"That room is already {used_as}, so it can't become your Profile Room.")
        try:
            member = await synapse.get_room_state(room_id, "m.room.member", bot, as_user_id=bot)
        except SynapseError:
            member = {}
        if (member or {}).get("membership") == "ban":
            return _answer(False, f"{bot} is banned from that room. Unban it first.")
        try:
            # Readable before joining only where the room lets the bot see its state.
            await synapse.get_room_state(room_id, "m.room.encryption", as_user_id=bot)
        except SynapseError:
            pass
        else:
            return _answer(False, _ENCRYPTED_ROOM)
    if dry_run:
        return _answer(True, None)

    global_profile = await profile_sync.read_global_profile(synapse, user) if sync else None
    if sync and global_profile is None:
        return _answer(False, "Couldn't read your Matrix profile right now. Try again in a moment.")
    if sync:
        desired: dict[str, Any] = {name: global_profile[name] for name in profile_sync.SYNCED_FIELDS}
        if desired["display_name"] is None:
            del desired["display_name"]
    else:
        desired = {
            name: value for name, value in
            (("display_name", display_name), ("avatar_mxc", avatar_mxc), ("banner_mxc", banner_mxc))
            if value is not None
        }
    if bio is not None:
        desired["topic"] = bio

    try:
        if not room_id:
            return await _new_profile_in_new_room(request, user, username, custom_id, sync, global_profile, desired)
        return await _new_profile_in_room(request, user, username, custom_id, room_id, sync, global_profile, desired)
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver rejected that action. Try again.") from exc


async def _new_profile_in_new_room(
    request: Request, user: str, username: str, custom_id: str, sync: bool,
    global_profile: dict | None, desired: dict[str, Any],
) -> JSONResponse:
    ok, message = await _handle_create_profile(
        request, sender=user, room_id="", custom_id=custom_id,
        display_name_override=desired.get("display_name"), avatar_mxc_override=desired.get("avatar_mxc"),
        topic_override=desired.get("topic"),
    )
    record = await request.app.state.repository.get_local_actor(username)
    if not ok or record is None or not record.room_id:
        return _answer(False, message or "Could not create your profile.")
    # The bot made the room, so it has the power; only the banner is left.
    result = profile_sync.ApplyResult(done={name for name in desired if name != "banner_mxc"})
    if desired.get("banner_mxc"):
        await _settle_record(request, username, record.room_id, {"banner_mxc": desired["banner_mxc"]})
        result.merge(await profile_sync.apply_fields(
            request.app, record.room_id, {"banner_mxc": desired["banner_mxc"]}, owner=user,
        ))
    else:
        result.done.add("banner_mxc")
    await _store_sync(request, username, record.room_id, sync=sync, global_profile=global_profile, desired=desired, result=result)
    return _answer(True, message, result.needs_power)


async def _new_profile_in_room(
    request: Request, user: str, username: str, custom_id: str, room_id: str, sync: bool,
    global_profile: dict | None, desired: dict[str, Any],
) -> JSONResponse:
    synapse = request.app.state.synapse
    # The bot the page invited: the user's own domain's when it has one,
    # which then runs the room (bridge.domain_bots).
    bot = bot_for_user(request.app.state.config, user)
    try:
        await synapse.join_room(room_id, as_user_id=bot)
    except SynapseError:
        return _answer(False, f"I couldn't join that room. Invite {bot} to it first.")
    synapse.note_bot_room(room_id, bot)  # no-op for the primary bot

    async def refuse(message: str) -> JSONResponse:
        # Leave again, unless the room is one the bridge uses for something.
        if await _room_already_bridged_as(request, room_id) is None:
            try:
                await synapse.leave_room(room_id, as_user_id=bot)
            except SynapseError:
                logger.info("Could not leave %s again", room_id, exc_info=True)
            if bot != primary_bot(request.app.state.config):
                synapse.forget_bot_room(room_id)
        return _answer(False, message)

    problem = await _eligible_room_problem(request, user, room_id)
    if problem is not None:
        return await refuse(problem)
    ok, message = await link_profile_room(
        request, sender=user, room_id=room_id, custom_id=custom_id, notice_room="", fill_blank_name_avatar=False,
    )
    if not ok:
        return await refuse(message)
    await profile_sync.wait_for_sibling_grant(request.app, room_id, list(desired))
    await _settle_record(request, username, room_id, desired)
    result = await profile_sync.apply_fields(
        request.app, room_id, desired, owner=user,
        formatted_name=(global_profile or {}).get("formatted") if sync else None,
    )
    await _store_sync(request, username, room_id, sync=sync, global_profile=global_profile, desired=desired, result=result)
    # Said in the room too, as the other bridges do when they adopt a room.
    try:
        await synapse.send_message_event(room_id, {
            "msgtype": "m.notice",
            "body": f"This is now the Profile Room of {domains.handle(username)}. "
                    "What you post here is published on the fediverse.",
        }, as_user_id=bot)
    except SynapseError:
        logger.info("Could not say in %s that it is now a Profile Room", room_id, exc_info=True)
    if result.not_allowed:
        message += " Some of the profile wasn't set, as you may not change it in that room yourself."
    return _answer(True, message, result.needs_power)


@router.post("/widget/api/profile_sync_now")
async def widget_profile_sync_now(request: Request) -> JSONResponse:
    """Apply profile sync, and what the Create Profile form asked for but
    couldn't be set yet, to the caller's Profile Room now (after the bot's
    power was raised). ``room_id`` picks the Profile Room; without it, the
    caller's Active identity's."""
    user = _session_user(request)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    room_id = body.get("room_id") if isinstance(body, dict) else None
    repository = request.app.state.repository
    if room_id:
        if not isinstance(room_id, str):
            raise HTTPException(400, "room_id must be a string")
        record = await repository.get_local_actor_by_room_id(room_id)
    else:
        record = await repository.get_local_actor_by_matrix_id(user)
    if record is None or record.matrix_user_id != user or not record.room_id:
        return _answer(False, "That isn't one of your Profile Rooms.")
    try:
        result = await profile_sync.sync_room(request.app, record.username, force=True, pending=True)
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver rejected that action. Try again.") from exc
    return _answer(True, describe_sync_result(result), result.needs_power if result else None)


@router.post("/widget/api/profile_sync")
async def widget_profile_sync(request: Request) -> JSONResponse:
    """Turn profile sync on or off for one of the caller's Profile Rooms
    (the Profile page's switch, as ``;sync profile on|off``)."""
    user = _session_user(request)
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("room_id"), str) or not isinstance(body.get("on"), bool):
        raise HTTPException(400, "Expected room_id and on")
    record = await request.app.state.repository.get_local_actor_by_room_id(body["room_id"])
    if record is None or record.matrix_user_id != user or not record.room_id:
        return _answer(False, "That isn't one of your Profile Rooms.")
    try:
        result = await profile_sync.set_sync(request.app, record, body["on"])
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver rejected that action. Try again.") from exc
    if not body["on"]:
        return _answer(True, "Profile sync is off. The room keeps its current name, avatar and banner.")
    return _answer(True, "Profile sync is on. " + describe_sync_result(result), result.needs_power if result else None)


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


# -- kept for the user (bridge.widget_prefs) -----------------------------------
#
# In identity_settings, under the Matrix user ID as its username: that always
# starts with "@", which no identity's username ever does, and nothing reads
# that table but by an identity's username.

_PREFS = frozenset(("instances",))  # the Browse instance list
_PREFS_KEY = "widget_prefs"


async def _kept_prefs(request: Request, user: str) -> dict[str, Any]:
    if not user.startswith("@"):
        raise HTTPException(400, "Not a Matrix user.")
    return widget_prefs.load((await request.app.state.repository.get_identity_settings(user)).get(_PREFS_KEY))


@router.get("/widget/api/prefs")
async def get_prefs(request: Request) -> JSONResponse:
    user = _session_user(request)
    return JSONResponse(widget_prefs.answer(await _kept_prefs(request, user), _PREFS))


@router.put("/widget/api/prefs")
async def put_prefs(request: Request) -> JSONResponse:
    user = _session_user(request)
    stored = await widget_prefs.change(request, await _kept_prefs(request, user), _PREFS)
    repository = request.app.state.repository
    if stored is None:
        await repository.clear_identity_setting(user, _PREFS_KEY)
    else:
        await repository.set_identity_setting(user, _PREFS_KEY, stored)
    return JSONResponse({"ok": True})


# -- icon ----------------------------------------------------------------------


_AVATAR_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp", "image/avif")


async def _profile_image(request: Request, field: str, what: str) -> Response:
    user = _session_user(request)
    synapse = request.app.state.synapse
    try:
        mxc = str((await synapse.get_profile(user)).get(field) or "")
        server, _, media_id = mxc.removeprefix("mxc://").partition("/")
        download = await synapse.download_media(server, media_id) if mxc.startswith("mxc://") and media_id and "/" not in media_id else None
    except SynapseError:
        download = None
    if download is None or download.content_type.split(";", 1)[0].strip().lower() not in _AVATAR_TYPES:
        raise HTTPException(404, f"No {what}")
    return Response(download.content, media_type=download.content_type, headers={
        "Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff",
    })


@router.get("/widget/api/my_avatar")
async def my_avatar(request: Request) -> Response:
    """The user's Matrix avatar, for the page to show what their profile
    would look like."""
    return await _profile_image(request, "avatar_url", "avatar")


@router.get("/widget/api/my_banner")
async def my_banner(request: Request) -> Response:
    """The user's global Matrix banner (``profile_sync.BANNER_PROFILE_FIELD``),
    like ``my_avatar``."""
    return await _profile_image(request, profile_sync.BANNER_PROFILE_FIELD, "banner")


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


# What a bundled copy's loader gets the current page from (config.json "live").
add_bundle_routes(router, _PAGE, "activitypub")
