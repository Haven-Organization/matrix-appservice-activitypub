"""Resolves Matrix mentions of fediverse-known accounts into proper
ActivityStreams ``Mention`` tags when federating an outbound post/reply.

Three distinct cases, handled by the two functions below:

``resolve_pill_mentions`` -- ``content["m.mentions"]["user_ids"]`` is a
Matrix client's own reliable, structural record of exactly who was
deliberately mentioned (picked from a mention autocomplete, a real pill),
so it's always trusted to add a ``Mention`` tag. The post's TEXT only ever
gets rewritten to the real ``@user@instance.org`` handle against one of two
signals literally present in THIS message: the raw mxid itself, if it's in
the plain body, or (the common case for a real pill -- most clients'
plain-body fallback is just the pill's own display text, not the mxid) the
visible text of the matching matrix.to anchor in ``formatted_body``. Never
by matching against the mentioned account's stored display name: unlike
either signal above, a display name has no structural link to THIS
message at all, so a substring replace against it can corrupt *unrelated*
prose in some other, unrelated message that happens to contain the same
word (a short/common display name -- "the", say -- would otherwise get
every one of its coincidental appearances in anyone else's post turned
into a mention link). When neither signal finds anything in the body (a
client that flattens the pill to something else entirely), the ``Mention``
tag still goes out -- ``m.mentions`` alone is explicit enough for that --
the body text is just left exactly as the client sent it, unlinked.
Covers both of the accounts we can resolve this way: a ghost
(a REMOTE fediverse account already mirrored here), and a real LOCAL Matrix
user who's linked their own fediverse profile -- mentioning a fellow bridge
user is otherwise indistinguishable, on the fediverse side, from a typo:
without resolving it to their own actor IRI, all that goes out is their
bare Matrix display name or mxid as inert plain text.

``resolve_plaintext_mentions`` -- a ``@user@instance.org`` handle typed out
by hand rather than picked from autocomplete never touches ``m.mentions`` at
all (Matrix has no concept of it), so it isn't a pill mention in the above
sense and ``resolve_pill_mentions`` never sees it. This scans the body text
directly for that shape and resolves each via WebFinger instead -- which
also transparently covers a hand-typed ``@user@ourdomain`` naming a local
bridge user, since webfinger for our own users resolves exactly like any
other account's.

``resolve_plaintext_mxid_mentions`` -- a third case: someone's own Matrix ID
(``@localpart:server_name``), rather than their fediverse handle, typed out
by hand -- e.g. copy-pasted from Element's member list instead of using the
mention autocomplete, so it never touches ``m.mentions`` either. Scans the
body text for that shape instead and resolves each the same way
``resolve_pill_mentions`` resolves a real pill (an exact-match repository
lookup, not WebFinger -- an MXID only ever identifies a ghost or local
bridge user we already track, never an arbitrary remote account the way a
hand-typed AP handle can).

Without either, a mention would federate out as either the mentioned
account's Matrix display name, its raw MXID, or (for a hand-typed handle)
inert text with no ``Mention`` tag at all -- meaningless in all three
cases, and not a real mention to anyone reading it from the fediverse
side, since the account being talked about wouldn't be tagged there,
linked, or notified.
"""

from __future__ import annotations

import html
import logging
import re
from urllib.parse import urlparse

import httpx
from fastapi import Request

from bridge import domains
from bridge.activitypub.remote_actor import RemoteActorFetchError, fetch_actor
from bridge.activitypub.urls import actor_url
from bridge.activitypub.webfinger import WebfingerError, WebfingerUnreachableError, resolve_remote_actor_id
from bridge.domain_bots import is_own_bot

logger = logging.getLogger(__name__)


def _extract_attributed_to(parent: dict) -> str | None:
    """Normalize a fetched object's ``attributedTo`` to a single actor IRI.

    Usually a bare string, but legally also an object with an ``id`` or a
    list of either (AS2 allows multi-attribution; the first entry is the
    conventional primary author).
    """
    attributed = parent.get("attributedTo")
    if isinstance(attributed, list):
        attributed = attributed[0] if attributed else None
    if isinstance(attributed, dict):
        attributed = attributed.get("id")
    return attributed if isinstance(attributed, str) and attributed else None


