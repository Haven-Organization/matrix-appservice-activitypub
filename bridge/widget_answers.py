"""What the bot says to a widget that isn't in a room.

The same file in all three bridges. The widget's actions are the commands'
own handlers, which answer in the room. A widget opened on its own has no
room (its ``room_id`` is empty), so what they say then goes back with the
response (``messages``) for the page to show. Said later, by something left
running, it goes to the user's notifications room (``later_room``).
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute


class _Answers:
    def __init__(self) -> None:
        self.user: str | None = None
        self.messages: list[str] = []
        self.answered = False


# Carried by the request's task, and by what it leaves running.
_current: ContextVar[_Answers | None] = ContextVar("widget_answers", default=None)


def asked_by(user: str) -> None:
    """The user of the widget request being answered."""
    answers = _current.get()
    if answers is not None:
        answers.user = user


async def say(room_id: str, message: str, later_room: Callable[[str], Awaitable[str | None]]) -> str | None:
    """The room ``message`` is to be sent to: ``room_id``, if there is one.
    ``None`` if it has been said already, or there is nowhere to."""
    if room_id:
        return room_id
    answers = _current.get()
    if answers is None or answers.user is None:
        return None
    if not answers.answered:
        answers.messages.append(message)
        return None
    return await later_room(answers.user)


class AnsweringRoute(APIRoute):
    """Adds what the bot said without a room to a JSON response."""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handle = super().get_route_handler()

        async def answering(request: Request) -> Response:
            answers = _Answers()
            token = _current.set(answers)
            try:
                response = await handle(request)
            finally:
                answers.answered = True
                _current.reset(token)
            if answers.messages and isinstance(response, JSONResponse):
                body: Any = json.loads(response.body)
                if isinstance(body, dict):
                    headers = {k: v for k, v in response.headers.items() if k not in ("content-length", "content-type")}
                    return JSONResponse({**body, "messages": answers.messages}, status_code=response.status_code, headers=headers)
            return response

        return answering


async def rooms_of(request: Request) -> tuple[str, str]:
    """The rooms a request names, in its query and in its JSON body.

    Whatever content type it gives: the handlers parse the body either way,
    and which of the two rooms counts is up to them."""
    in_body: Any = None
    if request.method == "POST":
        try:
            body = await request.json()
        except ValueError:  # a file, or nothing
            body = None
        if isinstance(body, dict):
            in_body = body.get("room_id")
    if in_body is not None and not isinstance(in_body, str):
        raise HTTPException(400, "room_id must be a string")
    return request.query_params.get("room_id") or "", in_body or ""


async def needs_room(request: Request, paths: frozenset[str]) -> None:
    """Refuses, without a room, what is about one."""
    if request.method == "POST" and request.url.path in paths and not (await rooms_of(request))[1]:
        raise HTTPException(400, "Open the widget in the room this is about.")
