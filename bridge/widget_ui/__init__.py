"""The look of the room widget: Haven's Social app and Element's controls.

``ui.css``, ``ui.js``, ``icons.js`` and ``fonts/`` are the same files in
matrix-appservice-activitypub, -atproto and -nostr; change them in all
three. Each bridge's own page supplies its accent colors, its screens and
any styles only it needs, and is put together with these by ``build_page``.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import FileResponse

_DIR = Path(__file__).parent
_FONTS = {path.name: path for path in (_DIR / "fonts").glob("*.woff2")}


def build_page(html: str) -> str:
    """``html`` with the shared styles in place of ``/*UI_CSS*/`` and the
    shared helpers in place of ``/*UI_JS*/`` (inside the page's script)."""
    css = (_DIR / "ui.css").read_text(encoding="utf-8")
    js = "".join((_DIR / name).read_text(encoding="utf-8") for name in ("icons.js", "ui.js"))
    return html.replace("/*UI_CSS*/", css).replace("/*UI_JS*/", js)


def font_response(name: str) -> FileResponse:
    """One of the bundled Inter font files (SIL Open Font License)."""
    path = _FONTS.get(name)
    if path is None:
        raise HTTPException(404, "Unknown font")
    return FileResponse(path, media_type="font/woff2", headers={
        "Cache-Control": "public, max-age=31536000, immutable",
        "Access-Control-Allow-Origin": "*",
    })