async def _author_handle(request: Request, author_id: str) -> str | None:
    """Best-effort ``@user@domain`` handle for an actor IRI -- the ghost
    profile we almost certainly already synced for them (that's whose
    mirrored post is being replied to), falling back to a live actor fetch.
    Returns None if neither works; the caller then skips the author's
    ``Mention`` (their delivery/threading via ``cc``/``inReplyTo`` never
    depended on it)."""
    profile = await request.app.state.repository.get_ghost_profile(author_id)
    if profile is not None and profile.handle:
        return profile.handle if profile.handle.startswith("@") else f"@{profile.handle}"
    try:
        actor_doc = await fetch_actor(request, author_id)
    except RemoteActorFetchError:
        return None
    username = actor_doc.get("preferredUsername") or author_id.rstrip("/").rsplit("/", 1)[-1]
    domain = urlparse(author_id).netloc
    if not username or not domain:
        return None
    return f"@{username}@{domain}"


async def collect_reply_participants(
    request: Request,
    parent_object_id: str,
    *,
    exclude_actor_ids: set[str],
    already_tagged: set[str],
) -> tuple[list[dict], list[str]]:
    """Build the ``Mention`` tags a reply owes the post it's replying to:
    the parent's author first, then everyone the parent itself mentions.

    Fediverse convention (Mastodon/Pleroma/Misskey alike) is that replying
    to a post keeps the whole conversation on the thread: the reply's own
    ``tag``/``cc`` carries a ``Mention`` for the parent's author AND for
    everyone in the parent's own ``Mention``\\ s. Receiving software derives
    its "reply to @a @b @c" participant line -- and who to notify -- from
    those tags, NOT from ``inReplyTo``/``cc`` alone: a reply whose tags
    name only the carried-over participants but not the author being
    directly replied to renders as a reply to everyone EXCEPT that person
    (confirmed live on Pleroma, 2026-07-03 -- once tags exist at all, the
    tag list wins over any inReplyTo-derived fallback rendering).

    Fetches the parent object live rather than persisting tags at mirror
    time: the parent may predate any such tracking, may be one of our own
    locally-published notes, or may have been edited since -- its current
    ``tag`` list is authoritative and one GET is cheap next to the delivery
    fan-out a reply already does. Returns ``(mention_tags, cc_actor_ids)``
    shaped exactly like ``resolve_pill_mentions``' return, meant to be
    merged the same way. Best-effort: any fetch/parse failure returns empty
    and the reply just goes out addressed as it always was.

    ``exclude_actor_ids`` -- actor IRIs to skip (the replying sender
    themselves, plus anyone their own message text already tags: re-tagging
    the sender would make them "reply to" themselves, and re-adding someone
    the sender deliberately tagged would duplicate the mention).
    ``already_tagged`` -- same skip-list keyed by lowercased
    ``user@domain`` handle instead, covering a hand-typed handle whose
    WebFinger resolution failed (present in the sender's tags with a
    GUESSED href -- see ``resolve_plaintext_mentions`` -- so href-based
    exclusion alone would miss it and tag them twice).
    """
    http_client = request.app.state.http_client
    try:
        response = await http_client.get(parent_object_id, headers={"Accept": "application/activity+json"})
        if response.status_code >= 400:
            logger.info("Fetching reply parent %s failed: HTTP %s", parent_object_id, response.status_code)
            return [], []
        parent = response.json()
    except (httpx.HTTPError, ValueError):
        logger.info("Could not fetch reply parent %s; sending reply without its participants", parent_object_id)
        return [], []

    if not isinstance(parent, dict):
        return [], []
    # Some software serves the wrapping Create activity at (or redirected
    # from) the object's own id -- the Note itself is then one level down.
    if parent.get("type") == "Create" and isinstance(parent.get("object"), dict):
        parent = parent["object"]

    tags: list[dict] = []
    cc: list[str] = []
    seen_hrefs: set[str] = set()

    # The author leads the mention list -- they're who this is a reply TO;
    # every mainstream implementation puts them first.
    author_id = _extract_attributed_to(parent)
    if author_id and author_id not in exclude_actor_ids:
        handle = await _author_handle(request, author_id)
        if handle is not None and handle.lstrip("@").lower() not in already_tagged:
            seen_hrefs.add(author_id)
            tags.append({"type": "Mention", "href": author_id, "name": handle})
            cc.append(author_id)

    raw_tags = parent.get("tag") or []
    if isinstance(raw_tags, dict):
        raw_tags = [raw_tags]
    for item in raw_tags:
        if not isinstance(item, dict) or item.get("type") != "Mention":
            continue  # Hashtag/Emoji tags aren't participants
        href = item.get("href")
        if not isinstance(href, str) or not href or href in exclude_actor_ids or href in seen_hrefs:
            continue
        name = item.get("name")
        if isinstance(name, str) and name.lstrip("@").lower() in already_tagged:
            continue
        seen_hrefs.add(href)
        tag: dict = {"type": "Mention", "href": href}
        if isinstance(name, str) and name:
            tag["name"] = name
        tags.append(tag)
        cc.append(href)
    return tags, cc


