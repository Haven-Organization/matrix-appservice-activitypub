"""FastAPI application factory.

Wires together config, the durable ``ActorRepository`` (sqlite-backed by
default), the shared ``httpx.AsyncClient`` used for outbound federation
requests, the remote-actor public-key cache, the Synapse client, and the
bridge's persistent service actor (used for all inbound following) -- then
mounts the ActivityPub router (``bridge.activitypub.routes``) and the
AppService transaction receiver (``bridge.appservice_routes``).
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import httpx
from fastapi import FastAPI

from bridge.activitypub import delivery
from bridge.activitypub.delivery_queue import DeliveryQueue
from bridge.activitypub.routes import router as activitypub_router
from bridge.activitypub.signatures import ActorKeyCache
from bridge.activitypub.urls import main_key_id
from bridge.appservice_routes import router as appservice_router
from bridge.backstage_space import join_domain_bots_to_backstage_space
from bridge.bridge_settings import apply_runtime_settings, effective_config
from bridge.commands import configure_command_prefix
from bridge.config import BridgeConfig, ConfigError
from bridge.ghosts import join_content, sync_bot_profile
from bridge.outage_recovery import outage_recovery_loop
from bridge.repository import ActorRepository
from bridge.safe_network import outbound_client
from bridge.service_actor import load_or_create_service_actor
from bridge.sqlite_repository import SqliteActorRepository
from bridge import domain_bots, profile_sync
from bridge.synapse_client import SynapseClient, SynapseError
from bridge.third_party_sync import third_party_profile_sync_loop
from bridge.widget import router as widget_router
from bridge.widget_browse import router as widget_browse_router
from bridge.widget_actions import router as widget_actions_router
from bridge import domains
from bridge.actor_hosts import ActorHosts, additional_domain_paths
from bridge.additional_domains import AdditionalDomainHosts
from bridge.widget_ui import WidgetCors

logger = logging.getLogger(__name__)

# On a full system reboot, systemd's unit ordering (After=matrix-synapse.service)
# only guarantees Synapse's own process has *started* -- not that it's
# finished its own (often slow, especially cold-cache) startup and is
# actually accepting connections yet. Hitting it immediately at that point
# raises a raw, unhandled httpx.ConnectError that crashes the whole app with
# a multi-frame stack trace, when the correct behavior is just to wait a
# few seconds like any other client would. In every observed case Synapse
# was ready within seconds, so this budget is deliberately generous, not
# tuned to the common case.
_SYNAPSE_READY_TIMEOUT = 60.0
_SYNAPSE_READY_POLL_INTERVAL = 2.0


async def _wait_for_synapse_ready(synapse: SynapseClient, base_url: str) -> None:
    deadline = time.monotonic() + _SYNAPSE_READY_TIMEOUT
    last_exc: Exception | None = None
    logged_wait = False
    while time.monotonic() < deadline:
        try:
            await synapse.get_versions()
            if logged_wait:
                logger.info("Synapse is now reachable at %s", base_url)
            return
        # httpx.HTTPError covers connection-level failures (refused,
        # timed out, ...) -- the observed real-world case, Synapse's
        # listener not up yet at all. SynapseError covers it responding
        # but with a non-2xx status, which is equally plausible while it's
        # still finishing its own startup (DB migrations, etc.) even after
        # its listener is already accepting connections.
        except (httpx.HTTPError, SynapseError) as exc:
            last_exc = exc
            if not logged_wait:
                logger.info("Waiting for Synapse to become reachable at %s...", base_url)
                logged_wait = True
            await asyncio.sleep(_SYNAPSE_READY_POLL_INTERVAL)
    raise RuntimeError(
        f"Synapse never became reachable at {base_url} after {_SYNAPSE_READY_TIMEOUT:.0f}s"
    ) from last_exc


async def _create_repository(config: BridgeConfig) -> ActorRepository:
    """Instantiate whichever durable ``ActorRepository`` ``storage.backend``
    selects. Split out of ``create_app.lifespan`` because construction is
    async for one backend (``PostgresActorRepository.create``) but not the
    other (``SqliteActorRepository``'s constructor connects synchronously)
    -- callers only ever want one or the other, never both at once, so this
    picks and awaits the right one rather than making ``lifespan`` do it
    inline.

    ``bridge.postgres_repository`` (and its ``asyncpg`` dependency) is
    imported here, not at module level -- a deployment that stays on the
    sqlite default should never need ``asyncpg`` installed at all just to
    start the bridge."""
    legacy_third_party_full = config.bridge.legacy_third_party_access_mode == "full"
    if config.storage.backend == "postgresql":
        from bridge.postgres_repository import PostgresActorRepository

        pg = config.storage.postgres
        return await PostgresActorRepository.create(
            pg.resolved_dsn(), min_size=pg.min_pool_size, max_size=pg.max_pool_size,
            legacy_third_party_full=legacy_third_party_full,
        )
    if config.storage.backend == "sqlite":
        return SqliteActorRepository(
            Path(config.storage.data_dir) / "bridge.db", legacy_third_party_full=legacy_third_party_full,
        )
    raise ConfigError(f"Unknown storage.backend {config.storage.backend!r}")


async def _start_e2ee(app: FastAPI, config: BridgeConfig):
    """The bot's encryption (``bridge.e2ee``) when ``bridge.encryption`` is
    on, else None. Imported only then, so mautrix is never loaded without
    it. If it can't start, the bridge runs on without it."""
    settings = config.bridge.encryption
    if not settings.enabled:
        return None
    from bridge.appservice_routes import dispatch_late_decrypted
    from bridge.e2ee import E2EE

    try:
        e2ee = E2EE(
            homeserver_url=config.synapse.base_url,
            as_token=config.appservice.as_token,
            bot_mxid=f"@{config.appservice.bot_localpart}:{config.synapse.server_name}",
            server_name=config.synapse.server_name,
            database_dsn=config.storage.postgres.resolved_dsn(),
            pickle_key=settings.pickle_key or "",
            device_display_name=settings.device_display_name or app.state.config.appservice.bot_display_name,
            ghost_user_prefix=f"@{config.appservice.user_prefix}",
        )
    except Exception:
        logger.error("Bot encryption is misconfigured; running without it", exc_info=True)
        return None
    try:
        await e2ee.start()
    except Exception:
        logger.error("Bot encryption could not start; running without it", exc_info=True)
        try:
            await e2ee.stop()
        except Exception:
            pass
        return None
    e2ee.on_late_decrypt = lambda event: dispatch_late_decrypted(app, event)
    app.state.synapse.e2ee = e2ee
    return e2ee


def create_app(
    config: BridgeConfig, *, repository: ActorRepository | None = None
) -> FastAPI:
    """Build the FastAPI app.

    ``repository`` defaults to whichever durable backend ``storage.backend``
    selects (see ``bridge.config.StorageSection``): ``SqliteActorRepository``
    persisted at ``{storage.data_dir}/bridge.db`` (the default), or
    ``PostgresActorRepository`` connected per ``storage.postgres``. Either
    way, linked profiles, follows, ghost/room mappings, and the post/event
    map all survive a restart. Pass an alternative implementation (e.g.
    ``InMemoryActorRepository``) for tests, bypassing this selection
    entirely.
    """
    # Which domain each local actor's URLs and handle are on (config-only).
    domains.configure(config)
    # Applies bridge.command_prefix for real -- bridge.commands' own
    # module-level ";" is just the pre-config default (see
    # configure_command_prefix's own docstring). Done here rather than
    # inside lifespan below since nothing about it needs the app to
    # actually be running yet, and every route this process ever serves
    # should see the configured prefix from the start, not just requests
    # that happen to arrive after lifespan's startup phase completes.
    configure_command_prefix(config.bridge.command_prefix)

    owns_repository = repository is None

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Exactly what config.yaml says, never mutated -- see
        # bridge.bridge_settings for the merged app.state.config every
        # other read site in the codebase actually uses.
        app.state.base_config = config
        app.state.repository = repository or await _create_repository(config)
        app.state.config = await effective_config(config, app.state.repository)
        # Which domain grants put users' new identities on (bridge.domains),
        # before anything can create one.
        await domains.refresh_grant_domains(app.state.repository)
        # Re-applied here (in case a stored bridge.command_prefix override
        # exists) -- create_app already called this once above with just
        # config.yaml's value, before a repository existed to check against.
        configure_command_prefix(app.state.config.bridge.command_prefix)

        # Moved ahead of http_client/key_cache below (only needs the
        # repository) so its key material is available to sign THEIR own
        # setup -- see ActorKeyCache's signing_key_id/signing_private_key_pem
        # below.
        app.state.service_actor = await load_or_create_service_actor(
            app.state.repository,
            localpart=config.appservice.bot_localpart,
            matrix_user_id=f"@{config.appservice.bot_localpart}:{config.synapse.server_name}",
            display_name="Fediverse Bridge",
        )

        http_client = outbound_client(config)
        app.state.http_client = http_client
        app.state.key_cache = ActorKeyCache(
            http_client,
            ttl_seconds=config.federation.actor_key_cache_ttl,
            # Some servers require HTTP Signatures on actor-document GETs
            # too, not just inbox POSTs (confirmed live 2026-07-14 against
            # Shoot's own chat.understars.dev -- see
            # bridge.activitypub.remote_actor.fetch_actor's own docstring
            # for the fuller story) -- signed as the bridge's own service
            # actor, the same identity used for every other fetch_actor call.
            signing_key_id=main_key_id(config.bridge.public_base_url, app.state.service_actor.username),
            signing_private_key_pem=app.state.service_actor.private_key_pem,
            # Unverifiable senders and admin-pinned keys (bridge.activitypub.pinned_keys).
            repository=app.state.repository,
        )
        app.state.synapse = SynapseClient(
            config.synapse.base_url,
            as_token=config.appservice.as_token,
            admin_token=config.synapse.admin_token,
            timeout=config.federation.request_timeout,
        )
        # app.state.config is read at each join, for live settings changes.
        app.state.synapse.join_content = lambda mxid: join_content(app.state.synapse, app.state.config, mxid)
        # Additional domains' own bots: their tokens, then their rooms.
        domain_bots.configure_client(app.state.synapse, config)
        await _wait_for_synapse_ready(app.state.synapse, config.synapse.base_url)
        await domain_bots.register_bots(app.state.synapse, config)
        await domain_bots.load_bot_rooms(app.state.synapse, config)
        # The HTTP clients, key cache and log level above were set up from
        # config.yaml; apply any stored overrides to them now.
        apply_runtime_settings(app.state, app.state.config)
        app.state.e2ee = await _start_e2ee(app, config)
        # Domain bots join the backstage space, to join rooms they invite their users into.
        try:
            await join_domain_bots_to_backstage_space(app.state.synapse, app.state.repository, app.state.config)
        except Exception:
            logger.warning("Could not join the domain bots to the backstage space", exc_info=True)

        # app.state.config here, not the raw config object -- so a stored
        # bridge_settings override for either field (see
        # bridge.bridge_settings) is already honored on this very first
        # application, not just once an admin changes something later.
        await sync_bot_profile(
            app.state.synapse,
            server_name=config.synapse.server_name,
            localpart=config.appservice.bot_localpart,
            display_name=app.state.config.appservice.bot_display_name,
            avatar_mxc=app.state.config.appservice.bot_avatar_mxc,
        )
        for entry in domain_bots.domain_bots(config).values():
            await sync_bot_profile(
                app.state.synapse,
                server_name=entry.matrix_server_name,
                localpart=config.appservice.bot_localpart,
                display_name=app.state.config.appservice.bot_display_name,
                avatar_mxc=app.state.config.appservice.bot_avatar_mxc,
            )

        delivery.queue = DeliveryQueue(app)
        await delivery.queue.load()
        delivery_task = asyncio.create_task(delivery.queue.run())
        sync_task = asyncio.create_task(third_party_profile_sync_loop(app))
        outage_task = asyncio.create_task(outage_recovery_loop(app))
        profile_sync_task = asyncio.create_task(profile_sync.profile_sync_loop(app))
        try:
            yield
        finally:
            sync_task.cancel()
            outage_task.cancel()
            profile_sync_task.cancel()
            delivery_task.cancel()
            try:
                await delivery_task
            except asyncio.CancelledError:
                pass
            delivery.queue = None
            try:
                await profile_sync_task
            except asyncio.CancelledError:
                pass
            try:
                await sync_task
            except asyncio.CancelledError:
                pass
            try:
                await outage_task
            except asyncio.CancelledError:
                pass
            if app.state.e2ee is not None:
                await app.state.e2ee.stop()
            await http_client.aclose()
            await app.state.synapse.aclose()
            if owns_repository:
                await app.state.repository.close()

    app = FastAPI(
        title="matrix-appservice-activitypub",
        description="Native Matrix <-> ActivityPub federation bridge",
        lifespan=lifespan,
    )
    app.include_router(activitypub_router)
    app.include_router(appservice_router)
    app.add_middleware(WidgetCors)
    app.add_middleware(ActorHosts)
    app.add_middleware(AdditionalDomainHosts)
    # An additional domain's address serves its own actors (ActorHosts).
    app.state.additional_domain_paths = additional_domain_paths
    app.include_router(widget_router)
    app.include_router(widget_browse_router)
    app.include_router(widget_actions_router)
    return app
