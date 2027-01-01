from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from math import ceil, floor
from typing import Any, Callable
from urllib.parse import urlencode

from core import switches
from game_client.parsers.html_parser import GamePageParser
from game_client.parsers.numbers import parse_game_int as _num
from services import first_page


RESOURCE_ORDER = ("wood", "wine", "marble", "crystal", "sulfur")

# Capacidade por barco — valores reais Ikariam
TRANSPORT_CAPACITY = 500       # mercante
FREIGHTER_CAPACITY = 50000     # cargueiro


# Goods a trading port loads per minute, by level; index 0 is a city without a port (N-93).
# The ports of a city add up. Checked against 70 cities in production on 12/10/2026
# (levels 18 to 30, one and two ports): the real speed is within 0.5% of this table.
PORT_LOADING_PER_MINUTE = (
    10, 30, 60, 93, 129, 169, 213, 261, 315, 373, 437,
    508, 586, 672, 766, 869, 983, 1108, 1246, 1398, 1565,
    1748, 1950, 2172, 2416, 2685, 2980, 3305, 3663, 4056, 4489,
)


def estimate_port_loading_per_minute(port_levels) -> int:
    """How much a city loads per minute, from the levels of its ports ([] = no port)."""
    top = len(PORT_LOADING_PER_MINUTE) - 1
    total = 0
    for level in port_levels or []:
        level = int(level or 0)
        if level <= 0:
            continue
        if level <= top:
            total += PORT_LOADING_PER_MINUTE[level]
        else:
            # past the measured levels each one adds about 10.7%
            total += int(PORT_LOADING_PER_MINUTE[top] * 1.107 ** (level - top))
    return total or PORT_LOADING_PER_MINUTE[0]


def fetch_free_ships(client) -> dict[str, int] | None:
    """Trade ships free right now, straight from the game: {"transporters", "freighters"}.

    One light request (the header data the game itself polls). None when the answer
    cannot be read; the caller then keeps whatever count it already had.
    """
    response = client.session.get(
        client._server_url,
        params={"view": "updateGlobalData", "ajax": "1"},
        timeout=30,
    )
    try:
        header = json.loads(response.text, strict=False)[0][1]["headerData"]
    except Exception:
        return None
    if not isinstance(header, dict) or "freeTransporters" not in header:
        return None
    return {
        "transporters": max(0, _num(header.get("freeTransporters"), default=0)),
        "freighters": max(0, _num(header.get("freeFreighters"), default=0)),
    }


def account_ship_capacity(base: dict | None) -> tuple[int, int]:
    """N-347: cargo of one merchant ship and one freighter for the account -- the base plus the Workshop's cargo
    levels (+20 and +500 a level), read by 1203/1205 into base_snapshot.unit_improvements."""
    levels = (base or {}).get("unit_improvements") or {}
    merchant = _num((levels.get("201") or {}).get("capacity"), default=0)
    freighter = _num((levels.get("204") or {}).get("capacity"), default=0)
    return TRANSPORT_CAPACITY + 20 * max(0, merchant), FREIGHTER_CAPACITY + 500 * max(0, freighter)


