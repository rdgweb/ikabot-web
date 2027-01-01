"""N-461: the city read through the game's short answer, only to compare it with the full page for now.

The game answers "updateGlobalData" with the same data its full page carries, about five times smaller. Before it can
replace the page it has to agree with it in every city, busy, occupied or new; this tells what differs.
"""

from __future__ import annotations

import json
import logging
import random
import time
from typing import Any

from game_client.constants import GAME_AJAX_HEADERS

logger = logging.getLogger(__name__)

# drawings that come and go on the city's picture; nothing reads them
DECORATION = {"walkers", "beachboys", "flyingTrader"}


def read(client, city_id) -> dict[str, Any]:
    """{"city": ..., "header": ...} of the short answer. Reads only."""
    response = client.session.post(
        client._server_url,
        data={"view": "updateGlobalData", "backgroundView": "city", "cityId": str(city_id), "currentCityId": str(city_id),
              "actionRequest": client._action_request, "ajax": "1"},
        headers=GAME_AJAX_HEADERS, timeout=30,
    )
    for item in json.loads(response.text, strict=False):
        if isinstance(item, list) and len(item) > 1 and item[0] == "updateGlobalData" and isinstance(item[1], dict):
            return {"city": item[1].get("backgroundData") or {}, "header": item[1].get("headerData") or {}}
    return {"city": {}, "header": {}}


def _number(value) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return 0.0


def _stock_differs(full: dict, short: dict) -> list[str]:
    """Stocks move between one reading and the other: a few seconds of production is not a difference."""
    out = []
    for key in ("resource", "1", "2", "3", "4", "citizens", "population"):
        a, b = _number(full.get(key)), _number(short.get(key))
        if abs(a - b) > max(25.0, abs(a) * 0.002):
            out.append(f"estoque:{key}")
    return out


def differences(city_id, full: dict[str, Any], short: dict[str, Any]) -> list[str]:
    """What the two readings do not agree on. ``full``: the page's "city" data and the values taken from its text."""
    page, city, header = full["city"], short.get("city") or {}, short.get("header") or {}
    if str(city.get("id") or "") != str(city_id):
        return ["cidade"]
    out = [f"cidade:{key}" for key in sorted((set(page) | set(city)) - DECORATION) if page.get(key) != city.get(key)]
    out += _stock_differs(full["stock"], header.get("currentResources") or {})
    if (full["capacity"] or {}) != (header.get("maxResources") or {}):
        out.append("armazem")
    if (full["market"] or {}) != (header.get("branchOfficeResources") or {}):
        out.append("mercado")
    if int(full["tradegood"] or 0) != int(_number(header.get("producedTradegood"))):
        out.append("bem")
    for name, key in (("producao:madeira", "resourceProduction"), ("producao:bem", "tradegoodProduction")):
        if abs(_number(full[key]) - _number(header.get(key)) * 3600) > 0.2:
            out.append(name)
    if int(full["wine"] or 0) != abs(int(_number(header.get("wineSpendings")))):
        out.append("vinho")
    if int(full["points"] or 0) != int(_number(header.get("maxActionPoints"))):
        out.append("pontos")
    # the page also draws each building; the short answer only has the data behind the drawing
    for position, drawn in (full.get("drawn") or {}).items():
        slots = city.get("position") or []
        slot = slots[position] if position < len(slots) and isinstance(slots[position], dict) else {}
        name = str(slot.get("building") or "")
        if bool(drawn.get("is_busy")) != ("constructionSite" in name) or bool(drawn.get("is_empty")) != ("buildingGround" in name):
            out.append("obras")
            break
    return out


class ShortReadComparison:
    """Reads each city short as well and counts where it agrees with the page. Never changes what the status stores,
    and never stops it: a short answer that fails is itself a result."""

    def __init__(self, client) -> None:
        self.client = client
        self.checked = 0
        self.fields: dict[str, int] = {}
        self.cities: list[str] = []             # names of the cities that differed
        self._short: dict[str, Any] | None = None

    def read(self, city_id) -> None:
        self._short = None
        try:
            self._short = read(self.client, city_id)
        except Exception:  # noqa: BLE001 - counted as a difference in check()
            logger.warning("Short read failed for city %s", city_id, exc_info=True)
        time.sleep(random.uniform(0.5, 1.2))

    def check(self, city_id, full: dict[str, Any]) -> None:
        try:
            found = ["resposta"] if self._short is None else differences(city_id, full, self._short)
        except Exception:  # noqa: BLE001
            logger.warning("Short read not compared for city %s", city_id, exc_info=True)
            found = ["comparacao"]
        self.checked += 1
        for name in found:
            self.fields[name] = self.fields.get(name, 0) + 1
        if found:
            self.cities.append(str((full.get("city") or {}).get("name") or city_id))

    def summary(self) -> dict[str, Any]:
        return {"checked": self.checked, "different": len(self.cities), "fields": self.fields, "cities": self.cities[:20]}
