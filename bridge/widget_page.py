"""The widget's page (``GET /widget``): one HTML document, whose CSS and
script are served as files of their own by ``bridge.widget``.

Its shell, components, styles and helpers are ``bridge.widget_ui``, the
same files as in the sibling bridges, so the three widgets look and behave
alike; only the accent color (green here) and the sections that depend on
the network differ. It imports only the standard library, so that
``bridge.widget_export`` runs without the bridge's dependencies.
"""

from pathlib import Path

from bridge.widget_ui import Page, build_page

PAGE = Page(build_page(r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Fediverse</title>
<link rel="icon" href="/widget/icon">
<style>
/*UI_CSS*/
  /* ActivityPub: Haven's green. */
  :root { --accent: #007a61; --accent-hover: #006b52; --accent-pressed: #005c45; --accent-subtle: #e3f7ed; --accent-line: #98e1c1; }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) { --accent: #129a78; --accent-hover: #17ac84; --accent-pressed: #1fc090; --accent-subtle: #002e1b; --accent-line: #003d29; }
  }
  :root[data-theme="dark"] { --accent: #129a78; --accent-hover: #17ac84; --accent-pressed: #1fc090; --accent-subtle: #002e1b; --accent-line: #003d29; }

  /* -- PeerTube video tiles -- */
  .video-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: 16px; }
  .video-tile { border: 1px solid var(--line); border-radius: 12px; overflow: hidden; display: flex; flex-direction: column; }
  .video-tile-thumb { position: relative; aspect-ratio: 16/9; background: var(--line); color: var(--text-3); display: flex; align-items: center; justify-content: center; }
  .video-tile-thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .video-tile-thumb > .icon { width: 32px; height: 32px; }
  .video-tile-badge { position: absolute; top: 8px; right: 8px; background: rgba(0,0,0,.65); color: #fff; font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: 999px; }
  .video-tile-info { padding: 12px; display: flex; flex-direction: column; gap: 4px; flex: 1; }
  .video-tile-info .name { font-weight: 600; overflow-wrap: anywhere; }
  .video-tile-info .meta { font-size: 13px; color: var(--text-2); }
  .video-tile-info a { font-size: 13px; }
  .video-tile-info .row { margin: auto 0 0; padding-top: 8px; }
</style>
</head>
<body>
  <div id="shell">
    <nav id="sidebar"><div id="sidebar-nav"></div></nav>
    <main id="content"><div id="app"></div></main>
  </div>
  <div id="toast" class="toast" role="status"></div>
  <button id="scroll-top-btn" class="round-btn scroll-top-btn" type="button" title="Scroll to top" aria-label="Scroll to top"></button>
  <button id="mobile-menu-btn" class="round-btn mobile-menu-btn" type="button" title="Menu" aria-label="Menu"></button>

<script>
(function () {
  "use strict";
  const params = pageParams();
  const widgetId = params.get("widgetId") || "";
  const theme = params.get("theme") || "";
  if (theme.indexOf("dark") !== -1) document.documentElement.setAttribute("data-theme", "dark");
  else if (theme.indexOf("light") !== -1) document.documentElement.setAttribute("data-theme", "light");

  // Which bridge this is, as server well-knowns and manifests name it.
  const BRIDGE_KIND = "activitypub";

/*UI_JS*/

/*DIRECT_JS*/

  // -- Matrix Widget API (postMessage) -- minimal hand-rolled client.
  // Every bridge action still goes through our own backend API
  // (authenticated via the verified OpenID identity), never through a
  // widget room read/write capability -- the one capability this widget
  // DOES request, MSC2931 navigate, only ever lets the host jump to a
  // matrix.to link on the user's behalf (see matrixToUrl's click
  // handling below), nothing else.
  const NAVIGATE_CAPABILITY = "org.matrix.msc2931.navigate";
  let reqCounter = 0;
  const pending = {};

  onClient((event) => {
    const msg = event.data;
    if (!msg || typeof msg !== "object") return;
    if (msg.widgetId && widgetId && msg.widgetId !== widgetId) return;
    if (widgetHost.handle(msg)) return;

    if (msg.api === "fromWidget" && msg.requestId && pending[msg.requestId] && "response" in msg) {
      const resolve = pending[msg.requestId];
      delete pending[msg.requestId];
      resolve(msg.response);
      return;
    }
    if (msg.api === "toWidget" && msg.action === "capabilities") {
      toClient(Object.assign({}, msg, { response: { capabilities: widgetHost.capabilities([NAVIGATE_CAPABILITY]) } }));
      return;
    }
    if (msg.api === "toWidget" && msg.action === "openid_credentials") {
      toClient(Object.assign({}, msg, { response: {} }));
      if (openIdResolve) {
        const resolve = openIdResolve;
        openIdResolve = null;
        resolve(msg.data);
      }
      return;
    }
    if (msg.api === "toWidget" && msg.requestId) {
      // Acknowledge anything else we don't specifically handle so the
      // client doesn't sit waiting on a reply that'll never come.
      toClient(Object.assign({}, msg, { response: {} }));
    }
  });

  // timeoutMs is optional -- without it this can hang forever if the host
  // never replies at all (confirmed live: stuck on "Connecting…" with no
  // way back into the widget, after navigating away via MSC2931 navigate
  // and back to the room -- whatever the host's own reason, OUR side
  // should never have an unbounded wait with no recovery). Resolves
  // `null` on timeout rather than rejecting, so a caller that doesn't
  // pass one keeps today's exact behavior.
  function sendFromWidget(action, data, timeoutMs) {
    return new Promise((resolve) => {
      const requestId = "req-" + (reqCounter++) + "-" + Date.now();
      let settled = false;
      pending[requestId] = (response) => {
        if (settled) return;
        settled = true;
        resolve(response);
      };
      toClient({ api: "fromWidget", widgetId, requestId, action, data: data || {} });
      if (timeoutMs) {
        setTimeout(() => {
          if (settled) return;
          settled = true;
          delete pending[requestId];
          resolve(null);
        }, timeoutMs);
      }
    });
  }

  // MSC2931 navigate -- resolves {} on success, {error:{...}} if the host
  // rejected it (capability not approved, or it just doesn't support the
  // action), null on timeout.
  function navigateViaWidgetApi(uri) {
    return sendFromWidget(NAVIGATE_CAPABILITY, { uri }, 2000);
  }

  // One delegated listener for every matrix.to link in the widget (post
  // cards' "Imported" badge, "Open" on Publish, ...) instead of
  // wiring each one individually -- asks the host to jump straight to it
  // (room, or room+event when there is one) via MSC2931 navigate, falling
  // back to opening it in a new browser tab/window exactly as before if
  // the host doesn't support/approve navigate or the call times out.
  document.addEventListener("click", (e) => {
    const anchor = e.target.closest('a[href^="https://matrix.to/#"]');
    if (!anchor) return;
    e.preventDefault();
    const uri = anchor.href;
    navigateViaWidgetApi(uri).then((response) => {
      if (!response || response.error) window.open(uri, "_blank", "noopener");
    });
  });

  let openIdResolve = null;

  async function getOpenIdToken() {
    // This first request previously had NO timeout at all -- confirmed
    // live: after navigating away via MSC2931 navigate and back to the
    // room, the client sometimes never answers it again, leaving the
    // widget stuck on "Connecting…" forever with nothing to even show an
    // error, let alone retry. 15s is generous for what should be a
    // near-instant reply.
    const first = await sendFromWidget("get_openid", {}, 15000);
    if (first === null) throw new Error("Timed out waiting for the client to respond. Try Cancel below, or closing and reopening this widget.");
    if (first.state === "allowed") return first;
    if (first.state === "blocked") throw new Error("This client denied the identity request.");
    // state === "request" -- the client is asking the user now; the
    // actual credentials arrive later as an unsolicited toWidget message.
    return new Promise((resolve, reject) => {
      openIdResolve = resolve;
      setTimeout(() => {
        if (openIdResolve) { openIdResolve = null; reject(new Error("Timed out waiting for approval.")); }
      }, 60000);
    });
  }

  // Also send content_loaded, per the widget API convention, so clients
  // that gate anything on it (loading spinners, etc.) know we're up.
  sendFromWidget("content_loaded", {});
  widgetHost.attach(sendFromWidget);

  // -- bridge backend API -----------------------------------------------

  let sessionId = null;
  // Someone of another homeserver without a grant here: the bridge loads
  // nothing for them, so only these are asked of it.
  let outsider = false;
  const FOR_OUTSIDERS = /^\/widget\/api\/(session|context|ping|my_avatar$|prefs$|direct_login\/)/;

  // Establishes (or re-establishes) this widget's own session with the
  // bridge backend -- the same OpenID handshake start() runs at launch,
  // pulled out so api() can also call it on demand when the session it
  // already has goes stale mid-use.
  async function establishSession() {
    const creds = await getOpenIdToken();
    const session = await api("/widget/api/session", {
      method: "POST",
      body: { access_token: creds.access_token, matrix_server_name: creds.matrix_server_name },
    });
    if (tooOld(session) || !acceptSession(session)) throw new Error(NO_BRIDGE);
    sessionId = session.session_id; outsider = !!session.outsider;
  }

  // A session with the bridge the user's own homeserver lists (ui.js
  // homeBridgeOf), which then answers everything this page asks; null, and
  // this bridge kept, if there is none or it won't have them.
  async function signInAtHome(creds) {
    const base = await homeBridgeOf(creds.matrix_server_name);
    if (!base) return null;
    const before = bridge.base;
    bridge.base = base;
    try {
      const session = await api("/widget/api/session", {
        method: "POST",
        body: { access_token: creds.access_token, matrix_server_name: creds.matrix_server_name },
      });
      if (!session.outsider && speaksOurApi(session)) return session;
    } catch (e) {}
    bridge.base = before;
    return null;
  }

  // A bundled copy older than its bridge has to do without it.
  function tooOld(session) {
    if (!(session.api_min > WIDGET_API)) return false;
    bridge.absent = true;
    bridge.why = "old";
    sessionId = null;
    return true;
  }

  // Shared across every concurrent 401 so a burst of calls failing at
  // once (e.g. several in-flight timeline/identity/context requests)
  // triggers exactly one re-auth, not one per call.
  let sessionRefreshPromise = null;
  function refreshSession() {
    if (!sessionRefreshPromise) {
      sessionRefreshPromise = establishSession().finally(() => { sessionRefreshPromise = null; });
    }
    return sessionRefreshPromise;
  }

  // Requests made before sign-in finishes wait for it, so the page can be
  // drawn meanwhile. Set by start().
  let signIn = null;

  async function api(path, opts, _isRetry) {
    opts = opts || {};
    if (!sessionId && signIn && path !== "/widget/api/session") await signIn.done;
    if (bridge.absent) throw new Error(NO_BRIDGE);
    if (outsider && !FOR_OUTSIDERS.test(path)) throw new Error("That needs a profile.");
    const headers = Object.assign(opts.raw ? {} : { "Content-Type": "application/json" }, opts.headers || {});
    if (sessionId) headers["Authorization"] = "Bearer " + sessionId;
    const body = opts.raw ? opts.raw : (opts.body ? JSON.stringify(opts.body) : undefined);
    const res = await fetch(bridge.url(path), { method: opts.method || "GET", headers, body });
    // A stale widget session (the 1h TTL on OUR OWN session, not the
    // fediverse instance being browsed) previously surfaced as a dead-end
    // "Session expired or unknown" error on whatever action happened to
    // hit it, or silently as an empty "Nothing to show yet" wherever the
    // caller's own error handling swallowed it (confirmed live 2026-10-25:
    // this is what a Browse timeline load, a sign-in attempt, and opening
    // a post link all looked like once the widget had been open long
    // enough for its session to expire -- three different-looking
    // symptoms, one root cause). Transparently re-run the same OpenID
    // handshake start() does and retry this exact call once before
    // actually giving up -- excluding /widget/api/session itself, so a
    // genuinely broken session-establishment call fails directly instead
    // of recursing into itself.
    if (res.status === 401 && !_isRetry && path !== "/widget/api/session") {
      try {
        await refreshSession();
        return api(path, opts, true);
      } catch (e) { /* fall through to the normal error handling below */ }
    }
    let data = {};
    try { data = await res.json(); } catch (e) {}
    if (!res.ok) {
      const detail = data && data.detail;
      throw Object.assign(new Error(errorMessage(data, res.status)), { status: res.status, blockedBy: detail && typeof detail === "object" ? detail.blocked_by : undefined });
    }
    // What the bot says of it, after any "Done."
    if (Array.isArray(data.messages)) setTimeout(() => toast(data.messages.join("\n\n"), true), 50);
    return data;
  }

  // A FastAPI error body's "detail" is usually a plain string, but a 422
  // validation failure makes it a LIST of {loc, msg, type} objects instead
  // -- new Error(thatArray) previously coerced straight to
  // "[object Object],[object Object]" via Array's own toString, shown to
  // the user verbatim (observed live opening a thread). Handle every
  // shape it can actually take.
  function errorMessage(data, status) {
    const detail = data && data.detail;
    if (typeof detail === "string" && detail) return detail;
    if (Array.isArray(detail) && detail.length) {
      return detail.map((d) => (d && typeof d === "object" && d.msg) ? d.msg : JSON.stringify(d)).join("; ");
    }
    if (detail && typeof detail === "object") {
      if (typeof detail.message === "string" && detail.message) return detail.message;
      try { return JSON.stringify(detail); } catch (e) {}
    }
    return "Request failed (" + status + ")";
  }

  async function doAction(path, body, busyBtn) {
    if (busyBtn) busyBtn.disabled = true;
    try {
      await api(path, { method: "POST", body: body || {} });
      toast("Done.", true);
      await loadContext();
    } catch (e) {
      toast(e.message, false);
    } finally {
      // busyBtn may already be a detached node by now if the action's own
      // loadContext() re-render replaced it -- touching a detached node is
      // harmless (a silent no-op), so no extra guard needed here.
      if (busyBtn) busyBtn.disabled = false;
    }
  }

  // roomId/eventId go straight into the URL fragment per the matrix.to
  // spec -- encodeURIComponent each part separately (not the URL as a
  // whole) so a literal "/" inside, say, a room alias can't be confused
  // with the roomId/eventId separator.
  function matrixToUrl(roomId, eventId) {
    let url = "https://matrix.to/#/" + encodeURIComponent(roomId);
    if (eventId) url += "/" + encodeURIComponent(eventId);
    return url;
  }

  let ctx = null;
  // Until ctx arrives, the parts of the last visit's that the page is drawn with.
  const HINTS_STORAGE_KEY = "fediverse-bridge-hints";
  const hints = recall(HINTS_STORAGE_KEY);
  function known() { return ctx || hints; }

  const NO_BRIDGE = "That needs a Fediverse bridge, and there's none for your homeserver here.";
  // What the bridge would say of someone it doesn't serve, said by the page
  // itself where there is no bridge.
  function localContext() {
    const user = userFromAddress(params);
    const localpart = user.slice(1, user.indexOf(":")), server = user.slice(user.indexOf(":") + 1);
    return {
      matrix_user_id: user, domain: "", is_admin: false, has_profile: false, can_import: false,
      profile: { access: "none", handle: user ? "@" + localpart + "@" + server : "", display_name: localpart, custom: false },
      own_username: null, backfill_default_count: 0, command_prefix: ";", custom_identities_enabled: false,
      peertube_channels_enabled: false, lemmy_community_hosting_enabled: false, groups_enabled: false,
      default_timeline_domains: bundleList("instances"), no_bridge: bridge.why || "none",
    };
  }
  function rememberHints() {
    remember(HINTS_STORAGE_KEY, { is_admin: ctx.is_admin, can_import: ctx.can_import, domain: ctx.domain, default_timeline_domains: ctx.default_timeline_domains, peertube_channels_enabled: ctx.peertube_channels_enabled, lemmy_community_hosting_enabled: ctx.lemmy_community_hosting_enabled, groups_enabled: ctx.groups_enabled });
  }
  const NAV_ITEMS = [
    { id: "home", label: "Home", icon: "public" },
    { id: "channels", label: "Channels", icon: "video-call" },
    { id: "communities", label: "Communities", icon: "group" },
    { id: "groups", label: "Groups", icon: "chat" },
    { id: "guilds", label: "Guilds", icon: "host" },
    { id: "profile", label: "Profile", icon: "user-profile-solid" },
    { id: "settings", label: "Settings", icon: "settings" },
    { id: "admin", label: "Admin", icon: "admin" },
  ];
  let currentTab = "home";
  // Non-null while a full-page profile (own or remote) is drilled into --
  // overrides currentTab's own content in render() without changing which
  // sidebar item is "active", so "Back" returns to exactly where you were.
  let profileView = null;
  // Same idea as profileView, for a post's thread (ancestors + the post +
  // its immediate replies). Mutually exclusive with profileView -- opening
  // one clears the other.
  let threadView = null;
  // Same idea again, for the "create a new identity" form -- was a cramped
  // inline row in the sidebar's identity dropdown; moved to a real page so
  // there's room for a real error message (reserved name, already taken,
  // belongs to a real Matrix user, ...) instead of a toast easy to miss.
  let createIdentityView = false;
  // Same idea again, for a single channel's/community's own full page --
  // mutually exclusive with everything else above (opening one clears the
  // others, same convention as profileView/threadView).
  let channelView = null;
  let communityView = null;
  let groupView = null;
  // Which Admin sub-tab is showing -- module-level (not local to
  // renderAdminTab) so it survives the re-render doAction() triggers after
  // every grant/revoke action (loadContext() -> render() re-runs the whole
  // tree; a local var would silently reset back to "access" each time).
  let adminSubTab = "access";
  let settingsSubTab = "general";
  // Below the mobile breakpoint the sidebar is a full-page menu; whether
  // it's showing. Always starts closed.
  let mobileMenuOpen = false;

  // -- identity (sidebar card + "My Profile") --------------------------------

  let identityState = { identities: [], active: null };

  async function loadIdentityState() {
    if (!ctx.has_profile) { identityState = { identities: [], active: null }; return; }
    const data = await api("/widget/api/identities");
    identityState.identities = data.identities;
    const active = data.identities.find((i) => i.is_active) || data.identities[0];
    identityState.active = active ? await api("/widget/api/identities/settings?username=" + encodeURIComponent(active.username)) : null;
  }


  // Who the post buttons act as: an identity of the bridge's, or the user's
  // own account. Click for the others, and for adding one.
  function renderIdentityCard(bar) {
    if (!ctx) return;
    const remote = actingRemote();
    if (remote) {
      const p = remoteProfile(remote);
      bar.appendChild(identityCard(avatarEl(p.avatar, p.name), p.name, p.handle, openAccounts));
      return;
    }
    if (!ctx.has_profile) {
      bar.appendChild(identityCard(icon("plus"), ctx.profile.access === "eligible" ? "Create profile" : "Sign in", "", openAccounts));
      return;
    }
    const active = identityState.active;
    const name = active ? (active.display_name || active.handle) : "\u2026";
    bar.appendChild(identityCard(avatarEl(active && active.icon_url, name), name, active ? active.handle : "", openAccounts));
  }

  // body: what the bridge is asked to switch to; null when it's on it already.
  function switchIdentity(body) {
    (body ? api("/widget/api/identities/switch", { method: "POST", body: body }) : Promise.resolve())
      .then(() => { setActing("bridge"); return body ? loadContext() : render(); })
      .catch((e) => toast(e.message, false));
  }

  function openAccounts() {
    const remote = actingRemote();
    const accounts = !ctx.has_profile ? [] : identityState.identities.map((i) => ({
      avatar: i.is_active && identityState.active ? identityState.active.icon_url : i.icon_url, name: i.display_name || i.handle, handle: i.handle, current: !remote && i.is_active,
      pick: () => switchIdentity(i.is_active ? null : { username: i.username }),
    }));
    // Without a profile the bridge can still act, as an identity it makes.
    if (!ctx.has_profile && bridgeUsable()) accounts.push({ avatar: "", name: "My bridge identity", handle: "", current: !remote, pick: () => { setActing("bridge"); render(); } });
    browserLogins.posting().forEach((a) => accounts.push(Object.assign(remoteProfile(a), {
      current: !!remote && remote.domain === a.domain, pick: () => { setActing(a.domain); render(); },
      leave: { label: "Log out", run: () => browserLogins.signOut(a.domain).finally(() => leftAccount(a.domain)) },
    })));
    const add = [];
    if (ctx.has_profile ? ctx.custom_identities_enabled : ctx.profile.access === "eligible") add.push({ label: ctx.has_profile ? "New bridge identity" : "Create bridge profile", run: ctx.has_profile ? openCreateIdentity : openProfileTab });
    if (bridge.offer) add.push({ label: "Sign in to the bridge", run: () => signInToBridge("Fediverse") });
    add.push({ label: "Sign in to a fediverse account", run: () => signInToPost() });
    accountSwitcher({ text: "Who Reply, Repost, Quote and Like act as here. Your own fediverse account acts from this browser: its sign-in stays here, and the bridge never sees it.", accounts: accounts, add: add });
  }
  // One of the user's own accounts was signed out of here.
  function leftAccount(id) {
    remoteProfiles.drop(id);
    remoteFound.clear();
    render();
    openAccounts();
  }
  const remoteProfiles = accountProfiles("fediverse-bridge-account-profiles", async (domain) => {
    const login = browserAccounts().find((a) => a.domain === domain);
    if (!login) return null;
    const a = await onInstance.ask(login, "/api/v1/accounts/verify_credentials");
    // Pleroma has the whole address, whose domain may not be the instance's.
    const address = typeof a.fqn === "string" && a.fqn.includes("@") ? a.fqn : a.username + "@" + domain;
    return { name: a.display_name || a.username, handle: "@" + address, avatar: typeof a.avatar === "string" && safeLink(a.avatar) ? a.avatar : "" };
  }, () => {
    renderSidebar();
    if (homeState && refreshHomeMenu) refreshHomeMenu();
    if (document.querySelector(".modal .account-row")) openAccounts();
  });
  // Every account signed in from this browser, those that only read too:
  // [{domain, token, handle}].
  function browserAccounts() {
    return Object.entries(browserLogins.all()).filter(([d, l]) => isDomain(d) && l && typeof l.token === "string")
      .map(([d, l]) => ({ domain: d, token: l.token, handle: l.handle || "" }));
  }
  // How one of the user's own accounts shows: {name, handle, avatar}.
  function remoteProfile(login) {
    const handle = login.handle ? login.handle + "@" + login.domain : login.domain;
    return Object.assign({ name: login.handle.replace(/^@/, "") || "My account", handle: handle, avatar: "" }, remoteProfiles.of(login.domain));
  }

  function createNewIdentity(customId) {
    const needsId = ctx.has_profile; // the very first identity uses the bare form (your Matrix localpart)
    if (needsId && !customId.trim()) return Promise.reject(new Error("Choose an id first."));
    return api("/widget/api/create_profile", { method: "POST", body: { custom_id: customId.trim() } });
  }

  function openCreateIdentity() {
    createIdentityView = true;
    profileView = null;
    threadView = null;
    render();
  }

  function renderCreateIdentityPage(app) {
    const page = bleedPage(() => { createIdentityView = false; render(); });
    const error = errorBox();
    const input = el("input", {
      type: "text",
      onkeydown: (e) => { if (e.key === "Enter") { e.preventDefault(); submitBtn.click(); } },
    });
    const submitBtn = primaryButton("Create", () => {
      error.hide();
      submitBtn.disabled = true;
      createNewIdentity(input.value)
        .then((data) => {
          if (data && data.ok === false) { error.show(data.message || "Could not create that identity."); return; }
          toast("Identity created.", true);
          createIdentityView = false;
          steps.closing();
          return loadContext();
        })
        .catch((e) => error.show(e.message))
        .finally(() => { submitBtn.disabled = false; });
    });
    page.appendChild(el("div", { class: "pad" }, [
      el("h2", { text: "New identity" }),
      el("div", { class: "sub", text: "Pick an id for this identity: letters, numbers, and underscores only. This becomes your fediverse handle: id@" + (ctx.domain || "") + "." }),
      el("div", { class: "row" }, [field("id", input), submitBtn]),
      error,
    ]));
    app.appendChild(page);
    setTimeout(() => input.focus(), 0);
  }

  function renderSidebar() {
    document.getElementById("shell").classList.toggle("mobile-menu-open", mobileMenuOpen);
    const bar = document.getElementById("sidebar-nav");
    bar.innerHTML = "";
    bar.appendChild(navItem("close", "Close", false, () => { mobileMenuOpen = false; render(); }, "menu-close"));
    const anyOverlayShowing = !!(profileView || threadView || createIdentityView || channelView || communityView || groupView);
    NAV_ITEMS.forEach((t) => {
      if (t.id === "admin" && !known().is_admin) return;
      if (t.id === "channels" && !known().peertube_channels_enabled) return;
      if (t.id === "communities" && !known().lemmy_community_hosting_enabled) return;
      if (t.id === "groups" && !known().groups_enabled) return;
      bar.appendChild(navItem(t.icon, t.label, !anyOverlayShowing && t.id === currentTab, () => {
        currentTab = t.id;
        profileView = null; threadView = null; createIdentityView = false; channelView = null; communityView = null;
        groupView = null;
        mobileMenuOpen = false;
        render();
      }));
    });
    renderIdentityCard(bar);
  }

  function placeholder(app, text) {
    app.appendChild(el("div", { class: "placeholder", text: text }));
  }

  function render() {
    steps.leaving();
    drawPage();
    steps.arrived();
  }

  function drawPage() {
    renderSidebar();
    const app = document.getElementById("app");
    app.innerHTML = "";
    if (connectError) { renderConnectError(app); return; }

    // The Home scroll listener (set up inside renderHomeTimeline) only
    // belongs attached while Home's own timeline is actually showing --
    // otherwise it would keep recording THIS page's scroll position into
    // homeState.scrollY, corrupting what "Back" should restore.
    const goingToHome = !profileView && !threadView && !createIdentityView && !channelView && !communityView && !groupView && currentTab === "home";
    if (!goingToHome && window.__homeScrollHandler) {
      window.removeEventListener("scroll", window.__homeScrollHandler);
      window.__homeScrollHandler = null;
    }

    if (goingToHome && homeReady()) { renderHomeTimeline(app); return; }
    if (!ctx) { app.appendChild(connectingNode()); return; }
    if (createIdentityView) { renderCreateIdentityPage(app); return; }
    if (profileView) { renderProfilePage(app, profileView); return; }
    if (threadView) { renderThreadPage(app, threadView); return; }
    if (channelView) { renderChannelPage(app, channelView); return; }
    if (communityView) { renderCommunityPage(app, communityView); return; }
    if (groupView) { renderGroupPage(app, groupView); return; }
    if (currentTab === "channels") renderChannelsTab(app);
    else if (currentTab === "communities") renderCommunitiesTab(app);
    else if (currentTab === "groups") renderGroupsTab(app);
    else if (currentTab === "guilds") renderGuildsTab(app);
    else if (currentTab === "profile") renderOwnProfileTab(app);
    else if (currentTab === "settings") renderSettingsTab(app);
    else if (currentTab === "admin") renderAdminTab(app);
  }

  // -- Home: fediverse timeline -------------------------------------------

  function importPost(post, btn, onDone) {
    postActionBusy(btn, true);
    api("/widget/api/import", { method: "POST", body: { url: post.uri } })
      .then((data) => {
        toast("Imported.", true);
        post.already_imported = true;
        post.just_imported = true;
        // Without these the "View on Matrix" link that replaces the Import
        // button would point at matrix.to/#/null until the next full
        // reload re-fetches this post with its real ids (see
        // widget_import's own docstring for why these come back here).
        post.matrix_room_id = data.room_id;
        post.matrix_event_id = data.event_id;
        if (onDone) onDone();
      })
      .catch((e) => { toast(e.message, false); })
      .finally(() => postActionBusy(btn, false));
  }

  // A standalone card (a profile's own post list, a thread's ancestors/
  // replies) has nowhere to delegate a real re-render to the way the Home
  // feed's own cards do (passing renderFeedList as onChange -- see its own
  // call site -- rebuilds that whole list). Those callers used to pass a
  // no-op instead, so importPost's own post.already_imported/matrix_room_id/
  // matrix_event_id updates (see its own comment) never reached the DOM:
  // the button kept reading "Import" until the next full page load, even
  // though the import itself had already succeeded (reported live:
  // importing from a thread's focused post left the button unchanged until
  // navigating away and back). This swaps just that one card's own node in
  // place instead, independent of whatever page it's sitting in.
  function renderLiveCard(post, opts) {
    let node = null;
    function onChange() {
      const now = renderPostCard(post, onChange, opts, node);
      if (now !== node) node.replaceWith(now);
      node = now;
    }
    node = renderPostCard(post, onChange, opts);
    return node;
  }

  // -- post buttons (shared: ui.js postButtons) -------------------------------------------------------

  // What the user already did to posts, asked of the bridge in batches as
  // cards are drawn; each card is drawn again once it knows.
  const mineWaiting = new Map();
  let mineTimer = null;
  // What the user did here, by post: {mine, at}. An answer asked for before
  // then, or a fresh copy of the post from a feed refresh, doesn't undo it.
  const myActs = new Map();
  function acted(post) {
    myActs.set(post.uri, { mine: post.mine, at: performance.now() });
    if (myActs.size > 500) myActs.delete(myActs.keys().next().value);
  }
  function wantMine(post, onChange) {
    if (post.mine !== undefined || !actingViaBridge()) return;
    // A fresh copy of a post just acted on starts out as the user left it.
    const act = myActs.get(post.uri);
    post.mine = act && performance.now() - act.at < 120000 ? Object.assign({}, act.mine) : null;
    if (!mineWaiting.has(post.uri)) mineWaiting.set(post.uri, []);
    mineWaiting.get(post.uri).push({ post: post, onChange: onChange });
    clearTimeout(mineTimer);
    mineTimer = setTimeout(askMine, 60);
  }
  function askMine() {
    const batch = new Map(mineWaiting);
    mineWaiting.clear();
    const uris = [...batch.keys()];
    const askedAt = performance.now();
    for (let i = 0; i < uris.length; i += 100) {
      const part = uris.slice(i, i + 100);
      api("/widget/api/post/mine", { method: "POST", body: { uris: part } }).then((data) => {
        part.forEach((uri) => (batch.get(uri) || []).forEach((w) => {
          let m = data.posts[uri] || null;
          const act = myActs.get(uri);
          // Also for a while after: a Matrix reaction reaches the bridge's
          // records only once the homeserver has passed it on.
          if (act && (act.at >= askedAt || performance.now() - act.at < 120000)) m = Object.assign({}, m, { like: act.mine.like, repost: act.mine.repost, reactions: act.mine.reactions });
          w.post.mine = m;
          if (m && m.room_id) Object.assign(w.post, { already_imported: true, matrix_room_id: m.room_id, matrix_event_id: m.event_id });
          w.onChange();
        }));
      }).catch(() => part.forEach((uri) => (batch.get(uri) || []).forEach((w) => { w.post.mine = undefined; })));
    }
  }
  // Acting through the bridge, as one of the user's identities (minted as a
  // shadow one for a reply or like if they have none), unless the user
  // picked their own fediverse account to act as (actingRemote).
  function bridgeUsable() { return !!(ctx && sessionId && !outsider && !bridge.absent); }
  function actingViaBridge() { return bridgeUsable() && !actingRemote(); }
  // Who the post buttons act as, kept in this browser by Matrix user
  // (separate from the bridge's own primary identity): "bridge", or the
  // domain of an account signed in here that may post. Unset: the bridge
  // where it can, else the first such account.
  const ACTING_KEY = "fediverse-bridge-acting-as";
  function actingChoice() { return recall(ACTING_KEY)[(ctx && ctx.matrix_user_id) || ""] || ""; }
  function setActing(choice) {
    const all = recall(ACTING_KEY);
    all[(ctx && ctx.matrix_user_id) || ""] = choice;
    remember(ACTING_KEY, all);
    // What the buttons show is for whoever acted before.
    myActs.clear();
    if (homeState) homeState.posts.forEach((p) => { p.mine = undefined; });
    steps.forgetFeeds();
  }
  // {domain, token, handle}: the user's own account, acting through its
  // instance; null for the bridge (or nobody).
  function actingRemote() {
    const accounts = browserLogins.posting();
    if (!accounts.length) return null;
    const choice = actingChoice();
    if (choice === "bridge" && bridgeUsable()) return null;
    return accounts.find((a) => a.domain === choice) || (bridgeUsable() ? null : accounts[0]);
  }
  let postCapsAsked = null;
  function askPostCaps() {
    if (!postCapsAsked) postCapsAsked = widgetHost.request(postCapabilities(ctx.matrix_user_id)).catch(() => widgetHost.approved);
    return postCapsAsked;
  }
  let packsLoaded = null;
  function myPacks() {
    if (!packsLoaded) packsLoaded = askPostCaps().then(imagePacks).catch(() => []);
    return packsLoaded;
  }
  function needSignIn(what) {
    const choices = [{ label: "Cancel" }, { label: "Use my fediverse account", primary: !bridge.offer, run: () => signInToPost() }];
    if (bridge.offer) choices.push({ label: "Sign In to the Bridge", primary: true, run: () => signInToBridge("Fediverse") });
    choiceModal("Sign in to " + what, "To " + what + ", sign in to a Fediverse bridge, or with your own fediverse account (Mastodon, Pleroma, Akkoma or GoToSocial), which then acts for you from this browser.", choices);
  }
  // A sign-in to the user's own instance that may post, made the account
  // the buttons act as. The token stays in this browser.
  async function signInToPost(domain, then) {
    if (!domain) {
      domain = normalizeDomain(await askText("Your fediverse account", "Instance", "The instance your account is on, like mastodon.example. You'll be asked there to let this page post for you."));
      if (!domain) return;
    }
    if (!isDomain(domain)) { toast("That isn't an instance.", false); return; }
    try {
      const family = await familyOf(domain, bridgeSoftware);
      if (family !== "mastodon") throw new Error(family === "misskey" ? "Posting from Misskey-family instances isn't supported yet." : "Sign-in isn't available for " + domain + ".");
      // Without a session the bridge can't take the code: it's pasted here.
      await browserLogins.withOAuth(domain, family,
        sessionId ? () => api("/widget/api/direct_login/start", { method: "POST" }).then((d) => d.state) : null,
        (state) => api("/widget/api/direct_login/code?state=" + encodeURIComponent(state)),
        (url) => window.open(url, "fediverse-bridge-login", "width=500,height=700"), true);
      setActing(domain);
      remoteFound.clear();
      toast("Signed in. The buttons now act as your " + domain + " account.", true);
      if (then) then(); else render();
    } catch (e) {
      if (!e.cancelled) toast(e.message || String(e), false);
    }
  }
  // Without the bridge (signed out, or only signed in to instances), what
  // can still be done is in Matrix, through the client: reposts and quotes
  // as cards of their own (ui.js linkCardContent), never tied to a Matrix
  // copy of the post. Which of them the user made, to undo, is kept in
  // this browser.
  function inMatrixOnly() { return !actingViaBridge() && !!(ctx && ctx.matrix_user_id) && widgetHost.present(); }
  const MATRIX_REPOSTS_KEY = "fediverse-bridge-matrix-reposts";
  function matrixRepostOf(uri) {
    const events = recall(MATRIX_REPOSTS_KEY)[uri];
    return Array.isArray(events) && events.length ? { events: events } : null;
  }
  function keepMatrixRepost(uri, events) {
    const all = recall(MATRIX_REPOSTS_KEY);
    delete all[uri];
    if (events) all[uri] = events;
    const uris = Object.keys(all);
    uris.slice(0, Math.max(0, uris.length - 500)).forEach((u) => { delete all[u]; });
    remember(MATRIX_REPOSTS_KEY, all);
  }
  function externalPost(post) {
    // As plain text: the remote HTML isn't fit for an event as it is.
    const html = (post.content_html || "").replace(/<br\s*\/?>/gi, "\n").replace(/<\/p>\s*<p[^>]*>/gi, "\n\n");
    const text = (setHtml(el("div"), html).textContent || "").trim();
    return { name: post.author.display_name || post.author.handle, url: post.url || post.uri, text: text };
  }
  // The room reposts go to without a bridge when the user has no profile
  // room, or prefers another (needProfileToRepost): kept in this browser,
  // by Matrix user.
  const REPOST_ROOM_KEY = "fediverse-bridge-repost-room";
  function repostRoomId() { return recall(REPOST_ROOM_KEY)[ctx.matrix_user_id] || ""; }
  function setRepostRoom(roomId) {
    const all = recall(REPOST_ROOM_KEY);
    if (roomId) all[ctx.matrix_user_id] = roomId; else delete all[ctx.matrix_user_id];
    remember(REPOST_ROOM_KEY, all);
  }
  // Where a repost goes without a bridge: the chosen repost room while the
  // user can still post there, else their profile room. null: neither.
  async function matrixRepostRoom() {
    await askPostCaps();
    const rooms = await postableRooms(ctx.matrix_user_id).catch(() => []);
    const chosen = repostRoomId();
    return (chosen && rooms.find((r) => r.room_id === chosen)) || ownProfileRoom(rooms, ctx.matrix_user_id);
  }
  async function chooseRepostRoom(then) {
    await askPostCaps();
    const rooms = await postableRooms(ctx.matrix_user_id, repostRoomId()).catch(() => []);
    const r = await pickPostRoom(rooms, "Repost to", true);
    if (!r) return null;
    setRepostRoom(r.room_id);
    toast("Reposts now go to " + r.name + ". Change it in Settings.", true);
    if (then) then(r);
    return r;
  }
  // Haven's own Create Profile; elsewhere, what to use instead.
  async function createMatrixProfile(post, onChange) {
    const r = await widgetHost.openHavenCreateProfile();
    if (r && !r.error) {
      ownProfileFound = null;
      toast("Finish making your profile in Haven, then repost again.", true);
      return;
    }
    choiceModal("Can't create a profile here", "Creating a profile room needs an MSC4501 client like Haven.", [
      { label: "Back", primary: true, run: () => needProfileToRepost(post, onChange) },
    ]);
  }
  let ownProfileFound = null;
  function myMatrixProfile() {
    if (!ownProfileFound) {
      ownProfileFound = askPostCaps().then(() => postableRooms(ctx.matrix_user_id)).then((rooms) => ownProfileRoom(rooms, ctx.matrix_user_id), () => null);
      ownProfileFound.then((r) => { if (!r) ownProfileFound = null; });
    }
    return ownProfileFound;
  }

  // Acting as the user's own fediverse account (actingRemote).

  // The post as the account's instance has it (its id there, and what the
  // account did to it), by post uri.
  const remoteFound = new Map();
  async function remoteStatus(login, post) {
    const key = login.domain + " " + post.uri;
    if (remoteFound.has(key)) return remoteFound.get(key);
    let status = null, failure = null;
    try { status = await onInstance.find(login, post); } catch (e) { failure = e; }
    if (!status) {
      const host = hostOf(post.uri);
      if (await hostBlocks(host, post, login)) {
        throw Object.assign(new Error(host + " blocks " + login.domain + ", so your account there can't act on this post."), { blockedBy: host });
      }
      throw failure || new Error(login.domain + " couldn't get this post. It may be gone, or its server may not share it with " + login.domain + ".");
    }
    const found = { id: status.id, favourited: !!status.favourited, reblogged: !!status.reblogged };
    remoteFound.set(key, found);
    if (remoteFound.size > 500) remoteFound.delete(remoteFound.keys().next().value);
    return found;
  }
  // Whether the post's server says it blocks the account's instance: asked
  // from here where the page may load that server, else by the bridge.
  async function hostBlocks(host, post, login) {
    if (!isDomain(host) || host === hostOf("https://" + login.domain)) return false;
    try {
      if (permission.choice([host]) === true) return await blocksDomain(host, login.domain);
    } catch (e) { /* the bridge may do better */ }
    if (!bridgeUsable()) return false;
    try {
      return !!(await api("/widget/api/post/blocked?uri=" + encodeURIComponent(post.uri) + "&domain=" + encodeURIComponent(login.domain))).blocked;
    } catch (e) { return false; }
  }
  // A button that failed as the user's own account. toMatrix: reposts in
  // Matrix instead, which needs nothing of the post's server.
  function remoteFailed(e, toMatrix) {
    if (!e.blockedBy) { toast(e.message || String(e), false); return; }
    const choices = [{ label: "Cancel" }, { label: "Switch identity", primary: !toMatrix, run: openAccounts }];
    if (toMatrix) choices.push({ label: "Repost to Matrix", primary: true, run: toMatrix });
    choiceModal(e.blockedBy + " blocks your instance", e.message + (toMatrix ? " You can repost it in Matrix only, or switch to another identity." : " You can switch to another identity."), choices);
  }
  // What the account did to a post, as far as the page knows without
  // asking: a copy loaded from its own instance says.
  function remoteMine(post, login) {
    const v = post.viewer && post.viewer.domain === login.domain ? post.viewer : remoteFound.get(login.domain + " " + post.uri);
    const local = matrixRepostOf(post.uri);
    const repost = v && v.reblogged ? { network: true } : null;
    return {
      like: v && v.favourited ? { network: true } : null,
      repost: repost || local ? Object.assign({}, repost, local) : null,
      reactions: [],
    };
  }
  // Where a repost or quote goes when acting as one's own account: the
  // network, Matrix (as a card, see linkCardContent) or both. Asked each
  // time unless the user said not to (kept in this browser, changed in
  // Settings). Only the network outside a Matrix client.
  const SHARE_TARGET_KEY = "fediverse-bridge-share-target";
  function shareTarget() { return recall(SHARE_TARGET_KEY)[(ctx && ctx.matrix_user_id) || ""] || ""; }
  function setShareTarget(value) {
    const all = recall(SHARE_TARGET_KEY);
    if (value) all[(ctx && ctx.matrix_user_id) || ""] = value; else delete all[(ctx && ctx.matrix_user_id) || ""];
    remember(SHARE_TARGET_KEY, all);
  }
  const SHARE_TARGETS = { matrix: { matrix: true }, network: { network: true }, both: { matrix: true, network: true } };
  function askShareTarget(verb, login) {
    if (!inMatrixOnly()) return Promise.resolve(SHARE_TARGETS.network);
    const kept = SHARE_TARGETS[shareTarget()];
    if (kept) return Promise.resolve(kept);
    return new Promise((resolve) => {
      let remembered = false, answer = null;
      const body = modalBody(verb + " where?");
      body.appendChild(el("div", { class: "sub", text: "On the fediverse as " + (login.handle || "your account") + " on " + login.domain + ", in Matrix as a card in your rooms, or both." }));
      body.appendChild(checkRow("Don't ask again (change it in Settings)", false, (on) => { remembered = on; }));
      const pick = (value) => () => {
        answer = value;
        if (remembered) setShareTarget(value);
        closeModal();
      };
      body.appendChild(modalActions([
        plainButton("Matrix", pick("matrix")),
        plainButton(login.domain, pick("network")),
        primaryButton("Both", pick("both")),
      ]));
      openModal(body, () => resolve(answer ? SHARE_TARGETS[answer] : null));
    });
  }
  // The composer's file, put on the account's instance: its media ids.
  async function remoteMedia(login, composed) {
    const file = composed.file;
    return file ? [await uploadOnce(file, login.domain, () => onInstance.upload(login, file))] : [];
  }
  // A note ahead of a reply on the account's instance: its content warning
  // and who sees it (Mastodon's visibility), as its composer offers.
  function remoteReplyOptions() {
    const cw = el("input", { type: "text", placeholder: "Content warning (optional)", maxlength: "500", "aria-label": "Content warning" });
    let visibility = "public";
    const pick = dropdown([
      { value: "public", label: "Public" },
      { value: "unlisted", label: "Quiet public" },
      { value: "private", label: "Followers only" },
      { value: "direct", label: "Mentioned people only" },
    ], visibility, (v) => { visibility = v; }, "Who can see it");
    return {
      node: el("div", { class: "row remote-reply-options" }, [cw, pick]),
      fields: () => Object.assign({ visibility: visibility }, cw.value.trim() ? { spoiler_text: cw.value.trim(), sensitive: true } : {}),
    };
  }

  function sent(r) {
    const problem = widgetError(r);
    if (problem) throw new Error(problem);
    return r.event_id;
  }
  async function redactAll(events) {
    if (events.length && !canSend("m.room.redaction")) throw new Error("Your Matrix client didn't allow this widget to undo it.");
    for (const e of events) sent(await widgetHost.redact(e.room_id, e.event_id));
  }
  // A slow homeserver (504) partway through bringing a post in: the work
  // done so far stays done, so asking again finishes it.
  async function patiently(call) {
    for (let tries = 1; ; tries++) {
      try { return await call(); } catch (e) { if (e.status !== 504 || tries >= 3) throw e; }
    }
  }
  function preparePost(post, purpose) {
    return patiently(() => api("/widget/api/post/prepare", { method: "POST", body: { uri: post.uri, purpose: purpose, seen_on: post.local_domain || undefined, local_id: post.local_id || undefined } })).then((p) => {
      Object.assign(post, { already_imported: true, matrix_room_id: p.room_id, matrix_event_id: p.event_id });
      if (post.mine) post.mine.member = p.member;
      return p;
    });
  }
  function bump(post, field, by) {
    post.counts = post.counts || { replies: 0, reblogs: 0, favourites: 0 };
    post.counts[field] = Math.max(0, (post.counts[field] || 0) + by);
  }
  function previewOf(post) {
    return postPreview({ avatar: post.author.avatar_url, name: post.author.display_name, nameHtml: post.author.display_name_html, html: post.content_html, media: post.media });
  }

  // A like (👍) or reaction: in Matrix when the post is in a room the user
  // is in, otherwise straight over federation. Again: undone.
  // url: a custom emoji's image as the fediverse has it, kept with the
  // reaction so its pill shows it as the user's.
  async function react(post, btn, onChange, key, shortcode, url) {
    const login = actingRemote();
    if (login) { remoteLike(login, post, btn, onChange); return; }
    if (!actingViaBridge()) { needSignIn("like posts"); return; }
    const mine = post.mine || (post.mine = { like: null, repost: null, reactions: [] });
    const isLike = key === LIKE_KEY;
    const current = isLike ? mine.like : (mine.reactions || []).find((r) => r.key === key);
    postActionBusy(btn, true);
    try {
      await askPostCaps();
      if (current) {
        if (current.events && current.events.length) await redactAll(current.events);
        else await api("/widget/api/post/react", { method: "POST", body: { uri: post.uri, key: key, undo: true } });
        if (isLike) { mine.like = null; bump(post, "favourites", -1); }
        else mine.reactions = mine.reactions.filter((r) => r.key !== key);
      } else {
        let events = [];
        // Another server's emoji by its address isn't a Matrix reaction's key.
        if (post.matrix_room_id && post.matrix_event_id && mine.member && canSend("m.reaction") && !/^https?:/.test(key)) {
          const content = { "m.relates_to": { rel_type: "m.annotation", event_id: post.matrix_event_id, key: key } };
          if (shortcode) content.shortcode = shortcode;
          events = [{ room_id: post.matrix_room_id, event_id: sent(await widgetHost.sendEvent(post.matrix_room_id, "m.reaction", content)) }];
        } else {
          await api("/widget/api/post/react", { method: "POST", body: { uri: post.uri, key: key, shortcode: shortcode || undefined } });
        }
        if (isLike) { mine.like = { events: events }; bump(post, "favourites", 1); }
        else (mine.reactions = mine.reactions || []).push(url ? { key: key, events: events, url: url } : { key: key, events: events });
      }
      acted(post);
      onChange();
    } catch (e) {
      toast(e.message || String(e), false);
    } finally {
      postActionBusy(btn, false);
    }
  }

  // A like as the user's own account: a favourite on its instance.
  async function remoteLike(login, post, btn, onChange) {
    const mine = post.mine || (post.mine = remoteMine(post, login));
    postActionBusy(btn, true);
    try {
      const found = await remoteStatus(login, post);
      const undo = !!mine.like;
      // Already liked there (a copy from elsewhere didn't say): now shown.
      if (!undo && found.favourited) mine.like = { network: true };
      else {
        await onInstance.favourite(login, found.id, undo);
        found.favourited = !undo;
        mine.like = undo ? null : { network: true };
        bump(post, "favourites", undo ? -1 : 1);
      }
      acted(post);
      onChange();
    } catch (e) {
      remoteFailed(e);
    } finally {
      postActionBusy(btn, false);
    }
  }

  function needProfileToRepost(post, onChange) {
    const p = known().profile || {};
    const choices = [{ label: "Quote Post", run: () => openQuote(post, onChange) }];
    if (!actingViaBridge()) {
      choices.push({ label: "Choose a Repost Room", run: () => chooseRepostRoom(() => matrixRepost(post, null, onChange)) });
      if (bridge.offer) choices.push({ label: "Sign In", run: () => signInToBridge("Fediverse") });
      choices.push({ label: "Create Profile", primary: true, run: () => createMatrixProfile(post, onChange) });
      choiceModal("You need a profile to repost",
        "Reposts go to your profile room, and none of your rooms is one. You can create one, pick any room of yours for reposts instead, or quote the post in one of your rooms.", choices);
      return;
    }
    if (p.access === "eligible") choices.push({ label: "Create Profile", primary: true, run: () => { currentTab = "profile"; render(); openCreateProfile(); } });
    choiceModal("You need a profile to repost", "Reposts go to your profile, which you don't have yet. You can quote the post in one of your rooms instead.", choices);
  }

  // A repost: a record of the post in the user's Profile Room (and a 🔁 on
  // it where they can react), which the bridge sends out as a boost.
  async function repost(post, btn, onChange) {
    const login = actingRemote();
    if (login) { remoteRepost(login, post, btn, onChange); return; }
    if (inMatrixOnly()) { matrixRepost(post, btn, onChange); return; }
    if (!actingViaBridge()) { needSignIn("repost"); return; }
    const mine = post.mine || (post.mine = { like: null, repost: null, reactions: [] });
    if (!mine.repost && !ctx.profile_room) { needProfileToRepost(post, onChange); return; }
    postActionBusy(btn, true);
    try {
      await askPostCaps();
      if (mine.repost) {
        await redactAll(mine.repost.events || []);
        mine.repost = null;
        bump(post, "reblogs", -1);
      } else {
        if (!canSend("m.room.message")) throw new Error("Your Matrix client didn't allow this widget to post for you.");
        const p = await preparePost(post, "repost");
        const room = p.profile_room || ctx.profile_room;
        const events = [{ room_id: room, event_id: sent(await widgetHost.sendEvent(room, "m.room.message", repostContent(p))) }];
        if (p.member && canSend("m.reaction")) {
          const r = await widgetHost.sendEvent(p.room_id, "m.reaction", { "m.relates_to": { rel_type: "m.annotation", event_id: p.event_id, key: REPOST_KEY } });
          if (!widgetError(r)) events.push({ room_id: p.room_id, event_id: r.event_id });
        }
        mine.repost = { events: events };
        bump(post, "reblogs", 1);
      }
      acted(post);
      onChange();
    } catch (e) {
      toast(e.message || String(e), false);
    } finally {
      postActionBusy(btn, false);
    }
  }

  // A repost as the user's own account: a boost from its instance, a card
  // in Matrix (see matrixRepost), or both, as askShareTarget says. Again:
  // all of it is undone.
  async function remoteRepost(login, post, btn, onChange) {
    const mine = post.mine || (post.mine = remoteMine(post, login));
    if (mine.repost) {
      postActionBusy(btn, true);
      try {
        await askPostCaps();
        if (mine.repost.network) {
          const found = await remoteStatus(login, post);
          await onInstance.reblog(login, found.id, true);
          found.reblogged = false;
        }
        if (mine.repost.events) { await redactAll(mine.repost.events); keepMatrixRepost(post.uri, null); }
        mine.repost = null;
        bump(post, "reblogs", -1);
        acted(post);
        onChange();
      } catch (e) {
        remoteFailed(e);
      } finally {
        postActionBusy(btn, false);
      }
      return;
    }
    const where = await askShareTarget("Repost", login);
    if (!where) return;
    postActionBusy(btn, true);
    try {
      let room = null;
      if (where.matrix) {
        room = await matrixRepostRoom();
        if (!room) { needProfileToRepost(post, onChange); return; }
        if (!canSend("m.room.message")) throw new Error("Your Matrix client didn't allow this widget to post for you.");
      }
      const done = {};
      if (where.network) {
        const found = await remoteStatus(login, post);
        if (!found.reblogged) await onInstance.reblog(login, found.id, false);
        found.reblogged = true;
        done.network = true;
      }
      if (room) {
        done.events = [{ room_id: room.room_id, event_id: sent(await widgetHost.sendEvent(room.room_id, "m.room.message", linkCardContent({ body: "" }, externalPost(post)))) }];
        keepMatrixRepost(post.uri, done.events);
      }
      mine.repost = done;
      bump(post, "reblogs", 1);
      acted(post);
      onChange();
    } catch (e) {
      remoteFailed(e, inMatrixOnly() ? () => matrixRepost(post, null, onChange) : null);
    } finally {
      postActionBusy(btn, false);
    }
  }

  // A quote as the user's own account, on its instance: Mastodon's
  // quoted_status_id (4.5 and later) and Pleroma's quote_id. An instance
  // that took neither gets the post's link added, so it still says which.
  async function remoteQuote(login, post, composed) {
    const found = await remoteStatus(login, post);
    const fields = { status: composed.body, quoted_status_id: found.id, quote_id: found.id, media_ids: await remoteMedia(login, composed) };
    const link = post.url || post.uri;
    let status;
    try {
      status = await onInstance.post(login, fields);
    } catch (e) {
      // One that refuses the quote itself (its author's quote policy).
      if (e.status !== 422) throw e;
      return onInstance.post(login, { status: (composed.body ? composed.body + "\n\n" : "") + link, media_ids: fields.media_ids });
    }
    if (!status.quote && !obj(status.pleroma).quote && !obj(status.pleroma).quote_id) {
      await onInstance.edit(login, status.id, { status: (composed.body ? composed.body + "\n\n" : "") + link, media_ids: fields.media_ids }).catch(() => {});
    }
    return status;
  }

  // A repost without the bridge: a card in the user's profile room.
  async function matrixRepost(post, btn, onChange) {
    const mine = post.mine || (post.mine = { like: null, repost: null, reactions: [] });
    postActionBusy(btn, true);
    try {
      await askPostCaps();
      if (mine.repost) {
        await redactAll(mine.repost.events || []);
        mine.repost = null;
        keepMatrixRepost(post.uri, null);
        bump(post, "reblogs", -1);
      } else {
        const room = await matrixRepostRoom();
        if (!room) { needProfileToRepost(post, onChange); return; }
        if (!canSend("m.room.message")) throw new Error("Your Matrix client didn't allow this widget to post for you.");
        const events = [{ room_id: room.room_id, event_id: sent(await widgetHost.sendEvent(room.room_id, "m.room.message", linkCardContent({ body: "" }, externalPost(post)))) }];
        mine.repost = { events: events };
        keepMatrixRepost(post.uri, events);
        bump(post, "reblogs", 1);
      }
      onChange();
    } catch (e) {
      toast(e.message || String(e), false);
    } finally {
      postActionBusy(btn, false);
    }
  }

  // A quote, to a room the user picks ("Your Profile" first). Without words
  // it's a plain repost there.
  async function openQuote(post, onChange, initial) {
    const viaBridge = actingViaBridge();
    const login = actingRemote();
    if (!viaBridge && !login && !inMatrixOnly()) { needSignIn("quote posts"); return; }
    // As the user's own account: on its instance, in Matrix, or both.
    const where = login ? await askShareTarget("Quote", login) : { matrix: true };
    if (!where) return;
    if (!where.matrix) { openNetworkQuote(login, post, onChange, initial); return; }
    await askPostCaps();
    const me = ctx.matrix_user_id;
    const profileRoom = viaBridge ? ctx.profile_room : ((await myMatrixProfile()) || {}).room_id;
    const roomsLoaded = postableRooms(me, profileRoom).catch(() => []);
    let target = null;
    const label = el("span", { class: "text", text: "Select a room" });
    const pic = el("span", {}, [avatarEl("", "?", "")]);
    function setTarget(r) {
      target = r;
      label.textContent = r.room_id === profileRoom ? "Your Profile" : r.name;
      pic.replaceChildren(mxcAvatar(r.avatar, r.name, ""));
    }
    let composer = null;
    const postTo = el("button", { type: "button", class: "post-to-btn", onclick: async () => {
      composer.suspend();
      const r = await pickPostRoom(await roomsLoaded);
      composer.resume();
      if (r) setTarget(r);
    } }, [pic, label, icon("chevron-down")]);
    roomsLoaded.then((rooms) => {
      if (target) return;
      const first = rooms.find((r) => r.room_id === profileRoom) || rooms.find((r) => r.social) || rooms[0];
      if (first) setTarget(first);
    });
    // Already posted there by a send that then failed in Matrix.
    let onNetwork = false;
    composer = composerModal({
      failed: (problem) => onNetwork ? "Posted on " + login.domain + ", but not in Matrix (" + problem + "). Send again to post it there only." : problem,
      title: "Quote post", placeholder: "Add your comment…", rows: 3, preview: previewOf(post), allowEmpty: true, initial: initial,
      footer: el("div", { class: "post-to" }, [el("span", { text: "Post to:" }), postTo]),
      sendLabel: (text, hasFile) => text.trim() || hasFile ? "Quote Post" : "Repost", packs: myPacks(), attach: (file) => widgetHost.upload(file),
      onSend: async (composed) => {
        if (!target) throw new Error("Choose a room to post to.");
        if (!canSend("m.room.message")) throw new Error("Your Matrix client didn't allow this widget to post for you.");
        const mine = post.mine || (post.mine = { like: null, repost: null, reactions: [] });
        // On the network first: if that fails, nothing went to Matrix.
        if (where.network && !onNetwork) {
          if (saysSomething(composed)) await remoteQuote(login, post, composed);
          else if (!(mine.repost && mine.repost.network)) {
            const found = await remoteStatus(login, post);
            if (!found.reblogged) await onInstance.reblog(login, found.id, false);
            found.reblogged = true;
          }
          onNetwork = true;
        }
        if (!viaBridge) {
          const id = sent(await widgetHost.sendEvent(target.room_id, "m.room.message", linkCardContent(composed, externalPost(post))));
          if (!saysSomething(composed) && !(mine.repost && mine.repost.events)) {
            const had = !!mine.repost;
            mine.repost = Object.assign({}, mine.repost, { events: [{ room_id: target.room_id, event_id: id }] }, where.network ? { network: true } : {});
            keepMatrixRepost(post.uri, mine.repost.events);
            if (!had) bump(post, "reblogs", 1);
            acted(post);
          }
          toast(saysSomething(composed) ? "Quoted." : "Reposted.", true);
          onChange();
          return;
        }
        const p = await preparePost(post, "quote");
        const content = saysSomething(composed) ? quoteContent(composed, p) : repostContent(p);
        const id = sent(await widgetHost.sendEvent(target.room_id, "m.room.message", content));
        const events = [{ room_id: target.room_id, event_id: id }];
        if (p.member && canSend("m.reaction")) {
          const r = await widgetHost.sendEvent(p.room_id, "m.reaction", { "m.relates_to": { rel_type: "m.annotation", event_id: p.event_id, key: REPOST_KEY } });
          if (!widgetError(r)) events.push({ room_id: p.room_id, event_id: r.event_id });
        }
        if (!saysSomething(composed) && !mine.repost) { mine.repost = { events: events }; bump(post, "reblogs", 1); acted(post); }
        toast(saysSomething(composed) ? "Quoted." : "Reposted.", true);
        onChange();
      },
    });
    composer.open();
  }

  // A quote on the account's instance only: no room to pick.
  function openNetworkQuote(login, post, onChange, initial) {
    composerModal({
      title: "Quote post", placeholder: "Add your comment\u2026", rows: 3, preview: previewOf(post), allowEmpty: true, initial: initial,
      footer: el("span", { class: "muted small", text: "As " + (login.handle || "you") + " on " + login.domain }),
      sendLabel: (text, hasFile) => text.trim() || hasFile ? "Quote Post" : "Repost", attach: () => null,
      onSend: async (composed) => {
        const mine = post.mine || (post.mine = remoteMine(post, login));
        if (saysSomething(composed)) {
          await remoteQuote(login, post, composed);
          toast("Quoted.", true);
        } else {
          const found = await remoteStatus(login, post);
          if (!found.reblogged) await onInstance.reblog(login, found.id, false);
          found.reblogged = true;
          if (!mine.repost) bump(post, "reblogs", 1);
          mine.repost = Object.assign({}, mine.repost, { network: true });
          acted(post);
          toast("Reposted.", true);
        }
        onChange();
      },
    }).open();
  }

  // Who a reply sent from here shows as until the thread has it: the
  // account acting (login: the user's own network account).
  function sentAs(login) {
    if (login) return { name: login.handle || login.domain, handle: (login.handle || "") + "@" + login.domain };
    const a = identityState.active || (ctx && ctx.profile) || {};
    return { name: a.display_name || a.handle, handle: a.handle, avatar: a.icon_url || a.avatar_url };
  }
  // A reply sent: shown at once under the post in its open thread.
  function replySent(post, composed, login) {
    keepSentReply(post.uri, composed, sentAs(login));
    if (threadView) render();
  }

  // A reply as the user's own account, on its instance only, with its
  // content warning and who may see it.
  function openNetworkReply(login, post, onChange) {
    const options = remoteReplyOptions();
    // Their handle as the account's instance writes it: without its own domain.
    const full = post.author.handle || "", ownSuffix = "@" + login.domain;
    const handle = full.endsWith(ownSuffix) ? full.slice(0, -ownSuffix.length) : full;
    composerModal({
      title: "Reply to " + (post.author.display_name || post.author.handle), placeholder: "Write a reply\u2026", rows: 4,
      preview: previewOf(post), previewFirst: true, extra: options.node, initial: handle ? handle + " " : "",
      footer: el("span", { class: "muted small", text: "As " + (login.handle || "you") + " on " + login.domain }),
      sendLabel: () => "Reply", attach: () => null,
      onSend: async (composed) => {
        const found = await remoteStatus(login, post);
        await onInstance.post(login, Object.assign({ status: composed.body, in_reply_to_id: found.id, media_ids: await remoteMedia(login, composed) }, options.fields()));
        bump(post, "replies", 1);
        replySent(post, composed, login);
        toast("Replied.", true);
        onChange();
      },
    }).open();
  }

  // A reply: sent by the user in the post's thread when they are in its
  // room, otherwise by the bridge for them (with their name and picture).
  // With a Profile Room, optionally also cross-posted there (Haven's
  // crossPostReplies), only once the reply itself has gone out.
  const CROSS_POST_KEY = "fediverse-bridge-cross-post-replies";
  function openReply(post, onChange) {
    const login = actingRemote();
    if (login) { openNetworkReply(login, post, onChange); return; }
    if (!actingViaBridge()) { needSignIn("reply"); return; }
    askPostCaps();
    let crossPost = !!recall(CROSS_POST_KEY).on;
    const extra = ctx.profile_room
      ? checkRow("Also post this reply to your profile", crossPost, (on) => { crossPost = on; remember(CROSS_POST_KEY, { on: on }); })
      : null;
    composerModal({
      title: "Reply to " + (post.author.display_name || post.author.handle), placeholder: "Write a reply\u2026", rows: 4,
      preview: previewOf(post), previewFirst: true, extra: extra, sendLabel: () => "Reply", packs: myPacks(), attach: (file) => widgetHost.upload(file),
      onSend: async (composed) => {
        await askPostCaps();
        let p;
        try {
          p = await preparePost(post, "reply");
          if (p.member && canSend("m.room.message")) {
            sent(await widgetHost.sendEvent(p.room_id, "m.room.message", replyContent(composed, p.thread_root, p.event_id)));
          } else {
            await patiently(() => api("/widget/api/post/reply", { method: "POST", body: { uri: post.uri, content: composed, seen_on: post.local_domain || undefined, local_id: post.local_id || undefined } }));
          }
        } catch (e) {
          if (!e.blockedBy) throw e;
          // Its server refuses this bridge: a quote is offered instead, once
          // this dialog has closed.
          setTimeout(() => cantReply(post, onChange, e.message, composed.body), 0);
          return;
        }
        bump(post, "replies", 1);
        replySent(post, composed, null);
        if (crossPost && ctx.profile_room && canSend("m.room.message")) {
          const r = await widgetHost.sendEvent(ctx.profile_room, "m.room.message", replyRecordContent(composed, p));
          if (widgetError(r)) toast("Replied, but it couldn't be posted to your profile: " + widgetError(r), false);
          else toast("Replied, and posted to your profile.", true);
        } else {
          toast("Replied.", true);
        }
        onChange();
      },
    }).open();
  }
  // The user's own posts: Edit and Delete. Through the bridge, a post the
  // user sent in Matrix is changed by their client through the widget API;
  // a reply the bridge sent for them (post/reply), by the bridge. As their
  // own account, on its instance.
  function ownOnNetwork(post, login) {
    const handle = (post.author.handle || "").toLowerCase(), own = (login.handle || "").toLowerCase();
    return !!own && (handle === own + "@" + login.domain.toLowerCase() || (post.local_domain === login.domain && handle === own));
  }
  function ownMenu(post, onChange) {
    const login = actingRemote();
    const mine = post.mine || {};
    if (login ? !ownOnNetwork(post, login) : !(actingViaBridge() && mine.own)) return null;
    return moreMenu([
      { label: "Edit", run: () => (login ? editOnNetwork(login, post, onChange) : editOwn(post, onChange)) },
      { label: "Delete", danger: true, confirm: { title: "Delete this post?", text: "It's taken down on the fediverse and in Matrix.", button: "Delete", danger: true },
        run: () => (login ? deleteOnNetwork(login, post, onChange) : deleteOwn(post, onChange)).catch((e) => toast(e.message, false)) },
    ], "Your post");
  }
  function ownAsked(post) {
    return api("/widget/api/post/own", { method: "POST", body: { uri: post.uri } });
  }
  async function editOwn(post, onChange) {
    let own;
    try { own = await ownAsked(post); } catch (e) { toast(e.message, false); return; }
    if (!own.editable) { toast("Edit this one in your Matrix client.", false); return; }
    composerModal({
      title: "Edit your post", placeholder: own.media ? "Caption (optional)" : "Write something…", rows: 4,
      initial: own.body, packs: myPacks(), sendLabel: () => "Save",
      onSend: async (composed) => {
        if (!own.media && !composed.body) throw new Error("Write something first.");
        if (own.by === "user") {
          await askPostCaps();
          if (!canSend("m.room.message")) throw new Error("Your Matrix client didn't allow this widget to edit it.");
          sent(await widgetHost.sendEvent(own.room_id, "m.room.message", editContent(composed, own.event_id, own.media)));
        } else {
          await patiently(() => api("/widget/api/post/edit", { method: "POST", body: { uri: post.uri, content: composed } }));
        }
        post.content_html = composed.format ? composed.formatted_body : textHtml(composed.body);
        toast("Edited. The fediverse sees it in a moment.", true);
        onChange();
      },
    }).open();
  }
  async function deleteOwn(post, onChange) {
    const own = await ownAsked(post);
    if (own.by === "user") {
      await askPostCaps();
      if (!canSend("m.room.redaction")) throw new Error("Your Matrix client didn't allow this widget to delete it.");
      sent(await widgetHost.redact(own.room_id, own.event_id));
    } else {
      await patiently(() => api("/widget/api/post/delete", { method: "POST", body: { uri: post.uri } }));
    }
    post.deleted = true;
    toast("Deleted.", true);
    onChange();
  }
  async function editOnNetwork(login, post, onChange) {
    let found, source, status;
    try {
      found = await remoteStatus(login, post);
      [source, status] = await Promise.all([onInstance.source(login, found.id), onInstance.status(login, found.id)]);
    } catch (e) { toast(e.message, false); return; }
    const media = (status.media_attachments || []).map((m) => m.id).filter((id) => typeof id === "string");
    composerModal({
      title: "Edit your post", placeholder: "Write something…", rows: 4, initial: typeof source.text === "string" ? source.text : "",
      footer: el("span", { class: "muted small", text: "As " + (login.handle || "you") + " on " + login.domain }),
      sendLabel: () => "Save",
      onSend: async (composed) => {
        if (!composed.body && !media.length) throw new Error("Write something first.");
        const fresh = await onInstance.edit(login, found.id, { status: composed.body, spoiler_text: source.spoiler_text || "", sensitive: !!status.sensitive, media_ids: media });
        const shown = directStatus(fresh, login.domain);
        if (shown) post.content_html = shown.content_html;
        toast("Edited.", true);
        onChange();
      },
    }).open();
  }
  async function deleteOnNetwork(login, post, onChange) {
    const found = await remoteStatus(login, post);
    await onInstance.remove(login, found.id);
    post.deleted = true;
    toast("Deleted on " + login.domain + ".", true);
    onChange();
  }

  function cantReply(post, onChange, why, text) {
    choiceModal("You can't reply to this post", why + " You can still quote it to your own followers.", [
      { label: "Cancel" },
      { label: "Quote Post", primary: true, run: () => openQuote(post, onChange, text) },
    ]);
  }

  // -- the reactions under a post, which add one or take the user's back --

  const strip = (name) => String(name || "").replace(/^:+|:+$/g, "");
  // The user's reaction a pill stands for, through the bridge, if any.
  function ownReaction(post, r) {
    const mine = post.mine || {};
    if (!r.url) return r.name === LIKE_KEY ? mine.like : (mine.reactions || []).find((m) => m.key === r.name) || null;
    return (mine.reactions || []).find((m) => (m.url && m.url === r.url) || m.key === r.url || (m.name && strip(m.name) === strip(r.name))) || null;
  }
  // One more or one fewer on a pill, gone at none.
  function countPill(post, r, mine) {
    r.count = Math.max(0, (r.count || 0) + (mine ? 1 : -1));
    r.me = mine;
    const all = post.reactions || (post.reactions = []);
    if (mine && !all.includes(r)) all.push(r);
    if (!r.count) post.reactions = all.filter((x) => x !== r);
  }
  async function pillReact(post, r, btn, onChange) {
    const login = actingRemote();
    if (login) { remoteReact(login, post, r, btn, onChange); return; }
    const had = !!ownReaction(post, r);
    let key = r.name, shortcode = null;
    if (had) key = r.name === LIKE_KEY && !r.url ? LIKE_KEY : ownReaction(post, r).key || key;
    else if (r.url && r.url.startsWith("mxc://")) { key = r.url; shortcode = ":" + strip(r.name).split("@")[0] + ":"; }
    else if (r.url) {
      key = r.url;
      shortcode = ":" + strip(r.name).split("@")[0] + ":";
      // In the post's room: as the bridge's Matrix copy of it, where it has one.
      const mine = post.mine || {};
      if (post.matrix_room_id && mine.member && canSend("m.reaction")) {
        try { const copy = await api("/widget/api/post/emoji", { method: "POST", body: { url: r.url } }); if (copy && copy.mxc) key = copy.mxc; } catch (e) { /* by its address, then */ }
      }
    }
    await react(post, btn, onChange, key, shortcode, r.url && !had ? r.url : null);
    const has = !!ownReaction(post, r);
    if (has !== had) { countPill(post, r, has); onChange(); }
  }

  // As the user's own account: Pleroma and Akkoma take reactions (their
  // own API), Mastodon doesn't.
  const REMOTE_REACTING = ["pleroma", "akkoma"];
  const softwareWaits = new Map();
  // true, false, or undefined while it's being found out (onChange then).
  function remoteReacts(login, onChange) {
    const kept = recall(SOFTWARE_KEY)[login.domain];
    if (Array.isArray(kept)) return REMOTE_REACTING.includes(kept[0]);
    if (!softwareWaits.has(login.domain)) {
      softwareWaits.set(login.domain, []);
      familyOf(login.domain, bridgeSoftware).catch(() => null).then(() => {
        const waiting = softwareWaits.get(login.domain) || [];
        if (!Array.isArray(recall(SOFTWARE_KEY)[login.domain])) remember(SOFTWARE_KEY, Object.assign(recall(SOFTWARE_KEY), { [login.domain]: ["", Date.now()] }));
        softwareWaits.set(login.domain, []);
        waiting.forEach((f) => f());
      });
    }
    softwareWaits.get(login.domain).push(onChange);
    return undefined;
  }
  // Pills the user reacted to as their own account, by post.
  const remoteMe = new Map();
  function remoteReacted(post, r) { return !!(remoteMe.get(post.uri) || {})[r.name]; }
  async function remoteReact(login, post, r, btn, onChange) {
    postActionBusy(btn, true);
    try {
      const found = await remoteStatus(login, post);
      const status = await onInstance.status(login, found.id);
      const theirs = list(obj(obj(status).pleroma).emoji_reactions).filter(isObject);
      const match = theirs.find((x) => r.url ? x.url === r.url || strip(x.name).split("@")[0] === strip(r.name) : x.name === r.name);
      const name = match ? match.name : r.url ? null : r.name;
      if (!name) throw new Error(login.domain + " doesn't have this emoji.");
      const undo = !!(match && match.me);
      await onInstance.react(login, found.id, name, undo);
      const me = remoteMe.get(post.uri) || {};
      me[r.name] = !undo;
      remoteMe.set(post.uri, me);
      countPill(post, (post.reactions || []).find((x) => x.name === r.name && x.url === r.url) || r, !undo);
      acted(post);
      onChange();
    } catch (e) {
      remoteFailed(e);
    } finally {
      postActionBusy(btn, false);
    }
  }

  function buttonsFor(post, onChange) {
    wantMine(post, onChange);
    const login = actingRemote();
    if (post.mine === undefined && login) {
      const act = myActs.get(post.uri);
      post.mine = act && performance.now() - act.at < 120000 ? Object.assign({}, act.mine) : remoteMine(post, login);
    }
    if (post.mine === undefined && inMatrixOnly()) post.mine = { like: null, repost: matrixRepostOf(post.uri), reactions: [] };
    const counts = post.counts || { replies: 0, reblogs: 0, favourites: 0 };
    const mine = post.mine || {};
    // The reaction picker only where a reaction can land: the post's room in
    // Matrix, or a server that takes reactions.
    // As one's own account, where its instance takes reactions: plain
    // emoji (Matrix's image packs aren't the instance's).
    const remoteOk = login ? remoteReacts(login, onChange) : null;
    const picker = login ? (remoteOk ? () => ({
      packs: Promise.resolve([]),
      chosen: new Set((post.reactions || []).filter((r) => !r.url && remoteReacted(post, r)).map((r) => r.name)),
      onPick: (choice) => remoteReact(login, post, (post.reactions || []).find((r) => !r.url && r.name === choice.key) || { name: choice.key, url: null, count: 0 }, null, onChange),
    }) : null) : actingViaBridge() && (mine.member || mine.reacts) ? () => ({
      packs: mine.member || mine.reacts ? myPacks() : [],
      chosen: new Set((mine.reactions || []).map((r) => r.key).concat(mine.like ? [LIKE_KEY] : [])),
      onPick: (choice) => react(post, null, onChange, choice.key, choice.shortcode),
    }) : null;
    // Otherwise React (and the reactions under the post) are grayed, saying why.
    const reactOff = picker ? null
      : login ? (remoteOk === undefined ? "Checking whether " + login.domain + " takes reactions\u2026" : login.domain + " doesn't take emoji reactions.")
      : !actingViaBridge() ? "Sign in to the bridge to react."
      : post.mine === undefined ? "Checking whether " + (post.instance || "its server") + " takes reactions\u2026"
      : (post.instance || "Its server") + " doesn't take emoji reactions.";
    post.reacting = { usable: !!picker, off: reactOff, login: login };
    return postButtons({
      replies: counts.replies, reposts: counts.reblogs, likes: counts.favourites,
      liked: !!mine.like, reposted: !!mine.repost, picker: picker, reactOff: reactOff,
      onReply: () => openReply(post, onChange),
      onRepost: (btn) => repost(post, btn, onChange),
      onQuote: () => openQuote(post, onChange),
      onLike: (btn) => react(post, btn, onChange, LIKE_KEY),
    });
  }

  // Cards drawn before the context came, which says who may import.
  let drawnEarly = [];
  function contextKnown() {
    const early = drawnEarly;
    drawnEarly = [];
    if (ctx.can_import !== hints.can_import) early.forEach((redraw) => redraw());
  }
  // old: the post's card so far, changed in place where possible (postCard).
  function renderPostCard(post, onChange, opts, old) {
    if (post.deleted) return el("div", { class: "post-card post-gone muted", text: "You deleted this post." });
    if (!ctx) drawnEarly.push(onChange);
    if (post.lookup) {
      const lookup = post.lookup;
      post.lookup = null;
      lookup.then((found) => { if (found) onChange(); });
    }
    const focused = !!(opts && opts.focused);
    const open = () => openThreadView(post.uri, opts && opts.knownChildUri, post.local_id, post.local_domain, post.reactions);
    // A Misskey-family author has no actor id in a timeline (see
    // _misskey_actor_id): openAccountProfile looks it up from the handle.
    const opener = (who) => (who.actor_id || who.handle || who.local) ? () => openAccountProfile(who.actor_id, who.handle, who.local) : null;
    const relations = [];
    // Not in a thread where the post it answers shows just above.
    if (post.in_reply_to && !(opts && opts.inThread)) {
      const hint = post.reply_hint_display_name || post.reply_hint_handle;
      relations.push(relationLine("↩", "reply to", hint || "", post.reply_hint_display_name ? post.reply_hint_display_name_html : "", hint ? "'s post" : " a post", open));
    }
    const b = post.boosted_by;
    const buttons = buttonsFor(post, onChange), reacting = post.reacting || {};
    const pills = (post.reactions || []).map((r) => Object.assign({}, r, {
      me: !!r.me || (reacting.login ? remoteReacted(post, r) : !!ownReaction(post, r)),
    }));
    return postCard({
      avatar: post.author.avatar_url, name: post.author.display_name, nameHtml: post.author.display_name_html,
      handle: post.author.handle, onAuthor: opener(post.author),
      repostedBy: b ? { avatar: b.avatar_url, name: b.display_name || b.handle, nameHtml: b.display_name_html, handle: b.handle, onclick: opener(b) } : null,
      time: post.created_at, url: post.url, openTitle: "Open on " + (post.instance || "their instance"),
      relations: relations, html: post.content_html, focused: focused, onOpen: open,
      // full_url is the full-resolution file; url may be a smaller preview.
      media: (post.media || []).map((m) => ({ type: m.type, url: m.url, full: m.full_url, description: m.description })),
      reactions: pills,
      onReactPill: reacting.usable ? (r, btn) => pillReact(post, (post.reactions || []).find((x) => x.name === r.name && x.url === r.url) || r, btn, onChange) : null,
      reactOff: reacting.off,
      // A real link: the matrix.to click listener (MSC2931 navigate) only
      // handles those.
      actions: buttons.concat([ownMenu(post, onChange)]),
      // Import, or Open in Matrix once it's there: by the time.
      topActions: [post.already_imported && !outsider && !bridge.absent
        ? postOpenInMatrix(matrixToUrl(post.matrix_room_id, post.matrix_event_id), post.just_imported)
        : known().can_import
          ? postAction("download", "Import to Matrix", (e) => importPost(post, e.currentTarget, onChange)) : null],
    }, old);
  }

  // -- where posts come from: the instance itself if the user allows it, or else the bridge --

  const permission = sourcePermission("fediverse-bridge-sources", "Load posts straight from these instances?",
    () => "Their posts, threads and profiles can come straight from the instances below. Each then sees your IP address, as they already do for the pictures and videos you see. " + (outsider ? "They can't be shown here otherwise." : "Otherwise this bridge's server loads them for you."),
    () => outsider ? "Don't load" : "Use this server",
    (skipped) => { skipped.forEach((d) => instances.set(d, false)); if (refreshHomeMenu) refreshHomeMenu(); },
    { title: "Continue without any?", text: "None of these instances will be used. You can switch them back on in the list on Home, or add the ones you want there with Add instance." });

  // Instances the user is signed in to through the bridge, which then loads
  // them, unless they are signed in from this browser too.
  const BRIDGE_LOGINS_KEY = "fediverse-bridge-bridge-logins";
  function loadBridgeLogins() {
    return api("/widget/api/browse/login/list").then((data) => {
      remember(BRIDGE_LOGINS_KEY, { domains: data.logins.map((l) => l.domain) });
      return data.logins;
    });
  }
  let bridgeLoginsAsked = null;
  async function bridgeLoginDomains() {
    if (!bridgeLoginsAsked) bridgeLoginsAsked = loadBridgeLogins().catch(() => { bridgeLoginsAsked = null; });
    const last = recall(BRIDGE_LOGINS_KEY).domains;
    if (Array.isArray(last)) return last;
    await bridgeLoginsAsked;
    return list(recall(BRIDGE_LOGINS_KEY).domains);
  }

  // Which instances there are is in the context, or what the last visit left.
  let contextLoaded;
  const contextReady = new Promise((resolve) => { contextLoaded = resolve; });
  async function instancesKnown() { if (!Array.isArray(known().default_timeline_domains)) await contextReady; }

  // Which of domains the page may load itself, asking about new ones.
  async function directDomains(domains) {
    await instancesKnown();
    const others = domains.filter((d) => isDomain(d) && d !== known().domain);
    if (!others.length) return [];
    const viaBridge = await bridgeLoginDomains();
    const able = others.filter((d) => browserLogins.token(d) || !viaBridge.includes(d));
    const unanswered = able.filter((d) => permission.choice([d]) === null);
    if (unanswered.length) {
      await signedIn(); // what is asked depends on who they are
      await permission.ask(unanswered);
    }
    return able.filter((d) => permission.choice([d]) === true);
  }
  async function signedIn() { if (!sessionId && signIn) await signIn.done.catch(() => {}); }
  // An outsider (no bridge, or no profile on it) has nothing to fall back
  // on: say why the instance's posts didn't come, not that a bridge is missing.
  async function onlyDirect(domain, failure) {
    await signedIn();
    if (!outsider) return;
    if (failure) throw failure;
    throw new Error(domain && permission.choice([domain]) === false
      ? "Posts load straight from the instances you allow, and " + domain + " isn't one. Allow it in Settings to see them."
      : "Posts load straight from the instances you allow. Allow some in Settings to see them.");
  }
  const bridgeSoftware = (domain) => api("/widget/api/browse/software?domain=" + encodeURIComponent(domain));

  // {supported, needs_login, posts, next_max_id}; throws DirectFailure.
  async function directTimeline(domain, scope, cursor, timeout) {
    const family = await familyOf(domain, bridgeSoftware);
    if (!family) return { supported: false, needs_login: false, posts: [], next_max_id: "" };
    const token = browserLogins.token(domain);
    try {
      const page = await direct.timeline(domain, family, scope === "home" ? "home" : scope === "local", cursor, token, timeout);
      lookUpInMatrix(page.posts);
      return { supported: true, needs_login: false, posts: page.posts, next_max_id: page.next };
    } catch (e) {
      if (!(e instanceof NeedsLogin)) throw e;
      const posted = browserLogins.posting().some((a) => a.domain === domain);
      if (token && e.status === 401) browserLogins.drop(domain);
      return { supported: true, needs_login: true, posted: posted, posts: [], next_max_id: "" };
    }
  }
  async function loadTimeline(domain, scope, cursor) {
    // Whom the account signed in here follows: only the instance has it.
    if (scope === "home") {
      if (!browserLogins.token(domain)) return { supported: true, needs_login: true, posts: [], next_max_id: "" };
      return directTimeline(domain, scope, cursor);
    }
    let failure = null;
    if ((await directDomains([domain])).length) {
      try { return await directTimeline(domain, scope, cursor); } catch (e) { failure = e; /* the bridge may do better */ }
    }
    await onlyDirect(domain, failure);
    return api("/widget/api/browse/timeline?domain=" + encodeURIComponent(domain) + "&scope=" + scope + (cursor ? "&max_id=" + encodeURIComponent(cursor) : ""));
  }

  // All Instances: what the page may load itself and what the bridge does,
  // merged as browse_home merges. scope "local": each instance's local
  // timeline, else its federated one.
  async function loadHome(cursorMap, scope) {
    scope = scope === "local" ? "local" : "federated";
    await instancesKnown();
    let cursors = {};
    try { cursors = cursorMap ? JSON.parse(cursorMap) : {}; } catch (e) {}
    const usable = () => instances.enabled().filter((d) => d !== known().domain && (!cursorMap || cursors[d]));
    const own = await directDomains(usable());
    const wanted = usable(); // less any just switched off
    const out = { supported: false, none: !wanted.length, needs_login_domains: [], timed_out_domains: [], posts: [], next: {} };
    async function viaBridge(domains) {
      if (!domains.length) return;
      await signedIn();
      if (outsider) {
        if (!own.length) throw new Error("Posts load straight from the instances you allow. Allow some in Settings to see them.");
        out.timed_out_domains.push(...domains.filter((d) => own.includes(d)));
        return;
      }
      const data = await api("/widget/api/browse/home?domains=" + encodeURIComponent(domains.join(",")) + "&max_id_map=" + encodeURIComponent(JSON.stringify(cursors)) + "&scope=" + scope);
      out.supported = out.supported || data.supported;
      out.needs_login_domains.push(...data.needs_login_domains);
      out.timed_out_domains.push(...data.timed_out_domains);
      out.posts.push(...data.posts);
      Object.assign(out.next, data.next_max_id_map ? JSON.parse(data.next_max_id_map) : {});
    }
    const failed = [];
    const bridged = viaBridge(wanted.filter((d) => !own.includes(d)));
    bridged.catch(() => {});
    await Promise.all(own.filter((d) => wanted.includes(d)).map(async (d) => {
      try {
        const page = await directTimeline(d, scope, cursors[d] || "", 8000);
        out.supported = out.supported || page.supported;
        if (page.needs_login) out.needs_login_domains.push(d);
        out.posts.push(...page.posts);
        if (page.next_max_id) out.next[d] = page.next_max_id;
      } catch (e) { failed.push(d); }
    }));
    await bridged;
    await viaBridge(failed);
    out.posts.sort((a, b) => (a.created_at || "") < (b.created_at || "") ? 1 : -1);
    return Object.assign(out, { next_max_id_map: Object.keys(out.next).length ? JSON.stringify(out.next) : "" });
  }

  // Which of posts are in Matrix isn't waited for: each card is told
  // (renderPostCard) if its post turns out to be.
  // Only for those signed in to the bridge: a post's Matrix copy is theirs
  // to act on, never shown to anyone else (the bridge refuses them anyway).
  function lookUpInMatrix(posts) {
    if (!posts.length || outsider || bridge.absent) return;
    const answer = api("/widget/api/known/posts", { method: "POST", body: { uris: posts.map((p) => p.uri) } })
      .then((data) => data.known, () => ({}));
    posts.forEach((post) => {
      post.lookup = answer.then((found) => {
        const there = Object.prototype.hasOwnProperty.call(found, post.uri) ? found[post.uri] : null;
        if (there) Object.assign(post, { already_imported: true, matrix_room_id: there.room_id, matrix_event_id: there.event_id });
        return !!there;
      });
    });
  }

  async function loadThread(view, query) {
    const viaBridge = (failure) => onlyDirect(view.localDomain, failure).then(() => api("/widget/api/browse/thread?" + query));
    if (!view.localId || !view.localDomain || !(await directDomains([view.localDomain])).length) return viaBridge();
    let thread;
    try { thread = await direct.thread(view.localDomain, view.localId, browserLogins.token(view.localDomain)); } catch (e) { return viaBridge(e); }
    // The bridge also asks the post's own instance.
    if (thread.missing) { try { return await viaBridge(); } catch (e) {} }
    lookUpInMatrix(thread.ancestors.concat([thread.post], thread.replies, thread.replies.map((r) => r.op_reply)).filter(Boolean));
    return thread;
  }

  // local: {id, domain} of an account of the instance's own.
  async function loadProfile(actorId, local) {
    let failure = null;
    if (local && (await directDomains([local.domain])).length) {
      try {
        const profile = await direct.profile(local.domain, local.id, browserLogins.token(local.domain));
        return Object.assign(profile, await api("/widget/api/known/account?actor_id=" + encodeURIComponent(profile.actor_id)).catch((e) => { if (!outsider) throw e; return {}; }));
      } catch (e) { failure = e; /* the bridge may do better */ }
    }
    if (!actorId) throw new Error("Couldn't load that profile.");
    await onlyDirect(local && local.domain, failure);
    return api("/widget/api/browse/profile?actor_id=" + encodeURIComponent(actorId));
  }

  async function loadSearch(q, domain) {
    let failure = null;
    if ((outsider || !q.replace(/^@/, "").includes("@")) && (await directDomains([domain])).length) {
      try {
        const family = await familyOf(domain, bridgeSoftware);
        return { accounts: family ? await direct.search(domain, family, q, browserLogins.token(domain)) : [] };
      } catch (e) { failure = e; /* the bridge may do better */ }
    }
    await onlyDirect(domain, failure);
    return api("/widget/api/browse/search?q=" + encodeURIComponent(q) + "&domain=" + encodeURIComponent(domain));
  }

  let homeState = null;
  let refreshHome = null; // redraws the Home feed on screen
  let refreshHomeMenu = null; // and its menu, once ctx is there

  // -- Browse instance picker: homeserver + admin shortlist + the user's
  // own remembered instances, kept in this browser and, for the user, on
  // the bridge (syncPrefs), so they come along to any app or device. -------

  const BROWSE_INSTANCES_STORAGE_KEY = "fediverse-bridge-browse-instances";

  const instances = sourceList(BROWSE_INSTANCES_STORAGE_KEY, "fediverse-bridge-instance-state",
    () => (known().default_timeline_domains || []).filter((d) => typeof d === "string" && d), "instances");
  let refreshHomeList = null; // Home, after the list changed elsewhere
  // The list as the bridge keeps it, drawn wherever it shows.
  function instancesSynced() {
    if (profileView || threadView || createIdentityView || channelView || communityView || groupView) return;
    if (currentTab === "home") { if (homeState && refreshHomeList) refreshHomeList(); }
    else if (currentTab === "settings") render();
  }
  function normalizeDomain(raw) {
    return (raw || "").trim().replace(/^https?:\/\//i, "").replace(/\/.*$/, "");
  }

  // Remembers which dropdown option was last picked -- "" for Whole Known
  // Network, a domain (or FOLLOWING + one) otherwise -- so it's restored on the next visit
  // instead of always resetting. Distinct from BROWSE_INSTANCES_STORAGE_KEY
  // (the instance LIST): this is just the one currently-selected value.
  // localStorage.getItem returns null (not "") for a key that was never
  // set at all, which is exactly how loadBrowseChoice tells "nothing
  // chosen yet, use the given default" apart from "explicitly chose Whole
  // Known Network" (stored as the empty string, not absent).
  const BROWSE_CHOICE_STORAGE_KEY = "fediverse-bridge-browse-domain";

  function loadBrowseChoice(defaultDomain) {
    try {
      const raw = localStorage.getItem(BROWSE_CHOICE_STORAGE_KEY);
      return raw === null ? defaultDomain : raw;
    } catch (e) { return defaultDomain; }
  }
  function saveBrowseChoice(domain) {
    try { localStorage.setItem(BROWSE_CHOICE_STORAGE_KEY, domain); } catch (e) {}
  }

  // The admin's shortlist (bridge.default_timeline_domains) and the user's
  // own instances, then "Add instance". Not the bridge's own domain: it
  // serves no timelines of its own to browse.
  // Ticked ones are in All Instances. The home feed of each account signed
  // in from this browser comes first, and the instances the user is signed
  // in to are always there, in their list or not (ticking one adds it).
  const FOLLOWING = "following:";
  let instancesChanged = false;
  function signedInInstances() {
    const viaBridge = outsider ? [] : list(recall(BRIDGE_LOGINS_KEY).domains).filter(isDomain);
    return [...new Set(browserAccounts().map((a) => a.domain).concat(viaBridge))].filter((d) => d !== known().domain);
  }
  // selected: the option on screen, kept while its sign-in is being renewed.
  function browseInstanceOptions(selected, onAdded, onRemoved) {
    const options = [{ value: "", label: "All Instances" }];
    browserAccounts().forEach((a) => {
      const p = remoteProfile(a);
      options.push({ value: FOLLOWING + a.domain, label: "Following as " + p.handle, avatar: { url: p.avatar, name: p.name } });
    });
    if (selected.startsWith(FOLLOWING) && !options.some((o) => o.value === selected)) options.push({ value: selected, label: "Following on " + selected.slice(FOLLOWING.length) });
    const listed = instances.all().filter((d) => d !== known().domain);
    signedInInstances().filter((d) => !listed.includes(d)).forEach((d) => options.push({
      value: d, label: d, checked: false,
      oncheck: (on) => { if (on) instances.add(d); else instances.set(d, false); instancesChanged = true; },
    }));
    listed.forEach((d) => options.push({
      value: d, label: d, checked: instances.isOn(d),
      oncheck: (on) => { instances.set(d, on); instancesChanged = true; },
      ondelete: (close) => removeBrowseInstance(d, close, () => onRemoved(d)),
    }));
    options.push({ value: "__add__", label: "Add instance…", separated: true, action: () => openAddBrowseInstanceModal(onAdded) });
    options.push({ value: "__reset__", label: "Reset to default…", action: () => openResetInstancesModal(() => onAdded("")) });
    return options;
  }

  function openAddBrowseInstanceModal(onAdded) {
    const body = modalBody("Add an instance to browse");
    const domainInput = el("input", { type: "text", placeholder: "instance.example" });
    body.appendChild(el("div", { class: "row" }, [field("Instance", domainInput)]));
    function submit() {
      const domain = normalizeDomain(domainInput.value);
      if (!domain) return;
      instances.add(domain);
      closeModal();
      onAdded(domain);
    }
    domainInput.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); submit(); } });
    body.appendChild(modalActions([primaryButton("Add", submit)]));
    openModal(body);
    setTimeout(() => domainInput.focus(), 0);
  }

  // Deleting an instance signs the user out of it, which they are warned of
  // first. before() runs if a dialog is about to open.
  async function signedInTo(domains) {
    let viaBridge = list(recall(BRIDGE_LOGINS_KEY).domains);
    try { viaBridge = (await loadBridgeLogins()).map((l) => l.domain); } catch (e) {}
    return domains.filter((d) => browserLogins.token(d) || viaBridge.includes(d));
  }
  function signOutOf(domains) {
    return Promise.all(domains.map((d) => {
      browserLogins.signOut(d);
      return api("/widget/api/browse/login/logout", { method: "POST", body: { domain: d } }).catch(() => {}); // best effort: it's leaving the list either way
    })).then(() => loadBridgeLogins().catch(() => {}));
  }
  async function removeBrowseInstance(domain, before, onRemoved) {
    if (!(await signedInTo([domain])).length) { instances.remove(domain); onRemoved(); return; }
    before();
    const body = modalBody("Remove " + domain + "?");
    body.appendChild(el("div", { class: "sub", text: "You're signed in to " + domain + ". Removing it also removes your sign-in data for it: you'd have to sign in again if you add it back." }));
    body.appendChild(modalActions([
      plainButton("Cancel", closeModal),
      dangerButton("Remove and sign out", (e) => {
        e.target.disabled = true;
        instances.remove(domain);
        signOutOf([domain]).finally(() => { closeModal(); onRemoved(); });
      }),
    ]));
    openModal(body);
  }
  async function openResetInstancesModal(onReset) {
    const own = instances.own(), leaving = await signedInTo(own);
    const body = modalBody("Reset to default?");
    body.appendChild(el("div", { class: "sub", text: "Your list goes back to this bridge's own: those you deleted come back, all are switched on, and those you added are removed" + (own.length ? " (" + own.join(", ") + ")." : ".") }));
    if (leaving.length) body.appendChild(el("div", { class: "sub", text: "This also removes your sign-in data for " + leaving.join(", ") + "." }));
    body.appendChild(modalActions([
      plainButton("Cancel", closeModal),
      dangerButton(leaving.length ? "Reset and sign out" : "Reset", (e) => {
        e.target.disabled = true;
        instances.reset();
        signOutOf(leaving).finally(() => { closeModal(); onReset(); });
      }),
    ]));
    openModal(body);
  }

  // Home opens on the remembered choice if it is still in the list, which
  // needs the admin's shortlist (ctx, or the hints kept from last time).
  function homeReady() { return !!(homeState || Array.isArray(known().default_timeline_domains)); }

  function browsable(domain) { return !!domain && domain !== known().domain && (instances.all().includes(domain) || signedInInstances().includes(domain)); }

  // feed: {mode, domain, scope}.
  function newHomeState(feed) {
    return Object.assign({
      cursor: "", homeCursorMap: "", posts: [], loading: false, done: false, failed: null, unsupported: false,
      needsLogin: false, needsLoginDomains: [], timedOutDomains: [], scrollY: 0,
    }, feed);
  }

  function renderHomeTimeline(app) {
    // Signed out of the one on screen, which was only there for that.
    if (homeState && homeState.mode === "instance" && !homeState.needsLogin && !browsable(homeState.domain)) homeState = null;
    if (!homeState) {
      // All Instances, unless an instance still in the list was picked
      // last time (one gone from it, or the bridge's own domain from
      // before it was left out, goes back to All Instances).
      const remembered = loadBrowseChoice("");
      const following = remembered.startsWith(FOLLOWING) && !!browserLogins.token(remembered.slice(FOLLOWING.length));
      const initialDomain = following ? remembered.slice(FOLLOWING.length) : browsable(remembered) ? remembered : "";
      homeState = newHomeState({ mode: initialDomain ? "instance" : "home", domain: initialDomain, scope: following ? "home" : "federated" });
    }
    const state = homeState;

    const search = searchField("Search @user@instance.org, a name, or paste a post link to import", () => runSearchOrImport());
    const searchInput = search.input;
    const searchResults = el("div", { class: "list" });
    // A new state, so a page of the old feed still loading goes nowhere.
    function restart(changes) {
      homeState = newHomeState(Object.assign({ mode: state.mode, domain: state.domain, scope: state.scope }, changes));
      render();
    }
    // The option picked: "" (All Instances), an instance, or FOLLOWING and
    // the instance of an account signed in from here.
    function switchToDomain(value) {
      const following = value.startsWith(FOLLOWING), d = following ? value.slice(FOLLOWING.length) : value;
      saveBrowseChoice(value);
      restart({ mode: d ? "instance" : "home", domain: d, scope: following ? "home" : state.scope === "home" ? "federated" : state.scope });
    }
    // Deleting the one on screen leaves it; deleting another redraws the menu.
    function removed(d) {
      if (state.domain === d) { switchToDomain(""); return; }
      instancesChanged = true;
      refreshHomeMenu();
      if (!document.querySelector(".dropdown-menu")) applyChanges();
    }
    function applyChanges() {
      if (!instancesChanged) return;
      instancesChanged = false;
      if (state.mode === "home") restart({});
    }
    // Following: the home feed of the account signed in to it from here.
    const ownFeed = state.mode === "instance" && (!!browserLogins.token(state.domain) || (state.needsLogin && state.scope === "home"));
    if (state.scope === "home" && !ownFeed) state.scope = "federated";
    const selected = state.scope === "home" ? FOLLOWING + state.domain : state.domain || "";
    const domainSelect = dropdown(browseInstanceOptions(selected, switchToDomain, removed), selected, switchToDomain, "Instance");
    domainSelect.addEventListener("close", applyChanges);
    refreshHomeMenu = () => domainSelect.setOptions(browseInstanceOptions(selected, switchToDomain, removed));
    refreshHomeList = () => {
      instancesChanged = true;
      refreshHomeMenu();
      if (!document.querySelector(".dropdown-menu")) applyChanges();
    };
    function setScope(value) {
      if (state.scope === value) return;
      if (state.mode === "instance") saveBrowseChoice((value === "home" ? FOLLOWING : "") + state.domain);
      restart({ scope: value });
    }

    async function runSearchOrImport() {
      const q = searchInput.value.trim();
      if (!q) return;
      searchResults.innerHTML = "";
      if (/^https?:\/\//i.test(q)) {
        // Open it in the widget (the same thread view a post click uses)
        // instead of importing it sight unseen -- lets the user look at
        // what they're about to pull in and decide for themselves.
        searchInput.value = "";
        openThreadView(q);
        return;
      }
      searchResults.appendChild(el("div", { class: "muted", text: "Searching…" }));
      try {
        const data = await loadSearch(q, state.domain || (outsider ? instances.enabled()[0] : known().domain) || "");
        searchResults.innerHTML = "";
        if (!data.accounts.length) {
          const text = data.unreachable
            ? data.unreachable + " isn't responding right now, so it couldn't be searched. Try again later."
            : "No accounts found.";
          searchResults.appendChild(el("div", { class: "muted", text }));
          return;
        }
        data.accounts.forEach((a) => {
          searchResults.appendChild(el("div", { class: "list-item clickable", onclick: () => openAccountProfile(a.actor_id) }, [
            avatarEl(a.avatar_url, a.display_name),
            el("div", { class: "meta" }, [
              nameNode("div", "name", a.display_name, a.display_name_html),
              el("div", { class: "handle", text: a.handle }),
            ]),
          ]));
        });
      } catch (err) {
        searchResults.innerHTML = "";
        if (err.undecided) searchResults.appendChild(loadFailed(err, runSearchOrImport)); else toast(err.message, false);
      }
    }
    // One box, two jobs: a handle or name looks accounts up, a pasted link
    // opens that post.
    const browseRow = [domainSelect];
    if (state.mode === "instance" && instances.all().includes(state.domain) && state.domain !== known().domain) {
      browseRow.push(dangerButton("Remove", () => removeBrowseInstance(state.domain, () => {}, () => switchToDomain(""))));
    }
    app.appendChild(el("div", { class: "row" }, [search, primaryButton("Go", runSearchOrImport)]));
    app.appendChild(searchResults);
    app.appendChild(el("div", { class: "row" }, browseRow));
    if (state.mode === "instance") {
      app.appendChild(el("div", { class: "sub small" }, [
        "Browsing " + state.domain + " (" + (state.scope === "home" ? "who you follow" : state.scope) + "). ",
        el("button", { class: "link-btn", type: "button", text: "Back to All Instances", onclick: () => switchToDomain("") }),
      ]));
    }
    app.appendChild(lineTabs([
      ownFeed ? { label: "Following", active: state.scope === "home", onclick: () => setScope("home") } : null,
      { label: "Local", active: state.scope === "local", onclick: () => setScope("local") },
      { label: "Federated", active: state.scope === "federated", onclick: () => setScope("federated") },
    ].filter(Boolean)));

    const feed = el("div", { class: "feed" });
    app.appendChild(feed);
    const sentinel = el("div");
    app.appendChild(sentinel);

    const cards = new Map();
    function feedNodes() {
      const nodes = [];
      // A single explicitly-browsed instance (state.mode === "instance")
      // needing sign-in really does mean "nothing can show here at all" --
      // there's only the one source. Whole Known Network ("home") is
      // different: several sources are merged, so one needing sign-in (or
      // timing out -- see _HOME_FEED_SOURCE_TIMEOUT's own comment) must
      // never hide the posts the OTHER sources already returned. Its
      // banner(s) render unconditionally, above whatever post list there
      // is (even an empty one, while still loading), instead of only
      // appearing in the old "nothing to show at all" branch below.
      if (state.needsLogin && state.mode === "instance") {
        const retry = () => { state.done = false; state.failed = null; state.needsLogin = false; loadMore(); };
        nodes.push(el("div", { class: "placeholder" }, [
          el("div", { class: "sub", text: state.domain + " needs you to be signed in to view this." }),
          // An account that may post is signed in again as one.
          state.posted ? el("div", { class: "row" }, [primaryButton("Sign in again", () => signInToPost(state.domain, () => restart({})))]) : el("div", { class: "row" }, [
            primaryButton("Sign in with OAuth", (e) => startOAuthLogin(state.domain, e.currentTarget, retry)),
            plainButton("Use username/password instead", () => openPasswordLoginForm(state.domain, retry)),
          ]),
        ]));
        return nodes;
      }
      let sourceNoticeShown = false;
      if (state.mode === "home" && state.needsLoginDomains.length) {
        sourceNoticeShown = true;
        const retry = () => { state.done = false; state.failed = null; state.needsLoginDomains = []; loadMore(); };
        nodes.push(el("div", { class: "source-notice" }, [
          el("div", { class: "sub", text: "Some of your feed sources need you to be signed in:" }),
          ...state.needsLoginDomains.map((d) => el("div", { class: "list-item" }, [
            el("span", { class: "grow name", text: d }),
            small(primaryButton("Sign in", () => openSignInModal(d, retry))),
          ])),
        ]));
      }
      if (state.mode === "home" && state.timedOutDomains.length) {
        sourceNoticeShown = true;
        const retry = () => { state.done = false; state.failed = null; state.timedOutDomains = []; loadMore(); };
        nodes.push(el("div", { class: "source-notice" }, [
          el("div", {
            class: "sub",
            text: (state.timedOutDomains.length === 1
              ? state.timedOutDomains[0] + " didn't respond in time."
              : "These sources didn't respond in time: " + state.timedOutDomains.join(", ")),
          }),
          small(plainButton("Retry", retry)),
        ]));
      }
      if (!state.posts.length && !state.loading && !state.failed) {
        if (sourceNoticeShown) return nodes; // already explained why there's nothing (yet)
        nodes.push(el("div", {
          class: "placeholder",
          text: state.mode === "home" && state.none
            ? "No instances are switched on. Tick some in the list above, or add one with Add instance."
            : state.unsupported
            ? "Browsing isn't available there (it doesn't run compatible software, or public preview is turned off)."
            : "Nothing to show yet.",
        }));
        return nodes;
      }
      state.posts.forEach((p) => {
        const onChange = () => { cards.set(p, renderPostCard(p, onChange, null, cards.get(p))); renderFeedList(); };
        if (!cards.has(p)) cards.set(p, renderPostCard(p, onChange));
        nodes.push(cards.get(p));
      });
      if (state.loading && !sessionId && !bridge.absent && state.scope !== "home" && (state.mode !== "instance" || permission.choice([state.domain]) !== true)) nodes.push(connectingNode());
      else if (state.loading) { for (let i = 0; i < 3; i++) nodes.push(skeletonCard()); }
      else if (state.failed) nodes.push(loadFailed(state.failed, retryLoad));
      return nodes;
    }
    function renderFeedList() { syncChildren(feed, feedNodes()); }
    refreshHome = renderFeedList;
    function retryLoad() { state.failed = null; loadMore(); }
    // Answered meanwhile, in Settings.
    if (state.failed && state.failed.undecided && state.failed.answered()) state.failed = null;

    async function loadMore() {
      if (state.loading || state.done || state.failed) return;
      state.loading = true;
      renderFeedList();
      try {
        let data;
        if (state.mode === "home") {
          data = await loadPage(() => loadHome(state.homeCursorMap, state.scope));
          state.homeCursorMap = data.next_max_id_map || "";
          state.done = !data.next_max_id_map;
          state.unsupported = !data.supported;
          state.none = !!data.none;
          state.needsLoginDomains = data.needs_login_domains || [];
          state.timedOutDomains = data.timed_out_domains || [];
        } else {
          data = await loadPage(() => loadTimeline(state.domain, state.scope, state.cursor));
          state.cursor = data.next_max_id || "";
          state.done = !data.next_max_id;
          state.unsupported = !data.supported;
          state.needsLogin = !!data.needs_login;
          state.posted = !!data.posted;
        }
        // "home" mode merges each configured/added instance's OWN
        // federated timeline (see browse_home's own docstring) with no
        // dedup on the backend -- the exact same post, posted or boosted
        // into view by more than one of those instances, previously
        // showed up as two adjacent identical cards (confirmed live
        // 2026-10-29, both carrying the same uri). Drop anything whose
        // uri is already in this feed, checked against every post loaded
        // so far (not just this page), so a duplicate can't resurface a
        // few pages later either -- state.posts always holds the real
        // current URIs across however many times loadMore has already
        // run, regardless of which source(s) ever sent it.
        const seenUris = new Set(state.posts.map((p) => p.uri));
        const freshPosts = data.posts.filter((p) => {
          if (!p.uri || !seenUris.has(p.uri)) { if (p.uri) seenUris.add(p.uri); return true; }
          return false;
        });
        state.posts = state.posts.concat(freshPosts);
      } catch (e) {
        // Previously silent -- a failed load (e.g. this bridge's own
        // widget session expiring mid-use, before api()'s own retry-once
        // fix existed/if that retry also fails) just marked the feed
        // "done" with zero explanation, rendering as a bare "Nothing to
        // show yet" indistinguishable from an instance that's genuinely
        // empty (confirmed live 2026-10-25). Not "done" either: one failed
        // page would end the feed for good. The list ends with the reason
        // and a Try again button instead.
        state.failed = e;
      } finally {
        state.loading = false;
        if (state === homeState) refreshHome();
      }
    }

    renderFeedList();

    function restoreScroll() {
      if (!state.scrollY) return;
      // Double rAF: the freshly-rendered posts need a layout pass before
      // the page is even tall enough to scroll to a saved position.
      requestAnimationFrame(() => requestAnimationFrame(() => window.scrollTo(0, state.scrollY)));
    }
    if (!state.posts.length) {
      loadMore().then(restoreScroll);
    } else {
      restoreScroll();
    }

    if (window.__homeScrollHandler) window.removeEventListener("scroll", window.__homeScrollHandler);
    window.__homeScrollHandler = () => { if (!mobileMenuOpen) state.scrollY = window.scrollY; }; // the phone menu hides the page
    window.addEventListener("scroll", window.__homeScrollHandler);

    if (window.__timelineObserver) window.__timelineObserver.disconnect();
    window.__timelineObserver = new IntersectionObserver((entries) => { if (entries[0].isIntersecting) loadMore(); });
    window.__timelineObserver.observe(sentinel);
  }

  // -- full-page profile (own identity, or any browsed/followed account) ----
  //
  // Takes over the content area like an ordinary social-app profile page
  // (not a popup) -- opened from a Browse search result, a post author/
  // booster, a Following-list entry, or the sidebar identity card.
  // currentTab itself never changes while this is showing (see render()),
  // so "Back" always returns to wherever you came from.

  // local: set when the profile was loaded from its instance, as its posts are then.
  function renderProfilePostFeed(page, actorId, author, local) {
    const feed = el("div", { class: "feed" }, [el("div", { class: "spinner", role: "status", "aria-label": "Loading posts" })]);
    const sentinel = el("div");
    page.appendChild(el("div", { class: "profile-body" }, [feed, sentinel]));
    let cursor = "", loading = false, done = false, failure = null, first = true;
    function loadMorePosts(retry) {
      if (loading || done || (failure && !retry)) return;
      loading = true;
      if (failure) { failure.remove(); failure = null; }
      const viaBridge = (failure) => onlyDirect(local && local.domain, failure)
        .then(() => api("/widget/api/browse/profile/timeline?actor_id=" + encodeURIComponent(actorId) + (cursor ? "&cursor=" + encodeURIComponent(cursor) : "")));
      // The two page differently: once one has begun, it goes on.
      loadPage(() => !local ? viaBridge() : direct.profilePosts(local.domain, local.id, cursor, browserLogins.token(local.domain)).catch((e) => {
        if (cursor) throw e;
        const failed = viaBridge(e);
        local = null;
        return failed;
      }))
        .then((data) => {
          if (first) { feed.innerHTML = ""; first = false; }
          if (!data.posts.length && !feed.children.length) feed.appendChild(el("div", { class: "muted", text: "No posts yet." }));
          if (local) lookUpInMatrix(data.posts);
          data.posts.forEach((post) => { if (!local) post.author = author; feed.appendChild(renderLiveCard(post)); });
          cursor = data.next_cursor || "";
          done = !cursor;
        })
        .catch((e) => {
          if (first) { feed.innerHTML = ""; first = false; }
          failure = loadFailed(e, () => loadMorePosts(true));
          feed.appendChild(failure);
        })
        .finally(() => { loading = false; });
    }
    loadMorePosts();
    const observer = new IntersectionObserver((entries) => { if (entries[0].isIntersecting) loadMorePosts(); });
    observer.observe(sentinel);
  }

  function openImportFollowsModal() {
    const fileInput = el("input", { type: "file", accept: ".csv,.txt" });
    const body = modalBody("Import a follows list");
    body.appendChild(el("div", { class: "sub", text: "A Pleroma/Akkoma export (one @user@instance.org per line) or a Mastodon follows CSV." }));
    body.appendChild(el("div", { class: "row" }, [fileInput]));
    body.appendChild(modalActions([
        primaryButton("Import follows", async (e) => {
          const file = fileInput.files[0];
          if (!file) { toast("Choose a file first.", false); return; }
          e.target.disabled = true;
          try {
            const result = await api("/widget/api/import_follows", {
              method: "POST", headers: { "Content-Type": "text/plain" }, raw: file,
            });
            toast("Importing " + result.count + " follows -- a summary will be posted to your notifications room when it's done.", true);
            closeModal();
          } catch (err) {
            toast(err.message, false);
          } finally {
            e.target.disabled = false;
          }
        }),
    ]));
    openModal(body);
  }

  function openAccountProfile(actorId, handle, local) {
    if (!actorId && !handle && !local) return;
    profileView = { mode: "remote", actorId: actorId || null, handle: handle || null, local: local || null };
    threadView = null;
    render();
  }

  function openThreadView(uri, knownChildUri, localId, localDomain, reactions) {
    if (!uri) return;
    // knownChildUri: when navigating UP to an ancestor from a thread
    // already open, we just walked its own inReplyTo chain to get here,
    // so we already KNOW at least this one reply exists -- see
    // renderThreadPage's own chain.forEach, which supplies it. Passed
    // straight through to the backend so it's never at the mercy of
    // whatever reply-discovery happens to work (or doesn't) on that
    // instance (confirmed live 2026-10-25: a Pleroma post's own
    // Mastodon-API-context-search fallback can come up completely empty
    // even though a reply definitely exists, when the canonical AS2 id
    // clicked into isn't the same id its Mastodon API actually indexes
    // by -- see _fetch_context_descendant_pool's own comment).
    //
    // localId: this post's own Mastodon-API status id, when the post we
    // clicked from already knew it (a timeline card's own "local_id", or
    // one the PREVIOUS thread view's own counts resolution found for it
    // -- see _resolve_thread_counts). Lets the backend fetch guaranteed-
    // accurate reply/like/repost counts for this whole thread instead of
    // guessing an id from the URL, which only works for a pretty/flake-
    // id permalink, not a bare canonical AS2 id. localDomain: the instance
    // that id is of, which is asked for replies too.
    //
    // reactions: the ones already shown, for an instance (Misskey) that
    // can't be asked for them here.
    threadView = { uri: uri, knownChildUri: knownChildUri || null, localId: localId || null, localDomain: localDomain || null, reactions: reactions || [] };
    profileView = null;
    render();
  }

  // The "Profile" sidebar tab -- was reached by clicking the identity
  // card itself (now that whole button toggles the identity-switcher
  // dropdown instead, see renderIdentityCard), so this is a real tab
  // (dispatched from render() like Settings/Admin), not an overlay --
  // no "← Back", nowhere to go back TO from a top-level tab.
  // -- without a profile -----------------------------------------------------------

  const REPOSITORY = "https://github.com/Haven-Organization/matrix-appservice-activitypub";
  function openProfileTab() { currentTab = "profile"; profileView = null; threadView = null; createIdentityView = false; channelView = null; communityView = null; groupView = null; mobileMenuOpen = false; render(); }
  let myAvatar = null;
  function loadMyAvatar() {
    if (!myAvatar) {
      myAvatar = bridge.absent ? Promise.resolve("") : fetch(bridge.url("/widget/api/my_avatar"), { headers: { Authorization: "Bearer " + sessionId } })
        .then((res) => res.ok ? res.blob().then((data) => URL.createObjectURL(data)) : "").catch(() => "");
    }
    return myAvatar;
  }
  let myBanner = null;
  function loadMyBanner() {
    if (!myBanner) {
      myBanner = bridge.absent ? Promise.resolve("") : fetch(bridge.url("/widget/api/my_banner"), { headers: { Authorization: "Bearer " + sessionId } })
        .then((res) => res.ok ? res.blob().then((data) => URL.createObjectURL(data)) : "").catch(() => "");
    }
    return myBanner;
  }
  // No actions at all, only reading: a user of another homeserver without
  // a grant here ("none"), or with a matrix-only one.
  function browseOnly() {
    return ctx.profile.access === "none" || ctx.profile.access === "matrix-only";
  }
  function renderNoProfile(app, options) {
    const p = ctx.profile;
    app.appendChild(profileAd(Object.assign({
      network: "fediverse", place: "the fediverse", name: p.display_name, handle: p.handle, avatar: loadMyAvatar(), access: p.access, problem: p.problem, custom: p.custom,
      domain: ctx.domain, server: (ctx.matrix_user_id || ctx.user || "").replace(/^[^:]*:/, ""), pitch: "With an ActivityPub bridge, you can post to Matrix and the fediverse all with one account.", repository: REPOSITORY,
    }, options)));
  }
  function renderSectionAd(app, p) {
    app.appendChild(sectionAd(Object.assign({
      action: primaryButton(ctx.profile.access === "eligible" ? "Create your profile first" : "How to get a profile", openProfileTab),
    }, p)));
  }

  function openCustomProfile() {
    const body = modalBody("Choose another name");
    const error = errorBox();
    const input = el("input", { type: "text", placeholder: "name" });
    const create = primaryButton("Create Profile", (e) => {
      if (!input.value.trim()) { error.show("Choose a name first."); return; }
      error.hide();
      createProfile(e.currentTarget, input.value.trim(), error.show).then((ok) => { if (ok) closeModal(); });
    });
    body.appendChild(el("div", { class: "sub", text: "Letters, numbers and underscores. Your handle will be @name@" + ctx.domain + "." }));
    body.appendChild(el("div", { class: "row" }, [input]));
    body.appendChild(error);
    body.appendChild(modalActions([plainButton("Cancel", closeModal), create]));
    openModal(body);
    setTimeout(() => input.focus(), 0);
  }
  // A bridge new enough for it (ctx.profile.create_v2): name, room, sync and
  // looks in one dialog.
  function openCreateProfile() {
    createProfileModal({
      network: "fediverse", ctx: ctx, custom: !!ctx.profile.custom, api: api, myAvatar: loadMyAvatar(), myBanner: loadMyBanner(), done: loadContext,
      placeholder: "name", hint: "Letters, numbers and underscores. Your handle will be @{name}@" + ctx.domain + ".",
    });
  }
  // Resolves to whether it was made.
  function createProfile(btn, customId, onError) {
    if (btn) btn.disabled = true;
    return api("/widget/api/create_profile", { method: "POST", body: { custom_id: customId } })
      .then((data) => {
        if (data && data.ok === false) throw new Error(data.message || "Couldn't create a profile.");
        toast("Profile created.", true);
        return loadContext().then(() => true);
      })
      .catch((e) => { onError(e.message); return false; })
      .finally(() => { if (btn) btn.disabled = false; });
  }

  function renderOwnProfileTab(app) {
    if (!ctx.can_import) {
      renderNoProfile(app, ctx.profile.create_v2 ? { onCreate: openCreateProfile } : { onDefault: (e) => createProfile(e.currentTarget, "", (message) => toast(message, false)), onCustom: openCustomProfile });
      return;
    }
    const page = bleedPage(null);
    page.appendChild(loadingNote());
    app.appendChild(page);

    function refresh() {
      return loadIdentityState().then(() => renderOwn(identityState.active));
    }
    function renderOwn(s) {
      page.innerHTML = "";
      if (!s) { page.appendChild(loadingNote("No identity yet.")); return; }
      function visibility(which, body, input) {
        input.disabled = true;
        api("/widget/api/visibility", { method: "POST", body: Object.assign({ username: s.username, which: which }, body) })
          .then(() => { toast("Done.", true); return refresh(); })
          .catch((e) => { toast(e.message, false); input.checked = !input.checked; })
          .finally(() => { input.disabled = false; });
      }
      const extra = [
        toggleRow("Hide followers", "", s.hide_followers, (on, input) => visibility("followers", { hidden: on }, input)),
        toggleRow("Hide following", "", s.hide_following, (on, input) => visibility("following", { hidden: on }, input)),
        toggleRow("Discoverable", "", s.discoverable, (on, input) => visibility("discoverable", { value: on }, input)),
      ];
      if (s.room_id) extra.push(profileSyncRow(api, s.room_id, s.profile_sync, () => watchProfile(
        () => api("/widget/api/identities/settings?username=" + encodeURIComponent(s.username)), (x) => [x.icon_url, x.banner_url, x.display_name].join("\n"), s,
        (x) => { const fresh = headerOf(x); header.replaceWith(fresh); header = fresh; }, () => header.isConnected)));
      if (s.public_url) extra.push(el("a", { href: s.public_url, target: "_blank", rel: "noopener", text: "View public profile" }));
      const headerOf = (s) => profileHeader({
        banner: s.banner_url, avatar: s.icon_url, name: s.display_name || s.handle, handle: s.handle, bio: s.summary, extra: extra,
        onBanner: async (file) => {
          try {
            await api("/widget/api/upload_banner?room_id=" + encodeURIComponent(s.room_id), {
              method: "POST", headers: { "Content-Type": file.type || "application/octet-stream" }, raw: file,
            });
            toast("Banner updated.", true);
            refresh();
          } catch (err) { toast(err.message, false); }
        },
        top: [el("div", { class: "profile-stats" }, [
          el("div", { class: "profile-stat", text: "Followers: " + s.followers_count }),
          el("div", { class: "profile-stat clickable", text: "Following: " + s.following_count, title: "Following", onclick: openFollowingList }),
        ])],
      });
      let header = headerOf(s);
      page.appendChild(header);
      renderProfilePostFeed(page, s.actor_id, { actor_id: s.actor_id, display_name: s.display_name || s.handle, handle: s.handle, avatar_url: s.icon_url, url: s.public_url });
    }
    refresh().catch(() => {
      page.innerHTML = "";
      page.appendChild(loadingNote("Couldn't load your profile."));
    });
  }

  function renderProfilePage(app, view) {
    const page = bleedPage(() => { profileView = null; render(); });
    const content = el("div", {}, [loadingNote()]);
    page.appendChild(content);
    app.appendChild(page);

    // remote account
    let actorId = view.actorId;
    function profileAction(path, p, btn) {
      if (btn) btn.disabled = true;
      api(path, { method: "POST", body: { handle: p.handle } })
        .then(() => { toast("Done.", true); return refresh(); })
        .catch((e) => { toast(e.message, false); if (btn && btn.type === "checkbox") btn.checked = !btn.checked; })
        .finally(() => { if (btn) btn.disabled = false; });
    }
    function renderRemote(p) {
      content.innerHTML = "";
      content.appendChild(profileHeader({
        banner: p.banner_url, avatar: p.avatar_url, name: p.display_name, nameHtml: p.display_name_html, handle: p.handle, bio: p.bio_html,
        top: browseOnly() ? [] : [
          small(plainButton("DM", (e) => profileAction("/widget/api/dm", p, e.currentTarget))),
          small(plainButton("Chat", (e) => profileAction("/widget/api/chat", p, e.currentTarget))),
          small(p.is_following
            ? dangerButton("Unfollow", (e) => profileAction("/widget/api/unfollow", p, e.currentTarget))
            : primaryButton("Follow", (e) => profileAction("/widget/api/follow", p, e.currentTarget))),
          p.room_id && ctx.is_admin ? moreMenu([{ label: "Replace room", confirm: REPLACE_ROOM, run: (btn) => roomAction("/widget/api/replace_room", p.room_id, null, btn) }], "More") : null,
        ].filter(Boolean),
        extra: (browseOnly() ? [] : [
          toggleRow("Mute", "", p.is_muted, (on, input) => profileAction(on ? "/widget/api/mute" : "/widget/api/unmute", p, input)),
          el("div", { class: "row" }, [
            small(p.is_blocked
              ? plainButton("Unblock", (e) => profileAction("/widget/api/unblock", p, e.currentTarget))
              : dangerButton("Block", withConfirm(
                  "Block this account? This cuts any follow and kicks you from their rooms.",
                  (btn) => profileAction("/widget/api/block", p, btn)
                ))),
          ]),
          p.room_id && (p.is_following || ctx.is_admin) ? el("div", { class: "row" }, backfillItems(p.room_id).filter(Boolean).map((it) => small(plainButton(it.label.replace("…", ""), (e) => it.run(e.currentTarget))))) : null,
        ]).concat([el("a", { href: p.url, target: "_blank", rel: "noopener", text: "View on their instance" })]),
      }));
      if (p.has_posts) {
        renderProfilePostFeed(content, p.actor_id, { actor_id: p.actor_id, display_name: p.display_name, display_name_html: p.display_name_html, handle: p.handle, avatar_url: p.avatar_url, url: p.url }, p.local);
      }
    }
    function refresh() {
      return loadProfile(actorId, view.local).then((p) => { renderRemote(p); return p; });
    }
    // No actor id up front -- just a handle, from a source that can't
    // give us a cross-instance actor id of its own (a Misskey-family
    // remote author; see renderPostCard's own comment). Resolve one via
    // the same live WebFinger lookup the search box's exact "@user@host"
    // search already does, then load the profile normally -- the
    // "Loading…" placeholder above covers this extra round trip too.
    function resolveThenRefresh() {
      return api("/widget/api/browse/search?q=" + encodeURIComponent(view.handle)).then((data) => {
        const account = data.accounts && data.accounts[0];
        if (!account || !account.actor_id) {
          throw new Error(data.unreachable ? data.unreachable + " isn't responding right now. Try again later." : "Couldn't find that account.");
        }
        actorId = account.actor_id;
        return refresh();
      });
    }
    (view.local ? refresh().catch((e) => { if (e.undecided || actorId || !view.handle) throw e; view.local = null; return resolveThenRefresh(); }) : actorId ? refresh() : resolveThenRefresh()).catch((e) => {
      content.innerHTML = "";
      content.appendChild(e.undecided ? loadFailed(e, render) : loadingNote("Couldn't load that profile."));
    });
  }

  // -- thread view (ancestors up to the root, the post, its replies) -------

  function renderThreadPage(app, view) {
    const page = bleedPage(() => { threadView = null; render(); });
    const content = el("div", {}, [loadingNote()]);
    page.appendChild(content);
    app.appendChild(page);

    const qs = "uri=" + encodeURIComponent(view.uri) +
      (view.knownChildUri ? "&known_child_uri=" + encodeURIComponent(view.knownChildUri) : "") +
      (view.localId ? "&local_id=" + encodeURIComponent(view.localId) : "") +
      (view.localId && view.localDomain ? "&local_domain=" + encodeURIComponent(view.localDomain) : "");
    loadThread(view, qs).then((data) => {
      content.innerHTML = "";
      if (!data.post) { content.appendChild(loadingNote("Couldn't load that post.")); return; }
      if (!(data.post.reactions || []).length) data.post.reactions = view.reactions || [];
      // Ancestors + the focused post form one connected chain, up to the
      // thread root (or as far back as this bridge could resolve).
      const chain = (data.ancestors || []).concat([data.post]);
      const cards = [];
      chain.forEach((p, i) => {
        const isFocus = i === chain.length - 1;
        // The next link down this SAME chain is a real, already-known
        // reply to p -- see openThreadView's own comment for why this
        // gets threaded through on click instead of trusting reply-
        // discovery alone once p becomes the new focus.
        const knownChildUri = !isFocus && chain[i + 1] ? chain[i + 1].uri : null;
        // Defensive floor, on top of the backend's own more accurate
        // counts resolution (_resolve_thread_counts): if THAT couldn't
        // resolve real counts for this ancestor either, the chain itself
        // still proves at least one reply exists (the next link down),
        // so the displayed count should never read lower than that.
        if (knownChildUri && p.counts && (p.counts.replies || 0) < 1) {
          p.counts = Object.assign({}, p.counts, { replies: 1 });
        }
        cards.push(renderLiveCard(p, { focused: isFocus, knownChildUri: knownChildUri, inThread: i > 0 }));
      });
      const focus = cards.pop();
      content.appendChild(threadLayout(cards, focus, sentReplyCards(data.post.uri, data.replies).concat((data.replies || []).map((reply) => ({
        post: renderLiveCard(reply, { inThread: true }),
        // The focused post's author went on answering this reply.
        answer: reply.op_reply ? renderLiveCard(reply.op_reply, { inThread: true }) : null,
      })))));
    }).catch((e) => {
      content.innerHTML = "";
      content.appendChild(pageFailed(e, "Couldn't load that thread.", render));
    });
  }

  function openFollowingList() {
    const body = modalBody("Following");
    const content = el("div", {}, [el("div", { class: "muted", text: "Loading…" })]);
    body.appendChild(content);
    openModal(body);
    function load() {
      api("/widget/api/following").then((data) => {
        content.innerHTML = "";
        content.appendChild(el("div", { class: "row" }, [
          small(plainButton("Import Follows", () => openImportFollowsModal())),
        ]));
        if (!data.following.length) { content.appendChild(el("div", { class: "muted", text: "Not following anyone yet." })); return; }
        content.appendChild(el("div", { class: "list" }, data.following.map((f) =>
          el("div", { class: "list-item" }, [
            el("span", { class: "grow name clickable", text: f.display_name || f.handle, onclick: () => { closeModal(); openAccountProfile(f.actor_id); } }),
            small(plainButton("Unfollow", (e) => doAction("/widget/api/unfollow", { handle: f.handle }, e.currentTarget).then(load))),
          ])
        )));
      }).catch(() => { content.innerHTML = ""; content.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }
    load();
  }

  // -- instance sign-in (OAuth + password fallback) --------------------------

  // Where the page loads an instance itself, it signs in there itself too,
  // and the token stays in this browser.
  function signsInDirectly(domain) { return isDomain(domain) && (outsider || permission.choice([domain]) === true); }

  function startOAuthLogin(domain, btn, onDone) {
    if (!domain) { toast("Enter an instance domain first.", false); return; }
    if (btn) btn.disabled = true;
    if (signsInDirectly(domain)) {
      familyOf(domain, bridgeSoftware).then((family) => {
        if (!family) throw new Error("Sign-in isn't available for " + domain + ".");
        return browserLogins.withOAuth(domain, family,
          () => api("/widget/api/direct_login/start", { method: "POST" }).then((d) => d.state),
          (state) => api("/widget/api/direct_login/code?state=" + encodeURIComponent(state)),
          (url) => window.open(url, "fediverse-bridge-login", "width=500,height=700"));
      }).then(() => { toast("Signed in.", true); if (onDone) onDone(); })
        .catch((e) => { if (!e.cancelled) toast(e.message, false); })
        .finally(() => { if (btn) btn.disabled = false; });
      return;
    }
    api("/widget/api/browse/login/start", { method: "POST", body: { domain: domain } })
      .then((data) => {
        let settled = false;
        let pollTimer = null;
        const waiting = signInWaiting(domain, () => window.open(data.authorize_url, "fediverse-bridge-login", "width=500,height=700"), () => finish(false));
        function finish(ok) {
          if (settled) return;
          settled = true;
          window.removeEventListener("message", onMessage);
          if (pollTimer) clearInterval(pollTimer);
          if (btn) btn.disabled = false;
          waiting.close();
          if (ok) { toast("Signed in.", true); if (onDone) onDone(); }
        }
        function onMessage(ev) {
          if (!ev.data || ev.data.type !== "fediverse-bridge-login") return;
          if (ev.data.ok) finish(true);
          else { toast("Sign-in failed or was cancelled.", false); finish(false); }
        }
        window.addEventListener("message", onMessage);
        // The OAuth tab posts a message back on success, but that relies
        // on window.opener/postMessage surviving a sandboxed widget
        // iframe, which isn't always reliable -- observed live: the tab
        // closed itself but the timeline never refreshed until Browse was
        // clicked again. Poll for the login actually landing as a
        // fallback instead of only ever waiting to be told.
        let attempts = 0;
        pollTimer = setInterval(() => {
          attempts++;
          if (attempts > 60) { toast("Sign-in wasn't finished.", false); finish(false); return; }
          api("/widget/api/browse/login/list").then((d) => {
            if ((d.logins || []).some((l) => l.domain === domain)) finish(true);
          }).catch(() => {});
        }, 2000);
      })
      .catch((e) => { toast(e.message, false); if (btn) btn.disabled = false; });
  }

  // The one-click "Sign in" a Whole Known Network source notice offers
  // (see renderFeedList's own needsLoginDomains branch) has no room to
  // show both OAuth and username/password inline the way the single-
  // instance "needs sign-in" placeholder does -- this is that same choice
  // in a popup instead, reusing startOAuthLogin/openPasswordLoginForm
  // verbatim rather than a second, parallel sign-in implementation.
  async function openSignInModal(domain, onDone) {
    if (isDomain(domain) && domain !== known().domain && permission.choice([domain]) === null) {
      try { await permission.ask([domain], true); } catch (e) { return; } // closed without an answer
    }
    const body = modalBody("Sign in to " + domain);
    if (signsInDirectly(domain)) body.appendChild(el("div", { class: "sub", text: "You'll be signed in from this browser only: the bridge never sees the token." }));
    body.appendChild(modalActions([
      primaryButton("Sign in with OAuth", (e) => startOAuthLogin(domain, e.target, () => { closeModal(); if (onDone) onDone(); })),
    ]));
    body.appendChild(modalActions([
      plainButton("Use username/password instead", () => { closeModal(); openPasswordLoginForm(domain, onDone); }),
    ]));
    openModal(body);
  }

  function openPasswordLoginForm(domain, onDone) {
    const body = modalBody("Sign in with username & password");
    const domainInput = el("input", { type: "text", value: domain || "", placeholder: "instance.example" });
    const userInput = el("input", { type: "text", placeholder: "username" });
    const passInput = el("input", { type: "password", placeholder: "password" });
    body.appendChild(el("div", { class: "sub", text: "Prefer OAuth above when the instance supports it -- your password goes directly to that instance over HTTPS and is never stored here, only the resulting access token is." }));
    body.appendChild(el("div", { class: "row" }, [field("Instance", domainInput)]));
    body.appendChild(el("div", { class: "row" }, [field("Username", userInput), field("Password", passInput)]));
    body.appendChild(modalActions([
      primaryButton("Sign in", (e) => {
        if (!domainInput.value.trim() || !userInput.value || !passInput.value) return;
        e.target.disabled = true;
        const where = domainInput.value.trim();
        (signsInDirectly(where) ? browserLogins.withPassword(where, userInput.value, passInput.value) : api("/widget/api/browse/login/password", {
          method: "POST",
          body: { domain: where, username: userInput.value, password: passInput.value },
        }))
          .then(() => { toast("Signed in.", true); closeModal(); if (onDone) onDone(); })
          .catch((err) => toast(err.message, false))
          .finally(() => { e.target.disabled = false; });
      }),
    ]));
    openModal(body);
  }

  function renderSourcesCard(app) {
    const domains = [...new Set(instances.all().concat(Object.keys(permission.answered())))]
      .filter((d) => isDomain(d) && d !== known().domain);
    if (!domains.length) return;
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Where posts come from" }),
      el("div", { class: "sub", text: "Instances whose posts this page loads itself: faster, and they see your IP address. " + (outsider ? "The others aren't shown." : "The bridge's server loads the others for you, and any you're signed in to through it.") }),
      ...domains.map((d) => toggleRow("Load straight from " + d, "", permission.choice([d]) === true, (on) => permission.choose([d], on))),
    ]));
  }

  function renderInstanceLoginsCard(app) {
    const list = el("div", { class: "list" }, [el("div", { class: "muted", text: "Loading…" })]);
    const domainInput = el("input", { type: "text", placeholder: "instance.example" });
    function loadLogins() {
      (outsider ? Promise.resolve([]) : loadBridgeLogins()).then((logins) => {
        const own = Object.entries(browserLogins.all());
        list.innerHTML = "";
        if (!logins.length && !own.length) list.appendChild(el("div", { class: "muted", text: "Not signed into any instance yet." }));
        own.forEach(([domain, l]) => list.appendChild(el("div", { class: "list-item" }, [
          el("div", { class: "meta" }, [
            el("div", { class: "name", text: domain }),
            el("div", { class: "handle", text: (l.handle ? l.handle + " · " : "") + "in this browser" }),
          ]),
          l.write ? null : small(plainButton("Allow posting", () => signInToPost(domain, loadLogins))),
          small(plainButton("Log out", (e) => { e.currentTarget.disabled = true; browserLogins.signOut(domain).finally(() => { remoteProfiles.drop(domain); loadLogins(); renderSidebar(); }); })),
        ])));
        logins.forEach((l) => {
          list.appendChild(el("div", { class: "list-item" }, [
            el("div", { class: "meta" }, [
              el("div", { class: "name", text: l.domain }),
              el("div", { class: "handle", text: (l.account_handle ? l.account_handle + " · " : "") + l.auth_method }),
            ]),
            browserLogins.token(l.domain) ? null : small(plainButton("Sign in here", () => openSignInModal(l.domain, loadLogins))),
            small(plainButton("Log out", (e) => doAction("/widget/api/browse/login/logout", { domain: l.domain }, e.currentTarget).then(loadLogins))),
          ]));
        });
        list.appendChild(el("div", { class: "list-item" }, [
          domainInput,
          primaryButton("Sign in", () => {
            const domain = domainInput.value.trim();
            if (!domain) { toast("Enter an instance domain first.", false); return; }
            openSignInModal(domain, () => { domainInput.value = ""; loadLogins(); });
          }),
        ]));
      }).catch(() => {});
    }
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Instance sign-ins" }),
      el("div", { class: "sub", text: "Sign in to view a locked-down instance's timeline or search in the Browse/Home tabs." }),
      list,
    ]));
    loadLogins();
  }

  // -- Room recovery -------------------------------------------------------
  //
  // Per-room-type status (Open/Rejoin/Not Created) for the three bridge-
  // managed rooms tied to this account, replacing the old single blanket
  // "Rejoin my rooms" button -- see widget_recovery_rooms' own docstring
  // for why "profile" here means the ACTIVE identity specifically.

  const _RECOVERY_ROWS = [
    { kind: "profile", label: "Profile Room" },
    { kind: "notifications", label: "Notifications Room" },
    { kind: "space", label: "Space" },
  ];

  // What else there is to do with one of these rooms.
  function recoveryMenu(row, info, reload) {
    const replace = (question) => ({ label: "Replace room", confirm: question, run: (btn) => roomAction("/widget/api/replace_room", info.room_id, null, btn, reload) });
    if (row.kind === "profile" && info.status === "not_created") {
      return moreMenu([{ label: "Link a room", run: (btn) => rooms.pick("Link a room", "What you post in it is then published on the fediverse. You and the bot have to be in it, and the bot asks you to confirm there.")
        .then((room) => { if (room) roomAction("/widget/api/link_profile", room.room_id, null, btn, reload); }) }], row.label + " actions");
    }
    if (row.kind === "space" && info.room_id) return moreMenu([replaceSpace("/widget/api/replace_space", {}, reload)], row.label + " actions");
    if (info.status !== "open") return null;
    if (row.kind === "profile") {
      return moreMenu([
        replace(REPLACE_ROOM),
        { label: "Unlink profile", danger: true, confirm: unlinkProfile(info.identity), run: (btn) => roomAction("/widget/api/unlink_profile", info.room_id, null, btn, reload) },
        { label: "Delete profile", danger: true, confirm: deleteProfile(info.identity), run: (btn) => roomAction("/widget/api/delete_profile", info.room_id, null, btn, reload) },
      ], row.label + " actions");
    }
    if (row.kind === "notifications") return moreMenu([replace(REPLACE_NOTIFICATIONS)], row.label + " actions");
    return null;
  }

  function renderRoomRecoveryCard(app) {
    const list = el("div", { class: "list" }, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Room recovery" }),
      el("div", { class: "sub", text: "Locked out of one of these? Re-invite yourself. Each one's … menu has advanced options for managing it." }),
      list,
    ]));

    function load() {
      api("/widget/api/recovery_rooms").then((data) => {
        list.innerHTML = "";
        _RECOVERY_ROWS.forEach((row) => {
          const info = data[row.kind] || { room_id: null, status: "not_created" };
          const meta = el("div", { class: "meta" }, [
            el("div", { class: "name", text: row.label }),
            info.identity ? el("div", { class: "note", text: "For " + info.identity }) : null,
            info.room_id ? el("div", { class: "mono muted", text: info.room_id }) : null,
          ]);
          let actionBtn;
          if (info.status === "open") {
            actionBtn = linkButton("Open", matrixToUrl(info.room_id, null));
          } else if (info.status === "not_created") {
            actionBtn = plainButton("Not Created");
            actionBtn.disabled = true;
          } else {
            actionBtn = plainButton("Rejoin", (e) => {
              e.target.disabled = true;
              api("/widget/api/rejoin_room", { method: "POST", body: { kind: row.kind } })
                .then(() => { toast("Invited -- check your rooms.", true); load(); })
                .catch((err) => { toast(err.message, false); e.target.disabled = false; });
            });
          }
          list.appendChild(el("div", { class: "list-item" }, [meta, small(actionBtn), recoveryMenu(row, info, load)]));
        });
      }).catch(() => {
        list.innerHTML = "";
        list.appendChild(el("div", { class: "muted", text: "Couldn't load." }));
      });
    }
    load();
  }

  // -- Settings ---------------------------------------------------------------
  //
  // Everything left over once identity switching/creation moved to the
  // sidebar card and profile display/visibility/banner moved to "My
  // Profile": account-wide, not-room-bound, not identity-display tools.

  function renderSettingsTab(app) {
    if (!ctx.has_profile) { // only what's for anyone browsing
      renderShareTargetCard(app);
      if (inMatrixOnly()) renderRepostRoomCard(app);
      renderSourcesCard(app);
      renderInstanceLoginsCard(app);
      return;
    }
    app.appendChild(pillTabs([
      { label: "General", icon: "settings", active: settingsSubTab === "general", onclick: () => { settingsSubTab = "general"; render(); } },
      { label: "Notifications", icon: "notifications", active: settingsSubTab === "notifications", onclick: () => { settingsSubTab = "notifications"; render(); } },
    ]));
    if (settingsSubTab === "notifications") renderNotificationSettings(app);
    else renderGeneralSettings(app);
  }

  // Settings: where reposts and quotes go when the post buttons act as the
  // user's own account (picked from the sidebar, openAccounts).
  function renderShareTargetCard(app) {
    const current = actingRemote();
    if (!current || !inMatrixOnly()) return;
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Reposts and quotes" }),
      el("div", { class: "sub", text: "Where they go when you post as " + remoteProfile(current).handle + "." }),
      el("div", { class: "row" }, [dropdown([
        { value: "", label: "Ask each time" },
        { value: "network", label: current.domain + " only" },
        { value: "matrix", label: "Matrix only" },
        { value: "both", label: "Both" },
      ], shareTarget(), (v) => setShareTarget(v), "Reposts and quotes go to")]),
    ]));
  }

  // Settings, without a bridge: the room the Repost button posts to, the
  // profile room unless another is picked (repostRoomId). With a bridge
  // it's always the Profile Room, whose reposts the bridge sends out.
  function renderRepostRoomCard(app) {
    const card = el("div", { class: "section" }, [
      el("h2", { text: "Default Repost Room" }),
      el("div", { class: "sub", text: "Reposts go to your profile room, or to the room you pick here instead." }),
    ]);
    const line = el("div", { class: "muted", text: "Loading\u2026" });
    const buttons = el("div", { class: "row" });
    card.appendChild(line);
    card.appendChild(buttons);
    app.appendChild(card);
    async function fill() {
      await askPostCaps();
      const rooms = await postableRooms(ctx.matrix_user_id).catch(() => []);
      const chosen = repostRoomId() && rooms.find((r) => r.room_id === repostRoomId());
      const profile = ownProfileRoom(rooms, ctx.matrix_user_id);
      line.textContent = chosen ? "Reposting to " + chosen.name + "."
        : profile ? "Reposting to your profile room, " + profile.name + " (the default)."
        : "You have no profile room: pick a room for reposts.";
      buttons.replaceChildren(...[
        plainButton(chosen ? "Change room" : "Choose a room", () => chooseRepostRoom(() => fill())),
        chosen ? plainButton("Reset to default", () => { setRepostRoom(""); toast("Reposts go to your profile room again.", true); fill(); }) : null,
      ].filter(Boolean));
    }
    fill();
  }

  // Settings > Notifications: which of the bot's notifications you get,
  // and whether they mention you. One toggle per preference, as ";set".
  function renderNotificationSettings(app) {
    const card = el("div", { class: "section" }, [
      el("h2", { text: "Notifications" }),
      el("div", { class: "sub", text: "What the bot tells you about in your Fediverse Notifications room. The same settings as \"" + (ctx.command_prefix || ";") + "set\"." }),
      el("div", { class: "muted", text: "Loading…" }),
    ]);
    app.appendChild(card);
    renderToggles(card, "/widget/api/notification_settings", 2, "Couldn't load your notification settings.");
  }

  // Settings > General: preferences that aren't about notifications.
  function renderPreferencesCard(app) {
    const card = el("div", { class: "section" }, [el("h2", { text: "Posting" })]);
    app.appendChild(card);
    renderToggles(card, "/widget/api/general_settings", 1, "Couldn't load your settings.");
  }

  // One toggle per preference, below the card's first ``keep`` nodes.
  function renderToggles(card, path, keep, failed) {
    function clear() { while (card.childNodes.length > keep) card.removeChild(card.lastChild); }
    function load() {
      api(path).then((data) => {
        clear();
        if (!data.has_identity) {
          card.appendChild(el("div", { class: "muted", text: "Create your fediverse profile first (General)." }));
          return;
        }
        for (const s of data.settings) {
          card.appendChild(toggleRow(s.label, s.description, s.value, (on, input) => {
            input.disabled = true;
            api(path, { method: "POST", body: { key: s.key, value: on } })
              .then(() => toast("Done.", true))
              .catch((err) => { toast(err.message, false); input.checked = !on; })
              .finally(() => { input.disabled = false; });
          }));
        }
      }).catch((e) => {
        clear();
        card.appendChild(el("div", { class: "muted", text: e.message || failed }));
      });
    }
    load();
  }

  function renderGeneralSettings(app) {
    renderPreferencesCard(app);
    renderShareTargetCard(app);
    if (actingRemote() && inMatrixOnly()) renderRepostRoomCard(app);
    renderSourcesCard(app);
    renderInstanceLoginsCard(app);
    renderRoomRecoveryCard(app);

    const leaveCard = el("div", { class: "section" }, [
      el("h2", { text: "Leave unfollowed rooms" }),
      el("div", { class: "sub", text: "Remove yourself from every Remote User Room for an account none of your identities follow." }),
      el("div", { class: "row" }, [
        plainButton("Preview", async (e) => {
          e.target.disabled = true;
          try {
            const data = await api("/widget/api/leave_unfollowed/preview");
            const old = leaveCard.querySelector("#leave-unfollowed-result");
            if (old) old.remove();
            const result = el("div", { id: "leave-unfollowed-result" });
            if (data.unreliable) {
              const reasonText = data.reason
                ? "Couldn't reliably check right now: " + data.reason + " (ask the bridge operator to look into this -- it's not something you can fix yourself)."
                : "Couldn't reliably check right now -- try again shortly.";
              result.appendChild(el("div", { class: "muted", text: reasonText }));
            } else if (!data.rooms.length) {
              result.appendChild(el("div", { class: "muted", text: "Nothing to leave." }));
            } else {
              const shown = data.rooms.slice(0, 10);
              result.appendChild(el("div", { class: "list" }, shown.map((r) =>
                el("div", { class: "list-item" }, [el("span", { text: r.handle })])
              )));
              if (data.rooms.length > shown.length) {
                result.appendChild(el("div", { class: "muted", text: "...and " + (data.rooms.length - shown.length) + " more" }));
              }
              result.appendChild(el("div", { class: "row" }, [
                dangerButton("Leave " + data.rooms.length + " unfollowed room" + (data.rooms.length === 1 ? "" : "s"),
                  withConfirm(
                    "Remove yourself from " + data.rooms.length + " room(s)? This cannot be undone.",
                    async (btn) => {
                      btn.disabled = true;
                      try {
                        await api("/widget/api/leave_unfollowed/execute", {
                          method: "POST", body: {},
                        });
                        toast("Done.", true);
                        // Replace the now-stale room list + button directly --
                        // this panel is built outside the normal render()
                        // cycle, so loadContext() alone wouldn't touch it and
                        // it would otherwise keep showing the pre-leave list,
                        // looking exactly like the click had done nothing
                        // (confirmed live 2026-10-24).
                        result.innerHTML = "";
                        result.appendChild(el("div", { class: "muted", text: "Left " + data.rooms.length + " room(s)." }));
                      } catch (err) {
                        toast(err.message, false);
                        btn.disabled = false;
                      }
                    }
                  )
                ),
              ]));
            }
            leaveCard.appendChild(result);
          } catch (err) {
            toast(err.message, false);
          } finally {
            e.target.disabled = false;
          }
        }),
      ]),
    ]);
    app.appendChild(leaveCard);
  }

  // -- Publish (PeerTube channels + Lemmy communities) ------------------------

  // -- Channels / Communities: shared list+create pattern ---------------

  function openCreateEntityModal(title, sub, createPath, onCreated) {
    const idInput = el("input", { type: "text", placeholder: "id (e.g. my-show)" });
    const nameInput = el("input", { type: "text", placeholder: "Display name (optional)" });
    const identitySelect = identityState.identities.length > 1
      ? dropdown(identityState.identities.map((i) => ({ value: i.username, label: i.display_name || i.handle })), identityState.identities[0].username, null, "Identity")
      : null;
    const row = [idInput, nameInput];
    if (identitySelect) row.push(identitySelect);
    const body = modalBody(title);
    body.appendChild(el("div", { class: "sub", text: sub }));
    body.appendChild(el("div", { class: "row" }, row));
    body.appendChild(modalActions([
      primaryButton("Create", (e) => {
        if (!idInput.value.trim()) return;
        doAction(createPath, {
          id: idInput.value.trim(),
          display_name: nameInput.value.trim(),
          as_identity: identitySelect ? identitySelect.value : "",
        }, e.target).then(() => { closeModal(); if (onCreated) onCreated(); });
      }),
    ]));
    openModal(body);
    setTimeout(() => idInput.focus(), 0);
  }

  function entityTile(e, onOpen) {
    return tile({
      avatar: e.icon_url, banner: e.banner_url, name: e.display_name || e.username || e.handle, handle: "@" + e.handle,
      foot: e.foot, action: small(linkButton("Open", matrixToUrl(e.room_id, null))),
    }, onOpen);
  }

  function renderChannelsTab(app) {
    if (!ctx.peertube_channels_enabled) { placeholder(app, "PeerTube channels aren't enabled on this bridge."); return; }
    const ad = { icon: "video-call", title: "Channels", text: "Host your own video channel, followed from PeerTube and the rest of the fediverse.", points: ["Upload videos from the widget, and edit or unpublish them later", "Anyone on the fediverse can follow and comment", "Its comments and likes arrive in your room"] };
    if (!ctx.has_profile) { renderSectionAd(app, ad); return; }
    const list = el("div", { class: "tile-grid" }, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(el("div", { class: "section" }, [
      sectionHead("PeerTube Channels", [
        primaryButton("Create Channel", () => openCreateEntityModal(
          "Create a channel", "Hosts a PeerTube-compatible video channel as a Matrix room.",
          "/widget/api/channels/create", () => render(),
        )),
      ]),
      list,
    ]));
    api("/widget/api/channels").then((data) => {
      list.innerHTML = "";
      if (!data.channels.length) { if (!ctx.can_import) { app.innerHTML = ""; renderSectionAd(app, ad); return; } list.appendChild(el("div", { class: "muted", text: "No channels yet." })); return; }
      data.channels.forEach((c) => {
        list.appendChild(entityTile(c, () => openChannelPage(c.username)));
      });
    }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
  }

  function renderCommunitiesTab(app) {
    if (!ctx.lemmy_community_hosting_enabled) { placeholder(app, "Lemmy communities aren't enabled on this bridge."); return; }
    const ad = { icon: "group", title: "Communities", text: "Run a forum-style community that people on Lemmy and the fediverse can join.", points: ["Posts and comments, threaded in a Matrix room", "Subscribers from any Lemmy instance", "You moderate it from Matrix"] };
    if (!ctx.has_profile) { renderSectionAd(app, ad); return; }
    const list = el("div", { class: "tile-grid" }, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(el("div", { class: "section" }, [
      sectionHead("Lemmy Communities", [
        primaryButton("Create Community", () => openCreateEntityModal(
          "Create a community", "Hosts a Lemmy-compatible community as a Matrix room.",
          "/widget/api/communities/create", () => render(),
        )),
      ]),
      list,
    ]));
    api("/widget/api/communities").then((data) => {
      list.innerHTML = "";
      if (!data.communities.length) { if (!ctx.can_import) { app.innerHTML = ""; renderSectionAd(app, ad); return; } list.appendChild(el("div", { class: "muted", text: "No communities yet." })); return; }
      data.communities.forEach((c) => {
        list.appendChild(entityTile(c, () => openCommunityPage(c.username)));
      });
    }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
  }

  // -- Groups (FEP-1b12 flat-chat groups) -- unlike Channels/Communities,
  // this list combines groups this account HOSTS with ones it FOLLOWS/
  // mirrors (see widget_groups' own docstring); "Join a group" reuses
  // the exact same /widget/api/follow endpoint the ordinary "Follow"
  // button elsewhere already calls, since _handle_follow itself is what
  // recognizes a remote FEP-1b12 Group and mirrors it.

  function openJoinGroupModal(onJoined) {
    const body = modalBody("Join a group");
    const handleInput = el("input", { type: "text", placeholder: "@user@instance.example or a group URL" });
    body.appendChild(el("div", { class: "sub", text: "Paste the group's fediverse handle or profile URL." }));
    body.appendChild(el("div", { class: "row" }, [field("Group", handleInput)]));
    body.appendChild(modalActions([
      primaryButton("Join", (e) => {
        if (!handleInput.value.trim()) return;
        doAction("/widget/api/follow", { handle: handleInput.value.trim() }, e.target)
          .then(() => { closeModal(); if (onJoined) onJoined(); });
      }),
    ]));
    openModal(body);
    setTimeout(() => handleInput.focus(), 0);
  }

  function renderGroupsTab(app) {
    if (!ctx.groups_enabled) { placeholder(app, "Groups aren't enabled on this bridge."); return; }
    const ad = { icon: "chat", title: "Groups", text: "Create or join group chats that work across the fediverse.", points: ["Everyone in the group sees every message", "Members from other instances take part", "It's an ordinary Matrix room on your side"] };
    if (!ctx.has_profile) { renderSectionAd(app, ad); return; }
    const list = el("div", { class: "tile-grid" }, [el("div", { class: "muted", text: "Loading…" })]);
    const headerButtons = [
      primaryButton("Create Group", () => openCreateEntityModal(
        "Create a group", "Hosts a flat-chat FEP-1b12 group as a Matrix room -- just post a message to send it.",
        "/widget/api/groups/create", () => render(),
      )),
      primaryButton("Join a Group", () => openJoinGroupModal(() => render())),
    ];
    app.appendChild(el("div", { class: "section" }, [
      sectionHead("Groups", [
        ...headerButtons,
      ]),
      list,
    ]));
    api("/widget/api/groups").then((data) => {
      list.innerHTML = "";
      if (!data.groups.length) { if (!ctx.can_import) { app.innerHTML = ""; renderSectionAd(app, ad); return; } list.appendChild(el("div", { class: "muted", text: "No groups yet." })); return; }
      data.groups.forEach((g) => {
        list.appendChild(entityTile(
          Object.assign({ foot: g.kind === "hosted" ? "Hosted here" : "Joined" }, g),
          g.kind === "hosted" ? () => openGroupPage(g.username) : null,
        ));
      });
    }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
  }

  function openGroupPage(username) {
    groupView = { username: username };
    profileView = null; threadView = null; createIdentityView = false; channelView = null; communityView = null;
    render();
  }

  function renderGroupPage(app, view) {
    const page = bleedPage(() => { groupView = null; currentTab = "groups"; render(); });
    const content = el("div", {}, [loadingNote()]);
    page.appendChild(content);
    app.appendChild(page);
    api("/widget/api/groups/" + encodeURIComponent(view.username)).then((g) => {
      const extra = [];
      if (g.is_owner) {
        extra.push(el("div", { class: "sub", text: "You created this group. Just post a message in its room to send it: no title, no special formatting." }));
      }
      if (g.is_owner || ctx.is_admin) {
        extra.push(small(dangerButton("Delete group", () => openDeleteGroupModal(g, () => { groupView = null; currentTab = "groups"; steps.closing(); render(); }))));
      }
      content.innerHTML = "";
      content.appendChild(profileHeader({
        banner: g.banner_url, avatar: g.icon_url, name: g.display_name || g.handle, handle: "@" + g.handle, bio: g.summary,
        top: [
          small(linkButton("View public page", g.public_url)),
          small(linkButton("Open", matrixToUrl(g.room_id, null))),
        ],
        extra: extra,
      }));
    }).catch((e) => {
      content.innerHTML = "";
      content.appendChild(loadingNote(e.message || "Couldn't load that group."));
    });
  }

  function openDeleteGroupModal(group, onDeleted) {
    const body = modalBody("Delete " + (group.display_name || group.handle) + "?");
    body.appendChild(el("div", { class: "sub" }, [
      el("p", { text: "This cannot be undone. Deleting this group will:" }),
      el("ul", {}, [
        el("li", { text: "Notify its followers with a signed Delete, so their side actually cleans up." }),
        el("li", { text: "Rename its room to end in \" (Deleted)\"." }),
        el("li", { text: "Permanently erase its fediverse identity -- keys, followers, all of it." }),
      ]),
      el("p", { text: "The room itself is left alone -- it can keep being used as an ordinary Matrix room, or be left whenever you like." }),
    ]));
    body.appendChild(modalActions([
      plainButton("Cancel", closeModal),
      dangerButton("Delete permanently", (e) => {
        e.target.disabled = true;
        api("/widget/api/groups/" + encodeURIComponent(group.username) + "/delete", { method: "POST", body: {} })
          .then(() => { toast("Group deleted.", true); })
          .catch((err) => { toast(err.message || "Could not delete that group.", false); e.target.disabled = false; })
          .finally(() => { closeModal(); if (onDeleted) onDeleted(); });
      }),
    ]));
    openModal(body);
  }

  // -- Guilds (Shoot guild bridging): join via invite code, list joined
  //    guilds, leave, and (admin-only) manage each guild's own stored
  //    invite code -- the widget equivalent of ;joinguild/;leaveguild/
  //    ;refresh guild invite. ----------------------------------------

  function openJoinGuildModal(onJoined) {
    const body = modalBody("Join a guild");
    const codeInput = el("input", { type: "text", placeholder: "Invite code" });
    const domainInput = el("input", { type: "text", placeholder: "guild.example.com" });
    body.appendChild(el("div", { class: "sub", text: "Paste the invite code someone shared with you, and the guild's own domain." }));
    body.appendChild(el("div", { class: "row" }, [codeInput]));
    body.appendChild(el("div", { class: "row" }, [field("Guild domain", domainInput)]));
    const error = errorBox();
    body.appendChild(error);
    const submitBtn = primaryButton("Join", () => {
      error.hide();
      const code = codeInput.value.trim();
      const domain = domainInput.value.trim();
      if (!code || !domain) { error.show("Both a code and a domain are required."); return; }
      submitBtn.disabled = true;
      api("/widget/api/guilds/join", { method: "POST", body: { code: code, domain: domain } })
        .then(() => { toast("Join request sent -- you'll be notified once it's confirmed.", true); closeModal(); if (onJoined) onJoined(); })
        .catch((e) => { error.show(e.message); })
        .finally(() => { submitBtn.disabled = false; });
    });
    body.appendChild(modalActions([submitBtn]));
    openModal(body);
    setTimeout(() => codeInput.focus(), 0);
  }

  function openLeaveGuildModal(guild, onLeft) {
    const body = modalBody("Leave " + guild.name + "?");
    body.appendChild(el("div", { class: "sub", text: "This drops it on this bridge's own side. Its Space and Channel rooms are untouched -- leave them yourself in Matrix if you don't want them anymore." }));
    body.appendChild(modalActions([
      plainButton("Cancel", closeModal),
      dangerButton("Leave", (e) => {
        e.target.disabled = true;
        api("/widget/api/guilds/leave", { method: "POST", body: { guild_actor_id: guild.guild_actor_id } })
          .then((data) => { toast((data && data.message) || "Left.", true); })
          .catch((err) => { toast(err.message || "Could not leave that guild.", false); })
          .finally(() => { closeModal(); if (onLeft) onLeft(); });
      }),
    ]));
    openModal(body);
  }

  function openGuildInviteCodeModal(guild) {
    const body = modalBody("Invite code: " + guild.name);
    body.appendChild(el("div", { class: "sub", text: "Setting this lets anyone who joins this guild's Matrix Space (or one of its Channel rooms) join the guild over ActivityPub automatically -- no “Join Guild” needed from them. Also resyncs any current member who hasn't joined yet." }));
    const codeInput = el("input", { type: "text", placeholder: "Invite code" });
    const domainInput = el("input", { type: "text", placeholder: "guild.example.com", value: guild.guild_actor_id ? (new URL(guild.guild_actor_id)).hostname : "" });
    const loadingNote = el("div", { class: "sub", text: "Loading current code…" });
    body.appendChild(loadingNote);
    body.appendChild(el("div", { class: "row" }, [codeInput]));
    body.appendChild(el("div", { class: "row" }, [field("Guild domain", domainInput)]));
    api("/widget/api/guilds/invite_code?guild_actor_id=" + encodeURIComponent(guild.guild_actor_id))
      .then((data) => {
        loadingNote.remove();
        if (data.code) { codeInput.value = data.code; domainInput.value = data.domain || domainInput.value; }
      })
      .catch(() => { loadingNote.textContent = "Couldn't load the current code."; });
    const error = errorBox();
    body.appendChild(error);
    const submitBtn = primaryButton("Save", () => {
      error.hide();
      const code = codeInput.value.trim();
      const domain = domainInput.value.trim();
      if (!code || !domain) { error.show("Both a code and a domain are required."); return; }
      submitBtn.disabled = true;
      api("/widget/api/guilds/invite_code", {
        method: "POST", body: { guild_actor_id: guild.guild_actor_id, code: code, domain: domain },
      }).then((data) => {
        if (data && data.ok === false) { error.show(data.message || "Could not set that invite code."); return; }
        toast(data.message || "Saved.", true);
        closeModal();
      }).catch((e) => { error.show(e.message); })
        .finally(() => { submitBtn.disabled = false; });
    });
    body.appendChild(modalActions([submitBtn]));
    openModal(body);
  }

  function renderGuildsTab(app) {
    const ad = { icon: "host", title: "Guilds", text: "Join guilds on Shoot, with their channels as Matrix rooms.", points: ["Join with an invite", "Every channel in one Matrix space", "Chat from your own account"] };
    if (!ctx.has_profile) { renderSectionAd(app, ad); return; }
    const list = el("div", { class: "list" }, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(el("div", { class: "section" }, [
      sectionHead("Guilds", [
        primaryButton("Join Guild", () => openJoinGuildModal(loadGuilds)),
      ]),
      list,
    ]));
    function loadGuilds() {
      list.innerHTML = "";
      list.appendChild(el("div", { class: "muted", text: "Loading…" }));
      api("/widget/api/guilds").then((data) => {
        list.innerHTML = "";
        if (!data.guilds.length) { if (!ctx.can_import) { app.innerHTML = ""; renderSectionAd(app, ad); return; } list.appendChild(el("div", { class: "muted", text: "Not a member of any guilds yet." })); return; }
        data.guilds.forEach((g) => {
          const actions = [small(plainButton("Leave", () => openLeaveGuildModal(g, loadGuilds)))];
          if (data.is_admin) actions.unshift(small(plainButton("Invite Code", () => openGuildInviteCodeModal(g))));
          if (g.space_room_id) actions.unshift(small(linkButton("Open", matrixToUrl(g.space_room_id, null))));
          list.appendChild(el("div", { class: "list-item stack" }, [
            avatarEl(g.icon_url, g.name),
            el("div", { class: "meta" }, [el("div", { class: "name", text: g.name })]),
            el("div", { class: "actions" }, actions),
          ]));
        });
      }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }
    loadGuilds();
  }

  // -- Channel page: avatar/name/summary, owner controls, video tiles ---

  function openChannelPage(username) {
    channelView = { username: username };
    profileView = null; threadView = null; createIdentityView = false; communityView = null; groupView = null;
    render();
  }

  function renderVideoTile(v, channelUsername, isOwner, onChanged) {
    const metaBits = [];
    if (v.published) metaBits.push(timeAgo(v.published));
    if (v.tags && v.tags.length) metaBits.push(v.tags.slice(0, 3).join(", "));
    return el("div", { class: "video-tile" }, [
      el("div", { class: "video-tile-thumb" }, [
        v.thumbnail_url ? el("img", { src: v.thumbnail_url, alt: "" }) : icon("video-call"),
        v.sensitive ? el("span", { class: "video-tile-badge", text: "Sensitive" }) : null,
      ]),
      el("div", { class: "video-tile-info" }, [
        el("div", { class: "name", text: v.name }),
        el("div", { class: "meta", text: metaBits.join(" · ") }),
        v.matrix_room_id ? el("a", {
          text: "View in room", href: matrixToUrl(v.matrix_room_id, v.matrix_event_id), target: "_blank", rel: "noopener",
        }) : null,
        isOwner ? el("div", { class: "row" }, [
          small(plainButton("Edit", () => openEditVideoModal(channelUsername, v, onChanged))),
          small(dangerButton("Delete", () => openDeleteVideoModal(channelUsername, v, onChanged))),
        ]) : null,
      ]),
    ]);
  }

  function renderChannelPage(app, view) {
    const page = bleedPage(() => { channelView = null; currentTab = "channels"; render(); });
    const content = el("div", {}, [loadingNote()]);
    page.appendChild(content);
    app.appendChild(page);
    api("/widget/api/channels/" + encodeURIComponent(view.username)).then((c) => {
      const extra = c.is_owner ? [primaryButton("Publish Video", () => openPublishVideoModal(c.username, () => { loadVideos(); }))] : [];
      content.innerHTML = "";
      content.appendChild(profileHeader({
        banner: c.banner_url, avatar: c.icon_url, name: c.display_name || c.handle, handle: "@" + c.handle, bio: c.summary,
        top: [
          small(linkButton("View public page", c.public_url)),
          small(linkButton("Open", matrixToUrl(c.room_id, null))),
        ],
        extra: extra,
      }));
      const grid = el("div", { class: "video-grid" }, [el("div", { class: "muted", text: "Loading…" })]);
      content.appendChild(el("div", { class: "profile-body" }, [el("h2", { text: "Videos" }), grid]));
      function loadVideos() {
        grid.innerHTML = "";
        api("/widget/api/channels/" + encodeURIComponent(view.username) + "/videos").then((data) => {
          grid.innerHTML = "";
          if (!data.videos.length) { grid.appendChild(el("div", { class: "muted", text: "No videos published yet." })); return; }
          data.videos.forEach((v) => grid.appendChild(renderVideoTile(v, view.username, c.is_owner, loadVideos)));
        }).catch(() => { grid.innerHTML = ""; grid.appendChild(el("div", { class: "muted", text: "Couldn't load videos." })); });
      }
      loadVideos();
    }).catch((e) => {
      content.innerHTML = "";
      content.appendChild(loadingNote(e.message || "Couldn't load that channel."));
    });
  }

  // -- Community page: avatar/name/summary, owner controls --------------

  function openCommunityPage(username) {
    communityView = { username: username };
    profileView = null; threadView = null; createIdentityView = false; channelView = null; groupView = null;
    render();
  }

  function renderCommunityPage(app, view) {
    const page = bleedPage(() => { communityView = null; currentTab = "communities"; render(); });
    const content = el("div", {}, [loadingNote()]);
    page.appendChild(content);
    app.appendChild(page);
    api("/widget/api/communities/" + encodeURIComponent(view.username)).then((c) => {
      const extra = [el("div", { class: "sub", text: c.moderator_count + " moderator" + (c.moderator_count === 1 ? "" : "s") })];
      if (c.is_owner) {
        extra.push(el("div", { class: "sub", text: "You created this community. Manage posts, moderators, and settings from its room." }));
      }
      content.innerHTML = "";
      content.appendChild(profileHeader({
        banner: c.banner_url, avatar: c.icon_url, name: c.display_name || c.handle, handle: "@" + c.handle, bio: c.summary,
        top: [
          small(linkButton("View public page", c.public_url)),
          small(linkButton("Open", matrixToUrl(c.room_id, null))),
        ],
        extra: extra,
      }));
    }).catch((e) => {
      content.innerHTML = "";
      content.appendChild(loadingNote(e.message || "Couldn't load that community."));
    });
  }

  // -- Publish video modal ------------------------------------------------

  function formatFileSize(bytes) {
    if (!bytes) return "";
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(0) + " KB";
    return (bytes / (1024 * 1024)).toFixed(1) + " MB";
  }

  // Reads duration/width/height off a locally-staged File via an
  // offscreen <video> element, the one piece of real video metadata a
  // raw-bytes upload can't carry on its own (unlike a native Matrix
  // client, which probes the file and sets these on content.info BEFORE
  // sending -- see widget_publish_video's own docstring for why this
  // matters: PeerTube's remote-video import silently discards a video
  // with no duration, the exact same "delivery succeeds, nothing ever
  // appears, no error anywhere" failure class as a missing thumbnail).
  function probeVideoMetadata(videoSrc) {
    return new Promise((resolve, reject) => {
      const video = document.createElement("video");
      video.preload = "metadata";
      video.src = videoSrc;
      video.addEventListener("loadedmetadata", () => {
        resolve({
          durationMs: isFinite(video.duration) ? Math.round(video.duration * 1000) : null,
          width: video.videoWidth || null,
          height: video.videoHeight || null,
        });
      });
      video.addEventListener("error", () => reject(new Error("Could not read that video's metadata.")));
    });
  }

  // Grabs one frame of videoSrc (an object URL for a locally-staged File,
  // or a real https:// media URL) as a JPEG Blob -- used both for the
  // thumbnail preview and the actual upload, so what's previewed is
  // exactly what gets published. Seeks a little way in rather than
  // grabbing frame zero: a video's very first frame is often a black
  // flash/fade-in, so ~1s (or 10% into a very short clip) is the usual
  // convention for an auto-generated thumbnail.
  function extractVideoThumbnail(videoSrc) {
    return new Promise((resolve, reject) => {
      const video = document.createElement("video");
      video.preload = "metadata";
      video.muted = true;
      video.playsInline = true;
      video.src = videoSrc;
      video.addEventListener("loadedmetadata", () => {
        video.currentTime = Math.min(1, (video.duration || 2) * 0.1);
      });
      video.addEventListener("seeked", () => {
        try {
          const canvas = document.createElement("canvas");
          canvas.width = video.videoWidth;
          canvas.height = video.videoHeight;
          canvas.getContext("2d").drawImage(video, 0, 0, canvas.width, canvas.height);
          canvas.toBlob((blob) => {
            if (blob) resolve(blob);
            else reject(new Error("Could not generate a thumbnail from that video."));
          }, "image/jpeg", 0.85);
        } catch (e) { reject(e); }
      });
      video.addEventListener("error", () => reject(new Error("Could not load that video to generate a thumbnail.")));
    });
  }

  function openPublishVideoModal(channelUsername, onDone) {
    const body = modalBody("Publish a video", true);

    // The file picked here is only read into memory and staged -- nothing
    // is sent to the homeserver until Publish is actually clicked (see
    // doPublish below), so changing your mind (or picking a different
    // file) never wastes an upload.
    let selectedFile = null;
    // {durationMs, width, height} or null -- probed the instant a file is
    // chosen (see probeVideoMetadata's own docstring for why this needs
    // to happen at all).
    let selectedFileMeta = null;
    const mxcInput = el("input", { type: "text", placeholder: "mxc://... (paste an existing one)" });
    const fileInput = el("input", { type: "file", accept: "video/*" });
    const filePreview = el("div", { class: "file-preview hidden" });

    function clearFile() {
      selectedFile = null;
      selectedFileMeta = null;
      fileInput.value = "";
      filePreview.classList.add("hidden");
      filePreview.innerHTML = "";
      fileInput.classList.remove("hidden");
      mxcInput.disabled = false;
    }
    function showFilePreview(file) {
      filePreview.innerHTML = "";
      filePreview.classList.remove("hidden");
      filePreview.appendChild(icon("video-call"));
      filePreview.appendChild(el("div", { class: "grow" }, [
        el("div", { class: "name", text: file.name }),
        el("div", { class: "size", text: formatFileSize(file.size) }),
      ]));
      filePreview.appendChild(iconButton("close", "Remove", (e) => { e.preventDefault(); clearFile(); }));
      fileInput.classList.add("hidden");
    }
    fileInput.addEventListener("change", () => {
      const file = fileInput.files[0];
      if (!file) return;
      selectedFile = file;
      mxcInput.value = "";
      mxcInput.disabled = true;
      showFilePreview(file);
      const objectUrl = URL.createObjectURL(file);
      probeVideoMetadata(objectUrl)
        .then((meta) => { if (selectedFile === file) selectedFileMeta = meta; })
        .catch(() => {}) // best-effort -- publishing still proceeds without duration/dimensions
        .finally(() => URL.revokeObjectURL(objectUrl));
    });
    mxcInput.addEventListener("input", () => {
      fileInput.disabled = !!mxcInput.value.trim();
    });

    body.appendChild(el("div", { class: "sub", text: "Paste an mxc:// you already have, or upload a video file." }));
    body.appendChild(el("div", { class: "row" }, [mxcInput]));
    body.appendChild(el("div", { class: "row" }, [fileInput]));
    body.appendChild(filePreview);

    // Thumbnail: pick an image by hand, or leave it and one gets grabbed
    // automatically from a frame of the video at publish time (only
    // possible when uploading a file directly -- there's no client-side
    // way to generate one from a bare pasted mxc:// without fetching it
    // first, so that path stays manual-thumbnail-only or none at all,
    // same as before this feature existed).
    let thumbnailFile = null;
    const thumbnailInput = el("input", { type: "file", accept: "image/*" });
    const thumbnailPreview = el("div", { class: "file-preview hidden" });
    function clearThumbnail() {
      thumbnailFile = null;
      thumbnailInput.value = "";
      thumbnailPreview.classList.add("hidden");
      thumbnailPreview.innerHTML = "";
      thumbnailInput.classList.remove("hidden");
    }
    function showThumbnailPreview(file) {
      thumbnailPreview.innerHTML = "";
      thumbnailPreview.classList.remove("hidden");
      const img = el("img", { src: URL.createObjectURL(file), alt: "" });
      thumbnailPreview.appendChild(img);
      thumbnailPreview.appendChild(el("div", { class: "grow" }, [
        el("div", { class: "name", text: file.name }),
        el("div", { class: "size", text: formatFileSize(file.size) }),
      ]));
      thumbnailPreview.appendChild(iconButton("close", "Remove", (e) => { e.preventDefault(); clearThumbnail(); }));
      thumbnailInput.classList.add("hidden");
    }
    thumbnailInput.addEventListener("change", () => {
      const file = thumbnailInput.files[0];
      if (!file) return;
      thumbnailFile = file;
      showThumbnailPreview(file);
    });
    body.appendChild(el("div", { class: "sub", text: "Thumbnail (optional) -- leave blank to grab one from the video automatically." }));
    body.appendChild(el("div", { class: "row" }, [thumbnailInput]));
    body.appendChild(thumbnailPreview);

    const nameInput = el("input", { type: "text", placeholder: "Title" });
    const descInput = el("textarea", { placeholder: "Description (optional)", rows: "3" });
    const tagsInput = el("input", { type: "text", placeholder: "Tags, comma-separated (optional)" });
    const categorySelect = dropdown([{ value: "", label: "(no category)" }], "", null, "Category");
    const licenseSelect = dropdown([{ value: "", label: "(no license)" }], "", null, "License");
    const languageInput = el("input", { type: "text", placeholder: "Language code, e.g. en (optional)" });
    const sensitiveCheck = checkRow("Sensitive content", false).input;
    const commentsCheck = checkRow("Comments enabled", true).input;

    api("/widget/api/video_options").then((opts) => {
      categorySelect.setOptions([{ value: "", label: "(no category)" }].concat(opts.categories));
      licenseSelect.setOptions([{ value: "", label: "(no license)" }].concat(opts.licences));
    }).catch(() => {});

    body.appendChild(el("div", { class: "row" }, [nameInput]));
    body.appendChild(el("div", { class: "row" }, [descInput]));
    body.appendChild(el("div", { class: "row" }, [tagsInput]));
    body.appendChild(el("div", { class: "row" }, [categorySelect, licenseSelect, languageInput]));
    body.appendChild(sensitiveCheck.closest(".control-row"));
    body.appendChild(commentsCheck.closest(".control-row"));
    const error = errorBox();
    body.appendChild(error);

    const submitBtn = primaryButton("Publish", () => {
      error.hide();
      const pastedMxc = (mxcInput.value || "").trim();
      if (!selectedFile && !pastedMxc.startsWith("mxc://")) {
        error.show("Paste an mxc:// or choose a video file first.");
        return;
      }
      if (!nameInput.value.trim()) { error.show("A title is required."); return; }
      submitBtn.disabled = true;
      const originalTitle = submitBtn.title;

      function uploadThumbnail(blob, filename) {
        return api("/widget/api/channels/" + encodeURIComponent(channelUsername) + "/upload_thumbnail", {
          method: "POST", headers: { "Content-Type": blob.type || "image/jpeg" }, raw: blob,
        }).then((data) => data.mxc);
      }
      function resolveThumbnailMxc() {
        if (thumbnailFile) return uploadThumbnail(thumbnailFile, thumbnailFile.name);
        if (!selectedFile) return Promise.resolve(""); // paste-mxc path -- no local video to grab a frame from
        submitBtn.title = "Generating thumbnail…";
        const objectUrl = URL.createObjectURL(selectedFile);
        return extractVideoThumbnail(objectUrl)
          .then((blob) => uploadThumbnail(blob, "thumbnail.jpg"))
          // Best-effort: a failed auto-thumbnail should never block
          // publishing the video itself -- same "no thumbnail is just a
          // degraded case, not an error" fallback _handle_publish's own
          // confirmation message already describes.
          .catch(() => "")
          .finally(() => URL.revokeObjectURL(objectUrl));
      }

      function doPublish(mxc, filename, mimetype, size, thumbnailMxc, meta) {
        submitBtn.title = "Publishing…";
        return api("/widget/api/channels/" + encodeURIComponent(channelUsername) + "/publish", {
          method: "POST",
          body: {
            mxc: mxc, filename: filename || "", mimetype: mimetype || "", size: size || null,
            thumbnail_mxc: thumbnailMxc || "",
            duration_ms: meta ? meta.durationMs : null,
            width: meta ? meta.width : null,
            height: meta ? meta.height : null,
            name: nameInput.value.trim(),
            description: descInput.value.trim(),
            tags: tagsInput.value.trim(),
            category: categorySelect.value,
            license: licenseSelect.value,
            language: languageInput.value.trim(),
            sensitive: sensitiveCheck.checked,
            comments_enabled: commentsCheck.checked,
          },
        }).then((data) => {
          if (data && data.ok === false) { error.show(data.message || "Could not publish that video."); return; }
          toast(data.message || "Submitted.", true);
          closeModal();
          if (onDone) onDone();
        });
      }

      let publishPromise;
      if (selectedFile) {
        submitBtn.title = "Uploading…";
        // selectedFileMeta is usually already populated (probed the instant
        // the file was chosen -- see fileInput's own change handler), but a
        // Publish click right after picking a file could beat that probe to
        // the punch; re-probing here if it's not ready yet (same function,
        // same file) is cheap and makes sure duration/width/height are
        // never silently skipped just from timing.
        const metaPromise = selectedFileMeta
          ? Promise.resolve(selectedFileMeta)
          : probeVideoMetadata(URL.createObjectURL(selectedFile)).catch(() => null);
        publishPromise = Promise.all([
          api("/widget/api/channels/" + encodeURIComponent(channelUsername) + "/upload_video", {
            method: "POST", headers: { "Content-Type": selectedFile.type || "video/mp4" }, raw: selectedFile,
          }),
          resolveThumbnailMxc(),
          metaPromise,
        ]).then(([data, thumbnailMxc, meta]) => doPublish(data.mxc, selectedFile.name, data.mimetype, data.size, thumbnailMxc, meta));
      } else {
        publishPromise = resolveThumbnailMxc().then((thumbnailMxc) => doPublish(pastedMxc, "", "", null, thumbnailMxc, null));
      }
      publishPromise
        .catch((e) => { error.show(e.message); })
        .finally(() => { submitBtn.disabled = false; submitBtn.title = originalTitle; });
    });
    body.appendChild(modalActions([submitBtn]));
    openModal(body);
  }

  // -- Edit / delete a published video -----------------------------------

  function openEditVideoModal(channelUsername, video, onDone) {
    const body = modalBody("Edit video", true);
    body.appendChild(el("div", { class: "sub", text: "The video file itself can't be changed here -- everything else can." }));

    // Thumbnail: shows the current one (if any); picking a new file
    // replaces it, otherwise it's left exactly as it was (see
    // widget_edit_video's own docstring for why "didn't touch it" must
    // never be read as "clear it").
    let thumbnailFile = null;
    const thumbnailInput = el("input", { type: "file", accept: "image/*" });
    const thumbnailPreview = el("div", { class: "file-preview" + (video.thumbnail_url ? "" : " hidden") });
    function clearThumbnail() {
      thumbnailFile = null;
      thumbnailInput.value = "";
      thumbnailPreview.classList.add("hidden");
      thumbnailPreview.innerHTML = "";
      thumbnailInput.classList.remove("hidden");
    }
    function showThumbnailPreview(srcUrl, label) {
      thumbnailPreview.innerHTML = "";
      thumbnailPreview.classList.remove("hidden");
      thumbnailPreview.appendChild(el("img", { src: srcUrl, alt: "" }));
      thumbnailPreview.appendChild(el("div", { class: "grow" }, [el("div", { class: "name", text: label })]));
      thumbnailPreview.appendChild(iconButton("close", "Remove", (e) => { e.preventDefault(); clearThumbnail(); }));
      thumbnailInput.classList.add("hidden");
    }
    if (video.thumbnail_url) showThumbnailPreview(video.thumbnail_url, "Current thumbnail");
    thumbnailInput.addEventListener("change", () => {
      const file = thumbnailInput.files[0];
      if (!file) return;
      thumbnailFile = file;
      showThumbnailPreview(URL.createObjectURL(file), file.name);
    });
    body.appendChild(el("div", { class: "sub", text: "Thumbnail" }));
    body.appendChild(el("div", { class: "row" }, [thumbnailInput]));
    body.appendChild(thumbnailPreview);

    const nameInput = el("input", { type: "text", placeholder: "Title", value: video.name || "" });
    const descInput = el("textarea", { placeholder: "Description (optional)", rows: "3", text: video.description || "" });
    const tagsInput = el("input", { type: "text", placeholder: "Tags, comma-separated (optional)", value: (video.tags || []).join(", ") });
    const categorySelect = dropdown([{ value: "", label: "(no category)" }], "", null, "Category");
    const licenseSelect = dropdown([{ value: "", label: "(no license)" }], "", null, "License");
    const languageInput = el("input", { type: "text", placeholder: "Language code, e.g. en (optional)", value: video.language || "" });
    const sensitiveCheck = checkRow("Sensitive content", video.sensitive).input;
    const commentsCheck = checkRow("Comments enabled", video.comments_enabled !== false).input;

    api("/widget/api/video_options").then((opts) => {
      categorySelect.setOptions([{ value: "", label: "(no category)" }].concat(opts.categories));
      licenseSelect.setOptions([{ value: "", label: "(no license)" }].concat(opts.licences));
      categorySelect.value = video.category || "";
      licenseSelect.value = video.license || "";
    }).catch(() => {});

    body.appendChild(el("div", { class: "row" }, [nameInput]));
    body.appendChild(el("div", { class: "row" }, [descInput]));
    body.appendChild(el("div", { class: "row" }, [tagsInput]));
    body.appendChild(el("div", { class: "row" }, [categorySelect, licenseSelect, languageInput]));
    body.appendChild(sensitiveCheck.closest(".control-row"));
    body.appendChild(commentsCheck.closest(".control-row"));
    const error = errorBox();
    body.appendChild(error);

    const submitBtn = primaryButton("Save Changes", () => {
      error.hide();
      if (!nameInput.value.trim()) { error.show("A title is required."); return; }
      submitBtn.disabled = true;
      const originalTitle = submitBtn.title;

      function doEdit(thumbnailMxc) {
        submitBtn.title = "Saving…";
        return api("/widget/api/channels/" + encodeURIComponent(channelUsername) + "/videos/" + encodeURIComponent(video.id) + "/edit", {
          method: "POST",
          body: {
            thumbnail_mxc: thumbnailMxc || "",
            name: nameInput.value.trim(),
            description: descInput.value.trim(),
            tags: tagsInput.value.trim(),
            category: categorySelect.value,
            license: licenseSelect.value,
            language: languageInput.value.trim(),
            sensitive: sensitiveCheck.checked,
            comments_enabled: commentsCheck.checked,
          },
        }).then((data) => {
          if (data && data.ok === false) { error.show(data.message || "Could not save those changes."); return; }
          toast(data.message || "Submitted.", true);
          closeModal();
          if (onDone) onDone();
        });
      }

      const editPromise = thumbnailFile
        ? api("/widget/api/channels/" + encodeURIComponent(channelUsername) + "/upload_thumbnail", {
            method: "POST", headers: { "Content-Type": thumbnailFile.type || "image/jpeg" }, raw: thumbnailFile,
          }).then((data) => doEdit(data.mxc))
        : doEdit("");
      editPromise
        .catch((e) => { error.show(e.message); })
        .finally(() => { submitBtn.disabled = false; submitBtn.title = originalTitle; });
    });
    body.appendChild(modalActions([submitBtn]));
    openModal(body);
  }

  function openDeleteVideoModal(channelUsername, video, onDone) {
    const body = modalBody("Delete \"" + video.name + "\"?");
    body.appendChild(el("div", { class: "sub", text: "This retracts the video from federation. The underlying Matrix video message is left untouched, so you can publish it again afterward." }));
    body.appendChild(modalActions([
      plainButton("Cancel", closeModal),
      dangerButton("Delete", (e) => {
        e.target.disabled = true;
        api("/widget/api/channels/" + encodeURIComponent(channelUsername) + "/videos/" + encodeURIComponent(video.id) + "/unpublish", { method: "POST", body: {} })
          .then((data) => { toast((data && data.message) || "Submitted.", true); })
          .catch((err) => { toast(err.message || "Could not delete that video.", false); })
          .finally(() => { closeModal(); if (onDone) onDone(); });
      }),
    ]));
    openModal(body);
  }

  // -- Admin ------------------------------------------------------------------

  function renderAdminTab(app) {
    const tab = (id, label, iconName) => ({ label: label, icon: iconName, active: adminSubTab === id, onclick: () => { adminSubTab = id; render(); } });
    app.appendChild(pillTabs([
      tab("access", "Access", "key"), tab("identities", "Identities", "user-profile"), tab("rooms", "Rooms", "room"), tab("settings", "Settings", "settings"),
    ]));
    if (adminSubTab === "identities") renderAdminIdentitiesSubTab(app);
    else if (adminSubTab === "rooms") renderAdminRoomsSubTab(app);
    else if (adminSubTab === "settings") renderAdminSettingsSubTab(app);
    else renderAdminAccessSubTab(app);
  }

  function renderAdminAccessSubTab(app) {
    const RULE_TYPES = ["mxid", "homeserver", "room"];
    const typeSelect = dropdown(RULE_TYPES, "mxid", () => syncTierVisibility(), "Rule type");
    const tierSelect = dropdown(["shadow", "full", "matrix-only"], "shadow", null, "Tier");
    // Which domain a grant puts new identities on: only shown when the
    // bridge has more than one; "" keeps a grant's stored domain.
    const domainSelect = dropdown([{ value: "", label: "Domain: keep" }], "", null, "Domain");
    let hasDomains = false;
    const valueInput = el("input", {
      type: "text",
      placeholder: "@user:example.org, example.org, !room:example.org, or #alias:example.org",
    });

    function syncTierVisibility() {
      tierSelect.classList.toggle("hidden", typeSelect.value === "room");
      domainSelect.classList.toggle("hidden", !hasDomains || typeSelect.value === "room");
    }
    syncTierVisibility();

    const statusLine = el("div", { class: "sub", text: "" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function loadGrants() {
      api("/widget/api/admin/grants").then((data) => {
        statusLine.textContent = "Third-party access is currently " + (data.third_party_access ? "ON" : "OFF") + ".";
        hasDomains = (data.domains || []).length > 1;
        if (hasDomains) domainSelect.setOptions([{ value: "", label: "Domain: keep" }].concat(data.domains.map((d) => ({ value: d, label: d }))));
        syncTierVisibility();
        list.innerHTML = "";
        if (!data.grants.length) {
          list.appendChild(el("div", { class: "muted", text: "No grants yet." }));
          return;
        }
        data.grants.forEach((g) => {
          list.appendChild(el("div", { class: "list-item" }, [
            el("div", { class: "meta" }, [
              el("div", { class: "name", text: g.rule_type + ": " + g.value }),
              el("div", { class: "note", text: "tier: " + g.tier + (g.domain ? " · on " + g.domain : "") + " · granted by " + g.granted_by }),
            ]),
            // Removes this row outright, whatever its tier. On a banned
            // row that lifts the ban, hence the "Unban" label.
            small(dangerButton(g.tier === "banned" ? "Unban" : "Revoke", (e) =>
              doAction("/widget/api/admin/revoke", { rule_type: g.rule_type, value: g.value }, e.currentTarget).then(loadGrants))),
          ]));
        });
      }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }

    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Third-party access" }),
      el("div", { class: "sub", text: "Let a user, homeserver, or a single already-bridged room's passive content use this bridge. Tiers: full (may create a profile), shadow (an identity that mirrors their Matrix profile), matrix-only (they can join the bridge's rooms, but nothing they do is bridged)." }),
      statusLine,
      el("div", { class: "row" }, [typeSelect, tierSelect, domainSelect]),
      el("div", { class: "row" }, [
        valueInput,
        primaryButton("Grant", (e) => {
          if (!valueInput.value.trim()) return;
          const body = { rule_type: typeSelect.value, value: valueInput.value.trim() };
          if (typeSelect.value !== "room") body.tier = tierSelect.value;
          if (typeSelect.value !== "room" && domainSelect.value) body.domain = domainSelect.value;
          doAction("/widget/api/admin/allow", body, e.target)
            .then(() => { valueInput.value = ""; loadGrants(); });
        }),
        // Free-form, unlike the per-row Revoke/Unban buttons above, which
        // only delete an EXISTING row via /widget/api/admin/revoke. This
        // acts on whatever's typed into the same type/value inputs the
        // Grant button uses, through /widget/api/admin/disallow and the
        // same _handle_disallow logic as ";disallow": an mxid gets a
        // persisted ban (overriding a wider homeserver/room grant, since
        // more-specific wins), even before it has a grant row of its own;
        // a homeserver or room grant is simply removed.
        dangerButton("Disallow", (e) => {
          if (!valueInput.value.trim()) return;
          const body = { rule_type: typeSelect.value, value: valueInput.value.trim() };
          doAction("/widget/api/admin/disallow", body, e.target)
            .then(() => { valueInput.value = ""; loadGrants(); });
        }),
      ]),
      list,
    ]));
    loadGrants();
  }

  function renderAdminIdentitiesSubTab(app) {
    let allItems = [];
    const filterInput = el("input", { type: "search", placeholder: "Filter by username, owner, display name…" });
    const kindSelect = dropdown(["all", "profile", "channel", "community", "group"].map((k) => ({ value: k, label: k === "all" ? "All kinds" : k })), "all", () => renderList(), "Kind");
    const countLine = el("div", { class: "sub", text: "" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function renderList() {
      const q = filterInput.value.trim().toLowerCase();
      const kind = kindSelect.value;
      const filtered = allItems.filter((it) => {
        if (kind !== "all" && it.kind !== kind) return false;
        if (!q) return true;
        return (it.handle + " " + it.display_name + " " + it.owner_matrix_id + " " + it.room_id).toLowerCase().indexOf(q) !== -1;
      });
      list.innerHTML = "";
      countLine.textContent = filtered.length + " of " + allItems.length + " identities.";
      if (!filtered.length) {
        list.appendChild(el("div", { class: "muted", text: "No matching identities." }));
        return;
      }
      filtered.forEach((it) => {
        const badges = [badge(it.kind, true)];
        if (it.tier) badges.push(badge(it.tier, it.tier === "full"));
        if (it.is_third_party) badges.push(badge("third-party"));
        list.appendChild(el("div", { class: "list-item" }, [
          el("div", { class: "meta" }, [
            el("div", { class: "name wrap" }, badges.concat([el("span", { text: it.handle })])),
            el("div", { class: "note", text: "owner: " + it.owner_matrix_id + (it.room_id ? " · room: " + it.room_id : " · no room yet") }),
          ]),
        ]));
      });
    }

    filterInput.addEventListener("input", renderList);

    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Identities" }),
      el("div", { class: "sub", text: "Every ActivityPub identity this bridge hosts -- profiles, channels, communities, and groups." }),
      el("div", { class: "row" }, [filterInput, kindSelect]),
      countLine,
      list,
    ]));

    api("/widget/api/admin/identities").then((data) => {
      allItems = data.identities;
      renderList();
    }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
  }

  // An admin's actions on one of the bridge's rooms. Those the bot asks
  // about in the room need them in it: "Invite me" gets them there.
  function adminRoomMenu(it) {
    const id = it.room_id;
    const replace = { label: "Replace room", confirm: REPLACE_ROOM, run: (btn) => roomAction("/widget/api/replace_room", id, null, btn) };
    let items = [];
    if (it.kind === "Profile") {
      items = [replace];
      if (it.owner_matrix_id === ctx.matrix_user_id) {
        items.push({ label: "Unlink profile", danger: true, confirm: unlinkProfile(it.maps_to), run: (btn) => roomAction("/widget/api/unlink_profile", id, null, btn) });
        items.push({ label: "Delete profile", danger: true, confirm: deleteProfile(it.maps_to), run: (btn) => roomAction("/widget/api/delete_profile", id, null, btn) });
      }
    } else if (it.kind === "Remote User Room") items = backfillItems(id).concat([replace]);
    else if (it.kind === "Notifications") items = [Object.assign({}, replace, { confirm: REPLACE_NOTIFICATIONS })];
    else if (it.kind === "DM" || it.kind === "Chat") items = [replace];
    else if (it.kind === "Personal Space" && it.owner_matrix_id) items = [replaceSpace("/widget/api/admin/replace_space", { user: it.owner_matrix_id })];
    return moreMenu([{ label: "Invite me", run: (btn) => {
      btn.disabled = true;
      api("/widget/api/admin/room_invite", { method: "POST", body: { room: id } })
        .then(() => toast("Invited, check your invites.", true))
        .catch((e) => toast(e.message, false))
        .finally(() => { btn.disabled = false; });
    } }].concat(items), "Room actions");
  }

  function renderAdminRoomsSubTab(app) {
    let allItems = [];
    const filterInput = el("input", { type: "search", placeholder: "Filter by room id, maps to, owner…" });
    const kindSelect = dropdown([{ value: "all", label: "All kinds" }], "all", () => renderList(), "Kind");
    const countLine = el("div", { class: "sub", text: "" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function renderList() {
      const q = filterInput.value.trim().toLowerCase();
      const kind = kindSelect.value;
      const filtered = allItems.filter((it) => {
        if (kind !== "all" && it.kind !== kind) return false;
        if (!q) return true;
        return (it.room_id + " " + it.kind + " " + it.maps_to + " " + (it.owner_matrix_id || "")).toLowerCase().indexOf(q) !== -1;
      });
      list.innerHTML = "";
      countLine.textContent = filtered.length + " of " + allItems.length + " rooms.";
      if (!filtered.length) {
        list.appendChild(el("div", { class: "muted", text: "No matching rooms." }));
        return;
      }
      filtered.forEach((it) => {
        list.appendChild(el("div", { class: "list-item" }, [
          el("div", { class: "meta" }, [
            el("div", { class: "name wrap" }, [badge(it.kind, true), el("span", { text: it.room_id })]),
            el("div", { class: "note", text: "maps to: " + it.maps_to + " · owner: " + (it.owner_matrix_id || "(shared, no single owner)") }),
          ]),
          adminRoomMenu(it),
        ]));
      });
    }

    filterInput.addEventListener("input", renderList);

    const backstageBody = el("div", {}, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Backstage space" }),
      el("div", { class: "sub", text: "A single shared space every ghost joins once, so eligible rooms (Remote User/Profile/Group/Lemmy community, never DM/Chat/Notifications) can let them self-join instead of being invited every time." }),
      backstageBody,
    ]));

    api("/widget/api/admin/backstage_space").then((data) => {
      backstageBody.innerHTML = "";
      if (!data.enabled) {
        backstageBody.appendChild(el("div", { class: "muted", text: "Disabled (bridge.backstage_space_enabled is off)." + (data.room_id ? " Room ID from before it was disabled: " + data.room_id : "") }));
        return;
      }
      backstageBody.appendChild(el("div", { class: "row" }, [
        el("span", { class: "mono grow", text: data.room_id || "(not created yet)" }),
        plainButton("Receive Invite",
          withConfirm("Receive an invite to the backstage space?", (btn) => {
            return api("/widget/api/admin/backstage_space/invite", { method: "POST", body: {} })
              .then(() => toast("Invited, check your invites.", true))
              .catch((err) => toast(err.message, false))
              .finally(() => { btn.disabled = false; });
          })),
      ]));
    }).catch(() => { backstageBody.innerHTML = ""; backstageBody.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });

    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Mapped rooms" }),
      el("div", { class: "sub", text: "Every Matrix room this bridge has mapped to something ActivityPub-side." }),
      el("div", { class: "row" }, [filterInput, kindSelect]),
      countLine,
      list,
    ]));

    api("/widget/api/admin/rooms").then((data) => {
      allItems = data.rooms;
      const kinds = Array.from(new Set(allItems.map((it) => it.kind))).sort();
      kindSelect.setOptions([{ value: "all", label: "All kinds" }].concat(kinds));
      renderList();
    }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
  }

  function renderAdminSettingsSubTab(app) {
    // Every registered bridge setting, editable or not -- this page
    // doubles as live documentation of all of them (see
    // bridge.bridge_settings), not just the ones it can change. A
    // sensitive setting's value never arrives in `data.settings` at all
    // (see widget_admin_settings), so there's nothing to accidentally
    // render here even by mistake.
    let allItems = [];
    const filterInput = el("input", { type: "search", placeholder: "Filter by key, label, description…" });
    const sectionSelect = dropdown([{ value: "all", label: "All sections" }], "all", () => renderList(), "Section");
    const countLine = el("div", { class: "sub", text: "" });
    const banner = el("div", { class: "source-notice hidden" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function valueControl(item) {
      if (item.sensitive) {
        return el("div", { class: "row note" }, [icon("lock"), el("span", { text: "Set in config.yaml, not shown here." })]);
      }
      if (item.type === "bool") return toggleRow("", "", item.value, null, !item.editable);
      if (item.type === "enum") {
        const choice = dropdown(item.enum_choices || [], item.value, null, item.label);
        choice.disabled = !item.editable;
        return choice;
      }
      if (item.type === "list_str") {
        return el("textarea", { rows: "3", disabled: item.editable ? null : "disabled", text: (item.value || []).join("\n") });
      }
      const inputType = (item.type === "int" || item.type === "float") ? "number" : "text";
      return el("input", Object.assign(
        { type: inputType, value: item.value === null || item.value === undefined ? "" : String(item.value) },
        item.type === "float" ? { step: "any" } : {},
        item.editable ? {} : { disabled: "disabled" },
      ));
    }

    function coerceValue(item, control) {
      if (item.type === "bool") return control.input.checked;
      if (item.type === "int") {
        const n = parseInt(control.value, 10);
        if (Number.isNaN(n)) throw new Error("Enter a whole number.");
        return n;
      }
      if (item.type === "float") {
        const n = parseFloat(control.value);
        if (Number.isNaN(n)) throw new Error("Enter a number.");
        return n;
      }
      if (item.type === "list_str") {
        return control.value.split("\n").map((s) => s.trim()).filter((s) => s.length);
      }
      return control.value;
    }

    function renderList() {
      const q = filterInput.value.trim().toLowerCase();
      const section = sectionSelect.value;
      const filtered = allItems.filter((it) => {
        if (section !== "all" && it.section !== section) return false;
        if (!q) return true;
        return (it.key + " " + it.label + " " + it.description).toLowerCase().indexOf(q) !== -1;
      });
      list.innerHTML = "";
      countLine.textContent = filtered.length + " of " + allItems.length + " settings.";
      if (!filtered.length) {
        list.appendChild(el("div", { class: "muted", text: "No matching settings." }));
        return;
      }
      filtered.forEach((it) => {
        const control = valueControl(it);
        const badges = [badge(it.section, true), badge(
          it.sensitive ? "secret" : !it.editable ? "config.yaml only" : it.source === "database" ? "database override" : "config.yaml")];

        const actions = [];
        if (it.editable) {
          actions.push(small(primaryButton("Save", (e) => {
            let value;
            try { value = coerceValue(it, control); } catch (err) { toast(err.message, false); return; }
            doAction("/widget/api/admin/settings/" + encodeURIComponent(it.key), { value: value }, e.currentTarget).then(loadSettings);
          })));
          if (it.source === "database") {
            actions.push(small(plainButton("Reset to config.yaml value", (e) =>
              doAction("/widget/api/admin/settings/" + encodeURIComponent(it.key) + "/reset", {}, e.currentTarget).then(loadSettings))));
          }
        }

        list.appendChild(el("div", { class: "list-item stack" }, [
          el("div", { class: "meta" }, [
            el("div", { class: "name wrap" }, [el("span", { text: it.label })].concat(badges)),
            el("div", { class: "mono muted", text: it.key }),
            el("div", { class: "note", text: it.description }),
            el("div", { class: "value" }, [control]),
          ]),
          el("div", { class: "actions" }, actions),
        ]));
      });
    }

    function loadSettings() {
      api("/widget/api/admin/settings").then((data) => {
        allItems = data.settings;
        banner.classList.toggle("hidden", !!data.overrides_enabled);
        banner.textContent = data.overrides_enabled ? "" :
          "Database setting overrides are disabled for this deployment (bridge.allow_db_setting_overrides: false): every setting below is config.yaml only.";
        const sections = Array.from(new Set(allItems.map((it) => it.section))).sort();
        sectionSelect.setOptions([{ value: "all", label: "All sections" }].concat(sections));
        renderList();
      }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }

    filterInput.addEventListener("input", renderList);

    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Settings" }),
      el("div", { class: "sub", text: "Every bridge setting, documented here whether or not it can be changed from this page." }),
      banner,
      el("div", { class: "row" }, [filterInput, sectionSelect]),
      countLine,
      list,
    ]));

    loadSettings();
  }

  // What is about a room, in one the user chooses: everything else is the
  // same wherever the widget is opened.
  const rooms = roomChooser({ api: api });

  // What is about a room runs in it: the bot asks and answers there.
  function roomAction(path, roomId, body, btn, after) {
    if (btn) btn.disabled = true;
    return api(path, { method: "POST", body: Object.assign({ room_id: roomId }, body || {}) })
      .then(() => { toast("Done. The bot's answer is in that room.", true); if (after) after(); })
      .catch((e) => toast(e.message, false))
      .finally(() => { if (btn) btn.disabled = false; });
  }
  function backfillItems(roomId) {
    return [
      { label: "Backfill latest " + ctx.backfill_default_count + " posts", run: (btn) => roomAction("/widget/api/backfill", roomId, null, btn) },
      ctx.is_admin ? { label: "Backfill custom amount…", run: (btn) => askNumber("Backfill", "Number of posts").then((n) => { if (n) roomAction("/widget/api/backfill", roomId, { count: n }, btn); }) } : null,
    ];
  }
  // A space has no timeline for the bot to ask in, so this asks here.
  function replaceSpace(path, body, after) {
    return { label: "Replace space", confirm: { title: "Replace this space?", button: "Replace space", points: [
      "A new space is made, and every room in this one is moved into it, in the same order.",
      "This space is emptied and marked as replaced. The rooms themselves don't change.",
      "You're invited to the new space: accept the invite to see it.",
    ] }, run: (btn) => {
      btn.disabled = true;
      return api(path, { method: "POST", body: body })
        .then(() => { toast("Done. Accept the invite to the new space.", true); if (after) after(); })
        .catch((e) => toast(e.message, false))
        .finally(() => { btn.disabled = false; });
    } };
  }
  // What each of these does, said before it is done (see confirmDialog).
  const ASKS_IN_ROOM = "The bot then asks you to confirm in the room. Nothing happens until you do.";
  const REPLACE_ROOM = { title: "Replace this room?", button: "Replace room", danger: true, text: "A new room takes this one's place. Nothing changes on the fediverse.", points: [
    "A new room is made for the same purpose, set up the way the bridge sets rooms up now, and linked to this one.",
    "This room is closed off (tombstoned) and renamed to end in \"(Replaced\" and the date. Nobody is removed from it, and its history stays.",
    "For a Profile Room or an account's room, the other people of this server in it are invited to the new one too.",
    ASKS_IN_ROOM,
  ] };
  const REPLACE_NOTIFICATIONS = { title: "Replace your Notifications room?", button: "Replace room", danger: true, points: [
    "A new Notifications room is made, and the bot's notifications go there from then on.",
    "This one is closed off (tombstoned) and renamed to end in \"(Replaced\" and the date. Its history stays.",
    ASKS_IN_ROOM,
  ] };
  function unlinkProfile(who) {
    return { title: "Unlink " + (who || "this identity") + " from its Profile Room?", button: "Unlink", danger: true, points: [
      "Nothing posted in the room is published any more.",
      "Anyone with enough power in the room could then make it a different identity's Profile Room.",
      "The identity keeps its followers, follows and keys, and nothing is sent to the fediverse. You can link it to a room again later.",
      ASKS_IN_ROOM,
    ] };
  }
  function deleteProfile(who) {
    return { title: "Delete " + (who || "this identity") + "?", button: "Delete identity", danger: true, text: "This can't be undone.", points: [
      "Every follower's instance is told the account is deleted.",
      "Its keys, followers and follows are erased for good.",
      "You're removed from the other rooms the bridge made for it, and from your space if it's your last identity.",
      "The Profile Room stays, renamed to end in \"(Deleted)\", for you to leave when you like.",
      "The bot lists all of this in the room and asks you to confirm there. Nothing happens until you do.",
    ] };
  }

  async function loadContext() {
    const first = !ctx;
    const atHome = () => currentTab === "home" && !(profileView || threadView || createIdentityView || channelView || communityView || groupView);
    ctx = bridge.absent ? localContext() : await api("/widget/api/context");
    contextKnown();
    contextLoaded();
    rememberHints();
    if (!first) {
      await loadIdentityState();
      render();
      return;
    }
    // Home is drawn already: leave its feed and search box alone.
    if (homeState && atHome()) { renderSidebar(); refreshHomeMenu(); } else render();
    loadIdentityState().catch(() => {}).then(() => { if (atHome()) renderSidebar(); else render(); });
  }

  // -- the client's Back (shared: ui.js steps) ------------------------------------

  function stepNow() {
    return {
      tab: currentTab,
      sub: currentTab === "settings" ? settingsSubTab : currentTab === "admin" ? adminSubTab : undefined,
      feed: currentTab === "home" && homeState ? { mode: homeState.mode, domain: homeState.domain, scope: homeState.scope } : null,
      view: createIdentityView ? { name: "new-identity", data: createIdentityView } : profileView ? { name: "account", data: profileView } : threadView ? { name: "thread", data: threadView } : channelView ? { name: "channel", data: channelView } : communityView ? { name: "community", data: communityView } : groupView ? { name: "group", data: groupView } : null,
    };
  }
  function showStep(step) {
    const open = (name) => (step.view && step.view.name === name ? step.view.data : null);
    currentTab = step.tab;
    if (step.tab === "settings") settingsSubTab = step.sub || "general";
    if (step.tab === "admin") adminSubTab = step.sub || "access";
    createIdentityView = open("new-identity");
    profileView = open("account");
    threadView = open("thread");
    channelView = open("channel");
    communityView = open("community");
    groupView = open("group");
    mobileMenuOpen = false;
    if (step.tab === "home" && step.live) homeState = step.live;
    else if (step.tab === "home" && step.feed && !(homeState && homeState.mode === step.feed.mode && homeState.domain === step.feed.domain && homeState.scope === step.feed.scope)) homeState = newHomeState(step.feed);
    if (step.tab === "home" && step.feed) saveBrowseChoice((step.feed.scope === "home" ? FOLLOWING : "") + (step.feed.domain || ""));
    render();
  }

  // Bumped on every start() call and on Cancel -- a stale attempt (the
  // get_openid call that already timed out, or one still in flight when
  // the user cancels) checks this before touching the DOM, so a late
  // response from an abandoned attempt can never clobber a newer one.
  let startGeneration = 0;
  let connectError = "";
  let connecting = null;

  function failConnecting(message) {
    startGeneration++;
    connectError = message;
    if (signIn) signIn.fail(new Error(message));
    render();
  }

  function renderConnectError(app) {
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Couldn't connect" }),
      el("div", { class: "sub", text: connectError }),
      el("div", { class: "row" }, [primaryButton("Retry", () => start()), connectOptions()]),
    ]));
  }

  // "Connecting…", in place of whatever needs the sign-in.
  function connectingNode() {
    if (!connecting) {
      const cancelBtn = plainButton("Cancel", () => failConnecting("Cancelled."));
      cancelBtn.classList.add("hidden");
      connecting = el("div", { class: "spinner" }, [el("div", { text: "Connecting…" }), cancelBtn]);
      setTimeout(() => { cancelBtn.classList.remove("hidden"); }, 3000);
    }
    return connecting;
  }

  async function start() {
    const myGeneration = ++startGeneration;
    sessionId = null;
    homeState = null;
    steps.forgetFeeds();
    connecting = null;
    connectError = "";
    signIn = {};
    signIn.done = new Promise((resolve, reject) => { signIn.ok = resolve; signIn.fail = reject; });
    signIn.done.catch(() => {});
    render();
    try {
      bridge.restart = start; // the Sign In button starts again
      await findBridge(params);
      if (myGeneration !== startGeneration) return;
      if (!bridge.absent) {
        const creds = await getOpenIdToken();
        if (myGeneration !== startGeneration) return; // cancelled, or superseded by a newer attempt
        let session = null, refused = null;
        try {
          session = await api("/widget/api/session", {
            method: "POST",
            body: { access_token: creds.access_token, matrix_server_name: creds.matrix_server_name },
          });
        } catch (e) { refused = e; }
        if (myGeneration !== startGeneration) return;
        // Not one of this bridge's users: their own homeserver's bridge,
        // if it has one, so its posts and rooms are theirs.
        if (refused || session.outsider) {
          const home = await signInAtHome(creds);
          if (myGeneration !== startGeneration) return;
          if (home) { session = home; refused = null; }
        }
        if (refused) throw refused;
        if (!tooOld(session) && acceptSession(session)) { sessionId = session.session_id; outsider = !!session.outsider; }
      }
      if (bridge.absent) outsider = true;
      signIn.ok();
      syncPrefs(bridge.absent ? null : api, instancesSynced);
      if (refreshHome) refreshHome();
      await loadContext();
    } catch (e) {
      if (myGeneration !== startGeneration) return;
      failConnecting(e.message);
    }
  }

  let collapsedBefore = false;
  try { collapsedBefore = localStorage.getItem("fediverse-bridge-sidebar-collapsed") === "1"; } catch (e) {}
  initSidebar("fediverse-bridge-sidebar-width", collapsedBefore);
  initFloatingButtons(() => { mobileMenuOpen = true; render(); });

  steps.begin({ now: stepNow, live: () => (currentTab === "home" ? homeState : null), show: showStep });
  start();
})();
</script>
</body>
</html>
""").replace("/*DIRECT_JS*/", (Path(__file__).parent / "widget_direct.js").read_text(encoding="utf-8")),
            nav=[("public", "Home"), ("user-profile-solid", "Profile"), ("settings", "Settings")])