def split_shipment(
    cargo_by_resource: dict[str, int],
    *,
    threshold: int = 30000,
    free_freighters: int = 0,
    freighter_capacity: int = FREIGHTER_CAPACITY,
) -> list[tuple[dict[str, int], bool]]:
    """Decide split de cargo entre cargueiros e mercantes.

    Args:
        cargo_by_resource: {wood: 50000, sulfur: 8000, ...} a despachar
        threshold: cargo mínimo pra alocar 1 cargueiro extra (default 30k)
        free_freighters: cargueiros livres na conta (limita uso)

    Returns:
        Lista de (cargo_dict, use_freighters) — cada item vira 1 spawn ac=2.
        Mantém proporção entre recursos ao distribuir.

    Regras:
      - cargueiros_cheios = total // 50000
      - resto = total % 50000
      - se resto >= threshold: +1 cargueiro (subutilizado mas vale)
      - mercantes só pegam o sobra que não vale 1 cargueiro
      - limita cargueiros a free_freighters; sobra cai pra mercantes
    """
    total = sum(int(v or 0) for v in cargo_by_resource.values())
    if total <= 0:
        return []

    freighter_capacity = max(1, int(freighter_capacity or FREIGHTER_CAPACITY))   # N-347: with the Workshop's cargo
    cargueiros_cheios = total // freighter_capacity
    resto = total % freighter_capacity

    if resto >= threshold:
        cargueiros = cargueiros_cheios + 1
        sobra_mercante = 0
    else:
        cargueiros = cargueiros_cheios
        sobra_mercante = resto

    # Clamp ao disponível
    if free_freighters >= 0 and cargueiros > free_freighters:
        sobra_mercante += (cargueiros - free_freighters) * freighter_capacity
        cargueiros = free_freighters

    splits: list[tuple[dict[str, int], bool]] = []
    # Distribui cargo proporcionalmente pelos recursos pra cada split
    remaining = dict(cargo_by_resource)
    if cargueiros > 0:
        cap_total = cargueiros * freighter_capacity
        cap_used = min(total - sobra_mercante, cap_total)
        chunk = {}
        running = 0
        for key in RESOURCE_ORDER:
            want = int(remaining.get(key, 0) or 0)
            if want <= 0:
                continue
            take = min(want, max(0, cap_used - running))
            if take > 0:
                chunk[key] = take
                remaining[key] = want - take
                running += take
        if chunk:
            splits.append((chunk, True))
    if sobra_mercante > 0:
        chunk = {k: v for k, v in remaining.items() if int(v or 0) > 0}
        if chunk:
            splits.append((chunk, False))
    return splits
RESOURCE_INDEX = {
    "wood": 0,
    "wine": 1,
    "marble": 2,
    "crystal": 3,
    "sulfur": 4,
}
RESOURCE_FORM_KEYS = {
    "wood": "cargo_resource",
    "wine": "cargo_tradegood1",
    "marble": "cargo_tradegood2",
    "crystal": "cargo_tradegood3",
    "sulfur": "cargo_tradegood4",
}
TRANSPORT_MISSION_KEYWORDS = ("transport", "trade", "mercante", "cargueiro")
TRANSPORT_LOADING_KEYWORDS = ("carreg", "loading", "laden", "load")
FREIGHTER_SHIP_KEYS = {"204", "cargueiro", "freighter", "premiumTransporter"}
MERCHANT_SHIP_KEYS = {"201", "mercante", "transporter", "transporters"}
TRANSPORT_CONFIRM_MARGIN_SECONDS = 60
TRANSPORT_LOAD_STEP_BY_PERCENT = {
    100: 5,
    80: 4,
    60: 3,
    40: 2,
    20: 1,
}


def _extract_current_city_id(html: str) -> str | None:
    match = re.search(r'currentCityId\s*[:=]\s*["\']?(\d+)', html)
    return match.group(1) if match else None


def _extract_ajax_pairs(text: str) -> list[list[Any]]:
    try:
        data = json.loads(text)
    except Exception:
        return []
    return data if isinstance(data, list) else []


def _extract_feedbacks(text: str) -> list[dict[str, Any]]:
    feedbacks: list[dict[str, Any]] = []
    for item in _extract_ajax_pairs(text):
        if isinstance(item, list) and len(item) > 1 and item[0] == "provideFeedback":
            payload = item[1]
            if isinstance(payload, list):
                for entry in payload:
                    if isinstance(entry, dict):
                        feedbacks.append(entry)
    return feedbacks


def _extract_update_global(text: str) -> dict[str, Any]:
    for item in _extract_ajax_pairs(text):
        if isinstance(item, list) and len(item) > 1 and item[0] == "updateGlobalData":
            return item[1] if isinstance(item[1], dict) else {}
    return {}


def _fetch_military_movements(client) -> tuple[int, list[dict[str, Any]]]:
    home = first_page.read(client)
    current_city_id = _extract_current_city_id(home)
    if not current_city_id:
        return 0, []
    action_request = GamePageParser().extract_action_request(home) or client._action_request
    response = client.session.post(
        client._server_url,
        params={
            "view": "militaryAdvisor",
            "oldView": "city",
            "oldBackgroundView": "city",
            "backgroundView": "city",
            "currentCityId": current_city_id,
            "actionRequest": action_request,
            "ajax": "1",
        },
        timeout=30,
    )
    try:
        data = json.loads(response.text)
    except Exception:
        return 0, []

    time_now = 0
    movements: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, list) or len(item) < 2:
            continue
        if item[0] == "updateGlobalData" and isinstance(item[1], dict):
            time_now = _num(item[1].get("time"), default=0)
        elif item[0] == "changeView" and isinstance(item[1], list):
            try:
                movements = item[1][2]["viewScriptParams"]["militaryAndFleetMovements"] or []
            except Exception:
                movements = []
    return time_now, movements


