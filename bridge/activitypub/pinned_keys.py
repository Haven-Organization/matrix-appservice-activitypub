"""Pinned actor keys: a fallback for senders whose actor document we can't fetch.

Inbound HTTP signatures are checked against the key in the sender's actor
document, fetched live (``ActorKeyCache.get``). Some servers never serve
that document to us, for example an anti-bot proof-of-work page answering
every request with HTML. Their deliveries then fail with a 401 forever.

Two records in the repository's key-value store (``get_kv_value`` and
friends) work around that, no table of their own:

- ``unfetched_actor_key:<keyId>``: a sender whose key fetch failed, as JSON
  ``{"first_seen", "last_seen", "count", "last_error"}`` (unix seconds).
  Written at most once a minute per keyId; at most ``MAX_UNFETCHED`` are
  kept (the one seen longest ago makes room). 410 Gone isn't recorded.
- ``pinned_actor_key:<keyId>``: a key an admin supplied by hand, as JSON
  ``{"actor", "public_key_pem", "pinned_at"}``. Used only when the live
  fetch fails. Only a live fetch that works and returns a different key
  (which replaces it) or an admin changes a pin; a signature that fails
  against a pinned key is refused and leaves the pin alone.

Admins see and manage both with ``;keys`` and ``/widget/api/admin/actor_keys``.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from bridge.crypto import load_public_key

logger = logging.getLogger(__name__)

UNFETCHED_PREFIX = "unfetched_actor_key:"
PINNED_PREFIX = "pinned_actor_key:"

# Most unverifiable senders kept at once.
MAX_UNFETCHED = 500
# Most pins listed (and the cap a pin is refused at).
MAX_PINNED = 1000
# A keyId longer than this, or not http(s), is never recorded.
MAX_KEY_ID_LENGTH = 2048
MAX_ERROR_LENGTH = 200


def actor_of(key_id: str) -> str:
    """The actor a keyId belongs to, by convention: the keyId without its fragment."""
    return key_id.split("#", 1)[0]


def _recordable(key_id: str) -> bool:
    return (
        isinstance(key_id, str)
        and len(key_id) <= MAX_KEY_ID_LENGTH
        and key_id.startswith(("https://", "http://"))
        and not any(ch.isspace() for ch in key_id)
    )


def _load(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


# Unverifiable senders.


async def record_unfetched(repository: Any, key_id: str, error: str, *, count: int = 1) -> None:
    """Note that ``key_id``'s key couldn't be fetched (``count`` more times)."""
    if not _recordable(key_id):
        return
    key = UNFETCHED_PREFIX + key_id
    now = int(time.time())
    existing = _load(await repository.get_kv_value(key))
    if existing is None:
        stored = await repository.list_kv_values(UNFETCHED_PREFIX, limit=MAX_UNFETCHED)
        if len(stored) >= MAX_UNFETCHED:
            # Full: the sender seen longest ago makes room.
            oldest = min(stored, key=lambda k: (_load(stored[k]) or {}).get("last_seen") or 0)
            await repository.delete_kv_value(oldest)
        existing = {"first_seen": now, "count": 0}
    record = {
        "first_seen": existing.get("first_seen", now),
        "last_seen": now,
        "count": int(existing.get("count") or 0) + count,
        "last_error": (error or "")[:MAX_ERROR_LENGTH],
    }
    await repository.set_kv_value(key, json.dumps(record))


async def forget_unfetched(repository: Any, key_id: str) -> bool:
    return await repository.delete_kv_value(UNFETCHED_PREFIX + key_id)


async def list_unfetched(repository: Any) -> list[dict[str, Any]]:
    """Every recorded unverifiable sender, most recently seen first."""
    rows = await repository.list_kv_values(UNFETCHED_PREFIX, limit=MAX_UNFETCHED)
    entries = []
    for key, raw in rows.items():
        value = _load(raw) or {}
        key_id = key[len(UNFETCHED_PREFIX):]
        entries.append({
            "key_id": key_id,
            "actor": actor_of(key_id),
            "count": value.get("count", 0),
            "first_seen": value.get("first_seen"),
            "last_seen": value.get("last_seen"),
            "last_error": value.get("last_error", ""),
        })
    entries.sort(key=lambda entry: entry.get("last_seen") or 0, reverse=True)
    return entries


# Pins.


async def get_pin(repository: Any, key_id: str) -> dict[str, Any] | None:
    pin = _load(await repository.get_kv_value(PINNED_PREFIX + key_id))
    if pin is None or not isinstance(pin.get("public_key_pem"), str):
        return None
    return pin


async def set_pin(repository: Any, key_id: str, actor_id: str, public_key_pem: str) -> dict[str, Any]:
    pin = {"actor": actor_id, "public_key_pem": public_key_pem, "pinned_at": int(time.time())}
    await repository.set_kv_value(PINNED_PREFIX + key_id, json.dumps(pin))
    return pin


async def delete_pin(repository: Any, key_id: str) -> bool:
    return await repository.delete_kv_value(PINNED_PREFIX + key_id)


async def list_pins(repository: Any) -> list[dict[str, Any]]:
    rows = await repository.list_kv_values(PINNED_PREFIX, limit=MAX_PINNED)
    pins = []
    for key, raw in rows.items():
        value = _load(raw) or {}
        pins.append({
            "key_id": key[len(PINNED_PREFIX):],
            "actor": value.get("actor"),
            "pinned_at": value.get("pinned_at"),
            "public_key_pem": value.get("public_key_pem"),
        })
    return pins


class PinError(ValueError):
    """An actor document that can't be pinned, with the reason."""


