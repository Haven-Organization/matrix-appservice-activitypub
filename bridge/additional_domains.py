"""More than one domain for one bridge: ``bridge.additional_domains``.

Each entry is a domain of its own, served by this same bridge process at
its own public address, for the users of one Matrix homeserver (often a
second server name of the same homeserver). The bridge's own Matrix side
(bot, ghosts, rooms) stays on the homeserver it is registered with.

An additional domain's address serves only the widget unless the bridge
says otherwise (``app.state.additional_domain_paths``, a function of the
path): every other route answers 404 there, so nothing of the primary
domain can be reached under a second name by accident.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from starlette.types import ASGIApp, Receive, Scope, Send

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN = re.compile(rf"(?:{_LABEL}\.)+{_LABEL}")


@dataclass(frozen=True)
class AdditionalDomain:
    # The domain identities on it are named under.
    domain: str
    # Where the bridge is reached for it, e.g. https://bridge.example.com.
    public_base_url: str
    # Whose users it is for: users of this Matrix server name.
    matrix_server_name: str
    # The tokens of a second appservice registration for this domain's own
    # bot (its sender is the bridge's bot localpart on matrix_server_name).
    # Both or neither; never shown anywhere.
    as_token: str = field(default="", repr=False)
    hs_token: str = field(default="", repr=False)
    # Whether matrix_server_name is another name of the bridge's own
    # homeserver (as with Synaxis), so its users are local users of the
    # bridge like the primary server's. Defaults to having a bot.
    same_homeserver: bool = False

    @property
    def has_bot(self) -> bool:
        return bool(self.as_token and self.hs_token)

    def __str__(self) -> str:
        return f"{self.domain} at {self.public_base_url}, for users of {self.matrix_server_name}"

    @property
    def host(self) -> str:
        return urlsplit(self.public_base_url).hostname or ""


def parse(raw: Any, *, primary_domain: str, primary_base_url: str) -> tuple[AdditionalDomain, ...]:
    """``bridge.additional_domains`` from the config file. Raises
    ValueError with what is wrong."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("bridge.additional_domains must be a list")
    taken_domains = {primary_domain.lower()}
    taken_hosts = {urlsplit(primary_base_url).hostname or ""}
    out = []
    for index, entry in enumerate(raw):
        where = f"bridge.additional_domains[{index}]"
        if not isinstance(entry, dict):
            raise ValueError(f"{where} must be a mapping with domain and public_base_url")
        domain = str(entry.get("domain") or "").strip().lower().rstrip(".")
        if not _DOMAIN.fullmatch(domain):
            raise ValueError(f"{where}.domain must be a domain name, like example.com")
        base = str(entry.get("public_base_url") or "").strip().rstrip("/")
        parts = urlsplit(base)
        if parts.scheme != "https" or not parts.hostname or parts.path or parts.query or parts.fragment:
            raise ValueError(f"{where}.public_base_url must be an https:// address with no path, like https://bridge.{domain}")
        server = str(entry.get("matrix_server_name") or domain).strip().lower()
        as_token, hs_token = str(entry.get("as_token") or ""), str(entry.get("hs_token") or "")
        if bool(as_token) != bool(hs_token):
            raise ValueError(f"{where}: as_token and hs_token go together (its bot's registration)")
        same = entry.get("same_homeserver", bool(as_token))
        if not isinstance(same, bool):
            raise ValueError(f"{where}.same_homeserver must be true or false")
        if domain in taken_domains:
            raise ValueError(f"{where}.domain {domain} is already used")
        if parts.hostname in taken_hosts:
            raise ValueError(f"{where}.public_base_url's host {parts.hostname} is already used")
        taken_domains.add(domain)
        taken_hosts.add(parts.hostname)
        out.append(AdditionalDomain(domain=domain, public_base_url=base, matrix_server_name=server,
                                    as_token=as_token, hs_token=hs_token, same_homeserver=same))
    if len({d.matrix_server_name for d in out}) != len(out):
        raise ValueError("bridge.additional_domains: two entries are for the same matrix_server_name")
    return tuple(out)


def local_server_names(primary_server_name: str, domains: Any) -> frozenset[str]:
    """The Matrix server names whose users are the bridge's own: its
    homeserver's name, plus each additional domain's matrix_server_name
    that is another name of that same homeserver."""
    names = {primary_server_name.lower()}
    names.update(d.matrix_server_name for d in domains or () if d.same_homeserver)
    return frozenset(names)


def is_local_server(config: Any, server_name: str) -> bool:
    """Whether users of ``server_name`` are local users of the bridge.
    ``config`` is the bridge's config (its homeserver section is
    ``synapse`` or ``homeserver``)."""
    home = getattr(config, "synapse", None) or getattr(config, "homeserver")
    domains = getattr(getattr(config, "bridge", None), "additional_domains", ()) or ()
    return server_name.lower() in local_server_names(home.server_name, domains)


def _host(scope: Scope) -> str:
    for name, value in scope.get("headers") or ():
        if name == b"host":
            host = value.decode("latin-1").strip().lower()
            if host.startswith("["):
                return host.split("]", 1)[0] + "]"
            return host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    return ""


def _widget_path(path: str) -> bool:
    return path == "/widget" or path.startswith("/widget/")


class AdditionalDomainHosts:
    """Keeps an additional domain's address to what it may serve."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            state = getattr(scope.get("app"), "state", None)
            config = getattr(state, "config", None)
            domains = getattr(getattr(config, "bridge", None), "additional_domains", ()) or ()
            allowed = getattr(state, "additional_domain_paths", None) or _widget_path
            if domains and not allowed(str(scope.get("path", ""))) and _host(scope) in {d.host for d in domains}:
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                await send({"type": "http.response.start", "status": 404,
                            "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
                await send({"type": "http.response.body", "body": b"Not found"})
                return
        await self._app(scope, receive, send)
