"""An additional domain's own bot (``bridge.additional_domains`` entries
with ``as_token``/``hs_token``).

The homeserver gives such a domain a second appservice registration whose
sender is the bridge's bot localpart on that domain's
``matrix_server_name`` (e.g. ``@fediverse:example.com``) and whose user
namespace is only that bot. That bot greets the domain's users (that
server's users, and users of other homeservers whose grant puts their
identities on the domain): it is the one they start a DM with, it owns
their Notifications room, it creates and owns the rooms they make for
themselves (Profile Rooms and the rooms of the channels, communities and
groups they create, see ``bridge.commands._create_room_as``), a room they
adopt as their Profile Room with the widget's Create Profile, their space,
and the bot's place in their DM and Chat rooms (``bot_for_user``), and it
answers commands in the rooms it is in. Everything else (Remote User
Rooms and other shared rooms, ghosts, mirroring) stays with the primary
bot. The domain bot only joins
those rooms as a helper to invite its own users there (``bridge.inviting``),
and they are never recorded as its rooms.

Which rooms belong to a domain bot is not stored in the bridge database: it
is read back from the homeserver (the bot's joined rooms) at startup,
added where the bot joins a room, and dropped when it leaves one. The homeserver
client (``bridge.synapse_client``) holds that record and swaps the primary
bot for the domain bot in those rooms, so call sites keep acting "as the
bot" and the right one acts.
"""

from __future__ import annotations

import hmac
import logging
from typing import Any

from bridge import domains
from bridge.additional_domains import AdditionalDomain, is_local_server

logger = logging.getLogger(__name__)


def primary_bot(config: Any) -> str:
    return f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"


def _entries(config: Any) -> tuple[AdditionalDomain, ...]:
    return tuple(getattr(config.bridge, "additional_domains", ()) or ())


def bot_of(config: Any, entry: AdditionalDomain) -> str:
    return f"@{config.appservice.bot_localpart}:{entry.matrix_server_name}"


def domain_bots(config: Any) -> dict[str, AdditionalDomain]:
    """Every additional domain's own bot mxid, to its entry."""
    return {bot_of(config, entry): entry for entry in _entries(config) if entry.has_bot}


def domain_bot_for_user(config: Any, mxid: str) -> str | None:
    """The domain bot that greets ``mxid``: the bot of the additional domain
    for ``mxid``'s homeserver, when that domain has one."""
    server = mxid.partition(":")[2].lower()
    for entry in _entries(config):
        if entry.has_bot and entry.matrix_server_name == server:
            return bot_of(config, entry)
    return None


def identity_bot_for_user(config: Any, mxid: str) -> str | None:
    """The domain bot of the additional domain ``mxid``'s identities live
    on: their homeserver's own domain (``domain_bot_for_user``), or, for a
    user of another homeserver, the domain their grant names
    (``bridge.domains.grant_domain``), when that domain has a bot. Whether
    ``mxid`` may use the bridge at all is the caller's to check."""
    found = domain_bot_for_user(config, mxid)
    if found is not None:
        return found
    if is_local_server(config, mxid.partition(":")[2]):
        return None
    granted = domains.grant_domain(mxid)
    for entry in _entries(config):
        if granted and entry.has_bot and entry.domain == granted:
            return bot_of(config, entry)
    return None


def bot_for_user(config: Any, mxid: str) -> str:
    """The bot that owns ``mxid``'s DM and Notifications rooms: the bot of
    the domain their identities live on (``identity_bot_for_user``), else
    the primary bot."""
    return identity_bot_for_user(config, mxid) or primary_bot(config)


def is_domain_bot(mxid: str, config: Any) -> bool:
    return bool(mxid) and mxid in domain_bots(config)


def is_own_bot(mxid: str | None, config: Any) -> bool:
    """Whether ``mxid`` is this bridge's bot: the primary one or a domain's."""
    if not mxid:
        return False
    return mxid == primary_bot(config) or is_domain_bot(mxid, config)


def own_bots(config: Any) -> list[str]:
    return [primary_bot(config), *domain_bots(config)]


def registration_for_hs_token(config: Any, presented: str | None) -> str | None:
    """Which registration presented ``presented`` as its hs_token: ``""`` for
    the primary one, an additional domain's name for its bot's, or None when
    it is no token of ours."""
    if not presented:
        return None
    found: str | None = None
    if hmac.compare_digest(presented.encode(), str(config.appservice.hs_token).encode()):
        found = ""
    for entry in _entries(config):
        if entry.has_bot and hmac.compare_digest(presented.encode(), entry.hs_token.encode()):
            found = entry.domain if found is None else found
    return found


def configure_client(synapse: Any, config: Any) -> None:
    """Tell the homeserver client about the bots: which tokens act as which
    domain bot."""
    synapse.configure_bots(
        primary_bot(config),
        {mxid: entry.as_token for mxid, entry in domain_bots(config).items()},
    )


async def register_bots(synapse: Any, config: Any) -> None:
    """Make sure each domain bot exists, registered through its own
    registration (startup). One already registered is fine."""
    from bridge.synapse_client import SynapseError

    for entry in domain_bots(config).values():
        try:
            await synapse._request(
                "POST", "/_matrix/client/v3/register", token=entry.as_token,
                json_body={"type": "m.login.application_service", "username": config.appservice.bot_localpart,
                           "inhibit_login": True},
            )
        except SynapseError as exc:
            if exc.errcode != "M_USER_IN_USE":
                logger.error("Could not register the bot of %s: %s", entry.domain, exc.errcode or exc.status_code)


async def load_bot_rooms(synapse: Any, config: Any) -> None:
    """Read each domain bot's rooms back from the homeserver (startup). A
    room the primary bot is also in stays the primary bot's."""
    primary = primary_bot(config)
    for mxid in domain_bots(config):
        try:
            rooms = await synapse.get_joined_rooms(mxid)
        except Exception:
            logger.warning("Could not list the rooms of %s", mxid, exc_info=True)
            continue
        for room_id in rooms:
            if not await primary_is_joined(synapse, room_id, primary):
                synapse.note_bot_room(room_id, mxid)


async def primary_is_joined(synapse: Any, room_id: str, primary: str) -> bool:
    try:
        member = await synapse.get_room_state(room_id, "m.room.member", primary, as_user_id=primary)
    except Exception:
        return False
    return (member or {}).get("membership") == "join"


def track_membership(synapse: Any, config: Any, event: dict) -> None:
    """Forget a domain-bot room once the bot has left it or been removed.
    Rooms are remembered where the bot joins them (``bridge.membership``,
    ``bridge.notifications``) and at startup."""
    if event.get("type") != "m.room.member":
        return
    mxid = event.get("state_key") or ""
    room_id = event.get("room_id") or ""
    if not room_id or not is_domain_bot(mxid, config):
        return
    if (event.get("content") or {}).get("membership") in ("leave", "ban"):
        if synapse.bot_of_room(room_id) == mxid:
            synapse.forget_bot_room(room_id)
