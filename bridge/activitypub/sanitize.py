"""HTML sanitization between ActivityPub Note ``content`` and Matrix message bodies.

Both directions need to defend against malicious markup: inbound Note HTML
comes from arbitrary, untrusted fediverse instances and is relayed into
Matrix rooms (a stored-XSS vector if forwarded unsanitized to a vulnerable
client); outbound Matrix message bodies are plain text that must be escaped
before being embedded as AP Note HTML.

Inbound content also routinely contains @mention and #hashtag references,
which Mastodon/Pleroma/etc. render as ordinary ``<a href="...">`` links to
the mentioned account's or tag's page. Left as real hyperlinks, most Matrix
clients (Element included) generate a URL preview card for every single one
-- noisy, and it makes an otherwise-short post take up a lot of timeline
space for something that's really just an @-reference, not a link the
poster actually chose to share. There's no universal per-link "don't
preview this" signal in Matrix, so instead: any ``<a>`` whose visible text
starts with ``@`` or ``#`` is treated as a mention/hashtag and rendered as
plain (non-linked) text here, keeping only the visible reference. This is a
text heuristic rather than keying off Mastodon's `class="mention"`
convention because not every implementation includes it (Pleroma, observed
live, often doesn't) -- but every implementation's mention/hashtag text
itself starts with the `@`/`#` sigil, since that's the whole point of it
being readable as a mention at all.

A @mention specifically (never a #hashtag, which has no Matrix equivalent
to become) gets upgraded one step further, from this plain text into a
real Matrix user pill for the mentioned account, using the Note's own
``tag`` array (a structured, reliable list of exactly who's mentioned) via
``bridge.note_mirroring.resolve_mention_pills`` -- so it still avoids the
link-preview problem this module exists to solve, while being an actual,
clickable reference to the right ghost instead of inert text.

Matching a ``tag`` entry to its anchor in ``content`` is its own small
problem: it can't be done by comparing the anchor's ``href`` to the tag's
``href`` (see ``_mention_pill_key``'s docstring for why, observed live on
real posts -- they're routinely two different, both individually valid
URLs for the very same account, and neither reliably resolves to the
other, e.g. if the instance is down). Instead both sides are reduced to a
``username@hostname`` key: the tag's own ``name`` for one side, and the
anchor's own ``href`` hostname plus its visible ``@username`` text for the
other -- two different pieces of information that are nonetheless
guaranteed to describe the same account consistently, which is what
actually makes the match reliable.
"""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

import markdown

_ALLOWED_TAGS = {
    "p", "br", "a", "strong", "b", "em", "i", "ul", "ol", "li", "blockquote", "span", "del", "code", "pre",
}
_ALLOWED_ATTRS = {"a": {"href"}}
_ALLOWED_URL_SCHEMES = ("http://", "https://", "mailto:")


def mention_pill_key(*, hostname: str | None, username: str | None) -> str | None:
    """The lookup key both sides of a mention match are reduced to:
    ``"username@hostname"``, lowercased. None if either half is missing/blank.

    Deliberately not the anchor's ``href`` compared to the tag's ``href``:
    on real posts (observed live) they're routinely two different, both
    individually valid URLs for the very same account -- e.g. Mastodon's
    human-facing ``https://instance/@user`` permalink (used in the mention
    anchor's ``href``) versus its actual actor id ``https://instance/users/user``
    (used in the Note's own ``tag`` array) -- and neither reliably resolves
    to the other (a redirect isn't guaranteed, and the instance might just
    be down when we'd need to check). The hostname plus the visible
    username, however, has to agree between the two on any real, honest
    mention -- nothing about which URL FORM an implementation chooses to
    use in either place changes either of those.
    """
    if not hostname or not username:
        return None
    return f"{username.strip().lower()}@{hostname.strip().lower()}"


