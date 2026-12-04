"""Which domain a local actor is on (``bridge.domain`` or one of
``bridge.additional_domains``), and its addresses there.

A local actor's stored username says it: one on the primary domain is
stored bare (``alice``), as it always was, and one on an additional domain
with it (``alice@example.com``). Names are separate per domain: ``alice``
and ``alice@example.com`` are two actors, at
``https://<primary>/actor/alice`` and ``https://<its base>/actor/alice``.
``bridge.activitypub.urls`` builds and reads URLs through this module, so
the rest of the bridge keeps passing usernames and the primary base URL
around as before. Anything that shows a handle goes through ``handle``.

Whose actors are on which domain: a Matrix user's homeserver decides. Users
of an additional domain's ``matrix_server_name`` get their identities
there, everyone else on the primary domain. Who may have one at all is
unchanged (grants for users of other homeservers).

``configure`` is called once with the loaded config (``create_app``).
"""

from __future__ import annotations

from typing import Any

from bridge.additional_domains import AdditionalDomain

_primary = ""
_entries: tuple[AdditionalDomain, ...] = ()


def configure(config: Any) -> None:
    global _primary, _entries
    _primary = config.bridge.domain
    _entries = tuple(getattr(config.bridge, "additional_domains", ()) or ())


def primary() -> str:
    return _primary


def entries() -> tuple[AdditionalDomain, ...]:
    return _entries


def entry(domain: str) -> AdditionalDomain | None:
    domain = domain.lower().rstrip(".")
    return next((d for d in _entries if d.domain == domain), None)


def all_domains() -> list[str]:
    return [_primary, *(d.domain for d in _entries)]


def is_ours(domain: str) -> bool:
    return domain.lower().rstrip(".") in all_domains()


def user_domain(mxid: str) -> str:
    """The domain ``mxid``'s identities are on."""
    server = mxid.partition(":")[2].lower()
    found = next((d for d in _entries if d.matrix_server_name == server), None)
    return found.domain if found is not None else _primary


def has_own_domain(mxid: str) -> bool:
    return user_domain(mxid) != _primary


def stored(local: str, domain: str) -> str:
    """The stored username of ``local`` on ``domain``."""
    return local if not domain or domain == _primary else f"{local}@{domain}"


def split(username: str) -> tuple[str, str]:
    """A stored username as ``(local part, domain)``."""
    local, at, domain = username.partition("@")
    return (local, domain) if at else (username, _primary)


def local_part(username: str) -> str:
    return username.partition("@")[0]


def domain_of(username: str) -> str:
    return split(username)[1]


def handle(username: str, *, at: bool = True) -> str:
    """A stored username as people see it: ``@alice@example.org``
    (``at=False``: ``alice@example.org``)."""
    local, domain = split(username)
    return f"{'@' if at else ''}{local}@{domain}"


def base_of(username: str, primary_base: str) -> str:
    """The public base URL a local actor lives under."""
    found = entry(domain_of(username))
    return found.public_base_url if found is not None else primary_base


def for_host(host: str) -> str | None:
    """The additional domain whose address ``host`` is, or None."""
    host = host.lower()
    found = next((d for d in _entries if d.host == host), None)
    return found.domain if found is not None else None
