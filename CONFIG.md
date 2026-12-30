# Configuration reference

`config.example.yaml` holds only the settings you need to get going. Everything else has a default and is listed here. To change one, add it to your `config.yaml` under the section named in its heading, for example:

```yaml
bridge:
  backfill_default_count: 30

federation:
  max_backdate_days: 365
```

The bridge reads `config.yaml` once, at startup, so restart it after a change. The path is the first argument to `main.py`, else the `BRIDGE_CONFIG` environment variable, else `./config.yaml`.

## Contents

- [In the sample config](#in-the-sample-config)
- [`bridge`](#bridge)
  - [Access and networking](#access-and-networking)
    - [Internal base URL (`bridge.internal_base_url`)](#bridge-internal_base_url)
  - [Discovery](#discovery)
    - [Instance admin username (`bridge.instance_admin_username`)](#bridge-instance_admin_username)
  - [Rooms and knocking](#rooms-and-knocking)
    - [Remote User Room join rule (`bridge.ghost_room_join_rule`)](#bridge-ghost_room_join_rule)
    - [Profile Room join rule (`bridge.local_profile_room_join_rule`)](#bridge-local_profile_room_join_rule)
    - [Remote User Room invite level (`bridge.ghost_room_invite_level`)](#bridge-ghost_room_invite_level)
    - [Profile Room invite level (`bridge.profile_room_invite_level`)](#bridge-profile_room_invite_level)
    - [World-readable remote rooms (`bridge.world_readable_remote_rooms`)](#bridge-world_readable_remote_rooms)
    - [Accept federated knocks (`bridge.accept_federated_knocks`)](#bridge-accept_federated_knocks)
    - [Notifications room as DM (`bridge.notifications_room_as_dm`)](#bridge-notifications_room_as_dm)
    - [Default backfill count (`bridge.backfill_default_count`)](#bridge-backfill_default_count)
    - [Backstage space enabled (`bridge.backstage_space_enabled`)](#bridge-backstage_space_enabled)
    - [Widget requests per minute (`bridge.widget_requests_per_minute`)](#bridge-widget_requests_per_minute)
    - [Widget for other homeservers (`bridge.widget_other_homeservers`)](#bridge-widget_other_homeservers)
    - [Additional domains (`bridge.additional_domains`)](#bridge-additional_domains)
    - [Max instance sign-ins (`bridge.max_instance_logins`)](#bridge-max_instance_logins)
  - [Replies](#replies)
    - [Reply cross-posting (`bridge.reply_cross_post_mode`)](#bridge-reply_cross_post_mode)
  - [Posts and polls](#posts-and-polls)
    - [Poll duration (`bridge.poll_default_duration_days`)](#bridge-poll_default_duration_days)
    - [Video conversion max size (`bridge.video_conversion_max_mb`)](#bridge-video_conversion_max_mb)
    - [Posts from other apps (`bridge.posts_from_other_apps`)](#bridge-posts_from_other_apps)
    - [External post counts (`bridge.post_counts`)](#bridge-post_counts)
    - [Post counts refresh interval (`bridge.post_counts_refresh_seconds`)](#bridge-post_counts_refresh_seconds)
  - [Profile sync](#profile-sync)
    - [Profile sync interval (`bridge.profile_sync_interval_minutes`)](#bridge-profile_sync_interval_minutes)
  - [Third-party access](#third-party-access)
    - [Admins (`bridge.admins`)](#bridge-admins)
    - [Use Synapse Admin API (`bridge.use_synapse_admin_api`)](#bridge-use_synapse_admin_api)
    - [Third-party access (`bridge.third_party_access`)](#bridge-third_party_access)
  - [Admin-editable settings](#admin-editable-settings)
    - [Allow database setting overrides (`bridge.allow_db_setting_overrides`)](#bridge-allow_db_setting_overrides)
  - [MSC4501 and related proposals](#msc4501-and-related-proposals)
    - [Set MSC4501 relates_to (`bridge.set_msc4501_relates_to`)](#bridge-set_msc4501_relates_to)
    - [MSC4501 content_inline for reposts (`bridge.use_msc4501_content_inline`)](#bridge-use_msc4501_content_inline)
    - [Quote-post import policy (`bridge.quote_import_policy`)](#bridge-quote_import_policy)
    - [Repost reaction grace (`bridge.repost_reaction_grace_seconds`)](#bridge-repost_reaction_grace_seconds)
    - [MSC4501 post event type (`bridge.use_msc4501_post_event_type`)](#bridge-use_msc4501_post_event_type)
    - [MSC4144 per-message profiles (`bridge.msc4144_per_message_profiles`)](#bridge-msc4144_per_message_profiles)
    - [MSC4589 formatted displaynames (`bridge.use_msc4589_formatted_displayname`)](#bridge-use_msc4589_formatted_displayname)
    - [MSC4069 profile updates (`bridge.use_msc4069_inhibit_propagation`)](#bridge-use_msc4069_inhibit_propagation)
    - [MSC4501 profile room (`bridge.set_msc4501_profile_room`)](#bridge-set_msc4501_profile_room)
    - [MSC4607 profile connections (`bridge.msc4607_profile_connections`)](#bridge-msc4607_profile_connections)
    - [MSC4027 custom reactions (`bridge.msc4027_custom_reactions`)](#bridge-msc4027_custom_reactions)
  - [PeerTube video channels](#peertube-video-channels)
    - [Enable PeerTube channels (`bridge.peertube_channels_enabled`)](#bridge-peertube_channels_enabled)
    - [Followed video media mode (`bridge.follow_video_media_mode`)](#bridge-follow_video_media_mode)
    - [Max embedded video size (`bridge.follow_video_max_embed_mb`)](#bridge-follow_video_max_embed_mb)
  - [FEP-1b12 Groups](#fep-1b12-groups)
    - [Enable Groups (`bridge.groups_enabled`)](#bridge-groups_enabled)
  - [Multi-identity support](#multi-identity-support)
    - [Enable custom identities (`bridge.custom_identities_enabled`)](#bridge-custom_identities_enabled)
    - [Max identities per user (`bridge.max_identities_per_user`)](#bridge-max_identities_per_user)
    - [Reserved usernames (`bridge.reserved_usernames`)](#bridge-reserved_usernames)
    - [Default timeline domains (`bridge.default_timeline_domains`)](#bridge-default_timeline_domains)
  - [Multi-bridge rooms](#multi-bridge-rooms)
    - [Command prefix (`bridge.command_prefix`)](#bridge-command_prefix)
    - [Other bots' prefixes (`bridge.other_bot_prefixes`)](#bridge-other_bot_prefixes)
    - [Other bridges' users (`bridge.other_bridge_users`)](#bridge-other_bridge_users)
  - [Bot encryption](#bot-encryption)
    - [Bot encryption (`bridge.encryption`)](#bridge-encryption)
- [`synapse`](#synapse)
  - [Admin token (`synapse.admin_token`)](#synapse-admin_token)
- [`storage`](#storage)
  - [Storage backend (`storage.backend`)](#storage-backend)
  - [Postgres connection (`storage.postgres`)](#storage-postgres)
- [`federation`](#federation)
  - [Request timeout (`federation.request_timeout`)](#federation-request_timeout)
  - [Actor key cache TTL (`federation.actor_key_cache_ttl`)](#federation-actor_key_cache_ttl)
  - [Max clock skew (`federation.max_clock_skew`)](#federation-max_clock_skew)
  - [Max backdate days (`federation.max_backdate_days`)](#federation-max_backdate_days)
  - [Allow private addresses (`federation.allow_private_addresses`)](#federation-allow_private_addresses)
  - [Max media size (`federation.max_media_mb`)](#federation-max_media_mb)
- [`logging`](#logging)
  - [Log level (`logging.level`)](#logging-level)

---

## In the sample config

These are documented inline in `config.example.yaml` and only summarised here.

| Setting | Default | What it is |
|---|---|---|
| `bridge.domain` | required | Public domain used to mint ActivityPub actor IDs (`https://<domain>/actor/<user>`). |
| `bridge.public_base_url` | required | Base URL this bridge is publicly reachable at. |
| `bridge.listen_host` / `listen_port` | `127.0.0.1` / `8090` | Where the bridge's own HTTP server binds. |
| `synapse.base_url` | required | Homeserver Client-Server/Admin API, as reachable from the bridge. |
| `synapse.server_name` | required | The homeserver's `server_name`. |
| `synapse.admin_token` | required unless `use_synapse_admin_api` is off | Access token for an `admin: true` account. |
| `appservice.registration_path`, `id`, `hs_token`, `as_token` | required | AppService identity and its two secrets. |
| `appservice.user_prefix` | `ap_` | Username prefix of ghost users. Changing it later orphans existing ghosts and needs the registration file regenerated. |
| `appservice.bot_localpart` | `bridgebot` | The bot's username. |
| `appservice.bot_display_name` / `bot_avatar_mxc` | unset (not managed) | The bot's own profile. Also editable live, from the widget's Admin -> Settings page. |
| `appservice.other_bot_users` | `[]` | Sibling bridges' bots, by exact MXID (no patterns). They count as other bridges' users, and one a Profile Room's owner invites into a Profile Room this bridge runs is given the power to set the room's name, avatar, banner and topic (at most the bot's and the owner's own level). Also editable from the widget's Admin -> Settings page. |
| `storage.backend` | `sqlite` | `sqlite` or `postgresql`. See [`storage`](#storage). |
| `storage.data_dir` | `./data` | Where `bridge.db` (and its keys) is kept, for the `sqlite` backend. |
| `logging.level` | `ERROR` | Log level. |

---

## `bridge`

### Access and networking

<a id="bridge-internal_base_url"></a>

#### Internal base URL (`bridge.internal_base_url`)

**Default:** `http://<listen_host>:<listen_port>`

The address Synapse pushes AppService transactions to. Only set this if Synapse and the bridge are on different hosts (or separate Docker networks) and can't reach each other at the default directly; that traffic never needs to leave the host/trusted network otherwise.

---

### Discovery

<a id="bridge-instance_admin_username"></a>

#### Instance admin username (`bridge.instance_admin_username`)

**Default:** unset

Local username (not a full MXID) of an already-registered local actor to advertise as this instance's admin contact in the Mastodon-compatible `/api/v1/instance` document, which directory/crawler sites (fedidb.com, fedilist.com) read alongside NodeInfo. Leave unset to omit `contact_account` entirely.

---

### Rooms and knocking

<a id="bridge-ghost_room_join_rule"></a>

#### Remote User Room join rule (`bridge.ghost_room_join_rule`)

**Default:** `knock`. One of `knock`, `invite`, `public`.

Join rule for a new Remote User Room (a ghost's mirror of a remote fediverse account). `knock` lets anyone locked out (e.g. after a `;replace room`) ask their way back in without an admin.

---

<a id="bridge-local_profile_room_join_rule"></a>

#### Profile Room join rule (`bridge.local_profile_room_join_rule`)

**Default:** `knock`. Same values as above, but for a local user's own Profile Room.

---

<a id="bridge-ghost_room_invite_level"></a>

#### Remote User Room invite level (`bridge.ghost_room_invite_level`)

**Default:** `10`. A power level from `0` to `100`.

The power level a member needs to invite people into a Remote User Room (the room's `m.room.power_levels` `invite` level). `10` is what Haven shows as Trusted. New rooms (replacements included) get it at creation. An existing room the bridge made is brought in line in the background when someone's membership changes there, at most once every 6 hours per room; other levels in the room stay as they are. DM and Chat rooms are never changed.

---

<a id="bridge-profile_room_invite_level"></a>

#### Profile Room invite level (`bridge.profile_room_invite_level`)

**Default:** `10`. Same values and behaviour as above, for the Profile Rooms the bridge creates (`;create profile`, `;replace room`). The owner keeps their own level (99).

---

<a id="bridge-world_readable_remote_rooms"></a>

#### World-readable remote rooms (`bridge.world_readable_remote_rooms`)

**Default:** `false`

Whether a Remote User Room (including a followed PeerTube channel's) gets `history_visibility: world_readable`, letting anyone on this homeserver preview it without joining or knocking (e.g. to check a repost's `social.relates_to` against its real source). Independent of `ghost_room_join_rule` above, which still governs joining itself. Run `;refresh` in an existing room to re-sync it to a changed value.

---

<a id="bridge-accept_federated_knocks"></a>

#### Accept federated knocks (`bridge.accept_federated_knocks`)

**Default:** `false`

Whether a knock from a user on a DIFFERENT homeserver is auto-accepted the same as a local user's. Off by default: mirrored posts are public fediverse content, but who gets auto-admitted into this server's rooms is this server's call. A federated user can always be invited manually either way.

---

<a id="bridge-notifications_room_as_dm"></a>

#### Notifications room as DM (`bridge.notifications_room_as_dm`)

**Default:** `true`

Whether each user's Fediverse Notifications room is created as a direct message with the bot (a DM invite, so clients file it under people) or as an ordinary private room. Only rooms created after a change are affected; existing ones stay as they are, and `;replace` in one makes a new room the current way.

If the homeserver forces encryption on new DMs, a Notifications DM that comes out encrypted is left at once and an ordinary unencrypted room is made instead, since the bridge can't send encrypted messages unless [`bridge.encryption`](#bridge-encryption) is on.

---

<a id="bridge-backfill_default_count"></a>

#### Default backfill count (`bridge.backfill_default_count`)

**Default:** `15`

How many posts `;backfill` pulls with no explicit count given. A Matrix server admin can override this per-use with an explicit argument.

---

<a id="bridge-backstage_space_enabled"></a>

#### Backstage space enabled (`bridge.backstage_space_enabled`)

**Default:** `false`

Whether the bridge maintains a single shared "backstage" Matrix space that every ghost joins once, then points Remote User Room/Profile Room/Group room/Lemmy community room join rules at (`restricted`/`knock_restricted`) so ghosts can self-join those rooms instead of needing an invite every time. Rooms already created before this is turned on, and rooms the bridge doesn't fully control (e.g. linked in via `;link profile`/`;link community`/`;link group`), get upgraded lazily the first time a ghost would otherwise have been invited into them, in place of that invite, `adhoc_backfill_backstage_space.py` can also convert everything up front instead of waiting for that. DM, Chat, and Notification rooms are never touched by this, regardless of this setting. Each additional domain's own bot joins the space too (at startup, and when this is switched on), so it can join a room with a plain join when it invites its users there.

---

<a id="bridge-widget_requests_per_minute"></a>

#### Widget requests per minute (`bridge.widget_requests_per_minute`)

**Default:** `120`

Every feed page, search, thread and profile shown in the widget is fetched by the bridge. This is how many of those, plus imports, follows and backfills, one user's widget may ask for each minute. Past it the widget says to wait a minute. `0` means no limit. Home counts for more the more instances it merges.

---

<a id="bridge-widget_other_homeservers"></a>

#### Widget for other homeservers (`bridge.widget_other_homeservers`)

**Default:** `false`

Lets users of other homeservers sign in to the widget. Their homeserver is asked who they are (found by `.well-known`, an explicit port or port 8448; SRV records are not looked up). One [granted access](COMMANDS.md) uses it as that grant allows. Anyone else can only browse, and everything they see is loaded by their own browser from its source, not through this server.

---

<a id="bridge-additional_domains"></a>

#### Additional domains (`bridge.additional_domains`)

**Default:** none

A list of more domains this bridge serves, each at its own address (`public_base_url`, https and no path) and for the users of one homeserver (`matrix_server_name`, by default the same as `domain`). Those users' identities are `@name@<that domain>`, at `<public_base_url>/actor/<name>`, and names are separate per domain: `@alice@example.org` and `@alice@example.com` are two identities. Who may have one: users of a `matrix_server_name` that is another name of this same homeserver are local users (see `same_homeserver` below), and users of any other homeserver need a grant, which may also put their new identities on one of these domains (see [`;allow`](COMMANDS.md#allow-mxidhomeserverroom-value-fullshadowmatrix-only)). That address answers webfinger, nodeinfo, the shared inbox, media and its own actors' URLs, plus the widget; anything else there answers 404, and no actor is ever reachable under another domain's address. Point those paths at this bridge with the `Host` header kept. The bridge's Matrix side (bot, ghosts, rooms) stays as it is. Set in config.yaml only.

```yaml
  additional_domains:
    - domain: example.com
      public_base_url: https://example.com
      # Optional: the domain's own bot (see below).
      as_token: "replace_me"
      hs_token: "replace_me"
      # Optional: another name of this same homeserver (see below).
      same_homeserver: true
```

`as_token` and `hs_token` (both or neither) give the domain a bot of its own: the bridge's bot localpart on `matrix_server_name` (e.g. `@bridgebot:example.com`), from a second appservice registration (see [INSTALL.md](INSTALL.md#additional-domain-bots)). That bot is the one the domain's users start a DM with and get their welcome from, it owns their Notifications room, and it answers commands in the rooms it is in. Its users are that server's users plus users of other homeservers whose grant puts their identities on this domain (while that grant is full or shadow, not banned). A room it is invited to by one of its users becomes its room unless the primary bot is in it too; an invite from the bridge itself (the primary bot or a ghost) is joined quietly; invites from anyone else are declined. It also runs every room that is one of its users' own, and the primary bot is not in them: the rooms they make for themselves (Profile Rooms from `;create profile` or `;replace`, and the rooms of channels, communities and groups they create), a room they turn into their Profile Room with the widget's Create Profile (the widget invites this bot), their Fediverse space, and the bot's place in their DM and Chat rooms (the ghost still makes those). Ghosts stay on the primary server name. Remote User Rooms and other shared rooms stay with the primary bot, but the domain bot is the one that invites its users into them: it joins such a room (through the backstage space when it can, see [`bridge.backstage_space_enabled`](#bridge-backstage_space_enabled)), gets the room's invite level if it has less, invites, and stays in the room as a helper only. Ghost DM and Chat rooms are still invited to by their ghost. Notifications rooms and other rooms made before the bot was set up stay the primary bot's.

`same_homeserver` says `matrix_server_name` is another name of the bridge's own homeserver (one homeserver serving several server names), so its users are local users exactly like the primary server's: no grant needed, and their identities get their plain name on this domain. It defaults to true for an entry with `as_token`/`hs_token` and false otherwise; set it to false for a separate homeserver whose users should stay third parties.

---

<a id="bridge-max_instance_logins"></a>

#### Max instance sign-ins (`bridge.max_instance_logins`)

**Default:** `10`

How many instances one user may stay signed in to in the widget. The bridge keeps an access token for each.

---

### Replies

<a id="bridge-reply_cross_post_mode"></a>

#### Reply cross-posting (`bridge.reply_cross_post_mode`)

**Default:** `followed`. One of `off`, `followed`, `always`.

Whether a remote actor's reply into a conversation that's ALREADY tracked here also gets an annotated "⤵️ Reply to X's post" copy posted into THEIR OWN Remote User Room, not just threaded into the parent post's own room:

- `off`: never.
- `followed` (default): only if the replier already has a Remote User Room here (i.e. is already followed/known); never provisions a new room/ghost just for this echo.
- `always`: echo regardless, provisioning a Remote User Room/ghost for the replier on demand if they don't have one yet. Can mint a room for every chatty remote account that ever replies to anything tracked here, followed or not, so weigh that before turning this on.

A reply whose conversation root had to be freshly imported here for the first time always gets this echo, regardless of this setting. That's a separate, long-standing fallback (predating this setting) that keeps a reply visible in the replier's own room the way it used to appear before threading existed for that case.

---

### Posts and polls

<a id="bridge-poll_default_duration_days"></a>

#### Poll duration (`bridge.poll_default_duration_days`)

**Default:** `7`

Matrix polls have no expiry; Mastodon-family servers refuse a poll with none. This many days after creation is sent as the poll's `endTime` instead.

<a id="bridge-video_conversion_max_mb"></a>

#### Video conversion max size (`bridge.video_conversion_max_mb`)

**Default:** `10`

A video posted in a format fediverse servers can't play (anything but MP4 and WebM, such as a QuickTime `.mov`) is converted to MP4 with ffmpeg before it's published, when it's no larger than this many MB. A larger one, or one that can't be converted, goes out as it is, and the bot says in the post's thread that people there may not be able to watch it. `0` (or empty) turns conversion off. With [`encrypted_media.bridges`](#encrypted_media) set, the listed bridges share one converted copy, taking turns in the same order.

<a id="bridge-posts_from_other_apps"></a>

#### Posts from other apps (`bridge.posts_from_other_apps`)

**Default:** `true`

Publish a post its owner made in another network's app, shown in their Profile Room by another bridge's bot with the `software.haven.posted_elsewhere` marker, here too, as if posted from Matrix. Only a bot listed by exact MXID in [`appservice.other_bot_users`](#in-the-sample-config) counts (never a pattern in `bridge.other_bridge_users`, a ghost or an ordinary user), the marker and the message's MSC4144 per-message profile must both name the room's owner, and only new posts and replies in the owner's own Profile Room count, never edits or redactions.

<a id="bridge-post_counts"></a>

#### External post counts (`bridge.post_counts`)

**Default:** `true`

A mirrored post's Matrix reactions only show what Matrix users did. With this on, the bridge also keeps the like, repost, reply, quote and emoji reaction counts the post's own server reports, in a hidden `software.haven.post_counts` event the bot sends with an `m.reference` relation to the mirrored post; the newest one is current. They're fetched when a post is imported (not when a new post arrives live, which has nothing to count yet) and again when someone here likes, reacts to, reposts or replies to it. The numbers are net of what the post's Matrix reactions already show (a local user's 👍, 🔁, emoji or repost the bridge sent out, and reactions a ghost mirrored in), and the event's `matrix_excluded` lists which ones, so a client shows Matrix's count plus this one. Nothing is stored while a post has no counts, or when they haven't changed. They come from the server's Mastodon API (with Pleroma and Akkoma emoji reactions) or Misskey API, otherwise the counts on the post itself; a custom emoji's image is copied to the homeserver. Turn it off to fetch and store nothing.

<a id="bridge-post_counts_refresh_seconds"></a>

#### Post counts refresh interval (`bridge.post_counts_refresh_seconds`)

**Default:** `300`

The least time between two refreshes of one post's counts. An interaction inside it is picked up by one refresh once it has passed.

---

### Profile sync

<a id="bridge-profile_sync_interval_minutes"></a>

#### Profile sync interval (`bridge.profile_sync_interval_minutes`)

**Default:** `20`

How often Profile Rooms with profile sync on ([`;sync profile`](COMMANDS.md#sync-profile-onoff)) are checked against their owner's global Matrix profile. A change of name or avatar is usually caught sooner, from the owner's own member event; this poll is what catches a banner change. `0` turns the poll off.

---

### Third-party access

<a id="bridge-admins"></a>

#### Admins (`bridge.admins`)

**Default:** `[]`

Matrix user IDs treated as bridge admins regardless of real Synapse server-admin status. Always additive: a real Synapse admin not listed here still gets admin rights too, as long as `use_synapse_admin_api` is on.

```yaml
bridge:
  admins:
    - "@you:example.org"
```

---

<a id="bridge-use_synapse_admin_api"></a>

#### Use Synapse Admin API (`bridge.use_synapse_admin_api`)

**Default:** `true`

Whether the bridge is allowed to call Synapse's own Admin API, for checking whether another user is a server admin and for a couple of admin-only room sweeps. Turn this off to run against a homeserver that doesn't have (or won't grant) Synapse's Admin API. EXPERIMENTAL, only ever tested against Synapse itself.

Turning it off means admin status relies entirely on [`bridge.admins`](#bridge-admins) above (give it real entries, or nobody gets those commands), and `synapse.admin_token` is no longer required. Spot-test every admin-gated command and watch the bridge's logs after turning this off, rather than assuming it behaves the same as the Synapse-backed path.

---

<a id="bridge-third_party_access"></a>

#### Third-party access (`bridge.third_party_access`)

**Default:** `true`.

Master on/off switch for letting ANY user on a different Matrix homeserver interact with this bridge at all. Turning this off never deletes anything -- a third party already allowed, or already holding an AP identity, just has every outbound action (posts, commands, `;follow`) rejected with a notice that third-party access is currently disabled, until this flips back on.

Who specifically is allowed, and whether they get `full` (self-service `;create profile`/`;link profile`, their own Profile Room, DM, Chat), `shadow` (an auto-minted AP identity that always mirrors their live Matrix display name/avatar, no self-service profile commands) or `matrix-only` (they can join the bridge's rooms, but get no identity and nothing they do is bridged) access, is a per-user/per-homeserver/per-room grant via the `;allow`/`;disallow`/`;allowed` commands (see [COMMANDS.md](COMMANDS.md#allow-mxidhomeserverroom-value-fullshadowmatrix-only)), not a config setting, this switch only gates whether those grants mean anything right now.

```yaml
bridge:
  third_party_access: true
```

**Upgrading from the old `bridge.third_party_access_mode` setting**: that single deployment-wide `follow_only`/`full` switch has been replaced by this on/off toggle plus the per-grant tiers above. On first startup after upgrading, the bridge reads your old `third_party_access_mode` value (if your `config.yaml` still has it) exactly once, to decide whether your existing `;allow`-granted users/homeservers should default to `full` or `shadow` under the new scheme -- nothing about an already-provisioned identity is deleted or reassigned by the upgrade itself. You can remove the old key from `config.yaml` once you've confirmed `;allowed` shows the tiers you expect.

---

### Admin-editable settings

<a id="bridge-allow_db_setting_overrides"></a>

#### Allow database setting overrides (`bridge.allow_db_setting_overrides`)

**Default:** `true`

Most settings in this file can also be set from the widget's Admin → Settings page instead, with a database value always taking priority over whatever's in `config.yaml` while it exists. Set this to `false` to disable that entirely and lock the deployment to `config.yaml` only -- the Settings page still shows every setting and its current value for documentation, but every control is disabled, and any override already stored in the database is left untouched (not deleted) and simply ignored until this is turned back on.

```yaml
bridge:
  allow_db_setting_overrides: false
```

A handful of settings (this one, [`bridge.admins`](#bridge-admins), [`bridge.use_synapse_admin_api`](#bridge-use_synapse_admin_api), connection/topology settings, and secrets like the connection/signing tokens) are always `config.yaml`-only and never show up as editable on the Settings page, regardless of this switch -- see that page's own documentation for the full list and why.

---

### MSC4501 and related proposals

Behaviour each of these controls is described throughout [FEATURES.md](FEATURES.md); there's no single dedicated section, since MSC4501 touches most of what's bridged.

<a id="bridge-set_msc4501_relates_to"></a>

#### Set MSC4501 relates_to (`bridge.set_msc4501_relates_to`)

**Default:** `true`

Set `org.matrix.msc4501.social.relates_to` on every mirrored repost, quote-post, and cross-posted reply echo. Purely additive on an ordinary message; a client that's never heard of MSC4501 just ignores the extra field.

---

<a id="bridge-use_msc4501_content_inline"></a>

#### MSC4501 content_inline for reposts (`bridge.use_msc4501_content_inline`)

**Default:** `true`

For a mirrored repost specifically: assert `content_inline` (the event's own content already *is* the reposted post's content) instead of duplicating that content a second time into `relates_to.content`. Turn off for a client that doesn't handle `content_inline` yet.

---

<a id="bridge-quote_import_policy"></a>

#### Quote-post import policy (`bridge.quote_import_policy`)

**Default:** `known`. One of `known`, `always`, `never`.

Whether an untracked quote-post's TARGET gets imported into its own Remote User Room (needed for `relates_to` to populate on it at all):

- `known`: only if the quoted author already has a Remote User Room for some other reason.
- `always`: import unconditionally.
- `never`: read-only preview only, `relates_to` stays unset.

A quote is often adversarial ("quote-dunking"), so `always` means provisioning a room for a total stranger purely because someone followed here quoted them.

---

<a id="bridge-repost_reaction_grace_seconds"></a>

#### Repost reaction grace (`bridge.repost_reaction_grace_seconds`)

**Default:** `3`. Between `0` and `10`.

An MSC4501 client reposting or quoting a post sends two events: a 🔁 reaction on the original and a repost or quote record in your Profile Room. A 🔁 reaction's repost waits this many seconds and goes out only if no record for the same post arrived meanwhile, so the act is published once: a plain repost as one boost, a quote as the quote alone. A plain repost record waits just as long for its 🔁 reaction, and is boosted without one if none arrives (a client can't react in a room you haven't joined). `0` publishes a 🔁 reaction's repost at once, as clients without MSC4501 expect.

---

<a id="bridge-use_msc4501_post_event_type"></a>

#### MSC4501 post event type (`bridge.use_msc4501_post_event_type`)

**Default:** `false`

Mirror a remote account's posts using `org.matrix.msc4501.social.post` as the event TYPE, instead of `m.room.message`. **Not recommended** until Phase 2 of MSC4501's own rollout plan: unlike the additive fields above, a client that's never heard of MSC4501 won't render the event at all.

---

<a id="bridge-msc4144_per_message_profiles"></a>

#### MSC4144 per-message profiles (`bridge.msc4144_per_message_profiles`)

**Default:** `true`

Adds an MSC4144 per-message profile (id/displayname/avatar_url from the user's Profile Room) to a bridge-sent message acting on their behalf, like the repost card, so it visually reads as their own action. Ignored by clients that don't know MSC4144.

---

<a id="bridge-use_msc4589_formatted_displayname"></a>

#### MSC4589 formatted displaynames (`bridge.use_msc4589_formatted_displayname`)

**Default:** `false`

Set `org.matrix.msc4589.formatted_displayname` (still a draft MSC) on a ghost whose fediverse name has a `:shortcode:` custom emoji with a matching image, so a compliant client can render it inline instead of the literal text. The plain `displayname` keeps that literal text either way. The same setting gives a profile room named after its owner (a Remote User Room, or a local user's Profile Room) the matching formatted room name, `org.matrix.msc4591.formatted_name` in `m.room.name` (draft MSC4591), so the displayname and the room name are formatted together or not at all. It also shows an author's formatted name, custom emoji as images, in the header line of the bridge's reposts, quotes and replies, and in the bot's notifications, when it reads as their plain name. A Remote User Room's topic, the account's bio, also gets an HTML version (`m.topic`, Matrix 1.15) with its custom emoji as images; clients without HTML topics show the plain one, and `;refresh` brings an existing room's topic up to date. Off by default since no client supports this MSC yet, and setting it costs an extra write per room the ghost is in.

On Synapse, also turn on [`use_msc4069_inhibit_propagation`](#bridge-use_msc4069_inhibit_propagation) and the homeserver setting it needs. Without them, every name or avatar change of a ghost with a formatted displayname shows as two events in each of its rooms, the second one "made no changes".

---

<a id="bridge-use_msc4069_inhibit_propagation"></a>

#### MSC4069 profile updates (`bridge.use_msc4069_inhibit_propagation`)

**Default:** `false`

Change a ghost's profile with one member event per room, by asking the homeserver not to copy some of the writes into its rooms (draft MSC4069). Without it, a new name and avatar together can show as two events, and any change to a ghost with a formatted displayname (`use_msc4589_formatted_displayname`) takes a second event that clients show as "made no changes", putting back the formatted name the homeserver's copy drops. Needs `experimental_features.msc4069_profile_inhibit_propagation: true` in Synapse's `homeserver.yaml`; a homeserver without it ignores the request, and nothing changes.

---

<a id="bridge-set_msc4501_profile_room"></a>

#### MSC4501 profile room (`bridge.set_msc4501_profile_room`)

**Default:** `false`

Set `org.matrix.msc4501.social.profile_room` (MSC4133 Extensible Profiles) on every ghost, pointing at its room. Needs `experimental_features.msc4133_enabled: true` in Synapse's `homeserver.yaml` first (off even there by default). Leave this off until that's done, or every ghost registration eats a guaranteed-failing request. An admin can force an existing ghost's field into line via `;refresh`.

---

<a id="bridge-msc4607_profile_connections"></a>

#### MSC4607 profile connections (`bridge.msc4607_profile_connections`)

**Default:** `false`

List each ghost's ActivityPub account on its Matrix profile as an MSC4462 connection (`fyi.cisnt.connections`) with the MSC4607 keys: `description` "Fediverse", `uri` its profile page, `org.matrix.msc4607.platform` `activitypub`, `org.matrix.msc4607.icon` the bot avatar (`appservice.bot_avatar_mxc`) and `org.matrix.msc4607.value` its handle (e.g. `@alice@example.org`). The bot also sends the same list as `software.haven.verified_connection` state (state key: the platform, `activitypub`, so each bridge sharing a room has its own; content `{"user_id": <the ghost>, ...}` with the connection's own keys beside it) in the ghost's room, so a client can trust it as checked by the bridge. Needs MSC4133 on the homeserver, as above. Never set on a local user's own account, and turning it off clears nothing. It is set when a ghost's room is made, never in the background: a ghost from before the setting was turned on gets it when an admin runs `;refresh` on it.

This replaces `bridge.msc4503_external_handle`, which is gone: the bridge no longer writes MSC4503 `org.matrix.msc4503.external_handle`, but leaves what it wrote before in place, and an old value in config.yaml is ignored.

---

<a id="bridge-msc4027_custom_reactions"></a>

#### MSC4027 custom reactions (`bridge.msc4027_custom_reactions`)

**Default:** `false`

Mirror an inbound custom-emoji reaction as a real MSC4027 custom-image reaction instead of plain `:shortcode:` text. Off by default: unlike the additive fields above, this replaces the one field every client renders, so a client that's never heard of MSC4027 shows the raw `mxc://...` string instead of the shortcode text it showed before. Only turn this on once you know your users' clients support it. Reacting with a custom image FROM Matrix always federates out as a custom-emoji reaction regardless of this setting.

---

### PeerTube video channels

<a id="bridge-peertube_channels_enabled"></a>

#### Enable PeerTube channels (`bridge.peertube_channels_enabled`)

**Default:** `false`

Whether a Matrix room can become a real, federating PeerTube-compatible video channel (`;create channel`, `;publish`, and friends; see [FEATURES.md](FEATURES.md#peertube-video-channels-publishing-and-following)). Off by default: a real behavior change, not a safely-ignorable additive field. Every remote view/scrub of a hosted video streams through this bridge's own media proxy with no caching layer, a much heavier bandwidth pattern per view than the images that proxy already serves, so weigh that cost for your own deployment before turning this on.

---

<a id="bridge-follow_video_media_mode"></a>

#### Followed video media mode (`bridge.follow_video_media_mode`)

**Default:** `link`. One of `link`, `embed`.

How a followed PeerTube channel/account's videos show up as posts. `link` always shows a text/thumbnail card linking back to the original instance, never downloading the video. `embed` tries to download and re-host the video natively, falling back to a `link`-style card when the file is bigger than `follow_video_max_embed_mb` below. Defaults to `link` for the same bandwidth/storage reasoning as `peertube_channels_enabled` above.

---

<a id="bridge-follow_video_max_embed_mb"></a>

#### Max embedded video size (`bridge.follow_video_max_embed_mb`)

**Default:** `100`

Only consulted in `embed` mode, checked against the video's own declared file size before ever starting a download.

---

### FEP-1b12 Groups

<a id="bridge-groups_enabled"></a>

#### Enable Groups (`bridge.groups_enabled`)

**Default:** `false`

Whether FEP-1b12 Groups are enabled: hosting your own (`;create group`, `;link group`) AND following/mirroring a remote one (e.g. Mitra, Friendica, Hubzilla -- NOT a Lemmy community or PeerTube channel, which are mirrored separately) both share this one flag; see [FEATURES.md](FEATURES.md#groups-fep-1b12). A Group is a flat chat room, unlike a Lemmy community's forum shape. Off by default, same "real behavior change" reasoning as every other hosting/mirroring flag here: this bridge becomes a real fan-out point for the room, in either direction.

---

### Multi-identity support

<a id="bridge-custom_identities_enabled"></a>

#### Enable custom identities (`bridge.custom_identities_enabled`)

**Default:** `false`

Whether a Matrix user may own more than one ActivityPub identity, and pick a custom id for one instead of always being stuck with their Matrix localpart (`;create profile <id>`, `;id`, and friends; see [FEATURES.md](FEATURES.md)). Off by default: with this off, the bridge behaves exactly as it always has -- one identity per Matrix user, username always equal to the localpart, no selection/switching commands exposed at all.

---

<a id="bridge-max_identities_per_user"></a>

#### Max identities per user (`bridge.max_identities_per_user`)

**Default:** `5`

Per-user cap on how many ActivityPub identities they may create once [`bridge.custom_identities_enabled`](#bridge-custom_identities_enabled) is on. A bridge admin (see [`bridge.admins`](#bridge-admins) / [`bridge.use_synapse_admin_api`](#bridge-use_synapse_admin_api)) is never subject to this cap.

---

<a id="bridge-reserved_usernames"></a>

#### Reserved usernames (`bridge.reserved_usernames`)

**Default:** `["admin", "administrator", "root", "support", "staff", "moderator", "mod", "help", "security", "abuse", "webmaster", "postmaster", "system", "official", "contact", "noreply", "no-reply", "owner"]`

Usernames (matched case-insensitively) nobody may claim for a new identity's custom id, a PeerTube channel, or a Lemmy community -- they share one global username namespace, served at the same `/actor/{username}` URL shape. Guards against a fediverse handle like `admin@yourdomain` reading as this instance's own staff, regardless of whether anyone has actually registered a same-named Matrix account. Set to `[]` to disable this list entirely.

This is separate from, and in addition to, an always-on check (not configurable) blocking a username that already belongs to a real Matrix user's own localpart on this homeserver. The one exception is a user claiming their own localpart as their own identity's username, which is always allowed. On an additional domain the check is against that domain's `matrix_server_name`, and the exception only covers that server's own user of that name, never a same-named user of another homeserver.

---

<a id="bridge-default_timeline_domains"></a>

#### Default timeline domains (`bridge.default_timeline_domains`)

**Default:** `[]` (falls back to just this bridge's own domain)

Instance domain(s) whose "whole known network" (federated) timeline the widget's Home tab shows by default -- a single popular instance, or several merged together by recency. Supports two unrelated families of software: Mastodon-API-compatible (Mastodon, Pleroma/Akkoma, GoToSocial, and Sharkey) and native Misskey-API (Misskey, Calckey, Firefish, Iceshrimp). A bare ActivityPub server (including another install of this bridge), Lemmy, or PeerTube has no site-wide timeline to browse at all, and is silently skipped.

---

### Multi-bridge rooms

Settings for sharing a Matrix room with other bots/bridges -- e.g. a room that's simultaneously an ActivityPub, Bluesky (atproto), and Nostr identity, each bridged separately into the same room. See [FEATURES.md](FEATURES.md) for the full picture of what's safe to share and what isn't.

<a id="bridge-command_prefix"></a>

#### Command prefix (`bridge.command_prefix`)

**Default:** `;`

The character(s) that start a bot command (`;follow ...`, `;help`, and so on). Change this if `;` collides with another bot/bridge sharing the same room -- e.g. set it to something that bot doesn't also use. Must not be empty.

---

<a id="bridge-other_bot_prefixes"></a>

#### Other bots' prefixes (`bridge.other_bot_prefixes`)

**Default:** `[]` (empty)

Other bots'/bridges' own command prefixes (e.g. `["!", "nostr:"]`), for a room shared with other bridges or Matrix bots -- entries come in two shapes, matched differently:

- A short/punctuation-style prefix (`!`, `]`, `nostr:`, ...) matches only at the very start of a message's first line, same as this bridge's own `;` prefix -- not matched anywhere in the message, since a common character like `!` would otherwise show up in ordinary prose by coincidence and silently swallow real posts. It must be followed by a space, the end of the line, or a lowercase command word that itself ends there (`]republish`, `[posters add ...`), so a post opening with a bracketed tag like `[FREE] song` still goes out.
- A full Matrix ID (e.g. `@bluesky:yourdomain`, `@fediverse:yourdomain` -- that bridge's own bot) is treated as a real mention of that bot: a proper intentional mention (most clients' own plain-text fallback for a mention pill is the mentioned user's display name, not their raw mxid, so this is the only reliable signal for an actual pill) OR the literal mxid typed anywhere in the message. Matched ANYWHERE, not just the start, since a full mxid is specific enough that it won't appear in ordinary prose by coincidence.

Either way, a matching message is never federated out by this bridge as an ordinary post, even though (correctly) it's also never treated as addressed to THIS bridge's own bot -- no reply is sent, and no attempt is made to parse it as one of this bridge's own commands. Without this, a command meant for a different bridge would fall straight through this bridge's own "not one of my commands" check and get posted to the fediverse as if it were ordinary content, since this bridge has no way to otherwise recognize another bot's own keyword vocabulary or mention conventions. Leave empty if this room isn't shared with anything else.

---

<a id="bridge-other_bridge_users"></a>

#### Other bridges' users (`bridge.other_bridge_users`)

**Default:** `[]` (empty)

Regex patterns matching OTHER bridges' own ghost/bot mxid namespaces sharing a room with this one -- e.g. `@bsky_.*:yourdomain` for a Bluesky bridge's ghosts, `@nostr:yourdomain` for its bot. Each pattern is matched against the WHOLE mxid (a full match, not a search), so write a pattern that describes the entire string, not just part of it.

This is a different problem from [`bridge.other_bot_prefixes`](#bridge-other_bot_prefixes) above: that one recognizes another bridge's *commands* so they aren't federated as posts; this one recognizes another bridge's *ghosts* (puppet accounts for remote users, not real humans) so a message/reaction/vote/membership-event from one of them is never mistaken for "a genuine local Matrix user who just hasn't linked a profile yet." Without this, every post, reaction, or vote a sibling bridge mirrors into a shared room would make this bridge try to resolve a linked profile for that ghost, fail, and send a "link a profile first" notice into the room -- which that ghost obviously can never act on, repeated on every single message. Leave empty if this room isn't shared with anything else. Matches the same convention already used for this by the sibling Bluesky/Nostr bridges sharing the same homeserver, for exactly the same reason.

---

### Bot encryption

<a id="bridge-encryption"></a>

#### Bot encryption (`bridge.encryption`)

**Default:** off

Lets the bridge bot read commands sent to it in encrypted rooms and DMs and answer them encrypted, and post into encrypted rooms it serves, such as a Notifications room on a homeserver that forces encryption. Only the bot gets a device: ghosts don't, and nothing is ever bridged out of an encrypted room (a decrypted message only counts as a command or a "confirm" reply).

```yaml
bridge:
  encryption:
    enabled: true
    pickle_key: "<a long random string>"
    device_display_name: "Fediverse bridge"
```

- `enabled`: turns it on. Needs the Postgres storage backend (with SQLite the bridge refuses to start) and the homeserver setup in [INSTALL.md](INSTALL.md#bot-encryption).
- `pickle_key`: required when enabled. Encrypts the bot's keys in the database and derives its cross-signing keys, so never change it once set. `config.yaml` only, never shown.
- `device_display_name`: the name of the bot's device as other users see it. Default: the bot's display name.

The bot's keys live in the bridge's own database, in tables named `crypto_*` and `mx_*`. Additional domain bots don't get a device, so they still can't use encrypted rooms. If encryption can't start (for example the homeserver lacks the setup), the bridge logs an error and runs without it.

---

## `synapse`

<a id="synapse-admin_token"></a>

#### Admin token (`synapse.admin_token`)

**Default:** unset

Access token for an account with `admin: true`, used for Synapse's Admin API. Required unless [`bridge.use_synapse_admin_api`](#bridge-use_synapse_admin_api) is turned off.

---

## `storage`

Bookkeeping (linked identities and their keys, follow relationships, ghost profiles, the Matrix-event/ActivityPub-object map, and room-history tables used for knock/backfill/outbox continuity after a `;replace room`) is kept in one of two places. Same schema and content either way; no post content or media is stored in either.

<a id="storage-backend"></a>

#### Storage backend (`storage.backend`)

**Default:** `sqlite`. One of `sqlite`, `postgresql`.

- `sqlite`: a single file, `bridge.db`, under `storage.data_dir`. Nothing to set up.
- `postgresql`: the Postgres server described by `storage.postgres` below. Useful if you already run Postgres for something else, such as your homeserver.

Switching backends on an existing deployment starts that backend's storage empty; there is no automatic migration between them.

---

<a id="storage-postgres"></a>

#### Postgres connection (`storage.postgres`)

Only read when the backend is `postgresql`. Either give a full connection string, or the separate fields; `dsn` wins if both are present.

```yaml
storage:
  backend: postgresql
  postgres:
    # dsn: "postgresql://matrix_appservice_activitypub:replace_me@localhost:5432/matrix_appservice_activitypub"
    host: localhost
    port: 5432
    database: matrix_appservice_activitypub
    user: matrix_appservice_activitypub
    password: "replace_me"
    min_pool_size: 1
    max_pool_size: 10
```

| Setting | Default |
|---|---|
| `storage.postgres.dsn` | unset |
| `storage.postgres.host` | `localhost` |
| `storage.postgres.port` | `5432` |
| `storage.postgres.database` | `matrix_appservice_activitypub` |
| `storage.postgres.user` | `matrix_appservice_activitypub` |
| `storage.postgres.password` | unset |
| `storage.postgres.min_pool_size` | `1` |
| `storage.postgres.max_pool_size` | `10` |

Create the role and an empty database first; the bridge creates its own tables on startup:

```sh
sudo -u postgres createuser --pwprompt matrix_appservice_activitypub
sudo -u postgres createdb --owner matrix_appservice_activitypub matrix_appservice_activitypub
```

---

## `federation`

<a id="federation-request_timeout"></a>

#### Request timeout (`federation.request_timeout`)

**Default:** `15` (seconds)

Timeout for outgoing ActivityPub HTTP requests: inbox delivery, actor/webfinger lookups. A delivery that times out is tried again later, for up to 3 days.

---

<a id="federation-actor_key_cache_ttl"></a>

#### Actor key cache TTL (`federation.actor_key_cache_ttl`)

**Default:** `3600` (seconds)

How long a fetched remote actor's public key is cached before being re-fetched.

---

<a id="federation-max_clock_skew"></a>

#### Max clock skew (`federation.max_clock_skew`)

**Default:** `3600` (seconds)

Maximum allowed clock skew between the `Date` header on an incoming signed request and local time, before the signature is rejected.

---

<a id="federation-max_backdate_days"></a>

#### Max backdate days (`federation.max_backdate_days`)

**Default:** `730`

A mirrored post's Matrix event shows the real ActivityPub `published` time, trusted up to this many days in the past before falling back to "now" instead. This exists mainly as a safety margin against Synapse's own `retention.default_policy.max_lifetime`, if configured: a custom `origin_server_ts` older than that policy's `max_lifetime` is silently accepted (a real event ID, 200 OK) but never actually reachable afterwards, a silent post-drop that's worse than just showing "now". There's no API to discover a homeserver's own retention policy, so set this by hand, comfortably below it, if one is configured. Leave it generous (or raise it) if the homeserver has no retention policy limiting history at all.

---

<a id="federation-allow_private_addresses"></a>

#### Allow private addresses (`federation.allow_private_addresses`)

**Default:** `false`

Let the bridge's outgoing requests reach private, loopback and link-local addresses. Off, they are refused, since remote servers and users choose most of the URLs the bridge fetches. The bridge's own domain and its connections to the homeserver and database are never affected. Turn it on only for local development, or to federate with servers on a private network. If the environment sets a proxy (`HTTPS_PROXY` and so on), the proxy has to do this instead.

---

<a id="federation-max_media_mb"></a>

#### Max media size (`federation.max_media_mb`)

**Default:** `200`

The largest image, video or other file the bridge downloads from another server, in MB. Anything bigger is left out, as if it could not be reached. There is no use in this being above what your homeserver accepts as an upload. Documents (posts, profiles, web pages) are limited to 10 MB.

---

## `encrypted_media`

An image or video forwarded out of an end-to-end encrypted room keeps its file encrypted, with the key in the message. Federating it needs a decrypted copy on the homeserver, so the bot asks the sender first: reply "confirm", or react 👍 (any skin tone). React 🔓 instead and you are never asked again (the [`auto_decrypt_media`](COMMANDS.md#set) preference). In a Group or community this bridge hosts nobody is asked: the copy is made in the background and the message goes out, with a notice only if that fails. matrix-appservice-nostr and matrix-appservice-atproto do the same, and on one server they can share it, so the sender is asked once and the file is decrypted once (see `bridge/shared_encrypted_media.py`).

| Key | Default | Meaning |
|---|---|---|
| `bridges` | `[]` | The bot MXIDs of this server's bridges that share one decrypted copy, this one included, in the order they ask. The first asks straight away; each later one waits its turn and asks only if no bridge before it did. The bridge that asked announces its copy in the room (a hidden `software.haven.decrypted_media` event), and the others check it is exactly the sender's file before using it. Empty: this bridge asks on its own, as before. Give every listed bridge the same list. |
| `wait_seconds` | `5` | How long each bridge waits after the one before it, before asking itself. |

The same list and wait also share converted videos ([`bridge.video_conversion_max_mb`](#bridge-video_conversion_max_mb)): the first bridge that needs a video converted says so with a hidden `software.haven.converted_video` event, converts it, and announces the MP4; the others use that copy instead of converting again.

## `logging`

<a id="logging-level"></a>

#### Log level (`logging.level`)

**Default:** `ERROR`

Standard Python logging level name (`ERROR`, `WARNING`, `INFO`, `DEBUG`, ...). `ERROR` keeps the service journal quiet in normal operation; switch to `INFO` temporarily while actively investigating an issue, then switch back.
