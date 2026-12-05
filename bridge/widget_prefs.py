"""What the widget keeps on the bridge for its user, so it follows them to
any app or device that opens the page: the list of what they browse
(``GET``/``PUT /widget/api/prefs``, ``syncPrefs`` in ``widget_ui/ui.js``).

The same file in all three bridges. Each keeps one JSON object per Matrix
user, ``{name: value}``, of the names its ``bridge.widget`` allows, in a
store of its own. Last write wins.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import HTTPException, Request

MAX_BYTES = 32 * 1024


def load(raw: str | None) -> dict[str, Any]:
    """What is kept, from how it is stored; nothing if that's unreadable."""
    try:
        found = json.loads(raw) if raw else {}
    except (ValueError, RecursionError):
        return {}
    return found if isinstance(found, dict) else {}


def _no_constant(name: str) -> None:
    raise ValueError(name)


async def change(request: Request, kept: dict[str, Any], names: frozenset[str]) -> str | None:
    """``kept`` with the change the request asks for (``{"name", "value"}``,
    a null value dropping it), as it is to be stored: ``None`` once
    nothing is left."""
    raw = await request.body()
    if len(raw) > MAX_BYTES + 1024:
        raise HTTPException(413, "That's more than the bridge keeps.")
    try:
        body = json.loads(raw, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("name"), str) or "value" not in body:
        raise HTTPException(400, "Send a name and a value.")
    name = body["name"]
    if name not in names:
        raise HTTPException(400, "The bridge doesn't keep that.")
    prefs = {key: value for key, value in kept.items() if key in names and key != name}
    if body["value"] is not None:
        prefs[name] = body["value"]
    if not prefs:
        return None
    stored = json.dumps(prefs, separators=(",", ":"))
    if len(stored.encode()) > MAX_BYTES:
        raise HTTPException(413, "That's more than the bridge keeps.")
    return stored


def answer(kept: dict[str, Any], names: frozenset[str]) -> dict[str, Any]:
    """What ``GET`` gives: only the names still allowed."""
    return {"prefs": {key: value for key, value in kept.items() if key in names}}
