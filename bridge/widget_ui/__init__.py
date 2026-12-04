"""The look of the room widget: Haven's Social app and Element's controls.

``ui.css``, ``ui.js``, ``icons.js`` and ``fonts/`` are the same files in
matrix-appservice-activitypub, -atproto and -nostr; change them in all
three. Each bridge's own page supplies its accent colors, its screens and
any styles only it needs, and is put together with these by ``build_page``.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import html
import json
import re
import shutil
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

_DIR = Path(__file__).parent
_FONTS = {path.name: path for path in (_DIR / "fonts").glob("*.woff2")}

# What the page and the bridge speak (ui.js's WIDGET_API): the bridge
# answers pages from API_MIN up, so an app's bundled copy (export_bundle)
# older than that knows to stop asking.
API_VERSION = 1
API_MIN = 1


def build_page(html: str) -> str:
    """``html`` with the shared styles in place of ``/*UI_CSS*/`` and the
    shared helpers in place of ``/*UI_JS*/`` (inside the page's script)."""
    css = (_DIR / "ui.css").read_text(encoding="utf-8")
    js = "".join((_DIR / name).read_text(encoding="utf-8") for name in ("icons.js", "ui.js"))
    return html.replace("/*UI_CSS*/", css).replace("/*UI_JS*/", js)


# In the page itself, so that it is never drawn in the wrong theme first.
_THEME_JS = """(function () {
  var theme = new URLSearchParams(location.search).get("theme") || "";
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
        self.css = self._add("css", "text/css", style.group(1))
        self.js = self._add("js", "text/javascript", script.group(1))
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

    def _add(self, kind: str, media_type: str, text: str) -> str:
        content = text.encode()
        name = f"{hashlib.sha256(content).hexdigest()[:16]}.{kind}"
        self._files[name] = (media_type, content, gzip.compress(content, mtime=0))
        return name

    def response(self) -> HTMLResponse:
        return HTMLResponse(self.html, headers={
            "Cache-Control": "no-store, must-revalidate",
            "Content-Security-Policy": _POLICY,
            "X-Content-Type-Options": "nosniff",
        })

    def file_response(self, request: Request, name: str) -> Response:
        """One of the page's files. A page from before an update gets the
        file as it is now, which isn't kept under the old name."""
        kept = "public, max-age=31536000, immutable"
        if name not in self._files:
            kept = "no-store"
            name = {"css": self.css, "js": self.js}.get(name.rpartition(".")[2], "")
        if name not in self._files:
            raise HTTPException(404, "Unknown file")
        media_type, content, zipped = self._files[name]
        headers = {"Cache-Control": kept, "Vary": "Accept-Encoding", "X-Content-Type-Options": "nosniff"}
        if "gzip" in request.headers.get("accept-encoding", ""):
            content = zipped
            headers["Content-Encoding"] = "gzip"
        return Response(content, media_type=media_type, headers=headers)


def font_response(name: str) -> FileResponse:
    """One of the bundled Inter font files (SIL Open Font License)."""
    path = _FONTS.get(name)
    if path is None:
        raise HTTPException(404, "Unknown font")
    return FileResponse(path, media_type="font/woff2", headers={
        "Cache-Control": "public, max-age=31536000, immutable",
        "Access-Control-Allow-Origin": "*",
    })


class WidgetCors:
    """Lets a copy of the widget an app bundles, loaded from the app's own
    files, call ``/widget/api/*``. Sessions are a bearer token the page
    gets with the user's OpenID token, never a cookie, so allowing every
    origin gives nothing away. Nothing else is touched."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app
        self._cors = CORSMiddleware(
            app, allow_origins=["*"], allow_methods=["GET", "POST", "DELETE"],
            allow_headers=["Authorization", "Content-Type"], max_age=86400,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        api = scope["type"] == "http" and str(scope.get("path", "")).startswith("/widget/api/")
        await (self._cors if api else self._app)(scope, receive, send)


_BUNDLED_MARK = "const BUNDLED = false; // set by export_bundle"

_CONFIG_EXAMPLE = {
    "bridges": [
        {"url": "https://bridge.example.org", "servers": ["example.org"]},
        {"url": "https://bridge.example.com", "servers": ["example.com"]},
        {"url": "https://bridge.example.com", "servers": ["*"], "sign_in": "ask"},
    ],
}

_BUNDLE_README = """This is a copy of the {name} bridge's widget for an app to ship with its own
files (made by `python -m bridge.widget_export`).

Open index.html as a widget, with ?user=$matrix_user_id (and &theme=...,
&widgetId=... as for the bridge's own /widget). Serve it from an origin of its
own: widgets are given allow-same-origin, so on the app's own origin it could
read the app's storage.

It is set up by a config.json beside index.html (see config.example.json).
Without "bridges" there, it never contacts a bridge: it loads everything
straight from the sources, as for anyone without a profile. "bridges" is a
list of {{"url", "servers", "sign_in"}}: "url" is where a bridge serves /widget,
"servers" the homeservers whose users use it ("*" for anyone), and the first
entry naming the user's homeserver is theirs. It signs in straight away
unless "sign_in" is "ask": then it starts without the bridge and offers a
Sign In button, remembered once signed in, and forgotten again if the bridge
gives that user no access. Everyone else goes without. (A single "bridge"
entry is read the same way.){extra}
"""


def export_bundle(
    page: Page, out: Path, *, name: str, files: dict[str, bytes] | None = None,
    config: dict | None = None, config_notes: str = "",
) -> list[str]:
    """Writes ``page`` to the empty folder ``out`` as files an app can
    ship: index.html, its script and styles, the fonts, and ``files``
    (paths the page asks for relative to /widget/, e.g. "hls.js"), with
    config.example.json holding ``config`` (what the page uses without a
    bridge, explained by ``config_notes``). Returns the paths written."""
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise FileExistsError(f"{out} isn't empty")
    js = page._files[page.js][1].decode()
    if js.count(_BUNDLED_MARK) != 1:
        raise ValueError("The page's script doesn't say whether it is bundled")
    js = js.replace(_BUNDLED_MARK, "const BUNDLED = true;")
    css = page._files[page.css][1].decode().replace('url("/widget/font/', 'url("../font/')
    written: dict[str, bytes] = {}
    js_name = f"page/{hashlib.sha256(js.encode()).hexdigest()[:16]}.js"
    css_name = f"page/{hashlib.sha256(css.encode()).hexdigest()[:16]}.css"
    written[js_name] = js.encode()
    written[css_name] = css.encode()
    doc = page.html
    for old, new in ((f"/widget/page/{page.js}", js_name), (f"/widget/page/{page.css}", css_name)):
        if doc.count(old) < 1:
            raise ValueError(f"The page doesn't name {old}")
        doc = doc.replace(old, new)
    doc = re.sub(r'\s*<link rel="icon" href="/widget/icon">', "", doc)
    policy = _POLICY.replace("default-src 'none'", "default-src 'self'")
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
    written["config.example.json"] = (json.dumps(example, indent=2) + "\n").encode()
    written["README.txt"] = _BUNDLE_README.format(name=name, extra=("\n\n" + config_notes) if config_notes else "").encode()
    for path, content in written.items():
        target = out / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    shutil.copy(_DIR / "fonts" / "LICENSE", out / "font" / "LICENSE")
    return sorted(written) + ["font/LICENSE"]