def _movement_resource_total(movement: dict[str, Any]) -> int:
    total = 0
    for row in (movement.get("resources") or []):
        if not isinstance(row, dict):
            continue
        total += _num(row.get("amount"), default=0)
    return total


def _movement_fleet_map(movement: dict[str, Any]) -> dict[str, int]:
    fleet: dict[str, int] = {}
    for row in ((movement.get("fleet") or {}).get("ships") or []):
        if not isinstance(row, dict):
            continue
        css = str(row.get("cssClass") or "")
        amount = _num(row.get("amount"), default=0)
        if amount <= 0:
            continue
        key = css[5:] if css.startswith("ship_") else css
        if key:
            fleet[key] = amount
    return fleet


def _movement_matches_transport(movement: dict[str, Any]) -> bool:
    event = movement.get("event") or {}
    mission = str(event.get("missionText") or "").lower()
    if any(token in mission for token in TRANSPORT_MISSION_KEYWORDS):
        return True
    if _movement_resource_total(movement) > 0:
        return True
    fleet = _movement_fleet_map(movement)
    return bool(fleet)


def _movement_matches_ship_kind(movement: dict[str, Any], *, use_freighters: bool | None) -> bool:
    if use_freighters is None:
        return True
    fleet = _movement_fleet_map(movement)
    if not fleet:
        return not use_freighters
    keys = set(fleet.keys())
    if use_freighters:
        return bool(keys & FREIGHTER_SHIP_KEYS)
    return bool(keys & MERCHANT_SHIP_KEYS) or not bool(keys & FREIGHTER_SHIP_KEYS)


def _movement_is_loading_state(movement: dict[str, Any]) -> bool:
    event = movement.get("event") or {}
    mission = str(event.get("missionText") or "").lower()
    return any(token in mission for token in TRANSPORT_LOADING_KEYWORDS)


def _movement_debug_entry(movement: dict[str, Any], *, time_now: int) -> dict[str, Any]:
    event = movement.get("event") or {}
    origin = movement.get("origin") or {}
    target = movement.get("target") or {}
    event_time = _num(movement.get("eventTime"), default=0)
    eta_seconds = max(0, event_time - time_now) if event_time > 0 and time_now > 0 else 0
    return {
        "mission_text": str(event.get("missionText") or ""),
        "is_returning": bool(event.get("isFleetReturning")) or bool(event.get("isReturning")),
        "origin_city_id": str(origin.get("cityId") or ""),
        "origin_city_name": str(origin.get("cityName") or origin.get("name") or ""),
        "target_city_id": str(target.get("cityId") or ""),
        "target_city_name": str(target.get("cityName") or target.get("name") or ""),
        "eta_seconds": eta_seconds,
        "event_time": event_time,
        "resource_total": _movement_resource_total(movement),
        "fleet": _movement_fleet_map(movement),
    }


def _extract_city_background(html: str) -> dict[str, Any]:
    match = re.search(
        r'\["updateBackgroundData",(\{.*?\})\],\["updateTemplateData"',
        html,
        re.S,
    )
    if not match:
        return {}
    try:
        return json.loads(match.group(1))
    except Exception:
        return {}


def _extract_hidden_value(html: str, name: str, default: str = "") -> str:
    match = re.search(
        rf'<input[^>]+type="hidden"[^>]+name="{re.escape(name)}"[^>]+value="([^"]*)"',
        html,
        re.I,
    )
    return match.group(1) if match else default


def _parse_free_transporters(html: str, *, use_freighters: bool = False) -> int:
    key = "freeFreighters" if use_freighters else "freeTransporters"
    match = re.search(r'"{}":\s*"?([\d.]+)"?'.format(key), html)
    if match:
        return _num(match.group(1), default=0)

    menu_match = re.search(
        r'id=\\"js_GlobalMenu_{}\\">(\d+)<'.format(key),
        html,
        re.I,
    )
    if menu_match:
        return _num(menu_match.group(1), default=0)

    if not use_freighters:
        # takeOffer/transport fragments may omit the global menu counters but still
        # expose the slider max for merchant ships as normalTransportersMax.
        max_match = re.search(
            r'name=["\']normalTransportersMax["\'].*?value=["\']([\d.,]+)["\']',
            html,
            re.I | re.S,
        )
        if max_match:
            return _num(max_match.group(1), default=0)
    return 0