def validate_actor_document(key_id: str, document: Any) -> tuple[str, str]:
    """``(actor_id, public_key_pem)`` from an actor document an admin
    supplied for ``key_id``, or ``PinError``. The document's ``id`` must be
    the keyId's actor, its ``publicKey.id`` the keyId and its
    ``publicKey.owner`` the ``id``; the PEM must be a key the signature
    verifier can use (RSA)."""
    if not isinstance(key_id, str) or not _recordable(key_id):
        raise PinError("key_id must be an http(s) URL.")
    if isinstance(document, str):
        try:
            document = json.loads(document)
        except ValueError as exc:
            raise PinError(f"actor_document is not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise PinError("actor_document must be a JSON object.")
    actor_id = document.get("id")
    if actor_id != actor_of(key_id):
        raise PinError(f"The document's id ({actor_id!r}) is not the keyId's actor ({actor_of(key_id)!r}).")
    public_key = document.get("publicKey")
    if isinstance(public_key, list):
        public_key = next((k for k in public_key if isinstance(k, dict) and k.get("id") == key_id), None)
    if not isinstance(public_key, dict):
        raise PinError("The document has no publicKey object.")
    if public_key.get("id") != key_id:
        raise PinError(f"publicKey.id ({public_key.get('id')!r}) is not the keyId.")
    if public_key.get("owner") != actor_id:
        raise PinError(f"publicKey.owner ({public_key.get('owner')!r}) is not the document's id.")
    pem = public_key.get("publicKeyPem")
    if not isinstance(pem, str) or not pem.strip():
        raise PinError("publicKey.publicKeyPem is missing.")
    try:
        load_public_key(pem)
    except Exception as exc:
        raise PinError(f"publicKey.publicKeyPem is not an RSA public key: {exc}") from exc
    return actor_id, pem


async def pin_from_document(repository: Any, key_id: str, document: Any) -> dict[str, Any]:
    """Validate and store a pin, and drop ``key_id``'s unfetched entry."""
    actor_id, pem = validate_actor_document(key_id, document)
    if await get_pin(repository, key_id) is None:
        if len(await repository.list_kv_values(PINNED_PREFIX, limit=MAX_PINNED)) >= MAX_PINNED:
            raise PinError(f"Already {MAX_PINNED} pinned keys; unpin some first.")
    pin = await set_pin(repository, key_id, actor_id, pem)
    await forget_unfetched(repository, key_id)
    logger.info("Pinned actor key %s for %s.", key_id, actor_id)
    return pin
