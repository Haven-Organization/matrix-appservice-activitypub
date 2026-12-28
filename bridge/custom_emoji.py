"""Resolves ActivityPub custom-emoji (Pleroma/Misskey/Akkoma image/gif)
shortcodes against their source ``tag: [{type: Emoji, name, icon: {url}}]``
metadata, wherever a shortcode can show up: a reaction's own key, a post's
``content``, or a remote actor's display ``name``.

Every distinct emoji image is uploaded to Synapse's own media repo at most
ONCE regardless of where/how many times it's referenced -- see
``ActorRepository.get_custom_emoji_mxc``/``record_custom_emoji_mxc``, a
dedup cache keyed by the emoji's remote image URL (not its shortcode: the
same shortcode text means different images on different source instances).

Matrix has no image-reaction support and no rich (HTML) displayname
support, so a resolved emoji is never a wholesale replacement -- it's
always inlined as an ``<img>`` right next to its own shortcode text, which
stays as the readable fallback wherever the image doesn't render (see
``bridge.inbox_dispatch._notify_post_owner``'s own reasoning, confirmed
live: Element X doesn't render inline ``<img>`` in a message body at all).

Every resolving function here takes ``http_client``/``synapse``/``repository``
unpacked, matching ``bridge.media.fetch_and_upload_media``'s own convention,
rather than a FastAPI ``Request`` -- ``bridge.ghosts`` (where a ghost's
display-name emoji gets resolved) has no ``Request`` in scope, only these
three pieces.
"""

from __future__ import annotations

import html
import logging
import re
from html.parser import HTMLParser

import httpx

from bridge.activitypub.sanitize import html_to_plain_text, strip_to_matrix_message
from bridge.activitypub.urls import media_url
from bridge.media import fetch_and_upload_media
from bridge.repository import ActorRepository
from bridge.synapse_client import SynapseClient, SynapseError

logger = logging.getLogger(__name__)

ROOM_TOPIC_FIELD = "m.topic"
_SHORTCODE_RE = re.compile(r":[\w+-]+:")
_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_HTML_ATTR_RE = re.compile(r'([a-zA-Z_:][-a-zA-Z0-9_:.]*)\s*=\s*"([^"]*)"')

# MSC4589 (Formatted Display Names, draft): the field name, and the
# limits its own text puts on a formatted_body value -- see
# build_formatted_displayname.
FORMATTED_DISPLAYNAME_FIELD = "org.matrix.msc4589.formatted_displayname"
# MSC4591 (Formatted Room Names, draft): the same formatted object inside
# m.room.name content. A profile room named after its owner carries the
# owner's formatted display name, under the same setting as MSC4589.
FORMATTED_ROOM_NAME_FIELD = "org.matrix.msc4591.formatted_name"
_MSC4589_MAX_BYTES = 1024
_MSC4589_MAX_IMAGES = 10


def room_name_content(name: str, formatted_body: str | None) -> dict:
    """``m.room.name`` content for a profile room named after its owner:
    the plain name, plus the owner's formatted display name (MSC4591) when
    there is one. Sending it without the field clears any earlier one."""
    content: dict = {"name": name}
    if formatted_body is not None:
        content[FORMATTED_ROOM_NAME_FIELD] = {"format": "org.matrix.custom.html", "formatted_body": formatted_body}
    return content


def room_topic_content(topic: str, html_topic: str | None) -> dict:
    """``m.room.topic`` content: the plain topic, plus its HTML version
    (``m.topic``, Matrix 1.15) when there is one. Clients without HTML
    topics show the plain one."""
    content: dict = {"topic": topic}
    if html_topic is not None:
        content[ROOM_TOPIC_FIELD] = {"m.text": [
            {"mimetype": "text/html", "body": html_topic},
            {"mimetype": "text/plain", "body": topic},
        ]}
    return content


