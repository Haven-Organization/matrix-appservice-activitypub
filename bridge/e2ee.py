"""End-to-end encryption for the bridge bot (appservice mode).

Lets the bot read commands sent to it in encrypted rooms and answer them
encrypted, and post into an encrypted room it serves. Ghosts get no
devices and nothing else about bridging changes.

Built on mautrix-python's own crypto (``OlmMachine`` with libolm), stored
in the bridge's Postgres database:

* the bot's device is created with MSC4190 (the appservice creates it, no
  login), its id kept in the crypto store and reused on every start;
* every request as that device masquerades with ``user_id`` plus
  ``org.matrix.msc3202.device_id`` (mautrix's ``HTTPAPI.as_device_id``);
* to-device events, device list changes and one-time key counts arrive in
  appservice transactions (MSC2409 and MSC3202), see
  ``handle_transaction``;
* the bot's cross-signing keys are derived from the pickle key, published
  and used to sign the bot's device, so clients that hide messages from
  unverified devices still show the bot's.

This file is shared, byte-identical, by the ActivityPub, ATProto and Nostr
bridges: it only takes plain values and never imports bridge code. mautrix
is imported here, so a bridge imports this module only when encryption is
on.

Tables (created on first start, all prefixed): ``crypto_*`` from mautrix's
``PgCryptoStore`` with its ``crypto_version``, and ``mx_room_state``,
``mx_user_profile``, ``mx_version`` plus the ``membership`` enum type from
mautrix's ``PgStateStore``.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
from typing import Any, Awaitable, Callable

from mautrix.client import Client
from mautrix.client.state_store.asyncpg import PgStateStore
from mautrix.crypto import OlmMachine, PgCryptoStore
from mautrix.crypto.cross_signing_key import CrossSigningSeeds
from mautrix.errors import (
    EncryptionError,
    MatrixRequestError,
    MForbidden,
    MNotFound,
    SessionNotFound,
)
from mautrix.types import (
    ASToDeviceEvent,
    DeviceLists,
    DeviceOTKCount,
    EncryptedEvent,
    EventType,
    Membership,
    StateEvent,
)
from mautrix.util.async_db import Database

logger = logging.getLogger(__name__)

DECRYPTED_FLAG = "decrypted"
"""Key set to True on an event ``decrypt`` returns."""

ENCRYPTED_EVENT_TYPE = "m.room.encrypted"

# Transaction fields, stable name first, then the unstable ones Synapse uses.
_TO_DEVICE_FIELDS = ("to_device", "de.sorunome.msc2409.to_device", "org.matrix.msc2409.to_device")
_DEVICE_LISTS_FIELDS = ("device_lists", "org.matrix.msc3202.device_lists")
_OTK_COUNT_FIELDS = ("device_one_time_keys_count", "org.matrix.msc3202.device_one_time_keys_count")
_FALLBACK_KEY_FIELDS = (
    "device_unused_fallback_key_types",
    "org.matrix.msc3202.device_unused_fallback_key_types",
    "org.matrix.msc3202.device_unused_fallback_keys",
)

_POSTGRES_SCHEMES = ("postgres://", "postgresql://")
_MAX_PENDING = 500


class E2EEError(Exception):
    """Encryption can't start: bad settings or the homeserver refused."""


def _first(body: dict[str, Any], fields: tuple[str, ...]) -> Any:
    for name in fields:
        value = body.get(name)
        if value:
            return value
    return None


def _derive_cross_signing_seeds(pickle_key: str, bot_mxid: str) -> CrossSigningSeeds:
    """The bot's cross-signing keys, derived from the pickle key: the same
    on every start, so nothing more needs storing or backing up."""

    def seed(usage: str) -> bytes:
        return hmac.new(pickle_key.encode(), f"cross-signing/{bot_mxid}/{usage}".encode(), hashlib.sha256).digest()

    return CrossSigningSeeds(master_key=seed("master"), self_signing_key=seed("self"), user_signing_key=seed("user"))


