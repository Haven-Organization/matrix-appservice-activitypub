"""The welcome a user gets in their new Profile Room, worded the same way
by all three bridges (matrix-appservice-activitypub, -atproto, -nostr):
what the room is, then the two ways to use the bridge, the widget and the
bot's commands. Each bridge passes its own names and examples.

Sent as an ordinary ``m.text``, not ``m.notice``: someone's first message
in their brand new room should stand out, not be muted.
"""

from __future__ import annotations

import html
from dataclasses import dataclass


@dataclass(frozen=True)
class Welcome:
    # Where the user arrives: "the fediverse", "Bluesky", "Nostr".
    place: str
    # The network's name in "your ... profile", the widget and the app:
    # "Fediverse", "Bluesky", "Nostr".
    network: str
    # The bot's command prefix, e.g. ";".
    prefix: str
    # What follows the follow and import commands, e.g. "@user@example.org".
    follow_example: str
    import_example: str
    # What the notifications room gets, e.g. "new followers, mentions, likes and reposts".
    notified: str
    # The notifications room's name.
    notifications_name: str
    # What the widget lets you browse and search, e.g. "other fediverse instances".
    browse: str = ""
    # Whether the bridge has a banner command (prefix + "banner mxc://...").
    banner_command: bool = False
    # The user's space: its name and a matrix.to link, if they have one.
    space_name: str = ""
    space_link: str = ""


def welcome_content(w: Welcome) -> dict:
    """The welcome's event content: a plain body and its HTML."""
    p = w.prefix
    intro = (
        f"This room is your {w.network} profile. Anything you post here (that isn't a bot command) is "
        "published as a post, and the room's name, avatar and topic are your display name, avatar and bio."
    )
    notifications = (
        f'I\'ve also invited you to "{w.notifications_name}": I\'ll message you about any {w.notified} there.'
    )
    widget = (
        f"Open the {w.network} widget I've added to this room, or the {w.network} app in Haven. It lets you "
        f"browse and search {w.browse}, follow others, and edit your profile all without any commands."
    )
    commands = [
        (f"{p}follow {w.follow_example}", "follows an account."),
        (f"{p}import {w.import_example}", "brings in a post without following its author."),
    ]
    if w.banner_command:
        commands.append((f"{p}banner mxc://server/mediaid", "sets your profile's banner."))
    commands.append((f"{p}help", "shows everything else I can do."))

    plain = [f"Welcome to {w.place}!", intro, f"- {notifications}"]
    rich = [
        f"<p><strong>Welcome to {html.escape(w.place)}!</strong></p>",
        f"<p>{html.escape(intro)}</p>",
        "<ul>",
        f"<li>{html.escape(notifications)}</li>",
    ]
    if w.space_link:
        plain.append(f"- Your {w.space_name} space ({w.space_link}) keeps this room and every account you follow "
                     "together automatically.")
        # A matrix.to room link renders as a pill showing the room's own
        # name, so "space" has to sit outside the link or it is swallowed.
        rich.append(
            f'<li>Your <a href="{html.escape(w.space_link, quote=True)}">{html.escape(w.space_name)}</a> space '
            "keeps this room and every account you follow together automatically.</li>"
        )
    rich.append("</ul>")
    plain += ["", "Widget", widget, "", "Bot commands", "Some commands to try:"]
    plain += [f'- "{command}" {what}' for command, what in commands]
    rich += [
        "<h4>Widget</h4>",
        f"<p>{html.escape(widget)}</p>",
        "<h4>Bot commands</h4>",
        "<p>Some commands to try:</p><ul>",
    ]
    rich += [f"<li><code>{html.escape(command)}</code> {html.escape(what)}</li>" for command, what in commands]
    rich.append("</ul>")
    return {
        "msgtype": "m.text",
        "body": "\n".join(plain),
        "format": "org.matrix.custom.html",
        "formatted_body": "".join(rich),
    }