async def resolve_custom_emoji_image(
    http_client: httpx.AsyncClient, synapse: SynapseClient, repository: ActorRepository, tag: list[dict], key: str
) -> str | None:
    """If ``key`` (e.g. ``":blobcat:"``) matches a custom-emoji ``tag``
    entry, resolves it to an ``mxc://`` on Synapse's own media repo (via
    the dedup cache on a hit, or a fresh ``fetch_and_upload_media`` on a
    miss). Returns None for a plain unicode reaction/shortcode-less text,
    or if the image couldn't be resolved/fetched at all.

    Matched with surrounding colons stripped from BOTH sides before
    comparing ``key`` against ``tag[].name`` -- confirmed live against a
    real Akkoma instance (kiwifarms.cc) sending ``content: ":ablobcheer:"``
    but ``tag[].name: "ablobcheer"`` (no colons at all), which an exact-match
    comparison silently failed to resolve. A different real instance's own
    reaction (kiwifarms.cc again, different post) sent ``tag[].name:
    ":verified:"`` WITH colons, so neither convention can be assumed."""
    normalized_key = key.strip(":")
    icon_url = None
    emoji_name = None
    for tag_entry in tag:
        if tag_entry.get("type") == "Emoji" and tag_entry.get("name", "").strip(":") == normalized_key:
            icon_url = (tag_entry.get("icon") or {}).get("url")
            emoji_name = tag_entry.get("name")
            break
    if not icon_url:
        return None

    cached = await repository.get_custom_emoji_mxc(icon_url)
    if cached:
        if emoji_name:
            # Backfills a name onto a row cached before this bridge started
            # tracking emoji names at all (or any other gap): a no-op once
            # it's already set, matching record_custom_emoji_mxc's own
            # idempotent contract for everything else about this row.
            await repository.record_custom_emoji_mxc(icon_url, cached, emoji_name)
        return cached

    mxc = await fetch_and_upload_media(http_client, synapse, icon_url)
    if mxc:
        await repository.record_custom_emoji_mxc(icon_url, mxc, emoji_name)
        await repository.mark_media_published(mxc)
    return mxc


async def inline_custom_emoji(
    http_client: httpx.AsyncClient,
    synapse: SynapseClient,
    repository: ActorRepository,
    html_text: str,
    tag: list[dict],
    *,
    subject_id: str | None = None,
) -> str:
    """Scans ``html_text`` (already-sanitized Matrix message HTML, e.g.
    ``bridge.activitypub.sanitize.strip_to_matrix_message``'s own
    ``safe_html`` output) for every ``:shortcode:``-shaped substring,
    resolves each against ``tag``, and replaces it with an inline ``<img>``
    (``alt``/``title`` still carry the shortcode text -- confirmed live that
    clients which don't render an inline ``<img>`` at all, e.g. Element X,
    already fall back to showing that ``alt`` text on their own, so there's
    no need to ALSO leave the literal shortcode next to it -- unlike
    ``bridge.inbox_dispatch._notify_post_owner``'s reaction notification,
    which keeps the adjacent shortcode since it isn't itself the image's
    ``alt`` text). A shortcode with no matching ``tag`` entry, or whose
    image couldn't be fetched, is left untouched.

    If ``subject_id`` is given (a post's ``ap_object_id``, or a remote
    actor's own ``actor_id`` for a display name), every resolved shortcode
    is also persisted via ``ActorRepository.record_resolved_emoji`` -- see
    that method's docstring for why a later re-render needs this."""
    if not tag:
        return html_text
    shortcodes = set(_SHORTCODE_RE.findall(html_text))
    if not shortcodes:
        return html_text

    result = html_text
    for shortcode in shortcodes:
        mxc = await resolve_custom_emoji_image(http_client, synapse, repository, tag, shortcode)
        if not mxc:
            continue
        result = result.replace(shortcode, emoji_img_html(shortcode, mxc, with_text=False))
        if subject_id:
            await repository.record_resolved_emoji(subject_id, shortcode, mxc)
    return result