def _pill_anchor_text(formatted_body: str, mxid: str) -> str | None:
    """The visible text of a real matrix.to pill anchor for ``mxid`` in
    ``formatted_body``, if one is there -- e.g. ``"bronze"`` for
    ``<a href="https://matrix.to/#/@fedi_bronze...">bronze</a>``.

    This is NOT the display-name-matching this module's docstring warns
    against: that was matching a mentioned account's STORED profile name
    against arbitrary body text with no connection to whether a pill was
    even used, so a short/common display name corrupted unrelated prose in
    OTHER people's unrelated messages. This instead reads the one specific
    anchor THIS message's own sender wrote for THIS specific mxid -- the
    structural signal case 2 ("a Matrix ID mentioned using a formatted user
    pill") is actually supposed to key off, never anyone else's messages.
    A real pill's plain-``body`` fallback is routinely just this same
    display text, not the raw mxid (confirmed live 2026-10-17: Element's
    own pill renders exactly this way) -- so without this, the "mxid
    literally in body" check below almost never fires for an ordinary pill
    at all, only for the rarer client that puts the bare mxid in the
    plain-text fallback too.
    """
    match = re.search(
        rf'<a\s+href="https://matrix\.to/#/{re.escape(mxid)}(?:\?[^"]*)?"[^>]*>(.*?)</a>',
        formatted_body,
        re.IGNORECASE | re.DOTALL,
    )
    if match is None:
        return None
    text = re.sub(r"<[^>]+>", "", match.group(1))
    return html.unescape(text).strip() or None


async def resolve_pill_mentions(request: Request, body: str, content: dict) -> tuple[str, list[dict], list[str]]:
    """Given a Matrix ``m.room.message`` event's already-extracted ``body``
    text (whatever the caller has already decided is the post's actual
    text) and its full ``content`` dict, add a ``Mention`` tag for every
    ghost or local bridge user named in ``content["m.mentions"]["user_ids"]``
    -- an explicit, client-generated signal, always trusted -- and rewrite
    the mentioned text in ``body`` to their real ``@user@instance.org``
    handle: either the raw mxid itself, wherever that's literally present,
    or (the far more common shape for a real pill) the visible text of its
    own matrix.to anchor in ``formatted_body`` -- see ``_pill_anchor_text``.

    Deliberately does NOT fall back to matching a mentioned account's
    stored display name against the body: unlike either signal above, a
    stored display name is free text with no structural link to THIS
    message at all, so replacing it would risk corrupting unrelated prose
    in some other, unrelated message that happens to contain the same
    word. When neither signal finds anything in the body, the ``Mention``
    tag still goes out (``m.mentions`` alone is explicit enough), the body
    text is just left untouched.

    Returns ``(rewritten_body, ap_mention_tags, extra_cc_actor_ids)`` --
    ``ap_mention_tags`` are ActivityStreams ``Mention`` tag objects and
    ``extra_cc_actor_ids`` are the mentioned actors' IRIs, both meant to be
    merged into the outbound Note's own ``tag``/``cc`` so the mentioned
    account actually gets notified, not just referenced in the text.
    """
    mentioned_user_ids = (content.get("m.mentions") or {}).get("user_ids") or []
    if not mentioned_user_ids:
        return body, [], []

    config = request.app.state.config
    repository = request.app.state.repository
    ghost_prefix = f"@{config.appservice.user_prefix}"

    tags: list[dict] = []
    extra_cc: list[str] = []
    for mxid in mentioned_user_ids:
        if is_own_bot(mxid, config):
            continue  # tagging the bot is a command, not a mention to federate

        if mxid.startswith(ghost_prefix):
            profile = await repository.get_ghost_profile_by_mxid(mxid)
            if profile is None or not profile.handle:
                continue  # not a ghost we've ever actually synced a profile for
            actor_id, handle = profile.actor_id, profile.handle
        else:
            local_actor = await repository.get_local_actor_by_matrix_id(mxid)
            if local_actor is None:
                continue  # a real Matrix user with no fediverse profile on this bridge -- nothing to tag
            actor_id = actor_url(config.bridge.public_base_url, local_actor.username)
            handle = domains.handle(local_actor.username)

        if mxid in body:
            body = body.replace(mxid, handle)
        else:
            # The common case for a real pill (see _pill_anchor_text) --
            # the raw mxid usually isn't in plain body at all, only this
            # specific anchor's own visible text is. Still never matches a
            # mentioned account's stored display name (see this function's
            # own docstring for why not): the text replaced here comes from
            # THIS message's own formatted_body, structurally tied to this
            # exact mxid by the sender who wrote it, not from a lookup.
            formatted_body = content.get("formatted_body")
            pill_text = _pill_anchor_text(formatted_body, mxid) if isinstance(formatted_body, str) else None
            if pill_text and pill_text in body:
                body = body.replace(pill_text, handle)

        tags.append({"type": "Mention", "href": actor_id, "name": handle})
        extra_cc.append(actor_id)

    return body, tags, extra_cc


