"""What serves the widget over HTTP: the page and its files
(``Page.response``, ``Page.file_response``), the current page for bundled
copies (``add_bundle_routes``), the fonts (``font_response``) and the CORS
those copies need (``WidgetCors``). Apart from the rest of
``bridge.widget_ui`` because it needs the web framework, which making a
bundled copy (``export_bundle``) doesn't.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from . import _FONTS, API_MIN, API_VERSION, LOADER_MIN, Page


def page_response(html: str, policy: str) -> HTMLResponse:
    """``Page.response``: the page, never kept, under ``policy``."""
    return HTMLResponse(html, headers={
        "Cache-Control": "no-store, must-revalidate",
        "Content-Security-Policy": policy,
        "X-Content-Type-Options": "nosniff",
    })


def _file_response(request: Request, files: dict[str, tuple[str, bytes, bytes]], name: str, kept: str) -> Response:
    if name not in files:
        raise HTTPException(404, "Unknown file")
    media_type, content, zipped = files[name]
    headers = {"Cache-Control": kept, "Vary": "Accept-Encoding", "X-Content-Type-Options": "nosniff"}
    if "gzip" in request.headers.get("accept-encoding", ""):
        content = zipped
        headers["Content-Encoding"] = "gzip"
    return Response(content, media_type=media_type, headers=headers)


def add_bundle_routes(router: APIRouter, page: Page, kind: str = "") -> None:
    """Adds to ``router`` the routes a bundled copy's loader
    (``export_bundle``) gets the bridge's current page from, for its users
    of the homeservers its config.json "live" names:
    ``/widget/bundle/manifest.json``, never kept, names the script and
    styles, which are kept for good under their names. Each bridge adds
    these to the router of its other /widget routes. ``in_app``: the page
    runs inside an app's own origin too (``export_bundle``). ``kind`` names the
    bridge in the manifest ("activitypub", "atproto", "nostr"), so a widget
    told this address can check it is a bridge of its own kind."""

    @router.get("/widget/bundle/manifest.json")
    async def widget_bundle_manifest() -> JSONResponse:
        js, css, _ = page.bundled
        return JSONResponse(
            {"bridge": kind, "loader_min": LOADER_MIN, "api": API_VERSION, "api_min": API_MIN,
             "in_app": True, "js": f"/widget/bundle/{js}", "css": f"/widget/bundle/{css}"},
            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
        )

    @router.get("/widget/bundle/{name}")
    async def widget_bundle_file(request: Request, name: str) -> Response:
        return _file_response(request, page.bundled[2], name, "public, max-age=31536000, immutable")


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
    files, call ``/widget/api/*`` and fetch the bridge's current page and
    its fonts (``/widget/bundle/*``, ``/widget/font/*``). Sessions are a
    bearer token the page gets with the user's OpenID token, never a
    cookie, so allowing every origin gives nothing away. Nothing else is
    touched.

    Private Network Access preflights are allowed too: a browser on the
    bridge's own network, where its address resolves to a private one,
    asks before a page from a public origin may call it, and without the
    answer Chromium refuses every request."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app
        self._cors = CORSMiddleware(
            app, allow_origins=["*"], allow_methods=["GET", "POST", "PUT", "DELETE"],
            allow_headers=["Authorization", "Content-Type"], max_age=86400, allow_private_network=True,
        )
        self._files_cors = CORSMiddleware(
            app, allow_origins=["*"], allow_methods=["GET"], max_age=86400, allow_private_network=True,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = str(scope.get("path", "")) if scope["type"] == "http" else ""
        if path.startswith("/widget/api/"):
            await self._cors(scope, receive, send)
        elif path.startswith(("/widget/bundle/", "/widget/font/")):
            await self._files_cors(scope, receive, send)
        else:
            await self._app(scope, receive, send)
