"""N-437: when a city gets an action point back, from the trips the last reading of the movements shows.

Measured on 30/12/2026 in six characters: every point spent (22, in 12 cities) had its own trip leaving that city, and
the movement stays listed under the city that sent it until the point is free. A raid still on its way out says when it
arrives, not when it is home, so it gives no time.
"""
from __future__ import annotations

import time
from typing import Any

MARGIN = 90                       # after the trip ends, for the game and the hub's clock


def _own_trips(snapshot: dict[str, Any] | None) -> list[tuple[str, int]]:
    """(city that sent it, when it ends) of the trips whose end is known."""
    movements = (snapshot or {}).get("movements") if isinstance(snapshot, dict) else None
    out = []
    for move in (movements.get("movement_details") if isinstance(movements, dict) else None) or []:
        if not isinstance(move, dict) or not move.get("is_own"):
            continue
        if not (move.get("is_returning") or move.get("mission") in ("transport", "trade")):
            continue
        try:
            ends = int(move.get("event_time") or 0)
        except (TypeError, ValueError):
            continue
        city = str((move.get("origin") or {}).get("cityId") or "")
        if city and ends > 0:
            out.append((city, ends))
    return out


def seconds_to_next_point(snapshot: dict[str, Any] | None, city_ids, now: float | None = None) -> int | None:
    """Seconds until one of those cities has a point again; None when no reading says it."""
    now = time.time() if now is None else now
    wanted = {str(city_id) for city_id in city_ids}
    ends = [end for city, end in _own_trips(snapshot) if city in wanted and end > now]
    return int(min(ends) - now) + MARGIN if ends else None


def give_back_finished(snapshot: dict[str, Any] | None, now: float | None = None) -> None:
    """Trips that ended after the reading already gave their point back: count them in each city, up to its maximum."""
    now = time.time() if now is None else now
    back: dict[str, int] = {}
    for city, end in _own_trips(snapshot):
        if end + MARGIN <= now:
            back[city] = back.get(city, 0) + 1
    for city in (snapshot or {}).get("cities") or [] if back else []:
        extra = back.get(str(city.get("id")), 0) if isinstance(city, dict) else 0
        if not extra or city.get("action_points_current") is None:
            continue
        try:
            city["action_points_current"] = min(int(city.get("action_points_max") or 0), int(city["action_points_current"]) + extra)
        except (TypeError, ValueError):
            continue


def wait_for_point(hub, game_account_id, city_id, fallback: int, *, least: int = 60, most: int = 3600) -> int:
    """How long a job waits for that city's next point: the end of its first trip, or `fallback` when it is not known."""
    try:
        known = seconds_to_next_point(hub.get_snapshot(game_account_id=str(game_account_id)), [city_id]) if game_account_id else None
    except Exception:  # noqa: BLE001 - without the reading the job waits the usual time
        known = None
    return max(least, min(most, known)) if known else fallback
