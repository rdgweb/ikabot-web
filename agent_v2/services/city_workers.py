"""N-443: the workers of a city's sawmill and luxury good, read and set the way the production job does it."""
from __future__ import annotations

RESOURCES = ("resource", "tradegood")


class CityWorkers:
    def __init__(self, client, city_id: str):
        from runners.resources import ModifyProductionRunner, change_current_city, fetch_city_context

        change_current_city(client, str(city_id))
        context = fetch_city_context(client, int(city_id))
        self.client, self.city_id, self.island_id = client, str(city_id), context["island_id"]
        kind = str(context.get("tradegood_type") or "").strip()
        self.luxury = kind if kind in ("1", "2", "3", "4") else ""      # the city page does not always say which one it is
        self.screen = ModifyProductionRunner.__new__(ModifyProductionRunner)

    def _where(self, resource: str) -> dict:
        return {"city_id": self.city_id, "island_id": self.island_id, "resource_type": resource,
                "page_type": "resource" if resource == "resource" else self.luxury}

    def read(self, resource: str) -> dict | None:
        """{"current_workers", "max_workers", "citizens"}; None when it cannot be told or the account does not gather it yet."""
        from services.production_views import LuxuryResearchRequired

        if resource == "tradegood" and not self.luxury:
            return None
        try:
            return self.screen._open_view(self.client, **self._where(resource))
        except LuxuryResearchRequired:
            return None

    def set(self, resource: str, workers: int) -> None:
        """The game wants the screen of the resource opened right before: `read` it first."""
        self.screen._set_workers(self.client, workers=max(0, int(workers)), **self._where(resource))