async def resolve_and_persist_emoji(
    http_client: httpx.AsyncClient,
    synapse: SynapseClient,
    repository: ActorRepository,
    text: str,
    tag: list[dict],
    subject_id: str,
) -> None:
    """Like ``inline_custom_emoji``, but for a plain-text subject that has
    no HTML representation to inline an ``<img>`` into at all -- a ghost's
    Matrix displayname, which the Matrix protocol itself only ever supports
    as plain text (no rich/HTML displaynames, unlike a message body). Only
    resolves+persists (via ``ActorRepository.record_resolved_emoji``) so the
    public web page's byline can render the image later; never touches
    ``text`` itself, and the ghost's actual Matrix displayname stays exactly
    the raw ``:shortcode:`` text it always has."""
    if not tag:
        return
    for shortcode in set(_SHORTCODE_RE.findall(text)):
        mxc = await resolve_custom_emoji_image(http_client, synapse, repository, tag, shortcode)
        if mxc:
            await repository.record_resolved_emoji(subject_id, shortcode, mxc)


async def build_formatted_displayname(
    http_client: httpx.AsyncClient, synapse: SynapseClient, repository: ActorRepository,
    display_name: str, tag: list[dict],
) -> str | None:
    """The MSC4589 ``formatted_displayname`` HTML for ``display_name``, if
    it carries at least one ``:shortcode:`` with a matching image in
    ``tag`` -- None if there's nothing to add, or if building it would
    exceed the MSC's own 1024-byte/10-image limits. Sending an
    over-budget value is worse than not setting the field at all: a
    compliant client's own consistency check (reconstruct plain text by
    replacing each ``<img>`` with its ``alt``, MUST equal ``display_name``)
    would just make it ignore the field anyway, so there's nothing to gain
    by sending something invalid.

    No formatting markup at all here, unlike an ordinary message's
    ``formatted_body`` -- a display name is never itself bold/italic HTML,
    just emoji -- and each resolved emoji's own ``<img>`` carries ONLY
    ``data-mx-emoticon``/``src``/``alt``/``title``, no ``width``/``height``/
    ``style`` the way ``emoji_img_html``'s message-body ``<img>`` has:
    MSC4589's allow-list for this field is stricter than an ordinary
    message's. ``alt``/``title`` are the shortcode WITH its colons, same
    as everywhere else in this module, so the plain-text reconstruction a
    compliant client does exactly matches ``display_name`` back out."""
    matches = list(_SHORTCODE_RE.finditer(display_name))
    if not matches:
        return None
    pieces: list[str] = []
    last_end = 0
    images = 0
    for match in matches:
        shortcode = match.group(0)
        mxc = await resolve_custom_emoji_image(http_client, synapse, repository, tag, shortcode)
        if mxc is None:
            continue
        images += 1
        if images > _MSC4589_MAX_IMAGES:
            return None  # over budget -- bail rather than send a truncated/invalid name
        pieces.append(html.escape(display_name[last_end:match.start()]))
        escaped_code = html.escape(shortcode)
        pieces.append(
            f'<img data-mx-emoticon src="{html.escape(mxc, quote=True)}" '
            f'alt="{escaped_code}" title="{escaped_code}">'
        )
        last_end = match.end()
    if not pieces:
        return None  # no shortcode in display_name actually resolved to an image
    pieces.append(html.escape(display_name[last_end:]))
    formatted_body = "".join(pieces)
    if len(formatted_body.encode("utf-8")) > _MSC4589_MAX_BYTES:
        return None
    return formatted_body


_STABLE_FORMATTED_DISPLAYNAME_FIELD = "m.formatted_displayname"
_NAME_MAX_BYTES = 1024
_NAME_MAX_IMAGES = 10
_NAME_MAX_DEPTH = 10
_NAME_FORMAT_TAGS = frozenset({"b", "strong", "i", "em", "u", "s", "del"})
_MXC_URI_RE = re.compile(r"^mxc://[A-Za-z0-9.\-:\[\]]{1,255}/[A-Za-z0-9_-]{1,255}$")


