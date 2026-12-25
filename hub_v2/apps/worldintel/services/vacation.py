"""N-428: who is on vacation, from the map. The game refuses the raid and no spy report ever came from one: no target."""
from __future__ import annotations

STATE = "vacation"


def on_vacation(organization, server_id: str, city_ids) -> set[str]:
    """The cities among these whose player was on vacation when the map last saw them."""
    from apps.worldintel.models import WorldDumpCity

    from .shared_map import rows_of

    seen = dict(WorldDumpCity._base_manager.filter(
        rows_of(organization), game_city_id__in=[str(c) for c in city_ids], dump__game_account__server_id=server_id)
        .order_by("dump__captured_at").values_list("game_city_id", "state"))
    return {city for city, state in seen.items() if state == STATE}


def spread(dump, islands: list) -> None:
    """Vacation is the player's, not the city's: an island just read tells it for all their cities on that map, both
    when they leave and when they are back."""
    from apps.worldintel.models import WorldDumpCity

    states = {}
    for island in islands or []:
        for city in island.get("cities") or []:
            if str(city.get("owner_id") or "") not in ("", "0"):
                states[str(city["owner_id"])] = str(city.get("state") or "")
    if not states:
        return
    away = [owner for owner, state in states.items() if state == STATE]
    cities = WorldDumpCity._base_manager.filter(dump=dump)
    if away:
        cities.filter(owner_id__in=away).exclude(state=STATE).update(state=STATE)
    back = cities.filter(owner_id__in=set(states) - set(away), state=STATE)
    for owner in set(back.order_by().values_list("owner_id", flat=True)):
        cities.filter(owner_id=owner, state=STATE).update(state=states[owner])
