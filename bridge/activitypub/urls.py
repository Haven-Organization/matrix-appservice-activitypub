"""Canonical URL builders for this bridge's ActivityPub endpoints.

Centralized so the Actor IRI scheme (``{base}/actor/{username}``, etc.) is
defined exactly once and stays consistent across routes, webfinger
documents, and outgoing signed requests.

A local actor on an additional domain (``bridge.domains``: stored as
``alice@example.com``) lives under that domain's own base URL instead of
the ``base_url`` passed in, which is always the primary one.
"""

from __future__ import annotations

import hashlib
import uuid

from bridge import domains


def _place(base_url: str, username: str) -> tuple[str, str]:
    """``(base URL, path name)`` of a local actor."""
    if "@" not in username:
        return base_url, username
    return domains.base_of(username, base_url), domains.local_part(username)


def actor_url(base_url: str, username: str) -> str:
    base, name = _place(base_url, username)
    return f"{base}/actor/{name}"


def new_activity_id(actor_id: str, kind: str, about: str | None = None) -> str:
    """An ID for an activity ``actor_id`` sends (``kind``: "announces",
    "updates"...). Always under the actor's own address, never the
    object's: the two can be on different domains (``bridge.domains``), and
    servers reject an activity whose ID isn't on its actor's domain
    (FEP-fe34). ``about`` (an object's ID) makes it the same every time for
    that object, so an outbox gives the ID the activity was sent with."""
    token = hashlib.sha256(about.encode()).hexdigest()[:32] if about else uuid.uuid4().hex
    return f"{actor_id}/{kind}/{token}"


def inbox_url(base_url: str, username: str) -> str:
    base, name = _place(base_url, username)
    return f"{base}/inbox/{name}"


def outbox_url(base_url: str, username: str) -> str:
    base, name = _place(base_url, username)
    return f"{base}/outbox/{name}"


def followers_url(base_url: str, username: str) -> str:
    base, name = _place(base_url, username)
    return f"{base}/followers/{name}"


def following_url(base_url: str, username: str) -> str:
    base, name = _place(base_url, username)
    return f"{base}/following/{name}"


def featured_url(base_url: str, username: str) -> str:
    base, name = _place(base_url, username)
    return f"{base}/featured/{name}"


def moderators_url(base_url: str, username: str) -> str:
    base, name = _place(base_url, username)
    return f"{base}/moderators/{name}"


def affiliations_url(base_url: str, username: str) -> str:
    """A hosted Group's or community's FEP-5219 affiliations collection."""
    base, name = _place(base_url, username)
    return f"{base}/affiliations/{name}"


def participants_url(base_url: str, username: str) -> str:
    """A semi-private Group's or community's FEP-5219 participants collection."""
    base, name = _place(base_url, username)
    return f"{base}/participants/{name}"


def main_key_id(base_url: str, username: str) -> str:
    return f"{actor_url(base_url, username)}#main-key"


def shared_inbox_url(base_url: str) -> str:
    return f"{base_url}/inbox"


def addressed_actor_ids(obj: dict) -> list[str]:
    """Every actor IRI a post is addressed to, in order: its ``audience``
    (FEP-1b12, as Lemmy and Mitra send), then ``to``, ``cc`` and its
    ``Mention`` tags. Pleroma and Mastodon have no ``audience``: a post to
    a group there just mentions it."""
    found: list[str] = []

    def add(value: object) -> None:
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, dict):
                item = item.get("id")
            if isinstance(item, str) and item not in found:
                found.append(item)

    add(obj.get("audience"))
    add(obj.get("to"))
    add(obj.get("cc"))
    tags = obj.get("tag")
    for tag in tags if isinstance(tags, list) else [tags]:
        if isinstance(tag, dict) and tag.get("type") == "Mention":
            add(tag.get("href"))
    return found


def username_from_actor_url(base_url: str, actor_id: str) -> str | None:
    """Reverse of ``actor_url`` -- the local username an actor IRI refers to,
    or None if it isn't one of ours (e.g. a remote actor's IRI)."""
    for base, domain in ((base_url, ""), *((d.public_base_url, d.domain) for d in domains.entries())):
        prefix = f"{base}/actor/"
        if not actor_id.startswith(prefix):
            continue
        rest = actor_id[len(prefix):]
        # A name with "@" is never a path name: alice@example.com lives
        # under example.com's own base, not the primary's.
        if not rest or "/" in rest or "@" in rest:
            return None
        return domains.stored(rest, domain)
    return None


def media_url(base_url: str, mxc_uri: str) -> str:
    """Public URL for the bridge's own media proxy (``GET /media/{server}/{id}``).

    Deliberately *not* a direct link to Synapse's media API -- that requires an
    access token (MSC3916 authenticated media) that remote fediverse servers
    don't have. The bridge fetches on their behalf instead; see
    ``bridge.synapse_client.SynapseClient.download_media``.
    """
    if not mxc_uri.startswith("mxc://"):
        raise ValueError(f"Not an mxc:// URI: {mxc_uri}")
    server_and_id = mxc_uri.removeprefix("mxc://")
    return f"{base_url}/media/{server_and_id}"


def resolve_own_media_proxy_mxc(base_url: str, url: str) -> str | None:
    """Reverse of ``media_url`` -- if ``url`` is our OWN media proxy link
    (i.e. we minted it ourselves for some earlier post's attachment, see
    ``build_ap_attachment``), returns the exact ``mxc://`` URI it encodes;
    ``None`` for anything else (a genuinely-remote URL).

    Used to recognize a reposted/quoted post's attachment as media we
    ALREADY have on this homeserver -- e.g. a local user's own post,
    reposted by a remote follower, carries an attachment URL pointing right
    back at this same proxy -- so it can be reused as-is instead of being
    downloaded through our own public endpoint and re-uploaded to Synapse
    as a brand new, wasteful, un-deduplicated copy (confirmed live
    2026-07-10: reposting the same local post from N different remote
    accounts produced N distinct mxc:// copies of the identical file).
    """
    prefix = next((f"{b}/media/" for b in (base_url, *(d.public_base_url for d in domains.entries()))
                   if url.startswith(f"{b}/media/")), None)
    if prefix is None:
        return None
    server_and_id = url.removeprefix(prefix)
    if server_and_id.count("/") != 1 or not all(server_and_id.split("/")):
        return None
    return f"mxc://{server_and_id}"