def _escape_name_html(text: str) -> str:
    return (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        .replace('"', "&quot;").replace("'", "&#39;")
    )


class _NameNode:
    def __init__(self, tag: str | None, attrs: dict[str, str | None] | None = None) -> None:
        self.tag = tag
        self.attrs = attrs or {}
        self.children: list[_NameNode | str] = []


class _NameParser(HTMLParser):
    """Parses a formatted name into a small tree, the way a browser would
    for this inline subset: void ``img``, and a stray end tag closes the
    nearest open element of its name."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _NameNode(None)
        self._stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _NameNode(tag, dict(attrs))
        self._stack[-1].children.append(node)
        if tag not in ("img", "br", "hr", "wbr"):
            self._stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self._stack[-1].children.append(_NameNode(tag, dict(attrs)))

    def handle_endtag(self, tag):
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == tag:
                del self._stack[i:]
                return

    def handle_data(self, data):
        self._stack[-1].children.append(data)


def formatted_name_message_html(raw: object, plain: str | None) -> str | None:
    """MSC4589 formatted name ``raw`` (``{format, formatted_body}``) as
    message HTML for a header line in place of the plain name ``plain``,
    or None when it isn't valid or doesn't read as ``plain``. Rebuilt from
    scratch: only b/strong/i/em/u/s/del (bare) and custom emoji images
    survive, any other image becomes its alt text, any other tag only its
    contents. Matches Haven's own formattedNameMessageHtml, so a client
    reading the author's profile and the header line sees the same name."""
    if not plain or not isinstance(raw, dict):
        return None
    body = raw.get("formatted_body")
    if raw.get("format") != "org.matrix.custom.html" or not isinstance(body, str) or not body:
        return None
    if len(body.encode("utf-8")) > _NAME_MAX_BYTES:
        return None
    parser = _NameParser()
    try:
        parser.feed(body)
        parser.close()
    except Exception:
        return None
    text: list[str] = []
    images = 0
    too_deep = False

    def write(node: _NameNode, depth: int) -> str:
        nonlocal images, too_deep
        if depth > _NAME_MAX_DEPTH:
            too_deep = True
            return ""
        out = ""
        for child in node.children:
            if isinstance(child, str):
                text.append(child)
                out += _escape_name_html(child)
            elif child.tag == "img":
                images += 1
                alt = child.attrs.get("alt") or ""
                text.append(alt)
                src = child.attrs.get("src") or ""
                if "data-mx-emoticon" in child.attrs and _MXC_URI_RE.match(src):
                    title = child.attrs.get("title") or alt
                    out += (
                        f'<img data-mx-emoticon height="32" src="{_escape_name_html(src)}" '
                        f'alt="{_escape_name_html(alt)}" title="{_escape_name_html(title)}" />'
                    )
                else:
                    out += _escape_name_html(alt)
            elif child.tag in _NAME_FORMAT_TAGS:
                out += f"<{child.tag}>{write(child, depth + 1)}</{child.tag}>"
            else:
                out += write(child, depth + 1)
        return out

    result = write(parser.root, 0)
    if too_deep or images > _NAME_MAX_IMAGES:
        return None
    if " ".join("".join(text).split()) != " ".join(plain.split()):
        return None
    return result


async def formatted_name_html(
    synapse: SynapseClient, mxid: str, display_name: str, *, enabled: bool = True,
) -> str:
    """A pill's text: ``mxid``'s MSC4589 formatted displayname (custom
    emoji as images, see ``formatted_name_message_html``) when its profile
    has one that reads as this same plain name and ``enabled``
    (``bridge.use_msc4589_formatted_displayname``), since clients don't
    draw emoji from a plain name; else the escaped name."""
    if not enabled:
        return html.escape(display_name)
    try:
        profile = await synapse.get_profile(mxid)
    except SynapseError:
        return html.escape(display_name)
    raw = profile.get(FORMATTED_DISPLAYNAME_FIELD) or profile.get(_STABLE_FORMATTED_DISPLAYNAME_FIELD)
    return formatted_name_message_html(raw, display_name) or html.escape(display_name)