def _parse_ship_capacity(html: str, free_transporters: int, *, use_freighters: bool = False) -> int:
    capacity_title = re.search(
        r'title=\\"Capacidade de carga: Barco Mercante: ([\d.,]+), Cargueiro: ([\d.,]+)\\"',
        html,
        re.I,
    )
    if capacity_title:
        merchant_capacity = _num(capacity_title.group(1), default=500)
        freighter_capacity = _num(capacity_title.group(2), default=50000)
        return freighter_capacity if use_freighters else merchant_capacity

    total_capacity_match = re.search(
        r'class=\\"portLoadingIcon js_{}Capacity\\"[^>]*>\+\s*([\d.,]+)<'.format(
            "premiumTransporters" if use_freighters else "transporters"
        ),
        html,
        re.I,
    )
    if total_capacity_match and free_transporters > 0:
        total_capacity = _num(total_capacity_match.group(1), default=0)
        if total_capacity > 0:
            return max(1, int(total_capacity / free_transporters))

    return 50000 if use_freighters else 500


def _normalize_transport_load_percent(raw: Any) -> int:
    value = _num(raw, default=100)
    return value if value in TRANSPORT_LOAD_STEP_BY_PERCENT else 100


def _capacity_step_from_percent(percent: int) -> int:
    return TRANSPORT_LOAD_STEP_BY_PERCENT.get(percent, 5)


def _parse_transport_times(
    html: str,
    total_resources: int,
    *,
    use_freighters: bool = False,
    capacity_percent: int = 100,
) -> dict[str, int]:
    def _flt(pattern: str, fallback: float = 0.0) -> float:
        match = re.search(pattern, html)
        return float(match.group(1)) if match else fallback

    def _int(pattern: str, fallback: int = 0) -> int:
        match = re.search(pattern, html)
        return int(float(match.group(1))) if match else fallback

    transporter_speed = _flt(r"'transporterSpeed': ([\d.]+),", 0.0)
    world_bonus = _flt(r"'worldBonus': ([\d.]+),", 1.0)
    government_bonus = _flt(r"'governmentBonus': ([\d.]+),", 1.0)
    poseidon_effect = _flt(r"'poseidonEffect': ([\d.]+),", 0.0)
    marine_chart_bonus = _flt(r"'marineChartArchiveBonus': ([\d.]+),", 1.0)
    minimum_journey = _int(r"'minimumJourneyDuration': (\d+),", 0)
    distance = _flt(r"'distance': ([\d.]+),", 0.0)
    fleet_journey_time = _int(r"'fleetJourneyTime': (\d+),", 0)
    queue_time_at = _int(r"'queueTime': (\d+),", 0)
    loading_speed = _flt(r"'loadingSpeed': ([\d.]+),", 0.0)

    queue_time = 0 if queue_time_at - time.time() <= 0 else int(queue_time_at - time.time())
    loading_time = int(total_resources / loading_speed) if loading_speed > 0 else 0
    percent = _normalize_transport_load_percent(capacity_percent)
    speed_factor = 1.0 + (-0.835 * percent + 83.5) / 100.0
    fleet_speed = floor(transporter_speed * speed_factor) * world_bonus * government_bonus * (1.0 + poseidon_effect)

    def journey(speed: float) -> int:
        if speed <= 0:
            return minimum_journey
        uncapped = int(ceil(((distance * fleet_journey_time) / speed) * marine_chart_bonus))
        if use_freighters:
            uncapped *= 20
        return max(uncapped, minimum_journey)

    travel_time = journey(fleet_speed)

    return {
        "queue_seconds": queue_time,
        "loading_seconds": loading_time,
        "travel_seconds": travel_time,
        "normal_travel_seconds": journey(fleet_speed / (1.0 + poseidon_effect)),     # N-434: without Poseidon's bonus
        "total_seconds": queue_time + loading_time + travel_time,
    }


def _resource_vector(city_state: dict[str, Any]) -> dict[str, int]:
    available = city_state.get("available_resources") or {}
    return {name: int(available.get(name, 0)) for name in RESOURCE_ORDER}