# A username segment can't start/end with one of its own separator
# characters, and the domain must have at least one "."-separated label
# after the first (i.e. an actual TLD) -- both narrow down what's matched
# to things that are plausibly real handles, e.g. excluding a sentence
# that merely trails off into "...@home." from being treated as one.
# Doesn't need to be a fully precise hostname/username grammar: anything
# that slips through anyway just fails the WebFinger lookup below and is
# left alone as plain text, same as a handle for an account that doesn't
# exist.
_PLAINTEXT_HANDLE_RE = re.compile(
    r"(?<![\w@])@(?P<user>[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?)"
    r"@(?P<domain>[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+)"
)


# A link's own text: a handle or Matrix ID inside one (a profile link such
# as https://example.social/@alice@example.org, or a matrix.to link) is
# part of the link, not a mention. Live 2026-12-19, two pasted profile
# links became mentions, and their linked handles broke the post's HTML.
_URL_SPAN_RE = re.compile(r"https?://[^\s<>\"]+")


def _outside_urls(pattern: re.Pattern, body: str):
    """``pattern``'s matches in ``body`` that aren't inside a URL."""
    spans = [m.span() for m in _URL_SPAN_RE.finditer(body)]
    for match in pattern.finditer(body):
        if not any(start <= match.start() < end for start, end in spans):
            yield match