def apply_resolved_emoji(html_text: str, resolved: dict[str, str]) -> str:
    """Like ``inline_custom_emoji``, but for a re-render that already has
    the shortcode -> ``mxc_url`` mapping in hand (via
    ``ActorRepository.get_resolved_emoji``) instead of the original AP
    ``tag`` data -- so this is a pure, synchronous substitution, no
    fetching/resolving/persisting. Used by the public web page rebuilding a
    post's content or a ghost's byline from stored data alone -- always
    WITHOUT the adjacent shortcode text ``inline_custom_emoji`` keeps, since
    that's only there as a fallback for Matrix clients that don't render
    inline ``<img>`` (Element X, confirmed live); a web page is our own
    controlled HTML with no such rendering risk, so the image alone is enough
    (the shortcode's still in the ``alt``/``title`` attributes)."""
    result = html_text
    for shortcode, mxc in resolved.items():
        if shortcode in result:
            result = result.replace(shortcode, emoji_img_html(shortcode, mxc, with_text=False))
    return result


def emoji_img_html(shortcode: str, mxc_or_url: str, *, with_text: bool = True) -> str:
    """A custom emoji as an inline ``<img>``. ``data-mx-emoticon`` marks it
    as an emoticon (MSC2545), which clients load from the full file rather
    than a thumbnail, so an animated one animates."""
    escaped = html.escape(shortcode)
    img = (
        f'<img data-mx-emoticon src="{html.escape(mxc_or_url, quote=True)}" alt="{escaped}" title="{escaped}" '
        f'width="20" height="20" style="vertical-align:middle">'
    )
    return f"{img} {escaped}" if with_text else img


async def extract_outbound_emoji_tags(
    repository: ActorRepository, base: str, formatted_body: str | None,
) -> list[dict]:
    """Scans a Matrix message's own ``formatted_body`` for MSC2545 image-pack
    emoticons (``<img data-mx-emoticon ... src="mxc://..." alt=":name:">``,
    what a Matrix client auto-inserts when someone types a custom emoji
    shortcode with an image pack enabled) and builds the matching outbound
    AS2 ``Emoji`` tag entries -- the same ``{type: Emoji, name, icon: {type:
    Image, url}}`` shape a remote Pleroma/Misskey/Akkoma server needs to
    actually render the image instead of the literal ``:shortcode:``
    fallback text that's already in the post's plain-text ``body`` either
    way. Without this, a post/reply/edit written with a local image pack
    federated with no tag describing what the shortcode even meant --
    confirmed live 2026-10-22, reported from the REMOTE side (a Pleroma
    user asking whether the bare ``:shortcode:`` text they saw was "some
    ActivityPub thing" this bridge hadn't implemented, when actually this
    bridge had simply never sent the tag describing it at all).

    This is the OUTBOUND mirror of this module's other functions, which all
    resolve the inbound direction (an incoming Note's own ``tag`` data).
    Each distinct mxc is published through the bridge's own public media
    proxy (``mark_media_published``) and recorded via ``record_custom_emoji_mxc``
    UNLESS it's already a known local copy of some REMOTE emoji
    (``get_custom_emoji_source`` finds a row -- e.g. replying using the very
    custom emoji just seen in an incoming post), in which case the
    ORIGINAL remote icon URL and name are reused instead of minting a
    second, differently-hosted identity for the same image under this
    bridge's own domain -- same reasoning, and the same real Pleroma/Akkoma
    "treated as an entirely separate emoji" bug (2026-10-12), that
    ``bridge.reaction_bridge``'s own outbound custom-image-reaction
    handling already works around."""
    if not formatted_body:
        return []
    tags: list[dict] = []
    seen: set[str] = set()
    for img_tag in _IMG_TAG_RE.findall(formatted_body):
        if "data-mx-emoticon" not in img_tag:
            continue
        attrs = dict(_HTML_ATTR_RE.findall(img_tag))
        src = attrs.get("src")
        if not src or not src.startswith("mxc://"):
            continue
        raw_name = attrs.get("alt") or attrs.get("title")
        if not raw_name:
            continue
        name = html.unescape(raw_name).strip()
        if not name:
            continue
        name = name if name.startswith(":") and name.endswith(":") else f":{name.strip(':')}:"
        if name in seen:
            continue
        seen.add(name)

        remembered = await repository.get_custom_emoji_source(src)
        if remembered:
            remembered_icon_url, remembered_name = remembered
            tags.append({
                "type": "Emoji", "name": remembered_name or name,
                "icon": {"type": "Image", "url": remembered_icon_url},
            })
            continue

        await repository.mark_media_published(src)
        icon_url = media_url(base, src)
        await repository.record_custom_emoji_mxc(icon_url, src, name)
        tags.append({"type": "Emoji", "name": name, "icon": {"type": "Image", "url": icon_url}})
    return tags


