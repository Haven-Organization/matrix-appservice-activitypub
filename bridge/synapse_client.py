"""Async wrapper around the Synapse Client-Server and Admin APIs.

Every interaction this bridge has with Matrix goes through this client --
Constraint #3 in the project brief requires Client-Server/Admin API access
as the primary integration path, with direct database access only as a
documented, abstracted fallback (not implemented here; none of today's
endpoints need it).

The client is intentionally a thin, typed wrapper: it does not know about
ActivityPub, profile rooms, or ghosts -- that logic belongs in the Phase 3/4
bridge handlers that call these methods.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote

import httpx

from bridge.social_chat import as_chat

logger = logging.getLogger(__name__)


class SynapseError(Exception):
    """Raised when Synapse returns an error response."""

    def __init__(self, status_code: int, errcode: str | None, error: str | None) -> None:
        self.status_code = status_code
        self.errcode = errcode
        self.error = error
        super().__init__(f"Synapse error {status_code} {errcode}: {error}")


@dataclass(frozen=True)
class MediaDownload:
    """Result of fetching a piece of media from Synapse's authenticated media API."""

    content: bytes
    content_type: str
    content_disposition: str | None = None


def _room_version_is_v12_or_later(version: str) -> bool:
    """Numeric room versions ("1".."12"+) compare as ints; a handful of
    historical/experimental versions are non-numeric strings (e.g. an
    unstable MSC identifier some servers used before a version got its
    real number) -- treated as pre-v12 rather than raising, since that's
    the older, more conservative power-levels behavior and by far the
    common case for anything not cleanly numeric."""
    try:
        return int(version) >= 12
    except ValueError:
        return False


_NO_PROPAGATION = {"org.matrix.msc4069.propagate": "false"}

# The room a Client-Server request is about, from its path.
_ROOM_PATH = re.compile(r"^/_matrix/client/v[0-9]+/(?:rooms|join)/([^/]+)")


def edited_event_id(content: dict[str, Any]) -> str | None:
    """The event an edit (``m.replace`` with ``m.new_content``) replaces."""
    relates = content.get("m.relates_to")
    if not isinstance(content.get("m.new_content"), dict) or not isinstance(relates, dict):
        return None
    if relates.get("rel_type") != "m.replace" or not isinstance(relates.get("event_id"), str):
        return None
    return relates["event_id"]


def newly_mentioned(new: Any, previous: Any) -> dict[str, Any]:
    """An edit's top-level ``m.mentions`` under intentional mentions: only
    the users (and ``@room``) this version mentions that the version it
    replaces didn't. Repeating the full list would make push rules
    notify the people already mentioned all over again."""
    new = new if isinstance(new, dict) else {}
    previous = previous if isinstance(previous, dict) else {}
    seen = previous.get("user_ids") if isinstance(previous.get("user_ids"), list) else []
    users = new.get("user_ids") if isinstance(new.get("user_ids"), list) else []
    out: dict[str, Any] = {}
    fresh = [u for u in dict.fromkeys(users) if u not in seen]
    if fresh:
        out["user_ids"] = fresh
    if new.get("room") is True and previous.get("room") is not True:
        out["room"] = True
    return out


def version_mentions(original: Any, latest_edit: Any) -> dict[str, Any] | None:
    """The ``m.mentions`` of an event's current version: its newest edit's
    ``m.new_content`` if it has one, else its own content. ``None`` when
    the version can't be read (an encrypted event, say)."""
    if isinstance(latest_edit, dict):
        new_content = (latest_edit.get("content") or {}).get("m.new_content")
        return (new_content.get("m.mentions") or {}) if isinstance(new_content, dict) else None
    if not isinstance(original, dict) or original.get("type") == "m.room.encrypted":
        return None
    content = original.get("content")
    return (content.get("m.mentions") or {}) if isinstance(content, dict) else None


