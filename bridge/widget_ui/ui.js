
  // Shared by the three bridges' widgets: see widget_ui/__init__.py. Runs
  // inside each page's own script, before its screens.

  // Started: a bundled copy's loader (widget_ui.export_bundle) falls back
  // to the copy's own page if the bridge's never gets this far.
  window.__widgetBooted = true;

  // -- where the bridge is -------------------------------------------------

  // The page is served by the bridge, or is a copy an app bundles
  // (widget_ui.export_bundle), loaded from the app's own files.
  const BUNDLED = false; // set by export_bundle
  // What the page and the bridge speak: a bridge answers what a page asks
  // with a version from its API_MIN up (widget_ui.API_VERSION, API_MIN).
  const WIDGET_API = 1;
  const bridge = {
    base: "",      // the bridge's address; "" is the page's own server
    absent: false, // no bridge for this user: the page loads everything itself
    why: "",       // why there's none, said where it matters ("none", "old", "no_access", "paused")
    offer: false,  // a bundled copy without a bridge: offers to sign in to one
    failed: "",    // the bridge signed in to that gave no access, as its host
    asked: false,  // signed in to a bridge the user chose: a session without access is refused
    restart: null, // the page's start(), to sign in again
    url(path) { return this.base + path; },
  };
  // What the page was opened with. An app may give it after "#" instead of
  // "?", so that no server is told who opened it.
  function pageParams() {
    if (!pageParams.kept) {
      pageParams.kept = new URLSearchParams(location.search);
      new URLSearchParams((location.hash || "").slice(1)).forEach((value, key) => pageParams.kept.set(key, value));
    }
    return pageParams.kept;
  }
  // Messages to and from the client the page is a widget of, over the
  // channel an app that runs it in a sealed frame gives it (page/loader.js).
  function toClient(message) {
    if (window.__widgetPort) window.__widgetPort.post(message); else window.parent.postMessage(message, "*");
  }
  function onClient(listener) {
    if (window.__widgetPort) window.__widgetPort.listen(listener); else window.addEventListener("message", listener);
  }
  // A bundled copy's config.json, which ships with the app: which bridge to
  // use, and for whom, and what the page would otherwise ask the bridge for
  // (its "instances", "relays"...). The bridge never comes from the page's
  // address, which a room's widget could point anywhere.
  let bundle = {};
  // A bundled copy uses a bridge only for users of the homeservers config.json
  // names for it: "bridges", a list of {url or server, servers, sign_in}, the
  // first whose servers name the user's ("*": anyone) is theirs. "server"
  // names a server whose well-known lists the bridge (see wellKnownBridge).
  // It signs in straight away, unless "sign_in" is "ask" (kept from before
  // there was a choice: a user who signed in to it then still is). A single
  // "bridge" is read the same way. Anyone else may sign in to a bridge they
  // choose, remembered.
  async function findBridge(params) {
    if (!BUNDLED) return;
    Object.assign(bridge, { base: "", absent: false, why: "", offer: false, failed: "", asked: false });
    bundle = {};
    try {
      // page/loader.js has it already where the app gave it.
      const res = window.__widgetConfig ? null : await fetch("config.json", { cache: "no-store" });
      const found = window.__widgetConfig || (res.ok ? await res.json() : null);
      if (found && typeof found === "object" && !Array.isArray(found)) bundle = found;
    } catch (e) {}
    const user = params.get("user") || "";
    const server = user.slice(user.indexOf(":") + 1).toLowerCase();
    if (user.startsWith("@") && server && withoutBridge(user)) {
      // The user chose to go on without it, when it couldn't be reached.
      Object.assign(bridge, { absent: true, why: "paused" });
      return;
    }
    const entries = Array.isArray(bundle.bridges) ? bundle.bridges : bundle.bridge ? [bundle.bridge] : [];
    const entry = user.startsWith("@") && server ? entries.find((e) => {
      const servers = e && Array.isArray(e.servers) ? e.servers.map((s) => String(s).toLowerCase()) : [];
      return servers.includes(server) || servers.includes("*");
    }) : null;
    bridge.absent = true;
    bridge.why = "none";
    if (!user.startsWith("@") || !server) return;
    bridge.offer = true;
    if (entry && entry.sign_in !== "ask") {
      const base = await entryBridge(entry);
      if (base) Object.assign(bridge, { base, absent: false, why: "", offer: false });
      return;
    }
    let chosen = chosenBridge(user);
    // Signed in to an "ask" entry's bridge before choices were remembered.
    const old = entry && cleanBase(entry.url);
    if (!chosen && old && signedInBefore(old, user)) chosen = old;
    if (chosen) Object.assign(bridge, { base: chosen, absent: false, why: "", offer: false, asked: true });
  }
  // Browsing without the bridge, for the rest of the session: offered when
  // signing in to it fails, so a bridge (or its page) being down still
  // leaves the timelines, which the page loads itself. page/loader.js reads
  // the same flag and starts the bundled page.
  function withoutBridgeKey(user) { return "widget-without-bridge " + user; }
  function withoutBridge(user) {
    try { return sessionStorage.getItem(withoutBridgeKey(user)) === "1"; } catch (e) { return false; }
  }
  function setWithoutBridge(on) {
    const user = pageParams().get("user") || "";
    try {
      if (on) sessionStorage.setItem(withoutBridgeKey(user), "1");
      else sessionStorage.removeItem(withoutBridgeKey(user));
    } catch (e) { return; }
    location.reload();
  }
  // What a "Couldn't connect" screen offers besides Retry, in a copy an app
  // bundles (only it has a page of its own to go on with), once it's known
  // whether the bridge answers at all: if it does and this is the bridge's
  // own page (page/loader.js sets __widgetLiveBase), the copy's page, still
  // with the bridge, in case it's the bridge's page that is broken; if it
  // doesn't, browsing without it.
  function connectOptions() {
    const holder = el("span", { class: "contents" });
    const user = pageParams().get("user") || "";
    if (!BUNDLED || !user.startsWith("@") || bridge.absent || !bridge.base) return holder;
    fetchSoon(bridge.url("/widget/bundle/manifest.json"))
      .then((res) => res.ok, () => false)
      .then((up) => {
        const live = typeof window.__widgetLiveBase === "string" ? window.__widgetLiveBase : "";
        if (up && live) holder.appendChild(plainButton("Use the app's copy", () => useAppsCopy(live)));
        else if (!up) holder.appendChild(plainButton("Browse without the bridge", () => setWithoutBridge(true)));
      });
    return holder;
  }
  // The copy's own page, with the bridge, for the rest of the session: the
  // flag page/loader.js sets itself when the bridge's page fails to start.
  function useAppsCopy(live) {
    try { sessionStorage.setItem("widget-bundled-only " + live, "1"); } catch (e) { return; }
    location.reload();
  }

  // An https address with no query, as a bridge's base; null if it isn't one.
  function cleanBase(text) {
    let url;
    try { url = new URL(String(text)); } catch (e) { return null; }
    if (url.protocol !== "https:" || url.username || url.password) return null;
    return url.origin + url.pathname.replace(/\/+$/, "");
  }
  function hostOf(text) {
    try { return new URL(String(text)).host; } catch (e) { return ""; }
  }
  async function entryBridge(entry) {
    if (typeof entry.server === "string" && entry.server) return wellKnownBridge(entry.server);
    return cleanBase(entry.url);
  }
  function fetchSoon(url) {
    const stop = new AbortController();
    const timer = setTimeout(() => stop.abort(), 8000);
    return fetch(url, { signal: stop.signal, cache: "no-store", credentials: "omit" }).finally(() => clearTimeout(timer));
  }
  // The bridge of this kind (BRIDGE_KIND) a server lists in its Matrix
  // client well-known, under WELL_KNOWN_BRIDGES: {"activitypub": url,
  // "atproto": url, "nostr": url}. One address then finds all three. null
  // if it lists none.
  const WELL_KNOWN_BRIDGES = "software.haven.bridges";
  async function wellKnownBridge(server) {
    const host = hostOf("https://" + String(server).trim().replace(/^https?:\/\//i, "").replace(/\/.*$/, ""));
    if (!host) return null;
    try {
      const res = await fetchSoon("https://" + host + "/.well-known/matrix/client");
      if (!res.ok) return null;
      const listed = ((await res.json()) || {})[WELL_KNOWN_BRIDGES];
      return listed && typeof listed[BRIDGE_KIND] === "string" ? cleanBase(listed[BRIDGE_KIND]) : null;
    } catch (e) { return null; }
  }
  // A widget a bridge serves, opened by someone this bridge treats as an
  // outsider: the bridge of this kind their own homeserver lists, which
  // signs them in as one of its users, if it isn't this one. Its address
  // comes from their homeserver (the OpenID token's), never from the URL.
  async function homeBridgeOf(serverName) {
    if (BUNDLED || typeof serverName !== "string" || !serverName) return null;
    const base = await wellKnownBridge(serverName);
    return base && hostOf(base) !== location.host ? base : null;
  }
  // Whether a session's bridge speaks at least this page's API: a page
  // served by one bridge may be newer than the user's own.
  function speaksOurApi(session) {
    return !!session && session.api >= WIDGET_API && !(session.api_min > WIDGET_API);
  }
  // Whether base is a bridge of this kind: its manifest says so.
  async function isBridge(base) {
    try {
      const res = await fetchSoon(base + "/widget/bundle/manifest.json");
      return res.ok && ((await res.json()) || {}).bridge === BRIDGE_KIND;
    } catch (e) { return false; }
  }
  // What someone typed: a server that lists a bridge of this kind
  // ("example.org"), or a bridge's own address ("bridge.example.org"), with
  // or without "https://" or "http://" in front. Always reached over https.
  async function resolveBridge(text) {
    const typed = String(text || "").trim().replace(/^https?:\/\//i, "");
    if (!typed) return null;
    const base = cleanBase("https://" + typed);
    if (!base) return null;
    if (new URL(base).pathname === "/") {
      const listed = await wellKnownBridge(new URL(base).host);
      if (listed) return listed;
    }
    return await isBridge(base) ? base : null;
  }
  function choiceKey(user) { return "bridge-choice:" + user; }
  function chosenBridge(user) {
    try { return cleanBase(localStorage.getItem(choiceKey(user)) || ""); } catch (e) { return null; }
  }
  function signInKey(base, user) { return "bridge-sign-in:" + base + " " + user; }
  function signedInBefore(base, user) {
    try { return localStorage.getItem(signInKey(base, user)) === "1"; } catch (e) { return false; }
  }
  function forgetChoice(base, user) {
    try { localStorage.removeItem(choiceKey(user)); localStorage.removeItem(signInKey(base, user)); } catch (e) {}
  }
  // The Sign In button: which bridge, then the page starts again with it.
  // The user's homeserver is chosen if it lists a bridge, else an address
  // they type.
  function signInToBridge(network) {
    const user = pageParams().get("user") || "";
    const home = user.slice(user.indexOf(":") + 1);
    const body = modalBody("Sign in to a bridge");
    const error = errorBox();
    const typed = el("input", { type: "text", placeholder: "Server or bridge address", autocomplete: "off", spellcheck: "false" });
    const other = el("div", { class: "bridge-address hidden" }, [typed]);
    let picked = null, homeBase = null;
    const rows = {};
    function row(key, title, note) {
      const radio = el("input", { type: "radio", name: "bridge-choice", value: key });
      radio.addEventListener("change", () => pick(key));
      const node = el("label", { class: "cp-room-row" }, [
        radio,
        el("div", { class: "meta" }, [el("div", { class: "name", text: title }), el("div", { class: "note", text: note })]),
      ]);
      rows[key] = { node, radio };
      return node;
    }
    function pick(key) {
      picked = key;
      error.hide();
      Object.keys(rows).forEach((k) => {
        rows[k].radio.checked = k === key;
        rows[k].node.classList.toggle("current", k === key);
      });
      other.classList.toggle("hidden", key !== "other");
      if (key === "other") typed.focus();
    }
    function enable(key, on) {
      rows[key].radio.disabled = !on;
      rows[key].node.classList.toggle("disabled", !on);
    }
    const list = el("div", { class: "cp-room-list", role: "radiogroup", "aria-label": "Where to sign in" }, [
      row("home", "Your homeserver", home + ": looking for its " + network + " bridge…"),
      row("other", "Another server", "Type its address, like example.org, or a bridge's own address"),
    ]);
    enable("home", false);
    wellKnownBridge(home).then((base) => {
      homeBase = base;
      enable("home", !!base);
      rows.home.node.querySelector(".note").textContent = home + (base ? "" : ": doesn't list a " + network + " bridge");
      // Unless the user has already chosen.
      if (!picked) pick(base ? "home" : "other");
    });
    async function submit() {
      if (!picked) { error.show("Choose where to sign in."); return; }
      let base = homeBase, where = home;
      if (picked === "other") {
        where = typed.value.trim();
        if (!where) { error.show("Type a server or bridge address."); return; }
        go.disabled = true;
        base = await resolveBridge(where);
        go.disabled = false;
      }
      if (!base) { error.show("Couldn't find a " + network + " bridge at " + where + "."); return; }
      try { localStorage.setItem(choiceKey(user), base); } catch (e) {}
      closeModal();
      if (bridge.restart) bridge.restart();
    }
    typed.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); submit(); } });
    const go = primaryButton("Sign In", submit);
    body.appendChild(el("div", { class: "sub", text: "Choose the server whose " + network + " bridge has given you access. Signing in tells that bridge your Matrix ID." }));
    body.appendChild(list);
    body.appendChild(other);
    body.appendChild(error);
    body.appendChild(modalActions([plainButton("Cancel", closeModal), go]));
    openModal(body);
  }
  // A session from a bridge the user signed in to on purpose, which gives
  // them nothing (no access there): back to doing without, said so, and
  // not tried again by itself. False: don't use the session.
  function acceptSession(session) {
    if (!bridge.asked || !session.outsider) return true;
    forgetChoice(bridge.base, pageParams().get("user") || "");
    Object.assign(bridge, { offer: true, failed: hostOf(bridge.base), base: "", absent: true, why: "no_access", asked: false });
    return false;
  }
  // A list of strings from config.json.
  function bundleList(key) {
    return Array.isArray(bundle[key]) ? bundle[key].filter((v) => typeof v === "string" && v) : [];
  }
  // The user's Matrix ID, as the app says it: a bundled copy without a
  // bridge has no one to ask. Only ever shown, never trusted.
  function userFromAddress(params) {
    const user = params.get("user") || "";
    return /^@[^:\s]+:[^\s]+$/.test(user) ? user : "";
  }

  // -- elements ------------------------------------------------------------

  // Whether a link may be followed: never a javascript: one, wherever it
  // came from.
  function safeLink(url) {
    try { return ["https:", "http:", "mailto:", "matrix:"].includes(new URL(url, location.href).protocol); } catch (e) { return false; }
  }

  // A div or span with a click handler also works from the keyboard.
  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    Object.keys(attrs || {}).forEach((k) => {
      const value = attrs[k];
      if (value === undefined || value === null || value === false) return;
      if (k === "text") node.textContent = value;
      else if (k === "class") node.className = value;
      else if (k.indexOf("on") === 0) node.addEventListener(k.slice(2), value);
      else if (k === "href" && !safeLink(value)) return;
      else node.setAttribute(k, value === true ? "" : value);
    });
    if (attrs && attrs.onclick && (tag === "div" || tag === "span")) keyboardClick(node);
    (children || []).forEach((c) => { if (c) node.appendChild(typeof c === "string" ? document.createTextNode(c) : c); });
    return node;
  }
  function keyboardClick(node) {
    node.setAttribute("tabindex", "0");
    node.setAttribute("role", "button");
    node.addEventListener("keydown", (e) => {
      if (e.target !== node || (e.key !== "Enter" && e.key !== " ")) return;
      e.preventDefault();
      node.click();
    });
  }

  function icon(name, extraClass) {
    const NS = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(NS, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "currentColor");
    svg.setAttribute("aria-hidden", "true");
    (ICONS[name] || []).forEach((p) => {
      const path = document.createElementNS(NS, "path");
      path.setAttribute("d", p[0]);
      if (p[1]) { path.setAttribute("fill-rule", "evenodd"); path.setAttribute("clip-rule", "evenodd"); }
      svg.appendChild(path);
    });
    const holder = el("span", { class: "icon" + (extraClass ? " " + extraClass : "") });
    holder.dataset.icon = name; // for sizing one whose drawing fills less or more of its box
    holder.appendChild(svg);
    return holder;
  }

  // An <img> for url, or an initial-letter circle when there is none or it
  // fails to load.
  function avatarEl(url, label, extraClass, onclick) {
    const cls = "avatar" + (extraClass ? " " + extraClass : "");
    const initial = ((label || "").trim().charAt(0) || "?").toUpperCase();
    const fallback = () => el("div", { class: cls + " avatar-fallback", text: initial, onclick: onclick });
    if (!url) return fallback();
    const img = el("img", { class: cls, src: url, alt: "", onclick: onclick });
    img.addEventListener("error", () => { img.replaceWith(fallback()); }, { once: true });
    return img;
  }

  // HTML may be a stranger's post, so none of it is used as it is: what is
  // on these lists is built anew, and the rest is left out (an element's
  // text stays, except that of DROPPED ones).
  const ALLOWED = new Set(["a", "abbr", "b", "blockquote", "br", "cite", "code", "del", "div", "em", "h1", "h2", "h3", "h4", "h5",
    "h6", "hr", "i", "img", "ins", "li", "mark", "ol", "p", "pre", "q", "rp", "rt", "ruby", "s", "small", "span", "strong", "sub",
    "sup", "table", "tbody", "td", "th", "thead", "tr", "u", "ul"]);
  const DROPPED = new Set(["script", "style", "template", "noscript", "iframe", "object", "embed", "svg", "math", "head", "title",
    "textarea", "select", "xmp", "noembed", "noframes", "plaintext"]);
  const CLASSES = new Set(["emoji", "hashtag", "mention", "invisible", "ellipsis"]);
  const MAX_DEPTH = 50;
  function copyAllowed(from, to, depth) {
    from.childNodes.forEach((child) => {
      if (child.nodeType === Node.TEXT_NODE) { to.appendChild(document.createTextNode(child.data)); return; }
      if (child.nodeType !== Node.ELEMENT_NODE) return;
      const tag = child.localName;
      if (DROPPED.has(tag) || depth > MAX_DEPTH) return;
      if (!ALLOWED.has(tag)) { copyAllowed(child, to, depth + 1); return; }
      const copy = document.createElement(tag);
      const classes = [...child.classList].filter((c) => CLASSES.has(c));
      if (classes.length) copy.className = classes.join(" ");
      if (tag === "a") {
        const href = child.getAttribute("href");
        if (href && safeLink(href)) { copy.href = href; copy.target = "_blank"; copy.rel = "nofollow noopener noreferrer"; }
        ["data-pubkey", "data-ref"].forEach((name) => { if (child.hasAttribute(name)) copy.setAttribute(name, child.getAttribute(name)); });
      } else if (tag === "img") {
        const src = child.getAttribute("src") || "";
        if (!/^https?:\/\//i.test(src)) return;
        copy.src = src;
        copy.alt = child.getAttribute("alt") || "";
        copy.loading = "lazy";
      }
      if (child.title) copy.title = child.title;
      copyAllowed(child, copy, depth + 1);
      to.appendChild(copy);
    });
  }
  function setHtml(node, html) {
    // A document of its own: nothing in it runs or loads.
    const parsed = new DOMParser().parseFromString(html || "", "text/html");
    node.textContent = "";
    copyAllowed(parsed.body, node, 0);
    return node;
  }

  // A display name that may carry inline custom emoji as HTML.
  function nameNode(tag, cls, plain, nameHtml, onclick) {
    const node = el(tag, { class: cls, onclick: onclick });
    if (nameHtml) setHtml(node, nameHtml); else node.textContent = plain;
    return node;
  }

  // The colors Element gives names, picked the way Haven does.
  function nameColorClass(id) {
    let sum = 0;
    for (let i = 0; i < (id || "").length; i++) sum += id.charCodeAt(i);
    return "name-" + (sum % 6 + 1);
  }

  // -- buttons ---------------------------------------------------------------

  function button(kind, title, handler) {
    return el("button", { class: "btn" + (kind ? " " + kind : ""), type: "button", onclick: handler, title: title, text: title });
  }
  function primaryButton(title, handler) { return button("primary", title, handler); }
  function plainButton(title, handler) { return button("", title, handler); }
  function dangerButton(title, handler) { return button("danger", title, handler); }
  function small(node) { node.classList.add("small"); return node; }
  function linkButton(title, href) {
    return el("a", { class: "btn", text: title, title: title, href: href, target: "_blank", rel: "noopener" });
  }
  function iconButton(name, title, handler, extraClass) {
    return el("button", { class: "icon-btn" + (extraClass ? " " + extraClass : ""), type: "button", title: title, "aria-label": title, onclick: handler }, [icon(name)]);
  }
  function copyButton(text, title) {
    return iconButton("copy", title, () => { try { navigator.clipboard.writeText(text); toast("Copied.", true); } catch (e) {} });
  }

  // A "..." button opening a short list of actions. Each item is
  // { label, run(btn), danger, confirm }: one with confirm asks first, beside
  // the button if it is a question, in confirmDialog if it is one's
  // { title, ... }. Returns null when no item is left, so a row can leave it
  // out.
  function moreMenu(items, title) {
    const shown = items.filter(Boolean);
    if (!shown.length) return null;
    let menu = null, closed = null;
    const btn = iconButton("overflow-horizontal", title || "More", (e) => { e.stopPropagation(); if (menu) close(); else open(); });
    btn.setAttribute("aria-haspopup", "menu");
    btn.setAttribute("aria-expanded", "false");
    function close() {
      if (!menu) return;
      menu.remove();
      menu = null;
      closed();
      btn.setAttribute("aria-expanded", "false");
      document.removeEventListener("pointerdown", outside, true);
      document.removeEventListener("keydown", onKey, true);
      window.removeEventListener("resize", close);
      window.removeEventListener("scroll", onScroll, true);
    }
    function outside(e) { if (!menu.contains(e.target) && !btn.contains(e.target)) close(); }
    function onScroll(e) { if (menu && !menu.contains(e.target)) close(); }
    function onKey(e) {
      const items = [...menu.querySelectorAll("li")];
      const at = items.indexOf(document.activeElement);
      if (e.key === "Escape") { e.preventDefault(); close(); btn.focus(); }
      else if (e.key === "ArrowDown") { e.preventDefault(); items[(at + 1) % items.length].focus(); }
      else if (e.key === "ArrowUp") { e.preventDefault(); items[(at - 1 + items.length) % items.length].focus(); }
      else if (e.key === "Tab") close();
    }
    function pick(it) {
      close();
      btn.focus();
      if (it.confirm && typeof it.confirm === "object") confirmDialog(it.confirm).then((yes) => { if (yes) it.run(btn); });
      else if (it.confirm) withConfirm(it.confirm, it.run)({ currentTarget: btn });
      else it.run(btn);
    }
    function open() {
      menu = el("ul", { class: "dropdown-menu more-menu", role: "menu" }, shown.map((it) => el("li", {
        role: "menuitem", tabindex: "-1", class: it.danger ? "danger" : null,
        onclick: () => pick(it), onkeydown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); pick(it); } },
      }, [el("span", { class: "text", text: it.label })])));
      document.body.appendChild(menu);
      closed = popupOpened(close);
      const r = btn.getBoundingClientRect();
      const width = Math.min(260, window.innerWidth - 16);
      menu.style.width = width + "px";
      menu.style.left = Math.max(8, Math.min(r.right - width, window.innerWidth - width - 8)) + "px";
      const below = window.innerHeight - r.bottom - 8;
      if (below >= Math.min(menu.scrollHeight, 200) || below >= r.top) {
        menu.style.top = (r.bottom + 4) + "px";
        menu.style.maxHeight = below + "px";
      } else {
        menu.style.bottom = (window.innerHeight - r.top + 4) + "px";
        menu.style.maxHeight = (r.top - 8) + "px";
      }
      btn.setAttribute("aria-expanded", "true");
      document.addEventListener("pointerdown", outside, true);
      document.addEventListener("keydown", onKey, true);
      window.addEventListener("resize", close);
      window.addEventListener("scroll", onScroll, true);
      menu.querySelector("li").focus();
    }
    return btn;
  }

  // Says in a dialog what an action will do, before it is done: for those
  // that can't simply be taken back. c: { title, text, points (a list of
  // what happens), button, danger }. Resolves to whether to go ahead.
  function confirmDialog(c) {
    return new Promise((resolve) => {
      let yes = false;
      const body = modalBody(c.title);
      if (c.text) body.appendChild(el("div", { class: "sub", text: c.text }));
      if (c.points && c.points.length) body.appendChild(el("ul", { class: "confirm-points" }, c.points.map((p) => el("li", { text: p }))));
      const go = (c.danger ? dangerButton : primaryButton)(c.button || "Continue", () => { yes = true; closeModal(); });
      body.appendChild(modalActions([plainButton("Cancel", closeModal), go]));
      openModal(body, () => resolve(yes));
    });
  }

  // Shown while something is waited on elsewhere, such as a sign-in to be
  // approved on another page. o: { title, text, again (opens that page once
  // more), onstop (the user gave up) }. check() throws once they have, an
  // error with .cancelled; close() is for when the wait is over.
  function waitingDialog(o) {
    let over = false, stopped = false;
    const body = modalBody(o.title);
    body.appendChild(el("div", { class: "sub", role: "status", text: o.text }));
    body.appendChild(modalActions([o.again ? plainButton("Open Page Again", o.again) : null, plainButton("Cancel", closeModal)].filter(Boolean)));
    // Another dialog taking its place isn't the user giving up.
    openModal(body, (replaced) => {
      if (over || replaced) return;
      stopped = true;
      if (o.onstop) o.onstop();
    }, true);
    return {
      check() {
        if (!stopped) return;
        const e = new Error("Sign-in cancelled.");
        e.cancelled = true;
        throw e;
      },
      close() {
        over = true;
        if (body.isConnected) closeModal();
      },
    };
  }

  // Asks for one value in a dialog: resolves to what check(text) makes of
  // it, or null if cancelled. check returns an error message as { error }.
  function askValue(title, label, note, input, check) {
    return new Promise((resolve) => {
      let value = null;
      const body = modalBody(title);
      const error = errorBox();
      function submit() {
        const got = check(input.value.trim());
        if (got && got.error) { error.show(got.error); return; }
        value = got;
        closeModal();
      }
      input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); submit(); } });
      if (note) body.appendChild(el("div", { class: "sub", text: note }));
      body.appendChild(field(label, input));
      body.appendChild(error);
      body.appendChild(modalActions([plainButton("Cancel", closeModal), primaryButton("OK", submit)]));
      openModal(body, () => resolve(value));
      input.focus();
    });
  }
  function askNumber(title, label, note) {
    return askValue(title, label, note, el("input", { type: "number", min: "1", step: "1" }), (text) => {
      const n = parseInt(text, 10);
      return n > 0 ? n : { error: "Enter a number above 0." };
    });
  }
  function askText(title, label, note) {
    return askValue(title, label, note, el("input", { type: "text" }), (text) => text || { error: "Enter something." });
  }

  // Asks inline before running run(btn): the widget's frame is sandboxed, so
  // the browser's own confirm() does nothing there.
  function withConfirm(message, run) {
    return (e) => {
      const btn = e.currentTarget;
      if (btn.dataset.confirmPending === "1") return;
      btn.dataset.confirmPending = "1";
      btn.disabled = true;
      const yes = small(dangerButton("Yes", () => {
        row.remove();
        Promise.resolve(run(btn)).finally(() => { delete btn.dataset.confirmPending; });
      }));
      const row = el("div", { class: "confirm-row" }, [
        el("span", { class: "muted", text: message }),
        small(plainButton("Cancel", () => {
          row.remove();
          btn.disabled = false;
          delete btn.dataset.confirmPending;
        })),
        yes,
      ]);
      (btn.closest(".list-item") || btn.closest(".row, .profile-top") || btn).insertAdjacentElement("afterend", row);
      yes.focus();
    };
  }

  // -- switches, checkboxes, fields --------------------------------------------

  let controlIds = 0;
  function controlRow(cls, label, help, on, disabled, onchange) {
    const id = "control-" + (++controlIds);
    const input = el("input", { type: "checkbox", id: id, checked: on ? "checked" : null, disabled: disabled ? "disabled" : null });
    if (cls === "switch") input.setAttribute("role", "switch");
    const ui = el("span", { class: "ui" }, cls === "check" ? [icon("check").firstChild] : []);
    if (onchange) input.addEventListener("change", () => onchange(input.checked, input));
    const row = el("div", { class: "control-row" }, [
      el("span", { class: cls }, [input, ui]),
      label ? el("div", { class: "grow" }, [
        el("label", { for: id, text: label }),
        help ? el("div", { class: "help", text: help }) : null,
      ]) : null,
    ]);
    row.input = input;
    return row;
  }
  // onchange(checked, input). Returns the row, whose .input is the checkbox.
  function toggleRow(label, help, on, onchange, disabled) { return controlRow("switch", label, help, on, disabled, onchange); }
  function checkRow(label, on, onchange, disabled) { return controlRow("check", label, "", on, disabled, onchange); }
  // The room's new name, avatar and banner reach the bridge's profile a
  // moment after sync is turned on: look again a few times, and redraw
  // (redraw(s)) when key(s) changes. alive() says whether it is still shown.
  function watchProfile(load, key, shown, redraw, alive) {
    let last = key(shown);
    [2, 5, 10, 20, 40].forEach((seconds) => setTimeout(() => {
      if (!alive()) return;
      load().then((s) => {
        if (!s || !alive() || key(s) === last) return;
        last = key(s);
        redraw(s);
      }).catch(() => {});
    }, seconds * 1000));
  }
  // The Profile page's profile sync switch for a Profile Room: its name,
  // avatar and banner follow the owner's Matrix profile.
  // onSynced() runs once it was turned on.
  function profileSyncRow(api, roomId, on, onSynced) {
    return toggleRow("Sync name, avatar and banner", "Keep this profile in step with your Matrix profile.", on, (checked, input) => {
      input.disabled = true;
      api("/widget/api/profile_sync", { method: "POST", body: { room_id: roomId, on: checked } })
        .then((r) => {
          if (r && r.ok === false) throw new Error(r.message || "Couldn't change profile sync.");
          toast((r && r.message) || "Done.", !(r && r.needs_power));
          if (checked && onSynced) onSynced();
        })
        .catch((e) => { toast(e.message, false); input.checked = !checked; })
        .finally(() => { input.disabled = false; });
    });
  }

  // An input with its label on the border, as in Element's dialogs.
  function field(label, input) {
    if (!input.id) input.id = "control-" + (++controlIds);
    if (!input.placeholder) input.placeholder = " ";
    return el("div", { class: "field" }, [input, el("label", { for: input.id, text: label })]);
  }
  function searchField(placeholder, onsubmit) {
    const input = el("input", { type: "text", placeholder: placeholder, "aria-label": placeholder });
    if (onsubmit) input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); onsubmit(); } });
    const node = el("div", { class: "search-field" }, [input, iconButton("search", "Search", () => { if (onsubmit) onsubmit(); else input.focus(); })]);
    node.input = input;
    return node;
  }
  function errorBox() {
    const node = el("div", { class: "form-error hidden", role: "alert" });
    node.show = (message) => { node.textContent = message; node.classList.remove("hidden"); };
    node.hide = () => node.classList.add("hidden");
    return node;
  }

  // -- dropdown -------------------------------------------------------------------

  // Element's dropdown. options: [{value, label, note, separated, heading,
  // avatar: {url, name} (a picture before the label)}]
  // (a heading is a title shown above that option). The node
  // it returns has .value, .disabled, setOptions() and fires "change", and
  // "close" when its menu closes. With an option's action, picking it calls
  // that and leaves the value alone. An option may also have a checkbox
  // (checked, and oncheck(on), called with it) and a delete button
  // (ondelete(close), where close() closes the menu), neither of which picks it.
  function dropdown(options, value, onchange, label) {
    const node = el("div", { class: "dropdown" });
    const text = el("span", { class: "text" });
    const btn = el("button", { class: "dropdown-btn", type: "button", "aria-haspopup": "listbox", "aria-expanded": "false", "aria-label": label }, [text, icon("chevron-down")]);
    node.appendChild(btn);
    let opts = [], current, menu = null, highlighted = 0;

    let closed = null;
    function show() {
      const found = opts.find((o) => o.value === current);
      text.textContent = found ? found.label : (current || "");
      btn.title = text.textContent;
      const pic = btn.querySelector(".dropdown-avatar");
      if (pic) pic.remove();
      if (found && found.avatar) btn.insertBefore(avatarEl(found.avatar.url, found.avatar.name || found.label, "dropdown-avatar"), text);
    }
    function close(refocus) {
      if (!menu) return;
      menu.remove();
      menu = null;
      closed();
      btn.setAttribute("aria-expanded", "false");
      document.removeEventListener("pointerdown", outside, true);
      window.removeEventListener("resize", closeNow);
      window.removeEventListener("scroll", onScroll, true);
      if (refocus) btn.focus();
      node.dispatchEvent(new Event("close"));
    }
    function closeNow() { close(false); }
    function onScroll(e) { if (menu && !menu.contains(e.target)) close(false); }
    function outside(e) { if (!node.contains(e.target) && !menu.contains(e.target)) close(false); }
    function highlight(i) {
      if (!opts.length) return;
      highlighted = (i + opts.length) % opts.length;
      const items = [...menu.querySelectorAll("[role=option]")];
      items.forEach((li, n) => li.classList.toggle("current", n === highlighted));
      items[highlighted].scrollIntoView({ block: "nearest" });
    }
    function pick(o) {
      close(true);
      if (o.action) { o.action(); return; }
      if (o.value === current) return;
      current = o.value;
      show();
      node.dispatchEvent(new Event("change"));
      if (onchange) onchange(current, node);
    }
    function toggle(o) {
      o.checked = !o.checked;
      o.oncheck(o.checked);
      if (menu) fill();
      btn.focus();
    }
    function checkbox(o) {
      const row = checkRow("", o.checked, () => toggle(o));
      row.input.tabIndex = -1;
      row.input.setAttribute("aria-label", "Use " + o.label);
      const box = row.firstChild;
      box.addEventListener("click", (e) => e.stopPropagation());
      return box;
    }
    function deleteButton(o) {
      const b = iconButton("delete", "Delete " + o.label, (e) => { e.stopPropagation(); btn.focus(); o.ondelete(closeNow); }, "dropdown-delete");
      b.tabIndex = -1;
      return b;
    }
    function fill() {
      const top = menu.scrollTop;
      menu.textContent = "";
      opts.forEach((o, i) => {
        if (o.heading) menu.appendChild(el("li", { class: "heading", role: "presentation", text: o.heading }));
        menu.appendChild(el("li", {
          role: "option", "aria-selected": o.value === current ? "true" : "false", class: (o.separated ? "separated" : "") + (o.checked === false ? " off" : ""),
          onclick: () => pick(o), onmouseenter: () => highlight(i),
        }, [
          o.oncheck ? checkbox(o) : null,
          o.avatar ? avatarEl(o.avatar.url, o.avatar.name || o.label, "dropdown-avatar") : null,
          el("span", { class: "text", text: o.label }),
          o.note ? el("span", { class: "note", text: o.note }) : null,
          o.value === current ? icon("check", "push") : null,
          o.ondelete ? deleteButton(o) : null,
        ]));
      });
      menu.scrollTop = top;
      highlight(Math.min(highlighted, opts.length - 1));
    }
    function open() {
      if (menu || btn.disabled) return;
      menu = el("ul", { class: "dropdown-menu", role: "listbox" });
      fill();
      document.body.appendChild(menu);
      closed = popupOpened(close);
      const r = btn.getBoundingClientRect();
      const below = window.innerHeight - r.bottom - 12, above = r.top - 12;
      const up = below < Math.min(menu.scrollHeight, 200) && above > below;
      menu.style.maxHeight = Math.min(up ? above : below, 360) + "px";
      menu.style.minWidth = r.width + "px";
      menu.style.maxWidth = "calc(100vw - 16px)";
      menu.style.left = Math.max(8, Math.min(r.left, window.innerWidth - Math.max(menu.offsetWidth, r.width) - 8)) + "px";
      if (up) menu.style.bottom = (window.innerHeight - r.top + 2) + "px";
      else menu.style.top = (r.bottom + 2) + "px";
      btn.setAttribute("aria-expanded", "true");
      highlight(Math.max(0, opts.findIndex((o) => o.value === current)));
      document.addEventListener("pointerdown", outside, true);
      window.addEventListener("resize", closeNow);
      window.addEventListener("scroll", onScroll, true);
    }
    btn.addEventListener("click", () => { if (menu) close(true); else open(); });
    btn.addEventListener("keydown", (e) => {
      if (!menu) {
        if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); open(); }
        return;
      }
      if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(true); }
      else if (e.key === "Tab") close(false);
      else if (e.key === "ArrowDown") { e.preventDefault(); highlight(highlighted + 1); }
      else if (e.key === "ArrowUp") { e.preventDefault(); highlight(highlighted - 1); }
      else if (e.key === "Home") { e.preventDefault(); highlight(0); }
      else if (e.key === "End") { e.preventDefault(); highlight(opts.length - 1); }
      else if (e.key === " " && opts[highlighted] && opts[highlighted].oncheck) { e.preventDefault(); toggle(opts[highlighted]); }
      else if (e.key === "Delete" && opts[highlighted] && opts[highlighted].ondelete) { e.preventDefault(); opts[highlighted].ondelete(closeNow); }
      else if (e.key === "Enter" || e.key === " ") { e.preventDefault(); if (opts[highlighted]) pick(opts[highlighted]); }
      else if (e.key.length === 1) {
        const found = opts.findIndex((o, i) => i > highlighted && o.label.toLowerCase().startsWith(e.key.toLowerCase()));
        const first = opts.findIndex((o) => o.label.toLowerCase().startsWith(e.key.toLowerCase()));
        if (found !== -1 || first !== -1) highlight(found !== -1 ? found : first);
      }
    });
    Object.defineProperty(node, "value", { get: () => current, set: (v) => { current = v; show(); } });
    Object.defineProperty(node, "disabled", { get: () => btn.disabled, set: (v) => { btn.disabled = v; } });
    node.setOptions = (list) => {
      opts = list.map((o) => (typeof o === "string" ? { value: o, label: o } : o));
      if (!opts.some((o) => o.value === current) && opts.length) current = opts[0].value;
      show();
      if (menu) fill();
    };
    current = value;
    node.setOptions(options);
    return node;
  }

  // An app that keeps the page's storage for it couldn't (page/loader.js).
  window.addEventListener("widget-forgets", () => {
    toast("The app couldn't save this. Your settings and sign-ins here may be gone once it's closed.", false);
  }, { once: true });

  // -- tabs ---------------------------------------------------------------------------

  // items: [{label, icon, active, onclick}]
  function pillTabs(items) {
    return el("div", { class: "pill-tabs", role: "tablist" }, items.map((t) => el("button", {
      class: "pill-tab" + (t.active ? " active" : ""), type: "button", role: "tab", "aria-selected": t.active ? "true" : "false", onclick: t.onclick,
    }, [t.icon ? icon(t.icon) : null, el("span", { text: t.label })])));
  }
  function lineTabs(items) {
    return el("div", { class: "line-tabs", role: "tablist" }, items.map((t) => el("button", {
      class: "line-tab" + (t.active ? " active" : ""), type: "button", role: "tab", "aria-selected": t.active ? "true" : "false", text: t.label, onclick: t.onclick,
    })));
  }

  // -- sections, rows, tiles ---------------------------------------------------------------

  function section(title, children) {
    return el("div", { class: "section" }, [title ? el("h2", { text: title }) : null].concat(children || []));
  }
  function sectionHead(title, actions) {
    return el("div", { class: "section-head" }, [el("h2", { text: title }), el("div", { class: "row nowrap" }, actions)]);
  }
  function badge(text, accent) { return el("span", { class: "badge" + (accent ? " accent" : ""), text: text }); }
  // Haven's group tile: banner, overlapping avatar, name, handle, a footer.
  function tile(e, onclick) {
    const node = el("div", { class: "tile" + (onclick ? "" : " static"), onclick: onclick ? (ev) => { if (!ev.target.closest("a, button")) onclick(ev); } : null }, [
      el("div", { class: "tile-banner" }),
      avatarEl(e.avatar, e.name),
      el("div", { class: "tile-info" }, [
        el("div", { class: "name", text: e.name, title: e.name }),
        e.handle ? el("div", { class: "handle", text: e.handle, title: e.handle }) : null,
        el("div", { class: "foot" }, [el("span", { text: e.foot || "" }), e.action || null]),
      ]),
    ]);
    if (e.banner) node.firstChild.style.backgroundImage = 'url("' + encodeURI(e.banner) + '")';
    return node;
  }

  // -- toast ------------------------------------------------------------------------------------

  function toast(message, ok) {
    const node = document.getElementById("toast");
    node.textContent = "";
    node.appendChild(icon(ok ? "check-circle-solid" : "error-solid"));
    node.appendChild(el("span", { text: message }));
    node.className = "toast " + (ok ? "ok" : "err");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => { node.className = "toast"; }, 4000);
  }

  // -- dialogs --------------------------------------------------------------------------------------

  let modalGone = null; // see popupOpened
  let modalReturnFocus = null, modalKeys = null, modalClosed = null;

  // A dialog's body: title, close button, and what's appended after.
  function modalBody(title, wide) {
    return el("div", { class: "modal" + (wide ? " wide" : ""), role: "dialog", "aria-modal": "true", "aria-label": title }, [
      el("div", { class: "modal-head" }, [el("h2", { text: title })]),
      iconButton("close", "Close", closeModal, "modal-close"),
    ]);
  }
  function modalActions(buttons) { return el("div", { class: "row modal-actions" }, buttons); }
  // onclose: called however the dialog is closed, with true when another one
  // took its place. held: a click beside it doesn't close it.
  function openModal(body, onclose, held) {
    const returnTo = modalReturnFocus || document.activeElement;
    closeModal(true);
    modalReturnFocus = returnTo;
    modalClosed = onclose || null;
    // Labels on the fields' borders, from their placeholders.
    body.querySelectorAll("input[type=text], input[type=password], input[type=number], textarea").forEach((input) => {
      if (!input.placeholder.trim() || input.closest(".field, .search-field")) return;
      const slot = document.createComment("");
      input.replaceWith(slot);
      const label = input.placeholder;
      input.placeholder = " ";
      slot.replaceWith(field(label, input));
    });
    const backdrop = el("div", { id: "modal-backdrop", class: "modal-backdrop" }, [el("div", { class: "modal-glass" }, [body])]);
    backdrop.addEventListener("pointerdown", (e) => { if (!held && (e.target === backdrop || e.target === backdrop.firstChild)) closeModal(); });
    // On the document: a button that disables itself loses the focus.
    modalKeys = (e) => {
      if (e.key === "Escape" && !document.querySelector(".dropdown-menu")) { e.preventDefault(); closeModal(); return; }
      if (e.key !== "Tab") return;
      const all = [...backdrop.querySelectorAll("a[href], button, input, select, textarea, [tabindex='0']")].filter((n) => !n.disabled && n.offsetParent !== null);
      if (!all.length) return;
      const first = all[0], last = all[all.length - 1];
      const outside = !backdrop.contains(document.activeElement);
      if (e.shiftKey && (document.activeElement === first || document.activeElement === body || outside)) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && (document.activeElement === last || outside)) { e.preventDefault(); first.focus(); }
    };
    document.addEventListener("keydown", modalKeys);
    body.setAttribute("tabindex", "-1");
    document.body.appendChild(backdrop);
    modalGone = popupOpened(() => closeModal());
    document.body.style.overflow = "hidden";
    body.focus();
  }
  // Called by buttons too, with their event: only true counts. It gives the
  // focus back, so a key that closes a dialog has to preventDefault(), or
  // Enter goes on to press the button the dialog was opened with.
  function closeModal(replaced) {
    const existing = document.getElementById("modal-backdrop");
    if (!existing) return;
    existing.remove();
    modalGone();
    document.removeEventListener("keydown", modalKeys);
    document.body.style.overflow = "";
    const returnTo = modalReturnFocus;
    modalReturnFocus = null;
    if (returnTo && returnTo.isConnected && returnTo !== document.body) returnTo.focus();
    const closed = modalClosed;
    modalClosed = null;
    if (closed) closed(replaced === true);
  }

  // -- rooms ------------------------------------------------------------------------------------------

  // For what is about a room: the user chooses it, from the rooms the bridge
  // knows them to be in or by its ID, address or link. p: {api}. pick() asks
  // for one: a promise of it, or null.
  function roomChooser(p) {
    const load = (ref) => p.api("/widget/api/room?room=" + encodeURIComponent(ref));

    function pick(title, note) {
      return new Promise((resolve) => {
        let picked = null, all = null;
        const body = modalBody(title);
        const input = el("input", { type: "text" });
        const list = el("div", { class: "list room-list" }, [el("div", { class: "muted", text: "Loading…" })]);
        const error = errorBox();
        const choose = primaryButton("Choose", () => use(input.value.trim()));
        function use(ref) {
          if (!ref) { error.show("Pick a room, or enter its ID, address or link."); return; }
          error.hide();
          body.querySelectorAll("button").forEach((b) => { b.disabled = true; });
          load(ref).then((room) => { picked = room; closeModal(); }).catch((e) => {
            error.show(e.message);
            body.querySelectorAll("button").forEach((b) => { b.disabled = false; });
          });
        }
        function fill() {
          if (!all) return;
          const q = input.value.trim().toLowerCase();
          const found = all.filter((r) => (r.name + " " + r.kind + " " + r.room_id).toLowerCase().includes(q));
          list.textContent = "";
          found.slice(0, 50).forEach((r) => list.appendChild(el("div", { class: "list-item" }, [
            el("div", { class: "meta" }, [el("div", { class: "name", text: r.name }), el("div", { class: "note", text: r.kind })]),
            small(plainButton("Choose", () => use(r.room_id))),
          ])));
          if (found.length > 50) list.appendChild(el("div", { class: "muted", text: "And " + (found.length - 50) + " more: type to narrow it down." }));
          if (!found.length) list.appendChild(el("div", { class: "muted", text: all.length ? "None of your bridged rooms." : "You have no bridged rooms." }));
        }
        input.addEventListener("input", fill);
        input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); use(input.value.trim()); } });
        if (note) body.appendChild(el("div", { class: "sub", text: note }));
        body.appendChild(field("Filter, or a room's ID, address or link", input));
        body.appendChild(list);
        body.appendChild(error);
        body.appendChild(modalActions([plainButton("Cancel", closeModal), choose]));
        openModal(body, () => resolve(picked));
        p.api("/widget/api/rooms").then((data) => { all = data.rooms; fill(); }).catch((e) => {
          list.textContent = "";
          list.appendChild(el("div", { class: "muted", text: e.message || "Couldn't load your rooms." }));
        });
      });
    }

    return { pick: pick };
  }

  // -- loading from elsewhere -----------------------------------------------------------------------

  // Each sourcePermission's answers by its storage key, and those the
  // client gave back (steps.takeAnswers).
  const askedSources = {}, keptAnswers = {};

  // Asks before the page loads posts straight from sources (host names).
  // The answer is kept in this browser with "Don't ask again", otherwise
  // while the widget stays open. The object this returns has ask(sources)
  // (a promise of true or false; closing the dialog without answering fails
  // it, as does asking again, unless that is ask(sources, true), from a
  // button: see loadFailed), choice(sources) (true, false or null),
  // choose(sources, allowed) for a setting, and answered() (what was said
  // of each so far).
  // Where several are asked about, each can be unticked, and onskip(sources)
  // is told of those: they aren't to be used at all. none: {title, text} for
  // when every one is.
  //
  // Answers given without "Don't ask again" last until the widget closes,
  // or, with a client that keeps its steps (steps.saved), until the user
  // leaves it there.
  function sourcePermission(storageKey, title, explanation, declineLabel, onskip, none) {
    const session = {}, given = {}, closed = new Set(); // closed: the dialog was, without an answer
    let asking = Promise.resolve();
    // Answers from before the client reopened the page; any given since win.
    function take(kept) { Object.keys(kept).forEach((s) => { if (!(s in session)) session[s] = kept[s]; given[s] = session[s]; }); }
    askedSources[storageKey] = { given: () => Object.assign({}, given), take: take };
    if (keptAnswers[storageKey]) take(keptAnswers[storageKey]);
    function saved() { const all = recall(storageKey); return all && typeof all === "object" ? all : {}; }
    function choice(sources) {
      const all = saved();
      const answers = sources.map((s) => s in session ? session[s] : s in all ? all[s] : null);
      return answers.includes(false) ? false : answers.includes(null) ? null : true;
    }
    function choose(sources, allowed) {
      const all = saved();
      sources.forEach((s) => { all[s] = allowed; session[s] = allowed; delete given[s]; });
      remember(storageKey, all);
      steps.changed();
    }
    function prompt(sources) {
      const wanted = sources.filter((s) => choice([s]) === null);
      const choosable = !!onskip && wanted.length > 1;
      return new Promise((resolve) => {
        let allowed = false, answered = false, skipped = [];
        const body = modalBody(title);
        const heading = body.querySelector("h2");
        const said = typeof explanation === "function" ? explanation() : explanation;
        const text = el("div", { class: "sub", text: said });
        const rows = wanted.map((s) => choosable ? checkRow(s, true, update) : el("div", { class: "list-item" }, [el("span", { class: "name", text: s })]));
        const again = checkRow("Don't ask again", false);
        const actions = modalActions([]);
        body.append(text, el("div", { class: choosable ? "check-list" : "list" }, rows), again, actions);
        function unticked() { return choosable ? wanted.filter((s, i) => !rows[i].input.checked) : []; }
        function update() {
          const nothing = choosable && unticked().length === wanted.length;
          heading.textContent = nothing ? none.title : title;
          text.textContent = nothing ? none.text : said + (choosable ? " Untick any you don't want to use." : "");
          again.classList.toggle("hidden", nothing);
          actions.replaceChildren(...(nothing ? [primaryButton("Continue", () => answer(false))] : [
            plainButton(typeof declineLabel === "function" ? declineLabel() : declineLabel, () => answer(false)), primaryButton("Load directly", () => answer(true)),
          ]));
        }
        function answer(yes) {
          allowed = yes;
          answered = true;
          skipped = unticked();
          if (again.input.checked) choose(wanted.filter((s) => !skipped.includes(s)), yes);
          closeModal();
        }
        update();
        openModal(body, () => {
          if (!answered) { wanted.forEach((s) => closed.add(s)); resolve(false); return; }
          wanted.forEach((s) => { if (!skipped.includes(s)) session[s] = given[s] = allowed; });
          steps.changed();
          if (skipped.length) onskip(skipped);
          resolve(true);
        });
      });
    }
    function undecided(sources) {
      const e = new Error("Choose where to load posts from.");
      e.undecided = true;
      e.answered = () => !sources.some((s) => choice([s]) === null);
      e.reopen = () => sources.forEach((s) => closed.delete(s));
      return e;
    }
    // One question at a time; whoever asks meanwhile gets its answer.
    function ask(sources, again) {
      const result = asking.then(async () => {
        const known = choice(sources);
        if (known !== null) return known;
        if (again) sources.forEach((s) => closed.delete(s));
        // The client may still give back an answer from before it reopened the page.
        await Promise.race([stepsAnswered, new Promise((resolve) => setTimeout(resolve, 2500))]);
        if (choice(sources) !== null) return choice(sources) === true;
        if (sources.some((s) => choice([s]) === null && closed.has(s)) || !(await prompt(sources))) throw undecided(sources);
        return choice(sources) === true;
      });
      asking = result.catch(() => {});
      return result;
    }
    return { ask: ask, choice: choice, choose: choose, answered: () => Object.assign({}, saved(), session) };
  }

  // A list of places to load from: the bridge's own (defaults(), read each
  // time), less those the user deleted, and the user's. Each can be off.
  // addedKey keeps the user's as an array, stateKey the rest. With a
  // syncName, the bridge keeps them for the user too (syncedPref).
  function sourceList(addedKey, stateKey, defaults, syncName) {
    function strings(v) { return Array.isArray(v) ? v.filter((s) => typeof s === "string" && s) : []; }
    function added() { return strings(recall(addedKey)); }
    function state() { const s = recall(stateKey); return { removed: strings(s.removed), off: strings(s.off) }; }
    function without(all, one) { return all.filter((s) => s !== one); }
    function keep(key, value) {
      remember(key, value);
      if (syncName) prefChanged(syncName);
    }
    if (syncName) {
      syncedPref(syncName, () => ({ added: added(), removed: state().removed, off: state().off }), (v) => {
        const kept = v && typeof v === "object" ? v : {};
        remember(addedKey, strings(kept.added));
        remember(stateKey, { removed: strings(kept.removed), off: strings(kept.off) });
      }, (v) => !v.added.length && !v.removed.length && !v.off.length);
    }
    function own() { const mine = defaults(); return added().filter((s) => !mine.includes(s)); }
    function all() {
      const gone = state().removed;
      return [...new Set(defaults().filter((s) => !gone.includes(s)).concat(added()))];
    }
    return {
      all: all,
      own: own,
      isOn: (one) => !state().off.includes(one),
      enabled: () => { const off = state().off; return all().filter((s) => !off.includes(s)); },
      set(one, on) {
        const s = state();
        keep(stateKey, { removed: s.removed, off: on ? without(s.off, one) : without(s.off, one).concat([one]) });
      },
      add(one) {
        const s = state();
        if (!defaults().includes(one) && !added().includes(one)) keep(addedKey, added().concat([one]));
        keep(stateKey, { removed: without(s.removed, one), off: without(s.off, one) });
      },
      remove(one) {
        const s = state();
        keep(addedKey, without(added(), one));
        keep(stateKey, { removed: defaults().includes(one) ? without(s.removed, one).concat([one]) : s.removed, off: without(s.off, one) });
      },
      reset() { keep(addedKey, []); keep(stateKey, {}); },
    };
  }

  // -- kept on the bridge ---------------------------------------------------

  // What the user would want wherever they open the page (the list of what
  // they browse) is kept in this browser and, for them, on the bridge
  // (/widget/api/prefs): another app or device opening the page has it too.
  // Without a bridge, or before it has answered, this browser only.
  const synced = { prefs: {}, api: null, turn: 0, changed: new Set(), timer: null };
  // name: what the bridge keeps it as. read() is its value here, write(v)
  // keeps the bridge's here, empty(v) is true of one not worth sending.
  function syncedPref(name, read, write, empty) {
    synced.prefs[name] = { read: read, write: write, empty: empty };
  }
  // Changed here: sent to the bridge in a moment, or once it has answered.
  function prefChanged(name) {
    synced.changed.add(name);
    if (!synced.api) return;
    clearTimeout(synced.timer);
    synced.timer = setTimeout(sendPrefs, 400);
  }
  function sendPrefs() {
    const call = synced.api;
    if (!call) return;
    const names = Array.from(synced.changed);
    synced.changed.clear();
    names.forEach((name) => {
      call("/widget/api/prefs", { method: "PUT", body: { name: name, value: synced.prefs[name].read() } })
        .catch((e) => console.warn("The bridge didn't keep " + name + ": " + e.message));
    });
  }
  // Called by the page's start() once it knows whether there's a bridge:
  // call is its api() then, else null. What the bridge has replaces what's
  // here, and onchange(names) draws it; what only this browser has (a list
  // from before) goes to the bridge. Anything changed while asking goes too.
  async function syncPrefs(call, onchange) {
    const turn = ++synced.turn;
    synced.api = null;
    synced.changed.clear();
    clearTimeout(synced.timer);
    if (!call) return;
    let kept;
    try {
      kept = (await call("/widget/api/prefs")).prefs;
    } catch (e) {
      console.warn("Couldn't get what the bridge keeps: " + e.message);
      return;
    }
    if (turn !== synced.turn || !kept || typeof kept !== "object") return;
    const changed = [];
    Object.keys(synced.prefs).forEach((name) => {
      const p = synced.prefs[name];
      if (synced.changed.has(name)) return;
      if (kept[name] === undefined || kept[name] === null) {
        if (!p.empty(p.read())) synced.changed.add(name);
        return;
      }
      const before = JSON.stringify(p.read());
      p.write(kept[name]);
      if (JSON.stringify(p.read()) !== before) changed.push(name);
    });
    synced.api = call;
    sendPrefs();
    if (changed.length && onchange) onchange(changed);
  }

  // -- without a profile ----------------------------------------------------------------------------

  // What a section is for, for someone who can't use it yet. p: {icon,
  // title, text, points: [], action: node}.
  function sectionAd(p) {
    return el("div", { class: "section-ad" }, [
      icon(p.icon),
      el("h2", { text: p.title }),
      el("div", { class: "sub", text: p.text }),
      el("ul", {}, p.points.map((point) => el("li", {}, [icon("check"), el("span", { text: point })]))),
      p.action,
    ]);
  }

  // What the user's profile would look like. p: {network, place, name, handle,
  // avatar (a promise of a URL or ""), access, problem, custom, domain,
  // server, pitch (a sentence on what the bridge is for), repository, onDefault(click event), onCustom,
  // onCreate (a bridge with createProfileModal: its one button opens that instead), extra: [nodes]}.
  function profileAd(p) {
    const own = p.access === "eligible" && !p.problem;
    const avatar = el("div", { class: "profile-avatar-wrap" }, [avatarEl("", p.name, "profile-avatar")]);
    Promise.resolve(p.avatar).then((url) => { if (url) avatar.replaceChildren(avatarEl(url, p.name, "profile-avatar")); }, () => {});
    let what;
    if (own) {
      what = [
        el("h2", { text: "Your " + p.network + " profile could look like this" }),
        el("div", { class: "sub", text: "It starts with your Matrix name and picture. You get a room of your own: what you post there is published on " + (p.place || p.network) + ", and you can follow, reply and react." }),
        el("div", { class: "row" }, p.onCreate ? [primaryButton("Create Profile", p.onCreate)] : [
          primaryButton("Create Profile", p.onDefault),
          p.custom ? plainButton("Choose another name", p.onCustom) : null,
        ]),
      ];
    } else if (p.problem || p.access === "not_enabled") {
      what = [el("h2", { text: "You can't have a profile here yet" }), el("div", { class: "sub", text: p.problem || "This server hasn't enabled them for your account. Its admin can." })];
    } else if (p.access === "shadow") {
      what = [
        el("h2", { text: "Your access doesn't include a profile" }),
        el("div", { class: "sub", text: "The admin of " + p.domain + " has let you take part without one. Ask them for full access to have a profile like this." }),
      ];
    } else {
      what = [
        el("h2", { text: "Have a " + p.network + " profile on " + p.server }),
        el("div", { class: "sub", text: p.pitch + " Ask the admin of your homeserver, " + p.server + ", to set one up, and you could have a profile like this." }),
        el("div", { class: "row" }, [linkButton("See it on GitHub", p.repository)]),
      ];
      if (bridge.why === "paused") {
        what = [
          el("h2", { text: "Browsing without the bridge" }),
          el("div", { class: "sub", text: "The bridge couldn't be reached, so you chose to go on without it. Try it again to use your profile." }),
          el("div", { class: "row" }, [primaryButton("Use the bridge", () => setWithoutBridge(false))]),
        ];
      } else if (bridge.offer) {
        // A bundled copy: the user may have access to a bridge elsewhere.
        what.push(bridge.why === "no_access"
          ? el("div", { class: "sub", text: "You signed in to the bridge at " + bridge.failed + ", but it hasn't given your account access. Its admin can, or sign in to another." })
          : el("div", { class: "sub", text: "Have access to a " + p.network + " bridge on another server? Sign in to use it." }));
        what.push(el("div", { class: "row" }, [primaryButton("Sign In", () => signInToBridge(p.network))]));
      }
    }
    return el("div", { class: "profile-ad" }, [
      el("div", { class: "profile-sample" }, [
        el("div", { class: "profile-banner-wrap" }),
        el("div", { class: "profile-header" }, [
          avatar,
          el("div", { class: "profile-top" }, [badge(own ? "Preview" : "Example")]),
          el("div", { class: "profile-name", text: p.name }),
          el("div", { class: "profile-handle" }, [el("span", { text: p.handle })]),
          own ? el("div", { class: "profile-extra" }, [el("div", { class: "sub", text: "0 followers · 0 following · 0 posts" })]) : null,
        ]),
      ]),
      el("div", { class: "profile-ad-text" + (own ? " big" : "") }, what.filter(Boolean)),
    ].concat(p.extra || []));
  }

  // -- Back, from the client ----------------------------------------------------------------------------

  // What is open over the page, newest last: {close}. popupOpened() returns
  // what to call once it is closed, however that happened.
  const popups = [];
  function popupOpened(close) {
    const popup = { close: close };
    popups.push(popup);
    steps.changed();
    return () => {
      const at = popups.indexOf(popup);
      if (at === -1) return;
      popups.splice(at, 1);
      steps.changed();
    };
  }

  // The screens seen, so a client's own Back (Android's) can step through
  // them: it can't see them itself, and history.pushState would put them in
  // the client's history. Two actions that aren't part of the widget API:
  // we send "software.haven.back_state" when there is something to go back
  // to or no longer is, and the client sends "software.haven.back".
  // A step: {tab, sub, feed, view: {name, data} or null (the page open over
  // the tab), y (how far down), live (the feed as loaded, not saved)}.
  // The page gives begin() {now() (the step on screen), live() (its loaded
  // feed, or null), show(step)}, and calls leaving() and arrived() around
  // each drawing of the page.
  const HAVEN_BACK_STATE = "software.haven.back_state", HAVEN_BACK = "software.haven.back";
  const MAX_STEPS = 30, MAX_SAVED = 16384, SAVED_VERSION = 1;
  // Once the client has said whether it keeps the steps (or can't).
  let stepsReady = null;
  const stepsAnswered = new Promise((resolve) => { stepsReady = resolve; });
  const steps = {
    page: null,
    list: [],
    supported: null, // until the client has answered
    going: false, // a step back is being drawn
    closes: false, // the next drawing closes a page, rather than opening one
    returning: null, // {y, stop}: waiting for the page to be long enough
    kept: null, // what the client gave back, until the page is drawn
    told: "",
    timer: null,

    async begin(page) {
      this.page = page;
      window.addEventListener("scroll", () => this.scrolled());
      const answer = widgetHost.present() ? await widgetHost.send(HAVEN_BACK_STATE, { can_go_back: false, restore: true }, 2000) : null;
      this.supported = !!answer && !answer.error;
      if (this.supported && typeof answer.saved === "string") {
        this.kept = answer.saved;
        this.takeAnswers();
      }
      stepsReady();
      if (!this.supported) { this.forgetFeeds(); return; }
      this.restore();
      this.changed();
    },

    menuOpen() { return document.getElementById("shell").classList.contains("mobile-menu-open"); },
    canGoBack() { return popups.length > 0 || this.menuOpen() || this.list.length > 1; },
    last() { return this.list[this.list.length - 1]; },
    // Reactions are only there to be shown at once, and can be many.
    text(value) { return JSON.stringify(value, (key, v) => (key === "reactions" ? undefined : v)); },
    same(a, b) {
      if (a.tab !== b.tab || a.sub !== b.sub || !a.view !== !b.view) return false;
      // Home without a feed yet gets the one it opens on.
      if (a.feed && b.feed && this.text(a.feed) !== this.text(b.feed)) return false;
      return !a.view || a.view.data === b.view.data || this.text(a.view) === this.text(b.view);
    },

    leaving() {
      const at = this.last();
      // The phone menu hides the page, which then is at its top.
      if (at && !this.going && !this.returning && !this.menuOpen()) at.y = window.scrollY;
    },
    arrived() {
      if (!this.page) return;
      const now = this.page.now(), closes = this.closes;
      this.closes = false;
      let at = this.last();
      if (at && (this.going || this.same(at, now))) {
        Object.assign(at, now, { feed: now.feed || at.feed });
        // Signing in draws a page that was just restored once more.
        if (at.restored && !this.going && !this.returning && (at.view || at.tab !== "home")) this.returnTo(at.y);
      } else {
        if (this.returning) this.returning.stop();
        let before = -1;
        if (at && closes) {
          before = this.list.findLastIndex((s) => this.same(s, now));
          this.list.length = before === -1 ? this.list.length - 1 : before + 1;
        }
        if (before === -1) this.list.push(Object.assign({ y: 0 }, now));
        if (this.list.length > MAX_STEPS) this.list.shift();
        at = this.last();
      }
      at.live = this.page.live();
      this.changed();
      this.restore();
    },
    // The page on screen is about to be closed, for the one it was opened from.
    closing() { this.closes = true; },
    // Feeds loaded for whoever was signed in before: loaded again instead.
    forgetFeeds() {
      const now = this.page && this.page.live();
      this.list.forEach((s) => { if (s.live !== now) s.live = null; });
    },

    // The page's own "← Back": the screen before, where there is one.
    stepBack() {
      if (!this.page || this.list.length < 2) return false;
      this.list.pop();
      this.show(this.last());
      this.changed();
      return true;
    },
    // Undoes one step. Whether there was one.
    back() {
      const popup = popups[popups.length - 1];
      if (popup) {
        popup.close();
        // Gone without saying so: it mustn't hold every later Back.
        if (popups.includes(popup)) popups.splice(popups.indexOf(popup), 1);
        this.changed();
        return true;
      }
      if (this.menuOpen()) { document.querySelector(".menu-close").click(); return true; }
      if (this.list.length < 2) return false;
      this.list.pop();
      this.show(this.last());
      return true;
    },
    show(step) {
      if (this.returning) this.returning.stop();
      this.going = true;
      try { this.page.show(step); } finally { this.going = false; }
      // A feed goes to its own place (its page's restoreScroll).
      if (step.view || step.tab !== "home") this.returnTo(step.y || 0);
      else if (!step.live || !step.live.scrollY) window.scrollTo(0, 0);
    },
    // Down to y, once what is loading makes the page that long, unless the
    // user scrolls first.
    returnTo(y) {
      if (!y) { window.scrollTo(0, 0); return; }
      const app = document.getElementById("app");
      const attempt = () => {
        const most = document.documentElement.scrollHeight - window.innerHeight;
        window.scrollTo(0, Math.min(y, Math.max(0, most)));
        if (most >= y) stop();
      };
      const sizes = new ResizeObserver(attempt);
      const gestures = ["pointerdown", "wheel", "touchstart", "keydown"];
      // Answering a question over the page isn't scrolling it.
      const gesture = () => { if (!popups.length) stop(); };
      const stop = () => {
        sizes.disconnect();
        clearTimeout(timer);
        gestures.forEach((g) => window.removeEventListener(g, gesture, true));
        this.returning = null;
      };
      const timer = setTimeout(stop, 10000);
      gestures.forEach((g) => window.addEventListener(g, gesture, true));
      this.returning = { y: y, stop: stop };
      sizes.observe(app);
    },
    scrolled() {
      const at = this.last();
      if (!this.supported || !at || this.returning || this.menuOpen() || (at.tab === "home" && !at.view)) return;
      clearTimeout(this.scrollTimer);
      this.scrollTimer = setTimeout(() => {
        if (at !== this.last() || this.returning || this.menuOpen()) return;
        at.y = window.scrollY;
        this.changed();
      }, 400);
    },

    // The steps, for a client that closes the page and opens it again later.
    // Feeds are loaded anew then, so where one was scrolled to isn't kept.
    // So are the answers about loading from elsewhere given meanwhile.
    saved() {
      const asked = {};
      Object.keys(askedSources).forEach((key) => {
        const given = askedSources[key].given();
        if (Object.keys(given).length) asked[key] = given;
      });
      const home = this.list.length === 1 && this.list[0].tab === "home" && !this.list[0].view;
      if (home && !Object.keys(asked).length) return undefined;
      const list = this.list.map((s) => ({ tab: s.tab, sub: s.sub, feed: s.feed, view: s.view, y: Math.round(s.y || 0) }));
      for (; list.length; list.shift()) {
        const kept = { v: SAVED_VERSION, steps: list };
        if (Object.keys(asked).length) kept.asked = asked;
        const text = this.text(kept);
        if (text.length <= MAX_SAVED) return text;
      }
      return undefined;
    },
    // The answers in what the client gave back, for sourcePermission.
    takeAnswers() {
      let data = null;
      try { data = JSON.parse(this.kept); } catch (e) {}
      const asked = data && data.v === SAVED_VERSION && data.asked;
      if (!asked || typeof asked !== "object") return;
      Object.keys(asked).forEach((key) => {
        const given = asked[key];
        if (!given || typeof given !== "object") return;
        const fine = {};
        Object.keys(given).forEach((s) => { if (typeof given[s] === "boolean") fine[s] = given[s]; });
        keptAnswers[key] = fine;
        if (askedSources[key]) askedSources[key].take(fine);
      });
    },
    restore() {
      if (!this.kept || !this.list.length || this.going) return;
      const kept = this.kept;
      this.kept = null;
      if (this.list.length > 1) return; // the user was quicker
      let data = null;
      try { data = JSON.parse(kept); } catch (e) {}
      const fine = (s) => s && typeof s.tab === "string" && (!s.view || (typeof s.view.name === "string" && !!s.view.data));
      if (!data || data.v !== SAVED_VERSION || !Array.isArray(data.steps) || !data.steps.length || !data.steps.every(fine)) return;
      // Once the drawing this may be called from is done.
      setTimeout(() => {
        if (this.list.length > 1) return;
        if (data.steps.length === 1 && data.steps[0].tab === "home" && !data.steps[0].view) return;
        this.list = data.steps.map((s) => ({ tab: s.tab, sub: s.sub, feed: s.feed || null, view: s.view || null, y: Number(s.y) || 0, live: null }));
        this.last().restored = true;
        this.show(this.last());
      }, 0);
    },

    changed() {
      if (!this.supported || this.timer) return;
      this.timer = setTimeout(() => {
        this.timer = null;
        const state = { can_go_back: this.canGoBack() }, saved = this.saved();
        if (saved) state.saved = saved;
        const said = JSON.stringify(state);
        if (said === this.told) return;
        this.told = said;
        widgetHost.send(HAVEN_BACK_STATE, state, 5000);
      }, 0);
    },
    // The client's Back, answered at once.
    asked(msg) {
      let handled = false;
      try { handled = !!this.page && this.back(); } catch (e) { console.error(e); }
      toClient(Object.assign({}, msg, { response: { handled: handled, can_go_back: this.canGoBack() } }));
    },
  };

  // The Matrix widget API, beyond signing in.

  // What the page's own widget API client is asked for here, all of it
  // standard: capabilities when needed (MSC2974), the state of the user's
  // other rooms (MSC2762 read_events with room_ids), state events sent into
  // one of them (send_event with room_id) and files (MSC4039). The page
  // passes its sendFromWidget to attach(), each toWidget message to handle()
  // first, and answers the client's "capabilities" with capabilities(its own).
  // The widget API versions this widget speaks (no MSC2762 update_state:
  // it reads state with read_events).
  const WIDGET_API_VERSIONS = ["0.0.1", "0.0.2", "org.matrix.msc2762", "org.matrix.msc2871", "org.matrix.msc2974", "org.matrix.msc4039"];
  const HAVEN_CREATE_PROFILE = "software.haven.create_profile";
  const widgetHost = {
    send: null,
    approved: new Set(),
    wanted: new Set(),
    waiting: [],
    attach(send) { this.send = send; },
    present() { return !!this.send && window.parent !== window && (!window.__widgetPort || window.__widgetPort.connected); },
    capabilities(own) { return own.concat([...this.wanted].filter((c) => !own.includes(c))); },
    // Whether msg was one of ours, answered here.
    handle(msg) {
      if (msg && msg.api === "toWidget" && msg.action === "supported_api_versions") {
        // The client asks before it answers some requests (read_events among
        // them), and fails on a reply without a list.
        toClient(Object.assign({}, msg, { response: { supported_versions: WIDGET_API_VERSIONS } }));
        return true;
      }
      if (msg && msg.api === "toWidget" && msg.action === HAVEN_BACK) { steps.asked(msg); return true; }
      if (!msg || msg.api !== "toWidget" || msg.action !== "notify_capabilities") return false;
      toClient(Object.assign({}, msg, { response: {} }));
      ((msg.data && msg.data.approved) || []).forEach((c) => this.approved.add(c));
      this.waiting.splice(0).forEach((done) => done());
      return true;
    },
    has(cap) { return this.approved.has(cap); },
    // Asks for what isn't approved yet; resolves once the client has said
    // (it may ask the user), with what is approved.
    async request(caps) {
      const missing = caps.filter((c) => !this.approved.has(c));
      if (!missing.length || !this.present()) return this.approved;
      missing.forEach((c) => this.wanted.add(c));
      const told = new Promise((resolve) => { this.waiting.push(resolve); setTimeout(resolve, 120000); });
      const ack = await this.send("org.matrix.msc2974.request_capabilities", { capabilities: missing }, 5000);
      if (!ack || ack.error) return this.approved;
      await told;
      return this.approved;
    },
    // One type of state event in every room the client lets us read
    // (stateKey undefined: under any state key).
    async readState(type, stateKey) {
      const r = await this.send("org.matrix.msc2876.read_events", { type: type, state_key: stateKey === undefined ? true : stateKey, room_ids: "*", limit: 1000 }, 15000);
      return r && Array.isArray(r.events) ? r.events : [];
    },
    // Resolves to the client's answer: {event_id}, {error: {message}} or null.
    sendState(roomId, type, stateKey, content) {
      return this.send("send_event", { type: type, state_key: stateKey, content: content, room_id: roomId }, 30000);
    },
    // A message-like event (send_event with room_id): {event_id},
    // {error: {message}} or null, like sendState.
    sendEvent(roomId, type, content) {
      return this.send("send_event", { type: type, content: content, room_id: roomId }, 30000);
    },
    // Redacts one of the user's events (send_event of an m.room.redaction,
    // which the client turns into a redaction).
    redact(roomId, eventId) {
      return this.send("send_event", { type: "m.room.redaction", content: { redacts: eventId }, redacts: eventId, room_id: roomId }, 30000);
    },
    // Haven's Create Profile, opened for the user: the
    // "software.haven.create_profile" action, which isn't part of the widget
    // API (other clients say they don't know it). Resolves to {} once it is
    // open, {error: {message}} where the client can't, or null.
    openHavenCreateProfile() {
      return this.present() ? this.send(HAVEN_CREATE_PROFILE, {}, 10000) : Promise.resolve(null);
    },
    // Uploads a file through the client (MSC4039), as the user: its mxc.
    // Throws where the client can't.
    async upload(file) {
      if (!this.has("org.matrix.msc4039.upload_file")) throw new Error("Your Matrix client doesn't let widgets attach files.");
      // A copy in memory: only this frame may read a file picked in it, and
      // Chromium kills the client's whole tab if it uploads one it may not.
      let copy;
      try { copy = new File([await file.arrayBuffer()], file.name || "file", { type: file.type }); } catch (e) { throw new Error("Couldn't read the file."); }
      const r = await this.send("org.matrix.msc4039.upload_file", { file: copy }, 120000);
      if (!r || r.error || !r.content_uri) throw new Error(widgetError(r) || "Couldn't upload the file.");
      return r.content_uri;
    },
    // An object URL of the file, or "".
    async download(mxc) {
      if (!mxc || !this.has("org.matrix.msc4039.download_file")) return "";
      const r = await this.send("org.matrix.msc4039.download_file", { content_uri: mxc }, 20000);
      if (!r || !r.file) return "";
      try { return URL.createObjectURL(r.file instanceof Blob ? r.file : new Blob([r.file])); } catch (e) { return ""; }
    },
  };
  function widgetError(r) { return r && r.error ? r.error.message || "The client refused." : (r ? "" : "The client didn't answer."); }

  // Making a profile.

  // A pencil in an image's corner with Upload file / Remove, as in the Social app's
  // profile editors. onRemove null: nothing to remove.
  const IMAGE_TYPES = ["image/png", "image/jpeg", "image/gif", "image/webp"];
  function imageMenu(label, onFile, onRemove, cls) {
    const file = el("input", { type: "file", accept: IMAGE_TYPES.join(","), class: "hidden" });
    file.addEventListener("change", () => { if (file.files[0]) onFile(file.files[0]); file.value = ""; });
    const btn = moreMenu([{ label: "Upload file", run: () => file.click() }, onRemove ? { label: "Remove", danger: true, run: onRemove } : null], label);
    btn.className = "edit-btn cp-edit";
    btn.replaceChildren(icon("edit"));
    return el("div", { class: cls }, [btn, file]);
  }
  function labeled(label, node) {
    return el("div", { class: "cp-labeled" }, [node, el("span", { class: "cp-label", text: label })]);
  }

  const PROFILE_USER_ID = "org.matrix.msc4501.social.profile_user_id";
  const ROOM_BANNER = "page.codeberg.everypizza.room.banner";
  const BRIDGE_TYPES = ["m.bridge", "uk.half-shot.bridge"];
  const PROFILE_FIELDS = { name: "m.room.name", avatar: "m.room.avatar", banner: ROOM_BANNER, bio: "m.room.topic" };
  const FIELD_WORDS = { name: "name", avatar: "avatar", banner: "banner", bio: "topic" };
  function wordList(words) { return words.length < 2 ? words.join("") : words.slice(0, -1).join(", ") + " and " + words[words.length - 1]; }

  // Who may do what in a room, from its m.room.power_levels and m.room.create
  // (a room version 12 creator outranks everyone). For each field: whether
  // the user may set it and whether the bot can (already, once a sibling
  // bridge's bot joined there grants it, or once the user raises it);
  // fields[f] is both, and why says what is missing. raise: the level the
  // user has to give the bot, 0 for none.
  function roomPowers(room, me, bot) {
    const pl = room.pl || {};
    const users = pl.users || {};
    const create = room.create || {};
    const version = String((create.content || {}).room_version || "");
    const creators = /^\d+$/.test(version) && Number(version) >= 12
      ? [create.sender].concat((create.content || {}).additional_creators || []) : [];
    const level = (u) => creators.includes(u) ? Infinity : typeof users[u] === "number" ? users[u] : typeof pl.users_default === "number" ? pl.users_default : 0;
    const stateDefault = room.pl ? (typeof pl.state_default === "number" ? pl.state_default : 50) : 0;
    const need = (t) => (pl.events && typeof pl.events[t] === "number" ? pl.events[t] : stateDefault);
    const mine = level(me), bots = level(bot);
    const mayRaise = (to) => mine >= need("m.room.power_levels") && mine >= to && mine > bots;
    const siblingGrants = (to) => (room.siblings || []).some((u) => level(u) >= to && level(u) >= need("m.room.power_levels") && level(u) > bots);
    const p = { fields: {}, why: "", raise: 0, raiseFor: {}, blocked: "" };
    const userMissing = [], botMissing = [];
    const invite = typeof pl.invite === "number" ? pl.invite : 0;
    if (bots < invite && mine < invite) p.blocked = "You can't invite the bridge bot to this room.";
    Object.keys(PROFILE_FIELDS).forEach((f) => {
      const t = PROFILE_FIELDS[f];
      const user = mine >= need(t);
      const sibling = bots < need(t) && siblingGrants(need(t));
      const botCan = bots >= need(t) || sibling || mayRaise(need(t));
      p.fields[f] = !p.blocked && user && botCan;
      if (!user) userMissing.push(FIELD_WORDS[f]);
      else if (!botCan) botMissing.push(FIELD_WORDS[f]);
      if (p.fields[f] && bots < need(t) && !sibling) { p.raiseFor[f] = need(t); p.raise = Math.max(p.raise, need(t)); }
    });
    p.sync = p.fields.name && p.fields.avatar && p.fields.banner;
    p.why = p.blocked || [
      userMissing.length ? "You can't change this room's " + wordList(userMissing) + "." : "",
      botMissing.length ? "You can't give the bridge bot the power level to change its " + wordList(botMissing) + "." : "",
    ].filter(Boolean).join(" ");
    return p;
  }

  // The one dialog that makes a profile: which name, in which room (a new
  // one, or one of the user's own the client lets us see), synced with the
  // user's Matrix profile or not, and how it looks. o: {network, ctx (the
  // bridge's context: profile.{handle, custom, matrix, link_bot,
  // sibling_bots}, domain,
  // matrix_user_id), custom (false: no name to choose), hint and placeholder
  // (for a name of one's own), warning (said first), api (the page's),
  // myAvatar, myBanner (promises of a URL or ""), done() (once made)}.
  function createProfileModal(o) {
    const prof = o.ctx.profile || {};
    const matrix = prof.matrix || {};
    const me = o.ctx.matrix_user_id || o.ctx.user || "";
    const bot = prof.link_bot || "";
    const siblings = (Array.isArray(prof.sibling_bots) ? prof.sibling_bots : []).filter((u) => typeof u === "string" && u && u !== bot);
    const fresh = () => ({ url: "", mxc: "", file: null, changed: false });
    const global = { name: matrix.display_name || prof.display_name || "", avatar: fresh(), banner: fresh() };
    global.avatar.mxc = matrix.avatar_mxc || "";
    global.banner.mxc = matrix.banner_mxc || "";
    let edit = { name: global.name, avatar: Object.assign({}, global.avatar), banner: Object.assign({}, global.banner) };
    let rooms = [], room = null, powers = null, wantSync = true, busy = false;
    const allowed = (f) => !powers || powers.fields[f];
    const syncing = () => wantSync && (!powers || powers.sync);

    const body = modalBody("Create Profile");
    body.classList.add("cp-modal");
    const error = errorBox();

    const nameInput = el("input", { type: "text", placeholder: o.placeholder || "name", autocomplete: "off" });
    // The hint shows the handle being made: "{name}" in it is what is typed.
    const hint = el("div", { class: "sub small cp-hint" });
    // A domain the user may take itself as a handle (ctx.profile.domain_handle,
    // only some bridges and users): offered as its own choice, and named
    // right if typed.
    const domainHandle = typeof prof.domain_handle === "string" ? prof.domain_handle : "";
    const showHint = () => {
      const typed = nameInput.value.trim();
      hint.textContent = domainHandle && typed.toLowerCase().replace(/^@/, "") === domainHandle
        ? "Your handle will be @" + domainHandle + "."
        : (o.hint || "").split("{name}").join(typed || "name");
    };
    nameInput.addEventListener("input", showHint);
    showHint();
    const custom = el("div", { class: "cp-custom hidden" }, [field("Name", nameInput), hint]);
    const nameSelect = dropdown([
      { value: "", label: "Use my username" + (prof.handle ? " (" + prof.handle + ")" : "") },
      { value: "custom", label: "Choose another name" },
    ].concat(domainHandle ? [{ value: "domain", label: "The domain itself (" + domainHandle + ")" }] : []), "", (v) => { custom.classList.toggle("hidden", v !== "custom"); if (v === "custom") nameInput.focus(); }, "Name");

    const roomSelect = dropdown(roomOptions(), "", (v) => { pickRoom(v); roomSelect.setOptions(roomOptions()); }, "Room");
    const roomNote = el("div", { class: "sub small cp-note hidden" });
    const roomPart = el("div", { class: "cp-rooms" + (widgetHost.present() && bot && me ? "" : " hidden") }, [labeled("Room", roomSelect), roomNote]);
    const syncRow = controlRow("check", "Sync name, avatar and banner", "", true, false, (on) => { wantSync = on; draw(); });
    const syncHelp = el("div", { class: "help" });
    syncRow.querySelector(".grow").appendChild(syncHelp);

    const media = el("div", { class: "cp-media" });
    const displayName = el("input", { type: "text", maxlength: "256" });
    displayName.addEventListener("input", () => { if (!syncing()) edit.name = displayName.value; drawMedia(); });
    const bio = el("textarea", { rows: "3", maxlength: "2000" });

    function setImage(which, file) {
      if (!IMAGE_TYPES.includes(file.type)) { error.show("That isn't a PNG, JPEG, GIF or WebP image."); return; }
      if (file.size > 10 * 1024 * 1024) { error.show("That image is over 10 MB."); return; }
      error.hide();
      edit[which] = { url: URL.createObjectURL(file), mxc: "", file: file, changed: true };
      drawMedia();
    }
    function removeImage(which) { edit[which] = { url: "", mxc: "", file: null, changed: true }; drawMedia(); }

    function drawMedia() {
      const sync = syncing();
      const shown = sync ? global : edit;
      const canBanner = !sync && allowed("banner"), canAvatar = !sync && allowed("avatar");
      const banner = shown.banner, avatar = shown.avatar;
      media.replaceChildren(
        el("div", { class: "cp-banner" + (canBanner ? "" : " disabled"), role: "group", "aria-label": "Profile banner" }, [
          banner.url ? el("img", { class: "cp-banner-img", src: banner.url, alt: "" }) : null,
          canBanner ? imageMenu("Edit profile banner", (f) => setImage("banner", f), banner.url || banner.mxc ? () => removeImage("banner") : null, "") : null,
        ]),
        el("div", { class: "cp-avatar-wrap" + (canAvatar ? "" : " disabled") }, [
          avatarEl(avatar.url, (sync ? global.name : displayName.value) || prof.handle, "cp-avatar"),
          canAvatar ? imageMenu("Edit profile avatar", (f) => setImage("avatar", f), avatar.url || avatar.mxc ? () => removeImage("avatar") : null, "") : null,
        ]),
      );
    }
    function draw() {
      const sync = syncing();
      syncRow.input.checked = sync;
      syncRow.input.disabled = !!powers && !powers.sync;
      syncHelp.textContent = powers && !powers.sync ? "Off for this room: see why above." : "Your profile's name, avatar and banner follow your Matrix profile from now on.";
      syncHelp.classList.toggle("cp-why", !!powers && !powers.sync);
      displayName.value = sync ? global.name : edit.name;
      displayName.disabled = sync || !allowed("name");
      bio.disabled = !allowed("bio");
      roomNote.textContent = powers ? powers.why : "";
      roomNote.classList.toggle("hidden", !roomNote.textContent);
      drawMedia();
    }

    function pickRoom(id) {
      room = rooms.find((r) => r.room_id === id) || null;
      error.hide();
      if (!room) {
        powers = null;
        edit = { name: global.name, avatar: Object.assign({}, global.avatar), banner: Object.assign({}, global.banner) };
        bio.value = "";
        draw();
        return;
      }
      powers = roomPowers(room, me, bot);
      edit = { name: room.name || "", avatar: { url: room.avatarUrl || "", mxc: room.avatar, file: null, changed: false }, banner: { url: "", mxc: room.banner, file: null, changed: false } };
      bio.value = room.topic || "";
      draw();
      const picked = room, now = edit;
      if (room.banner) widgetHost.download(room.banner).then((url) => {
        if (!url || room !== picked || edit !== now || now.banner.changed) return;
        now.banner.url = url;
        drawMedia();
      });
    }

    // A new room, the room picked (if any), and the way to pick one: the
    // client is only asked to let us see the user's rooms from there, so
    // making a new room never asks for anything.
    function roomOptions() {
      return [{ value: "", label: "Create a new room" }]
        .concat(room ? [{ value: room.room_id, label: room.name || room.room_id, avatar: { url: room.avatarUrl || "", name: room.name || "#" } }] : [])
        .concat([{ label: "Choose another room…", action: () => openPicker() }]);
    }
    // The user's own rooms that could be the Profile Room: not a space,
    // marked as theirs (the bridge checks membership and the rest again).
    // Only when the client lets us see and invite. Resolves to "ok",
    // "none" or "denied".
    async function loadRooms() {
      if (!widgetHost.present() || !bot || !me) return "denied";
      const receive = [PROFILE_USER_ID, "m.room.create", "m.room.name", "m.room.avatar", "m.room.topic", ROOM_BANNER, "m.room.power_levels"].concat(BRIDGE_TYPES)
        .map((t) => "org.matrix.msc2762.receive.state_event:" + t);
      const needed = ["org.matrix.msc2762.timeline:*", "org.matrix.msc2762.receive.state_event:" + PROFILE_USER_ID,
        "org.matrix.msc2762.receive.state_event:m.room.power_levels", "org.matrix.msc2762.send.state_event:m.room.member#" + bot];
      await widgetHost.request(["org.matrix.msc2762.timeline:*", "org.matrix.msc2762.send.state_event:m.room.member#" + bot, "org.matrix.msc4039.download_file"].concat(receive));
      if (!needed.every((c) => widgetHost.has(c))) return "denied";
      const owned = (await widgetHost.readState(PROFILE_USER_ID, "")).filter((e) => e.room_id && e.content && e.content.user_id === me);
      if (!owned.length) return "none";
      const state = {};
      for (const t of ["m.room.create", "m.room.name", "m.room.avatar", "m.room.topic", ROOM_BANNER, "m.room.power_levels"]) {
        state[t] = {};
        if (!widgetHost.has("org.matrix.msc2762.receive.state_event:" + t)) continue;
        (await widgetHost.readState(t, "")).forEach((e) => { if (e.room_id) state[t][e.room_id] = e; });
      }
      // The networks each room is bridged to (MSC2346), one per protocol,
      // for their icons, as the client's own room lists show them.
      const bridges = {};
      for (const t of BRIDGE_TYPES) {
        if (!widgetHost.has("org.matrix.msc2762.receive.state_event:" + t)) continue;
        (await widgetHost.readState(t)).forEach((e) => {
          const p = e.content && e.content.protocol;
          if (!e.room_id || !p || typeof p !== "object") return;
          const id = typeof p.id === "string" ? p.id : "", name = typeof p.displayname === "string" ? p.displayname : "";
          const list = bridges[e.room_id] = bridges[e.room_id] || [];
          if (!(id || name) || list.some((b) => b.key === (id || name))) return;
          list.push({ key: id || name, name: name || id, mxc: typeof p.avatar_url === "string" ? p.avatar_url : "", url: "" });
        });
      }
      const content = (t, id) => (state[t][id] && state[t][id].content) || {};
      const seen = new Set();
      rooms = owned.filter((e) => !seen.has(e.room_id) && seen.add(e.room_id))
        .filter((e) => content("m.room.create", e.room_id).type !== "m.space")
        .map((e) => ({
          room_id: e.room_id,
          name: typeof content("m.room.name", e.room_id).name === "string" ? content("m.room.name", e.room_id).name : "",
          avatar: typeof content("m.room.avatar", e.room_id).url === "string" ? content("m.room.avatar", e.room_id).url : "",
          banner: typeof content(ROOM_BANNER, e.room_id).url === "string" ? content(ROOM_BANNER, e.room_id).url : "",
          topic: typeof content("m.room.topic", e.room_id).topic === "string" ? content("m.room.topic", e.room_id).topic : "",
          pl: state["m.room.power_levels"][e.room_id] ? content("m.room.power_levels", e.room_id) : null,
          create: state["m.room.create"][e.room_id] || null,
          // Sibling bridge bots the room gives a level to (whether they
          // are still joined, the bridge finds out; it falls back if not)
          // (a room version 12 creator, such as the bridge bot that made
          // the room, isn't in power_levels at all: it outranks everyone).
          siblings: siblings.filter((u) => typeof (content("m.room.power_levels", e.room_id).users || {})[u] === "number"
            || (state["m.room.create"][e.room_id] || {}).sender === u
            || (content("m.room.create", e.room_id).additional_creators || []).includes(u)),
          bridges: bridges[e.room_id] || [],
          avatarUrl: "",
        }));
      if (!rooms.length) return "none";
      const icons = {};
      rooms.forEach((r) => r.bridges.forEach((b) => {
        if (!b.mxc) return;
        (icons[b.mxc] = icons[b.mxc] || widgetHost.download(b.mxc)).then((url) => {
          if (!url || !body.isConnected) return;
          b.url = url;
          drawPicker();
        });
      }));
      rooms.forEach((r) => {
        if (r.avatar) widgetHost.download(r.avatar).then((url) => {
          if (!url || !body.isConnected) return;
          r.avatarUrl = url;
          drawPicker();
          if (room === r) {
            roomSelect.setOptions(roomOptions());
            if (!edit.avatar.changed && edit.avatar.mxc === r.avatar) { edit.avatar.url = url; drawMedia(); }
          }
        });
      });
      return "ok";
    }

    function upload(file) {
      return o.api("/widget/api/upload_image", { method: "POST", raw: file, headers: { "Content-Type": file.type } }).then((r) => {
        if (!r || !r.mxc) throw new Error((r && r.message) || "Couldn't upload the image.");
        return r.mxc;
      });
    }
    // What is sent for an image: null leaves it be (or the bridge's
    // default, in a new room), "" removes it.
    async function imageValue(which) {
      if (syncing() || !allowed(which)) return null;
      const v = edit[which];
      if (!v.changed) return room ? null : (global[which].mxc || null);
      return v.file ? upload(v.file) : "";
    }
    function requestBody(dryRun, images) {
      const sync = syncing();
      let name = null;
      if (!sync && allowed("name")) name = displayName.value.trim() || null;
      let topic = null;
      if (allowed("bio")) topic = room ? (bio.value === room.topic ? null : bio.value) : (bio.value.trim() ? bio.value : null);
      const b = {
        custom_id: nameSelect.value === "custom" ? nameInput.value.trim() : nameSelect.value === "domain" ? domainHandle : "", room_id: room ? room.room_id : "", sync: sync,
        display_name: name, bio: topic, avatar_mxc: images ? images.avatar : null, banner_mxc: images ? images.banner : null,
      };
      if (dryRun) b.dry_run = true;
      return b;
    }
    function request(dryRun, images) {
      return o.api("/widget/api/new_profile", { method: "POST", body: requestBody(dryRun, images) }).then((r) => {
        if (!r || r.ok === false) throw new Error((r && r.message) || "Couldn't create a profile.");
        return r;
      });
    }
    async function invite(r) {
      const answer = await widgetHost.sendState(r.room_id, "m.room.member", bot, { membership: "invite" });
      const problem = widgetError(answer);
      if (problem && !/already/i.test(problem)) throw new Error("Couldn't invite the bridge bot: " + problem);
    }
    // The level the bot must be given in the picked room for what this
    // Create Profile writes there: with Sync on, name, avatar and banner
    // (later changes of the Matrix profile need them too); with it off,
    // only the fields that change now. Plus the topic for a new bio.
    function raiseNeeded(images) {
      if (!room || !powers) return 0;
      const b = requestBody(false, images);
      const writes = b.sync ? ["name", "avatar", "banner"] : [
        b.display_name !== null && b.display_name !== (room.name || "") ? "name" : "",
        b.avatar_mxc !== null && b.avatar_mxc !== (room.avatar || "") ? "avatar" : "",
        b.banner_mxc !== null && b.banner_mxc !== (room.banner || "") ? "banner" : "",
      ].filter(Boolean);
      if (b.bio !== null) writes.push("bio");
      return Math.max(0, ...writes.map((f) => powers.raiseFor[f] || 0));
    }
    // Raises the bot to level; resolves to what puts it back.
    async function raise(r, level) {
      const cap = "org.matrix.msc2762.send.state_event:m.room.power_levels";
      await widgetHost.request([cap]);
      if (!widgetHost.has(cap)) throw new Error("The bridge bot needs a higher power level in this room, and the client didn't let this widget give it one.");
      const now = (await widgetHost.readState("m.room.power_levels", "")).find((e) => e.room_id === r.room_id);
      const before = now ? now.content : r.pl || {};
      const after = JSON.parse(JSON.stringify(before));
      after.users = Object.assign({}, after.users);
      if (typeof after.users[bot] === "number" && after.users[bot] >= level) return null;
      after.users[bot] = level;
      const problem = widgetError(await widgetHost.sendState(r.room_id, "m.room.power_levels", "", after));
      if (problem) throw new Error("Couldn't give the bridge bot the power level it needs: " + problem);
      return () => widgetHost.sendState(r.room_id, "m.room.power_levels", "", before);
    }

    const cancel = plainButton("Cancel", closeModal);
    const create = primaryButton("Create Profile", async () => {
      if (busy) return;
      if (nameSelect.value === "custom" && !nameInput.value.trim()) { error.show("Choose a name first."); nameInput.focus(); return; }
      if (room && powers && powers.blocked) { error.show(powers.blocked); return; }
      error.hide();
      busy = true;
      create.disabled = true;
      create.textContent = "Creating…";
      let restore = null;
      try {
        // Nothing changes anywhere until the bridge has checked what it can.
        await request(true, null);
        const images = { avatar: await imageValue("avatar"), banner: await imageValue("banner") };
        if (room) {
          // The power level first: if the client won't allow it, nothing
          // in the room has changed yet (a level may be given before the
          // bot is invited).
          const level = raiseNeeded(images);
          if (level) restore = await raise(room, level);
          await invite(room);
        }
        const r = await request(false, images);
        restore = null;
        const late = Array.isArray(r.needs_power) && r.needs_power.length;
        toast((r.message || "Profile created.") + (late ? " Some of the room's details weren't set: the bridge bot's power level is too low there." : ""), !late);
        closeModal();
        if (o.done) o.done();
      } catch (e) {
        if (restore) { try { await restore(); } catch (e2) {} }
        error.show(e.message);
      } finally {
        busy = false;
        create.disabled = false;
        create.textContent = "Create Profile";
      }
    });

    // The second page: the user's eligible rooms, with what picking one means.
    const heading = body.querySelector(".modal-head h2");
    const eligible = "A room is eligible only if it has a state event (" + PROFILE_USER_ID + ") saying it can be used as your profile.";
    const pickerStatus = el("div", { class: "sub cp-picker-status" });
    const pickerList = el("div", { class: "cp-room-list" });
    const pickerPage = el("div", { class: "cp-page hidden" }, [
      el("div", { class: "cp-notice" }, [
        el("p", { text: "This room becomes your " + (o.network || "") + " profile: everything you post in it is published there." }),
        el("p", {}, ["Only ", el("span", { class: "cp-tip", tabindex: "0", title: eligible, text: "eligible" }), " rooms are listed here."]),
      ]),
      pickerStatus,
      pickerList,
      modalActions([plainButton("Back", () => showForm())]),
    ]);
    const formPage = el("div", { class: "cp-page" });
    let found = null, finding = null;
    function showForm() {
      pickerPage.classList.add("hidden");
      formPage.classList.remove("hidden");
      heading.textContent = "Create Profile";
    }
    function openPicker() {
      formPage.classList.add("hidden");
      pickerPage.classList.remove("hidden");
      heading.textContent = "Choose a room";
      // Asked again after a refusal: the user may allow it this time.
      if (!finding || found === "denied" || found === "error") {
        found = null;
        finding = loadRooms().catch(() => "error").then((result) => { found = result; drawPicker(); });
      }
      drawPicker();
    }
    function drawPicker() {
      pickerList.textContent = "";
      pickerStatus.textContent = "";
      pickerStatus.classList.remove("hidden");
      if (found === null) { pickerStatus.appendChild(el("div", { class: "spinner small", role: "status" }, ["Looking for eligible rooms…"])); return; }
      if (found === "denied") { pickerStatus.textContent = "Your client didn't let this widget see your rooms, so it can't list them."; return; }
      if (found === "error") { pickerStatus.textContent = "Couldn't look for your rooms."; return; }
      if (found === "none") { pickerStatus.textContent = "You have no eligible rooms. " + eligible; return; }
      pickerStatus.classList.add("hidden");
      rooms.forEach((r) => pickerList.appendChild(el("button", { type: "button", class: "cp-room-row" + (room === r ? " current" : ""), onclick: () => {
        pickRoom(r.room_id);
        roomSelect.setOptions(roomOptions());
        roomSelect.value = r.room_id;
        showForm();
      } }, [
        avatarEl(r.avatarUrl || "", r.name || "#", "cp-room-avatar"),
        el("div", { class: "meta" }, [
          el("div", { class: "cp-room-title" }, [el("span", { class: "name", text: r.name || r.room_id })].concat(r.bridges.map((b) => b.url
            ? el("img", { class: "cp-bridge-icon", src: b.url, alt: b.name, title: b.name })
            : el("span", { class: "cp-bridge-icon", title: b.name, text: b.name.slice(0, 1).toUpperCase() })))),
          el("div", { class: "note", text: r.room_id }),
        ]),
        room === r ? icon("check") : null,
      ])));
    }

    if (o.warning) formPage.appendChild(el("div", { class: "sub", text: o.warning }));
    formPage.appendChild(el("div", { class: "cp-form" }, [
      o.custom === false ? null : el("div", { class: "cp-names" }, [labeled("Name", nameSelect), custom]),
      roomPart,
      syncRow,
      media,
      field("Display name", displayName),
      field("Bio", bio),
    ]));
    formPage.appendChild(error);
    formPage.appendChild(modalActions([cancel, create]));
    body.appendChild(formPage);
    body.appendChild(pickerPage);
    Promise.resolve(o.myAvatar).then((url) => { global.avatar.url = global.avatar.mxc ? url || "" : ""; if (!room && !edit.avatar.changed) edit.avatar.url = global.avatar.url; drawMedia(); }, () => {});
    Promise.resolve(o.myBanner).then((url) => { global.banner.url = global.banner.mxc ? url || "" : ""; if (!room && !edit.banner.changed) edit.banner.url = global.banner.url; drawMedia(); }, () => {});
    draw();
    openModal(body);
  }

  // -- pages ------------------------------------------------------------------------------------------

  // A page that reaches the column's edges, with Haven's "← Back" bar.
  function bleedPage(onBack) {
    return el("div", { class: "bleed" + (onBack ? "" : " no-back") }, [
      onBack ? el("div", { class: "back-bar" }, [el("button", { type: "button", text: "← Back", onclick: () => { if (!steps.stepBack()) { steps.closing(); onBack(); } } })]) : null,
    ]);
  }
  function loadingNote(text) { return el("div", { class: "pad muted", text: text || "Loading…" }); }

  function imageEditButton(title, onFile) {
    const file = el("input", { type: "file", accept: "image/*", class: "hidden" });
    file.addEventListener("change", () => { if (file.files[0]) onFile(file.files[0]); });
    return el("div", {}, [
      el("button", { class: "edit-btn", type: "button", title: title, "aria-label": title, onclick: () => file.click() }, [icon("edit")]),
      file,
    ]);
  }
  // Haven's profile header. p: {banner, onBanner, avatar, onAvatar, name,
  // nameHtml, handle, id (a key or DID under it), top: [nodes], bio (HTML)
  // or bioText, extra: [nodes]}
  function profileHeader(p) {
    const banner = el("div", { class: "profile-banner-wrap" }, [
      p.banner ? el("img", { class: "profile-banner-img", src: p.banner, alt: "" }) : null,
      p.onBanner ? imageEditButton("Change banner", p.onBanner) : null,
    ]);
    const bio = p.bio || p.bioText ? el("div", { class: "profile-bio" }) : null;
    if (p.bio) setHtml(bio, p.bio);
    else if (bio) { bio.textContent = p.bioText; bio.classList.add("plain"); }
    const handles = [[p.handle, "Copy handle", ""], [p.id, "Copy ID", "mono"]].filter((h) => h[0]).map((h) =>
      el("div", { class: "profile-handle" }, [el("span", { class: h[2], text: h[0] }), copyButton(h[0], h[1])]));
    return el("div", {}, [
      banner,
      el("div", { class: "profile-header" }, [
        el("div", { class: "profile-avatar-wrap" }, [avatarEl(p.avatar, p.name, "profile-avatar"), p.onAvatar ? imageEditButton("Change avatar", p.onAvatar) : null]),
        p.top && p.top.length ? el("div", { class: "profile-top" }, p.top) : null,
        nameNode("div", "profile-name", p.name, p.nameHtml),
      ].concat(handles, [bio], (p.extra || []).length ? [el("div", { class: "profile-extra" }, p.extra)] : [])),
    ]);
  }

  // -- posts -------------------------------------------------------------------------------------------

  function timeAgo(iso) {
    if (!iso) return "";
    const diff = (Date.now() - new Date(iso).getTime()) / 1000;
    if (diff < 60) return "just now";
    if (diff < 3600) return Math.floor(diff / 60) + "m";
    if (diff < 86400) return Math.floor(diff / 3600) + "h";
    if (diff < 86400 * 7) return Math.floor(diff / 86400) + "d";
    return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric", year: new Date(iso).getFullYear() === new Date().getFullYear() ? undefined : "numeric" });
  }
  function fullDateTime(iso) {
    if (!iso) return "";
    try {
      return new Date(iso).toLocaleString(undefined, { dateStyle: "long", timeStyle: "short" });
    } catch (e) {
      return new Date(iso).toString();
    }
  }
  // What the last visit knew, to draw the page with while connecting. Kept in
  // this browser only.
  function recall(key) {
    try { return JSON.parse(localStorage.getItem(key)) || {}; } catch (e) { return {}; }
  }
  function remember(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch (e) {}
  }

  // Makes parent's children exactly nodes, leaving the ones already there in
  // place: taking a card out and putting it back would stop its video.
  function syncChildren(parent, nodes) {
    const keep = new Set(nodes);
    Array.from(parent.childNodes).forEach((child) => { if (!keep.has(child)) child.remove(); });
    let at = parent.firstChild;
    nodes.forEach((node) => {
      if (node === at) at = at.nextSibling;
      else parent.insertBefore(node, at);
    });
  }

  // The result of load(). A failure that came quickly is tried once more.
  async function loadPage(load) {
    const started = Date.now();
    try { return await load(); } catch (e) {
      if (e.undecided || Date.now() - started > 5000) throw e;
      await new Promise((resolve) => setTimeout(resolve, 1500));
      return load();
    }
  }

  // Ends a list whose next page didn't load, or stands for what didn't: for
  // want of an answer (sourcePermission), with a button that asks again.
  function loadFailed(problem, retry) {
    if (problem && problem.undecided) {
      return el("div", { class: "placeholder" }, [
        el("div", { class: "sub", text: problem.message }),
        primaryButton("Choose", () => { problem.reopen(); retry(); }),
      ]);
    }
    return el("div", { class: "placeholder" }, [
      el("div", { class: "sub", text: (problem && problem.message) || "Couldn't load posts." }),
      plainButton("Try again", retry),
    ]);
  }

  // The same for a page of one thing, where trying again is going back.
  function pageFailed(problem, fallback, retry) {
    return problem && problem.undecided ? loadFailed(problem, retry) : loadingNote((problem && problem.message) || fallback);
  }

  function skeletonCard() {
    const line = (width) => { const n = el("div", { class: "skel" }); n.style.width = width; return n; };
    return el("div", { class: "skel-card" }, [
      el("div", { class: "avatar skel" }),
      el("div", { class: "skel-lines" }, [line("40%"), line("90%"), line("65%")]),
    ]);
  }

  function startVideo(m) {
    const box = el("div", { class: "video-box" });
    if (m.aspect) box.style.aspectRatio = m.aspect;
    const still = (message, control) => box.replaceChildren(...[
      m.poster ? el("img", { src: m.poster, alt: m.description || "", loading: "lazy" }) : null,
      control,
      message ? el("span", { class: "video-message" }, [message]) : null,
    ].filter(Boolean));
    const fail = () => {
      still("This video can't be played here. Press play to open it.", el("a", {
        class: "play", href: m.full, target: "_blank", rel: "noopener", title: "Open the video", "aria-label": "Open the video",
      }, [icon("play")]));
    };
    still(null, el("button", { class: "play", type: "button", title: "Play", "aria-label": "Play video", onclick: () => {
      const video = el("video", { controls: "", playsinline: "", poster: m.poster, "aria-label": m.description || "Video" });
      box.replaceChildren(video);
      video.focus();
      m.start(video, fail);
    } }, [icon("play")]));
    return box;
  }

  // Up to four attachments, as Haven shows one: full width over a blurred
  // copy of itself. Several share a two-column grid.
  // items: [{type, url, full, description, poster, aspect, start}]. A video
  // with a start(video, fail) loads nothing until its play button is pressed:
  // start then gives the new <video> its source, and calls fail if it can't
  // be played. full is the page to open instead.
  function mediaNodes(items) {
    const shown = (items || []).slice(0, 4);
    const image = (m) => el("a", { href: m.full || m.url, target: "_blank", rel: "noopener" }, [
      el("img", { src: m.url, alt: m.description || "", loading: "lazy" }),
    ]);
    const video = (m) => m.start ? startVideo(m)
      : el("video", { src: m.url, controls: "", preload: "metadata", poster: m.poster });
    if (!shown.length) return [];
    if (shown.length === 1) {
      const m = shown[0];
      if (m.type === "audio") return [el("audio", { class: "post-audio", src: m.url, controls: "" })];
      const backdrop = m.type === "video" ? m.poster : m.url;
      return [el("div", { class: "media-frame" }, [
        backdrop ? el("div", { class: "media-backdrop" }, [el("img", { src: backdrop, alt: "", loading: "lazy" })]) : null,
        m.type === "video" ? video(m) : image(m),
      ])];
    }
    return [el("div", { class: "media-grid" }, shown.map((m) =>
      m.type === "video" ? video(m) : m.type === "audio" ? el("audio", { src: m.url, controls: "" }) : image(m)))];
  }

  // A quoted post. q: {avatar, name, handle, time, html, onclick}
  function quoteCard(q) {
    const content = setHtml(el("div", { class: "post-content" }), q.html);
    const card = el("div", { class: "embed clickable", onclick: (e) => { e.stopPropagation(); q.onclick(); } }, [
      el("div", { class: "embed-header" }, [
        avatarEl(q.avatar, q.name, "sm"),
        el("span", { class: "name", text: q.name }),
        el("span", { class: "handle", text: q.handle }),
        el("span", { class: "handle push", text: timeAgo(q.time) }),
      ]),
      content,
    ]);
    card.drawnFrom = JSON.stringify(q);
    return card;
  }
  // A link's preview. x: {url, title, description, thumb}
  function linkCard(x) {
    let host = "";
    try { host = new URL(x.url).hostname; } catch (e) {}
    return el("a", { class: "embed link-card", href: x.url, target: "_blank", rel: "noopener" }, [
      x.thumb ? el("img", { src: x.thumb, alt: "", loading: "lazy" }) : null,
      el("span", { class: "host", text: host }),
      el("span", { class: "title", text: x.title || x.url }),
      x.description ? el("span", { class: "description", text: x.description }) : null,
    ]);
  }

  function relationLine(glyph, verb, name, nameHtml, rest, onclick) {
    const text = el("span", {}, [verb + (name || nameHtml ? " " : "")]);
    if (name || nameHtml) text.appendChild(nameNode("strong", "", name, nameHtml));
    if (rest) text.appendChild(document.createTextNode(rest));
    return el("div", { class: "relation", onclick: onclick ? (e) => { e.stopPropagation(); onclick(); } : null }, [glyph + " ", text]);
  }

  // One post card. p: {avatar, name, nameHtml, handle, onAuthor, time, url,
  // openTitle, topActions: [nodes] (small, between the time and the open
  // button), relations: [nodes], html, media, counts: [{icon, count,
  // title}], reactions: [{name, url, count}], actions: [nodes], focused,
  // repostedBy: {avatar, name, nameHtml, handle, onclick}, embeds: [nodes],
  // onOpen, onReactPill(reaction, button), reactOff}
  // old: the card this post has now, if any. It's then changed in place and
  // returned: each part is made again only if what it shows changed, so the
  // pictures and videos of a post that was just liked stay as they are.
  function postCard(p, old) {
    const shape = JSON.stringify([!!p.repostedBy, !!p.focused, !!p.onOpen]);
    const had = old && old.cardParts && old.cardParts.shape === shape ? old.cardParts : null;
    const parts = { shape: shape };
    const part = (name, from, make) => {
      const drawnFrom = JSON.stringify(from);
      parts[name] = had && had[name] && had[name].drawnFrom === drawnFrom ? had[name] : { drawnFrom: drawnFrom, nodes: make() };
      return parts[name].nodes;
    };
    const made = (nodes) => (nodes || []).filter(Boolean).map((n) => n.drawnFrom || n.outerHTML);
    const stop = (fn) => fn && ((e) => { e.stopPropagation(); fn(); });
    const who = p.repostedBy || p;
    const whoClick = stop(p.repostedBy ? p.repostedBy.onclick : p.onAuthor);
    const right = el("div", { class: "post-header-right" });
    if (!p.focused && p.time) {
      right.appendChild(p.url
        ? el("a", { class: "time", text: timeAgo(p.time), title: fullDateTime(p.time), href: p.url, target: "_blank", rel: "noopener" })
        : el("span", { class: "time", text: timeAgo(p.time), title: fullDateTime(p.time) }));
    }
    right.appendChild(el("span", { class: "post-top-actions" }));
    if (p.url) right.appendChild(iconButton("pop-out", p.openTitle || "Open", (e) => { e.stopPropagation(); if (safeLink(p.url)) window.open(p.url, "_blank", "noopener"); }));
    const header = () => [el("div", { class: "post-header" }, [
      avatarEl(who.avatar, who.name, whoClick ? "clickable" : "", whoClick),
      el("div", { class: "post-sender" }, [
        nameNode("span", "name " + nameColorClass(who.handle || who.name) + (whoClick ? " clickable" : ""), who.name, who.nameHtml, whoClick),
        who.handle ? el("span", { class: "handle" + (whoClick ? " clickable" : ""), text: who.handle, title: who.handle, onclick: whoClick }) : null,
      ]),
      right,
    ])];
    const children = part("header", [who.avatar, who.name, who.nameHtml, who.handle, !!whoClick, p.time, p.url, p.openTitle], header).slice();
    // Drawn each time, as the row's buttons are: they change with what was done.
    children[0].querySelector(".post-top-actions").replaceChildren(...(p.topActions || []).filter(Boolean));
    const inner = [].concat(
      part("relations", made(p.relations), () => (p.relations || []).filter(Boolean)),
      part("content", p.html, () => [setHtml(el("div", { class: "post-content" }), p.html)]),
      part("media", p.media, () => mediaNodes(p.media)),
      part("embeds", made(p.embeds), () => (p.embeds || []).filter(Boolean)));
    if (p.repostedBy) {
      const author = part("author", [p.avatar, p.name, p.nameHtml, p.handle, !!p.onAuthor], () => [
        relationLine("\u{1F501}", "reposted", p.name, p.nameHtml, "'s post", p.onOpen),
        el("div", { class: "embed-header" }, [
          avatarEl(p.avatar, p.name, "sm" + (p.onAuthor ? " clickable" : ""), stop(p.onAuthor)),
          nameNode("span", "name" + (p.onAuthor ? " clickable" : ""), p.name, p.nameHtml, stop(p.onAuthor)),
          p.handle ? el("span", { class: "handle" + (p.onAuthor ? " clickable" : ""), text: p.handle, title: p.handle, onclick: stop(p.onAuthor) }) : null,
        ]),
      ]);
      const box = part("box", null, () => [el("div", { class: "embed" })])[0];
      syncChildren(box, [author[1]].concat(inner));
      children.push(author[0], box);
    } else {
      children.push(...inner);
    }
    if (p.focused && p.time) children.push(...part("time", p.time, () => [el("div", { class: "post-time-full", text: fullDateTime(p.time) })]));
    if (p.reactions && p.reactions.length) {
      // Each one adds that reaction, or takes the user's back (onReactPill),
      // or is grayed, saying why not (reactOff).
      const usable = !!p.onReactPill, off = usable ? null : p.reactOff || null;
      const chip = (r) => {
        const face = [r.url ? el("img", { class: "emoji", src: r.url, alt: r.name }) : document.createTextNode(r.name), el("span", { text: String(r.count) })];
        if (!usable && !off) return el("span", { class: "reaction-chip", title: r.name }, face);
        const name = /^[\w+-]+$/.test(r.name) ? ":" + r.name + ":" : r.name;
        const label = off ? off : r.me ? "Take back your " + name : "React with " + name;
        const b = el("button", { class: "reaction-chip" + (r.me ? " on" : "") + (off ? " off" : ""), type: "button", title: label, "aria-label": label,
          "aria-pressed": off ? null : r.me ? "true" : "false", "aria-disabled": off ? "true" : null }, face);
        b.addEventListener("click", (e) => { e.stopPropagation(); if (off) toast(off, false); else p.onReactPill(r, b); });
        return b;
      };
      children.push(...part("reactions", [p.reactions, usable, off], () => [el("div", { class: "post-reactions" }, p.reactions.map(chip))]));
    }
    children.push(el("div", { class: "post-actions" }, (p.counts || []).map((c) => el("span", { class: "post-action", title: c.title + ": " + (c.count || 0) }, [
      icon(c.icon), c.count ? el("span", { text: String(c.count) }) : null,
    ])).concat(p.actions || [])));
    if (had) {
      old.cardParts = parts;
      syncChildren(old, children);
      return old;
    }
    const card = el("article", { class: "post-card" + (p.focused ? " focused" : "") }, children);
    card.cardParts = parts;
    if (p.onOpen && !p.focused) {
      card.classList.add("open-thread");
      card.setAttribute("tabindex", "0");
      card.addEventListener("click", (e) => {
        if (e.target.closest("a, button, video, audio, input, .clickable, .relation")) return;
        if (String(window.getSelection())) return;
        p.onOpen();
      });
      card.addEventListener("keydown", (e) => { if (e.key === "Enter" && e.target === card) p.onOpen(); });
    }
    return card;
  }
  // While a post's button works: a spinner in place of its icon.
  function postActionBusy(btn, busy) {
    if (!btn) return;
    btn.disabled = busy;
    btn.classList.toggle("busy", busy);
    if (busy) btn.setAttribute("aria-busy", "true"); else btn.removeAttribute("aria-busy");
  }
  // An icon-only button, sitting with the counts at the start of the row.
  function postAction(iconName, title, handler) {
    return el("button", { class: "post-action", type: "button", title: title, "aria-label": title, onclick: (e) => { e.stopPropagation(); handler(e); } }, [icon(iconName)]);
  }
  // Open an imported post in Matrix: an icon-only link, with a green check
  // beside it when it was imported just now. A real link, since the
  // matrix.to click listener (MSC2931 navigate) only handles those.
  function postOpenInMatrix(href, justImported) {
    const open = el("a", { class: "post-action", title: "Open in Matrix", "aria-label": "Open in Matrix", href: href, target: "_blank", rel: "noopener" }, [icon("matrix")]);
    if (!justImported) return open;
    return el("span", { class: "post-action-group" }, [open, el("span", { class: "post-done", title: "Imported", role: "img", "aria-label": "Imported" }, [icon("check-circle-solid")])]);
  }

  // Replies the user sent from here, by the uri of the post they answer:
  // shown under it in its thread at once, as a network or the bridge can
  // take a while to have them, until the thread loaded again has them
  // itself (or ten minutes have gone by). me: {name, handle, avatar}.
  const sentReplies = new Map();
  const SENT_REPLY_MS = 600000;
  function keepSentReply(parentUri, composed, me) {
    if (!parentUri || !composed) return;
    const list = (sentReplies.get(parentUri) || []).filter((r) => Date.now() - r.at < SENT_REPLY_MS);
    const file = composed.file && /^(image|video)\//.test(composed.file.type) ? composed.file : null;
    list.push({
      at: Date.now(), composed: composed, me: me || {},
      media: file ? [{ type: file.type.split("/")[0], url: URL.createObjectURL(file), description: file.name }] : [],
    });
    sentReplies.set(parentUri, list);
  }
  // Words to compare by: no markup, no spaces at all (a paragraph break
  // in one copy is a space or nothing in another).
  function bareWords(text) { return String(text || "").replace(/\s+/g, ""); }
  function htmlWords(html) {
    const box = document.createElement("div");
    setHtml(box, html || "");
    return bareWords(box.textContent);
  }
  // Cards for the replies to parentUri sent from here that `replies` (the
  // thread as just loaded: posts with content_html) doesn't have yet.
  function sentReplyCards(parentUri, replies) {
    const now = Date.now();
    const loaded = (replies || []).map((r) => ({ words: htmlWords(r.content_html), media: (r.media || []).length > 0, at: Date.parse(r.created_at || "") || 0 }));
    const left = (sentReplies.get(parentUri) || []).filter((r) => {
      if (now - r.at >= SENT_REPLY_MS) return false;
      const words = bareWords(r.composed.body).slice(0, 80);
      return !loaded.some((l) => words ? l.words.includes(words) : l.media && l.at >= r.at - 60000);
    });
    if (left.length) sentReplies.set(parentUri, left); else sentReplies.delete(parentUri);
    return left.map((r) => ({
      post: postCard({
        avatar: r.me.avatar || null, name: r.me.name || "You", handle: r.me.handle || "",
        time: new Date(r.at).toISOString(), media: r.media,
        html: r.composed.format ? r.composed.formatted_body : textHtml(r.composed.body || ""),
        actions: [el("span", { class: "muted small", text: "Just sent from here" })],
      }),
    }));
  }

  // A thread, laid out as Haven's: ancestors joined by a line, the focused
  // post, then each reply (with the author's answer to it, if any).
  // Each part is an already made post card.
  function threadLayout(ancestors, focus, replies) {
    const node = el("div", { class: "flat" });
    if (ancestors.length) node.appendChild(el("div", { class: "thread-line" }, ancestors));
    node.appendChild(el("div", { class: ancestors.length ? "thread-stub" : "" }, [focus]));
    if (replies.length) {
      node.appendChild(el("div", { class: "thread-replies" }, replies.map((r) => el("div", { class: "thread-reply" }, r.answer
        ? [el("div", { class: "thread-line" }, [r.post]), el("div", { class: "thread-stub" }, [r.answer])]
        : [r.post]))));
    }
    return node;
  }

  // -- post buttons -----------------------------------------------------------------------------------
  //
  // Reply, Repost, Quote and Like as Haven's Social app has them
  // (SocialEventTile, ReplyComposerDialog, RepostDialog, RoomPickerModal,
  // LikeButton), and the MSC4501 records Haven sends for them. A page
  // supplies what is its own: postButtons' o.

  const SOCIAL_RELATES = "org.matrix.msc4501.social.relates_to";
  const SOCIAL_REPOST = "org.matrix.msc4501.social.repost";
  const SOCIAL_REPLY = "org.matrix.msc4501.social.reply";
  const SOCIAL_BODY = "org.matrix.msc4501.social.body";
  const SOCIAL_FORMATTED_BODY = "org.matrix.msc4501.social.formatted_body";
  const SOCIAL_ROOM_TYPES = ["org.matrix.msc4501.social.profile", "org.matrix.msc4501.social.group",
    "org.matrix.msc3639.social.profile", "org.matrix.msc3639.social.group"];
  const PROFILE_ROOM_TYPES = ["org.matrix.msc4501.social.profile", "org.matrix.msc3639.social.profile"];
  const MEDIA_MSGTYPES = ["m.image", "m.video", "m.audio", "m.file"];
  // The stable name first: on the same state key it wins.
  const IMAGE_PACK_TYPES = ["m.room.image_pack", "im.ponies.room_emotes"];
  const LIKE_KEY = "\u{1F44D}";
  const REPOST_KEY = "\u{1F501}";

  // What the post buttons ask the client for, all at once on first use.
  function postCapabilities(me) {
    const receive = (t) => "org.matrix.msc2762.receive.state_event:" + t;
    return ["org.matrix.msc2762.timeline:*",
      "org.matrix.msc2762.send.event:m.room.message", "org.matrix.msc2762.send.event:m.reaction",
      "org.matrix.msc2762.send.event:m.room.redaction", "org.matrix.msc4039.download_file", "org.matrix.msc4039.upload_file",
      receive("m.room.create"), receive("m.room.name"), receive("m.room.avatar"), receive("m.room.canonical_alias"),
      receive("m.room.power_levels"), receive("m.room.member#" + me), receive("m.bridge"), receive("uk.half-shot.bridge"),
      receive("m.space.parent"), receive("org.matrix.msc4501.social.profile_user_id"),
    ].concat(IMAGE_PACK_TYPES.map(receive));
  }
  function canSend(type) { return widgetHost.has("org.matrix.msc2762.timeline:*") && widgetHost.has("org.matrix.msc2762.send.event:" + type); }

  function htmlEscape(text) {
    return String(text).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  }
  function textHtml(text) { return htmlEscape(text).replace(/\n/g, "<br>"); }
  function eventPermalink(roomId, eventId, via) {
    return "https://matrix.to/#/" + encodeURIComponent(roomId) + "/" + encodeURIComponent(eventId)
      + (via && via.length ? "?" + via.map((v) => "via=" + encodeURIComponent(v)).join("&") : "");
  }
  const PERMALINK_ONLY = /^https:\/\/matrix\.to\/#\/\S+$/;

  // A post's own words: its MSC4501 social body if it has one (the bridges'
  // posts do), otherwise its body (a media post's caption, if any).
  function ownWords(c) {
    const media = MEDIA_MSGTYPES.includes(c.msgtype);
    const text = typeof c[SOCIAL_BODY] === "string" ? c[SOCIAL_BODY]
      : media ? (c.filename && c.body !== c.filename ? c.body || "" : "") : (c.body || "");
    let html = typeof c[SOCIAL_FORMATTED_BODY] === "string" ? c[SOCIAL_FORMATTED_BODY] : "";
    if (!html && typeof c[SOCIAL_BODY] !== "string" && c.format === "org.matrix.custom.html" && typeof c.formatted_body === "string") html = c.formatted_body;
    return { text: text, html: html || (text ? textHtml(text) : "") };
  }

  // orig: the post in Matrix, from the bridge: {room_id, event_id, sender,
  // displayname, content, via}.
  function repostRelation(orig) {
    const r = { rel_type: SOCIAL_REPOST, event_id: orig.event_id, room_id: orig.room_id, sender: orig.sender };
    if (orig.via && orig.via.length) r.via = orig.via;
    if (orig.displayname) r.displayname = orig.displayname;
    return r;
  }
  function repostHeader(orig) {
    const link = eventPermalink(orig.room_id, orig.event_id, orig.via);
    const name = orig.displayname || orig.sender;
    return {
      link: link, name: name,
      html: '<p>\u{1F501} reposted <a href="https://matrix.to/#/' + htmlEscape(orig.sender) + '">' + htmlEscape(name)
        + "</a>'s <a href=\"" + htmlEscape(link) + '">post</a>:</p>',
    };
  }
  // A repost without words of one's own (Haven's plainRepostContent): the
  // post copied in when it can be (content_inline), else carried whole.
  function repostContent(orig) {
    const c = orig.content || {};
    const h = repostHeader(orig);
    const media = MEDIA_MSGTYPES.includes(c.msgtype);
    const words = ownWords(c);
    const inline = (media || ["m.text", "m.emote", "m.notice"].includes(c.msgtype))
      && (!c[SOCIAL_RELATES] || media || (!!words.text.trim() && !PERMALINK_ONLY.test(words.text.trim())));
    const out = {
      msgtype: inline && media ? c.msgtype : "m.text", body: h.link, format: "org.matrix.custom.html",
      formatted_body: h.html + "<blockquote>" + words.html + "</blockquote>",
    };
    if (typeof c.external_url === "string") out.external_url = c.external_url;
    if (inline) {
      if (media) {
        ["url", "file", "info"].forEach((k) => { if (c[k] !== undefined) out[k] = c[k]; });
        out.filename = c.filename || c.body;
      }
      out[SOCIAL_BODY] = words.text;
      out[SOCIAL_FORMATTED_BODY] = words.html;
      out[SOCIAL_RELATES] = Object.assign(repostRelation(orig), { content_inline: true });
    } else {
      out[SOCIAL_BODY] = "";
      out[SOCIAL_FORMATTED_BODY] = "";
      out[SOCIAL_RELATES] = Object.assign(repostRelation(orig), { content: c });
    }
    return out;
  }
  // A quote: one's own words (composed: {body, formatted_body?}) and the
  // post carried whole, with Haven's fallback for other clients.
  function quoteContent(composed, orig) {
    const c = orig.content || {};
    const h = repostHeader(orig);
    const quoted = ownWords(c);
    const ownHtml = composed.formatted_body || textHtml(composed.body);
    const out = {
      msgtype: "m.text",
      body: (composed.body ? composed.body + "\n\n" : "") + "\u{1F501} reposted " + h.name + "'s post:\n" + quoted.text.split("\n").map((l) => "> " + l).join("\n") + "\n" + h.link,
      format: "org.matrix.custom.html",
      formatted_body: ownHtml + h.html + "<blockquote>" + quoted.html + "</blockquote>",
    };
    out[SOCIAL_BODY] = composed.body;
    out[SOCIAL_FORMATTED_BODY] = ownHtml;
    out[SOCIAL_RELATES] = Object.assign(repostRelation(orig), { content: c });
    return withFile(out, composed);
  }
  // Haven's cross-post of a reply to one's own profile (Social.crossPostReplies):
  // one's words, with the post replied to carried whole.
  function replyRecordContent(composed, orig) {
    const link = eventPermalink(orig.room_id, orig.event_id, orig.via);
    const name = orig.displayname || orig.sender;
    const ownHtml = composed.formatted_body || textHtml(composed.body);
    const relation = Object.assign(repostRelation(orig), { rel_type: SOCIAL_REPLY, content: orig.content || {} });
    const out = {
      msgtype: "m.text",
      body: "\u2935\uFE0F Reply to " + name + "'s post:\n\n" + composed.body + "\n\n" + link,
      format: "org.matrix.custom.html",
      formatted_body: '<p>\u2935\uFE0F Reply to <a href="https://matrix.to/#/' + htmlEscape(orig.sender) + '">' + htmlEscape(name)
        + "</a>'s <a href=\"" + htmlEscape(link) + '">post</a>:</p>' + ownHtml,
    };
    out[SOCIAL_BODY] = composed.body;
    out[SOCIAL_FORMATTED_BODY] = ownHtml;
    out[SOCIAL_RELATES] = relation;
    return withFile(out, composed);
  }
  // A repost or quote of a post the page can't tie to a Matrix event
  // (without a bridge it can't know whether, or where, the post is in
  // Matrix): a card of its own, one's words then the post's text with a
  // link to it, and no MSC4501 relation. ext: {name, url, text}.
  function linkCardContent(composed, ext) {
    const quoted = ext.text ? ext.text.split("\n").map((l) => "> " + l).join("\n") + "\n" : "";
    const ownHtml = composed.body ? (composed.formatted_body || textHtml(composed.body)) : "";
    return withFile({
      msgtype: "m.text",
      body: (composed.body ? composed.body + "\n\n" : "") + "\u{1F501} reposted " + ext.name + "'s post:\n" + quoted + ext.url,
      format: "org.matrix.custom.html",
      formatted_body: ownHtml + "<p>\u{1F501} reposted " + htmlEscape(ext.name) + "'s <a href=\"" + htmlEscape(ext.url) + '">post</a>:</p>'
        + (ext.text ? "<blockquote>" + textHtml(ext.text) + "</blockquote>" : ""),
    }, composed);
  }
  // A thread reply, as Haven's sendComment makes it.
  function replyContent(composed, rootId, parentId) {
    return withFile(Object.assign({ msgtype: "m.text" }, ownContent(composed), {
      "m.mentions": {},
      "m.relates_to": { rel_type: "m.thread", event_id: rootId, is_falling_back: false, "m.in_reply_to": { event_id: parentId } },
    }), composed);
  }
  // An edit (m.replace) of the user's own message to the composer's words.
  // media: the message's file fields ({msgtype, url, info, filename}),
  // which stay; the words become its caption.
  function editContent(composed, eventId, media) {
    const words = ownContent(composed);
    const fresh = media
      ? Object.assign({}, media, words, { body: words.body || media.filename || "attachment" })
      : Object.assign({ msgtype: "m.text" }, words);
    if (media && !words.body) { delete fresh.format; delete fresh.formatted_body; }
    fresh["m.mentions"] = {};
    const out = Object.assign({}, fresh, { body: "* " + fresh.body, "m.new_content": fresh, "m.relates_to": { rel_type: "m.replace", event_id: eventId } });
    if (fresh.formatted_body) out.formatted_body = "* " + fresh.formatted_body;
    return out;
  }
  // Whether the composer has something of the user's own: words or a file.
  function saysSomething(composed) { return !!(composed && (composed.body || composed.media || composed.file)); }
  // The composer's words alone, without its file (composed.media).
  function ownContent(composed) {
    const out = { body: composed.body };
    if (composed.format) { out.format = composed.format; out.formatted_body = composed.formatted_body; }
    return out;
  }

  // Attachments: one file per event, as Matrix has it, the words its caption
  // (MSC2530: a body other than the file's name).
  const ATTACH_TYPES = ["image/png", "image/jpeg", "image/gif", "image/webp", "video/mp4", "video/webm", "audio/mpeg", "audio/ogg"];
  // The event fields for an uploaded file: {msgtype, url, filename, info}.
  // A file's finished uploads, by where they went: sending again after a
  // failure uses them instead of uploading it again.
  const uploads = new WeakMap();
  async function uploadOnce(file, place, upload) {
    const done = uploads.get(file) || new Map();
    uploads.set(file, done);
    if (!done.has(place)) done.set(place, await upload());
    return done.get(place);
  }
  async function withMedia(file, mxc) {
    const kind = file.type.split("/")[0];
    const info = { mimetype: file.type, size: file.size };
    const dims = await mediaSize(file, kind).catch(() => null);
    if (dims) Object.assign(info, dims);
    return { msgtype: kind === "image" ? "m.image" : kind === "video" ? "m.video" : "m.audio", url: mxc, filename: file.name, info: info };
  }
  function mediaSize(file, kind) {
    if (kind !== "image" && kind !== "video") return Promise.resolve(null);
    return new Promise((resolve, reject) => {
      const url = URL.createObjectURL(file);
      const node = kind === "image" ? new Image() : document.createElement("video");
      const done = (dims) => { URL.revokeObjectURL(url); resolve(dims); };
      if (kind === "image") node.onload = () => done({ w: node.naturalWidth, h: node.naturalHeight });
      else {
        node.preload = "metadata";
        node.onloadedmetadata = () => done({ w: node.videoWidth, h: node.videoHeight, duration: Math.round(node.duration * 1000) || undefined });
      }
      node.onerror = () => { URL.revokeObjectURL(url); reject(new Error("unreadable")); };
      setTimeout(() => done(null), 5000);
      node.src = url;
    });
  }
  // content made a media event when composed has a file: the file's fields,
  // with content's body as the caption (or the file's name, with none).
  function withFile(content, composed) {
    const m = composed && composed.media;
    if (!m) return content;
    Object.assign(content, { msgtype: m.msgtype, url: m.url, filename: m.filename, info: m.info });
    if (!String(content.body || "").trim()) {
      content.body = m.filename;
      delete content.format;
      delete content.formatted_body;
    }
    return content;
  }
  // What the composer's text becomes: custom emoji picked into it (":name:"
  // to mxc in customs) as images, which makes it HTML; plain text otherwise.
  function composedContent(text, customs) {
    let html = htmlEscape(text), rich = false;
    customs.forEach((mxc, shortcode) => {
      if (!text.includes(shortcode)) return;
      rich = true;
      html = html.split(htmlEscape(shortcode)).join('<img data-mx-emoticon height="32" src="' + htmlEscape(mxc) + '" alt="'
        + htmlEscape(shortcode) + '" title="' + htmlEscape(shortcode) + '">');
    });
    return rich ? { body: text, format: "org.matrix.custom.html", formatted_body: html.replace(/\n/g, "<br>") } : { body: text };
  }

  // -- Matrix rooms and emoji the client lets the page see --

  const mxcImages = new Map();
  function mxcImage(mxc) {
    if (!mxcImages.has(mxc)) mxcImages.set(mxc, widgetHost.download(mxc));
    return mxcImages.get(mxc);
  }
  function mxcAvatar(mxc, name, cls) {
    const node = avatarEl("", name, cls);
    if (mxc) mxcImage(mxc).then((url) => { if (url) node.replaceWith(avatarEl(url, name, cls)); });
    return node;
  }
  async function stateOf(type, stateKey) {
    const cap = "org.matrix.msc2762.receive.state_event:" + type + (stateKey ? "#" + stateKey : "");
    if (!widgetHost.has(cap) && !widgetHost.has("org.matrix.msc2762.receive.state_event:" + type)) return [];
    try { return await widgetHost.readState(type, stateKey === undefined ? undefined : stateKey); } catch (e) { return []; }
  }
  // The user's rooms they may post in, for "Post to": {room_id, name,
  // avatar (mxc), social, bridges: [names], detail, version}.
  // The rooms one may post in, as Haven's RoomPickerModal lists them: joined,
  // not spaces, where one may send messages and, in a profile or group,
  // post at the top level (Haven's canPostAtRoot) rather than only chat:
  // a followed account's profile room is never one. [{room_id, name,
  // avatar, social, bridges: [{name, avatar}], detail}], firstId's room
  // first, then by name.
  const ROOT_POST_KEY = "software.haven.social.root_post";
  async function postableRooms(me, firstId) {
    const rooms = new Map();
    const room = (id) => { if (!rooms.has(id)) rooms.set(id, { room_id: id, name: "", avatar: "", social: false, bridges: [], detail: "", parents: [], owner: "" }); return rooms.get(id); };
    const [creates, members, names, avatars, aliases, levels, bridges, oldBridges, parents, owners] = await Promise.all([
      stateOf("m.room.create", ""), stateOf("m.room.member", me), stateOf("m.room.name", ""), stateOf("m.room.avatar", ""),
      stateOf("m.room.canonical_alias", ""), stateOf("m.room.power_levels", ""), stateOf("m.bridge"), stateOf("uk.half-shot.bridge"),
      stateOf("m.space.parent"), stateOf("org.matrix.msc4501.social.profile_user_id", ""),
    ]);
    const joined = new Set(members.filter((e) => (e.content || {}).membership === "join").map((e) => e.room_id));
    creates.forEach((e) => { const r = room(e.room_id); r.create = e; r.type = (e.content || {}).type || ""; r.social = SOCIAL_ROOM_TYPES.includes(r.type); });
    names.forEach((e) => { room(e.room_id).name = (e.content || {}).name || ""; });
    avatars.forEach((e) => { room(e.room_id).avatar = (e.content || {}).url || ""; });
    aliases.forEach((e) => { room(e.room_id).detail = (e.content || {}).alias || ""; });
    levels.forEach((e) => { room(e.room_id).pl = e.content || {}; });
    bridges.concat(oldBridges).forEach((e) => {
      const p = (e.content || {}).protocol || {};
      const name = p.displayname || p.id;
      const r = room(e.room_id);
      if (name && !r.bridges.some((b) => b.name === name)) r.bridges.push({ name: name, avatar: typeof p.avatar_url === "string" ? p.avatar_url : "" });
    });
    owners.forEach((e) => { const id = (e.content || {}).user_id; if (typeof id === "string") room(e.room_id).owner = id; });
    parents.forEach((e) => { if (e.state_key && Object.keys(e.content || {}).length) room(e.room_id).parents.push(e.state_key); });
    function creators(r) {
      const create = r.create || {};
      const version = String((create.content || {}).room_version || "");
      return /^\d+$/.test(version) && Number(version) >= 12 ? [create.sender].concat((create.content || {}).additional_creators || []) : [];
    }
    function level(r, user) {
      if (creators(r).includes(user)) return Infinity;
      const pl = r.pl || {};
      return pl.users && typeof pl.users[user] === "number" ? pl.users[user] : typeof pl.users_default === "number" ? pl.users_default : 0;
    }
    function rootLevel(r) {
      const pl = r.pl || {};
      if (pl.events && Number.isInteger(pl.events[ROOT_POST_KEY])) return pl.events[ROOT_POST_KEY];
      if (!PROFILE_ROOM_TYPES.includes(r.type)) return -Infinity;
      const owner = (r.create || {}).sender;
      const usersDefault = Number.isInteger(pl.users_default) ? pl.users_default : 0;
      const ownerLevel = owner ? level(r, owner) : 100;
      return ownerLevel > usersDefault ? Math.min(ownerLevel, 100) : 100;
    }
    // A profile room's owner: who it says it is for, else who made it.
    rooms.forEach((r) => { if (!r.owner && PROFILE_ROOM_TYPES.includes(r.type)) r.owner = (r.create || {}).sender || ""; });
    const spaceName = (id) => (rooms.get(id) || {}).name || "";
    return [...rooms.values()].filter((r) => {
      if (!joined.has(r.room_id) || r.type === "m.space") return false;
      const pl = r.pl || {};
      const mine = level(r, me);
      const need = pl.events && typeof pl.events["m.room.message"] === "number" ? pl.events["m.room.message"] : typeof pl.events_default === "number" ? pl.events_default : 0;
      if (mine < need) return false;
      return !r.social || (r.create || {}).sender === me || mine >= rootLevel(r);
    }).map((r) => {
      // As Element's RoomContextDetails: the spaces it is in, else its alias.
      const spaces = r.parents.map(spaceName).filter(Boolean);
      const detail = spaces.length > 2 ? spaces[0] + " and " + (spaces.length - 1) + " others" : spaces.length ? spaces.join(" and ") : r.detail;
      return Object.assign(r, { name: r.name || r.detail || r.room_id, detail: detail });
    }).sort((a, b) => (b.room_id === firstId) - (a.room_id === firstId) || a.name.localeCompare(b.name));
  }
  // One's own profile room among postableRooms' rooms, for a page that
  // has no bridge to ask.
  function ownProfileRoom(rooms, me) {
    return rooms.find((r) => PROFILE_ROOM_TYPES.includes(r.type) && r.owner === me) || null;
  }
  // Image packs in the rooms the client lets the page read, as custom emoji
  // for the pickers: [{name, room: {id, name, avatar (mxc or null)},
  // images: [{shortcode, mxc, label}]}]. The picker groups them by room or
  // space, shown by its avatar, else its name's first letter.
  async function imagePacks() {
    const packs = [], seen = new Set(), roomAvatars = {}, roomNames = {};
    try {
      (await stateOf("m.room.avatar", "")).forEach((e) => {
        const url = e.content && e.content.url;
        if (typeof url === "string" && url.startsWith("mxc://")) roomAvatars[e.room_id] = url;
      });
      (await stateOf("m.room.name", "")).forEach((e) => {
        const name = e.content && e.content.name;
        if (typeof name === "string" && name.trim()) roomNames[e.room_id] = name.trim();
      });
    } catch (e) {} // letters of the packs' names, then
    for (const type of IMAGE_PACK_TYPES) {
      for (const e of await stateOf(type)) {
        const id = e.room_id + "\n" + (e.state_key || "");
        if (seen.has(id)) continue;
        seen.add(id);
        const c = e.content || {};
        const pack = c.pack || {};
        const images = c.images && typeof c.images === "object" ? c.images : {};
        const list = Object.keys(images).filter((name) => {
          const img = images[name];
          const usage = (img && img.usage) || pack.usage;
          return img && typeof img.url === "string" && img.url.startsWith("mxc://") && (!Array.isArray(usage) || usage.includes("emoticon"));
        }).map((name) => ({ shortcode: ":" + name.replace(/^:|:$/g, "") + ":", mxc: images[name].url, label: images[name].body || name }));
        if (list.length) packs.push({ name: pack.display_name || e.state_key || "Custom emoji", room: { id: e.room_id, name: roomNames[e.room_id] || pack.display_name || "Custom emoji", avatar: roomAvatars[e.room_id] || null }, images: list });
      }
    }
    return packs;
  }

  // -- emoji picker --

  // A popup of emoji by group, custom packs first, with a search box and,
  // down its left side, a rail of the groups, as Haven's. o:
  // {anchor, packs (promise, as imagePacks), chosen (keys already sent:
  // shown picked), onPick({key, shortcode?, mxc?}), keepOpen (picks don't
  // close it), onHoverOut}. Returns {node, close}.
  let shownEmojiPicker = null;
  const EMOJI_PICKER_WIDTH = 368;
  function emojiPicker(o) {
    if (shownEmojiPicker) shownEmojiPicker.close();
    const chosen = o.chosen || new Set();
    const search = el("input", { type: "text", class: "emoji-search", placeholder: "Search", autocomplete: "off" });
    const rail = el("div", { class: "emoji-rail" });
    const grid = el("div", { class: "emoji-scroll" });
    const node = el("div", { class: "emoji-picker", role: "dialog", "aria-label": "Emoji" }, [rail, el("div", { class: "emoji-top" }, [search]), grid]);
    let groups = [];
    function pick(item) {
      o.onPick(item.mxc ? { key: item.mxc, shortcode: item.shortcode, mxc: item.mxc } : { key: item.emoji });
      if (!o.keepOpen) close();
    }
    function cell(item) {
      const key = item.mxc || item.emoji;
      const b = el("button", { class: "emoji-cell" + (chosen.has(key) ? " on" : ""), type: "button", title: item.shortcode || item.label, onclick: (e) => { e.stopPropagation(); pick(item); } });
      if (item.mxc) {
        const img = el("img", { alt: item.shortcode });
        mxcImage(item.mxc).then((url) => { if (url) img.src = url; });
        b.appendChild(img);
      } else {
        b.textContent = item.emoji;
      }
      return b;
    }
    function draw() {
      const q = search.value.trim().toLowerCase();
      grid.textContent = "";
      if (q) {
        const found = [];
        groups.forEach((g) => g.sections.forEach((sec) => sec.list.forEach((item) => { if ((item.label + " " + (item.shortcode || "")).toLowerCase().includes(q)) found.push(item); })));
        grid.appendChild(el("div", { class: "emoji-grid" }, found.slice(0, 200).map(cell)));
        if (!found.length) grid.appendChild(el("div", { class: "muted pad-s", text: "No emoji found" }));
        return;
      }
      // A room's packs one after another, each by the room's picture and its name.
      groups.forEach((g) => {
        g.head = null;
        g.sections.forEach((sec) => {
          const head = el("div", { class: "emoji-head" }, [groupMark(g), el("span", { text: sec.name })]);
          if (!g.head) g.head = head;
          grid.appendChild(head);
          grid.appendChild(el("div", { class: "emoji-grid" }, sec.list.map(cell)));
        });
      });
    }
    // A group's picture: its room's avatar, its emoji, or its room's first letter.
    function groupMark(g) {
      if (g.icon) return el("span", { class: "emoji-mark", text: g.icon });
      // As Haven's placeholder avatar: the first letter on the name's colour.
      if (!g.avatar) {
        const letter = el("span", { class: "emoji-mark letter", text: (g.name || "?").trim().slice(0, 1).toUpperCase() || "?" });
        letter.style.background = "var(--" + nameColorClass(g.name || "?") + ")";
        return letter;
      }
      const img = el("img", { class: "emoji-mark", alt: "" });
      mxcImage(g.avatar).then((url) => { if (url) img.src = url; });
      return img;
    }
    function drawRail() {
      rail.textContent = "";
      groups.forEach((g) => {
        g.tab = el("button", { class: "emoji-tab", type: "button", title: g.name, "aria-label": g.name, onclick: (e) => {
          e.stopPropagation();
          if (search.value) { search.value = ""; draw(); }
          if (g.head) grid.scrollTop = g.head.offsetTop - grid.offsetTop;
          mark();
        } }, [groupMark(g)]);
        rail.appendChild(g.tab);
      });
      mark();
    }
    // The rail marks the group at the top of the list.
    function mark() {
      const top = grid.scrollTop + 8;
      let at = groups[0];
      groups.forEach((g) => { if (g.head && g.head.isConnected && g.head.offsetTop - grid.offsetTop <= top) at = g; });
      groups.forEach((g) => { if (g.tab) g.tab.classList.toggle("on", !search.value.trim() && g === at); });
    }
    grid.addEventListener("scroll", mark);
    const builtIn = EMOJI_GROUPS.map((g) => ({ name: g.name, icon: g.icon, sections: [{ name: g.name, list: g.list }] }));
    groups = builtIn;
    drawRail();
    draw();
    Promise.resolve(o.packs).then((packs) => {
      if (!packs || !packs.length || !node.isConnected) return;
      const rooms = new Map();
      packs.forEach((p) => {
        const room = p.room || { id: p.name, name: p.name, avatar: null };
        if (!rooms.has(room.id)) rooms.set(room.id, { name: room.name, avatar: room.avatar, sections: [] });
        rooms.get(room.id).sections.push({ name: p.name, list: p.images.map((i) => ({ mxc: i.mxc, shortcode: i.shortcode, label: i.label })) });
      });
      groups = [...rooms.values()].concat(builtIn);
      drawRail();
      if (!search.value.trim()) draw();
    }).catch(() => {});
    search.addEventListener("input", () => { draw(); grid.scrollTop = 0; mark(); });
    search.addEventListener("click", (e) => e.stopPropagation());
    // Above the button, left-aligned to it, or below it if there's no room.
    const r = o.anchor.getBoundingClientRect();
    const wide = Math.min(EMOJI_PICKER_WIDTH, window.innerWidth - 16);
    node.style.width = wide + "px";
    node.style.left = Math.max(8, Math.min(r.left, window.innerWidth - wide - 8)) + "px";
    if (r.top > 380 || r.top > window.innerHeight - r.bottom) node.style.bottom = (window.innerHeight - r.top + 4) + "px";
    else node.style.top = (r.bottom + 4) + "px";
    function outside(e) { if (!node.contains(e.target) && e.target !== o.anchor && !o.anchor.contains(e.target)) close(); }
    function keys(e) { if (e.key === "Escape") { e.stopPropagation(); close(); } }
    function close() {
      if (!node.isConnected) return;
      node.remove();
      closed();
      document.removeEventListener("pointerdown", outside, true);
      document.removeEventListener("keydown", keys, true);
      if (shownEmojiPicker && shownEmojiPicker.node === node) shownEmojiPicker = null;
      if (o.onClose) o.onClose();
    }
    if (o.onHoverOut) node.addEventListener("pointerleave", (e) => { if (e.pointerType === "mouse") o.onHoverOut(); });
    if (o.onHoverIn) node.addEventListener("pointerenter", (e) => { if (e.pointerType === "mouse") o.onHoverIn(); });
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("keydown", keys, true);
    (document.getElementById("modal-backdrop") || document.body).appendChild(node);
    shownEmojiPicker = { node: node, close: close };
    const closed = popupOpened(close);
    return shownEmojiPicker;
  }

  // -- composer --

  // A dialog for writing a reply or a quote, as Haven's. o: {title,
  // preview (node), previewFirst, placeholder, rows, initial (text), extra
  // (a node under the text), footer (node, before the buttons),
  // sendLabel(text, hasFile) (the send button's title), allowEmpty, packs,
  // attach(file) (uploads a picked file to Matrix, resolving to its mxc,
  // or to null where it isn't for Matrix; without it nothing can be
  // attached), onSend(content) (a promise: resolved closes the dialog,
  // rejected shows its message)}. content carries the file as file, and
  // once in Matrix as media, see withMedia. Returns {open, suspend, resume}.
  function composerModal(o) {
    const customs = new Map();
    let file = null;
    const body = modalBody(o.title, false);
    body.classList.add("composer");
    const text = el("textarea", { class: "composer-text", rows: String(o.rows || 4), "aria-label": o.placeholder });
    if (o.initial) text.value = o.initial;
    const error = errorBox();
    const send = el("button", { class: "composer-send", type: "button" }, [icon("send-solid")]);
    const emoji = iconButton("reaction", "Emoji", (e) => {
      e.stopPropagation();
      emojiPicker({
        anchor: emoji, packs: o.packs, keepOpen: true,
        onPick: (choice) => {
          const insert = choice.shortcode || choice.key;
          if (choice.shortcode) customs.set(choice.shortcode, choice.mxc);
          const at = text.selectionStart == null ? text.value.length : text.selectionStart;
          text.value = text.value.slice(0, at) + insert + text.value.slice(text.selectionEnd == null ? at : text.selectionEnd);
          text.selectionStart = text.selectionEnd = at + insert.length;
          refresh();
        },
      });
    }, "composer-tool");
    // One file, as Matrix events carry: a picture, video or sound.
    const picker = el("input", { type: "file", accept: ATTACH_TYPES.join(","), class: "hidden" });
    const chosen = el("div", { class: "composer-file hidden" });
    function showFile() {
      chosen.replaceChildren();
      chosen.classList.toggle("hidden", !file);
      if (!file) return;
      const thumb = file.type.startsWith("image/") ? el("img", { class: "composer-file-thumb", alt: "", src: URL.createObjectURL(file) })
        : el("span", { class: "composer-file-thumb" }, [icon(file.type.startsWith("video/") ? "video-call" : "attachment")]);
      chosen.appendChild(thumb);
      chosen.appendChild(el("span", { class: "composer-file-name", text: file.name }));
      chosen.appendChild(iconButton("close", "Remove " + file.name, () => { file = null; showFile(); refresh(); }, "composer-file-x"));
    }
    picker.addEventListener("change", () => {
      const f = picker.files[0];
      picker.value = "";
      if (!f) return;
      if (!ATTACH_TYPES.includes(f.type)) { error.show("Attach a picture (PNG, JPEG, GIF, WebP), a video (MP4, WebM) or a sound (MP3, Ogg)."); return; }
      error.hide();
      file = f;
      showFile();
      refresh();
    });
    const attachButton = o.attach ? iconButton("attachment", "Attach a file", () => picker.click(), "composer-tool") : null;
    let busy = false, suspended = false;
    function refresh() {
      const has = !!text.value.trim() || !!file;
      const label = o.sendLabel ? o.sendLabel(text.value, !!file) : "Send";
      send.title = label;
      send.setAttribute("aria-label", label);
      send.disabled = busy || (!has && !o.allowEmpty);
      send.classList.toggle("hidden", !has && !o.allowEmpty);
    }
    function submit() {
      if (send.disabled) return;
      busy = true;
      refresh();
      send.classList.add("busy");
      error.hide();
      const composed = composedContent(text.value.trim(), customs);
      const sending = file;
      Promise.resolve().then(async () => {
        if (sending) {
          // The file itself too, for a network that takes it on its own.
          composed.file = sending;
          const media = await uploadOnce(sending, "matrix", async () => {
            const mxc = await o.attach(sending);
            return mxc ? withMedia(sending, mxc) : null;
          });
          if (media) composed.media = media;
        }
        return o.onSend(composed);
      }).then(() => {
        busy = false;
        closeModal();
      }, (e) => {
        busy = false;
        send.classList.remove("busy");
        refresh();
        // Refused: perhaps for an upload that is gone or used, so not kept.
        if (sending && e && [400, 404, 422].includes(e.status)) uploads.delete(sending);
        const problem = e && e.message ? e.message : String(e);
        error.show(o.failed ? o.failed(problem) : problem);
      });
    }
    send.addEventListener("click", submit);
    text.addEventListener("input", refresh);
    text.addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); submit(); } });
    const tools = el("div", { class: "composer-bar" }, [o.footer || el("span"), el("div", { class: "push composer-tools" }, [attachButton, emoji, send, picker])]);
    const parts = o.previewFirst ? [o.preview, text, chosen] : [text, chosen, o.preview];
    parts.forEach((n) => { if (n) body.appendChild(n); });
    if (o.extra) body.appendChild(o.extra);
    body.appendChild(error);
    body.appendChild(tools);
    refresh();
    function open() {
      suspended = false;
      // Set after: openModal would make it a field's label.
      text.placeholder = "";
      openModal(body, () => { if (!suspended && shownEmojiPicker) shownEmojiPicker.close(); });
      text.placeholder = o.placeholder;
      text.focus();
    }
    return {
      open: open,
      // Steps aside for another dialog (the room picker), then comes back.
      suspend() { suspended = true; },
      resume: open,
      refresh: refresh,
    };
  }

  // The post a reply or quote is about, small, as Haven's RepostPreview.
  // p: {avatar, name, nameHtml, html, media}
  function postPreview(p) {
    const media = (p.media || []).filter((m) => m.type === "image" || m.type === "gifv" || m.type === "video").slice(0, 4);
    return el("div", { class: "embed post-preview" }, [
      el("div", { class: "embed-header" }, [avatarEl(p.avatar, p.name, "sm"), nameNode("span", "name", p.name, p.nameHtml)]),
      setHtml(el("div", { class: "post-content" }), p.html || ""),
      media.length ? el("div", { class: "preview-media" }, media.map((m) => m.type === "image"
        ? el("img", { src: m.url, alt: m.description || "" })
        : el("div", { class: "preview-video" }, [icon("play")]))) : null,
    ]);
  }

  // "Post to": the user's rooms, Social Rooms only until that filter is
  // removed, as Haven's RoomPickerModal. Resolves to the room or null.
  // Haven's Social icon: a speech bubble on a green tile.
  function socialRoomsIcon() {
    const span = el("span", { class: "social-rooms-icon", "aria-hidden": "true" });
    span.innerHTML = '<svg viewBox="0 0 16 16" width="16" height="16"><defs><linearGradient id="social-tile" x1="0" y1="0" x2="1" y2="1">'
      + '<stop offset="0" stop-color="#21a77c"/><stop offset="1" stop-color="#0f6f5c"/></linearGradient></defs>'
      + '<rect width="16" height="16" rx="4" fill="url(#social-tile)"/>'
      + '<path d="M4.6 4.2h6.8a1.2 1.2 0 0 1 1.2 1.2v3.9a1.2 1.2 0 0 1-1.2 1.2H6.7l-1.9 1.7v-1.7h-.2a1.2 1.2 0 0 1-1.2-1.2V5.4a1.2 1.2 0 0 1 1.2-1.2z" fill="#f6f1e3"/>'
      + '<circle cx="6" cy="7.35" r=".7" fill="#0f6f5c"/><circle cx="8" cy="7.35" r=".7" fill="#0f6f5c"/><circle cx="10" cy="7.35" r=".7" fill="#0f6f5c"/></svg>';
    return span;
  }
  // all: every room, without the Social Rooms filter to start with.
  function pickPostRoom(rooms, title, all) {
    return new Promise((resolve) => {
      let social = !all, shown = 20, picked = null;
      const body = modalBody(title || "Post to");
      // Its placeholder set once open: openModal would make it a field's label.
      const input = el("input", { type: "text", class: "room-search", autocomplete: "off", "aria-label": "Search rooms" });
      const chip = el("span", { class: "filter-chip" }, [socialRoomsIcon(), el("span", { text: "Social Rooms" }),
        el("button", { type: "button", class: "chip-x", "aria-label": "Remove Social Rooms filter", onclick: () => { social = false; chip.remove(); fill(); input.focus(); } }, [icon("close")])]);
      const list = el("div", { class: "room-pick-list", role: "listbox" });
      // A bridged network's icon, named in its tooltip, or its name where
      // it has no icon (Haven's BridgeProtocolIcon).
      function bridgeIcon(b) {
        if (!b.avatar) return el("span", { text: b.name });
        const img = el("img", { class: "bridge-icon", alt: b.name, title: b.name });
        mxcImage(b.avatar).then((url) => { if (url) img.src = url; else img.replaceWith(el("span", { text: b.name })); });
        return img;
      }
      function row(r) {
        const detail = r.bridges.length || r.detail ? el("span", { class: "room-pick-detail" }, [
          r.bridges.length ? el("span", { class: "room-pick-bridges" }, r.bridges.map(bridgeIcon)) : null,
          r.detail ? document.createTextNode((r.bridges.length ? " " : "") + r.detail) : null,
        ]) : null;
        return el("button", { type: "button", class: "room-pick", role: "option", onclick: () => { picked = r; closeModal(); } }, [
          mxcAvatar(r.avatar, r.name, ""),
          el("span", { class: "room-pick-name", text: r.name }),
          detail,
        ]);
      }
      function fill() {
        const q = input.value.trim().toLowerCase();
        const found = rooms.filter((r) => (!social || r.social) && (r.name + " " + r.detail).toLowerCase().includes(q));
        list.textContent = "";
        found.slice(0, shown).forEach((r) => list.appendChild(row(r)));
        if (found.length > shown) list.appendChild(el("button", { type: "button", class: "room-pick more", text: "Show " + (found.length - shown) + " more", onclick: () => { shown = found.length; fill(); } }));
        if (!found.length) list.appendChild(el("div", { class: "muted pad-s", text: "No results" }));
      }
      input.addEventListener("input", () => { shown = 20; fill(); });
      list.addEventListener("keydown", (e) => {
        if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
        const items = [...list.querySelectorAll(".room-pick")];
        const at = items.indexOf(document.activeElement);
        const next = items[Math.max(0, Math.min(items.length - 1, at + (e.key === "ArrowDown" ? 1 : -1)))];
        if (next) { e.preventDefault(); next.focus(); }
      });
      input.addEventListener("keydown", (e) => { if (e.key === "ArrowDown") { const first = list.querySelector(".room-pick"); if (first) { e.preventDefault(); first.focus(); } } });
      body.appendChild(el("div", { class: "room-search-box" }, [social ? chip : null, input]));
      body.appendChild(list);
      fill();
      openModal(body, () => resolve(picked));
      input.placeholder = "Search rooms\u2026"; // after: openModal would make it a field's label
      input.focus();
    });
  }

  // A dialog with a message and choices: [{label, primary, run}].
  function choiceModal(title, text, choices) {
    const body = modalBody(title);
    body.appendChild(el("div", { class: "sub", text: text }));
    body.appendChild(modalActions(choices.map((c) => (c.primary ? primaryButton : plainButton)(c.label, () => { closeModal(); if (c.run) c.run(); }))));
    openModal(body);
  }

  // -- the buttons --

  // Like: clicking likes or unlikes. o: {liked, count, onClick}.
  function likeButton(o) {
    const btn = el("button", { class: "post-action" + (o.liked ? " on" : ""), type: "button" }, [icon("thumb-up"), o.count ? el("span", { text: String(o.count) }) : null]);
    const label = o.liked ? "Liked, click to undo" : "Like";
    btn.title = label;
    btn.setAttribute("aria-label", label);
    btn.setAttribute("aria-pressed", o.liked ? "true" : "false");
    btn.addEventListener("click", (e) => { e.stopPropagation(); o.onClick(btn); });
    return btn;
  }
  // React: opens the reaction picker, or closes it. picker: () => emojiPicker's
  // o without its anchor. off: why there's none here instead, shown grayed
  // with that as its tooltip (and said on a tap, for touch screens).
  function reactButton(picker, off) {
    let shown = null;
    const btn = el("button", { class: "post-action" + (picker ? "" : " off"), type: "button", title: picker ? "React" : off, "aria-label": picker ? "React" : "React: " + off,
      "aria-haspopup": picker ? "dialog" : null, "aria-disabled": picker ? null : "true" }, [icon("reaction")]);
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      if (!picker) { toast(off, false); return; }
      if (shown && shown.node.isConnected) { shown.close(); return; }
      shown = emojiPicker(Object.assign({}, picker(), { anchor: btn, onClose: () => { shown = null; } }));
    });
    return btn;
  }
  // The row's buttons, Haven's order, with React last where there's a
  // picker, or grayed where there's reactOff (why not) instead. o: {replies,
  // reposts, quotes, likes, liked, reposted, onReply, onRepost, onQuote,
  // onLike, picker, reactOff}.
  function postButtons(o) {
    const count = (n) => n ? el("span", { text: String(n) }) : null;
    const repostLabel = o.reposted ? "Reposted, click to undo" : "Repost";
    return [
      postAction("reply", "Reply", (e) => o.onReply(e.currentTarget)),
      el("button", { class: "post-action" + (o.reposted ? " on" : ""), type: "button", title: repostLabel, "aria-label": repostLabel, "aria-pressed": o.reposted ? "true" : "false",
        onclick: (e) => { e.stopPropagation(); o.onRepost(e.currentTarget); } }, [icon("restart"), count(o.reposts)]),
      el("button", { class: "post-action", type: "button", title: "Quote", "aria-label": "Quote", onclick: (e) => { e.stopPropagation(); o.onQuote(e.currentTarget); } },
        [el("span", { class: "icon quote-glyph", text: "❝", "aria-hidden": "true" }), count(o.quotes)]),
      likeButton({ liked: o.liked, count: o.likes, onClick: o.onLike }),
      o.picker || o.reactOff ? reactButton(o.picker, o.reactOff) : null,
    ].filter(Boolean).map((b, i) => { if (i === 0 && o.replies) b.appendChild(count(o.replies)); return b; });
  }

  // -- sidebar ----------------------------------------------------------------------------------------------

  const SIDEBAR_MAX = 240, SIDEBAR_MIN = 72, SIDEBAR_NARROW = 120;

  function navItem(iconName, label, active, onclick, extraClass) {
    return el("button", {
      class: "nav-item" + (active ? " active" : "") + (extraClass ? " " + extraClass : ""), type: "button", title: label,
      "aria-current": active ? "page" : null, onclick: onclick,
    }, [icon(iconName), el("span", { class: "label", text: label })]);
  }
  function identityCard(avatar, name, handle, onclick, chevron) {
    return el("button", { class: "identity-card", type: "button", title: handle || name, onclick: onclick || (() => {}) }, [
      avatar,
      el("div", { class: "identity-meta" }, [el("div", { class: "name", text: name }), handle ? el("div", { class: "handle", text: handle }) : null]),
      onclick && handle && chevron !== false ? icon("chevron-down", "chevron") : null,
    ]);
  }

  // The accounts the post buttons can act as, opened from the identity card.
  // o: { text, accounts: [{ avatar, name, handle, current, pick (null: it
  // can't be used here), leave: { label, run } }], add: [{ label, run }] }.
  function accountSwitcher(o) {
    const body = modalBody("Post as");
    body.appendChild(el("div", { class: "sub", text: o.text }));
    const list = el("div", { class: "menu-list" });
    o.accounts.forEach((a) => {
      const row = el("button", { class: "nav-item", type: "button", title: a.handle || a.name, "aria-current": a.current ? "true" : null, onclick: () => { closeModal(); a.pick(); } }, [
        avatarEl(a.avatar, a.name),
        el("div", { class: "identity-meta" }, [el("div", { class: "name", text: a.name }), a.handle ? el("div", { class: "handle", text: a.handle }) : null]),
        a.current ? icon("check") : null,
      ]);
      row.disabled = !a.pick;
      list.appendChild(el("div", { class: "account-row" }, [
        row, a.leave ? small(plainButton(a.leave.label, (e) => { e.currentTarget.disabled = true; a.leave.run(); })) : null,
      ]));
    });
    o.add.forEach((a) => list.appendChild(navItem("plus", a.label, false, () => { closeModal(); a.run(); })));
    body.appendChild(list);
    openModal(body);
  }

  // Names and pictures of the user's own accounts, as last seen, kept in
  // this browser. load(id): asks for one, as {name, handle, avatar}, once
  // for as long as the page is open; changed(): it wasn't what was kept.
  function accountProfiles(storageKey, load, changed) {
    const asked = new Set();
    const held = recall(storageKey);
    return {
      of(id) {
        if (!asked.has(id)) {
          asked.add(id);
          Promise.resolve().then(() => load(id)).then((p) => {
            if (!p || !asked.has(id) || JSON.stringify(held[id]) === JSON.stringify(p)) return;
            held[id] = p;
            remember(storageKey, held);
            changed();
          }).catch(() => {}); // as it was, then
        }
        return held[id] || {};
      },
      drop(id) {
        asked.delete(id);
        delete held[id];
        remember(storageKey, held);
      },
    };
  }

  // Drag-to-resize, as Haven's sidebar: 72 to 240px, icons only below 120.
  function initSidebar(storageKey, collapsedBefore) {
    const shell = document.getElementById("shell");
    const sidebar = document.getElementById("sidebar");
    let width = collapsedBefore ? SIDEBAR_MIN : SIDEBAR_MAX;
    try {
      const saved = parseInt(localStorage.getItem(storageKey), 10);
      if (!isNaN(saved)) width = saved;
    } catch (e) {}
    function apply(w) {
      width = Math.max(SIDEBAR_MIN, Math.min(SIDEBAR_MAX, Math.round(w)));
      sidebar.style.setProperty("--sidebar-width", width + "px");
      shell.classList.toggle("narrow", width < SIDEBAR_NARROW);
      handle.setAttribute("aria-valuenow", String(width));
    }
    function save() { try { localStorage.setItem(storageKey, String(width)); } catch (e) {} }
    const handle = el("div", {
      id: "sidebar-resizer", role: "separator", "aria-orientation": "vertical", "aria-label": "Resize sidebar", tabindex: "0",
      "aria-valuemin": String(SIDEBAR_MIN), "aria-valuemax": String(SIDEBAR_MAX),
    });
    handle.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      handle.setPointerCapture(e.pointerId);
      shell.classList.add("resizing");
      const left = sidebar.getBoundingClientRect().left;
      const move = (ev) => apply(ev.clientX - left);
      const up = () => {
        handle.removeEventListener("pointermove", move);
        handle.removeEventListener("pointerup", up);
        handle.removeEventListener("pointercancel", up);
        shell.classList.remove("resizing");
        save();
      };
      handle.addEventListener("pointermove", move);
      handle.addEventListener("pointerup", up);
      handle.addEventListener("pointercancel", up);
    });
    handle.addEventListener("keydown", (e) => {
      const step = e.key === "ArrowLeft" ? -24 : e.key === "ArrowRight" ? 24 : 0;
      if (!step) return;
      e.preventDefault();
      apply(width + step);
      save();
    });
    sidebar.appendChild(handle);
    apply(width);
  }

  function initFloatingButtons(openMenu) {
    const top = document.getElementById("scroll-top-btn");
    top.appendChild(icon("chevron-up"));
    top.addEventListener("click", () => window.scrollTo({ top: 0, behavior: "smooth" }));
    window.addEventListener("scroll", () => { top.classList.toggle("visible", window.scrollY > 300); });
    const menu = document.getElementById("mobile-menu-btn");
    menu.appendChild(icon("menu"));
    menu.addEventListener("click", openMenu);
    document.addEventListener("keydown", (e) => {
      if (e.key !== "Escape" || !document.getElementById("shell").classList.contains("mobile-menu-open")) return;
      const close = document.querySelector(".menu-close");
      if (close) close.click();
    });
  }
