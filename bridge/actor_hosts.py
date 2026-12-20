"""Local actors on an additional domain (``bridge.domains``), as the HTTP
side sees them.

``https://example.com/actor/alice`` is the actor stored as
``alice@example.com``: a request to an additional domain's address has the
name in its path rewritten to the stored one before any route sees it, so
every route keeps looking actors up by username as it always has. The
other way round, a stored ``alice@example.com`` is never reachable under
another address: a name with ``@`` in a path is refused everywhere.
"""

from __future__ import annotations

import re

from starlette.types import ASGIApp, Receive, Scope, Send

from bridge import domains

# Paths whose second segment is a local actor's name.
_NAMED = re.compile(r"^/(actor|outbox|followers|following|moderators|affiliations|participants|featured|playlists|inbox)/([^/]+)(/.*)?$")

# What an additional domain's address serves besides the widget.
_OPEN = re.compile(
    r"^/(widget(/.*)?|inbox|\.well-known/(webfinger|nodeinfo|host-meta)|nodeinfo/[^/]+|api/v1/instance(/peers)?|media/.+"
    r"|(actor|outbox|followers|following|moderators|affiliations|participants|featured|playlists|inbox)/.+)$"
)


def signed_path(scope: Scope) -> str:
    """The path as the sender sent it, before any rewrite here: what an
    HTTP signature's ``(request-target)`` covers."""
    return str(scope.get("signed_path") or scope.get("path", ""))


def additional_domain_paths(path: str) -> bool:
    """For ``app.state.additional_domain_paths``: what an additional
    domain's address answers."""
    return bool(_OPEN.match(path))


def _host(scope: Scope) -> str:
    for name, value in scope.get("headers") or ():
        if name == b"host":
            host = value.decode("latin-1").strip().lower()
            return host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    return ""


async def _not_found(send: Send) -> None:
    await send({"type": "http.response.start", "status": 404,
                "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
    await send({"type": "http.response.body", "body": b"Not found"})


class ActorHosts:
    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = str(scope.get("path", ""))
            match = _NAMED.match(path)
            if match is not None:
                name = match.group(2)
                if "@" in name or "%40" in str(scope.get("raw_path", b"")).lower():
                    await _not_found(send)
                    return
                domain = domains.for_host(_host(scope))
                if domain is not None:
                    # "alice.rss" is alice's feed: the domain goes on the name.
                    stem, ext = (name[:-4], ".rss") if name.endswith(".rss") else (name, "")
                    stored = f"{stem}@{domain}{ext}"
                    new_path = f"/{match.group(1)}/{stored}{match.group(3) or ''}"
                    # Signatures cover the path the sender asked for.
                    scope = dict(scope, path=new_path, raw_path=new_path.encode(), signed_path=path)
        await self._app(scope, receive, send)