class SynapseClient:
    """Wraps the subset of the Client-Server and Admin APIs the bridge needs.

    Two tokens are relevant: the AppService's ``as_token`` (used for all
    Client-Server calls, impersonating ghosted users via ``user_id=``) and
    the homeserver admin token (used only for the ``/_synapse/admin`` API).
    Pass whichever is appropriate per call site; most bridge code will use
    the AppService token.

    An additional domain's own bot has a registration of its own (see
    ``bridge.domain_bots``): a request acting as that bot uses its token,
    and one acting as the primary bot in a room that bot is the bridge's
    bot in is made as that bot instead (``_acting``).
    """

    def __init__(
        self,
        base_url: str,
        *,
        as_token: str | None = None,
        admin_token: str | None = None,
        timeout: float = 15.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._as_token = as_token
        self._admin_token = admin_token
        self._client = httpx.AsyncClient(base_url=self._base_url, timeout=timeout)
        # Fetched once and cached (a running homeserver's own configured
        # default doesn't change) -- see _resolve_room_version_for_creation.
        self._default_room_version: str | None = None
        # Extra content for a user's join event (see bridge.ghosts.join_content).
        self.join_content: Callable[[str], Awaitable[dict[str, Any]]] | None = None
        # Additional domains' own bots (see bridge.domain_bots): the token
        # each acts with, and the rooms each one is the bridge's bot in.
        self._primary_bot: str | None = None
        self._bot_tokens: dict[str, str] = {}
        self._bot_rooms: dict[str, str] = {}
        # Bot encryption (bridge.e2ee), when bridge.encryption is on: the
        # primary bot's sends are encrypted in encrypted rooms, and get_event
        # decrypts when asked to (decrypt=True).
        self.e2ee: Any = None

    def configure_bots(self, primary_bot: str, bot_tokens: dict[str, str]) -> None:
        """``primary_bot`` is the primary registration's sender;
        ``bot_tokens`` maps each additional domain's bot to its as_token."""
        self._primary_bot = primary_bot
        self._bot_tokens = dict(bot_tokens)

    def note_bot_room(self, room_id: str, bot_user_id: str) -> None:
        """In ``room_id``, ``bot_user_id`` (a domain bot) acts for the primary bot."""
        if bot_user_id in self._bot_tokens:
            self._bot_rooms[room_id] = bot_user_id

    def forget_bot_room(self, room_id: str) -> None:
        self._bot_rooms.pop(room_id, None)

    def bot_of_room(self, room_id: str) -> str | None:
        """The domain bot acting in ``room_id``, or None (the primary bot)."""
        return self._bot_rooms.get(room_id)

    def _acting(self, path: str, token: str | None, as_user_id: str | None) -> tuple[str | None, str | None]:
        """The user and token a request acts with. The primary bot's request
        in a domain-bot room is made as that domain bot, and a domain bot
        always uses its own registration's token."""
        if not self._bot_tokens or token is None or token != self._as_token:
            return token, as_user_id
        acting = as_user_id or self._primary_bot
        if acting is not None and acting == self._primary_bot and self._bot_rooms:
            match = _ROOM_PATH.match(path)
            if match:
                bot = self._bot_rooms.get(unquote(match.group(1)))
                if bot is not None:
                    acting = bot
        if acting in self._bot_tokens:
            return self._bot_tokens[acting], acting
        return token, as_user_id

    def _bot_encrypts(self, room_id: str, as_user_id: str | None) -> bool:
        """Whether a request as ``as_user_id`` in ``room_id`` is the primary
        bot's own, made with its encryption device. A domain bot has none."""
        if self.e2ee is None or as_user_id not in (None, self._primary_bot, getattr(self.e2ee, "bot_mxid", None)):
            return False
        return room_id not in self._bot_rooms

    def set_timeout(self, timeout: float) -> None:
        """Change the request timeout of the live client (a
        federation.request_timeout settings change)."""
        self._client.timeout = httpx.Timeout(timeout)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "SynapseClient":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        content: bytes | None = None,
        content_type: str | None = None,
        as_user_id: str | None = None,
        timeout: float | None = None,
    ) -> Any:
        # Most C-S API responses are JSON objects, but a few (e.g. the full
        # room state endpoint) are top-level JSON arrays -- Any rather than
        # dict[str, Any] so both are honestly represented; callers that
        # expect an object still get one in practice.
        token, as_user_id = self._acting(path, token, as_user_id)
        headers: dict[str, str] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if content_type:
            headers["Content-Type"] = content_type

        request_params = dict(params or {})
        if as_user_id:
            request_params["user_id"] = as_user_id

        response = await self._client.request(
            method,
            path,
            headers=headers,
            params=request_params,
            json=json_body if content is None else None,
            content=content,
            timeout=timeout if timeout is not None else httpx.USE_CLIENT_DEFAULT,
        )
        if response.status_code >= 400:
            try:
                body = response.json()
            except ValueError:
                body = {}
            raise SynapseError(response.status_code, body.get("errcode"), body.get("error"))
        if response.content:
            return response.json()
        return {}

    # -- Client-Server API (as the AppService) ---------------------------------

    async def whoami(self, *, as_user_id: str | None = None) -> dict[str, Any]:
        return await self._request(
            "GET", "/_matrix/client/v3/account/whoami", token=self._as_token, as_user_id=as_user_id
        )

    async def get_versions(self) -> dict[str, Any]:
        """``GET /_matrix/client/versions`` -- public, unauthenticated, and
        side-effect-free, unlike ``register_appservice_user`` and friends.
        Used purely as a startup readiness probe: whether Synapse is
        actually up and answering requests yet, not whether any particular
        credential works."""
        return await self._request("GET", "/_matrix/client/versions")

    async def get_capabilities(self) -> dict[str, Any]:
        """``GET /_matrix/client/v3/capabilities`` -- unlike ``get_versions``,
        this one's authenticated (any valid access token; the AS token
        itself, representing the appservice's own sender user, works fine
        without an explicit ``as_user_id``)."""
        return await self._request("GET", "/_matrix/client/v3/capabilities", token=self._as_token)

    async def _resolve_room_version_for_creation(self, room_version: str | None) -> str:
        """The room version ``create_room`` will actually end up using --
        ``room_version`` itself if given, otherwise this homeserver's own
        configured default (fetched once via ``get_capabilities`` and
        cached, since that's not something that changes while this process
        is running). ``create_room`` needs to know this ahead of the
        request, not just accept whatever Synapse ends up doing, because
        the correct SHAPE of ``power_level_content_override``/
        ``additional_creators`` for "give someone full creator-tier parity"
        is opposite between pre-v12 and v12+ rooms (see ``create_room``'s
        own docstring) -- silently guessing wrong produces a real,
        confirmed-live 400 from Synapse, not a degraded-but-working room."""
        if room_version:
            return room_version
        if self._default_room_version is None:
            try:
                caps = await self.get_capabilities()
                self._default_room_version = (
                    caps.get("capabilities", {}).get("m.room_versions", {}).get("default") or "1"
                )
            except SynapseError:
                # Matches every other version-uncertain default in this
                # file: assume the more restrictive/older behavior (pre-v12
                # power-levels semantics) rather than the newer one, since
                # that's what the overwhelming majority of rooms actually
                # are and it degrades to an explicit, catchable SynapseError
                # rather than silently doing the wrong thing either way.
                self._default_room_version = "1"
        return self._default_room_version

    async def register_appservice_user(self, localpart: str) -> str:
        """Provision a ghost user via the AppService registration flow. Returns the full MXID."""
        body = await self._request(
            "POST",
            "/_matrix/client/v3/register",
            token=self._as_token,
            json_body={"type": "m.login.application_service", "username": localpart, "inhibit_login": True},
        )
        return body["user_id"]

    async def set_display_name(self, user_id: str, display_name: str, *, propagate: bool = True) -> None:
        """``propagate=False``: don't copy it into the user's rooms (MSC4069, on
        a homeserver that has it; others ignore it)."""
        await self._request(
            "PUT",
            f"/_matrix/client/v3/profile/{user_id}/displayname",
            token=self._as_token,
            json_body={"displayname": display_name},
            params=None if propagate else _NO_PROPAGATION,
            as_user_id=user_id,
        )

    async def set_avatar_url(self, user_id: str, mxc_uri: str, *, propagate: bool = True) -> None:
        await self._request(
            "PUT",
            f"/_matrix/client/v3/profile/{user_id}/avatar_url",
            token=self._as_token,
            json_body={"avatar_url": mxc_uri},
            params=None if propagate else _NO_PROPAGATION,
            as_user_id=user_id,
        )

    async def get_profile(self, user_id: str) -> dict[str, Any]:
        """Returns ``{"displayname": ..., "avatar_url": "mxc://..."}`` (keys may be absent)."""
        return await self._request(
            "GET", f"/_matrix/client/v3/profile/{user_id}", token=self._as_token
        )

    async def set_profile_field(self, user_id: str, key: str, value: Any) -> None:
        """Set an arbitrary profile field via MSC4133 (Extensible Profiles)
        -- same endpoint shape as ``set_display_name``/``set_avatar_url``,
        just with a caller-chosen key instead of one of the two fixed ones
        those hardcode. Requires the homeserver to actually support
        MSC4133; callers should expect a ``SynapseError`` on a homeserver
        that doesn't (there's no capability check here, since
        ``/_matrix/client/versions``' advertised unstable feature flag for
        this varies by deployment -- e.g. some Synapse versions use
        ``uk.tcpip.msc4133`` -- so the caller is better positioned to decide
        whether/how to surface that than this generic wrapper is)."""
        await self._request(
            "PUT",
            f"/_matrix/client/v3/profile/{user_id}/{quote(key, safe='')}",
            token=self._as_token,
            json_body={key: value},
            as_user_id=user_id,
        )

    async def delete_profile_field(self, user_id: str, key: str) -> None:
        """Remove an arbitrary profile field via MSC4133 -- the DELETE
        counterpart to ``set_profile_field``, same endpoint shape and same
        homeserver-support caveat. Used to retract a field that's no
        longer supposed to be set rather than leaving a stale value in place
        forever."""
        await self._request(
            "DELETE",
            f"/_matrix/client/v3/profile/{user_id}/{quote(key, safe='')}",
            token=self._as_token,
            as_user_id=user_id,
        )

    async def create_room(
        self,
        *,
        as_user_id: str | None = None,
        name: str | None = None,
        topic: str | dict[str, Any] | None = None,
        invite: list[str] | None = None,
        is_direct: bool = False,
        preset: str = "private_chat",
        avatar_mxc: str | None = None,
        room_type: str | None = None,
        room_version: str | None = None,
        predecessor: dict[str, Any] | None = None,
        join_rule: str | None = None,
        restricted_to_room_id: str | None = None,
        knock_restricted: bool = False,
        power_level_content_override: dict[str, Any] | None = None,
        additional_creators: list[str] | None = None,
    ) -> str:
        """Create a room. Returns the room ID.

        ``room_version``, if omitted, falls back to whatever this
        homeserver's own configured default room version is -- this method
        resolves that default itself (see ``_resolve_room_version_for_creation``)
        precisely so ``additional_creators`` (below) can always do the right
        thing regardless, without every caller needing to know or guess
        which version applies.

        ``additional_creators`` gives someone OTHER than the room's own
        creator (``as_user_id`` above) genuine creator-tier parity --
        permanent, unrevocable-by-ordinary-moderation status, for a peer
        that should stand alongside the creator (e.g. the bridge bot,
        historically kept at the same level as whichever ghost created the
        room) rather than someone who should merely be a highly privileged
        but still-revocable member (plain ``power_level_content_override``
        instead). This is expressed completely differently depending on
        the room's actual version, which is why this method handles the
        translation itself instead of leaving it to callers:

        - Room v12+: sets ``creation_content.additional_creators`` -- v12's
          own dedicated mechanism, since v12 reserves numeric power level
          100 for creators specifically and rejects a ``power_levels``
          event listing a creator (or anyone else claiming 100 outside
          this mechanism) at all.
        - Pre-v12: no such mechanism exists; expressed instead as an
          explicit ``power_level_content_override.users`` grant of 100 for
          each of ``additional_creators``, ALWAYS restating ``as_user_id``
          itself at 100 in the same override too. That restating is
          required, not cosmetic: Synapse rejects a ``power_level_content_override``
          that grants anyone power level 100 without the actual room
          creator ALSO appearing in it at 100 (confirmed live 2026-07-07 --
          not itself a version-specific rule, just a general sanity check
          that doesn't otherwise come up, since a plain ``users`` override
          not involving level 100 at all is unaffected).

        ``room_type`` sets ``creation_content.type`` -- a room's type is
        immutable once created (unlike ordinary state), so this is the only
        point it can ever be set; there's no way to retrofit it onto an
        already-existing room afterwards.

        ``predecessor`` sets ``creation_content.predecessor`` (``{"room_id":
        ..., "event_id": ...}``), the same field a native ``/upgraderoom``
        populates -- it's what makes bridge-aware clients show "this room
        continues from an earlier room" pointing back at the old room, the
        mirror image of the ``m.room.tombstone`` sent in the old room
        pointing forward. Just as immutable/one-shot as ``room_type``.

        ``join_rule``, if given (e.g. ``"knock"``), overrides the preset's
        own default join rule via an explicit ``m.room.join_rules`` entry in
        ``initial_state`` -- per the C-S API spec, an explicit
        ``initial_state`` entry for a given event type takes priority over
        whatever the preset would otherwise have generated for it.

        ``restricted_to_room_id``, if given, is a dedicated convenience for
        the one ``join_rule: "restricted"`` shape this bridge actually
        needs (MSC3083, stable since room v9): anyone already a MEMBER of
        ``restricted_to_room_id`` (typically a Space) can join this room
        with no invite at all, and can freely leave and rejoin later --
        Matrix re-checks the condition on every join attempt, it isn't a
        one-time grant. Sets both ``join_rule`` and the required ``allow``
        condition together, since a bare ``"restricted"`` join_rule with no
        ``allow`` list is meaningless (falls back to invite-only per spec).
        Mutually exclusive with ``join_rule`` above -- pass at most one.

        ``knock_restricted``, only meaningful together with
        ``restricted_to_room_id``, swaps the emitted join_rule from
        ``"restricted"`` to ``"knock_restricted"`` (MSC3787, stable since
        room v10): same ``allow`` condition, but someone who ISN'T a member
        of ``restricted_to_room_id`` can still knock instead of being
        rejected outright.

        ``power_level_content_override`` is applied on top of the preset's
        normally-computed ``m.room.power_levels`` content (per the C-S API
        spec), not a full replacement -- e.g. ``{"users": {mxid: 99}}``
        grants that one user near-admin while every other default (redact
        threshold, invite threshold, ...) stays whatever the preset would
        normally set. Deliberately NOT the right tool for granting someone
        exactly level 100 unless they're the actual creator -- see
        ``additional_creators`` above for that.
        """
        effective_version = await self._resolve_room_version_for_creation(room_version)
        is_v12_plus = _room_version_is_v12_or_later(effective_version)

        override = dict(power_level_content_override) if power_level_content_override else None
        # Synapse rejects ANY power_level_content_override.users on a
        # pre-v12 (non-implicit-creator) room unless as_user_id itself is
        # already a key in it -- regardless of what level it's granted or
        # whether additional_creators is even in play (confirmed via
        # synapse/handlers/room.py's own "'users' did not contain %s"
        # check). setdefault so an explicit level a caller already put
        # there for as_user_id is never clobbered.
        if not is_v12_plus and override and "users" in override:
            override = dict(override)
            users_override = dict(override.get("users") or {})
            if as_user_id:
                users_override.setdefault(as_user_id, 100)
            override["users"] = users_override
        if additional_creators and not is_v12_plus:
            override = dict(override or {})
            users_override = dict(override.get("users") or {})
            if as_user_id:
                users_override.setdefault(as_user_id, 100)
            for peer in additional_creators:
                users_override[peer] = 100
            override["users"] = users_override

        body: dict[str, Any] = {"preset": preset, "is_direct": is_direct}
        if room_version:
            body["room_version"] = room_version
        if name:
            body["name"] = name
        if isinstance(topic, str) and topic:
            body["topic"] = topic
        if invite:
            body["invite"] = invite
        initial_state: list[dict[str, Any]] = []
        if isinstance(topic, dict) and topic.get("topic"):
            # Full m.room.topic content, e.g. with an HTML version.
            initial_state.append({"type": "m.room.topic", "state_key": "", "content": topic})
        if avatar_mxc:
            initial_state.append({"type": "m.room.avatar", "state_key": "", "content": {"url": avatar_mxc}})
        if restricted_to_room_id:
            initial_state.append({
                "type": "m.room.join_rules", "state_key": "",
                "content": {
                    "join_rule": "knock_restricted" if knock_restricted else "restricted",
                    "allow": [{"type": "m.room_membership", "room_id": restricted_to_room_id}],
                },
            })
        elif join_rule:
            initial_state.append({"type": "m.room.join_rules", "state_key": "", "content": {"join_rule": join_rule}})
        if initial_state:
            body["initial_state"] = initial_state
        additional_creators_for_v12 = additional_creators if (additional_creators and is_v12_plus) else None
        if room_type or predecessor or additional_creators_for_v12:
            creation_content: dict[str, Any] = {}
            if room_type:
                creation_content["type"] = room_type
            if predecessor:
                creation_content["predecessor"] = predecessor
            if additional_creators_for_v12:
                creation_content["additional_creators"] = additional_creators_for_v12
            body["creation_content"] = creation_content
        if override:
            body["power_level_content_override"] = override
        result = await self._request(
            "POST", "/_matrix/client/v3/createRoom", token=self._as_token, json_body=body, as_user_id=as_user_id
        )
        return result["room_id"]

    async def get_joined_rooms(self, user_id: str) -> list[str]:
        """``GET .../joined_rooms`` -- every room ``user_id`` currently has
        ``join`` membership in, as THEMSELVES (AS impersonation via
        ``as_user_id``) -- ordinary Client-Server API, no admin token
        needed. Only ever correct for an account within this bridge's OWN
        registered AS namespace (a ghost, or the bot) -- there is no C-S
        way to ask this for an arbitrary OTHER real human account, which
        is exactly the gap ``admin_list_joined_rooms`` below covers
        instead."""
        result = await self._request(
            "GET", "/_matrix/client/v3/joined_rooms", token=self._as_token, as_user_id=user_id
        )
        return result.get("joined_rooms") or []

    async def get_joined_members(self, room_id: str, *, as_user_id: str | None = None) -> list[str]:
        """``GET .../joined_members`` -- the user IDs currently joined to
        ``room_id``. ``as_user_id`` must itself already be joined (this is
        an ordinary Client-Server endpoint, not an admin one), which every
        bridge-created room's bot/ghost creator always is."""
        result = await self._request(
            "GET", f"/_matrix/client/v3/rooms/{room_id}/joined_members", token=self._as_token, as_user_id=as_user_id
        )
        return list(result.get("joined", {}).keys())

    async def invite_user(self, room_id: str, user_id: str, *, as_user_id: str | None = None) -> None:
        await self._request(
            "POST",
            f"/_matrix/client/v3/rooms/{room_id}/invite",
            token=self._as_token,
            json_body={"user_id": user_id},
            as_user_id=as_user_id,
        )

    async def join_room(
        self, room_id_or_alias: str, *, as_user_id: str | None = None, timeout: float | None = None,
    ) -> str:
        """Join ``as_user_id`` to a room. A no-op when they're already
        joined: Synapse writes a new member event for a repeat join whose
        content differs from the current one, built from the global profile,
        so it would drop fields the bridge added (the MSC4589 formatted
        displayname, which a later step then puts back) or the restricted
        join's ``join_authorised_via_users_server``, each time showing in
        clients as "made no changes". ``timeout``: seconds to wait for the
        join, in place of the client's default (a big space can take
        Synapse longer)."""
        if as_user_id and room_id_or_alias.startswith("!"):
            try:
                member = await self.get_room_state(room_id_or_alias, "m.room.member", as_user_id, as_user_id=as_user_id)
            except SynapseError:
                member = {}  # not in the room (or can't see it): join
            if member.get("membership") == "join":
                return room_id_or_alias
        extra = await self.join_content(as_user_id) if as_user_id and self.join_content else {}
        result = await self._request(
            "POST",
            f"/_matrix/client/v3/join/{room_id_or_alias}",
            token=self._as_token,
            json_body=extra or None,
            as_user_id=as_user_id,
            timeout=timeout,
        )
        return result["room_id"]

    async def resolve_room_alias(self, room_alias: str) -> str:
        """Look up the room ID a published alias (``#foo:example.org``)
        currently points to. Raises ``SynapseError`` (``M_NOT_FOUND``) for
        an alias nobody's published -- callers decide how to surface
        that, same as everywhere else in this client."""
        result = await self._request(
            "GET",
            f"/_matrix/client/v3/directory/room/{quote(room_alias, safe='')}",
            token=self._as_token,
        )
        return result["room_id"]

    async def leave_room(self, room_id: str, *, as_user_id: str | None = None) -> None:
        """Leave ``room_id``, or decline an invite to it."""
        await self._request(
            "POST",
            f"/_matrix/client/v3/rooms/{room_id}/leave",
            token=self._as_token,
            json_body={},
            as_user_id=as_user_id,
        )

    async def forget_room(self, room_id: str, *, as_user_id: str | None = None) -> None:
        """Forget ``room_id`` after leaving it, so it drops out of the user's room list."""
        await self._request(
            "POST",
            f"/_matrix/client/v3/rooms/{room_id}/forget",
            token=self._as_token,
            json_body={},
            as_user_id=as_user_id,
        )

    async def kick_user(
        self, room_id: str, user_id: str, *, as_user_id: str | None = None, reason: str | None = None
    ) -> None:
        body: dict[str, Any] = {"user_id": user_id}
        if reason:
            body["reason"] = reason
        await self._request(
            "POST",
            f"/_matrix/client/v3/rooms/{room_id}/kick",
            token=self._as_token,
            json_body=body,
            as_user_id=as_user_id,
        )

    async def send_state_event(
        self,
        room_id: str,
        event_type: str,
        state_key: str,
        content: dict[str, Any],
        *,
        as_user_id: str | None = None,
    ) -> str:
        # state_key is a single path *segment* per the C-S API, but ours are
        # often full IRIs (e.g. "activitypub://https://instance/users/x") --
        # loaded with literal "/"s that, left unescaped, split the path into
        # extra segments Synapse can't route, 404ing every single call.
        result = await self._request(
            "PUT",
            f"/_matrix/client/v3/rooms/{room_id}/state/{event_type}/{quote(state_key, safe='')}",
            token=self._as_token,
            json_body=content,
            as_user_id=as_user_id,
        )
        return result["event_id"]

    async def get_room_state(
        self, room_id: str, event_type: str, state_key: str = "", *, as_user_id: str | None = None
    ) -> dict[str, Any]:
        return await self._request(
            "GET",
            f"/_matrix/client/v3/rooms/{room_id}/state/{event_type}/{quote(state_key, safe='')}",
            token=self._as_token,
            as_user_id=as_user_id,
        )

    async def get_full_room_state(self, room_id: str, *, as_user_id: str | None = None) -> list[dict[str, Any]]:
        """``GET .../state`` -- every current state event in the room, as a
        flat list. For when the specific event type/state_key isn't known
        in advance -- e.g. recovering which ActivityPub actor an old room
        represents from its own permanent ``m.bridge`` state, without
        already knowing the exact state_key to fetch it directly via
        ``get_room_state``."""
        return await self._request(
            "GET", f"/_matrix/client/v3/rooms/{room_id}/state", token=self._as_token, as_user_id=as_user_id
        )

    async def send_message_event(
        self,
        room_id: str,
        content: dict[str, Any],
        *,
        event_type: str = "m.room.message",
        as_user_id: str | None = None,
        txn_id: str | None = None,
        ts: int | None = None,
    ) -> str:
        """Send a message event. ``ts`` (Unix milliseconds) uses the
        Application Service API's "timestamp massaging" (the ``?ts=`` query
        parameter, no special registration capability needed) to set the
        event's displayed ``origin_server_ts`` to something other than
        "now" -- e.g. an ActivityPub post's own ``published`` time when
        mirroring it, so it shows the time it was actually posted rather
        than the time the bridge happened to process it. This does NOT
        change the event's actual position in the room's DAG (per spec, it
        is still appended at the tip as if sent "now") -- only its
        displayed timestamp.

        Always carries an ``m.mentions`` key on an ``m.room.message``
        (defaulting to ``{}`` when the caller didn't resolve any real
        mentions). Per Matrix's intentional-mentions spec (v1.7+), a
        server/client only falls back to the legacy
        ``.m.rule.contains_display_name``/``contains_user_name``/``@room``
        push rules when ``m.mentions`` is absent entirely -- an empty
        ``{}`` still counts as "this event has an opinion about mentions,
        and it's none," which turns those legacy rules off. Without this,
        a user's display name matching some incidental substring of a
        mirrored post (an event id, a URL fragment, ...) triggers a false
        highlight/push for them. A caller that resolved real mentions
        already set this key itself; ``setdefault`` only fills it in for
        everything else, in this one shared send path rather than at each
        of this bridge's many call sites. ``m.new_content`` (an edit's
        replacement content) gets the same treatment, since clients and
        push rules can evaluate it the same way."""
        if event_type == "m.room.message":
            # The bridge only sends an m.notice as the bot's own words, never
            # as a post. What the bot says as m.text (help, warnings, a
            # welcome) is marked where it's built: its repost cards are m.text
            # too, and those are posts.
            if content.get("msgtype") == "m.notice":
                content = as_chat(content)
            content.setdefault("m.mentions", {})
            new_content = content.get("m.new_content")
            if isinstance(new_content, dict):
                new_content.setdefault("m.mentions", content["m.mentions"])
        replaced = edited_event_id(content)
        if replaced:
            # m.new_content keeps everyone the new version mentions; the
            # top level names only who it newly mentions (see
            # newly_mentioned). If the version it replaces can't be read,
            # nobody is notified rather than everyone again.
            new_content = content["m.new_content"]
            new_content.setdefault("m.mentions", content.get("m.mentions") or {})
            previous = await self._previous_mentions(room_id, replaced, as_user_id)
            content["m.mentions"] = {} if previous is None else newly_mentioned(new_content["m.mentions"], previous)
        txn_id = txn_id or uuid.uuid4().hex
        params: dict[str, Any] | None = {"ts": ts} if ts is not None else None
        if self._bot_encrypts(room_id, as_user_id):
            event_type, content = await self._encrypt_for_bot(room_id, event_type, content)
        result = await self._request(
            "PUT",
            f"/_matrix/client/v3/rooms/{room_id}/send/{event_type}/{txn_id}",
            token=self._as_token,
            json_body=content,
            params=params,
            as_user_id=as_user_id,
        )
        return result["event_id"]

    async def get_event(
        self, room_id: str, event_id: str, *, as_user_id: str | None = None, decrypt: bool = False
    ) -> dict[str, Any]:
        """Fetch a single event's full content -- used to build a compact
        preview of a post being reacted to/reposted (see
        ``bridge.inbox_dispatch._notify_post_owner``) without needing to
        re-derive it from anywhere else, since a notification about it is
        sent into a different room (the bot's DM with the owner) than the
        one the actual post event lives in.

        ``decrypt``: with bot encryption on, an encrypted event is returned
        decrypted. Only for the bot's own "confirm" checks, never for an
        event whose content might be federated."""
        event = await self._request(
            "GET",
            f"/_matrix/client/v3/rooms/{room_id}/event/{event_id}",
            token=self._as_token,
            as_user_id=as_user_id,
        )
        if (
            decrypt
            and isinstance(event, dict)
            and event.get("type") == "m.room.encrypted"
            and self._bot_encrypts(room_id, as_user_id)
        ):
            # E.g. the bot's own encrypted warning a "confirm" replies to.
            decrypted = await self.e2ee.decrypt({**event, "room_id": event.get("room_id") or room_id})
            if decrypted is not None:
                return decrypted
        return event

    async def _previous_mentions(self, room_id: str, event_id: str, as_user_id: str | None) -> dict[str, Any] | None:
        """The ``m.mentions`` of the version an edit of ``event_id``
        replaces: the newest edit the server bundles with it, or else the
        original. ``None`` when that can't be read (gone, encrypted, or
        the homeserver didn't answer)."""
        try:
            event = await self.get_event(room_id, event_id, as_user_id=as_user_id)
            if not isinstance(event, dict):
                return None
            latest = ((event.get("unsigned") or {}).get("m.relations") or {}).get("m.replace")
            if isinstance(latest, dict) and "content" not in latest and isinstance(latest.get("event_id"), str):
                # Older servers bundle only the edit's ID.
                latest = await self.get_event(room_id, latest["event_id"], as_user_id=as_user_id)
        except (SynapseError, httpx.HTTPError):
            return None
        return version_mentions(event, latest)

    async def _encrypt_for_bot(self, room_id: str, event_type: str, content: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """``bridge.e2ee``'s encrypt_if_needed; on failure the event goes out
        unencrypted, as it did before bot encryption existed."""
        try:
            return await self.e2ee.encrypt_if_needed(room_id, event_type, content)
        except Exception:
            logger.warning("Could not encrypt the bot's %s in %s, sending it unencrypted", event_type, room_id, exc_info=True)
            return event_type, content

    async def redact_event(
        self,
        room_id: str,
        event_id: str,
        *,
        reason: str | None = None,
        as_user_id: str | None = None,
        txn_id: str | None = None,
    ) -> str:
        txn_id = txn_id or uuid.uuid4().hex
        body: dict[str, Any] = {}
        if reason:
            body["reason"] = reason
        result = await self._request(
            "PUT",
            f"/_matrix/client/v3/rooms/{room_id}/redact/{event_id}/{txn_id}",
            token=self._as_token,
            json_body=body,
            as_user_id=as_user_id,
        )
        return result["event_id"]

    async def get_relations(
        self,
        room_id: str,
        event_id: str,
        *,
        rel_type: str | None = None,
        event_type: str | None = None,
        limit: int = 50,
        as_user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """``GET /_matrix/client/v1/rooms/{roomId}/relations/{eventId}[/{relType}[/{eventType}]]``,
        flattened across pagination (bounded to 10 pages -- a single post's
        reactions or thread replies realistically never need more).

        Used to read back a post's ``m.reaction`` annotations (``rel_type=
        "m.annotation", event_type="m.reaction"``) and its thread replies
        (``rel_type="m.thread"``) for the public HTML rendering of a post/
        profile (see ``bridge.activitypub.routes``) -- nothing else in the
        bridge needs to read relations back out of Matrix, since every other
        flow tracks what it needs itself via ``ActorRepository``.
        """
        path = f"/_matrix/client/v1/rooms/{room_id}/relations/{event_id}"
        if rel_type:
            path += f"/{quote(rel_type, safe='')}"
            if event_type:
                path += f"/{quote(event_type, safe='')}"

        events: list[dict[str, Any]] = []
        params: dict[str, Any] = {"limit": limit}
        for _ in range(10):
            result = await self._request("GET", path, token=self._as_token, params=params, as_user_id=as_user_id)
            events.extend(result.get("chunk", []))
            next_batch = result.get("next_batch")
            if not next_batch:
                break
            params = {"limit": limit, "from": next_batch}
        return events

    async def latest_relation(
        self, room_id: str, event_id: str, *, rel_type: str, event_type: str, as_user_id: str | None = None,
    ) -> dict[str, Any] | None:
        """The newest event of ``event_type`` relating to ``event_id`` with
        ``rel_type``, or None: one page of one event, newest first."""
        path = (
            f"/_matrix/client/v1/rooms/{room_id}/relations/{event_id}"
            f"/{quote(rel_type, safe='')}/{quote(event_type, safe='')}"
        )
        result = await self._request(
            "GET", path, token=self._as_token, params={"limit": 1, "dir": "b"}, as_user_id=as_user_id
        )
        chunk = result.get("chunk") or []
        return chunk[0] if chunk else None

    async def get_room_messages(
        self,
        room_id: str,
        *,
        limit: int = 20,
        direction: str = "b",
        from_token: str | None = None,
        as_user_id: str | None = None,
        event_types: list[str] | None = None,
    ) -> dict[str, Any]:
        """``event_types``, if given, asks the homeserver for only those
        event types (a standard RoomEventFilter), so a reader looking for
        messages doesn't page through reactions and state.

        ``from_token``, if given, resumes pagination from a previous
        call's own ``"end"`` token -- lets a caller (the public profile
        page's "Older posts" pagination -- see ``bridge.activitypub.routes``)
        page through a room's full history a request at a time, using
        Synapse's own native cursor rather than the bridge re-fetching (or
        storing) anything about history it's already paged through."""
        params: dict[str, Any] = {"limit": limit, "dir": direction}
        if from_token:
            params["from"] = from_token
        if event_types:
            params["filter"] = json.dumps({"types": event_types}, separators=(",", ":"))
        return await self._request(
            "GET",
            f"/_matrix/client/v3/rooms/{room_id}/messages",
            token=self._as_token,
            params=params,
            as_user_id=as_user_id,
        )

    async def upload_media(
        self, data: bytes, content_type: str, filename: str, *, as_user_id: str | None = None
    ) -> str:
        """Upload media to the homeserver's media repository. Returns the ``mxc://`` URI."""
        result = await self._request(
            "POST",
            "/_matrix/media/v3/upload",
            token=self._as_token,
            content=data,
            content_type=content_type,
            params={"filename": filename},
            as_user_id=as_user_id,
        )
        return result["content_uri"]

    async def download_media(self, server_name: str, media_id: str) -> MediaDownload:
        """Download media via the (authenticated) Client-Server media API, using our own
        ``as_token``.

        This exists so the bridge can re-serve media to the public internet itself (see
        ``GET /media/{server}/{id}`` in ``bridge.activitypub.routes``): since Matrix media
        downloads require an access token (MSC3916), a remote fediverse server has no way
        to fetch ``.../​_matrix/client/v1/media/download/...`` directly. Always fetches the
        full file -- Range/206 handling for the public-facing response is the route's job.
        """
        response = await self._client.get(
            f"/_matrix/client/v1/media/download/{server_name}/{media_id}",
            headers={"Authorization": f"Bearer {self._as_token}"},
        )
        if response.status_code >= 400:
            try:
                body = response.json()
            except ValueError:
                body = {}
            raise SynapseError(response.status_code, body.get("errcode"), body.get("error"))
        return MediaDownload(
            content=response.content,
            content_type=response.headers.get("content-type", "application/octet-stream"),
            content_disposition=response.headers.get("content-disposition"),
        )

    async def verify_openid_token(self, access_token: str, *, host: str | None = None) -> str | None:
        """Verify a Matrix widget's OpenID token (obtained via the Widget
        API's ``get_openid_token`` action) and return the ``@user:server``
        it belongs to, or None if it's invalid/expired.

        Hits Synapse's own federation endpoint
        (``/_matrix/federation/v1/openid/userinfo``) directly at
        ``base_url`` rather than doing real federation server-discovery
        (well-known/SRV) against ``matrix_server_name`` -- this only ever
        verifies tokens for THIS homeserver's own users (see
        ``bridge.widget``'s caller, which checks ``matrix_server_name``
        is one of our own server names before ever calling this), and a
        typical single-process Synapse serves both the client-server and
        federation APIs off the same listener/port, so hitting our own
        already-configured ``base_url`` reaches it directly with no
        certificate/DNS-delegation complexity at all. This endpoint is
        deliberately unauthenticated/public per the Matrix spec (any
        relying party can verify any token), so no token/header of our own
        is needed for the call itself.

        ``host``: the server name the token was issued for, when it is
        another name of this homeserver than the one ``base_url`` answers
        as. A homeserver serving several names (Synaxis does) only knows a
        token when asked under the name it was issued for."""
        response = await self._client.get(
            "/_matrix/federation/v1/openid/userinfo", params={"access_token": access_token},
            headers={"Host": host} if host else None,
        )
        if response.status_code >= 400:
            return None
        try:
            body = response.json()
        except ValueError:
            return None
        sub = body.get("sub")
        return sub if isinstance(sub, str) else None

    # -- Admin API ---------------------------------------------------------

    async def admin_register_appservice_user(self, localpart: str) -> str:
        """Admin-API equivalent of ``register_appservice_user``, for use outside AS auth."""
        body = await self._request(
            "POST",
            "/_matrix/client/v3/register",
            token=self._admin_token,
            json_body={"type": "m.login.application_service", "username": localpart, "inhibit_login": True},
        )
        return body["user_id"]

    async def admin_whois(self, user_id: str) -> dict[str, Any]:
        return await self._request(
            "GET", f"/_synapse/admin/v1/whois/{user_id}", token=self._admin_token
        )

    async def admin_deactivate_user(self, user_id: str, *, erase: bool = False) -> None:
        await self._request(
            "POST",
            f"/_synapse/admin/v1/deactivate/{user_id}",
            token=self._admin_token,
            json_body={"erase": erase},
        )

    async def admin_is_server_admin(self, user_id: str) -> bool:
        """Whether ``user_id`` is flagged as a Synapse server admin (the
        ``admin`` field on the Admin API's user-details endpoint) -- used to
        gate bridge commands that manage rooms representing someone *else's*
        (a remote fediverse account's) identity to actual homeserver admins,
        not just anyone who happens to be in the room."""
        result = await self._request(
            "GET", f"/_synapse/admin/v2/users/{user_id}", token=self._admin_token
        )
        return bool(result.get("admin"))

    async def admin_list_joined_rooms(self, user_id: str) -> list[str]:
        """Every room ``user_id`` currently has ``join`` membership in --
        used by ``;delete profile``'s room sweep and ``;leave unfollowed``
        for an arbitrary REAL local user (never a ghost/the bot -- those
        use ``get_joined_rooms`` above instead, no admin token needed).
        ``bridge.commands._list_bridge_managed_rooms`` is the only caller;
        it falls back to a slower, no-admin-API alternative when
        ``bridge.use_synapse_admin_api`` is off, see that function's own
        docstring."""
        result = await self._request(
            "GET", f"/_synapse/admin/v1/users/{user_id}/joined_rooms", token=self._admin_token
        )
        return result.get("joined_rooms") or []

    async def admin_list_federation_destinations(self) -> list[dict[str, Any]]:
        """Every remote homeserver Synapse has ever tried to federate with,
        with its own outbound delivery health (``failure_ts``/``retry_last_ts``/
        ``retry_interval``, all ms epoch or 0/None) -- used by
        ``bridge.outage_recovery`` to detect OUR OWN network being down (many
        unrelated destinations all failing within the same tight window can't
        be explained by them, only by us). Fetched in one page (confirmed
        live 2026-08-13: ~9000 destinations, well under a second) rather than
        paginating via ``next_token`` -- ``order_by=failure_ts`` was tried
        first and returned malformed room-ID-shaped ``destination`` values on
        this Synapse version, so this deliberately fetches everything
        unsorted and leaves ordering to the caller."""
        result = await self._request(
            "GET", "/_synapse/admin/v1/federation/destinations",
            token=self._admin_token, params={"limit": 20000},
        )
        return result.get("destinations") or []