async def build_formatted_bio(
    http_client: httpx.AsyncClient, synapse: SynapseClient, repository: ActorRepository,
    summary_html: str | None, tag: list[dict], actor_id: str | None,
) -> str | None:
    """A remote actor's bio (its ``summary``) as Matrix HTML with its custom
    emoji as images. None when it has no emoji that resolve, so a bio
    without any keeps a plain topic."""
    if not summary_html or not tag:
        return None
    safe_html = strip_to_matrix_message(summary_html)[1]
    inlined = await inline_custom_emoji(http_client, synapse, repository, safe_html, tag, subject_id=actor_id)
    if inlined == safe_html:
        return None
    # Paragraphs as line breaks: topic renderers often drop <p>.
    inlined = re.sub(r"</p>\s*<p>", "<br><br>", inlined.strip())
    return re.sub(r"^<p>|</p>$", "", inlined)


async def bio_topic_content(
    http_client: httpx.AsyncClient, synapse: SynapseClient, repository: ActorRepository, config,
    actor_doc: dict, fallback: str,
) -> dict:
    """``m.room.topic`` content for a remote actor's room: its bio, or
    ``fallback`` when it has none. With
    ``bridge.use_msc4589_formatted_displayname`` on, a bio with custom
    emoji also gets an HTML version showing them."""
    topic = html_to_plain_text(actor_doc.get("summary")) or fallback
    html_topic = None
    if config.bridge.use_msc4589_formatted_displayname and topic != fallback:
        html_topic = await build_formatted_bio(
            http_client, synapse, repository, actor_doc.get("summary"), actor_doc.get("tag") or [], actor_doc.get("id"),
        )
    return room_topic_content(topic, html_topic)


async def sync_bio_topic(
    http_client: httpx.AsyncClient, synapse: SynapseClient, repository: ActorRepository, config,
    *, room_id: str, mxid: str, actor_doc: dict,
) -> None:
    """Bring a Remote User Room's topic in line with its actor's current
    bio, with emoji. Only with ``bridge.use_msc4589_formatted_displayname``
    on, and only when the bio isn't empty and the topic differs, so a
    repeat sends nothing."""
    if not config.bridge.use_msc4589_formatted_displayname or not html_to_plain_text(actor_doc.get("summary")):
        return
    wanted = await bio_topic_content(http_client, synapse, repository, config, actor_doc, "")
    try:
        current = await synapse.get_room_state(room_id, "m.room.topic", as_user_id=mxid)
    except SynapseError:
        current = None
    if current is not None and {k: current.get(k) for k in ("topic", ROOM_TOPIC_FIELD)} == {
        "topic": wanted["topic"], ROOM_TOPIC_FIELD: wanted.get(ROOM_TOPIC_FIELD),
    }:
        return
    try:
        await synapse.send_state_event(room_id, "m.room.topic", "", wanted, as_user_id=mxid)
    except SynapseError:
        logger.info("Could not update the topic of %s", room_id, exc_info=True)
