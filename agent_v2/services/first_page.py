"""N-461: the game's first page, kept for the request that would download it again right away.

Checking the session, taking the security code, and finding the open city all read the same page. It is handed over
once, and only while nothing else was asked from the game in between, so it is never an old page.
"""

from __future__ import annotations

from core import switches


def keep(client, text: str) -> None:
    """Remember the page the client has just read."""
    session = getattr(client, "session", None)
    count = getattr(session, "game_requests", None)
    if switches.on(switches.ONE_PAGE) and isinstance(count, int) and text:
        client._first_page = (count, text)


def take(client) -> str:
    """The page just read ("" when there is none, or when another request came after it)."""
    kept = getattr(client, "_first_page", None)
    if not isinstance(kept, tuple):
        return ""
    client._first_page = None
    count, text = kept
    return text if count == getattr(getattr(client, "session", None), "game_requests", None) else ""


def read(client) -> str:
    """The first page: the one just read, or a new one."""
    return take(client) or client.session.get(client._server_url, timeout=30).text
