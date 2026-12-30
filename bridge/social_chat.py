"""Haven's mark that keeps a message in a room's chat, out of its posts."""

from __future__ import annotations

# Haven's mark on a message sent in a Profile Room's chat: the sender
# meant to talk there, not to post, so no bridge publishes it.
HAVEN_CHAT_FIELD = "software.haven.social.chat"


def is_chat_message(content: dict) -> bool:
    """Whether a message is marked as chat (``HAVEN_CHAT_FIELD``), never a
    post or a reply on another network."""
    return isinstance(content, dict) and content.get(HAVEN_CHAT_FIELD) is True


def as_chat(content: dict) -> dict:
    """``content``, something the bot itself says (an answer, a warning, a
    welcome), marked as chat: the bot has the power level to post, so an app
    would otherwise show it among the room's posts. A thread message is left
    alone, as it belongs wherever its thread does. Rooms without a chat
    ignore the mark."""
    relates_to = content.get("m.relates_to")
    if isinstance(relates_to, dict) and relates_to.get("rel_type") == "m.thread":
        return content
    return {**content, HAVEN_CHAT_FIELD: True}
