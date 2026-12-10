"""The posted-elsewhere marker: a post its owner made in another network's
app, shown in their Profile Room by a sibling bridge's bot.

Shared by the three sibling bridges. The bot showing such a post puts
``software.haven.posted_elsewhere`` on it: ``{"user_id": <owner's Matrix ID>,
"network": "nostr" | "bluesky" | "fediverse"}``, next to the MSC4144
per-message profile showing it as theirs. This bridge only accepts it (it
never sends one): ``bridge.profile_posts.maybe_distribute_profile_post``
publishes such a post to the fediverse as the owner's own Profile Room post
(``bridge.posts_from_other_apps``), but only when every check in
``posted_elsewhere_by`` holds.

The sender must be one of the sibling bridges' bots, listed by exact Matrix
ID in ``appservice.other_bot_users``: only that appservice can send as its
bot, so nobody else can use the marker. On anyone else's message it does
nothing at all.
"""

from __future__ import annotations

from typing import Any

from bridge.domain_bots import is_own_bot
from bridge.media import OUTBOUND_EVENT_TYPES
from bridge.note_mirroring import PER_MESSAGE_PROFILE_FIELD

FIELD = "software.haven.posted_elsewhere"


def _is_edit(content: dict[str, Any]) -> bool:
    relates = content.get("m.relates_to")
    return "m.new_content" in content or (isinstance(relates, dict) and relates.get("rel_type") == "m.replace")


def posted_elsewhere_by(config: Any, event: dict[str, Any], owner_mxid: str | None) -> bool:
    """Whether ``event`` is a post that ``owner_mxid`` (the owner of the
    Profile Room it was sent in, which the caller looks up) made in another
    app, to be published as theirs. All must hold: the setting is on; it's a
    new message (not state, an edit or a redaction); its sender is listed in
    ``appservice.other_bot_users`` (an exact Matrix ID, never a pattern from
    ``bridge.other_bridge_users``) and isn't this bridge's own bot or ghost;
    and the marker's ``user_id`` and the per-message profile's ``id`` are
    both the owner."""
    if not getattr(config.bridge, "posts_from_other_apps", False):
        return False
    if not isinstance(owner_mxid, str) or not owner_mxid:
        return False
    if event.get("type") not in OUTBOUND_EVENT_TYPES or "state_key" in event:
        return False
    sender = event.get("sender")
    if not isinstance(sender, str) or sender not in (getattr(config.appservice, "other_bot_users", None) or ()):
        return False
    if is_own_bot(sender, config) or sender.startswith(f"@{config.appservice.user_prefix}"):
        return False
    content = event.get("content")
    if not isinstance(content, dict) or _is_edit(content):
        return False
    mark = content.get(FIELD)
    profile = content.get(PER_MESSAGE_PROFILE_FIELD)
    if not isinstance(mark, dict) or not isinstance(profile, dict):
        return False
    user_id = mark.get("user_id")
    return isinstance(user_id, str) and user_id == owner_mxid and profile.get("id") == owner_mxid
