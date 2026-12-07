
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
      const res = await fetch("config.json", { cache: "no-store" });
      const found = res.ok ? await res.json() : null;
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
    const user = new URLSearchParams(location.search).get("user") || "";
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
    const user = new URLSearchParams(location.search).get("user") || "";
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
    const user = new URLSearchParams(location.search).get("user") || "";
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
    typed.addEventListener("keydown", (e) => { if (e.key === "Enter") submit(); });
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
    forgetChoice(bridge.base, new URLSearchParams(location.search).get("user") || "");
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
    let menu = null;
    const btn = iconButton("overflow-horizontal", title || "More", (e) => { e.stopPropagation(); if (menu) close(); else open(); });
    btn.setAttribute("aria-haspopup", "menu");
    btn.setAttribute("aria-expanded", "false");
    function close() {
      if (!menu) return;
      menu.remove();
      menu = null;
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
      input.addEventListener("keydown", (e) => { if (e.key === "Enter") submit(); });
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

  // An input with its label on the border, as in Element's dialogs.
  function field(label, input) {
    if (!input.id) input.id = "control-" + (++controlIds);
    if (!input.placeholder) input.placeholder = " ";
    return el("div", { class: "field" }, [input, el("label", { for: input.id, text: label })]);
  }
  function searchField(placeholder, onsubmit) {
    const input = el("input", { type: "text", placeholder: placeholder, "aria-label": placeholder });
    if (onsubmit) input.addEventListener("keydown", (e) => { if (e.key === "Enter") onsubmit(); });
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

  let modalReturnFocus = null, modalKeys = null, modalClosed = null;

  // A dialog's body: title, close button, and what's appended after.
  function modalBody(title, wide) {
    return el("div", { class: "modal" + (wide ? " wide" : ""), role: "dialog", "aria-modal": "true", "aria-label": title }, [
      el("div", { class: "modal-head" }, [el("h2", { text: title })]),
      iconButton("close", "Close", closeModal, "modal-close"),
    ]);
  }
  function modalActions(buttons) { return el("div", { class: "row modal-actions" }, buttons); }
  // onclose: called however the dialog is closed.
  function openModal(body, onclose) {
    const returnTo = modalReturnFocus || document.activeElement;
    closeModal();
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
    backdrop.addEventListener("pointerdown", (e) => { if (e.target === backdrop || e.target === backdrop.firstChild) closeModal(); });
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
    document.body.style.overflow = "hidden";
    body.focus();
  }
  function closeModal() {
    const existing = document.getElementById("modal-backdrop");
    if (!existing) return;
    existing.remove();
    document.removeEventListener("keydown", modalKeys);
    document.body.style.overflow = "";
    const returnTo = modalReturnFocus;
    modalReturnFocus = null;
    if (returnTo && returnTo.isConnected && returnTo !== document.body) returnTo.focus();
    const closed = modalClosed;
    modalClosed = null;
    if (closed) closed();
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
        input.addEventListener("keydown", (e) => { if (e.key === "Enter") use(input.value.trim()); });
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
  function sourcePermission(storageKey, title, explanation, declineLabel, onskip, none) {
    const session = {}, closed = new Set(); // closed: the dialog was, without an answer
    let asking = Promise.resolve();
    function saved() { const all = recall(storageKey); return all && typeof all === "object" ? all : {}; }
    function choice(sources) {
      const all = saved();
      const answers = sources.map((s) => s in session ? session[s] : s in all ? all[s] : null);
      return answers.includes(false) ? false : answers.includes(null) ? null : true;
    }
    function choose(sources, allowed) {
      const all = saved();
      sources.forEach((s) => { all[s] = allowed; session[s] = allowed; });
      remember(storageKey, all);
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
          wanted.forEach((s) => { if (!skipped.includes(s)) session[s] = allowed; });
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
  const widgetHost = {
    send: null,
    approved: new Set(),
    wanted: new Set(),
    waiting: [],
    attach(send) { this.send = send; },
    present() { return !!this.send && window.parent !== window; },
    capabilities(own) { return own.concat([...this.wanted].filter((c) => !own.includes(c))); },
    // Whether msg was one of ours, answered here.
    handle(msg) {
      if (msg && msg.api === "toWidget" && msg.action === "supported_api_versions") {
        // The client asks before it answers some requests (read_events among
        // them), and fails on a reply without a list.
        window.parent.postMessage(Object.assign({}, msg, { response: { supported_versions: WIDGET_API_VERSIONS } }), "*");
        return true;
      }
      if (!msg || msg.api !== "toWidget" || msg.action !== "notify_capabilities") return false;
      window.parent.postMessage(Object.assign({}, msg, { response: {} }), "*");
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
    const showHint = () => { hint.textContent = (o.hint || "").split("{name}").join(nameInput.value.trim() || "name"); };
    nameInput.addEventListener("input", showHint);
    showHint();
    const custom = el("div", { class: "cp-custom hidden" }, [field("Name", nameInput), hint]);
    const nameSelect = dropdown([
      { value: "", label: "Use my username" + (prof.handle ? " (" + prof.handle + ")" : "") },
      { value: "custom", label: "Choose another name" },
    ], "", (v) => { custom.classList.toggle("hidden", v !== "custom"); if (v === "custom") nameInput.focus(); }, "Name");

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
        custom_id: nameSelect.value === "custom" ? nameInput.value.trim() : "", room_id: room ? room.room_id : "", sync: sync,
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
      onBack ? el("div", { class: "back-bar" }, [el("button", { type: "button", text: "← Back", onclick: onBack })]) : null,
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
    return el("div", { class: "embed clickable", onclick: (e) => { e.stopPropagation(); q.onclick(); } }, [
      el("div", { class: "embed-header" }, [
        avatarEl(q.avatar, q.name, "sm"),
        el("span", { class: "name", text: q.name }),
        el("span", { class: "handle", text: q.handle }),
        el("span", { class: "handle push", text: timeAgo(q.time) }),
      ]),
      content,
    ]);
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
  // openTitle, relations: [nodes], html, media, counts: [{icon, count,
  // title}], reactions: [{name, url, count}], actions: [nodes], focused,
  // repostedBy: {avatar, name, nameHtml, handle, onclick}, embeds: [nodes],
  // onOpen}
  function postCard(p) {
    const stop = (fn) => fn && ((e) => { e.stopPropagation(); fn(); });
    const who = p.repostedBy || p;
    const whoClick = stop(p.repostedBy ? p.repostedBy.onclick : p.onAuthor);
    const right = el("div", { class: "post-header-right" });
    if (!p.focused && p.time) {
      right.appendChild(p.url
        ? el("a", { class: "time", text: timeAgo(p.time), title: fullDateTime(p.time), href: p.url, target: "_blank", rel: "noopener" })
        : el("span", { class: "time", text: timeAgo(p.time), title: fullDateTime(p.time) }));
    }
    if (p.url) right.appendChild(iconButton("pop-out", p.openTitle || "Open", (e) => { e.stopPropagation(); if (safeLink(p.url)) window.open(p.url, "_blank", "noopener"); }));
    const header = el("div", { class: "post-header" }, [
      avatarEl(who.avatar, who.name, whoClick ? "clickable" : "", whoClick),
      el("div", { class: "post-sender" }, [
        nameNode("span", "name " + nameColorClass(who.handle || who.name) + (whoClick ? " clickable" : ""), who.name, who.nameHtml, whoClick),
        who.handle ? el("span", { class: "handle" + (whoClick ? " clickable" : ""), text: who.handle, title: who.handle, onclick: whoClick }) : null,
      ]),
      right,
    ]);
    const content = setHtml(el("div", { class: "post-content" }), p.html);
    const inner = [].concat(p.relations || [], [content], mediaNodes(p.media), p.embeds || []);
    const children = [header];
    if (p.repostedBy) {
      children.push(relationLine("\u{1F501}", "reposted", p.name, p.nameHtml, "'s post", p.onOpen));
      children.push(el("div", { class: "embed" }, [
        el("div", { class: "embed-header" }, [
          avatarEl(p.avatar, p.name, "sm" + (p.onAuthor ? " clickable" : ""), stop(p.onAuthor)),
          nameNode("span", "name" + (p.onAuthor ? " clickable" : ""), p.name, p.nameHtml, stop(p.onAuthor)),
          p.handle ? el("span", { class: "handle" + (p.onAuthor ? " clickable" : ""), text: p.handle, title: p.handle, onclick: stop(p.onAuthor) }) : null,
        ]),
      ].concat(inner)));
    } else {
      children.push(...inner);
    }
    if (p.focused && p.time) children.push(el("div", { class: "post-time-full", text: fullDateTime(p.time) }));
    if (p.reactions && p.reactions.length) {
      children.push(el("div", { class: "post-reactions" }, p.reactions.map((r) => el("span", { class: "reaction-chip", title: r.name }, [
        r.url ? el("img", { class: "emoji", src: r.url, alt: r.name }) : document.createTextNode(r.name),
        el("span", { text: String(r.count) }),
      ]))));
    }
    children.push(el("div", { class: "post-actions" }, (p.counts || []).map((c) => el("span", { class: "post-action", title: c.title + ": " + (c.count || 0) }, [
      icon(c.icon), c.count ? el("span", { text: String(c.count) }) : null,
    ])).concat(p.actions || [])));
    const card = el("article", { class: "post-card" + (p.focused ? " focused" : "") }, children);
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
  function postActionLink(label, href) {
    return el("a", { class: "post-action on push", text: label, href: href, target: "_blank", rel: "noopener" });
  }
  // Open an imported post in Matrix: an icon-only link, with a green check
  // beside it when it was imported just now. A real link, since the
  // matrix.to click listener (MSC2931 navigate) only handles those.
  function postOpenInMatrix(href, justImported) {
    const open = el("a", { class: "post-action", title: "Open in Matrix", "aria-label": "Open in Matrix", href: href, target: "_blank", rel: "noopener" }, [icon("matrix")]);
    if (!justImported) return open;
    return el("span", { class: "post-action-group" }, [open, el("span", { class: "post-done", title: "Imported", role: "img", "aria-label": "Imported" }, [icon("check-circle-solid")])]);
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