class E2EE:
    """The bot's encryption: one device, one crypto store.

    ``late_decrypt_seconds``: how long an event whose room key hasn't
    arrived yet waits for it in the background; ``on_late_decrypt`` (set by
    the bridge) gets it once it decrypts. ``ghost_user_prefix`` (e.g.
    ``"@ap_"``): the bridge's ghosts, whose joins and leaves don't rotate the
    room's session and who never get keys (they have no devices).
    ``crypto_store``/``state_store``: test doubles in place of Postgres.
    """

    def __init__(
        self,
        *,
        homeserver_url: str,
        as_token: str,
        bot_mxid: str,
        server_name: str,
        database_dsn: str,
        pickle_key: str,
        device_display_name: str | None = None,
        ghost_user_prefix: str | None = None,
        late_decrypt_seconds: float = 30.0,
        pool_min_size: int = 1,
        pool_max_size: int = 3,
        crypto_store: Any = None,
        state_store: Any = None,
    ) -> None:
        if not pickle_key:
            raise E2EEError("bridge.encryption.pickle_key is required when encryption is enabled.")
        if crypto_store is None and not str(database_dsn or "").startswith(_POSTGRES_SCHEMES):
            raise E2EEError("Encryption needs the Postgres storage backend (storage.backend: postgresql).")
        self.homeserver_url = homeserver_url.rstrip("/")
        self.as_token = as_token
        self.bot_mxid = bot_mxid
        self.server_name = server_name
        self.database_dsn = database_dsn
        self.pickle_key = pickle_key
        self.device_display_name = device_display_name or "Bridge bot"
        self.ghost_user_prefix = ghost_user_prefix
        self.late_decrypt_seconds = late_decrypt_seconds
        self.on_late_decrypt: Callable[[dict[str, Any]], Awaitable[None]] | None = None
        self.cross_signed = False
        self._pool_args = {"min_size": pool_min_size, "max_size": pool_max_size}
        self._crypto_store = crypto_store
        self._state_store = state_store
        self._crypto_db: Database | None = None
        self._state_db: Database | None = None
        self.client: Client | None = None
        self.crypto: OlmMachine | None = None
        self._encrypted: dict[str, bool] = {}
        self._share_locks: dict[str, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task] = set()
        # Events waiting for their room key: event id -> (give-up time, event, parsed event).
        self._pending: dict[str, tuple[float, dict[str, Any], Any]] = {}

    # Lifecycle

    @property
    def device_id(self) -> str | None:
        return self.client.device_id if self.client else None

    async def start(self) -> None:
        """Open the stores, create or reuse the bot's device, upload its
        keys and cross-sign it. Raises ``E2EEError`` when that fails."""
        if self._crypto_store is None:
            self._crypto_db = Database.create(
                self.database_dsn, upgrade_table=PgCryptoStore.upgrade_table,
                db_args=dict(self._pool_args), log=logging.getLogger("mau.crypto.db"),
            )
            self._state_db = Database.create(
                self.database_dsn, upgrade_table=PgStateStore.upgrade_table,
                log=logging.getLogger("mau.client.db"),
            )
            await self._crypto_db.start()
            self._state_db.override_pool(self._crypto_db)
            await self._state_db.start()
            self._crypto_store = PgCryptoStore(self.bot_mxid, self.pickle_key, self._crypto_db)
            self._state_store = PgStateStore(self._state_db)
        await self._crypto_store.open()
        try:
            await self._setup_device()
        except MatrixRequestError as exc:
            raise E2EEError(
                f"The homeserver refused the bot's encryption device ({exc}). Check the MSC4190 and "
                "MSC3202 settings in the registration and homeserver config."
            ) from exc
        await self._reset_after_restart()
        await self._cross_sign()
        logger.info("Bot encryption is on (device %s)", self.client.device_id)

    async def _setup_device(self, *, retried: bool = False) -> None:
        if self.client is not None:
            await self.client.api.session.close()
        self.client = Client(
            mxid=self.bot_mxid, base_url=self.homeserver_url, token=self.as_token,
            state_store=self._state_store, default_retry_count=2, log=logging.getLogger("mau.e2ee.client"),
        )
        device_id = await self._crypto_store.get_device_id()
        # MSC4190: the appservice creates (or renames) the device itself, and
        # from here on every request is made as that device (MSC3202).
        await self.client.create_device_msc4190(device_id or "", self.device_display_name)
        self.crypto = OlmMachine(self.client, self._crypto_store, self._state_store, log=logging.getLogger("mau.e2ee"))
        await self.crypto.load()
        if not device_id:
            await self._crypto_store.put_device_id(self.client.device_id)
            await self.crypto.share_keys()
            return
        if not self.crypto.account.shared:
            await self.crypto.share_keys()
            return
        response = await self.client.query_keys([self.bot_mxid])
        keys = (response.device_keys.get(self.bot_mxid) or {}).get(self.client.device_id)
        if keys is not None and keys.keys:
            return
        if retried:
            raise E2EEError("The bot's new encryption device has no keys on the homeserver.")
        # The device or its keys are gone from the homeserver (deleted by
        # hand?): start over with a new device.
        logger.warning("Bot device %s has no keys on the homeserver; creating a new device", device_id)
        await self._crypto_store.delete()
        if self._crypto_db is not None:
            # PgCryptoStore keeps the old account and device id in memory.
            self._crypto_store = PgCryptoStore(self.bot_mxid, self.pickle_key, self._crypto_db)
            await self._crypto_store.open()
        await self._setup_device(retried=True)

    async def _reset_after_restart(self) -> None:
        """Member lists and outbound sessions may have gone stale while the
        bridge was off (or encryption was): reread members on the next
        send, and start a fresh session per room."""
        state_db = getattr(self._state_store, "db", None)
        if state_db is not None:
            await state_db.execute("UPDATE mx_room_state SET has_full_member_list=false")
        crypto_db = getattr(self._crypto_store, "db", None)
        if crypto_db is not None:
            await crypto_db.execute(
                "DELETE FROM crypto_megolm_outbound_session WHERE account_id=$1", self.bot_mxid
            )

    async def _cross_sign(self) -> None:
        """Publish the bot's cross-signing keys and sign its device, unless
        that's already done. Best effort: without it everything still works,
        some clients just show the bot's messages as from an unverified
        device."""
        try:
            seeds = _derive_cross_signing_seeds(self.pickle_key, self.bot_mxid)
            public = seeds.to_keys().public_keys
            response = await self.client.query_keys([self.bot_mxid])
            master = response.master_keys.get(self.bot_mxid)
            device = (response.device_keys.get(self.bot_mxid) or {}).get(self.client.device_id)
            signers = (device.signatures.get(self.bot_mxid) or {}) if device is not None else {}
            published = master is not None and master.first_ed25519_key == public.master_key
            if published and any(key_id.key_id == public.self_signing_key for key_id in signers):
                self.cross_signed = True
                return
            if published:
                self.crypto._import_cross_signing_keys(seeds)
                await self.crypto.sign_own_device(self.crypto.own_identity)
            else:
                # The recovery key it returns isn't needed: the seeds are derived again on every start.
                await self.crypto.generate_recovery_key(seeds=seeds)
            self.cross_signed = True
            logger.info("Cross-signed the bot's device %s", self.client.device_id)
        except Exception:
            logger.warning("Could not cross-sign the bot's device", exc_info=True)

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            try:
                await task
            except BaseException:
                pass
        if self.client is not None:
            await self.client.api.session.close()
        if self._crypto_store is not None:
            await self._crypto_store.close()
        if self._state_db is not None:
            await self._state_db.stop()
        if self._crypto_db is not None:
            await self._crypto_db.stop()

    def _spawn(self, coro: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # Transactions

    async def handle_transaction(self, body: dict[str, Any]) -> None:
        """Feed one appservice transaction's encryption fields (to-device
        events, device list changes, one-time key counts) and its member and
        encryption state events to the crypto machine. Never raises."""
        if self.crypto is None:
            return
        to_device = _first(body, _TO_DEVICE_FIELDS) or []
        for raw in to_device:
            await self._handle_to_device(raw)
        if to_device and self._pending:
            await self._retry_pending()
        device_lists = _first(body, _DEVICE_LISTS_FIELDS)
        if isinstance(device_lists, dict) and device_lists.get("changed"):
            try:
                self._spawn(self.crypto.handle_device_lists(DeviceLists.deserialize(device_lists)))
            except Exception:
                logger.warning("Bad device_lists in transaction", exc_info=True)
        otk_counts = _first(body, _OTK_COUNT_FIELDS)
        if isinstance(otk_counts, dict):
            await self._handle_otk_counts(otk_counts)
        fallback = _first(body, _FALLBACK_KEY_FIELDS)
        if fallback:
            # mautrix 0.21 uploads no fallback keys, so there's nothing to replenish.
            logger.debug("Ignoring unused fallback key types %s", fallback)
        for event in body.get("events") or []:
            if isinstance(event, dict) and event.get("type") in ("m.room.member", "m.room.encryption"):
                await self._handle_state_event(event)

    async def _handle_to_device(self, raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        if raw.get("to_user_id") != self.bot_mxid or raw.get("to_device_id") != self.client.device_id:
            return  # for a ghost or another device: not ours
        try:
            await self.crypto.handle_as_to_device_event(ASToDeviceEvent.deserialize(raw))
        except Exception as exc:
            logger.info("Could not handle a %s to-device event from %s: %s", raw.get("type"), raw.get("sender"), exc)

    async def _handle_otk_counts(self, otk_counts: dict[str, Any]) -> None:
        # Keyed user -> device; Synapse also lists the cross-signing keys as pseudo-devices.
        counts = (otk_counts.get(self.bot_mxid) or {}).get(self.client.device_id)
        if not isinstance(counts, dict):
            return
        try:
            await self.crypto.handle_otk_count(DeviceOTKCount.deserialize(counts))
        except Exception:
            logger.warning("Could not upload one-time keys", exc_info=True)

    def _is_ghost(self, user_id: str) -> bool:
        return bool(self.ghost_user_prefix) and user_id.startswith(self.ghost_user_prefix) and user_id != self.bot_mxid

    async def _handle_state_event(self, raw: dict[str, Any]) -> None:
        if raw.get("state_key") is None or not raw.get("room_id"):
            return
        if raw.get("type") == "m.room.member" and self._is_ghost(raw["state_key"]):
            return  # ghosts never get keys, so their membership doesn't matter here
        raw = dict(raw)
        unsigned = dict(raw.get("unsigned") or {})
        if "prev_content" not in unsigned and "prev_content" in raw:
            unsigned["prev_content"] = raw["prev_content"]
        raw["unsigned"] = unsigned
        try:
            event = StateEvent.deserialize(raw)
            await self._state_store.update_state(event)
            if event.type == EventType.ROOM_ENCRYPTION:
                self._encrypted[event.room_id] = True
            else:
                await self.crypto.handle_member_event(event)
        except Exception as exc:
            logger.info("Could not record %s in %s: %s", raw.get("type"), raw.get("room_id"), exc)

    # Rooms

    async def is_encrypted(self, room_id: str) -> bool:
        """Whether ``room_id`` is encrypted, asking the homeserver once if
        not known yet."""
        cached = self._encrypted.get(room_id)
        if cached is not None:
            return cached
        known = await self._state_store.is_encrypted(room_id)
        if known is None:
            try:
                await self.client.get_state_event(room_id, EventType.ROOM_ENCRYPTION)
                known = True  # the client recorded it in the state store
            except MNotFound:
                known = False
                await self._remember_unencrypted(room_id)
            except Exception as exc:
                logger.info("Could not read the encryption state of %s: %s", room_id, exc)
                return False
        self._encrypted[room_id] = bool(known)
        return bool(known)

    async def _remember_unencrypted(self, room_id: str) -> None:
        db = getattr(self._state_store, "db", None)
        if db is not None:
            await db.execute(
                "INSERT INTO mx_room_state (room_id, is_encrypted) VALUES ($1, false) "
                "ON CONFLICT (room_id) DO UPDATE SET is_encrypted=false WHERE mx_room_state.is_encrypted IS NULL",
                room_id,
            )

    async def _ensure_members(self, room_id: str) -> None:
        if not await self._state_store.has_full_member_list(room_id):
            await self.client.get_members(room_id)  # recorded in the state store

    async def bot_in_room(self, room_id: str) -> bool:
        member = await self._state_store.get_member(room_id, self.bot_mxid)
        if member is None and not await self._state_store.has_full_member_list(room_id):
            try:
                await self._ensure_members(room_id)
            except MForbidden:
                await self._state_store.set_membership(room_id, self.bot_mxid, Membership.LEAVE)
                return False
            except Exception as exc:
                logger.info("Could not read the members of %s: %s", room_id, exc)
                return False
            member = await self._state_store.get_member(room_id, self.bot_mxid)
        return member is not None and member.membership == Membership.JOIN

    # Decrypting

    async def decrypt(self, event: dict[str, Any]) -> dict[str, Any] | None:
        """``event`` (an ``m.room.encrypted`` room event, as in a
        transaction) decrypted, in the same shape with ``DECRYPTED_FLAG``
        set; None if it isn't for the bot or can't be decrypted. When only
        the room key is missing it is retried in the background for
        ``late_decrypt_seconds`` and handed to ``on_late_decrypt``."""
        if self.crypto is None or event.get("type") != ENCRYPTED_EVENT_TYPE:
            return None
        room_id = event.get("room_id") or ""
        if not room_id or not await self.bot_in_room(room_id):
            return None
        try:
            encrypted = EncryptedEvent.deserialize(event)
        except Exception as exc:
            logger.info("Could not parse encrypted event %s: %s", event.get("event_id"), exc)
            return None
        try:
            return self._as_dict(event, await self.crypto.decrypt_megolm_event(encrypted))
        except SessionNotFound:
            if self.on_late_decrypt is not None and self.late_decrypt_seconds > 0:
                self._forget_expired()
                if len(self._pending) < _MAX_PENDING:
                    deadline = time.monotonic() + self.late_decrypt_seconds
                    self._pending.setdefault(event.get("event_id") or "", (deadline, event, encrypted))
            logger.info("No room key yet for %s in %s", event.get("event_id"), room_id)
        except Exception as exc:
            logger.info("Could not decrypt %s in %s: %s", event.get("event_id"), room_id, exc)
        return None

    def _forget_expired(self) -> None:
        now = time.monotonic()
        for event_id, (deadline, _event, _parsed) in list(self._pending.items()):
            if deadline < now:
                del self._pending[event_id]
                logger.info("Room key for %s never arrived", event_id)

    async def _retry_pending(self) -> None:
        """Decrypt the waiting events whose room key has arrived since, and
        hand them to ``on_late_decrypt``."""
        self._forget_expired()
        for event_id, (_deadline, event, parsed) in list(self._pending.items()):
            if not await self._crypto_store.has_group_session(parsed.room_id, parsed.content.session_id):
                continue
            self._pending.pop(event_id, None)
            try:
                decrypted = self._as_dict(event, await self.crypto.decrypt_megolm_event(parsed))
            except Exception as exc:
                logger.info("Could not decrypt %s later: %s", event_id, exc)
                continue
            if self.on_late_decrypt is not None:
                self._spawn(self.on_late_decrypt(decrypted))

    @staticmethod
    def _as_dict(original: dict[str, Any], decrypted: Any) -> dict[str, Any]:
        content = decrypted.content.serialize() if hasattr(decrypted.content, "serialize") else dict(decrypted.content)
        result = {
            "type": str(decrypted.type),
            "content": content,
            "sender": original.get("sender"),
            "room_id": original.get("room_id"),
            "event_id": original.get("event_id"),
            "origin_server_ts": original.get("origin_server_ts"),
            "unsigned": original.get("unsigned") or {},
            DECRYPTED_FLAG: True,
        }
        return result

    # Encrypting

    async def encrypt_if_needed(
        self, room_id: str, event_type: str, content: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        """``(event_type, content)`` unchanged in an unencrypted room; in an
        encrypted one, ``("m.room.encrypted", ciphertext)``, after sharing
        the room's session with the members' devices as needed."""
        if self.crypto is None or not await self.is_encrypted(room_id):
            return event_type, content
        mx_type = EventType.find(event_type, t_class=EventType.Class.MESSAGE)
        try:
            encrypted = await self.crypto.encrypt_megolm_event(room_id, mx_type, content)
        except EncryptionError:
            await self._share_session(room_id)
            encrypted = await self.crypto.encrypt_megolm_event(room_id, mx_type, content)
        return ENCRYPTED_EVENT_TYPE, encrypted.serialize()

    async def _share_session(self, room_id: str) -> None:
        lock = self._share_locks.setdefault(room_id, asyncio.Lock())
        async with lock:
            session = await self.crypto.crypto_store.get_outbound_group_session(room_id)
            if session is not None and session.shared and not session.expired:
                return  # shared while we waited for the lock
            await self._ensure_members(room_id)
            members = await self._state_store.get_members(room_id, (Membership.JOIN, Membership.INVITE))
            users = [user for user in members if user != self.bot_mxid and not self._is_ghost(user)]
            await self.crypto.share_group_session(room_id, users)