async def resolve_plaintext_mentions(
    request: Request, body: str, *, already_tagged: set[str] | None = None
) -> tuple[list[dict], list[str]]:
    """Find ``@user@instance.org`` handles typed out as plain text -- rather
    than picked from a Matrix client's mention autocomplete, the only case
    ``resolve_pill_mentions`` (above) handles -- and resolve each via
    WebFinger into a proper ActivityStreams ``Mention`` tag, so the account
    named is actually linked/notified on the fediverse side instead of the
    handle just sitting there looking like a mention without being one.

    ``already_tagged`` -- the ``user@domain`` keys (lowercased) already
    covered by ``resolve_pill_mentions`` -- is skipped, to avoid a
    redundant WebFinger round-trip (and a duplicate ``Mention`` tag) for a
    handle already resolved that way.

    Best-effort per handle, same as ``resolve_pill_mentions`` -- but split
    into two different kinds of "couldn't resolve," handled two different
    ways (see ``bridge.activitypub.webfinger``'s ``WebfingerNotFoundError``
    vs ``WebfingerUnreachableError`` for the exact split):

    A domain that answers and confirms there's no such account (a 4xx
    response, or a JRD with no matching ``activity+json`` link) is a
    CONFIRMED negative -- guessing a link for it would point at something
    we've been explicitly told doesn't exist, so this leaves it as plain,
    unlinked text, same as ever.

    A domain that couldn't give a real answer at all (connection refused,
    timed out, DNS failure, a 5xx of its own -- never got anything to
    actually judge the account by) is different: we genuinely don't know
    whether the account exists, only that we can't check right now. Rather
    than leave a plausible-looking handle as dead text, this falls back to
    the conventional ``https://{domain}/@{username}`` profile-page URL --
    reliable across Mastodon/Pleroma/Akkoma/GoToSocial (and one most of
    them also content-negotiate on, redirecting a signed AP fetch to the
    real actor object, so it isn't purely cosmetic even though delivery
    can't be attempted against it directly). This is a genuine guess, not
    a confirmed resolution: it can be wrong for software that doesn't
    follow that convention (Misskey-family instances, most notably), and
    unlike a real resolution it's never added to delivery -- we have no
    confirmed inbox to send to, and a stale/wrong link is a much smaller
    problem than delivering to one.
    """
    already_tagged = already_tagged or set()
    http_client = request.app.state.http_client
    tags: list[dict] = []
    extra_cc: list[str] = []
    seen: set[str] = set()
    for match in _outside_urls(_PLAINTEXT_HANDLE_RE, body):
        username, domain = match.group("user"), match.group("domain")
        key = f"{username.lower()}@{domain.lower()}"
        if key in already_tagged or key in seen:
            continue
        seen.add(key)
        # The tag's own `name` keeps the EXACT casing as typed (match.group(0),
        # not the lowercased `key` used only for dedup/already_tagged above)
        # -- confirmed live 2026-07-31: plain_text_to_note_html's own anchor
        # insertion does a literal (case-sensitive) substring match against
        # the original body text, so a lowercased name like "@BadFediPosts"
        # typed but "@badfediposts" tagged silently never matched anything,
        # leaving the mention un-linked in content even though the Mention
        # tag itself was otherwise entirely correct.
        original_handle = match.group(0)
        try:
            actor_id = await resolve_remote_actor_id(http_client, key)
        except WebfingerUnreachableError:
            logger.info("Could not reach %r to resolve via WebFinger; linking a guessed profile URL", key)
            tags.append({"type": "Mention", "href": f"https://{domain}/@{username}", "name": original_handle})
            continue
        except WebfingerError:
            logger.info("Could not resolve plaintext mention %r via WebFinger; leaving as text", key)
            continue
        tags.append({"type": "Mention", "href": actor_id, "name": original_handle})
        extra_cc.append(actor_id)

    return tags, extra_cc


# Matrix's own localpart grammar (lowercase letters/digits plus ``._=-/``,
# see bridge.ghosts.sanitize_localpart_component) separated from a server
# name by ``:`` -- a real hostname, so (unlike a WebFinger handle) it needs
# at least one "."-separated label after the first. A match that isn't
# actually a known ghost/local user just fails the lookup below and is left
# alone as plain text, same safety net as _PLAINTEXT_HANDLE_RE above.
_PLAINTEXT_MXID_RE = re.compile(
    r"(?<![\w@])(?P<mxid>@[a-z0-9._=\-/]+"
    r":[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+)"
)


