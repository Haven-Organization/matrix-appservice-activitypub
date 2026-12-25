# Installing matrix-appservice-activitypub

Setting the bridge up, natively or in Docker. For what the bridge does, see [README.md](README.md).

## Contents

- [Requirements](#requirements)
- [1. Install and configure](#1-install-and-configure)
- [2. Reverse proxy](#2-reverse-proxy)
- [3. Register the AppService with your homeserver](#3-register-the-appservice-with-your-homeserver)
  - [Additional domain bots](#additional-domain-bots)
  - [Bot encryption](#bot-encryption)
- [4. Run the bridge](#4-run-the-bridge)
- [5. Verify](#5-verify)
- [Letting apps find the bridge](#letting-apps-find-the-bridge)

## Requirements

- Python 3.11 or newer, or Docker.
- `ffmpeg` on the `PATH` (optional, already in the Docker image): bridged videos get a poster-frame thumbnail, size and duration. Without it they're bridged without a thumbnail.
- A reverse proxy (nginx in the example) in front of the bridge, if you want its ActivityPub surface public on the same domain as your homeserver (recommended; see step 2).

## 1. Install and configure

**Natively:**

```sh
./scripts/setup.sh
```

This creates a virtualenv, installs `requirements.txt`, and generates `config.yaml` from `config.example.yaml` with fresh random AppService tokens.

**In Docker:** copy `config.example.yaml` to `config.yaml` yourself and replace the two `*_replace_me` tokens (`python3 -c 'import secrets; print(secrets.token_hex(32))'` generates one).

Then edit `config.yaml`. At minimum set:

- `bridge.domain` and `bridge.public_base_url`.
- `synapse.base_url` and `synapse.server_name` (these fields are named after Synapse, but just mean "your homeserver"; see the README's "What homeservers are supported?" section).
- `synapse.admin_token` (an access token for a homeserver account with `admin: true`), unless you've explicitly turned off `bridge.use_synapse_admin_api` (see [CONFIG.md](CONFIG.md)).

`config.example.yaml` documents each of its own settings inline. It's deliberately short: everything else has a default, and [CONFIG.md](CONFIG.md) is the full reference (storage backend, logging level, federation timeouts, backfill defaults, MSC4501 behavior, and more).

## 2. Reverse proxy

`deploy/nginx.conf.example` shows a config for exposing this bridge's ActivityPub surface on the same public domain as your homeserver. Recommended, since it's what makes a user's Matrix ID and fediverse handle the exact same string (`@alice:example.org` == `@alice@example.org`). Copy it in, adjust the upstream ports, `server_name`, and certificate paths to match your `config.yaml` and existing setup, then `nginx -t && systemctl reload nginx`.

AppService transaction delivery (Synapse -> bridge) isn't proxied here: by default, `config.yaml`'s `bridge.internal_base_url` has Synapse deliver those directly to the bridge's own `listen_host`/`listen_port`, bypassing the public internet entirely. Only the federation-facing surface needs to be public.

## 3. Register the AppService with your homeserver

**Natively:**

```sh
.venv/bin/python -m bridge.appservice config.yaml appservice-registration.yaml
```

**In Docker**, the same module as a one-off run with the entrypoint overridden (see step 4 below for the mounts this assumes):

```sh
docker run --rm --entrypoint python \
  -v $(pwd)/config.yaml:/config/config.yaml:ro \
  -v bridge-data:/data \
  ghcr.io/haven-organization/matrix-appservice-activitypub:latest \
  -m bridge.appservice /config/config.yaml /data/appservice-registration.yaml
```

Add the resulting file's path to your homeserver's own application-service registration config (`app_service_config_files` in `homeserver.yaml`, if you're running Synapse), then restart it.

<a id="additional-domain-bots"></a>

### Additional domain bots

An entry of `bridge.additional_domains` with `as_token`/`hs_token` (see [CONFIG.md](CONFIG.md#bridge-additional_domains)) needs a second registration, for that domain's own bot. It only works on a homeserver that serves several server names and can place a registration on one of them. Write it by hand, with fresh random tokens that also go in that entry of `config.yaml`:

```yaml
id: activitypub-example-com
url: http://127.0.0.1:8090        # the same address as the main registration
as_token: "<the entry's as_token>"
hs_token: "<the entry's hs_token>"
sender_localpart: bridgebot       # appservice.bot_localpart
rate_limited: false
namespaces:
  users:
    - exclusive: true
      regex: '@bridgebot:example\.com'   # exactly the bot, on the entry's matrix_server_name
  aliases: []
  rooms: []
# The key your homeserver uses to place a registration on another of its
# server names, e.g. synaxis_server_name:
synaxis_server_name: example.com
```

With one of these in place, the main registration's user regexes must be pinned to the primary server name (for example `'@ap_.*:example\.org'` and `'@bridgebot:example\.org'` for a primary server name of example.org), so the two registrations never claim the same users. Add the file to the homeserver's registration list next to the main one and restart it.

The domain bot also invites its users into the bridge's rooms (Remote User Rooms, Profile Rooms, spaces). For that it joins those rooms as a helper and is raised to their invite level; with [`bridge.backstage_space_enabled`](CONFIG.md#bridge-backstage_space_enabled) on it joins the backstage space at startup, so it can join them without an invite. Nothing else to set up.

<a id="bot-encryption"></a>

### Bot encryption

Optional, off by default. With it on, the bot reads and answers commands in encrypted rooms and DMs, and posts encrypted into encrypted rooms it serves (see [CONFIG.md](CONFIG.md#bridge-encryption)). It needs:

1. The Postgres storage backend (`storage.backend: postgresql`).
2. The encryption libraries, in the bridge's virtualenv: `.venv/bin/pip install -r requirements-e2ee.txt` (mautrix with python-olm). The Docker image doesn't include them.
3. Homeserver support for to-device events and device lists in appservice transactions (MSC2409, MSC3202) and for appservice-created devices (MSC4190). On Synapse, in `homeserver.yaml`:

   ```yaml
   experimental_features:
     msc3202_transaction_extensions: true
     msc2409_to_device_messages_enabled: true
   ```

4. The bridge's settings in `config.yaml`:

   ```yaml
   bridge:
     encryption:
       enabled: true
       pickle_key: "<a long random string, never changed afterwards>"
   ```

5. These keys in the registration file. Regenerating it as above adds them once encryption is enabled, or add them by hand:

   ```yaml
   receive_ephemeral: true
   de.sorunome.msc2409.push_ephemeral: true
   org.matrix.msc3202: true
   io.element.msc4190: true
   ```

Restart the homeserver, then the bridge. On its first start the bridge creates the bot's device, uploads its keys and cross-signs it; the device is reused on every later start.

## 4. Run the bridge

**Natively:**

```sh
.venv/bin/python main.py
```

Or install `deploy/matrix-appservice-activitypub.service` to run it under systemd (see that file for the expected user/paths).

**In Docker:** the `Dockerfile` runs the exact same code, so every feature and both storage backends work identically; it's just a different way to run it. Two settings in `config.yaml` need a container-specific value first, both confirmed live:

- `bridge.listen_host` must be `0.0.0.0`, not the native default `127.0.0.1`. Otherwise nothing outside the container's own network namespace can reach it, even with the port published.
- If `storage.backend` is `sqlite`, `storage.data_dir` must be `/data` (not the native default `./data`), since that's the volume the image actually creates and can write to as its non-root user.

If Synapse can't reach the bridge at its default address (for example, Synapse is also containerized on a shared Docker network), also set `bridge.internal_base_url` (see [CONFIG.md](CONFIG.md)) to wherever it can, e.g. `http://bridge:8090`, before running step 3, since it's written into the registration file.

The container runs as a fixed, non-root `bridge` user, UID/GID `999:999`. A named volume (like `bridge-data` in the examples above) is chowned automatically and needs nothing extra. A bind mount instead of a named volume needs the host directory owned by that same UID/GID first (`chown -R 999:999 ./data`); permission alone (even `chmod 777`) isn't enough on a host running SELinux in enforcing mode (common on Fedora/RHEL/CentOS/Rocky), so add the `:z` suffix to that mount instead (`-v ./data:/data:z`, or the same in compose) to relabel it for container access.

A prebuilt multi-arch image (amd64/arm64) is published to `ghcr.io/haven-organization/matrix-appservice-activitypub` on every push to `main`. Simplest form, standalone:

```sh
docker run -d --name matrix-appservice-activitypub \
  -p 8090:8090 \
  -v $(pwd)/config.yaml:/config/config.yaml:ro \
  -v bridge-data:/data \
  ghcr.io/haven-organization/matrix-appservice-activitypub:latest
```

Or copy `docker-compose.example.yml` to `docker-compose.yml` and adjust it to your setup (it bundles a Postgres container and wires in an existing containerized Synapse via an external network; see the file's own comments for both), then:

```sh
docker compose up -d
```

To build from your own checkout instead of pulling the published image (e.g. to test an unreleased change), `docker build -t matrix-appservice-activitypub .` and use that tag in place of the `ghcr.io/...` one above, or swap `docker-compose.example.yml`'s `image:` line for `build: .`.

## 5. Verify

```sh
.venv/bin/python scripts/simulate_remote_follow.py --username <a-linked-profile>
```

## Letting apps find the bridge

An app that ships this bridge's widget (see `python -m bridge.widget_export`) lets someone without a bridge sign in to one: their own homeserver's, or any address they type. To be found that way, list the bridge in your homeserver's `/.well-known/matrix/client`, which homeservers already serve to apps with CORS open, under `software.haven.bridges`, keyed `activitypub`. Your homeserver's users then find it by choosing "Your homeserver", and anyone else by typing your server's address, which finds all three of these bridges:

```json
{
  "m.homeserver": {"base_url": "https://matrix.example.org"},
  "software.haven.bridges": {
    "activitypub": "https://bridge.example.org",
    "atproto": "https://pds.example.org",
    "nostr": "https://nostr.example.org"
  },
  "software.haven.bridge_bots": {
    "activitypub": "@fediverse:example.org",
    "atproto": "@bluesky:example.org",
    "nostr": "@nostr:example.org"
  }
}
```

`software.haven.bridge_bots` names each bridge's bot (its `sender_localpart` on your server name). Apps trust a remote user's handle (`software.haven.verified_connection`, see [`bridge.msc4607_profile_connections`](CONFIG.md#bridge-msc4607_profile_connections)) only when that bot sent it, so list it here if you turn that setting on. Users of another server name of the same homeserver have the same bots.

Each value is the address the bridge serves `/widget` at: its main one, or in an additional domain's own well-known that domain's `public_base_url`. Typing the bridge's own address also works: the widget checks that `/widget/bundle/manifest.json` there names a fediverse bridge (`"bridge": "activitypub"`).
