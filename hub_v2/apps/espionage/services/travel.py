"""N-172: how long a trip between two islands takes, the way the game counts it.

The game divides distance × a base time by the speed of the slowest unit. The base is the same for troops, warships and
merchant ships, and the same island counts as half a map unit. The Sea Chart Archive of the city that sends makes the
trip shorter, both ways, the more the higher its level and the farther the target; up to the next island it does nothing.

N-379: measured on about 2 700 transports and 12 raids of 27-30/12/2026. The archive's rule is a curve fitted to 16
pairs of level (12-28) and distance (2.8-19.4), at most 1.3% away from any of them. Before, ships had half the base
(their measure had been taken with Poseidon on) and the archive was not counted.
"""
from __future__ import annotations

import math

from .unit_stats import UNIT_STATS

JOURNEY_BASE = 72_000         # seconds × speed per map unit (1 200 s at speed 60)
SAME_ISLAND = 0.5             # map units
ARCHIVE = "marineChartArchive"
LAND_DEFAULT_SPEED = 60


def island_distance(a: tuple[int, int], b: tuple[int, int]) -> float:
    return math.dist(a, b)


def _slowest(unit_ids) -> int | None:
    speeds = [int(UNIT_STATS[int(uid)].get("speed") or 0) for uid in unit_ids if int(uid) in UNIT_STATS]
    speeds = [s for s in speeds if s > 0]
    return min(speeds) if speeds else None


def archive_level(city) -> int:
    """The level of a snapshot city's Sea Chart Archive (0 = none)."""
    levels = [0]
    for building in (city or {}).get("buildings") or []:
        if isinstance(building, dict) and building.get("building") == ARCHIVE:
            try:
                levels.append(int(building.get("level") or 0))
            except (TypeError, ValueError):
                continue
    return max(levels)


def archive_factor(level: int, distance: float) -> float:
    """What is left of the trip with that archive (1 = nothing taken off)."""
    if level <= 0 or distance < 2:
        return 1.0
    return 1 / (1 + 0.02637 * level ** 1.053 * distance / (distance + 20.107))


def journey_seconds(distance: float, speed: int, archive: int = 0) -> int:
    if speed <= 0:
        return 0
    return math.ceil(max(SAME_ISLAND, distance) * JOURNEY_BASE / speed * archive_factor(archive, distance))


def troops_journey(distance: float, unit_ids, archive: int = 0) -> int:
    """Troops go at their slowest unit."""
    return journey_seconds(distance, _slowest(unit_ids) or LAND_DEFAULT_SPEED, archive)


def fleet_journey(distance: float, ship_ids, archive: int = 0) -> int:
    slowest = _slowest(ship_ids)
    return journey_seconds(distance, slowest, archive) if slowest else 0


def human(seconds: int) -> str:
    if seconds <= 0:
        return "?"
    hours, minutes = divmod(round(seconds / 60), 60)
    if not hours:
        return f"{minutes}min"
    return f"{hours}h{minutes:02d}" if minutes else f"{hours}h"
