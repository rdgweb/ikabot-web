"""N-440: what the island monitor saw change, kept per island, and how far each is from one's own nearest city.

The notices are grouped in the bell, so the last one alone would hide the other islands: the map lists all of them.
"""
from __future__ import annotations

import math
import re
from datetime import timedelta

from django.utils import timezone

DAY = 24
LONGEST = 30 * DAY                    # hours: how far back the map may look; older rows are dropped
SHIP_SPEED = 60                       # merchant ships and most troops; the map lets it be changed


def coordinates(text) -> tuple[int, int] | None:
    found = re.search(r"(\d{1,3})\s*:\s*(\d{1,3})", str(text or ""))
    return (int(found[1]), int(found[2])) if found else None


def map_url(coords, server_id: str, since=None) -> str:
    """The map with that island open and every change since then listed."""
    spot = coordinates(coords)
    if not spot:
        return ""
    start = f"&since={int(since.timestamp())}" if since else ""
    return f"/intel/map/?changes={spot[0]}:{spot[1]}&world={server_id}{start}"


def record(game_account, coords, text: str) -> None:
    from apps.worldintel.models import IslandChange

    spot = coordinates(coords)
    text = str(text or "").strip()
    if game_account is None or not spot or not text:
        return
    now = timezone.now()
    IslandChange._base_manager.create(game_account=game_account, server_id=game_account.server_id, x=spot[0], y=spot[1],
                                      text=text[:2000], seen_at=now)
    IslandChange._base_manager.filter(game_account=game_account, seen_at__lt=now - timedelta(hours=LONGEST)).delete()


def own_cities(organization, server_id: str) -> list[dict]:
    """Every city of the organization's characters in that world, with its Sea Chart Archive."""
    from apps.accounts.models import GameAccount
    from apps.espionage.services.travel import archive_level
    from apps.game.models import AccountSnapshot
    from apps.jobs.services.eligibility import enabled_game_accounts
    from apps.telegram.services.digests import _snapshot_cities

    accounts = GameAccount._base_manager.filter(enabled_game_accounts(), account__organization=organization,
                                                server_id=server_id)
    out = []
    for cities, player in AccountSnapshot._base_manager.filter(game_account__in=accounts).values_list(
            "cities", "game_account__name"):
        for city in _snapshot_cities(cities):
            try:
                x, y = int(city["x"]), int(city["y"])
            except (KeyError, TypeError, ValueError):
                continue
            out.append({"x": x, "y": y, "city": str(city.get("name") or "?"), "player": player or server_id,
                        "archive": archive_level(city)})
    return out


def nearest(spot, cities) -> dict | None:
    """One's own city closest to an island, and the trip; on the same island the best archive goes."""
    from apps.espionage.services.travel import human, journey_seconds

    if not cities:
        return None
    best = min(cities, key=lambda c: (math.dist(spot, (c["x"], c["y"])), -c["archive"]))
    distance = math.dist(spot, (best["x"], best["y"]))
    seconds = journey_seconds(distance, SHIP_SPEED, best["archive"])
    return {**best, "distance": round(distance, 2), "seconds": seconds, "time": human(seconds)}


def recent(organization, server_id: str, hours: int = DAY) -> list[dict]:
    """One entry per island, the last change first; the same line told by two characters shows once."""
    from apps.worldintel.models import IslandChange

    since = timezone.now() - timedelta(hours=min(max(int(hours), 1), LONGEST))
    islands: dict = {}
    for row in IslandChange._base_manager.filter(game_account__account__organization=organization, server_id=server_id,
                                                 seen_at__gte=since).order_by("-seen_at"):
        entry = islands.setdefault((row.x, row.y), {"x": row.x, "y": row.y, "lines": [],
                                                    "at": timezone.localtime(row.seen_at).strftime("%d/%m %H:%M")})
        entry["lines"] += [line for line in row.text.splitlines() if line and line not in entry["lines"]]
    cities = own_cities(organization, server_id) if islands else []
    return [{**entry, "near": nearest(spot, cities)} for spot, entry in islands.items()]
