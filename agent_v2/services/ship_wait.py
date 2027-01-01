"""N-461: one look at the port serves every waiting shipment of the character.

The game is who says there is no ship: a shipment that opens its form and finds none leaves that here, with when the
game's movements list says the next one is back. For a short while the character's other shipments wait without opening
the game. Nothing here ever says that there IS a ship: whoever sends always looks at the game.
"""

from __future__ import annotations

import threading
import time

SEEN_SECONDS = 150          # how long "no ship" seen by one shipment is worth for the others
MIN_WAIT = 60
MAX_WAIT = 30 * 60          # never longer without looking: ships come back in ways the list does not tell

_lock = threading.Lock()
_empty: dict[tuple[str, bool], tuple[float, float]] = {}     # (character, freighters) -> (seen at, next ship at)


def capped(seconds: int) -> int:
    return max(MIN_WAIT, min(MAX_WAIT, int(seconds)))


def saw_none(game_account_id, freighters: bool, wait_seconds: int, *, now: float | None = None) -> None:
    now = time.monotonic() if now is None else now
    if game_account_id:
        with _lock:
            _empty[(str(game_account_id), bool(freighters))] = (now, now + capped(wait_seconds))


def saw_ships(game_account_id, freighters: bool) -> None:
    with _lock:
        _empty.pop((str(game_account_id), bool(freighters)), None)


def wait_for(game_account_id, freighters: bool, *, now: float | None = None) -> tuple[int, int]:
    """(seconds to wait, seconds since it was seen); (0, 0) = go and look at the game."""
    now = time.monotonic() if now is None else now
    with _lock:
        seen = _empty.get((str(game_account_id), bool(freighters)))
        if seen is None:
            return 0, 0
        age = now - seen[0]
        if age >= SEEN_SECONDS:
            _empty.pop((str(game_account_id), bool(freighters)), None)
            return 0, 0
    return capped(seen[1] - now), int(age)