def is_game_flag_set(value: Any) -> bool:
    """A flag of the game's JSON: absent, 0, "0", "" and false all mean "no"."""
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "null", "none")
    return bool(value)


@dataclass
class CityState:
    city_id: str
    city_name: str
    island_id: str
    available_resources: dict[str, int]
    free_space: dict[str, int]
    port_positions: list[int]
    # N-75: the port is under an enemy blockade right now (no trade ship gets in or out)
    harbour_occupied: bool = False
    port_controller: str = ""


class PortBlockedError(RuntimeError):
    """A transport cannot start: the port of the origin and/or the destination is blockaded.

    Raised before anything is submitted, so no ship or resource is committed.
    """

    def __init__(self, blocked: list[CityState]):
        self.blocked = list(blocked)
        names = ", ".join(
            f"{state.city_name}" + (f" (bloqueado por {state.port_controller})" if state.port_controller else "")
            for state in self.blocked
        )
        super().__init__(f"porto bloqueado em {names}")


@dataclass
class TransportPlan:
    transport_url: str
    action_request: str
    ship_capacity: int
    effective_ship_capacity: int
    capacity_percent: int
    capacity_step: int
    free_transporters: int
    total_requested: int
    total_dispatched: int
    requested: dict[str, int]
    dispatched: dict[str, int]
    remaining: dict[str, int]
    eta: dict[str, int]
    origin: CityState
    destination: CityState


def fetch_city_state(client, city_id: int | str) -> CityState:
    city_id = str(city_id)
    html = client.session.get(
        client._server_url,
        params={"view": "city", "cityId": city_id},
        timeout=30,
    ).text
    background = _extract_city_background(html)
    current_match = re.search(r'"currentResources"\s*:\s*(\{.*?\})\s*,\s*"maxResources"', html, re.S)
    max_match = re.search(r'"maxResources"\s*:\s*(\{.*?\})\s*,\s*"maxResourcesWithModifier"', html, re.S)
    current = {}
    max_resources = {}
    if current_match:
        try:
            current = json.loads(current_match.group(1))
        except Exception:
            current = {}
    if max_match:
        try:
            max_resources = json.loads(max_match.group(1))
        except Exception:
            max_resources = {}

    available = {
        "wood": _num(current.get("resource")),
        "wine": _num(current.get("1")),
        "marble": _num(current.get("2")),
        "crystal": _num(current.get("3")),
        "sulfur": _num(current.get("4")),
    }
    free_space = {
        "wood": max(0, _num(max_resources.get("resource")) - available["wood"]),
        "wine": max(0, _num(max_resources.get("1")) - available["wine"]),
        "marble": max(0, _num(max_resources.get("2")) - available["marble"]),
        "crystal": max(0, _num(max_resources.get("3")) - available["crystal"]),
        "sulfur": max(0, _num(max_resources.get("4")) - available["sulfur"]),
    }

    ports: list[int] = []
    for idx, building in enumerate(background.get("position") or []):
        if isinstance(building, dict) and str(building.get("building") or "").strip().lower() == "port":
            ports.append(idx)

    return CityState(
        city_id=city_id,
        city_name=str(background.get("name") or city_id),
        island_id=str(background.get("islandId") or ""),
        available_resources=available,
        free_space=free_space,
        port_positions=ports or [1],
        harbour_occupied=is_game_flag_set(background.get("harbourOccupied")),
        port_controller=str(background.get("portControllerName") or "").strip(),
    )


def _code_after_change(response, city_id: str) -> str:
    """N-461: the new security code, when the answer to the change brings it and shows the city asked for; "" = read the
    page, as before."""
    text = str(getattr(response, "text", "") or "")
    for item in _extract_ajax_pairs(text):
        if isinstance(item, list) and len(item) > 1 and item[0] == "updateGlobalData" and isinstance(item[1], dict):
            shown = item[1].get("backgroundData")
            code = str(item[1].get("actionRequest") or "")
            if isinstance(shown, dict) and str(shown.get("id") or "") == city_id and re.fullmatch(r"[a-f0-9]{32}", code):
                return code
    return ""


