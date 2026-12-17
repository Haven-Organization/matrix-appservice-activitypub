"""The look of the room widget: Haven's Social app and Element's controls.

``ui.css``, ``ui.js``, ``icons.js``, ``emoji.js`` and ``fonts/`` are the same files in
matrix-appservice-activitypub, -atproto and -nostr; change them in all
three. Each bridge's own page supplies its accent colors, its screens and
any styles only it needs, and is put together with these by ``build_page``.

This package imports only the standard library, so that a bundled copy can
be made (``export_bundle``) without the bridge's dependencies. What serves
the widget over HTTP is in ``bridge.widget_ui.web``, and is importable from
here too.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import html
import json
import re
import shutil
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from fastapi import Request
    from fastapi.responses import HTMLResponse, Response

_DIR = Path(__file__).parent
_FONTS = {path.name: path for path in (_DIR / "fonts").glob("*.woff2")}

# What the page and the bridge speak (ui.js's WIDGET_API): the bridge
# answers pages from API_MIN up, so an app's bundled copy (export_bundle)
# older than that knows to stop asking.
API_VERSION = 1
API_MIN = 1

# A bundled copy's page/loader.js (export_bundle) says which LOADER_VERSION
# it is, and loads the bridge's current page (add_bundle_routes) only if that
# is at least the bridge's LOADER_MIN. Raise both together when the live
# page no longer runs in what an older copy's index.html and loader give it.
LOADER_VERSION = 1
LOADER_MIN = 1


def build_page(html: str) -> str:
    """``html`` with the shared styles in place of ``/*UI_CSS*/`` and the
    shared helpers in place of ``/*UI_JS*/`` (inside the page's script)."""
    css = (_DIR / "ui.css").read_text(encoding="utf-8")
    js = "".join((_DIR / name).read_text(encoding="utf-8") for name in ("icons.js", "emoji.js", "ui.js"))
    return html.replace("/*UI_CSS*/", css).replace("/*UI_JS*/", js)


# In the page itself, so that it is never drawn in the wrong theme first.
_THEME_JS = """(function () {
  var theme = new URLSearchParams(location.hash.slice(1)).get("theme") || new URLSearchParams(location.search).get("theme") || "";
  var shown = theme.indexOf("dark") !== -1 ? "dark" : theme.indexOf("light") !== -1 ? "light" : "";
  if (shown) document.documentElement.setAttribute("data-theme", shown);
})();"""


# Only the page's own scripts ever run, whatever a post it shows contains.
_POLICY = "; ".join((
    "default-src 'none'",
    "script-src 'self' 'sha256-{theme}'",
    "style-src 'self' 'unsafe-inline'",
    "img-src * data: blob:",
    "media-src * data: blob:",
    "font-src 'self'",
    "connect-src *",
    "worker-src 'self' blob:",
    "base-uri 'none'",
    "form-action 'none'",
)).format(theme=base64.b64encode(hashlib.sha256(_THEME_JS.encode()).digest()).decode())


def _icons() -> dict[str, list[tuple[str, bool]]]:
    """``icons.js``'s icons: name to [(path, evenodd)]."""
    text = (_DIR / "icons.js").read_text(encoding="utf-8")
    return {name: [(d, bool(odd)) for d, odd in re.findall(r'\["([^"]+)"(?:,\s*(1))?\]', body)]
            for name, body in re.findall(r'^\s*"([\w-]+)":\s*\[(.*)\],?\s*$', text, re.MULTILINE)}


def nav_html(items: list[tuple[str, str]]) -> str:
    """The sidebar's sections, (icon, label) each, drawn as the page's
    script draws them (``navItem``) with the first one current. They show
    before the script has loaded, which then draws them anew."""
    icons = _icons()
    out = []
    for i, (name, label) in enumerate(items):
        paths = "".join(f'<path d="{html.escape(d)}"' + (' fill-rule="evenodd" clip-rule="evenodd"' if odd else "") + "></path>"
                        for d, odd in icons.get(name, []))
        out.append(f'<button class="nav-item{" active" if i == 0 else ""}" type="button" title="{html.escape(label)}"'
                   + (' aria-current="page"' if i == 0 else "")
                   + f'><span class="icon"><svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">{paths}</svg></span>'
                   + f'<span class="label">{html.escape(label)}</span></button>')
    return "".join(out)


class Page:
    """A page from ``build_page``, with its styles and script as files of
    their own. Each is named after its content, so a browser keeps it until
    it changes, while the page that names them (a couple of kB) is never
    kept: a client's webview would go on showing it after an update."""

    def __init__(self, html: str, nav: list[tuple[str, str]] = ()) -> None:
        style = re.search(r"<style>\n(.*?)</style>", html, re.DOTALL)
        script = re.search(r"<script>\n(.*?)</script>\s*</body>", html, re.DOTALL)
        if style is None or script is None:
            raise ValueError("The page has no style or no script")
        self._files: dict[str, tuple[str, bytes, bytes]] = {}
        self.css = _add(self._files, "css", "text/css", style.group(1))
        self.js = _add(self._files, "js", "text/javascript", script.group(1))
        if nav:
            html = html.replace('<div id="sidebar-nav"></div>', f'<div id="sidebar-nav">{nav_html(list(nav))}</div>', 1)
            style = re.search(r"<style>\n(.*?)</style>", html, re.DOTALL)
            script = re.search(r"<script>\n(.*?)</script>\s*</body>", html, re.DOTALL)
        self.html = (
            html[: style.start()]
            + f"<script>{_THEME_JS}</script>\n"
            + f'<link rel="preload" as="script" href="/widget/page/{self.js}">\n'
            + f'<link rel="stylesheet" href="/widget/page/{self.css}">'
            + html[style.end() : script.start()]
            + f'<script src="/widget/page/{self.js}"></script>\n</body>'
            + html[script.end() :]
        )

    def response(self) -> HTMLResponse:
        from .web import page_response

        return page_response(self.html, _POLICY)

    def file_response(self, request: Request, name: str) -> Response:
        """One of the page's files. A page from before an update gets the
        file as it is now, which isn't kept under the old name."""
        from .web import _file_response

        kept = "public, max-age=31536000, immutable"
        if name not in self._files:
            kept = "no-store"
            name = {"css": self.css, "js": self.js}.get(name.rpartition(".")[2], "")
        return _file_response(request, self._files, name, kept)

    @cached_property
    def bundled(self) -> tuple[str, str, dict[str, tuple[str, bytes, bytes]]]:
        """The page's script and styles as a bundled copy runs them
        (``BUNDLED`` true, fonts from ``../font/``): the names of the script
        and the styles, and the files. The same whether an app ships them
        (``export_bundle``) or a bundled copy loads them from the bridge
        (``add_bundle_routes``), where ``../font/`` is the bridge's /widget/font/."""
        js = self._files[self.js][1].decode()
        if js.count(_BUNDLED_MARK) != 1:
            raise ValueError("The page's script doesn't say whether it is bundled")
        js = js.replace(_BUNDLED_MARK, "const BUNDLED = true;")
        css = self._files[self.css][1].decode().replace('url("/widget/font/', 'url("../font/')
        files: dict[str, tuple[str, bytes, bytes]] = {}
        return _add(files, "js", "text/javascript", js), _add(files, "css", "text/css", css), files


    @cached_property
    def sealed_css(self) -> tuple[str, bytes]:
        """The bundled styles with the fonts in them, and their name: a
        frame without an origin of its own can't load font files."""
        _, css, files = self.bundled
        text = re.sub(
            r'url\("\.\./font/([^"]+)"\)',
            lambda m: f'url("data:font/woff2;base64,{base64.b64encode(_FONTS[m[1]].read_bytes()).decode()}")',
            files[css][1].decode(),
        )
        made: dict[str, tuple[str, bytes, bytes]] = {}
        name = _add(made, "css", "text/css", text)
        return f"sealed-{name}", made[name][1]


def _add(files: dict[str, tuple[str, bytes, bytes]], kind: str, media_type: str, text: str) -> str:
    """Adds ``text`` to ``files`` under a name made from its content."""
    content = text.encode()
    name = f"{hashlib.sha256(content).hexdigest()[:16]}.{kind}"
    files[name] = (media_type, content, gzip.compress(content, mtime=0))
    return name


# What serves the widget over HTTP (``bridge.widget_ui.web``), which needs
# the web framework: imported only when one of these is first asked for.
_WEB_NAMES = frozenset({"WidgetCors", "add_bundle_routes", "font_response"})


def __getattr__(name: str):
    if name in _WEB_NAMES:
        from . import web

        return getattr(web, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


_BUNDLED_MARK = "const BUNDLED = false; // set by export_bundle"

_CONFIG_EXAMPLE = {
    "bridges": [
        {"url": "https://bridge.example.org", "servers": ["example.org"]},
        {"url": "https://bridge.example.com", "servers": ["example.com"]},
        {"server": "example.net", "servers": ["example.net"]},
    ],
}

_BUNDLE_README = """This is a copy of the {name} bridge's widget for an app to ship with its own
files (made by `python -m bridge.widget_export`).

Open index.html as a widget, with #user=$matrix_user_id (and &theme=...,
&widgetId=... as for the bridge's own /widget). "?" works too, but tells
whoever serves the file who opened it. There are two ways to serve it:

- From an origin of its own, in a frame with allow-same-origin.
- From the app's own origin, with the rest of the app, in a frame sandboxed
  WITHOUT allow-same-origin, or the widget could read the app's storage. Such
  a frame has no storage and can't fetch config.json, so the app gives it
  both. Add &host=<the app's origin>&key=<random, new for each frame> after
  the "#". Each time it loads, the widget posts {{type: "haven.widget.ready",
  key, page}} to the app with a MessagePort, again and again until answered
  ("page" is the same each time). Check that it comes from the frame and has
  the frame's key (a page the frame was taken to wouldn't), and answer the
  first one for each "page" on its port: {{type: "haven.widget.start", config,
  local, session, keys}}, which are config.json parsed and what was kept, each
  an object. Everything else goes over that port too: the widget API's
  messages both ways, and the widget's {{type: "haven.widget.store", area,
  name, value}} for each change, area being "local", "session" or "keys", and
  value null for one removed. Keep "local" (strings, with the user's sign-ins
  in them) and "keys" (CryptoKey pairs, which only IndexedDB can hold) as
  carefully as the app's own session, "session" (strings) until the app is
  closed. For a change that couldn't be kept, post {{type:
  "haven.widget.store_failed", area, name}}, and the widget says so. Put "sealed_only": true in the config.json served there:
  the page then refuses to run outside such a frame, where it would share the
  app's origin (a link to it opened by itself, say). Unanswered, the widget starts
  after {host_s} seconds without config.json, and forgets everything when closed.

It is set up by a config.json beside index.html (see config.example.json).
Without "bridges" there, it never contacts a bridge: it loads everything
straight from the sources, as for anyone without a profile. "bridges" is a
list of {{"url" or "server", "servers", "sign_in"}}: "url" is where a bridge
serves /widget, or "server" a server whose Matrix client well-known lists it
(below), "servers" the homeservers whose users use it ("*" for anyone), and
the first entry naming the user's homeserver is theirs. It signs in straight
away unless "sign_in" is "ask" (kept from before there was a choice: users
who signed in to it then still are). Anyone without a bridge can press Sign
In and choose their own homeserver, if its well-known lists a bridge, or an
address they type (a server, or a bridge's own address), remembered once
signed in and forgotten again if the bridge gives that user no access. (A single "bridge"
entry is read the same way.)

A server lists its bridges in /.well-known/matrix/client, which homeservers
already serve to apps with CORS open, so one address finds all three:
"software.haven.bridges": {{"activitypub": "https://...", "atproto":
"https://...", "nostr": "https://..."}}.

An app with a Back of its own, such as Android's, can step through the page's
screens with it. Two widget API actions, which other clients may refuse:
- from the page, "software.haven.back_state", data {{can_go_back, saved}},
  whenever either changes. "saved" (a string of at most 16384 characters, or
  missing) is for an app that closes the page while it is out of sight: keep
  the last one in memory and nowhere else, as it says what the user looked
  at, and drop it once they leave. The first one has {{can_go_back: false,
  restore: true}} and is answered with {{saved}} if there is one, or {{}}. An
  error, or no answer in 2 seconds, and the page sends no more.
- to the page, "software.haven.back": it goes back one step (closing what is
  open over the page first) and answers {{handled, can_go_back}} at once.
  "handled" false: there was nothing to go back to. Send one at a time.

"live" runs a bridge's current page in this copy instead of the one bundled
here, so fixes reach users between releases of the app. It is a list of
{{"url", "servers"}}: the first entry naming the user's homeserver ("*" isn't
read here) is theirs, and page/loader.js then asks that bridge for its page,
which runs here, on this copy's origin, with this copy's config.json. Anyone
else gets the page bundled here, and so does everyone whenever the bridge
doesn't answer within {manifest_s} seconds, its page can't be loaded, needs a
newer loader than this copy's, or doesn't start within {boot_s} seconds (then
the widget reloads once with the bundled page, for the rest of the session).
If signing in to the bridge then fails, the page asks the bridge whether it
is up: if so, a bridge's page offers the bundled one, still with the bridge;
if not, it offers to go on without the bridge for the session, with the
bundled page, browsing what it can load itself.
Which bridge the page signs in to is still up to "bridges". Only a bridge at
an origin given when the copy was made (--live) can be used, as the page's
Content-Security-Policy allows nothing else: {origins}.{extra}
"""

# page/loader.js in a bundled copy: the bridge's current page for whom
# config.json's "live" says, else the bundled one. A file, as the copy's
# policy runs no inline scripts but the theme's.
_LOADER_JS = """// Starts a bundled copy of the widget (widget_ui.export_bundle): the page a
// bridge serves now, for the users config.json's "live" names it for, so
// fixes reach them between releases of the app; the page bundled beside this
// for everyone else, and whenever the bridge's page can't be had in time.
// Either runs here, on this copy's origin.
(function () {
  "use strict";
  const LOADER_VERSION = /*LOADER_VERSION*/;
  // The bridges "live" may name: the copy's policy allows no others.
  const LIVE_ORIGINS = /*LIVE_ORIGINS*/;
  const BUNDLED_JS = /*BUNDLED_JS*/;
  const BUNDLED_CSS = /*BUNDLED_CSS*/;
  // The same with the fonts in it, for a frame without an origin.
  const SEALED_CSS = /*SEALED_CSS*/;
  const MANIFEST_TIMEOUT_MS = /*MANIFEST_TIMEOUT_MS*/;
  // How long the bridge's styles and script have to load and start.
  const BOOT_TIMEOUT_MS = /*BOOT_TIMEOUT_MS*/;
  // How long the app around a frame without an origin has to answer.
  const HOST_TIMEOUT_MS = /*HOST_TIMEOUT_MS*/;
  const FILE = /^\\/widget\\/bundle\\/[0-9a-f]{16}\\.(js|css)$/;

  // Nothing shows until there are styles, as with a stylesheet in <head>.
  const root = document.documentElement;
  root.style.visibility = "hidden";
  function show() { root.style.removeProperty("visibility"); }

  function addStyles(href, onload, onerror) {
    const link = document.createElement("link");
    link.rel = "stylesheet";
    link.href = href;
    link.onload = onload;
    link.onerror = onerror;
    document.head.appendChild(link);
    return link;
  }
  // The page's script expects the whole page there, as it was at its end.
  function addScript(src, onload, onerror) {
    const add = () => {
      const script = document.createElement("script");
      script.src = src;
      script.onload = onload;
      script.onerror = onerror;
      document.body.appendChild(script);
    };
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", add, { once: true });
    else add();
  }

  const params = new URLSearchParams(location.search);
  new URLSearchParams((location.hash || "").slice(1)).forEach((value, key) => params.set(key, value));

  // In a frame sandboxed without allow-same-origin, the browser keeps
  // nothing for the page, so the app around it does (README.txt).
  const sealed = window.origin === "null";
  let lasting = true; // what is kept is still there after a reload
  function storageOf(kept, changed) {
    const all = new Map(Object.entries(kept || {}).filter(([, value]) => typeof value === "string"));
    return {
      getItem(name) { return all.has(String(name)) ? all.get(String(name)) : null; },
      setItem(name, value) { all.set(String(name), String(value)); changed(String(name), String(value)); },
      removeItem(name) { if (all.delete(String(name))) changed(String(name), null); },
      clear() { [...all.keys()].forEach((name) => this.removeItem(name)); },
      key(i) { return [...all.keys()][i] ?? null; },
      get length() { return all.size; },
    };
  }
  // The app answers on a channel only the two of them have: another page the
  // frame is taken to has the same origin ("null") but never gets one. A
  // channel can be given away once, so each try has its own.
  function askHost() {
    const host = params.get("host") || "", key = params.get("key") || "";
    return new Promise((resolve) => {
      if (!host || !key || window.parent === window) { resolve(null); return; }
      const page = crypto.randomUUID(), ports = [];
      let again = null, late = null;
      const done = (port, start) => {
        clearInterval(again);
        clearTimeout(late);
        ports.forEach((p) => { if (p !== port) { p.onmessage = null; p.close(); } });
        resolve(port ? { port: port, start: start } : null);
      };
      const ready = () => {
        const channel = new MessageChannel();
        ports.push(channel.port1);
        channel.port1.onmessage = (e) => {
          if (e.data && e.data.type === "haven.widget.start") done(channel.port1, e.data);
        };
        window.parent.postMessage({ type: "haven.widget.ready", key: key, page: page }, host, [channel.port2]);
      };
      again = setInterval(ready, 250); // it may not be listening yet
      late = setTimeout(() => done(null), HOST_TIMEOUT_MS);
      try { ready(); } catch (e) { done(null); }
    });
  }
  // The page says so (ui.js).
  function forgets() { window.dispatchEvent(new Event("widget-forgets")); }
  async function unseal() {
    const answer = await askHost();
    const given = answer ? answer.start : {};
    lasting = !!answer;
    // What the page talks to the app with (ui.js toClient, onClient).
    const early = [];
    let listener = null;
    window.__widgetPort = {
      connected: lasting,
      post(message) { if (answer) answer.port.postMessage(message); },
      listen(fn) { listener = fn; early.splice(0).forEach((e) => fn(e)); },
    };
    if (answer) {
      answer.port.onmessage = (e) => {
        if (e.data && e.data.type === "haven.widget.store_failed") forgets();
        else if (listener) listener(e);
        else early.push(e);
      };
    }
    const store = (area) => (name, value) => {
      if (!answer) { forgets(); return; }
      try { answer.port.postMessage({ type: "haven.widget.store", area: area, name: name, value: value }); } catch (e) { forgets(); }
    };
    for (const area of ["local", "session"]) {
      Object.defineProperty(window, area + "Storage", { configurable: true, value: storageOf(given[area], store(area)) });
    }
    const keys = new Map(Object.entries(given.keys || {}));
    window.__widgetKeys = {
      get: async (name) => keys.get(name),
      put: async (name, value) => { keys.set(name, value); store("keys")(name, value); },
      drop: async (name) => { keys.delete(name); store("keys")(name, null); },
    };
    if (given.config && typeof given.config === "object") window.__widgetConfig = given.config;
  }

  // Whether this copy may only run sealed, and isn't: it is on the origin of
  // the app that ships it, and would share the app's storage.
  function misplaced(config) {
    if (sealed) return false;
    if (config && config.sealed_only === true && /^https?:$/.test(location.protocol)) return true;
    try { return window.parent !== window && !!window.parent.document; } catch (e) { return false; }
  }

  let fellBack = false;
  let timer = null;
  function useBundled() {
    if (fellBack) return;
    fellBack = true;
    clearTimeout(timer);
    const after = () => { show(); addScript(BUNDLED_JS); };
    addStyles(sealed ? SEALED_CSS : BUNDLED_CSS, after, after);
  }

  // A bridge's page that failed once isn't tried again this session: the
  // widget reloads to use the bundled one.
  function flagKey(base) { return "widget-bundled-only " + base; }
  function flagged(base) {
    if (!lasting) return true;
    try {
      sessionStorage.setItem("widget-loader", "1");
      sessionStorage.removeItem("widget-loader");
      return sessionStorage.getItem(flagKey(base)) === "1";
    } catch (e) {
      return true; // a failure couldn't be remembered
    }
  }
  function giveUp(base) {
    if (fellBack || window.__widgetBooted) return;
    fellBack = true;
    clearTimeout(timer);
    try { sessionStorage.setItem(flagKey(base), "1"); } catch (e) {}
    location.reload();
  }

  function useLive(base, manifest) {
    // Which bridge's page this is, for its "Use the app's copy".
    window.__widgetLiveBase = base;
    timer = setTimeout(() => giveUp(base), BOOT_TIMEOUT_MS);
    const styles = addStyles(base + manifest.css, () => {
      if (fellBack) return;
      show();
      addScript(base + manifest.js, () => { if (!window.__widgetBooted) giveUp(base); }, () => {
        styles.remove();
        useBundled();
      });
    }, () => {
      styles.remove();
      useBundled();
    });
  }

  // The bridge config.json's "live" names for the user's homeserver, if
  // the copy may use it: the first entry naming it decides.
  function liveBase(config, user) {
    const server = user.startsWith("@") && user.indexOf(":") > 0 ? user.slice(user.indexOf(":") + 1).toLowerCase() : "";
    const entries = config && Array.isArray(config.live) ? config.live : [];
    const entry = server ? entries.find((e) => e && Array.isArray(e.servers)
      && e.servers.some((s) => String(s).toLowerCase() === server)) : null;
    let url = null;
    try { url = new URL(entry.url); } catch (e) {}
    if (!url || url.protocol !== "https:" || !LIVE_ORIGINS.includes(url.origin)) return "";
    return url.origin + url.pathname.replace(/\\/+$/, "");
  }

  function fetchManifest(base) {
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    let stop = null;
    const late = new Promise((resolve, reject) => {
      stop = setTimeout(() => {
        if (controller) controller.abort();
        reject(new Error("timeout"));
      }, MANIFEST_TIMEOUT_MS);
    });
    const asked = fetch(base + "/widget/bundle/manifest.json", {
      cache: "no-cache", credentials: "omit", signal: controller ? controller.signal : undefined,
    }).then((res) => {
      if (!res.ok) throw new Error("HTTP " + res.status);
      return res.json();
    });
    return Promise.race([asked, late]).finally(() => clearTimeout(stop));
  }
  function usable(manifest) {
    return !!manifest && typeof manifest.loader_min === "number" && manifest.loader_min <= LOADER_VERSION
      // One from before pages ran in the app, or read "#", can't here.
      && (manifest.in_app === true || (!sealed && !(location.hash || "").slice(1)))
      && FILE.test(manifest.js) && manifest.js.endsWith(".js")
      && FILE.test(manifest.css) && manifest.css.endsWith(".css");
  }

  const user = params.get("user") || "";
  (sealed ? unseal() : Promise.resolve())
    .then(() => window.__widgetConfig || (lasting ? fetch("config.json", { cache: "no-store" }).then((res) => (res.ok ? res.json() : null)) : null))
    .catch(() => null)
    .then((config) => {
      if (misplaced(config)) {
        document.body.textContent = "Open this from the app it belongs to.";
        show();
        return;
      }
      const base = liveBase(config, user);
      // The user chose to go on without the bridge (the page's "Browse
      // without the bridge"): its page may be what's down.
      let without = false;
      try { without = sessionStorage.getItem("widget-without-bridge " + user) === "1"; } catch (e) {}
      if (!base || without || flagged(base)) {
        useBundled();
        return;
      }
      fetchManifest(base).then((manifest) => {
        if (usable(manifest)) useLive(base, manifest);
        else useBundled();
      }, useBundled);
    });
})();
"""

_MANIFEST_TIMEOUT_MS = 3000
_BOOT_TIMEOUT_MS = 8000
_HOST_TIMEOUT_MS = 10000


def _origin(url: str) -> str:
    """``url`` as the https origin it has to be, for ``export_bundle``'s
    ``live``."""
    parts = urlsplit(url.strip())
    if parts.scheme != "https" or not parts.hostname or parts.path not in ("", "/") or parts.query or parts.fragment \
            or parts.username or parts.password:
        raise ValueError(f"{url!r} isn't an https origin like https://bridge.example.org")
    return f"https://{parts.netloc.lower()}"


def export_bundle(
    page: Page, out: Path, *, name: str, files: dict[str, bytes] | None = None,
    config: dict | None = None, config_notes: str = "", live: list[str] | None = None,
) -> list[str]:
    """Writes ``page`` to the empty folder ``out`` as files an app can
    ship: index.html, the loader that starts it, its script and styles, the
    fonts, and ``files`` (paths the page asks for relative to /widget/,
    e.g. "hls.js"), with config.example.json holding ``config`` (what the
    page uses without a bridge, explained by ``config_notes``). ``live``
    are the bridge origins whose current page the copy may run instead of
    its own (config.json "live"). Returns the paths written."""
    origins = list(dict.fromkeys(_origin(url) for url in live or []))
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise FileExistsError(f"{out} isn't empty")
    js, css, bundled = page.bundled
    written: dict[str, bytes] = {f"page/{js}": bundled[js][1], f"page/{css}": bundled[css][1]}
    sealed_css, content = page.sealed_css
    written[f"page/{sealed_css}"] = content
    loader = _LOADER_JS
    for key, value in (("LOADER_VERSION", LOADER_VERSION), ("LIVE_ORIGINS", origins), ("BUNDLED_JS", f"page/{js}"),
                       ("BUNDLED_CSS", f"page/{css}"), ("MANIFEST_TIMEOUT_MS", _MANIFEST_TIMEOUT_MS),
                       ("SEALED_CSS", f"page/{sealed_css}"), ("BOOT_TIMEOUT_MS", _BOOT_TIMEOUT_MS),
                       ("HOST_TIMEOUT_MS", _HOST_TIMEOUT_MS)):
        loader = loader.replace(f"/*{key}*/", json.dumps(value))
    written["page/loader.js"] = loader.encode()
    # The loader picks the script and styles: the bridge's or these.
    doc = page.html
    for old, new in (
        (f'<link rel="preload" as="script" href="/widget/page/{page.js}">\n'
         f'<link rel="stylesheet" href="/widget/page/{page.css}">', '<script src="page/loader.js"></script>'),
        (f'<script src="/widget/page/{page.js}"></script>\n', ""),
    ):
        if doc.count(old) != 1:
            raise ValueError(f"The page doesn't name its files as expected: {old}")
        doc = doc.replace(old, new)
    doc = re.sub(r'\s*<link rel="icon" href="/widget/icon">', "", doc)
    policy = _POLICY.replace("default-src 'none'", "default-src 'self'")
    for directive in ("script-src 'self'", "style-src 'self'", "font-src 'self'"):
        policy = policy.replace(directive, " ".join([directive, *origins]), 1)
    policy = re.sub(r"font-src [^;]*", r"\g<0> data:", policy, count=1)
    charset = '<meta charset="utf-8">'
    if doc.count(charset) != 1:
        raise ValueError("The page has no charset")
    doc = doc.replace(charset, f'{charset}\n<meta http-equiv="Content-Security-Policy" content="{html.escape(policy)}">', 1)
    if "/widget/" in doc:
        raise ValueError("The page still names a bridge path: " + re.findall(r"/widget/[^\"' ]*", doc)[0])
    written["index.html"] = doc.encode()
    for font in sorted(_FONTS):
        written[f"font/{font}"] = _FONTS[font].read_bytes()
    for path, content in (files or {}).items():
        written[path] = content
    example = {**_CONFIG_EXAMPLE, **(config or {})}
    if origins:
        example["live"] = [{"url": origin, "servers": ["example.org"]} for origin in origins]
    written["config.example.json"] = (json.dumps(example, indent=2) + "\n").encode()
    written["README.txt"] = _BUNDLE_README.format(
        name=name, manifest_s=_MANIFEST_TIMEOUT_MS // 1000, boot_s=_BOOT_TIMEOUT_MS // 1000,
        host_s=_HOST_TIMEOUT_MS // 1000,
        origins=", ".join(origins) if origins else "none were, so this copy always uses its own",
        extra=("\n\n" + config_notes) if config_notes else "",
    ).encode()
    for path, content in written.items():
        target = out / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    shutil.copy(_DIR / "fonts" / "LICENSE", out / "font" / "LICENSE")
    return sorted(written) + ["font/LICENSE"]
