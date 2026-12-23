"""N-417: what is left of a spied stock after the organization's own raids there.

The spy and combat reports stay as they are; the difference is worked out when read. A new spy report starts the
count again. What the city produced or spent since the reading is not known.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from django.utils import timezone

KEYS = ("wood", "wine", "marble", "crystal", "sulfur")


@dataclass
class Looted:
    by: dict = field(default_factory=lambda: dict.fromkeys(KEYS, 0))
    raids: int = 0
    last_at: datetime | None = None

    @property
    def total(self) -> int:
        return sum(self.by.values())


def _game_moment(moment: datetime) -> datetime:
    """combat_date keeps the game's clock (Berlin) marked as the hub's zone: the real moment of the fight."""
    from apps.piracy.flow import GAME_TZ

    return timezone.make_naive(moment, timezone.get_default_timezone()).replace(tzinfo=GAME_TZ)


def fought_at(combat) -> datetime:
    """Never after the report reached the hub."""
    if not combat.combat_date:
        return combat.created_at
    return min(_game_moment(combat.combat_date), combat.created_at)


def read_at(report) -> datetime:
    """When the spies saw the stock: a report can be collected hours later."""
    from apps.diplomacy.inbox import game_time

    return min(game_time(report.date_str) or report.created_at, report.created_at)


def amounts(data) -> dict[str, int]:
    """{wood, wine, marble, crystal, sulfur} of a spy or loot reading (the game calls the crystal "glass" too)."""
    from apps.espionage.api.views import _parse_resources_from_data

    found = _parse_resources_from_data(data if isinstance(data, dict) else {})
    crystal = max(found.get("crystal") or 0, found.get("glass") or 0)
    return {key: max(0, crystal if key == "crystal" else found.get(key) or 0) for key in KEYS}


def looted_since(organization, server_id: str, reports: dict) -> dict[str, Looted]:
    """{city: Looted} of the organization's raids after each stock report, in one query."""
    from apps.combat.models import CombatReport

    if not reports or not organization:
        return {}
    since = {str(city): read_at(report) for city, report in reports.items()}
    result: dict[str, Looted] = {}
    combats = (CombatReport.objects.filter(game_account__account__organization=organization,
                                           game_account__server_id=server_id, target_city_id__in=since,
                                           created_at__gt=min(since.values()), total_loot__gt=0)
               .only("target_city_id", "target_owner_id", "combat_date", "created_at", "loot_json").order_by())
    for combat in combats:
        report = reports[combat.target_city_id]
        if combat.target_owner_id and report.target_owner_id and combat.target_owner_id != report.target_owner_id:
            continue
        moment = fought_at(combat)
        if moment <= since[combat.target_city_id]:
            continue
        found = result.setdefault(combat.target_city_id, Looted())
        for key, amount in amounts(combat.loot_json).items():
            found.by[key] += amount
        found.raids += 1
        found.last_at = max(found.last_at or moment, moment)
    return result


def remaining(data, looted: Looted | None) -> dict[str, int]:
    """The spied stock minus the loot, resource by resource and never below zero."""
    stock = amounts(data)
    return {key: max(0, value - looted.by[key]) for key, value in stock.items()} if looted else stock