def change_current_city(client, city_id: int | str) -> str:
    city_id = str(city_id)
    parser = GamePageParser()
    home = first_page.read(client)
    open_city_id = _extract_current_city_id(home)
    current_city_id = open_city_id or city_id
    action_request = parser.extract_action_request(home) or client._action_request
    if (switches.on(switches.ONE_PAGE) and open_city_id == city_id
            and str(_extract_city_background(home).get("id") or "") == city_id):
        client._action_request = action_request       # N-461: the game already has this city open, and shows it
        return action_request
    changed = client.session.post(
        client._server_url,
        data={
            "action": "header",
            "function": "changeCurrentCity",
            "actionRequest": action_request,
            "oldView": "city",
            "cityId": city_id,
            "backgroundView": "city",
            "currentCityId": current_city_id,
            "ajax": "1",
        },
        timeout=30,
    )
    refreshed = _code_after_change(changed, city_id) if switches.on(switches.ONE_PAGE) else ""
    if not refreshed:
        root = client.session.get(client._server_url, timeout=30).text
        refreshed = parser.extract_action_request(root) or action_request
    client._action_request = refreshed
    return refreshed


def open_city(client, city_id: int | str) -> bool:
    """Opens the city in the session and looks which one the game has open: orders without a form of their own leave from
    that one, whatever city the request names."""
    change_current_city(client, city_id)
    return _extract_current_city_id(client.session.get(client._server_url, timeout=30).text) == str(city_id)


def prepare_transport(
    client,
    *,
    from_city_id: int | str,
    to_city_id: int | str,
    requested: dict[str, int],
    use_freighters: bool = False,
    capacity_percent: int = 100,
    held_ships: int | Callable[[int], int] = 0,
    max_ships: int = 0,
) -> TransportPlan:
    from_city_id = str(from_city_id)
    to_city_id = str(to_city_id)
    requested_clean = {name: max(0, int(requested.get(name, 0) or 0)) for name in RESOURCE_ORDER}
    total_requested = sum(requested_clean.values())
    if total_requested <= 0:
        raise ValueError("No resources requested")

    change_current_city(client, from_city_id)

    origin = fetch_city_state(client, from_city_id)
    destination = fetch_city_state(client, to_city_id)
    # N-75: the snapshot a plan was made from can be old; this is the state right now
    blocked = [state for state in (origin, destination) if state.harbour_occupied]
    if blocked:
        raise PortBlockedError(blocked)
    port_position = origin.port_positions[0]
    query = {
        "view": "transport",
        "destinationCityId": to_city_id,
        "cityId": from_city_id,
        "position": str(port_position),
        "backgroundView": "city",
        "currentCityId": from_city_id,
    }
    transport_url = f"{client._server_url}?{urlencode(query)}"
    transport_html = client.session.get(transport_url, timeout=30).text

    parser = GamePageParser()
    action_request = parser.extract_action_request(transport_html) or client._action_request
    free_transporters = _parse_free_transporters(transport_html, use_freighters=use_freighters)
    ship_capacity = _parse_ship_capacity(
        transport_html,
        free_transporters,
        use_freighters=use_freighters,
    )
    # N-378: merchant ships kept for raids stay in port; a raid's loot shipping takes at most its own ships
    if not use_freighters and callable(held_ships):
        held_ships = held_ships(free_transporters)
    if not use_freighters and held_ships > 0:
        free_transporters = max(0, free_transporters - int(held_ships))
    if max_ships > 0:
        free_transporters = min(free_transporters, int(max_ships))
    normalized_capacity_percent = _normalize_transport_load_percent(capacity_percent)
    capacity_step = _capacity_step_from_percent(normalized_capacity_percent)
    effective_ship_capacity = max(1, int(ship_capacity * normalized_capacity_percent / 100))
    immediate_capacity = max(0, free_transporters * effective_ship_capacity)

    dispatched: dict[str, int] = {}
    remaining: dict[str, int] = {}
    capacity_left = immediate_capacity
    for name in RESOURCE_ORDER:
        wanted = requested_clean[name]
        possible = min(
            wanted,
            origin.available_resources[name],
            destination.free_space[name],
            capacity_left,
        )
        dispatched[name] = max(0, possible)
        remaining[name] = max(0, wanted - dispatched[name])
        capacity_left -= dispatched[name]

    total_dispatched = sum(dispatched.values())
    eta = _parse_transport_times(
        transport_html,
        max(1, total_dispatched or total_requested),
        use_freighters=use_freighters,
        capacity_percent=normalized_capacity_percent,
    )
    return TransportPlan(
        transport_url=transport_url,
        action_request=action_request,
        ship_capacity=ship_capacity,
        effective_ship_capacity=effective_ship_capacity,
        capacity_percent=normalized_capacity_percent,
        capacity_step=capacity_step,
        free_transporters=free_transporters,
        total_requested=total_requested,
        total_dispatched=total_dispatched,
        requested=requested_clean,
        dispatched=dispatched,
        remaining=remaining,
        eta=eta,
        origin=origin,
        destination=destination,
    )