class _SanitizingParser(HTMLParser):
    """Parses untrusted HTML, emitting only allow-listed tags/attributes plus plain text.

    ``<a>`` tags are buffered until their matching ``</a>`` (HTML5 doesn't
    allow nested anchors, so a single-level buffer is enough) so the
    decision to keep or drop the link can look at the anchor's own fully
    rendered text -- see the module docstring for why.

    ``mention_pills`` maps a ``mention_pill_key(...)`` result to a Matrix
    mxid -- when a mention anchor's own hostname+username reduce to a key
    in it, the link is kept (rewritten to a matrix.to pill for that mxid)
    instead of being dropped to plain text.
    """

    def __init__(self, mention_pills: dict[str, str] | None = None) -> None:
        super().__init__(convert_charrefs=True)
        self.html_parts: list[str] = []
        self.text_parts: list[str] = []
        self._mention_pills = mention_pills or {}
        self._anchor_href: str | None = None
        self._anchor_html_buffer: list[str] = []
        self._anchor_text_buffer: list[str] = []

    def _emit_html(self, s: str) -> None:
        (self._anchor_html_buffer if self._anchor_href is not None else self.html_parts).append(s)

    def _emit_text(self, s: str) -> None:
        (self._anchor_text_buffer if self._anchor_href is not None else self.text_parts).append(s)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _ALLOWED_TAGS:
            return
        if tag == "br":
            # A void element -- HTMLParser only routes it to
            # handle_startendtag() for the XHTML-style self-closed spelling
            # (``<br/>``); a bare ``<br>`` (just as common, and the only
            # spelling some real senders ever use) comes through here
            # instead with no synthesized end tag. Both spellings must
            # still emit the SAME text-side newline -- confirmed live
            # (2026-10-17): a bare ``<br><br>`` between a quote-post's own
            # caption and its appended "RT: <link>" fallback left them
            # jammed onto one line in ``plain`` (though ``safe_html`` was
            # fine, since the html side only ever lost the ``<br>`` tag
            # itself, not neighboring text), which then made
            # ``strip_quote_tail`` in bridge.note_mirroring delete the
            # WHOLE merged line -- caption included -- instead of just the
            # fallback's own line.
            self._emit_html("<br>")
            self._emit_text("\n")
            return
        if tag == "a":
            if self._anchor_href is not None:
                return  # a nested <a> isn't valid HTML; ignore rather than corrupt the buffer
            allowed_attrs = _ALLOWED_ATTRS.get(tag, set())
            kept = {
                name: value
                for name, value in attrs
                if name in allowed_attrs and value and value.startswith(_ALLOWED_URL_SCHEMES)
            }
            self._anchor_href = kept.get("href") or ""
            self._anchor_html_buffer = []
            self._anchor_text_buffer = []
            return
        allowed_attrs = _ALLOWED_ATTRS.get(tag, set())
        kept = [
            (name, value)
            for name, value in attrs
            if name in allowed_attrs and value and value.startswith(_ALLOWED_URL_SCHEMES)
        ]
        attr_str = "".join(f' {name}="{html.escape(value or "", quote=True)}"' for name, value in kept)
        self._emit_html(f"<{tag}{attr_str}>")

    def handle_endtag(self, tag: str) -> None:
        if tag not in _ALLOWED_TAGS:
            return
        if tag == "a":
            if self._anchor_href is None:
                return  # a stray </a> with no matching open
            inner_html = "".join(self._anchor_html_buffer)
            inner_text = "".join(self._anchor_text_buffer)
            href = self._anchor_href
            self._anchor_href = None
            stripped_text = inner_text.strip()

            pill_mxid = None
            if href and stripped_text.startswith("@"):
                # The visible text is routinely just "@user" (no "@domain"),
                # so only the part up to any second "@" is the username --
                # see mention_pill_key for why hostname comes from href instead.
                username = stripped_text[1:].split("@", 1)[0]
                key = mention_pill_key(hostname=urlsplit(href).hostname, username=username)
                if key:
                    pill_mxid = self._mention_pills.get(key)

            if pill_mxid:
                pill_href = html.escape(f"https://matrix.to/#/{pill_mxid}", quote=True)
                self.html_parts.append(f'<a href="{pill_href}">{inner_html}</a>')
            elif href and not stripped_text.startswith(("@", "#")):
                self.html_parts.append(f'<a href="{html.escape(href, quote=True)}">{inner_html}</a>')
            else:
                self.html_parts.append(inner_html)
            self.text_parts.append(inner_text)
            return
        self._emit_html(f"</{tag}>")
        if tag in ("p", "li", "blockquote"):
            self._emit_text("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # The self-closed (``<br/>``) spelling -- see handle_starttag's own
        # "br" branch, which this delegates to so both spellings behave
        # identically.
        self.handle_starttag(tag, attrs)

    def handle_data(self, data: str) -> None:
        self._emit_html(html.escape(data))
        self._emit_text(data)

    def flush_unclosed_anchor(self) -> None:
        """If the input ended with an ``<a>`` never actually closed
        (malformed HTML), its buffered content would otherwise just be
        silently dropped -- HTMLParser doesn't synthesize a matching
        ``handle_endtag`` for unclosed elements at EOF the way a lenient
        browser parser would. Call after ``.close()`` to recover it."""
        if self._anchor_href is None:
            return
        self.html_parts.append("".join(self._anchor_html_buffer))
        self.text_parts.append("".join(self._anchor_text_buffer))
        self._anchor_href = None


def strip_to_matrix_message(
    content_html: str, *, mention_pills: dict[str, str] | None = None, media_type: str | None = None,
) -> tuple[str, str]:
    """Sanitize an incoming AP Note's ``content`` for use as a Matrix message.

    Returns ``(plain_text, safe_html)``. ``safe_html`` only ever contains tags
    from a small allow-list with ``href`` restricted to http(s)/mailto schemes --
    no scripts, styles, event handlers, or ``javascript:`` links survive.

    ``mention_pills``, if given, maps an actor IRI to a Matrix mxid -- see
    ``_SanitizingParser`` for why matching happens on ``href`` rather than
    the mention's own visible text.

    ``media_type``, if given as ``"text/markdown"``, treats ``content_html``
    as raw markdown SOURCE rather than HTML, converting it to HTML first
    (via the ``markdown`` library) before running it through the exact same
    allow-list sanitizer below. This is PeerTube's own convention for a
    video comment's ``content`` (see ``bridge.peertube``'s module docstring
    and the agreed design in ``project_peertube_channels_scoping``) --
    every other sender in this bridge's experience sends HTML directly, so
    this only ever actually triggers for that case, but the check is
    generic (any ``mediaType: text/markdown`` Note), not PeerTube-specific
    itself. The markdown library's own HTML output isn't separately
    trusted or escaped here; whatever raw HTML it produces (including any
    it passes through unescaped from the source) hits the SAME sanitizer
    every other inbound Note's HTML already goes through below, so this
    adds no new attack surface.
    """
    if media_type == "text/markdown":
        content_html = markdown.markdown(content_html)
    parser = _SanitizingParser(mention_pills)
    parser.feed(content_html)
    parser.close()
    parser.flush_unclosed_anchor()
    plain = "".join(parser.text_parts).strip()
    safe_html = "".join(parser.html_parts).strip()
    return plain, safe_html


def html_to_plain_text(content_html: str | None) -> str:
    """The plain text of an HTML fragment such as an actor's ``summary``:
    tags dropped and entities decoded (``&#39;`` becomes ``'``), for
    plain-text Matrix fields like ``m.room.topic``."""
    if not content_html:
        return ""
    return strip_to_matrix_message(content_html)[0]


_BARE_URL_RE = re.compile(r'https?://[^\s<>"]+')
# Trimmed off the end of a matched URL if there's no earlier, unmatched
# opening character to justify it -- otherwise a URL immediately followed by
# ordinary prose punctuation (a period ending the sentence, a comma, a
# closing quote someone typed around it, ...) would swallow that
# punctuation into the link itself.
_URL_TRAILING_PUNCTUATION = ".,;:!?\"'"


def _linkify_bare_urls(escaped: str) -> str:
    """Wraps every bare ``http(s)://`` URL in ``escaped`` (already
    ``html.escape``d plain text -- see ``plain_text_to_note_html``) in a real
    ``<a href>``.

    Real fediverse clients write this anchor into a post's HTML themselves
    at compose time; a plain Matrix message body has no such markup at all
    (Matrix's own auto-linkification, when a client applies it, only ever
    shows up client-side and isn't part of ``body``), so without this a
    shared link posted from Matrix federates as inert text -- confirmed live
    (2026-07-03): the exact same URL posted natively from poa.st rendered as
    a clickable link there, but arrived unclickable when posted through this
    bridge instead.

    Matched against the ALREADY-escaped text rather than the raw body -- a
    URL's own syntax never includes literal ``<``/``>``/``"``/whitespace (a
    real one already has those percent-encoded), so this is unambiguous even
    though e.g. a literal ``&`` in a query string has by this point become
    ``&amp;``; that's the correct, HTML-safe spelling to put inside the
    ``href`` attribute too, not something that needs undoing here.
    """

    def _replace(match: re.Match[str]) -> str:
        url = match.group(0)
        trailing = ""
        while url and url[-1] in _URL_TRAILING_PUNCTUATION:
            trailing = url[-1] + trailing
            url = url[:-1]
        # A trailing ")" is different -- kept as part of the URL if it
        # balances an earlier "(" (e.g. a Wikipedia article URL), otherwise
        # treated the same as ordinary trailing punctuation and stripped.
        while url.endswith(")") and url.count("(") < url.count(")"):
            trailing = ")" + trailing
            url = url[:-1]
        if not url:
            return match.group(0)
        return f'<a href="{url}" rel="nofollow noopener noreferrer" target="_blank">{url}</a>{trailing}'

    return _BARE_URL_RE.sub(_replace, escaped)


_TAG_RE = re.compile(r"(<[^>]*>)")
_TAG_NAME_RE = re.compile(r"<\s*(/?)\s*([A-Za-z0-9]+)")


def _link_mentions(html_text: str, mention_links: dict[str, str] | None) -> str:
    """Each resolved handle in ``html_text`` made a link to its actor, only
    in text that isn't already inside a link (a URL that contains a
    handle, such as a profile link) and never inside a tag, and only where
    the handle stands on its own (not part of a longer handle or path)."""
    if not mention_links:
        return html_text
    patterns = []
    for handle, href in mention_links.items():
        escaped_handle = html.escape(handle)
        anchor = (
            f'<a href="{html.escape(href, quote=True)}" class="mention" '
            f'rel="nofollow noopener noreferrer" target="_blank">{escaped_handle}</a>'
        )
        patterns.append((re.compile(r"(?<![\w@/.])" + re.escape(escaped_handle) + r"(?![\w@/-]|\.\w)"), anchor))
    parts = _TAG_RE.split(html_text)
    in_link = 0
    for index, part in enumerate(parts):
        if index % 2:  # a tag
            tag = _TAG_NAME_RE.match(part)
            if tag and tag.group(2).lower() == "a":
                in_link = max(0, in_link + (-1 if tag.group(1) else 1))
            continue
        if in_link:
            continue
        for pattern, anchor in patterns:
            part = pattern.sub(lambda _m, a=anchor: a, part)
        parts[index] = part
    return "".join(parts)


def plain_text_to_note_html(body: str, mention_links: dict[str, str] | None = None) -> str:
    """Escape a plaintext Matrix message body for use as an AP Note's ``content``.

    ``mention_links``, if given, maps a mention's own visible handle (e.g.
    ``"@user@instance.org"``, matching a resolved Mention tag's ``name`` --
    see ``bridge.mentions``) to the actor IRI it should link to. Without
    this, a mention still resolves correctly server-side (the Note's own
    ``tag`` array names/notifies the right account regardless), but reads as
    inert text everywhere a mainstream fediverse client (Mastodon included)
    actually renders a post -- from its ``content`` HTML as-is, not by
    cross-referencing ``tag`` after the fact. Real fediverse clients write
    the anchor into ``content`` themselves at compose time; since ours
    builds it from a plain Matrix message body instead, it has to add that
    anchor itself, here, or the mention never becomes a visible link on the
    other end even though it did register as one.
    """
    escaped = html.escape(body)
    escaped = _linkify_bare_urls(escaped)
    escaped = _link_mentions(escaped, mention_links)
    paragraphs = [f"<p>{line}</p>" for line in escaped.splitlines() if line.strip()]
    return "".join(paragraphs) or f"<p>{escaped}</p>"


_REPLY_FALLBACK_RE = re.compile(r"^(?:>.*\n)+\n?")


def strip_reply_fallback(body: str) -> str:
    """Remove the leading rich-reply quote block Matrix clients prepend to reply bodies."""
    return _REPLY_FALLBACK_RE.sub("", body, count=1).strip()


_REPLY_FALLBACK_HTML_RE = re.compile(r"^\s*<mx-reply>.*?</mx-reply>", re.IGNORECASE | re.DOTALL)


def strip_reply_fallback_html(formatted_body: str) -> str:
    """The ``formatted_body`` counterpart of ``strip_reply_fallback`` --
    Matrix clients wrap the same leading rich-reply quote block in a
    ``<mx-reply>...</mx-reply>`` element on the HTML side instead of the
    plain side's ``>``-quoted lines. Must run before
    ``matrix_formatted_body_to_note_html``/``matrix_body_to_note_html`` on
    any reply's ``formatted_body``, or the quoted parent gets rendered a
    second time (once by this bridge's own real ``inReplyTo``/thread
    handling, once more baked into the reply's own content)."""
    return _REPLY_FALLBACK_HTML_RE.sub("", formatted_body, count=1).strip()


_MATRIX_TO_PREFIXES = ("https://matrix.to/", "http://matrix.to/")
_OUTBOUND_BLOCK_START_RE = re.compile(r"^\s*<(p|ul|ol|blockquote|pre)\b", re.IGNORECASE)


class _OutboundHtmlParser(HTMLParser):
    """Parses a Matrix event's ``formatted_body`` for use as an outbound AP
    Note's ``content`` -- the inverse direction of ``_SanitizingParser``
    (which sanitizes an INBOUND Note's content for Matrix). Reuses the
    exact same tag/attribute allow-list (``ul``/``ol``/``li`` included --
    see ``_ALLOWED_TAGS`` above), so a Matrix-side bulleted/numbered list,
    bold, link, etc. survives onto the AP side as real markup instead of
    being flattened to plain escaped text one line at a time the way
    ``plain_text_to_note_html`` (the fallback for a message with no
    ``formatted_body`` at all, or whose HTML sanitizes down to nothing)
    always has.

    A ``matrix.to`` pill anchor (Matrix's own internal link scheme for a
    user/room mention) is unwrapped to its plain inner text rather than
    kept as a link -- a ``matrix.to`` URL is meaningless to anyone outside
    Matrix. This means a real pill mention loses its clickable link
    styling specifically when the SAME message also has other HTML
    formatting worth preserving (a list, bold, ...): it still renders as
    plain visible text, and the ``Mention`` tag/``cc`` that actually
    notifies the account is computed independently of this content HTML
    and is completely unaffected -- only the inline clickable-link styling
    is lost here, a deliberate, narrow, purely cosmetic gap, rather than
    threading mxid-aware pill resolution through every
    ``bridge.mentions.resolve_pill_mentions`` call site for it."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.html_parts: list[str] = []
        self._anchor_href: str | None = None
        self._anchor_buffer: list[str] = []

    def _emit(self, s: str) -> None:
        (self._anchor_buffer if self._anchor_href is not None else self.html_parts).append(s)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "img":
            # A custom emoji (MSC2545) becomes its ":name:", which the
            # Note's Emoji tag (bridge.custom_emoji.extract_outbound_emoji_tags)
            # then shows as the image.
            found = dict(attrs)
            if "data-mx-emoticon" in found:
                name = (found.get("alt") or found.get("title") or "").strip()
                if name.strip(":"):
                    self._emit(html.escape(f":{name.strip(':')}:"))
            return
        if tag not in _ALLOWED_TAGS:
            return
        if tag == "br":
            self._emit("<br>")
            return
        if tag == "a":
            if self._anchor_href is not None:
                return  # a nested <a> isn't valid HTML; ignore rather than corrupt the buffer
            allowed_attrs = _ALLOWED_ATTRS.get(tag, set())
            kept = {
                name: value
                for name, value in attrs
                if name in allowed_attrs and value and value.startswith(_ALLOWED_URL_SCHEMES)
            }
            self._anchor_href = kept.get("href") or ""
            self._anchor_buffer = []
            return
        self._emit(f"<{tag}>")

    def handle_endtag(self, tag: str) -> None:
        if tag not in _ALLOWED_TAGS:
            return
        if tag == "a":
            if self._anchor_href is None:
                return  # a stray </a> with no matching open
            inner_html = "".join(self._anchor_buffer)
            href = self._anchor_href
            self._anchor_href = None
            if href and not href.startswith(_MATRIX_TO_PREFIXES):
                self.html_parts.append(f'<a href="{html.escape(href, quote=True)}">{inner_html}</a>')
            else:
                self.html_parts.append(inner_html)
            return
        self._emit(f"</{tag}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)

    def handle_data(self, data: str) -> None:
        self._emit(html.escape(data))

    def flush_unclosed_anchor(self) -> None:
        """See ``_SanitizingParser``'s identical method -- same reasoning."""
        if self._anchor_href is None:
            return
        self.html_parts.append("".join(self._anchor_buffer))
        self._anchor_href = None


def matrix_formatted_body_to_note_html(formatted_body: str, mention_links: dict[str, str] | None = None) -> str:
    """Sanitize a Matrix event's ``formatted_body`` for use as an outbound
    AP Note's ``content``, preserving real markup (lists, bold, links...)
    -- see ``_OutboundHtmlParser``. Returns ``""`` if it sanitizes down to
    nothing, so the caller (``matrix_body_to_note_html``) knows to fall
    back to the plain-``body``-only path instead.

    ``mention_links`` is applied exactly like ``plain_text_to_note_html``'s
    own (a literal substring replace of each resolved handle's text with a
    real anchor) -- it still finds and links a hand-typed ``@user@host``
    mention, which reads identically in both ``body`` and
    ``formatted_body``; it does NOT relink a real pill mention (see the
    class docstring above for why that's an accepted, cosmetic-only gap).
    """
    parser = _OutboundHtmlParser()
    parser.feed(formatted_body)
    parser.close()
    parser.flush_unclosed_anchor()
    html_out = "".join(parser.html_parts).strip()
    if not html_out:
        return ""
    html_out = _link_mentions(html_out, mention_links)
    if not _OUTBOUND_BLOCK_START_RE.match(html_out):
        html_out = f"<p>{html_out}</p>"
    return html_out


def matrix_body_to_note_html(
    body: str, formatted_body: str | None = None, mention_links: dict[str, str] | None = None,
) -> str:
    """Build an outbound AP Note's ``content`` from a Matrix message: uses
    ``formatted_body``'s real HTML (preserving a bulleted/numbered list,
    bold, a link, ...) when there is one and it actually sanitizes down to
    something, else falls back to ``plain_text_to_note_html`` -- the
    plain-``body``-only path every outbound Note built before this one
    used exclusively, which flattens a list to unindented ``"- item"``
    lines with no list markup at all (the reported gap this fixes).

    Callers whose ``body`` is a REPLY's text must pass a ``formatted_body``
    already run through ``strip_reply_fallback_html`` first, same as
    ``body`` itself is expected to already be ``strip_reply_fallback``ed --
    otherwise the quoted parent renders a second time, baked into the
    reply's own content. Callers that further transform ``body`` in a way
    with no HTML equivalent (e.g. ``bridge.lemmy_bridge._title_and_body_
    from_message``'s plain-text title/body split) must NOT pass
    ``formatted_body`` through here at all -- it still contains the title
    text too, which would then show up duplicated inside the content."""
    if isinstance(formatted_body, str) and formatted_body.strip():
        html_out = matrix_formatted_body_to_note_html(formatted_body, mention_links)
        if html_out:
            return html_out
    return plain_text_to_note_html(body, mention_links)