async def resolve_plaintext_mxid_mentions(
    request: Request, body: str, *, already_tagged: set[str] | None = None
) -> tuple[str, list[dict], list[str]]:
    """Find a ghost's or a local bridge user's full Matrix ID
    (``@localpart:server_name``) typed out as plain text -- e.g. copy-pasted
    rather than picked from the mention autocomplete, so it never touches
    ``m.mentions`` and ``resolve_pill_mentions`` never sees it -- and
    resolve it to a proper ``Mention`` tag the same way a real pill would
    be.

    A ghost's localpart is a lossy, one-way encoding of its real fediverse
    ``user``/``domain`` (see ``bridge.ghosts.ghost_localpart``) and is never
    parsed back apart here. Instead this does the same exact-match
    repository lookup ``resolve_pill_mentions`` already does for a real
    pill (``get_ghost_profile_by_mxid``/``get_local_actor_by_matrix_id``),
    just keyed off a plain-text MXID match instead of ``m.mentions``.
    Unlike ``resolve_plaintext_mentions``, this never falls back to
    WebFinger -- an MXID only ever names a ghost or local user this bridge
    already tracks, never an arbitrary remote account.

    ``already_tagged`` -- the ``user@domain`` keys (lowercased) already
    covered by a prior resolver -- is skipped, same convention as
    ``resolve_plaintext_mentions``.

    Returns ``(rewritten_body, ap_mention_tags, extra_cc_actor_ids)``, the
    same shape as ``resolve_pill_mentions`` -- ``rewritten_body`` has the
    typed MXID swapped for the resolved ``@user@domain`` handle, so the
    federated post doesn't carry a bare Matrix ID as its visible text.
    """
    already_tagged = already_tagged or set()
    config = request.app.state.config
    repository = request.app.state.repository
    ghost_prefix = f"@{config.appservice.user_prefix}"

    tags: list[dict] = []
    extra_cc: list[str] = []
    for match in _outside_urls(_PLAINTEXT_MXID_RE, body):
        mxid = match.group("mxid")
        if is_own_bot(mxid, config):
            continue  # tagging the bot is a command, not a mention to federate

        if mxid.startswith(ghost_prefix):
            profile = await repository.get_ghost_profile_by_mxid(mxid)
            if profile is None or not profile.handle:
                continue  # not a ghost we've ever actually synced a profile for
            actor_id, handle = profile.actor_id, profile.handle
        else:
            local_actor = await repository.get_local_actor_by_matrix_id(mxid)
            if local_actor is None:
                continue  # not a Matrix ID this bridge knows at all, or a local user with no fediverse profile
            actor_id = actor_url(config.bridge.public_base_url, local_actor.username)
            handle = domains.handle(local_actor.username)

        if handle.lstrip("@").lower() in already_tagged:
            continue

        body = body.replace(mxid, handle)
        tags.append({"type": "Mention", "href": actor_id, "name": handle})
        extra_cc.append(actor_id)

    return body, tags, extra_cc


async def reconstruct_note_mentions(
    request: Request, *, body: str, event_content: dict, in_reply_to: str | None, sender_actor_id: str,
) -> tuple[str, list[dict], dict[str, str]]:
    """Re-derive the ``Mention`` tag array (and the anchors it implies in
    ``content``) a Note's ORIGINAL delivery had, for a caller reconstructing
    it fresh from its Matrix event instead of trusting a previously pushed
    copy -- ``bridge.activitypub.routes``' ``get_note``/``get_outbox`` both
    need this: their own ``_reconstruct_note_body`` never carries any
    mentions at all (see its own docstring), so a served copy silently
    dropped every mention a real fediverse client already rendered once --
    confirmed live 2026-07-31 against Pleroma, which showed a hand-typed
    ``@user@instance`` as inert text and "Replying to poast" (its own
    no-real-mentions-found fallback) on refetch, despite the original
    ``Create`` delivery having gone out with a real tag for it.

    Mirrors ``bridge.reply_bridge.maybe_federate_reply``'s own pipeline
    exactly -- pill mentions, then hand-typed handles, then (for a reply)
    the parent's own participants -- just fed from the Matrix event's
    stored ``body``/``m.mentions`` instead of one a live send already
    consumed. Returns ``(rewritten_body, tags, mention_links)``:
    ``rewritten_body`` is ``body`` with any pill mention's display name/mxid
    swapped for its real handle (see ``resolve_pill_mentions``), and
    ``mention_links`` is ready for ``plain_text_to_note_html``. Best-effort
    throughout, same as every function it calls -- never raises."""
    body, tags, _ = await resolve_pill_mentions(request, body, event_content)
    already_tagged = {tag["name"].lstrip("@").lower() for tag in tags if tag.get("name")}
    plaintext_tags, _ = await resolve_plaintext_mentions(request, body, already_tagged=already_tagged)
    tags += plaintext_tags
    already_tagged = {tag["name"].lstrip("@").lower() for tag in tags if tag.get("name")}
    body, mxid_tags, _ = await resolve_plaintext_mxid_mentions(request, body, already_tagged=already_tagged)
    tags += mxid_tags

    if in_reply_to:
        participant_tags, _ = await collect_reply_participants(
            request,
            in_reply_to,
            exclude_actor_ids={sender_actor_id, *(tag["href"] for tag in tags if tag.get("href"))},
            already_tagged={tag["name"].lstrip("@").lower() for tag in tags if tag.get("name")},
        )
        tags += participant_tags

    mention_links = {tag["name"]: tag["href"] for tag in tags if tag.get("name") and tag.get("href")}
    return body, tags, mention_links