def submit_transport(client, plan: TransportPlan, *, use_freighters: bool = False) -> dict[str, Any]:
    if plan.total_dispatched <= 0:
        return {"ok": False, "reason": "nothing_dispatchable", "feedbacks": []}

    payload = {
        "action": "transportOperations",
        "function": "loadTransportersWithFreight",
        "destinationCityId": plan.destination.city_id,
        "islandId": plan.destination.island_id,
        "oldView": "",
        "position": "",
        "avatar2Name": "",
        "city2Name": "",
        "type": "",
        "activeTab": "",
        "transportDisplayPrice": "0",
        "capacity": str(plan.capacity_step),
        "max_capacity": str(plan.capacity_step),
        "actionRequest": plan.action_request,
        "ajax": "1",
        "backgroundView": "city",
        "currentCityId": plan.origin.city_id,
    }
    if use_freighters:
        payload["usedFreightersShips"] = str(int(ceil(plan.total_dispatched / max(1, plan.effective_ship_capacity))))
    else:
        payload["transporters"] = str(int(ceil(plan.total_dispatched / max(1, plan.effective_ship_capacity))))
    for name in RESOURCE_ORDER:
        amount = plan.dispatched.get(name, 0)
        if amount > 0:
            payload[RESOURCE_FORM_KEYS[name]] = str(amount)

    response = client.session.post(plan.transport_url, data=payload, timeout=30)
    text = response.text
    feedbacks = _extract_feedbacks(text)
    update_global = _extract_update_global(text)
    new_action_request = str(update_global.get("actionRequest") or "").strip()
    if new_action_request:
        client._action_request = new_action_request

    success = any(
        int(entry.get("type", 0) or 0) == 10 or str(entry.get("locakey") or "") == "TXT_ACTION_SUCCESSFUL"
        for entry in feedbacks
    )
    return {
        "ok": success,
        "feedbacks": feedbacks,
        "response_text": text,
        "new_action_request": new_action_request,
    }


def estimate_incoming_transport_wait_seconds(client, destination_city_id: int | str) -> int | None:
    destination_city_id = str(destination_city_id)
    time_now, movements = _fetch_military_movements(client)
    if time_now <= 0:
        return None

    waits: list[int] = []
    for movement in movements:
        target = movement.get("target") or {}
        if str(target.get("cityId") or "") != destination_city_id:
            continue
        mission = str((movement.get("event") or {}).get("missionText") or "").lower()
        if "transport" not in mission:
            continue
        event_time = _num(movement.get("eventTime"), default=0)
        if event_time <= 0 or time_now <= 0:
            continue
        waits.append(max(0, event_time - time_now))
    if not waits:
        return None
    return max(TRANSPORT_CONFIRM_MARGIN_SECONDS, min(waits))


_CARGO_KEYS = {"wood": "wood", "wine": "wine", "marble": "marble", "glass": "glas", "crystal": "glas", "sulfur": "sulfur"}


def incoming_cargo_to_city(client, destination_city_id: int | str) -> list[tuple[int, dict[str, int]]]:
    """N-312: [(seconds until it arrives, {resource: amount})] for each transport on its way to the city, read from the
    military advisor (the same list the game shows). Crystal as "glas". Returning fleets don't land there."""
    destination_city_id = str(destination_city_id)
    time_now, movements = _fetch_military_movements(client)
    if time_now <= 0:
        return []
    out: list[tuple[int, dict[str, int]]] = []
    for movement in movements:
        target = movement.get("target") or {}
        if str(target.get("cityId") or "") != destination_city_id:
            continue
        event = movement.get("event") or {}
        if event.get("isFleetReturning") or event.get("isReturning"):
            continue
        if "transport" not in str(event.get("missionText") or "").lower():
            continue
        event_time = _num(movement.get("eventTime"), default=0)
        if event_time <= 0:
            continue
        cargo: dict[str, int] = {}
        for item in movement.get("resources") or []:
            if not isinstance(item, dict):
                continue
            classes = str(item.get("cssClass") or "").split()
            key = _CARGO_KEYS.get(classes[-1] if classes else "")
            if key:
                cargo[key] = cargo.get(key, 0) + max(0, _num(item.get("amount"), default=0))
        out.append((max(0, int(event_time - time_now)), cargo))
    return out


def estimate_next_ship_availability(client, *, use_freighters: bool | None = None) -> dict[str, Any]:
    time_now, movements = _fetch_military_movements(client)
    if time_now <= 0:
        return {"wait_seconds": 0, "chosen": None, "entries": [], "fallback_used": False}

    candidates: list[dict[str, Any]] = []
    fallback_candidates: list[dict[str, Any]] = []
    for movement in movements:
        if not bool(movement.get("isOwnArmyOrFleet")):
            continue
        entry = _movement_debug_entry(movement, time_now=time_now)
        event_time = int(entry.get("event_time") or 0)
        if event_time <= 0:
            continue
        fallback_candidates.append(entry)
        if not _movement_matches_transport(movement):
            continue
        if not _movement_matches_ship_kind(movement, use_freighters=use_freighters):
            continue
        if _movement_is_loading_state(movement):
            continue
        candidates.append(entry)

    chosen_pool = candidates if candidates else fallback_candidates
    if not chosen_pool:
        return {"wait_seconds": 0, "chosen": None, "entries": [], "fallback_used": False}

    chosen = min(chosen_pool, key=lambda item: int(item.get("eta_seconds") or 0))
    wait_seconds = max(0, int(chosen.get("eta_seconds") or 0)) + TRANSPORT_CONFIRM_MARGIN_SECONDS
    return {
        "wait_seconds": wait_seconds,
        "chosen": chosen,
        "entries": sorted(chosen_pool, key=lambda item: int(item.get("eta_seconds") or 0)),
        "fallback_used": not bool(candidates),
    }


def estimate_next_ship_availability_seconds(client) -> int:
    return int(estimate_next_ship_availability(client).get("wait_seconds") or 0)


def confirm_arrival(client, *, to_city_id: int | str, baseline: dict[str, int], sent: dict[str, int]) -> dict[str, Any]:
    # Check resource delta FIRST — works even when there are multiple transports in flight
    destination = fetch_city_state(client, to_city_id)
    current = _resource_vector(destination.__dict__)
    expected = {name: baseline.get(name, 0) + sent.get(name, 0) for name in RESOURCE_ORDER}
    delta = {name: current.get(name, 0) - baseline.get(name, 0) for name in RESOURCE_ORDER}
    exact_confirmed = any(
        sent.get(name, 0) > 0 and current.get(name, 0) >= expected.get(name, 0)
        for name in RESOURCE_ORDER
    )
    delta_confirmed = any(
        sent.get(name, 0) > 0 and delta.get(name, 0) > 0
        for name in RESOURCE_ORDER
    )

    if exact_confirmed or delta_confirmed:
        delivered_amount = sum(max(0, delta.get(name, 0)) for name in RESOURCE_ORDER if sent.get(name, 0) > 0)
        sent_total = sum(max(0, int(sent.get(name, 0) or 0)) for name in RESOURCE_ORDER)
        confirmation_mode = "exact_stock" if exact_confirmed else "delta_stock"
        return {
            "confirmed": True,
            "pending": False,
            "current": current,
            "expected": expected,
            "delta": delta,
            "delivered_amount": delivered_amount,
            "sent_total": sent_total,
            "confirmation_mode": confirmation_mode,
        }

    # Resources haven't increased yet — only THEN check military movements for ETA
    eta_wait = estimate_incoming_transport_wait_seconds(client, to_city_id)
    if eta_wait:
        return {"confirmed": False, "pending": True, "next_check_seconds": eta_wait}

    # No transport in military list and no delta → inconclusive (transport may have arrived but resources consumed)
    delivered_amount = 0
    sent_total = sum(max(0, int(sent.get(name, 0) or 0)) for name in RESOURCE_ORDER)
    return {
        "confirmed": False,
        "pending": False,
        "current": current,
        "expected": expected,
        "delta": delta,
        "delivered_amount": delivered_amount,
        "sent_total": sent_total,
        "confirmation_mode": "movement_cleared",
    }
