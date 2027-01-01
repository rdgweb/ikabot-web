"""Construction and city-management runners."""

from __future__ import annotations

import json
import logging
import math
import random
import re
import time
from datetime import datetime, timezone
from typing import Any

from core.runner_registry import register_runner
from game_client.constants import GAME_AJAX_HEADERS
from runners.base import BaseRunner, RunnerResult
from sessions.game_session_service import LoginCooldownActive
from services.resource_transport import (
    account_ship_capacity, estimate_incoming_transport_wait_seconds, change_current_city, split_shipment,
)
from services.resource_transport import incoming_cargo_to_city
from services.island_donation import extract_city_data
from services.gold_income import net_gold_income
from services.route_time import shipment_seconds, travel_seconds as route_travel_seconds
from services.action_points import give_back_finished, seconds_to_next_point

logger = logging.getLogger(__name__)

RESOURCE_KEYS = ("wood", "wine", "marble", "glas", "sulfur")
SNAPSHOT_RESOURCE_TO_INPUT = {
    "wood": "wood",
    "wine": "wine",
    "marble": "marble",
    "glas": "crystal",
    "sulfur": "sulfur",
}
TRADEGOOD_TO_RESOURCE = {
    1: "wine",
    2: "marble",
    3: "glas",
    4: "sulfur",
}
BUILDING_ALIASES = {
    "hideout": "safehouse",
    "governorsResidence": "palaceColony",
    "chronos_forge": "chronosForge",
    "marketplace": "branchOffice",
    "carpentering": "carpentering",
    "vineyard": "vineyard",
}
# The only buildings a city may have more than one of. A "new" step of any other building is matched against the
# one found anywhere in the city, not only at its own preferred_position — see N-56 and N-444.
MULTI_INSTANCE_BUILDINGS = {"warehouse", "dump", "port"}
MIN_RECHECK_SECONDS = 5 * 60
TRANSPORT_RECHECK_SECONDS = 30 * 60
# N-350: an order to buy from other players (Mercado geral) is at least this much
PUBLIC_MARKET_MIN_ORDER = 5_000
UNCONFIRMED_MAX_WAIT_SECONDS = 6 * 60 * 60  # N-220: longest pause after the game ignores a build
FINISH_BUFFER_SECONDS = 2 * 60
MEANWHILE_TRIES = 3              # N-427: steps opened per city and cycle looking for one that fits a wait
# N-309: a plan holds, in each city, the next two levels it will build — the same two it brings resources for
RESERVATION_WINDOW_LEVELS = 2
# N-317: a shipment counts for a level when it arrives before the level can start; a level short of something can
# start, at the earliest, when a merchant ship sent now arrives (plus this tolerance)
ARRIVAL_TOLERANCE_SECONDS = 10 * 60
UNKNOWN_SHIP_SECONDS = 60 * 60          # a merchant route nothing is known about
NEVER_IN_TIME_SECONDS = 10 ** 9         # a freighter route nothing is known about
DONOR_RESERVE_DEFAULT = 5_000
# a donor that can only spare a little and does not finish the need waits until it gathers at least this much: a donor
# sitting at its reserve used to ship its production every cycle (49 marble every 20 min - IronBEER, 19/12)
TRANSPORT_MIN_PARTIAL_DEFAULT = 500
INTERNAL_MARKET_MIN_BATCH = 5_000

RESOURCE_PT = {
    "wood": "madeira",
    "wine": "vinho",
    "marble": "mármore",
    "glas": "vidro",
    "sulfur": "enxofre",
}


def _format_duration(seconds: int) -> str:
    """Convert seconds to human-readable duration string."""
    if seconds <= 0:
        return "0s"
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    if h > 0:
        return f"{h}h {m:02d}m" if m > 0 else f"{h}h"
    if m > 0:
        return f"{m}m {s:02d}s" if s > 0 else f"{m}m"
    return f"{s}s"


def _format_costs(costs: dict[str, int]) -> str:
    """Format resource costs as 'madeira=15.000 | vidro=800' string."""
    parts = []
    for key in RESOURCE_KEYS:
        amount = costs.get(key, 0)
        if amount > 0:
            label = RESOURCE_PT.get(key, key)
            parts.append(f"{label}={amount:,}".replace(",", "."))
    return " | ".join(parts) if parts else "sem custo"


def _to_int(raw: Any, default: int = 0) -> int:
    try:
        return int(float(raw))
    except Exception:
        return default


def _to_float(raw: Any, default: float = 0.0) -> float:
    try:
        return float(raw)
    except Exception:
        return default


def _apply_world_time_reduction(base_seconds: int, world_reduction_pct: int) -> int:
    """Apply world/server build-time reduction percentage to a base duration."""
    if world_reduction_pct <= 0 or base_seconds <= 0:
        return base_seconds
    factor = 1.0 - (world_reduction_pct / 100.0)
    return max(1, int(math.ceil(base_seconds * factor)))


def _resolve_world_time_reduction(config: dict[str, Any], ga_id: str | None) -> int:
    """Extract build_time_reduction for a specific game account from hub config."""
    if not ga_id:
        return 0
    try:
        for account in (config.get("accounts") or []):
            for ga in (account.get("game_accounts") or []):
                if str(ga.get("id") or "") == str(ga_id):
                    return int(ga.get("build_time_reduction") or 0)
    except Exception:
        pass
    return 0


def _resolve_government_time_reduction(config: dict[str, Any], ga_id: str | None) -> int:
    """Extract government_time_reduction for a specific game account from hub config."""
    if not ga_id:
        return 0
    try:
        for account in (config.get("accounts") or []):
            for ga in (account.get("game_accounts") or []):
                if str(ga.get("id") or "") == str(ga_id):
                    return int(ga.get("government_time_reduction") or 0)
    except Exception:
        pass
    return 0


def _as_city_list(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        return [item for item in raw.values() if isinstance(item, dict)]
    return []


def _city_name(city: dict[str, Any]) -> str:
    return str(city.get("name") or city.get("city_name") or city.get("id") or "?")


def _out_of_action_points(city: dict[str, Any]) -> bool:
    """N-437: the last reading (or what this cycle already sent) left the city without a point to send with."""
    return city.get("action_points_current") is not None and _to_int(city.get("action_points_current"), 0) <= 0


def _city_stock(city: dict[str, Any]) -> dict[str, int]:
    return {
        "wood": _to_int(city.get("wood"), 0),
        "wine": _to_int(city.get("wine"), 0),
        "marble": _to_int(city.get("marble"), 0),
        "glas": _to_int(city.get("crystal"), 0),
        "sulfur": _to_int(city.get("sulfur"), 0),
    }


def _city_prod_per_hour(city: dict[str, Any]) -> dict[str, int]:
    out = {key: 0 for key in RESOURCE_KEYS}
    out["wood"] = max(0, _to_int(city.get("resource_production_per_hour"), 0))
    tradegood = _to_int(city.get("produced_tradegood", city.get("tradegood", 0)), 0)
    luxury_key = TRADEGOOD_TO_RESOURCE.get(tradegood)
    if luxury_key:
        out[luxury_key] = max(0, _to_int(city.get("tradegood_production_per_hour"), 0))
    return out


def _apply_local_city_resource_debit(city: dict[str, Any], costs: dict[str, int] | None) -> None:
    if not isinstance(costs, dict):
        return
    city["wood"] = max(0, _to_int(city.get("wood"), 0) - _to_int(costs.get("wood"), 0))
    city["wine"] = max(0, _to_int(city.get("wine"), 0) - _to_int(costs.get("wine"), 0))
    city["marble"] = max(0, _to_int(city.get("marble"), 0) - _to_int(costs.get("marble"), 0))
    city["crystal"] = max(0, _to_int(city.get("crystal"), 0) - _to_int(costs.get("glas"), 0))
    city["sulfur"] = max(0, _to_int(city.get("sulfur"), 0) - _to_int(costs.get("sulfur"), 0))

    current_resources = city.get("current_resources")
    if not isinstance(current_resources, dict):
        current_resources = {}
        city["current_resources"] = current_resources
    current_resources["0"] = city["wood"]
    current_resources["1"] = city["wine"]
    current_resources["2"] = city["marble"]
    current_resources["3"] = city["crystal"]
    current_resources["4"] = city["sulfur"]


def _find_city(cities: list[dict[str, Any]], city_id: str) -> dict[str, Any] | None:
    for city in cities:
        if str(city.get("id")) == str(city_id):
            return city
    return None


def _building_ids_to_match(building_id: str) -> set[str]:
    """Return all snapshot keys that correspond to the given building_id.

    The snapshot may store a building under a different key than what the job
    uses (e.g. job uses 'governorsResidence' but snapshot stores 'palaceColony').
    We resolve in both directions so the lookup is alias-agnostic.
    """
    ids = {building_id}
    # Direct alias: job key → snapshot key
    if building_id in BUILDING_ALIASES:
        ids.add(BUILDING_ALIASES[building_id])
    # Reverse alias: snapshot key → job key
    for k, v in BUILDING_ALIASES.items():
        if v == building_id:
            ids.add(k)
    return ids


def _find_building(city: dict[str, Any], building_id: str) -> tuple[int, int | None]:
    candidates = _building_ids_to_match(building_id)
    for item in city.get("buildings") or []:
        if str(item.get("building") or "").strip() not in candidates:
            continue
        return _to_int(item.get("level"), 0), _to_int(item.get("position"), 0)
    return 0, None


def _get_building_entry(city: dict[str, Any], building_id: str) -> dict[str, Any] | None:
    candidates = _building_ids_to_match(building_id)
    for item in city.get("buildings") or []:
        if str(item.get("building") or "").strip() in candidates:
            return item
    return None


def _get_building_entry_at_position(city: dict[str, Any], position: int) -> dict[str, Any] | None:
    wanted = _to_int(position, -1)
    if wanted < 0:
        return None
    for item in city.get("buildings") or []:
        if _to_int(item.get("position"), -1) == wanted:
            return item
    return None


def _find_branch_office_position(city: dict[str, Any]) -> int:
    for item in city.get("buildings") or []:
        building = str(item.get("building") or "").strip()
        if building in {"branchOffice", "marketplace"}:
            return _to_int(item.get("position"), -1)
    return -1


def _get_upgrading_building(city: dict[str, Any]) -> dict[str, Any] | None:
    for item in city.get("buildings") or []:
        if bool(item.get("is_upgrading")):
            return item
    return None


def _live_city_building_state(client, city_id: int, position: int) -> dict[str, Any] | None:
    """Read the current state of one city position directly from the game page.

    Uses the city JSON embedded in the page (updateBackgroundData) which has
    authoritative isBusy / endUpgradeTime fields. The old CSS-class approach
    (looking for 'constructionSite' in the DOM) is unreliable because the game
    does not add that class when upgrading an existing building.
    """
    resp = client._request("GET", client._server_url, params={"view": "city", "cityId": city_id})
    html = resp.text
    try:
        city = extract_city_data(html)
    except Exception as exc:
        logger.debug("extract_city_data failed for city %s: %s", city_id, exc)
        return None

    positions = city.get("position", [])
    if position < 0 or position >= len(positions):
        return None
    pos = positions[position]
    if not isinstance(pos, dict):
        return None

    building_name = str(pos.get("building") or "").strip()
    is_empty = "buildingGround" in building_name or building_name == ""
    if is_empty:
        building_name = "empty"

    # isBusy is the authoritative flag for upgrades; for new builds the slot still shows
    # as buildingGround (empty) so isBusy is False, but the city-level underConstruction
    # field points to that position and endUpgradeTime is set.
    under_construction = _to_int(city.get("underConstruction"), -1)
    is_upgrading = bool(pos.get("isBusy")) or (under_construction == position)

    construction_end_at = 0
    if is_upgrading and under_construction == position:
        end_time = _to_int(city.get("endUpgradeTime"), 0)
        if end_time > 0:
            construction_end_at = end_time

    state: dict[str, Any] = {
        "position": position,
        "building": building_name,
        "level": _to_int(pos.get("level"), 0),
        "is_upgrading": is_upgrading,
    }
    if construction_end_at > 0:
        state["construction_end_at"] = construction_end_at
    return state


def _get_active_constructions_via_advisor(client) -> dict[str, dict[str, Any]]:
    """Query buildingAdvisor and return a map of city_id -> construction info.

    Returns empty dict on any failure so callers can fall back gracefully.
    Each value has: {city_id, building_name, end_time (unix timestamp or 0)}.
    """
    try:
        resp = client._request(
            "GET",
            client._server_url,
            params={"view": "buildingAdvisor", "ajax": "1"},
            headers={"Accept": "*/*", "X-Requested-With": "XMLHttpRequest"},
        )
        payload = resp.json()
    except Exception as exc:
        logger.debug("buildingAdvisor request failed: %s", exc)
        return {}

    html = ""
    try:
        for cmd in payload:
            if isinstance(cmd, (list, tuple)) and len(cmd) >= 2 and cmd[0] == "changeView":
                inner = cmd[1]
                if isinstance(inner, (list, tuple)) and len(inner) >= 2:
                    html = str(inner[1] or "")
                elif isinstance(inner, str):
                    html = inner
                if html:
                    break
    except Exception:
        pass

    if not html:
        return {}

    result: dict[str, dict[str, Any]] = {}
    # Each city construction row has a data attribute with city id and building info.
    # Pattern: data-cityid="12345" ... class="buildingname" ... data-end="1713400000"
    # We also parse simple table rows: <tr ... data-cityid="...">
    for row_match in re.finditer(
        r'data-cityid=["\'](\d+)["\'][^>]*>.*?</tr>',
        html,
        re.DOTALL | re.IGNORECASE,
    ):
        city_id = row_match.group(1)
        row_html = row_match.group(0)
        end_time = 0
        end_m = re.search(r'data-end(?:time)?=["\'](\d+)["\']', row_html, re.IGNORECASE)
        if end_m:
            end_time = _to_int(end_m.group(1), 0)
        name_m = re.search(r'class=["\'][^"\']*building[^"\']*["\'][^>]*>\s*([^<]{2,40})', row_html, re.IGNORECASE)
        building_name = name_m.group(1).strip() if name_m else ""
        result[city_id] = {"city_id": city_id, "building_name": building_name, "end_time": end_time}

    # Fallback: look for any occurrence of city ids next to finish times in the HTML
    if not result:
        for m in re.finditer(r'cityId=(\d+)[^"\']*["\']', html):
            city_id = m.group(1)
            if city_id not in result:
                result[city_id] = {"city_id": city_id, "building_name": "", "end_time": 0}

    return result


def _action_feedback(parsed: dict[str, Any] | None) -> str:
    if not isinstance(parsed, dict):
        return ""
    parts: list[str] = []
    for key in ("errors", "notifications"):
        values = parsed.get(key)
        if not isinstance(values, list):
            continue
        for item in values:
            text = str(item or "").strip()
            if text:
                parts.append(text)
    for key in ("error", "message"):
        text = str(parsed.get(key) or "").strip()
        if text:
            parts.append(text)
    return " | ".join(parts)


def _feedback_indicates_missing_resources(feedback: str) -> bool:
    text = str(feedback or "").strip().lower()
    if not text:
        return False
    markers = (
        "recurso",
        "recursos",
        "mat[ée]ria",
        "wood",
        "madeira",
        "marble",
        "m[áa]rmore",
        "cristal",
        "glas",
        "sulfur",
        "enxofre",
        "não há recursos",
        "nao ha recursos",
        "insufficient resources",
        "not enough resources",
    )
    return any(re.search(marker, text) for marker in markers)


def _confirm_building_state(
    client,
    *,
    city_id: int,
    position: int,
    next_level: int,
    building_name: str,
    city_name: str,
    expect_build: bool,
    action_feedback: str = "",
    attempts: int = 5,
) -> dict[str, Any]:
    """Retry live city reads briefly before declaring build/upgrade unconfirmed.

    For a new build (expect_build=True), the game may briefly keep showing
    the slot as empty even after accepting the build command — but isBusy will
    become True almost immediately.  We accept either condition as confirmation.
    """
    # Give the game server a moment to register the command before first read.
    time.sleep(2)
    last_state: dict[str, Any] | None = None
    for attempt in range(1, max(1, attempts) + 1):
        live_state = _live_city_building_state(client, city_id, position)
        if live_state:
            last_state = live_state
            live_level = _to_int(live_state.get("level"), 0)
            live_busy = bool(live_state.get("is_upgrading"))
            live_building = str(live_state.get("building") or "").strip()
            if expect_build:
                # Accept: slot occupied with any building OR slot is now busy
                # (game shows isBusy before the building name resolves).
                if live_building not in {"", "empty"} or live_busy:
                    return live_state
            else:
                if live_busy or live_level >= next_level:
                    return live_state
        if attempt < attempts:
            time.sleep(float(attempt))

    if expect_build:
        detail = (
            f"build_not_confirmed:{city_name}:{building_name}:pos={position}:"
            f"state={last_state or {}}"
        )
    else:
        detail = (
            f"upgrade_not_confirmed:{city_name}:{building_name}:pos={position}:"
            f"state={last_state or {}}:target={next_level}"
        )
    if action_feedback:
        if _feedback_indicates_missing_resources(action_feedback):
            raise RuntimeError(
                f"missing_resources:{city_name}:{building_name}:pos={position}:"
                f"state={last_state or {}}:feedback={action_feedback}"
            )
        detail = f"{detail}:feedback={action_feedback}"
    raise RuntimeError(detail)


# N-339: the slot that only opens with the Bureaucracy research — sampled and filled last
BUREAUCRACY_POSITION = 13


def _locked_positions(city: dict[str, Any] | None) -> set[int]:
    """N-339: empty slots the game offered nothing on while another slot of the same kind did (research missing)."""
    return {_to_int(pos, -1) for pos in ((city or {}).get("locked_positions") or [])} - {-1}


def _slot_order(position: int) -> tuple[int, int]:
    return (1 if position == BUREAUCRACY_POSITION else 0, position)


def _find_empty_position(city: dict[str, Any], *, allowed_types: set[str] | None = None) -> int | None:
    locked = _locked_positions(city)
    empties: list[int] = []
    for item in city.get("buildings") or []:
        if str(item.get("building") or "").strip() == "empty":
            slot_type = str(item.get("type") or "").strip()
            if allowed_types and slot_type and slot_type not in allowed_types:
                continue
            empties.append(_to_int(item.get("position"), -1))
    empties = [pos for pos in empties if pos >= 0 and pos not in locked]
    return min(empties, key=_slot_order) if empties else None


def _free_positions(city: dict[str, Any], step: dict[str, Any]) -> list[int]:
    """The empty slots of the city where the step's building could go."""
    allowed = set(step.get("slot_types") or [])
    locked = _locked_positions(city)
    return [pos for item in city.get("buildings") or []
            if str(item.get("building") or "").strip() == "empty"
            and (not allowed or str(item.get("type") or "").strip() in allowed | {""})
            and (pos := _to_int(item.get("position"), -1)) >= 0 and pos not in locked]


def _slot_key(step: dict[str, Any]) -> str:
    return f"{step['city_id']}:{step['building_id']}"


def _snapshot_time(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        value = str(raw).replace("Z", "+00:00")
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except Exception:
        return None


def _empty_resource_map() -> dict[str, int]:
    return {
        "wood": 0,
        "wine": 0,
        "marble": 0,
        "crystal": 0,
        "sulfur": 0,
    }


def _normalize_building_id(building_id: str) -> str:
    key = str(building_id or "").strip().split()[0]
    return BUILDING_ALIASES.get(key, key)


def _clean_number(raw: Any) -> int:
    text = str(raw or "").strip()
    if not text:
        return 0
    text = re.sub(r"<[^>]+>", "", text)
    digits = re.sub(r"[^\d]", "", text)
    if not digits:
        return 0
    try:
        return int(digits)
    except Exception:
        return 0


def _extract_ajax_html(response_text: str) -> str:
    try:
        data = json.loads(response_text)
    except Exception:
        return ""
    view_cmds = {"changeView", "loadContent", "updateTemplate", "updateTemplateData"}
    for cmd in data:
        if not isinstance(cmd, (list, tuple)) or len(cmd) < 2:
            continue
        if cmd[0] not in view_cmds:
            continue
        payload = cmd[1]
        if isinstance(payload, str) and "<" in payload:
            return payload
        if isinstance(payload, dict):
            for key in ("html", "content", "template"):
                val = payload.get(key)
                if isinstance(val, str) and "<" in val:
                    return val
        if isinstance(payload, (list, tuple)):
            for candidate in reversed(payload):
                if isinstance(candidate, str) and "<" in candidate:
                    return candidate
                if isinstance(candidate, (list, tuple)):
                    for sub in candidate:
                        if isinstance(sub, str) and "<" in sub:
                            return sub
    return ""


def _upgrade_cost_block(html: str) -> str:
    """N-427: only the list "Necessário para o nível X" of the building's sidebar. The same screen lists other costs
    (training a spy in the Hideout, improving a unit in the Workshop, the alliance in the Embassy)."""
    start = (html or "").find('id="buildingUpgrade"')
    match = re.compile(r'<ul class="resources\b[^"]*"[^>]*>(.*?)</ul>', re.IGNORECASE | re.DOTALL).search(html, start) if start >= 0 else None
    return match.group(1) if match else ""


def _parse_live_sidebar_seconds(html: str) -> int | None:
    """How long the game says the next level takes (None = not shown, or in a form not known)."""
    match = re.search(r'<li class="time[^"]*"[^>]*>(.*?)(?:<div|</li>)', _upgrade_cost_block(html) + "</li>", re.IGNORECASE | re.DOTALL)
    text = re.sub(r'<span class="accesshint">.*?</span>|<[^>]+>', " ", match.group(1), flags=re.DOTALL) if match else ""
    parts = re.findall(r"(\d+)\s*([dhms])(?![a-z])", text, re.IGNORECASE)
    if not parts or re.sub(r"\d+\s*[dhms](?![a-z])", "", text, flags=re.IGNORECASE).strip():
        return None
    return sum(int(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit.lower()] for n, unit in parts)


def _parse_live_sidebar_costs(html: str) -> dict[str, int]:
    costs = {key: 0 for key in RESOURCE_KEYS}
    html = _upgrade_cost_block(html)
    if not html:
        return costs
    for match in re.finditer(r'<li class="([^"]+)"[^>]*>(.*?)</li>', html, re.IGNORECASE | re.DOTALL):
        classes = {token for token in str(match.group(1) or "").split() if token}
        body = str(match.group(2) or "")
        if "time" in classes:
            continue
        if "wood" in classes:
            costs["wood"] = _clean_number(body)
        elif "wine" in classes:
            costs["wine"] = _clean_number(body)
        elif "marble" in classes:
            costs["marble"] = _clean_number(body)
        elif "glass" in classes or "crystal" in classes or "glas" in classes:
            costs["glas"] = _clean_number(body)
        elif "sulfur" in classes:
            costs["sulfur"] = _clean_number(body)
    return costs


_BUILD_COST_CLASSES = {"wood": "wood", "wine": "wine", "marble": "marble", "glass": "glas", "crystal": "glas",
                       "glas": "glas", "sulfur": "sulfur"}


def _parse_build_ground_costs(html: str, building_id: str) -> dict[str, int] | None:
    """N-220: the real cost of a NEW building, read from the empty-slot screen (view=buildingGround).

    The game lists each building it can put on the slot as <li class="building <type>"> with its cost list inside.
    The plan's estimate can be lower than the game's (the account may lack a reduction the estimate counts), and
    then the game ignores the build silently — this is the number that decides.
    """
    if not html:
        return None
    wanted = _building_ids_to_match(_normalize_building_id(building_id)) | _building_ids_to_match(str(building_id or ""))
    starts = list(re.finditer(r'<li class="building ([^"]+)"', html, re.IGNORECASE))
    for i, match in enumerate(starts):
        tokens = [token for token in match.group(1).split() if token]
        if not tokens or (tokens[0] not in wanted and _normalize_building_id(tokens[0]) not in wanted):
            continue
        block = html[match.end():starts[i + 1].start() if i + 1 < len(starts) else len(html)]
        costs = {key: 0 for key in RESOURCE_KEYS}
        for res in re.finditer(r'<li class="([^"]+)"[^>]*>(.*?)</li>', block, re.IGNORECASE | re.DOTALL):
            classes = {token for token in res.group(1).split() if token}
            if "time" in classes:
                continue
            key = next((_BUILD_COST_CLASSES[c] for c in classes if c in _BUILD_COST_CLASSES), None)
            if key:
                costs[key] = _clean_number(res.group(2))
        return costs if any(costs.values()) else None
    return None


def _new_build_position(city: dict[str, Any] | None, pending: dict[str, Any]) -> int | None:
    """N-220: the slot a NEW building goes to — the plan's preferred one when free, else the first free fitting one
    (the same choice the build makes)."""
    if not city:
        return None
    allowed_types = set(pending.get("slot_types") or [])
    preferred = _to_int(pending.get("preferred_position"), 0)
    if preferred > 0:
        for item in city.get("buildings") or []:
            if _to_int(item.get("position"), -1) != preferred or str(item.get("building") or "").strip() != "empty":
                continue
            slot_type = str(item.get("type") or "").strip()
            if not allowed_types or not slot_type or slot_type in allowed_types:
                return preferred
    return _find_empty_position(city, allowed_types=allowed_types or None)


def _shortest(*waits: int | None) -> int | None:
    return min((wait for wait in waits if wait), default=None)


def _parse_live_sidebar_button_state(html: str) -> dict[str, Any]:
    match = re.search(
        r'<a[^>]+id="js_buildingUpgradeButton"[^>]+class="([^"]*)"[^>]*(?:href="([^"]*)")?',
        html,
        re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return {"button_found": False, "button_enabled": False, "href": ""}
    classes = {token for token in str(match.group(1) or "").split() if token}
    href = str(match.group(2) or "").strip()
    disabled_tokens = {"disabled", "inactive", "grayedOut", "greyedOut"}
    enabled = not any(token in classes for token in disabled_tokens)
    return {"button_found": True, "button_enabled": enabled, "href": href}


def _ensure_city_context(client, city_id: int) -> None:
    """Force the current session context to the target city before city-scoped reads."""
    try:
        change_current_city(client, city_id)
        return
    except Exception as exc:
        logger.debug("change_current_city failed for city %s: %s", city_id, exc)

    try:
        resp = client._request("GET", client._server_url, params={"view": "city", "cityId": city_id})
    except Exception as exc:
        logger.debug("Fallback city GET failed for city %s: %s", city_id, exc)
        return
    token_match = re.search(r'actionRequest\s*[=:]\s*["\']([a-zA-Z0-9_\-]+)["\']', resp.text)
    if token_match:
        client._action_request = token_match.group(1)


def _live_city_stock_from_game(client, city_id: int) -> dict[str, int] | None:
    _ensure_city_context(client, city_id)
    try:
        resp = client._request(
            "GET",
            client._server_url,
            params={"view": "updateGlobalData", "ajax": "1"},
            headers={"Accept": "*/*", "X-Requested-With": "XMLHttpRequest", "Referer": client._server_url},
        )
        payload = resp.json()
        for cmd in payload:
            if not isinstance(cmd, (list, tuple)) or len(cmd) < 2 or cmd[0] != "updateGlobalData":
                continue
            header = (cmd[1] or {}).get("headerData") if isinstance(cmd[1], dict) else None
            current = (header or {}).get("currentResources") if isinstance(header, dict) else None
            if isinstance(current, dict):
                return {
                    "wood": _to_int(current.get("resource"), 0),
                    "wine": _to_int(current.get("1"), 0),
                    "marble": _to_int(current.get("2"), 0),
                    "glas": _to_int(current.get("3"), 0),
                    "sulfur": _to_int(current.get("4"), 0),
                }
    except Exception as exc:
        logger.debug("Failed to read live header stock for city %s: %s", city_id, exc)

    try:
        resp = client._request("GET", client._server_url, params={"view": "city", "cityId": city_id})
        city = extract_city_data(resp.text)
    except Exception as exc:
        logger.debug("Failed to read live city stock for city %s: %s", city_id, exc)
        return None
    if not isinstance(city, dict):
        return None
    current = city.get("current_resources") if isinstance(city.get("current_resources"), dict) else {}
    if current:
        return {
            "wood": _to_int(current.get("resource"), 0),
            "wine": _to_int(current.get("1"), 0),
            "marble": _to_int(current.get("2"), 0),
            "glas": _to_int(current.get("3"), 0),
            "sulfur": _to_int(current.get("4"), 0),
        }
    return {
        "wood": _to_int(city.get("wood"), 0),
        "wine": _to_int(city.get("wine"), 0),
        "marble": _to_int(city.get("marble"), 0),
        "glas": _to_int(city.get("crystal"), 0),
        "sulfur": _to_int(city.get("sulfur"), 0),
    }


def _parse_building_options_html(html: str, slot_type: str) -> list[dict[str, Any]]:
    matches = list(
        re.finditer(
            r'<li class="building (.+?)">\s*<div class="buildinginfo">\s*<div title="(.+?)"\s*class="buildingimg .+?"\s*onclick="ajaxHandlerCall\(\'.*?buildingId=(\d+)&.*?</li>',
            html,
            re.S,
        )
    )
    if not matches:
        matches = list(
            re.finditer(
                r'<li class="building ([^"]+?)".*?<div title="([^"]+?)".*?buildingId=(\d+).*?</li>',
                html,
                re.IGNORECASE | re.DOTALL,
            )
        )
    out = []
    for match in matches:
        raw_classes = str(match.group(1)).strip()
        class_tokens = [token for token in raw_classes.split() if token]
        building_css = class_tokens[0] if class_tokens else ""
        researched = "notResearched" not in class_tokens
        out.append(
            {
                "building": _normalize_building_id(building_css),
                "name": str(match.group(2)).strip(),
                "building_id": str(match.group(3)).strip(),
                "slot_type": slot_type,
                "researched": researched,
                "locked_reason": "" if researched else "research",
            }
        )
    return out


def _fetch_build_options(client, city_id: str, position: int, slot_type: str) -> list[dict[str, Any]]:
    """N-339: what the game offers on one empty slot (its buildingGround screen)."""
    params = {
        "view": "buildingGround",
        "cityId": city_id,
        "position": str(position),
        "backgroundView": "city",
        "currentCityId": city_id,
        "actionRequest": client._action_request,
        "ajax": "1",
    }
    resp = client._request("POST", client._server_url, data=params, headers=GAME_AJAX_HEADERS)
    try:
        html = resp.json()[1][1][1]
    except Exception:
        html = ""
    return _parse_building_options_html(html, slot_type) if html else []


SAMPLE_TRIES_PER_TYPE = 3


def _sample_build_options(client, city_id: str, free_slots: list[dict[str, Any]]):
    """N-339: per slot kind, read slots until one offers buildings (the Bureaucracy slot last, up to 3 tries);
    an empty Bureaucracy slot is read once more so the research state is known.
    Returns (options, {position: (slot_type, offered_count)})."""
    by_type: dict[str, list[int]] = {}
    for item in free_slots:
        slot_type = str(item.get("type") or "").strip()
        position = _to_int(item.get("position"), -1)
        if slot_type and position >= 0:
            by_type.setdefault(slot_type, []).append(position)
    options: list[dict[str, Any]] = []
    probe: dict[int, tuple[str, int]] = {}
    for slot_type, positions in by_type.items():
        for position in sorted(positions, key=_slot_order)[:SAMPLE_TRIES_PER_TYPE]:
            found = _fetch_build_options(client, city_id, position, slot_type)
            probe[position] = (slot_type, len(found))
            if found:
                options.extend(found)
                break
        if BUREAUCRACY_POSITION in positions and BUREAUCRACY_POSITION not in probe and len(positions) > 1:
            probe[BUREAUCRACY_POSITION] = (slot_type, len(_fetch_build_options(client, city_id, BUREAUCRACY_POSITION, slot_type)))
    return options, probe


def _locked_from_probe(probe: dict[int, tuple[str, int]]) -> set[int]:
    """A slot that offered nothing counts as locked only when another slot of the same kind offered something
    (if none offered anything, every building of that kind may simply be built already)."""
    offering_types = {slot_type for slot_type, count in probe.values() if count}
    return {position for position, (slot_type, count) in probe.items() if not count and slot_type in offering_types}


def _bureaucracy_state(city: dict[str, Any], probe: dict[int, tuple[str, int]], locked: set[int]) -> bool | None:
    """True/False when the city shows whether the Bureaucracy research is done; None when it cannot tell."""
    for item in city.get("buildings") or []:
        if _to_int(item.get("position"), -1) == BUREAUCRACY_POSITION:
            if str(item.get("building") or "").strip() not in ("", "empty"):
                return True
            break
    if BUREAUCRACY_POSITION in locked:
        return False
    if probe.get(BUREAUCRACY_POSITION, ("", 0))[1]:
        return True
    return None


def _apply_account_bureaucracy(cities: list[dict[str, Any]]) -> None:
    """N-339: research is account-wide — a city that could not tell takes what another city showed.
    Without the research, an empty Bureaucracy slot is locked everywhere (its options are dropped too)."""
    states = [city.get("bureaucracy_researched") for city in cities if city.get("bureaucracy_researched") is not None]
    if not states:
        return
    researched = any(states)
    for city in cities:
        if city.get("bureaucracy_researched") is None:
            city["bureaucracy_researched"] = researched
        locked = set(_locked_positions(city))
        if researched:
            locked.discard(BUREAUCRACY_POSITION)
        elif any(_to_int(item.get("position"), -1) == BUREAUCRACY_POSITION and str(item.get("building") or "").strip() == "empty"
                 for item in city.get("buildings") or []):
            locked.add(BUREAUCRACY_POSITION)
        city["locked_positions"] = sorted(locked)
        if locked and city.get("available_build_options"):
            city["available_build_options"] = _drop_locked_positions(city["available_build_options"], locked)


def _drop_locked_positions(options: list[dict[str, Any]], locked: set[int]) -> list[dict[str, Any]]:
    kept = []
    for option in options:
        positions = [pos for pos in option.get("available_positions") or [] if _to_int(pos, -1) not in locked]
        if not positions:
            continue
        kept.append({**option, "available_positions": positions, "preferred_position": min(positions, key=_slot_order)})
    return kept


def _merge_build_options_for_city(city: dict[str, Any], raw_options: list[dict[str, Any]]) -> list[dict[str, Any]]:
    free_slots_by_type: dict[str, list[int]] = {}
    for item in city.get("buildings") or []:
        if str(item.get("building") or "").strip() != "empty":
            continue
        slot_type = str(item.get("type") or "").strip()
        position = _to_int(item.get("position"), -1)
        if not slot_type or position < 0:
            continue
        free_slots_by_type.setdefault(slot_type, []).append(position)

    grouped: dict[str, dict[str, Any]] = {}
    for option in raw_options:
        building_id = str(option.get("building") or "").strip()
        slot_type = str(option.get("slot_type") or "").strip()
        if not building_id or not slot_type:
            continue
        locked = _locked_positions(city)                                  # N-339
        positions = sorted(pos for pos in free_slots_by_type.get(slot_type, []) if pos >= 0 and pos not in locked)
        if not positions:
            continue
        if building_id not in grouped:
            grouped[building_id] = {
                "building": building_id,
                "name": str(option.get("name") or building_id),
                "building_id": str(option.get("building_id") or ""),
                "slot_types": [],
                "available_positions": [],
                "preferred_position": 0,
                "researched": bool(option.get("researched", True)),
                "locked_reason": str(option.get("locked_reason") or ""),
            }
        entry = grouped[building_id]
        if slot_type not in entry["slot_types"]:
            entry["slot_types"].append(slot_type)
        entry["available_positions"] = sorted(set(entry["available_positions"] + positions))
        entry["preferred_position"] = min(entry["available_positions"], key=_slot_order) if entry["available_positions"] else 0
        entry["researched"] = bool(entry.get("researched", True) and option.get("researched", True))
        if not entry["researched"] and not entry.get("locked_reason"):
            entry["locked_reason"] = str(option.get("locked_reason") or "research")

    return sorted(grouped.values(), key=lambda item: str(item.get("name") or item.get("building") or ""))


class _SnapshotMixin:
    def _get_snapshot(self, job_id: str, game_account_id: str) -> dict[str, Any] | None:
        try:
            snapshot = self.hub.get_snapshot(game_account_id=game_account_id)
            give_back_finished(snapshot)
            self._trips_snapshot = snapshot
            return snapshot
        except Exception as exc:
            self.log(job_id, "warn", f"Nao foi possivel obter snapshot: {exc}")
            return None

    def _ensure_status_refresh(self, job_id: str, game_account_id: str | None = None) -> None:
        try:
            self.ensure_status_refresh(job_id, game_account_id=game_account_id)
        except LoginCooldownActive:
            raise
        except Exception as exc:
            self.log(job_id, "warn", f"Nao foi possivel solicitar check_status: {exc}")


class _CityActionMixin(_SnapshotMixin):
    def _get_client(self, job: dict[str, Any]):
        jid = job["job_id"]
        aid = job["account_id"]
        ga_id = job.get("game_account_id")
        creds = self.resolve_credentials(aid, job.get("inputs") or {}, game_account_id=ga_id)
        if not creds:
            raise RuntimeError("missing_credentials")
        client = self.get_or_login_game_client(jid, aid, ga_id, creds)
        return client, ga_id



def _support_arrival_seconds(entry: dict[str, Any], cities: list[dict[str, Any]]) -> int:
    """N-317: seconds until one of the plan's shipments reaches its city. Dispatched: its arrival check. Not sent yet:
    when it is due to leave plus the route estimate; a freighter on an unknown route never counts as in time."""
    if "arrival_seconds" in entry:                 # sent in this cycle: the estimate made when sending
        return max(0, _to_int(entry.get("arrival_seconds"), 0))
    when = _snapshot_time(entry.get("scheduled_for"))
    wait = max(0, int((when - datetime.now(timezone.utc)).total_seconds())) if when else 0
    if str(entry.get("monitor_mode") or "") == "arrival_check":
        return wait
    freighters = bool(entry.get("use_freighters"))
    origin = _find_city(cities, str(entry.get("from_city") or ""))
    destination = _find_city(cities, str(entry.get("to_city") or ""))
    resources = entry.get("resources") if isinstance(entry.get("resources"), dict) else {}
    amount = sum(_to_int(value, 0) for value in resources.values())
    trip = shipment_seconds(origin, destination, amount, freighters=freighters) if origin and destination else None
    if trip is None:
        trip = NEVER_IN_TIME_SECONDS if freighters else UNKNOWN_SHIP_SECONDS
    return wait + trip


def _city_busy_seconds(city: dict[str, Any]) -> int:
    """N-317: seconds until the city's construction slot is free (0 when idle or when the end is unknown)."""
    now = int(time.time())
    busy = 0
    for item in city.get("buildings") or []:
        if isinstance(item, dict) and item.get("is_upgrading"):
            busy = max(busy, _to_int(item.get("construction_end_at"), 0) - now)
    return max(0, busy)


@register_runner(1001)
class BuildingsSyncRunner(_CityActionMixin, BaseRunner):
    """Sync per-city building options into the current snapshot."""

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        ga_id = job.get("game_account_id")
        if not ga_id:
            return RunnerResult(success=False, data={"error": "missing_game_account"})

        snapshot = self._get_snapshot(jid, ga_id)
        if snapshot is None:
            self._hold_while_on_vacation(ga_id)
            self.log(jid, "warn", "Snapshot ausente para sincronizar edificios; aguardando novo check_status")
            return RunnerResult(success=True, reschedule_seconds=MIN_RECHECK_SECONDS, data={"status": "waiting_snapshot"})

        if self.is_snapshot_stale(snapshot):
            self._hold_while_on_vacation(ga_id)
            self.log(jid, "warn", "Snapshot antigo para sincronizar edificios; aguardando refresh de status")
            return RunnerResult(success=True, reschedule_seconds=MIN_RECHECK_SECONDS, data={"status": "stale_snapshot"})

        cities = _as_city_list(snapshot.get("cities"))
        if not cities:
            self.log(jid, "warn", "Snapshot sem cidades para sincronizar edificios; aguardando refresh de status")
            return RunnerResult(success=True, reschedule_seconds=MIN_RECHECK_SECONDS, data={"status": "empty_snapshot"})

        try:
            client, ga_id = self._get_client(job)
            synced_at = datetime.now(timezone.utc).isoformat()
            synced_cities: list[dict[str, Any]] = []

            for city in cities:
                city_copy = dict(city)
                city_id = str(city.get("id") or "").strip()
                if not city_id:
                    synced_cities.append(city_copy)
                    continue

                free_slots = [item for item in (city.get("buildings") or []) if str(item.get("building") or "").strip() == "empty"]
                raw_options, probe = _sample_build_options(client, city_id, free_slots)
                locked = _locked_from_probe(probe)
                city_copy["locked_positions"] = sorted(locked)
                city_copy["bureaucracy_researched"] = _bureaucracy_state(city, probe, locked)
                for position in sorted(locked):
                    self.log(jid, "info", f"{_city_name(city_copy)}: espaço {position} sem opções de construção (trancado por pesquisa)")

                city_copy["available_build_options"] = _merge_build_options_for_city(city_copy, raw_options)
                city_copy["build_options_synced_at"] = synced_at
                synced_cities.append(city_copy)
                self.log(
                    jid,
                    "info",
                    f"Edificios sincronizados: {_city_name(city_copy)} | {len(city_copy['available_build_options'])} opcoes",
                )

            _apply_account_bureaucracy(synced_cities)                     # N-339
            base_snapshot = dict(snapshot.get("base_snapshot") or {})
            base_snapshot["buildings_sync"] = {
                "synced_at": synced_at,
                "city_count": len(synced_cities),
            }
            self.hub.update_snapshot(
                aid,
                {
                    "base_snapshot": base_snapshot,
                    "cities": synced_cities,
                    "military": snapshot.get("military") or {},
                    "source_job_id": jid,
                },
                game_account_id=ga_id,
            )
            if ga_id:
                self.save_game_client(ga_id, client)
            return RunnerResult(success=True, data={"status": "synced", "city_count": len(synced_cities)})
        except Exception as exc:
            self.log(jid, "error", f"Sync de edificios falhou: {exc}")
            return RunnerResult(success=False, data={"error": str(exc)})

    def _hold_while_on_vacation(self, ga_id: str) -> None:
        """While the account is on vacation no status check logs in, so a fresh snapshot only comes
        after it: wait like every other job does (N-68) instead of asking again every 5 min."""
        # imported here: test loaders stub sessions.game_session_service with only LoginCooldownActive
        import random

        from sessions.game_session_service import VACATION_HOLD_SECONDS, VacationHold

        try:
            on_vacation = bool((self.hub.get_login_cooldown(game_account_id=ga_id) or {}).get("vacation"))
        except Exception:
            return
        if on_vacation:
            raise VacationHold(delay_seconds=VACATION_HOLD_SECONDS + random.randint(0, 10 * 60))


@register_runner(4)
class BuildBuildingRunner(_CityActionMixin, BaseRunner):
    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        inputs = job.get("inputs") or {}
        city_id = _to_int(inputs.get("city_id"))
        building_type = _normalize_building_id(str(inputs.get("building_type") or ""))
        position = _to_int(inputs.get("position"), -1)
        if city_id <= 0 or not building_type or position < 0:
            return RunnerResult(success=False, data={"error": "missing_build_inputs"})
        try:
            client, ga_id = self._get_client(job)
            client.build(city_id=city_id, building_type=building_type, position=position)
            if ga_id:
                self.save_game_client(ga_id, client)
            self.log(jid, "info", f"Construcao iniciada: {building_type} na posicao {position}")
            return RunnerResult(success=True)
        except Exception as exc:
            self.log(jid, "error", f"Build failed: {exc}")
            return RunnerResult(success=False, data={"error": str(exc)})


@register_runner(5)
class UpgradeBuildingRunner(_CityActionMixin, BaseRunner):
    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        inputs = job.get("inputs") or {}
        city_id = _to_int(inputs.get("city_id"))
        building_position = _to_int(inputs.get("building_position", inputs.get("building_id")), -1)
        if city_id <= 0 or building_position < 0:
            return RunnerResult(success=False, data={"error": "missing_upgrade_inputs"})
        try:
            client, ga_id = self._get_client(job)
            client.upgrade(
                city_id=city_id,
                building_position=building_position,
                current_level=_to_int(inputs.get("current_level"), 0) or None,
                template_view=_normalize_building_id(str(inputs.get("building_type") or "city")),
            )
            if ga_id:
                self.save_game_client(ga_id, client)
            self.log(jid, "info", f"Evolucao iniciada na posicao {building_position}")
            return RunnerResult(success=True)
        except Exception as exc:
            self.log(jid, "error", f"Upgrade failed: {exc}")
            return RunnerResult(success=False, data={"error": str(exc)})


@register_runner(1002)
class ConstructionPlanRunner(_CityActionMixin, BaseRunner):
    """Execute a multi-step construction plan one level at a time."""

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        self._public_market = None
        jid = job["job_id"]
        ga_id = job.get("game_account_id")
        inputs = job.get("inputs") or {}
        if not ga_id:
            return RunnerResult(success=False, data={"error": "missing_game_account"})

        snapshot = self._get_snapshot(jid, ga_id)
        if snapshot is None:
            self._ensure_status_refresh(jid, ga_id)
            return RunnerResult(success=True, reschedule_seconds=MIN_RECHECK_SECONDS, data={"status": "waiting_snapshot"})

        updated_at = _snapshot_time(snapshot.get("full_snapshot_updated_at") or snapshot.get("updated_at"))
        if self.is_snapshot_stale(snapshot):
            logger.debug("[%s] Snapshot desatualizado; solicitando refresh", jid)
            self._ensure_status_refresh(jid, ga_id)
            return RunnerResult(success=True, reschedule_seconds=MIN_RECHECK_SECONDS, data={"status": "stale_snapshot"})

        # Ensure snapshot is newer than the last time we started builds.
        # Without this, the agent would try to start builds on a stale snapshot
        # that doesn't yet show the buildings as upgrading.
        last_builds_started_at = _to_float(inputs.get("last_builds_started_at"), 0.0)
        if last_builds_started_at > 0 and updated_at is not None:
            if updated_at.timestamp() < last_builds_started_at:
                logger.debug("[%s] Aguardando snapshot pós-construção", jid)
                self._ensure_status_refresh(jid, ga_id)
                return RunnerResult(success=True, reschedule_seconds=MIN_RECHECK_SECONDS, data={"status": "waiting_post_build_snapshot"})

        last_transport_dispatched_at = _to_float(inputs.get("last_transport_dispatched_at"), 0.0)
        if last_transport_dispatched_at > 0 and updated_at is not None:
            if updated_at.timestamp() < last_transport_dispatched_at:
                logger.debug("[%s] Aguardando snapshot pós-transporte", jid)
                self._ensure_status_refresh(jid, ga_id)
                return RunnerResult(success=True, reschedule_seconds=MIN_RECHECK_SECONDS, data={"status": "waiting_post_transport_snapshot"})

        last_market_order_requested_at = _to_float(inputs.get("last_market_order_requested_at"), 0.0)
        if last_market_order_requested_at > 0 and updated_at is not None:
            if updated_at.timestamp() < last_market_order_requested_at:
                logger.debug("[%s] Aguardando snapshot pós-mercado", jid)
                self._ensure_status_refresh(jid, ga_id)
                return RunnerResult(success=True, reschedule_seconds=MIN_RECHECK_SECONDS, data={"status": "waiting_post_market_snapshot"})

        # Resolve time reductions for this game account
        agent_config = self.get_agent_config()
        world_time_reduction = _resolve_world_time_reduction(agent_config, ga_id)
        government_time_reduction = _resolve_government_time_reduction(agent_config, ga_id)

        cities = _as_city_list(snapshot.get("cities"))
        plan_steps = self._normalized_plan(inputs)
        if not plan_steps:
            return RunnerResult(success=False, data={"error": "missing_plan"})

        inputs = {**inputs, **self._check_step_marks(jid, inputs, cities, plan_steps)}
        skipped_step_indices: list[int] = list(inputs.get("skipped_step_indices") or [])
        blocked_step_indices: list[int] = list(inputs.get("blocked_step_indices") or [])
        ignored_step_indices = sorted(set(skipped_step_indices + blocked_step_indices))
        self._merchants_left = None      # N-312: merchant ships still free in this cycle (None = read the snapshot)
        self._support_entries_by_city = {}   # N-317: the plan's shipments per city, to know when each arrives
        self._ship_eta_by_city = {}          # N-317: when the merchant ships sent in this cycle arrive
        self._warehouse_warned = set()
        self._cycle_cities = cities
        # N-309: the reservation window follows the same order the plan builds in
        self._reservation_queue = (str(inputs.get("queue_strategy") or "fifo"), list(ignored_step_indices))
        pending_steps = self._pick_pending_steps(
            cities,
            plan_steps,
            str(inputs.get("queue_strategy") or "fifo"),
            ignored_step_indices,
        )
        if not pending_steps:
            self._sync_live_construction_reservations(
                job_id=jid,
                cities=cities,
                plan_steps=plan_steps,
                support_by_city={},
                cost_overrides={},
            )
            # Plano concluido; apenas registra as etapas que ficaram puladas
            # (ignoradas/bloqueadas sem atingir a meta) como observacao.
            skipped: list[dict[str, Any]] = []
            for step in plan_steps:
                sidx = _to_int(step.get("index"), 0)
                if sidx not in ignored_step_indices:
                    continue
                city = _find_city(cities, str(step.get("city_id") or ""))
                cur = self._resolve_step_state(city, step)[0] if city else 0
                tgt = _to_int(step.get("target_level"), 0)
                if tgt > 0 and cur < tgt:
                    skipped.append({
                        "city_id": str(step.get("city_id") or ""),
                        "city_name": step.get("city_name") or "",
                        "building_id": str(step.get("building_id") or ""),
                        "building_name": step.get("building_name") or step.get("building_id") or "",
                        "current_level": cur,
                        "target_level": tgt,
                    })
            if skipped:
                detail = "; ".join(
                    f"{u['city_name']} {u['building_name']} {u['current_level']}->{u['target_level']}"
                    for u in skipped
                )
                self.log(jid, "info", f"Plano de construcao concluido — {len(skipped)} etapa(s) pulada(s): {detail}")
                return RunnerResult(success=True, data={"status": "complete", "skipped_steps": skipped})
            self.log(jid, "info", "Plano de construcao concluido")
            return RunnerResult(success=True, data={"status": "complete"})

        ready_steps: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
        wait_reasons: list[dict[str, Any]] = []
        # Cities where snapshot says a building is upgrading — need live verification
        # before trusting the wait (snapshot can be stale after a manual cancel or after
        # the previous execution completed the upgrade).
        busy_pending: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
        refresh_needed = False
        any_transport_dispatched = False
        reschedule_context: dict[str, Any] = {}
        support_by_city = self._get_open_construction_support(jid)
        reservation_cost_overrides: dict[tuple[str, int], dict[str, int]] = {}
        live_reserved_by_city = self._build_live_construction_reservations(
            cities=cities,
            plan_steps=plan_steps,
            support_by_city=support_by_city,
            cost_overrides=reservation_cost_overrides,
        )
        city_skip_reasons: dict[str, str] = {}
        meanwhile_tried: set[int] = set()        # N-427: steps already tried this cycle while another one waits
        meanwhile_count: dict[str, int] = {}
        self._last_missing_skip_reason = None

        def _queue_pending_candidate(pending_step: dict[str, Any]) -> None:
            nonlocal any_transport_dispatched
            city = _find_city(cities, pending_step["city_id"])
            if city is None:
                self.log(jid, "warn", f"Cidade {pending_step['city_id']} nao encontrada no snapshot atual")
                wait_reasons.append({"status": "city_missing", "wait_seconds": MIN_RECHECK_SECONDS})
                return

            upgrading = _get_upgrading_building(city)
            if upgrading is not None:
                busy_pending.append((pending_step, city, upgrading))
                return

            next_level = pending_step["next_level"]
            level_row = self._find_level_row(pending_step, next_level)
            if level_row is None:
                # No pre-calculated cost row; use empty placeholder so live fetch
                # (_collect_live_step_debug) can determine real costs from the game.
                self.log(
                    jid, "warn",
                    f"Sem custo pre-calculado para nivel {next_level} de "
                    f"{pending_step.get('building_name')} em {pending_step.get('city_name')} "
                    f"— usando custo real do jogo"
                )
                level_row = {"level": next_level, "costs": {}, "adjusted_seconds": 0}

            costs = self._normalize_costs(level_row.get("costs") or {})
            stock = _city_stock(city)
            missing = {key: max(0, costs[key] - stock.get(key, 0)) for key in RESOURCE_KEYS}
            if any(amount > 0 for amount in missing.values()):
                self._last_arrival_seconds = None
                (
                    reschedule_seconds,
                    transport_spawned,
                    extra_inputs,
                    should_skip_now,
                ) = self._unpack_missing_resources_result(
                    self._handle_missing_resources(
                    job=job,
                    pending=pending_step,
                    cities=cities,
                    city=city,
                    missing=missing,
                    support_by_city=support_by_city,
                    reserved_by_city=live_reserved_by_city,
                    )
                )
                skip_reason = getattr(self, "_last_missing_skip_reason", None)
                any_transport_dispatched = any_transport_dispatched or transport_spawned
                if extra_inputs:
                    reschedule_context.update(extra_inputs)
                wait_reasons.append(
                    {
                        "status": "waiting_resources",
                        "wait_seconds": reschedule_seconds,
                        "city_id": pending_step["city_id"],
                        "building_id": pending_step["building_id"],
                        "missing": missing,
                    }
                )
                if should_skip_now:
                    city_key = str(pending_step["city_id"] or "")
                    repeated_reason = city_skip_reasons.get(city_key)
                    if skip_reason and repeated_reason == skip_reason:
                        self.log(
                            jid,
                            "info",
                            (
                                f"[{pending_step['city_name']}] Bloqueio estrutural repetido "
                                f"({skip_reason or 'sem_eta'}); encerrando novas promocoes neste ciclo"
                            ),
                        )
                        _queue_meanwhile(pending_step, city, costs, stock, None)
                        return
                    city_skip_reasons[city_key] = str(skip_reason or "sem_eta")
                    _promote_next_pending_candidate(
                        pending_step,
                        [*ignored_step_indices, _to_int(pending_step.get("index"), 0)],
                    )
                else:
                    _queue_meanwhile(pending_step, city, costs, stock, self._last_arrival_seconds or reschedule_seconds)
                return

            ready_steps.append((pending_step, city, level_row))

        def _queue_meanwhile(main: dict[str, Any], city: dict[str, Any], main_costs: dict[str, int],
                             stock: dict[str, int], arrival: int | None) -> None:
            """N-427: while `main` waits for a resource the city builds another step, as long as it ends before the
            resource arrives (`arrival` None = nobody knows when) and leaves in stock everything `main` costs."""
            step = self._pick_meanwhile_step(
                cities, plan_steps, main, str(inputs.get("queue_strategy") or "fifo"),
                [*(inputs.get("skipped_step_indices") or []), *(inputs.get("blocked_step_indices") or []), *meanwhile_tried,
                 *[key.split(":")[-1] for key, state in dict(inputs.get("unconfirmed_steps") or {}).items()
                   if isinstance(state, dict) and _to_float(state.get("until"), 0.0) > time.time()]],
                main_costs, stock, arrival)
            city_key = str(main["city_id"] or "")
            if step is None or meanwhile_count.get(city_key, 0) >= MEANWHILE_TRIES:
                return
            meanwhile_count[city_key] = meanwhile_count.get(city_key, 0) + 1
            meanwhile_tried.add(_to_int(step.get("index"), 0))
            step["_meanwhile"] = {"main": main, "main_costs": dict(main_costs), "arrival": arrival}
            ready_steps.append((step, city, self._find_level_row(step, step["next_level"])))

        def _promote_next_pending_candidate(pending_step: dict[str, Any], ignored_indices: list[int]) -> None:
            promoted = self._pick_pending_step_for_city(
                cities,
                plan_steps,
                pending_step["city_id"],
                str(inputs.get("queue_strategy") or "fifo"),
                ignored_indices,
            )
            if promoted is None:
                return
            self.log(
                jid,
                "info",
                (
                    f"[{pending_step['city_name']}] Etapa {pending_step['building_name']} bloqueada neste ciclo; "
                    f"promovendo {promoted['building_name']} Lv {promoted['next_level']}"
                ),
            )
            _queue_pending_candidate(promoted)

        for pending in pending_steps:
            try:
                _queue_pending_candidate(pending)
            except RuntimeError as queue_exc:
                raise

        if refresh_needed:
            self._ensure_status_refresh(jid, ga_id)

        if not ready_steps and not busy_pending:
            next_wait = min(
                [int(reason.get("wait_seconds") or MIN_RECHECK_SECONDS) for reason in wait_reasons] or [MIN_RECHECK_SECONDS]
            )
            reschedule_inputs: dict[str, Any] = {}
            if any_transport_dispatched:
                reschedule_inputs["last_transport_dispatched_at"] = int(time.time())
            if reschedule_context:
                reschedule_inputs.update(reschedule_context)
            reschedule_inputs.update(self._step_marks(skipped_step_indices, blocked_step_indices))
            return RunnerResult(
                success=True,
                reschedule_seconds=next_wait,
                reschedule_inputs=reschedule_inputs or None,
                data={"status": "waiting_parallel", "waiting": wait_reasons},
            )

        # before the try: a failed login must still be able to hand this state to the retry
        _skipped_step_indices: list[int] = list(inputs.get("skipped_step_indices") or [])
        _blocked_step_indices: list[int] = list(inputs.get("blocked_step_indices") or [])
        # N-220: steps the game did not confirm — {"<city_id>:<index>": {"n": tries, "until": epoch}}
        _unconfirmed: dict[str, dict[str, Any]] = {
            str(k): dict(v) for k, v in dict(inputs.get("unconfirmed_steps") or {}).items() if isinstance(v, dict)}
        try:
            client, ga_id = self._get_client(job)
            started: list[dict[str, Any]] = []
            delays: list[int] = []
            new_waits = wait_reasons
            step_failures: list[dict[str, Any]] = []

            # Live-verify cities where snapshot indicated a building is upgrading.
            # If the game doesn't confirm it (stale snapshot after cancel or completion),
            # promote them to ready_steps instead of waiting.
            # First, try a single buildingAdvisor call to check all busy cities at once.
            advisor_active: dict[str, dict[str, Any]] = {}
            if busy_pending:
                try:
                    advisor_active = _get_active_constructions_via_advisor(client)
                    logger.debug("buildingAdvisor: %d cidades com obra ativa", len(advisor_active))
                except Exception as adv_exc:
                    logger.debug("buildingAdvisor falhou, usando fallback por cidade: %s", adv_exc)

            def _work_finished(pending, city, name, from_level, level) -> None:
                """The city is free: go on with its next step in this same cycle. What finished may be another building
                than `pending` (the next in line), so it says nothing about `pending` being done (N-444)."""
                self.log(jid, "info", f"[{_city_name(city)}] Obra concluída: {name} Lv {from_level} → {level}")
                promoted = self._pick_pending_step_for_city(
                    cities, plan_steps, pending["city_id"], str(inputs.get("queue_strategy") or "fifo"),
                    _skipped_step_indices + _blocked_step_indices)
                if promoted is None:
                    return
                self.log(jid, "info", f"[{_city_name(city)}] Promovendo proxima etapa no mesmo ciclo: "
                                      f"{promoted['building_name']} Lv {promoted['next_level']}")
                try:
                    _queue_pending_candidate(promoted)
                except RuntimeError:
                    pass

            for pending, city, upgrading in busy_pending:
                city_id_int = _to_int(pending["city_id"])
                city_id_str = str(pending["city_id"])
                upgrading_name = str(upgrading.get("building") or "?")
                upgrading_level = _to_int(upgrading.get("level"), 0)
                upgrading_position = _to_int(upgrading.get("position"), -1)
                # Use plan's display name when the upgrading building matches pending's building
                upgrading_display = (
                    pending.get("building_name") or upgrading_name
                    if upgrading_name == (pending.get("building_id") or "")
                    else upgrading_name
                )

                live_still_busy = True
                # Check advisor first (one request already made for all cities)
                if advisor_active:
                    advisor_info = advisor_active.get(city_id_str)
                    if advisor_info is None:
                        # City not in advisor — do live read to confirm before assuming free.
                        # The advisor HTML parser may miss some cities; trusting the absence
                        # blindly caused spurious "build while busy" attempts.
                        if upgrading_position >= 0:
                            try:
                                live_state = _live_city_building_state(client, city_id_int, upgrading_position)
                                if live_state and not live_state.get("is_upgrading"):
                                    live_still_busy = False
                                    refresh_needed = True
                                    self._reconcile_snapshot_building_state(
                                        ga_id=str(ga_id),
                                        city=city,
                                        position=upgrading_position,
                                        live_state=live_state,
                                    )
                                    live_level = _to_int(live_state.get("level"), 0)
                                    if live_level > upgrading_level:
                                        _work_finished(pending, city, upgrading_display, upgrading_level, live_level)
                                        continue
                                    self.log(
                                        jid, "warn",
                                        f"[{_city_name(city)}] Snapshot indicava obra ({upgrading_name} Lv {upgrading_level}) "
                                        f"mas jogo não confirma — snapshot desatualizado; retomando fila",
                                    )
                                else:
                                    logger.debug(
                                        "[%s] buildingAdvisor ausente mas leitura ao vivo confirma obra em pos=%d",
                                        _city_name(city), upgrading_position,
                                    )
                                    if live_state:
                                        live_end = _to_int(live_state.get("construction_end_at"), 0)
                                        if live_end > 0 and not upgrading.get("construction_end_at"):
                                            upgrading = dict(upgrading)
                                            upgrading["construction_end_at"] = live_end
                            except Exception as _live_exc:
                                logger.debug("[%s] Falha ao verificar estado ao vivo: %s", _city_name(city), _live_exc)
                        else:
                            live_still_busy = False
                            refresh_needed = True
                            self.log(
                                jid, "warn",
                                f"[{_city_name(city)}] Snapshot indicava obra ({upgrading_name} Lv {upgrading_level}) "
                                f"mas buildingAdvisor não confirma e posição desconhecida — retomando fila",
                            )
                    else:
                        # City present in advisor → still busy; enrich end_time if available
                        advisor_end = _to_int(advisor_info.get("end_time"), 0)
                        if advisor_end > 0 and not upgrading.get("construction_end_at"):
                            upgrading = dict(upgrading)
                            upgrading["construction_end_at"] = advisor_end
                        logger.debug(
                            "[%s] buildingAdvisor confirma obra ativa (end_time=%s)",
                            _city_name(city), advisor_info.get("end_time"),
                        )
                elif upgrading_position >= 0:
                    # Advisor unavailable — fall back to per-city page read
                    try:
                        logger.debug(
                            "[%s] Verificando estado ao vivo da obra (pos=%d) antes de aguardar",
                            _city_name(city), upgrading_position,
                        )
                        live_state = _live_city_building_state(client, city_id_int, upgrading_position)
                        if live_state and not live_state.get("is_upgrading"):
                            live_still_busy = False
                            refresh_needed = True
                            self._reconcile_snapshot_building_state(
                                ga_id=str(ga_id),
                                city=city,
                                position=upgrading_position,
                                live_state=live_state,
                            )
                            live_level = _to_int(live_state.get("level"), 0)
                            if live_level > upgrading_level:
                                _work_finished(pending, city, upgrading_display, upgrading_level, live_level)
                                continue
                            self.log(
                                jid, "warn",
                                f"[{_city_name(city)}] Snapshot indicava obra ({upgrading_name} Lv {upgrading_level}) "
                                f"mas jogo não confirma — snapshot desatualizado; retomando fila",
                            )
                        elif live_state:
                            live_end = _to_int(live_state.get("construction_end_at"), 0)
                            if live_end > 0 and not upgrading.get("construction_end_at"):
                                upgrading = dict(upgrading)
                                upgrading["construction_end_at"] = live_end
                    except Exception as live_exc:
                        logger.debug("[%s] Falha ao verificar estado ao vivo: %s", _city_name(city), live_exc)

                if live_still_busy:
                    wait_seconds = MIN_RECHECK_SECONDS
                    # Always try to read construction_end_at regardless of which building
                    # is being upgraded — city might be building something unrelated to our plan
                    construction_end_at = _to_int(upgrading.get("construction_end_at"), 0)
                    if construction_end_at > 0:
                        remaining = max(0, construction_end_at - int(time.time()))
                        wait_seconds = max(MIN_RECHECK_SECONDS, remaining + FINISH_BUFFER_SECONDS)
                    elif upgrading_name in _building_ids_to_match(pending["building_id"]):
                        # Same building type — use plan's adjusted_seconds as fallback
                        in_flight_row = self._find_level_row(pending, upgrading_level + 1)
                        if in_flight_row is not None:
                            base_adj = _to_int(in_flight_row.get("adjusted_seconds"), 0)
                            wait_seconds = max(MIN_RECHECK_SECONDS, base_adj + FINISH_BUFFER_SECONDS)
                    self.log(
                        jid, "info",
                        f"{_city_name(city)} em obra: {upgrading_display} Lv {upgrading_level} → {upgrading_level + 1} | próxima verificação em {_format_duration(wait_seconds)}",
                    )
                    new_waits.append(
                        {
                            "status": "waiting_city_busy",
                            "wait_seconds": wait_seconds,
                            "city_id": pending["city_id"],
                            "building_id": pending["building_id"],
                        }
                    )
                else:
                    # Snapshot was stale — try the upgrade
                    next_level = pending["next_level"]
                    level_row = self._find_level_row(pending, next_level)
                    if level_row is None:
                        stored_levels = [r.get("level") for r in (pending.get("level_rows") or [])]
                        self.log(
                            jid, "error",
                            f"Etapa sem custo para nivel {next_level} em {pending.get('building_name')} @ {pending.get('city_name')}. "
                            f"Niveis armazenados: {stored_levels}. Recrie o job.",
                        )
                    else:
                        ready_steps.append((pending, city, level_row))

            for pending, city, level_row in ready_steps:
                _uc_key = f"{pending['city_id']}:{_to_int(pending.get('index'), 0)}"
                _uc = _unconfirmed.get(_uc_key) or {}
                _uc_left = int(float(_uc.get("until") or 0) - time.time())
                if _uc_left > 0:
                    # N-220: the game ignored this step last time; wait out its pause before trying again
                    new_waits.append(
                        {
                            "status": "waiting_unconfirmed_backoff",
                            "wait_seconds": max(60, _uc_left),
                            "city_id": pending["city_id"],
                            "building_id": pending["building_id"],
                        }
                    )
                    continue
                try:
                    next_level = pending["next_level"]
                    building_id = _normalize_building_id(pending["building_id"])
                    city_id = _to_int(pending["city_id"])
                    current_level, position, current_entry = self._resolve_step_state(city, pending)
                    estimated_costs = self._normalize_costs(level_row.get("costs") or {})

                    if current_level >= _to_int(pending.get("target_level"), 0) > 0:
                        self.log(
                            jid,
                            "info",
                            f"Etapa concluida no jogo: {_city_name(city)} | {pending['building_name']} Lv {current_level}",
                        )
                        _skipped_idx = _to_int(pending.get("index"), 0)
                        if _skipped_idx not in _skipped_step_indices:
                            _skipped_step_indices.append(_skipped_idx)
                        if position is not None:
                            self._reconcile_snapshot_building_state(
                                ga_id=str(ga_id),
                                city=city,
                                position=position,
                                live_state={
                                    "position": position,
                                    "building": building_id,
                                    "level": current_level,
                                    "is_upgrading": False,
                                },
                            )
                        continue

                    if current_entry and bool(current_entry.get("is_upgrading")):
                        wait_seconds = max(MIN_RECHECK_SECONDS, _to_int(level_row.get("adjusted_seconds"), 0) + FINISH_BUFFER_SECONDS)
                        self.log(
                            jid,
                            "info",
                            f"{pending['building_name']} ainda esta em progresso em {_city_name(city)}; aguardando conclusao",
                        )
                        new_waits.append(
                            {
                                "status": "waiting_step_busy",
                                "wait_seconds": wait_seconds,
                                "city_id": pending["city_id"],
                                "building_id": pending["building_id"],
                            }
                        )
                        continue

                    live_debug = self._collect_live_step_debug(
                        client=client,
                        city=city,
                        pending=pending,
                        current_level=current_level,
                        next_level=next_level,
                        position=position,
                        estimated_costs=estimated_costs,
                    )
                    live_stock = live_debug["live_stock"]
                    live_costs = live_debug["live_costs"]
                    if live_costs is None and current_level > 0:
                        self.log(jid, "warn", f"[{_city_name(city)}] {pending['building_name']} Lv {next_level}: o jogo nao "
                                              "mostrou o custo da obra; usando o custo do plano")
                    meanwhile = pending.get("_meanwhile")
                    if meanwhile:
                        refusal = self._meanwhile_refusal(
                            meanwhile, live_costs or estimated_costs, live_stock,
                            live_debug.get("live_seconds") or _to_int(level_row.get("adjusted_seconds"), 0) or 10 ** 9)
                        if refusal:
                            logger.debug("[%s] %s nao cabe na espera: %s", _city_name(city), pending["building_name"], refusal)
                            _queue_meanwhile(meanwhile["main"], city, meanwhile["main_costs"], live_stock, meanwhile["arrival"])
                            continue
                        self.log(jid, "info", f"[{_city_name(city)}] Enquanto {meanwhile['main']['building_name']} "
                                              f"Lv {meanwhile['main']['next_level']} espera recurso, fazendo "
                                              f"{pending['building_name']} Lv {next_level}")
                    if live_costs is not None and not meanwhile:
                        reservation_cost_overrides[(str(pending["city_id"]), _to_int(pending.get("index"), 0))] = dict(live_costs)
                        live_reserved_by_city = self._build_live_construction_reservations(
                            cities=cities,
                            plan_steps=plan_steps,
                            support_by_city=support_by_city,
                            cost_overrides=reservation_cost_overrides,
                        )
                        live_missing = live_debug["live_missing"] or {key: 0 for key in RESOURCE_KEYS}
                        if any(amount > 0 for amount in live_missing.values()):
                            self.log(
                                jid,
                                "info",
                                f"Custo real do jogo bloqueia {pending['building_name']} | {live_debug['debug_line']}",
                            )
                            self._last_arrival_seconds = None
                            (
                                reschedule_seconds,
                                transport_spawned,
                                extra_inputs,
                                should_skip_now,
                            ) = self._unpack_missing_resources_result(
                                self._handle_missing_resources(
                                job=job,
                                pending=pending,
                                cities=cities,
                                city=city,
                                missing=live_missing,
                                support_by_city=support_by_city,
                                reserved_by_city=live_reserved_by_city,
                                )
                            )
                            skip_reason = getattr(self, "_last_missing_skip_reason", None)
                            any_transport_dispatched = any_transport_dispatched or transport_spawned
                            if extra_inputs:
                                reschedule_context.update(extra_inputs)
                            new_waits.append(
                                {
                                    "status": "waiting_real_cost_resources",
                                    "wait_seconds": reschedule_seconds,
                                    "city_id": pending["city_id"],
                                    "building_id": pending["building_id"],
                                    "estimated_costs": estimated_costs,
                                    "live_costs": live_costs,
                                    "live_stock": live_stock,
                                    "missing": live_missing,
                                }
                            )
                            if should_skip_now:
                                city_key = str(pending["city_id"] or "")
                                repeated_reason = city_skip_reasons.get(city_key)
                                if skip_reason and repeated_reason == skip_reason:
                                    self.log(
                                        jid,
                                        "info",
                                        (
                                            f"[{pending['city_name']}] Bloqueio estrutural repetido "
                                            f"({skip_reason or 'sem_eta'}); encerrando novas promocoes neste ciclo"
                                        ),
                                    )
                                    _queue_meanwhile(pending, city, live_costs, live_stock, None)
                                    continue
                                city_skip_reasons[city_key] = str(skip_reason or "sem_eta")
                                _promote_next_pending_candidate(
                                    pending,
                                    [*_skipped_step_indices, *_blocked_step_indices, _to_int(pending.get("index"), 0)],
                                )
                            else:
                                _queue_meanwhile(pending, city, live_costs, live_stock, self._last_arrival_seconds or reschedule_seconds)
                            continue

                    if current_level <= 0:
                        allowed_types = set(pending.get("slot_types") or [])
                        empty_position = None
                        preferred_position = _to_int(pending.get("preferred_position"), 0)
                        if preferred_position > 0:
                            for item in city.get("buildings") or []:
                                if _to_int(item.get("position"), -1) != preferred_position:
                                    continue
                                if str(item.get("building") or "").strip() != "empty":
                                    continue
                                slot_type = str(item.get("type") or "").strip()
                                if allowed_types and slot_type and slot_type not in allowed_types:
                                    continue
                                empty_position = preferred_position
                                break
                        if empty_position is None:
                            empty_position = _find_empty_position(city, allowed_types=allowed_types or None)
                        if empty_position is None:
                            raise RuntimeError(f"no_empty_slot:{','.join(sorted(allowed_types)) or 'any'}")

                        # Build fallback position list (preferred first, then up to 4 other empties)
                        _alt_positions = [empty_position]
                        for _item in city.get("buildings") or []:
                            if len(_alt_positions) >= 5:
                                break
                            _p = _to_int(_item.get("position"), -1)
                            if (_p >= 0 and _p != empty_position and _p not in _locked_positions(city)
                                    and str(_item.get("building") or "").strip() == "empty"):
                                _st = str(_item.get("type") or "").strip()
                                if not allowed_types or not _st or _st in allowed_types:
                                    _alt_positions.append(_p)

                        logger.debug(
                            "[%s] Entrando na cidade para construir %s; candidatos: %s",
                            _city_name(city), building_id, _alt_positions[:5],
                        )
                        # Navigate to city view — sets current city in session AND gives fresh AR
                        _cr = client._request("GET", client._server_url, params={"view": "city", "cityId": city_id})
                        logger.info("[%s] City page GET: status=%s len=%d snippet=%r", _city_name(city), _cr.status_code, len(_cr.text), _cr.text[:200])
                        _ar = re.search(r'actionRequest\s*[=:]\s*["\']([a-zA-Z0-9_\-]+)["\']', _cr.text)
                        if _ar:
                            client._action_request = _ar.group(1)
                            logger.info("[%s] Navegando para cidade (build), AR=%s...", _city_name(city), _ar.group(1)[:8])
                        else:
                            logger.warning("[%s] AR não encontrado na city page (build) — token anterior mantido. Resp: %r", _city_name(city), _cr.text[:500])

                        build_response = None
                        for _try_pos in _alt_positions:
                            try:
                                build_response = client.build(city_id=city_id, building_type=building_id, position=_try_pos)
                                empty_position = _try_pos
                                break
                            except Exception as _pos_exc:
                                _exc_str = str(_pos_exc)
                                if "position_locked" in _exc_str:
                                    self.log(jid, "info", f"[{_city_name(city)}] Slot pos={_try_pos} bloqueado por pesquisa; tentando proximo slot")
                                    continue
                                if "not available for slot" in _exc_str or "slot occupied" in _exc_str or "queue may be full" in _exc_str:
                                    self.log(jid, "info", f"[{_city_name(city)}] Slot pos={_try_pos} ocupado ou fila cheia; tentando proximo slot")
                                    continue
                                raise
                        if build_response is None:
                            # No slot accepted the build — check if building already exists elsewhere
                            # (including Lv 0 = under construction: _find_building returns pos=None only when not found)
                            _existing_level, _existing_pos = _find_building(city, building_id)
                            if _existing_pos is not None:
                                self.log(
                                    jid, "info",
                                    f"[{_city_name(city)}] {pending['building_name']} ja existe em pos={_existing_pos} lv={_existing_level}; etapa ignorada",
                                )
                                _skipped_idx = _to_int(pending.get("index"), 0)
                                if _skipped_idx not in _skipped_step_indices:
                                    _skipped_step_indices.append(_skipped_idx)
                                delays.append(90)
                                continue
                            raise RuntimeError(f"no_unlocked_slot:{building_id}")
                        live_entry = _confirm_building_state(
                            client,
                            city_id=city_id,
                            position=empty_position,
                            next_level=1,
                            building_name=pending["building_name"],
                            city_name=_city_name(city),
                            expect_build=True,
                            action_feedback=_action_feedback(build_response),
                        )
                        self.log(
                            jid,
                            "info",
                            f"Construção: {_city_name(city)} | {pending['building_name']} Lv 0 → 1"
                            f" | pos {empty_position}"
                            f" | {_format_duration(_to_int(level_row.get('adjusted_seconds'), 0))}"
                            f" | {'custo ' + _format_costs(live_costs) if live_costs else _format_costs(estimated_costs)}"
                            f" | #{pending['index']} de {len(plan_steps)}",
                        )
                        position = empty_position
                        current_level = 0
                        # Patch snapshot immediately so next run sees the ongoing construction
                        # without waiting for check_status to update it.
                        if ga_id:
                            try:
                                _end_at = _to_int((live_entry or {}).get("construction_end_at"), 0) or None
                                self._reconcile_snapshot_building_state(
                                    ga_id=str(ga_id),
                                    city=city,
                                    position=empty_position,
                                    live_state={
                                        "position": empty_position,
                                        "building": building_id,
                                        "level": 0,
                                        "is_upgrading": True,
                                        "construction_end_at": _end_at,
                                    },
                                )
                                self._apply_snapshot_resource_debit(
                                    job_id=jid,
                                    ga_id=str(ga_id),
                                    city=city,
                                    costs=estimated_costs,
                                    reason=f"construction_started:{building_id}",
                                )
                            except Exception as _patch_exc:
                                logger.debug("[%s] Snapshot patch after build failed: %s", _city_name(city), _patch_exc)
                    else:
                        if position is None:
                            raise RuntimeError("building_position_not_found")
                        self.log(
                            jid,
                            "info",
                            f"Executando etapa | {self._format_step_debug(city=city, pending=pending, current_level=current_level, next_level=next_level, position=position, estimated_costs=estimated_costs, live_costs=live_costs, live_stock=live_stock, live_missing=live_debug['live_missing'], button_state=live_debug['button_state'])}",
                        )
                        logger.debug(
                            "[%s] Entrando na cidade (city_id=%s, building=%s, pos=%d, lvl %d->%d)",
                            _city_name(city), city_id, building_id, position, current_level, next_level,
                        )
                        # Navigate to city view — sets current city in session AND gives fresh AR
                        _cr = client._request("GET", client._server_url, params={"view": "city", "cityId": city_id})
                        _ar = re.search(r'actionRequest\s*[=:]\s*["\']([a-zA-Z0-9_\-]+)["\']', _cr.text)
                        if _ar:
                            client._action_request = _ar.group(1)
                            logger.info("[%s] Navegando para cidade (upgrade), AR=%s...", _city_name(city), _ar.group(1)[:8])
                        else:
                            logger.warning("[%s] AR não encontrado na city page (upgrade) — token anterior mantido", _city_name(city))
                        logger.debug(
                            "[%s] Na cidade; consultando edificio %s na pos %d",
                            _city_name(city), building_id, position,
                        )
                        logger.debug(
                            "[%s] Enviando upgrade: city_id=%s pos=%d lvl=%d template=%s",
                            _city_name(city), city_id, position, current_level, building_id,
                        )
                        upgrade_response = client.upgrade(
                            city_id=city_id,
                            building_position=position,
                            current_level=current_level,
                            template_view=building_id,
                        )
                        logger.debug(
                            "[%s] Resposta do upgrade recebida; aguardando confirmacao",
                            _city_name(city),
                        )
                        action_feedback = _action_feedback(upgrade_response)
                        try:
                            live_entry = _confirm_building_state(
                                client,
                                city_id=city_id,
                                position=position,
                                next_level=next_level,
                                building_name=pending["building_name"],
                                city_name=_city_name(city),
                                expect_build=False,
                                action_feedback=action_feedback,
                            )
                        except RuntimeError as confirm_exc:
                            post_debug = self._collect_live_step_debug(
                                client=client,
                                city=city,
                                pending=pending,
                                current_level=current_level,
                                next_level=next_level,
                                position=position,
                                estimated_costs=estimated_costs,
                                feedback=action_feedback,
                            )
                            post_missing = post_debug["live_missing"] or {key: 0 for key in RESOURCE_KEYS}
                            if post_debug["live_costs"] is not None:
                                reservation_cost_overrides[(str(pending["city_id"]), _to_int(pending.get("index"), 0))] = dict(post_debug["live_costs"])
                                live_reserved_by_city = self._build_live_construction_reservations(
                                    cities=cities,
                                    plan_steps=plan_steps,
                                    support_by_city=support_by_city,
                                    cost_overrides=reservation_cost_overrides,
                                )
                            if any(amount > 0 for amount in post_missing.values()):
                                self.log(
                                    jid,
                                    "info",
                                    f"Upgrade rejeitado por recurso insuficiente | {post_debug['debug_line']}",
                                )
                                (
                                    reschedule_seconds,
                                    transport_spawned,
                                    extra_inputs,
                                    should_skip_now,
                                ) = self._unpack_missing_resources_result(
                                    self._handle_missing_resources(
                                    job=job,
                                    pending=pending,
                                    cities=cities,
                                    city=city,
                                    missing=post_missing,
                                    support_by_city=support_by_city,
                                    reserved_by_city=live_reserved_by_city,
                                    )
                                )
                                skip_reason = getattr(self, "_last_missing_skip_reason", None)
                                any_transport_dispatched = any_transport_dispatched or transport_spawned
                                if extra_inputs:
                                    reschedule_context.update(extra_inputs)
                                new_waits.append(
                                    {
                                        "status": "waiting_real_cost_resources",
                                        "wait_seconds": reschedule_seconds,
                                        "city_id": pending["city_id"],
                                        "building_id": pending["building_id"],
                                        "estimated_costs": estimated_costs,
                                        "live_costs": post_debug["live_costs"],
                                        "live_stock": post_debug["live_stock"],
                                        "missing": post_missing,
                                        "feedback": action_feedback,
                                    }
                                )
                                if should_skip_now:
                                    city_key = str(pending["city_id"] or "")
                                    repeated_reason = city_skip_reasons.get(city_key)
                                    if skip_reason and repeated_reason == skip_reason:
                                        self.log(
                                            jid,
                                            "info",
                                            (
                                                f"[{pending['city_name']}] Bloqueio estrutural repetido "
                                                f"({skip_reason or 'sem_eta'}); encerrando novas promocoes neste ciclo"
                                            ),
                                        )
                                        continue
                                    city_skip_reasons[city_key] = str(skip_reason or "sem_eta")
                                    _promote_next_pending_candidate(
                                        pending,
                                        [*_skipped_step_indices, *_blocked_step_indices, _to_int(pending.get("index"), 0)],
                                    )
                                continue
                            raise RuntimeError(f"{confirm_exc} | {post_debug['debug_line']}") from confirm_exc
                        self.log(
                            jid,
                            "info",
                            f"Evolução: {_city_name(city)} | {pending['building_name']} Lv {current_level} → {next_level}"
                            f" | {_format_duration(_to_int(level_row.get('adjusted_seconds'), 0))}"
                            f" | {'custo ' + _format_costs(live_costs) if live_costs else _format_costs(estimated_costs)}"
                            f" | #{pending['index']} de {len(plan_steps)}",
                        )

                    if ga_id and position is not None:
                        try:
                            _end_at = _to_int((live_entry or {}).get("construction_end_at"), 0) or None
                            self._reconcile_snapshot_building_state(
                                ga_id=str(ga_id),
                                city=city,
                                position=position,
                                live_state={
                                    "position": position,
                                    "building": building_id,
                                    "level": current_level,
                                    "is_upgrading": True,
                                    "construction_end_at": _end_at,
                                },
                            )
                            self._apply_snapshot_resource_debit(
                                job_id=jid,
                                ga_id=str(ga_id),
                                city=city,
                                costs=(live_costs or estimated_costs),
                                reason=f"upgrade_started:{building_id}:{current_level}->{next_level}",
                            )
                        except Exception as _patch_exc:
                            logger.debug("[%s] Snapshot patch after upgrade failed: %s", _city_name(city), _patch_exc)

                    # adjusted_seconds already has world/government reductions baked in
                    # from hub job creation — use it directly.
                    construction_end_at = _to_int((live_entry or {}).get("construction_end_at"), 0)
                    if construction_end_at > 0:
                        delay = max(90, construction_end_at - int(time.time()) + FINISH_BUFFER_SECONDS)
                    else:
                        base_adj = _to_int(level_row.get("adjusted_seconds"), 0)
                        delay = max(90, base_adj + FINISH_BUFFER_SECONDS)
                    delays.append(delay)
                    _unconfirmed.pop(_uc_key, None)
                    started.append(
                        {
                            "city_id": pending["city_id"],
                            "city_name": pending["city_name"],
                            "building_id": pending["building_id"],
                            "building_name": pending["building_name"],
                            "to_level": next_level,
                            "delay": delay,
                            "confirmed_level": _to_int((live_entry or {}).get("level"), 0),
                            "confirmed_upgrading": bool((live_entry or {}).get("is_upgrading")),
                        }
                    )
                except Exception as step_exc:
                    err = str(step_exc)
                    if err.startswith("no_empty_slot:") or err.startswith("no_unlocked_slot:"):
                        blocked_idx = _to_int(pending.get("index"), 0)
                        if blocked_idx not in _blocked_step_indices:
                            _blocked_step_indices.append(blocked_idx)
                        self._blocked_slots[_slot_key(pending)] = _free_positions(city, pending)
                        self.log(
                            jid,
                            "warn",
                            f"Etapa bloqueada estruturalmente: {_city_name(city)} | {pending['building_name']} | {err}",
                        )
                        new_waits.append(
                            {
                                "status": "blocked_structural",
                                "wait_seconds": TRANSPORT_RECHECK_SECONDS,
                                "city_id": pending["city_id"],
                                "building_id": pending["building_id"],
                                "error": err,
                            }
                        )
                        _promote_next_pending_candidate(pending, [*_skipped_step_indices, *_blocked_step_indices])
                        continue
                    step_failures.append(
                        {
                            "city_id": pending["city_id"],
                            "city_name": pending["city_name"],
                            "building_id": pending["building_id"],
                            "building_name": pending["building_name"],
                            "error": str(step_exc),
                        }
                    )
                    # N-220: each refusal doubles-plus the pause (5m, 15m, 45m, 2h15, then 6h), never every 5 min forever
                    _uc_n = _to_int((_unconfirmed.get(_uc_key) or {}).get("n"), 0) + 1
                    _uc_wait = min(UNCONFIRMED_MAX_WAIT_SECONDS, MIN_RECHECK_SECONDS * 3 ** (_uc_n - 1))
                    _unconfirmed[_uc_key] = {"n": _uc_n, "until": int(time.time()) + _uc_wait}
                    self.log(
                        jid,
                        "warn",
                        f"Etapa nao confirmada: {_city_name(city)} | {pending['building_name']} | {step_exc}"
                        f" | tentativa {_uc_n}; nova tentativa em {_format_duration(_uc_wait)}",
                    )
                    refresh_needed = True
                    new_waits.append(
                        {
                            "status": "waiting_refresh_after_failed_start",
                            "wait_seconds": _uc_wait,
                            "city_id": pending["city_id"],
                            "building_id": pending["building_id"],
                            "error": str(step_exc),
                        }
                    )
                    continue

            prefetched = False
            try:
                prefetched = self._prefetch_window_transport(
                    job=job,
                    client=client,
                    cities=cities,
                    plan_steps=plan_steps,
                    support_by_city=support_by_city,
                    cost_overrides=reservation_cost_overrides,
                )
            except Exception as prefetch_exc:   # the request ahead must never stop the plan
                self.log(jid, "warn", f"Pedido antecipado de transporte falhou: {prefetch_exc}")
            if ga_id:
                self.save_game_client(ga_id, client)
            self._sync_live_construction_reservations(
                job_id=jid,
                cities=cities,
                plan_steps=plan_steps,
                support_by_city=support_by_city,
                cost_overrides=reservation_cost_overrides,
            )
            if refresh_needed or step_failures:
                self._ensure_status_refresh(jid, ga_id)

            if not started:
                next_wait = min(
                    [int(reason.get("wait_seconds") or MIN_RECHECK_SECONDS) for reason in new_waits] or [MIN_RECHECK_SECONDS]
                )
                _ri_no_start: dict[str, Any] = {"unconfirmed_steps": _unconfirmed, "window_steps": getattr(self, "_window_steps", {})}
                if prefetched:
                    _ri_no_start["last_transport_dispatched_at"] = int(time.time())
                _ri_no_start.update(self._step_marks(_skipped_step_indices, _blocked_step_indices))
                return RunnerResult(
                    success=True,
                    reschedule_seconds=next_wait,
                    reschedule_inputs=_ri_no_start or None,
                    data={"status": "waiting_parallel", "waiting": new_waits, "failed_steps": step_failures},
                )

            # next_wait = earliest of: first build finishing, or resource becoming available.
            # We compute two pools separately to avoid inflating with MIN_RECHECK fallbacks
            # from cities-busy that have no meaningful ETA.
            timed_waits = [
                int(r.get("wait_seconds") or MIN_RECHECK_SECONDS)
                for r in new_waits
                if str(r.get("status") or "") not in {"blocked_structural"}
            ]
            next_wait = min(delays + timed_waits) if timed_waits else min(delays)
            now_ts = time.time()
            self.log(
                jid,
                "info",
                f"{len(started)} obra(s) iniciada(s) neste ciclo; proximo check em {next_wait}s",
            )
            _ri_started: dict[str, Any] = {"last_builds_started_at": now_ts, "unconfirmed_steps": _unconfirmed,
                                           "window_steps": getattr(self, "_window_steps", {})}
            if prefetched:
                _ri_started["last_transport_dispatched_at"] = int(now_ts)
            _ri_started.update(self._step_marks(_skipped_step_indices, _blocked_step_indices))
            return RunnerResult(
                success=True,
                reschedule_seconds=next_wait,
                reschedule_inputs=_ri_started,
                data={"status": "started_parallel", "started": started, "waiting": new_waits, "failed_steps": step_failures},
            )
        except Exception as exc:
            retry = self._retry_after_transient_failure(
                jid, exc, _skipped_step_indices, _blocked_step_indices, _unconfirmed)
            if retry is not None:
                return retry
            self.log(jid, "error", f"Plano de construcao falhou: {exc}")
            return RunnerResult(success=False, data={"error": str(exc)})

    def _check_step_marks(self, jid: str, inputs: dict[str, Any], cities: list[dict[str, Any]],
                          plan_steps: list[dict[str, Any]]) -> dict[str, Any]:
        """N-444: a step marked done or without a slot is checked against the city; the game's level is what counts.

        Back to the queue: a building that stands below its target; a new building marked done that is not in the
        city; a step that had no slot and now has one it was not refused on."""
        skipped = [_to_int(i, 0) for i in inputs.get("skipped_step_indices") or []]
        blocked = [_to_int(i, 0) for i in inputs.get("blocked_step_indices") or []]
        self._had_step_marks = bool(skipped or blocked)
        self._blocked_slots = {str(key): list(value) for key, value in dict(inputs.get("blocked_slots") or {}).items()
                               if isinstance(value, (list, tuple))}
        back: list[str] = []
        for step in plan_steps:
            index = _to_int(step.get("index"), 0)
            city = _find_city(cities, step["city_id"]) if index in skipped or index in blocked else None
            if city is None:
                continue
            level, position, _entry = self._resolve_step_state(city, step)
            if level >= _to_int(step.get("target_level"), 0):
                continue
            built = position is not None and level > 0
            new = step["mode"] == "new" and not built
            single = not _building_ids_to_match(step["building_id"]) & MULTI_INSTANCE_BUILDINGS
            keep = True
            if index in skipped and (built or (new and single)):
                skipped = [i for i in skipped if i != index]
                keep = False
            if index in blocked:
                free = set(_free_positions(city, step)) - {_to_int(p, -1) for p in self._blocked_slots.get(_slot_key(step), [])}
                keep = not (built or (new and free))
                if not keep:
                    blocked = [i for i in blocked if i != index]
                    self._blocked_slots.pop(_slot_key(step), None)
            elif not keep and new and not _free_positions(city, step):
                blocked.append(index)                          # not done, but there is nowhere to build it
                keep = True
            if not keep:
                back.append(f"{_city_name(city)}: {step['building_name']} Lv {level}/{step['target_level']}")
        if back:
            shown = " | ".join(back[:12]) + (f" | e mais {len(back) - 12}" if len(back) > 12 else "")
            self.log(jid, "info", f"Etapas que voltaram para a fila ({len(back)}): {shown}")
        return {"skipped_step_indices": skipped, "blocked_step_indices": blocked}

    def _step_marks(self, skipped: list[int], blocked: list[int]) -> dict[str, Any]:
        """What the next cycle has to know about the steps; an emptied list is sent too, or the hub keeps the old one."""
        had = getattr(self, "_had_step_marks", False)
        out: dict[str, Any] = {}
        if skipped or had:
            out["skipped_step_indices"] = skipped
        if blocked or had:
            out["blocked_step_indices"] = blocked
        slots = getattr(self, "_blocked_slots", None)
        if slots:
            out["blocked_slots"] = slots
        return out

    def _retry_after_transient_failure(
        self,
        jid: str,
        exc: Exception,
        skipped: list[int],
        blocked: list[int],
        unconfirmed: dict[str, dict[str, Any]],
    ) -> RunnerResult | None:
        """A dropped connection, an expired session, maintenance, a rate limit, a proxy failure or a
        slow blackbox should not stop the plan for good: try again in 5-15 min and keep what the
        cycles already learned about the steps. Any other error still stops the plan."""
        # imported here: test loaders stub game_client with only its constants
        import requests
        from game_client.exceptions import MaintenanceError, ProxyError, RateLimitError, SessionExpiredError

        transient = (isinstance(exc, (requests.ConnectionError, requests.Timeout, ConnectionError, TimeoutError,
                                      SessionExpiredError, MaintenanceError, RateLimitError, ProxyError))
                     or "Blackbox nao ficou pronto" in str(exc))
        if not transient:
            return None
        delay = random.randint(300, 900)
        self.log(jid, "warn", f"Plano de construcao interrompido ({type(exc).__name__}: {exc}); "
                              f"nova tentativa em {delay // 60} min")
        retry_inputs: dict[str, Any] = {"unconfirmed_steps": unconfirmed}
        retry_inputs.update(self._step_marks(skipped, blocked))
        return RunnerResult(success=False, reschedule_seconds=delay, reschedule_inputs=retry_inputs,
                            data={"error": str(exc), "transient": True})

    @staticmethod
    def _normalized_plan(inputs: dict[str, Any]) -> list[dict[str, Any]]:
        raw_steps = inputs.get("construction_plan_steps") or inputs.get("construction_plan_json") or []
        out: list[dict[str, Any]] = []
        if not isinstance(raw_steps, list):
            return out
        for idx, step in enumerate(raw_steps, start=1):
            if not isinstance(step, dict):
                continue
            city_id = str(step.get("city_id") or step.get("city") or "").strip()
            building_id = str(step.get("building_id") or step.get("building_type") or "").strip()
            if not city_id or not building_id:
                continue
            # N-108: "build this first, until this level", in order inside the city. The mark is
            # put on the step by the hub panel; it used to be dropped here.
            priority_order = _to_int(step.get("priority_order"), 0)
            if priority_order <= 0 and step.get("priority") is True:
                priority_order = 1
            priority_level = (_to_int(step.get("priority_level"), 0) or _to_int(step.get("target_level"), 0)) if priority_order > 0 else 0
            out.append({
                "index": _to_int(step.get("index"), idx),
                "priority_order": priority_order,
                "priority_level": priority_level,
                "city_id": city_id,
                "city_name": str(step.get("city_name") or city_id),
                "building_id": building_id,
                "building_name": str(step.get("building_name") or building_id),
                "building_position": _to_int(step.get("building_position"), 0),
                "mode": str(step.get("mode") or "upgrade"),
                "slot_types": [str(x).strip() for x in (step.get("slot_types") or []) if str(x).strip()],
                "preferred_position": _to_int(step.get("preferred_position"), 0),
                "target_level": _to_int(step.get("target_level"), 0),
                "level_rows": step.get("level_rows") or [],
            })
        return out

    @staticmethod
    def _resolve_step_state(city: dict[str, Any], step: dict[str, Any]) -> tuple[int, int | None, dict[str, Any] | None]:
        if str(step.get("mode") or "upgrade") == "new":
            preferred_position = _to_int(step.get("preferred_position"), 0)
            slot_entry = _get_building_entry_at_position(city, preferred_position) if preferred_position > 0 else None
            if slot_entry and str(slot_entry.get("building") or "").strip() in _building_ids_to_match(step["building_id"]):
                return _to_int(slot_entry.get("level"), 0), _to_int(slot_entry.get("position"), 0), slot_entry
            # The preferred_position slot doesn't show this building (empty, or a stale
            # snapshot, or taken by another building of the plan). Only fall back to searching
            # the whole city for buildings the game allows at most one of per city — for the ones
            # Ikariam lets you build several of (warehouse, dump, port), matching a different,
            # unrelated instance elsewhere would make a "new" step at an actually-empty slot look
            # already done. See N-56. N-444: any other building built on another slot was not
            # recognised and stayed at level 1.
            if not _building_ids_to_match(step["building_id"]) & MULTI_INSTANCE_BUILDINGS:
                current_level, position = _find_building(city, step["building_id"])
                current_entry = _get_building_entry(city, step["building_id"])
                if position is not None:
                    return current_level, position, current_entry
            return 0, preferred_position if preferred_position > 0 else None, None

        building_position = _to_int(step.get("building_position"), 0)
        if building_position > 0:
            slot_entry = _get_building_entry_at_position(city, building_position)
            if slot_entry and str(slot_entry.get("building") or "").strip() in _building_ids_to_match(step["building_id"]):
                return _to_int(slot_entry.get("level"), 0), _to_int(slot_entry.get("position"), 0), slot_entry
            return 0, None, None
        current_level, position = _find_building(city, step["building_id"])
        current_entry = _get_building_entry(city, step["building_id"])
        return current_level, position, current_entry

    def _reconcile_snapshot_building_state(
        self,
        *,
        ga_id: str,
        city: dict[str, Any],
        position: int,
        live_state: dict[str, Any] | None,
    ) -> None:
        if position < 0:
            return
        live = live_state or {}
        live_building = str(live.get("building") or "").strip()
        if not live_building or live_building == "empty":
            patch = {"building": "empty", "level": 0, "is_upgrading": False, "construction_end_at": None}
        else:
            patch = {
                "building": live_building,
                "level": _to_int(live.get("level"), 0),
                "is_upgrading": bool(live.get("is_upgrading")),
                "construction_end_at": _to_int(live.get("construction_end_at"), 0) or None,
            }

        entry = _get_building_entry_at_position(city, position)
        if entry is not None:
            entry.update(patch)
            if patch["construction_end_at"] is None:
                entry.pop("construction_end_at", None)

        self.hub.patch_snapshot_building(
            game_account_id=ga_id,
            city_id=str(city.get("id") or ""),
            position=position,
            patch=patch,
        )

    def _apply_snapshot_resource_debit(
        self,
        *,
        job_id: str,
        ga_id: str,
        city: dict[str, Any],
        costs: dict[str, int] | None,
        reason: str,
    ) -> None:
        if not ga_id or not isinstance(costs, dict):
            return
        if not any(_to_int(costs.get(key), 0) > 0 for key in RESOURCE_KEYS):
            return

        resource_patch = {
            "wood": max(0, _to_int(city.get("wood"), 0) - _to_int(costs.get("wood"), 0)),
            "wine": max(0, _to_int(city.get("wine"), 0) - _to_int(costs.get("wine"), 0)),
            "marble": max(0, _to_int(city.get("marble"), 0) - _to_int(costs.get("marble"), 0)),
            "crystal": max(0, _to_int(city.get("crystal"), 0) - _to_int(costs.get("glas"), 0)),
            "sulfur": max(0, _to_int(city.get("sulfur"), 0) - _to_int(costs.get("sulfur"), 0)),
        }

        city["wood"] = resource_patch["wood"]
        city["wine"] = resource_patch["wine"]
        city["marble"] = resource_patch["marble"]
        city["crystal"] = resource_patch["crystal"]
        city["sulfur"] = resource_patch["sulfur"]

        current_resources = city.get("current_resources")
        if not isinstance(current_resources, dict):
            current_resources = {}
            city["current_resources"] = current_resources
        current_resources["0"] = resource_patch["wood"]
        current_resources["1"] = resource_patch["wine"]
        current_resources["2"] = resource_patch["marble"]
        current_resources["3"] = resource_patch["crystal"]
        current_resources["4"] = resource_patch["sulfur"]

        self.hub.patch_snapshot_resources(
            game_account_id=ga_id,
            city_id=str(city.get("id") or ""),
            resources=resource_patch,
        )
        self.log(
            job_id,
            "debug",
            f"Snapshot de recursos debitado: cidade={_city_name(city)} | motivo={reason} | {_format_costs(costs)}",
        )

    @staticmethod
    def _format_step_debug(
        *,
        city: dict[str, Any],
        pending: dict[str, Any],
        current_level: int,
        next_level: int,
        position: int | None,
        estimated_costs: dict[str, int] | None = None,
        live_costs: dict[str, int] | None = None,
        live_stock: dict[str, int] | None = None,
        live_missing: dict[str, int] | None = None,
        button_state: dict[str, Any] | None = None,
        feedback: str = "",
    ) -> str:
        parts = [
            f"cidade={_city_name(city)}",
            f"city_id={city.get('id')}",
            f"predio={pending.get('building_name')}",
            f"building_id={pending.get('building_id')}",
            f"pos={position if position is not None else '?'}",
            f"nivel={current_level}->{next_level}",
        ]
        if estimated_costs is not None:
            parts.append(f"estimado={_format_costs(estimated_costs)}")
        if live_costs is not None:
            parts.append(f"custo_real={_format_costs(live_costs)}")
        if live_stock is not None:
            parts.append(f"estoque_real={_format_costs(live_stock)}")
        if live_missing is not None:
            parts.append(f"faltando={_format_costs(live_missing)}")
        if button_state:
            parts.append(
                "botao_upgrade="
                f"found:{bool(button_state.get('button_found'))}"
                f"/enabled:{bool(button_state.get('button_enabled'))}"
            )
        if feedback:
            parts.append(f"feedback={feedback}")
        return " | ".join(parts)

    def _get_live_step_costs(
        self,
        *,
        client,
        city_id: int,
        pending: dict[str, Any],
        current_level: int,
        position: int | None,
        city: dict[str, Any] | None = None,
    ) -> dict[str, int] | None:
        if current_level <= 0 and str(pending.get("mode") or "") == "new":
            # N-220: a new building has no sidebar — its real cost is on the empty-slot screen
            return self._get_live_build_costs(
                client=client, city_id=city_id, pending=pending, position=_new_build_position(city, pending))
        if position is None or current_level <= 0:
            return None
        _ensure_city_context(client, city_id)
        template_view = _normalize_building_id(str(pending.get("building_id") or "city"))
        try:
            resp = client._request(
                "GET",
                client._server_url,
                params={
                    "view": template_view,
                    "cityId": str(city_id),
                    "position": str(position),
                    "backgroundView": "city",
                    "currentCityId": str(city_id),
                    "ajax": "1",
                },
                headers={
                    "Accept": "text/plain, */*; q=0.01",
                    "X-Requested-With": "XMLHttpRequest",
                },
            )
        except Exception as exc:
            logger.debug("Failed to load live sidebar for %s in city %s: %s", template_view, city_id, exc)
            return None
        html = _extract_ajax_html(resp.text)
        if not html:
            return None
        costs = _parse_live_sidebar_costs(html)
        self._live_step_seconds = _parse_live_sidebar_seconds(html)
        return costs if any(costs.values()) else None

    def _get_live_build_costs(
        self,
        *,
        client,
        city_id: int,
        pending: dict[str, Any],
        position: int | None,
    ) -> dict[str, int] | None:
        """N-220: read (never build) the empty slot's screen and take the wanted building's cost from it."""
        if position is None:
            return None
        _ensure_city_context(client, city_id)
        try:
            resp = client._request(
                "GET",
                client._server_url,
                params={
                    "view": "buildingGround",
                    "cityId": str(city_id),
                    "position": str(position),
                    "backgroundView": "city",
                    "currentCityId": str(city_id),
                    "actionRequest": client._action_request,
                    "ajax": "1",
                },
                headers={
                    "Accept": "text/plain, */*; q=0.01",
                    "X-Requested-With": "XMLHttpRequest",
                },
            )
        except Exception as exc:
            logger.debug("Failed to load buildingGround for city %s pos %s: %s", city_id, position, exc)
            return None
        try:
            for cmd in json.loads(resp.text):
                if isinstance(cmd, (list, tuple)) and len(cmd) >= 2 and cmd[0] == "updateGlobalData" and isinstance(cmd[1], dict):
                    if cmd[1].get("actionRequest"):
                        client._action_request = str(cmd[1]["actionRequest"])
                    break
        except Exception:
            pass
        return _parse_build_ground_costs(_extract_ajax_html(resp.text), str(pending.get("building_id") or ""))

    def _get_live_step_button_state(
        self,
        *,
        client,
        city_id: int,
        pending: dict[str, Any],
        current_level: int,
        position: int | None,
    ) -> dict[str, Any] | None:
        if position is None or current_level <= 0:
            return None
        _ensure_city_context(client, city_id)
        template_view = _normalize_building_id(str(pending.get("building_id") or "city"))
        try:
            resp = client._request(
                "GET",
                client._server_url,
                params={
                    "view": template_view,
                    "cityId": str(city_id),
                    "position": str(position),
                    "backgroundView": "city",
                    "currentCityId": str(city_id),
                    "ajax": "1",
                },
                headers={
                    "Accept": "text/plain, */*; q=0.01",
                    "X-Requested-With": "XMLHttpRequest",
                },
            )
        except Exception as exc:
            logger.debug("Failed to load live button state for %s in city %s: %s", template_view, city_id, exc)
            return None
        html = _extract_ajax_html(resp.text)
        if not html:
            return None
        return _parse_live_sidebar_button_state(html)

    def _collect_live_step_debug(
        self,
        *,
        client,
        city: dict[str, Any],
        pending: dict[str, Any],
        current_level: int,
        next_level: int,
        position: int | None,
        estimated_costs: dict[str, int] | None = None,
        feedback: str = "",
    ) -> dict[str, Any]:
        city_id = _to_int(pending.get("city_id"), 0)
        live_stock = _live_city_stock_from_game(client, city_id) or _city_stock(city)
        self._live_step_seconds = None
        live_costs = self._get_live_step_costs(
            client=client,
            city_id=city_id,
            pending=pending,
            current_level=current_level,
            position=position,
            city=city,
        )
        button_state = self._get_live_step_button_state(
            client=client,
            city_id=city_id,
            pending=pending,
            current_level=current_level,
            position=position,
        )
        live_missing = None
        if live_costs is not None:
            live_missing = {key: max(0, live_costs[key] - live_stock.get(key, 0)) for key in RESOURCE_KEYS}
        return {
            "city_id": city_id,
            "current_level": current_level,
            "next_level": next_level,
            "position": position,
            "estimated_costs": estimated_costs,
            "live_costs": live_costs,
            "live_stock": live_stock,
            "live_missing": live_missing,
            "live_seconds": self._live_step_seconds,
            "button_state": button_state,
            "feedback": feedback,
            "debug_line": self._format_step_debug(
                city=city,
                pending=pending,
                current_level=current_level,
                next_level=next_level,
                position=position,
                estimated_costs=estimated_costs,
                live_costs=live_costs,
                live_stock=live_stock,
                live_missing=live_missing,
                button_state=button_state,
                feedback=feedback,
            ),
        }

    @staticmethod
    def _pick_pending_step(cities: list[dict[str, Any]], plan_steps: list[dict[str, Any]]) -> dict[str, Any] | None:
        for step in sorted(plan_steps, key=lambda item: (_to_int(item.get("index"), 0), str(item.get("city_id")))):
            city = _find_city(cities, step["city_id"])
            if city is None:
                continue
            current_level, _, _ = ConstructionPlanRunner._resolve_step_state(city, step)
            target_level = _to_int(step.get("target_level"), 0)
            if current_level >= target_level > 0:
                continue
            pending = dict(step)
            pending["current_level"] = current_level
            pending["next_level"] = max(1, current_level + 1)
            return pending
        return None

    @classmethod
    def _pick_pending_steps(
        cls,
        cities: list[dict[str, Any]],
        plan_steps: list[dict[str, Any]],
        queue_strategy: str = "fifo",
        skipped_step_indices: list[int] | None = None,
    ) -> list[dict[str, Any]]:
        _skipped = set(skipped_step_indices or [])
        candidates_by_city: dict[str, list[dict[str, Any]]] = {}
        city_order: list[str] = []
        for step in sorted(plan_steps, key=lambda item: (_to_int(item.get("index"), 0), str(item.get("city_id")))):
            if _to_int(step.get("index"), 0) in _skipped:
                continue
            city_id = str(step.get("city_id") or "")
            if not city_id:
                continue
            city = _find_city(cities, city_id)
            if city is None:
                pending = dict(step)
                pending["current_level"] = 0
                pending["next_level"] = max(1, _to_int(step.get("target_level"), 1))
            else:
                current_level, _, _ = cls._resolve_step_state(city, step)
                target_level = _to_int(step.get("target_level"), 0)
                if current_level >= target_level > 0:
                    continue
                pending = dict(step)
                pending["current_level"] = current_level
                pending["next_level"] = max(1, current_level + 1)
            if city_id not in candidates_by_city:
                candidates_by_city[city_id] = []
                city_order.append(city_id)
            candidates_by_city[city_id].append(pending)

        strategy = str(queue_strategy or "fifo").strip().lower()
        selected: list[dict[str, Any]] = []
        for city_id in city_order:
            selected_step = cls._pick_pending_step_for_city(
                cities,
                plan_steps,
                city_id,
                strategy,
                skipped_step_indices,
            )
            if selected_step is not None:
                selected.append(selected_step)
        return selected

    @classmethod
    def _pick_pending_step_for_city(
        cls,
        cities: list[dict[str, Any]],
        plan_steps: list[dict[str, Any]],
        city_id: str,
        queue_strategy: str = "fifo",
        skipped_step_indices: list[int] | None = None,
    ) -> dict[str, Any] | None:
        _skipped = set(skipped_step_indices or [])
        city_candidates: list[dict[str, Any]] = []
        city_id = str(city_id or "")
        if not city_id:
            return None
        for step in sorted(plan_steps, key=lambda item: (_to_int(item.get("index"), 0), str(item.get("city_id")))):
            if str(step.get("city_id") or "") != city_id:
                continue
            if _to_int(step.get("index"), 0) in _skipped:
                continue
            city = _find_city(cities, city_id)
            if city is None:
                pending = dict(step)
                pending["current_level"] = 0
                pending["next_level"] = max(1, _to_int(step.get("target_level"), 1))
            else:
                current_level, _, _ = cls._resolve_step_state(city, step)
                target_level = _to_int(step.get("target_level"), 0)
                if current_level >= target_level > 0:
                    continue
                pending = dict(step)
                pending["current_level"] = current_level
                pending["next_level"] = max(1, current_level + 1)
            city_candidates.append(pending)

        if not city_candidates:
            return None
        return cls._first_of(_find_city(cities, city_id), city_candidates, queue_strategy, cities)

    @classmethod
    def _first_of(cls, city, city_candidates: list[dict[str, Any]], queue_strategy: str, cities) -> dict[str, Any]:
        """The step a city builds first, of the ones that still have a level to build."""
        # Priorizado pelo usuario (painel): vem antes de qualquer estrategia.
        # Until a prioritized step reaches its level the city builds nothing else, even when
        # another step could start sooner; with several, the lowest order goes first.
        priority_candidates = [
            c for c in city_candidates
            if _to_int(c.get("priority_order"), 0) > 0
            and _to_int(c.get("current_level"), 0) < (_to_int(c.get("priority_level"), 0) or _to_int(c.get("target_level"), 0))
        ]
        if priority_candidates:
            return sorted(
                priority_candidates,
                key=lambda step: (_to_int(step.get("priority_order"), 0), _to_int(step.get("index"), 0)),
            )[0]

        strategy = str(queue_strategy or "fifo").strip().lower()
        if strategy in ("eta_first", "smart"):
            city_candidates = sorted(
                city_candidates,
                key=lambda step: cls._pending_step_score(city, step, strategy, cities),
            )
        return city_candidates[0]

    @classmethod
    def _pick_meanwhile_step(cls, cities, plan_steps, main, queue_strategy, ignored, main_costs, stock, arrival):
        """N-427: the best step of the city that fits while `main` waits. A step the user put first holds the city."""
        if _to_int(main.get("priority_order"), 0) > 0:
            return None
        city = _find_city(cities, main["city_id"])
        skip = {_to_int(index, 0) for index in ignored} | {_to_int(main.get("index"), 0)}
        fits = []
        for step in plan_steps:
            if str(step.get("city_id") or "") != str(main["city_id"]) or _to_int(step.get("index"), 0) in skip:
                continue
            level, position, _entry = cls._resolve_step_state(city, step)
            if position is not None and position == cls._resolve_step_state(city, main)[1]:
                continue                                       # another stage of the same building
            if level >= _to_int(step.get("target_level"), 0) > 0:
                continue
            if level <= 0 and _to_int(main.get("current_level"), 0) <= 0:
                continue                                       # it could take the free spot the main one needs
            pending = {**step, "current_level": level, "next_level": max(1, level + 1)}
            row = cls._find_level_row(pending, pending["next_level"])
            if row is None or cls._meanwhile_refusal({"main_costs": main_costs, "arrival": arrival},
                                                     cls._normalize_costs(row.get("costs") or {}), stock,
                                                     _to_int(row.get("adjusted_seconds"), 0)):
                continue
            fits.append(pending)
        strategy = str(queue_strategy or "fifo").strip().lower()
        by_index = lambda step: _to_int(step.get("index"), 0)
        order = (lambda step: cls._pending_step_score(city, step, strategy, cities)) if strategy in ("eta_first", "smart") else by_index
        return min(fits, key=order, default=None)

    @staticmethod
    def _meanwhile_refusal(meanwhile: dict[str, Any], costs: dict[str, int], stock: dict[str, int], seconds: int) -> str:
        """Why a step cannot go while the main one waits ("" = it can)."""
        for key in RESOURCE_KEYS:
            left = max(0, int(stock.get(key, 0) or 0) - int(meanwhile["main_costs"].get(key, 0) or 0))
            if int(costs.get(key, 0) or 0) > left:
                return f"{key} guardado"
        if meanwhile["arrival"] is not None and seconds + FINISH_BUFFER_SECONDS > meanwhile["arrival"]:
            return "termina depois do recurso chegar"
        return ""

    @classmethod
    def _pending_step_score(
        cls,
        city: dict[str, Any] | None,
        step: dict[str, Any],
        strategy: str = "eta_first",
        all_cities: list[dict[str, Any]] | None = None,
    ) -> tuple[int | float, ...]:
        import math
        next_level = _to_int(step.get("next_level"), 1)
        level_row = cls._find_level_row(step, next_level)
        if city is None or level_row is None:
            return (9_999_999, 9_999_999, 9_999_999, _to_int(step.get("index"), 0))
        costs = cls._normalize_costs(level_row.get("costs") or {})
        stock = _city_stock(city)
        missing_total = sum(max(0, costs[key] - stock.get(key, 0)) for key in RESOURCE_KEYS)
        adjusted_seconds = max(0, _to_int(level_row.get("adjusted_seconds"), 0))
        cost_sum = sum(max(0, costs[key]) for key in RESOURCE_KEYS)
        if strategy == "smart":
            # base_seconds is the raw ika-tools reference time (Chronos-independent).
            # adjusted_seconds was projected at plan-creation time with a future Chronos
            # level, making builds planned for later appear artificially fast (e.g. 1s).
            # Using base_seconds gives a stable, current baseline for comparison.
            base_seconds = max(0, _to_int(level_row.get("base_seconds"), adjusted_seconds))
            cost_penalty = math.log10(1 + cost_sum) * 3600
            if missing_total > 0:
                missing_by_key = {key: max(0, costs[key] - stock.get(key, 0)) for key in RESOURCE_KEYS}
                if not cls._missing_can_be_sourced(city, missing_by_key, all_cities or []):
                    # Resources unobtainable anywhere — fall back to eta_first behaviour
                    return (9_999_999, adjusted_seconds, cost_sum, _to_int(step.get("index"), 0))
                composite = base_seconds + missing_total * 2 + cost_penalty
            else:
                composite = base_seconds + cost_penalty
            return (composite, _to_int(step.get("index"), 0))
        # eta_first (default): usa base_seconds (estavel, independente de Chronos)
        # em vez de adjusted_seconds, que pode vir inflado/deflacionado pela
        # simulacao de Chronos futuro feita na criacao do plano.
        base_seconds = max(0, _to_int(level_row.get("base_seconds"), adjusted_seconds))
        return (missing_total, base_seconds, cost_sum, _to_int(step.get("index"), 0))

    @staticmethod
    def _missing_can_be_sourced(
        city: dict[str, Any],
        missing: dict[str, int],
        all_cities: list[dict[str, Any]],
    ) -> bool:
        """Return True if all missing resources can be obtained (local production or donor city)."""
        prod = _city_prod_per_hour(city)
        city_id = str(city.get("id") or "")
        for key, amount in missing.items():
            if amount <= 0:
                continue
            if prod.get(key, 0) > 0:
                continue  # local production will cover it eventually
            has_donor = any(
                _city_stock(c).get(key, 0) > 0
                for c in all_cities
                if str(c.get("id") or "") != city_id
            )
            if not has_donor:
                return False
        return True

    @staticmethod
    def _find_level_row(step: dict[str, Any], level: int) -> dict[str, Any] | None:
        for row in step.get("level_rows") or []:
            if _to_int(row.get("level"), 0) == int(level):
                return row
        return None

    @staticmethod
    def _normalize_costs(raw_costs: dict[str, Any]) -> dict[str, int]:
        return {key: _to_int(raw_costs.get(key), 0) for key in RESOURCE_KEYS}

    @staticmethod
    def _unpack_missing_resources_result(
        result: tuple[int, bool, dict[str, Any] | None, bool] | tuple[int, bool, dict[str, Any] | None, bool, str | None],
    ) -> tuple[int, bool, dict[str, Any] | None, bool]:
        if len(result) >= 4:
            return result[0], result[1], result[2], result[3]
        raise ValueError("invalid _handle_missing_resources result")

    def _handle_missing_resources(
        self,
        *,
        job: dict[str, Any],
        pending: dict[str, Any],
        cities: list[dict[str, Any]],
        city: dict[str, Any],
        missing: dict[str, int],
        support_by_city: dict[str, dict[str, int]],
        reserved_by_city: dict[str, dict[str, dict[str, int]]] | None = None,
    ) -> tuple[int, bool, dict[str, Any] | None, bool]:
        """Returns (reschedule_seconds, transport_was_dispatched, reschedule_inputs, should_skip_city_step_now)."""
        jid = job["job_id"]
        inputs = job.get("inputs") or {}
        auto_transport = bool(inputs.get("auto_transport", True))
        target_city_id = str(city.get("id") or "")
        snapshot = self._get_snapshot(jid, job.get("game_account_id")) if job.get("game_account_id") else None
        base_snapshot = dict((snapshot or {}).get("base_snapshot") or {})

        # N-317: what is on its way counts for this level only when it arrives before the level could start anyway
        # (before a merchant ship sent now would); a freighter hours away is for the levels ahead
        arrival_horizon = (max(_city_busy_seconds(city), self._fastest_ship_seconds(cities, city))
                           + ARRIVAL_TOLERANCE_SECONDS)
        existing_support = self._support_arriving_by(target_city_id, arrival_horizon, support_by_city, own_ships=True)
        all_support = support_by_city.get(target_city_id) or _empty_resource_map()
        later_bits = [
            f"{field}={int(all_support.get(field, 0)) - int(existing_support.get(field, 0))}"
            for field in ("wood", "wine", "marble", "crystal", "sulfur")
            if int(all_support.get(field, 0)) - int(existing_support.get(field, 0)) > 0
        ]
        if later_bits:
            self.log(
                jid,
                "info",
                (
                    f"Carga a caminho de {pending['city_name']} chega depois de quando {pending['building_name']} "
                    f"Lv {pending['next_level']} pode comecar; fica para os niveis seguintes: {', '.join(later_bits)}"
                ),
            )
        existing_support_open = any(int(amount or 0) > 0 for amount in existing_support.values())
        raw_missing = dict(missing)
        adjusted_missing = {
            key: max(0, int(missing.get(key, 0)) - int(existing_support.get(SNAPSHOT_RESOURCE_TO_INPUT.get(key, key), 0)))
            for key in RESOURCE_KEYS
        }
        if existing_support_open:
            support_bits = []
            for resource_key in ("wood", "wine", "marble", "crystal", "sulfur"):
                amount = int(existing_support.get(resource_key, 0))
                if amount > 0:
                    support_bits.append(f"{resource_key}={amount}")
            if support_bits:
                self.log(
                    jid,
                    "info",
                    f"Suporte em aberto para {pending['city_name']} abatido do calculo: {', '.join(support_bits)}",
                )
        missing = adjusted_missing

        # If existing support already covers all missing resources, just wait for it to arrive (N-317: wake when it
        # gets there, not on a fixed interval).
        if not any(amount > 0 for amount in missing.values()):
            wake = self._support_wake_seconds(target_city_id, arrival_horizon)
            self.log(
                jid,
                "info",
                (
                    f"Suporte em transito ja cobre {pending['building_name']} em {pending['city_name']}; aguardando chegada"
                    + (f" (~{_format_duration(wake)})" if wake is not None else "")
                ),
            )
            self._last_missing_skip_reason = None
            if wake is None:
                return TRANSPORT_RECHECK_SECONDS, False, None, False
            return max(MIN_RECHECK_SECONDS, wake + FINISH_BUFFER_SECONDS), False, None, False

        if existing_support_open:
            uncovered_bits = []
            for resource_key in RESOURCE_KEYS:
                amount = int(missing.get(resource_key, 0))
                if amount > 0:
                    uncovered_bits.append(f"{resource_key}={amount}")
            if uncovered_bits:
                self.log(
                    jid,
                    "info",
                    (
                        f"{pending['city_name']} ainda com suporte parcial em aberto; "
                        f"faltante descoberto atual: {', '.join(uncovered_bits)}"
                    ),
                )

        wait_seconds = self._estimate_local_wait_seconds(city, missing)
        if wait_seconds:
            self.log(
                jid,
                "info",
                f"{pending['city_name']} ainda sem recurso para {pending['building_name']}; ETA local estimado em {wait_seconds}s"
                f" | falta: {_format_costs(missing)}",
            )

        if auto_transport:
            try:
                aid = job["account_id"]
                ga_id = job.get("game_account_id")
                creds = self.resolve_credentials(aid, {}, game_account_id=ga_id)
                if creds:
                    client = self.get_or_login_game_client(jid, aid, ga_id, creds)
                    incoming_wait, why = self._arrival_worth_waiting(
                        client=client, city_id=str(city.get("id")), need=missing, support_by_city=support_by_city,
                        horizon_seconds=arrival_horizon)
                    if why:
                        self.log(jid, "info", f"{pending['city_name']}: {why}; pedindo agora")
                    if incoming_wait:
                        # N-428: what arrives now may not be everything the work waits for
                        self._last_arrival_seconds = self._uncovered_wait(cities, city, {
                            key: amount - self._extra_arriving.get(key, 0) for key, amount in missing.items()})
                        self.log(
                            jid,
                            "info",
                            (
                                f"Ja existe transporte em rota para {pending['city_name']} "
                                f"({city.get('id')}); aguardando {incoming_wait}s antes de pedir nova remessa"
                            ),
                        )
                        if ga_id:
                            self.save_game_client(ga_id, client)
                        self._last_missing_skip_reason = None
                        return max(MIN_RECHECK_SECONDS, incoming_wait + FINISH_BUFFER_SECONDS), False, {
                            "resource_wait_reason": "incoming_transport",
                        }, False
                    if ga_id:
                        self.save_game_client(ga_id, client)
            except Exception as exc:
                self.log(jid, "warn", f"Nao foi possivel verificar transportes em rota: {exc}")

            transported = self._spawn_transport_cover(
                job_id=jid,
                cities=cities,
                target_city=city,
                pending=pending,
                missing=raw_missing,          # N-317: the portions take off what arrives in time themselves
                support_by_city=support_by_city,
                reserved_by_city=reserved_by_city or {},
                game_account_id=str(job.get("game_account_id") or ""),
                freighter_threshold=max(0, _to_int(inputs.get("freighter_threshold", 30000), 30000)),
                transport_round_to=max(0, _to_int(inputs.get("transport_round_to", 100), 100)),
            )
            if transported:
                ship_eta = (getattr(self, "_ship_eta_by_city", None) or {}).get(target_city_id)
                self.log(
                    jid,
                    "info",
                    (
                        f"Suporte logistico criado para {pending['city_name']} | aguardando transporte antes da proxima obra"
                        + (f" (~{_format_duration(ship_eta)})" if ship_eta else "")
                    ),
                )
                self._last_missing_skip_reason = None
                wake = max(MIN_RECHECK_SECONDS, ship_eta + FINISH_BUFFER_SECONDS) if ship_eta else TRANSPORT_RECHECK_SECONDS
                return wake, True, {
                    "resource_wait_reason": "transport_support_opened",
                }, False

            if existing_support_open:
                self.log(
                    jid,
                    "info",
                    (
                        f"{pending['city_name']} ainda aguarda remessas abertas para "
                        f"{pending['building_name']}; reavaliando apos o ciclo logistico"
                    ),
                )
                self._last_missing_skip_reason = None
                self._last_arrival_seconds = self._uncovered_wait(cities, city, missing)
                return TRANSPORT_RECHECK_SECONDS, False, {
                    "resource_wait_reason": "partial_support_pending",
                }, False

            small = {key: amount for key, amount in (getattr(self, "_small_surplus_skipped", None) or {}).items() if amount > 0}
            if small:
                self.log(
                    jid,
                    "info",
                    (
                        f"{pending['city_name']}: as outras cidades só têm sobra pequena "
                        f"({', '.join(f'{k}={v}' for k, v in small.items())}); "
                        "esperando juntar uma carga que valha o navio"
                    ),
                )
                self._last_missing_skip_reason = None
                self._last_arrival_seconds = self._uncovered_wait(cities, city, missing)
                return TRANSPORT_RECHECK_SECONDS, False, {"resource_wait_reason": "donor_small_surplus"}, False

            if getattr(self, "_resting_donors", None):
                # N-437: another city has it and only lacks action points; buying now would pay for what is coming
                self._last_missing_skip_reason = None
                self._last_arrival_seconds = self._uncovered_wait(cities, city, missing)
                back = seconds_to_next_point(getattr(self, "_trips_snapshot", None), self._resting_donor_ids)
                wait = max(MIN_RECHECK_SECONDS, min(TRANSPORT_RECHECK_SECONDS, back or TRANSPORT_RECHECK_SECONDS))
                return wait, False, {"resource_wait_reason": "donor_action_points"}, False

            donor_wait = self._estimate_donor_wait_seconds(
                cities=cities,
                target_city_id=target_city_id,
                needed=missing,
            )
            if donor_wait:
                self.log(
                    jid,
                    "info",
                    f"{pending['city_name']} sem doador imediato; ETA estimado de cidade doadora em {donor_wait}s",
                )

            # No donor city available — try buying from the public market
            if bool(inputs.get("auto_market_buy", True)):
                # Never pay based on the snapshot alone: it may predate a delivery (N-84).
                live_missing = self._live_missing_before_market(job=job, city=city, pending=pending, missing=missing)
                if live_missing is not None:
                    if not any(amount > 0 for amount in live_missing.values()):
                        self.log(
                            jid,
                            "info",
                            f"Estoque real de {pending['city_name']} ja cobre {pending['building_name']}; "
                            "o snapshot estava desatualizado. Nenhuma compra feita; reavaliando.",
                        )
                        self._last_missing_skip_reason = None
                        return MIN_RECHECK_SECONDS, False, {"resource_wait_reason": "live_stock_covers"}, False
                    missing = live_missing
                try:
                    ga_id = job.get("game_account_id")
                    if ga_id:
                        terms = self._public_market_state(job)["terms"]
                        internal_closed = terms.get("open") and not terms.get("internal_open", True)
                        market_eta, extra_inputs, market_reason = (None, None, None) if internal_closed else self._try_cover_with_internal_market(
                            jid=jid,
                            ga_id=str(ga_id),
                            target_city=city,
                            pending=pending,
                            missing=missing,
                            level_rows=pending.get("level_rows") or [],
                            base_snapshot=base_snapshot,
                        )
                        if market_eta is not None:
                            self._last_missing_skip_reason = None
                            return max(market_eta, TRANSPORT_RECHECK_SECONDS), False, extra_inputs, False
                        # N-350: nothing from the hub's accounts -- buy from other players, within the plan's limits
                        public_eta, public_inputs = self._try_cover_with_public_market(
                            job=job, cities=cities, target_city=city, pending=pending, missing=missing,
                        )
                        if public_eta is not None:
                            self._last_missing_skip_reason = None
                            return max(public_eta, MIN_RECHECK_SECONDS), False, public_inputs, False
                        if market_reason == "buyer_below_min_gold":
                            gold_wait = self._estimate_market_gold_wait_seconds(base_snapshot=base_snapshot, detail=extra_inputs or {})
                            if gold_wait:
                                self.log(
                                    jid,
                                    "info",
                                    f"{pending['city_name']} aguardando ouro para mercado interno; ETA estimado em {gold_wait}s",
                                )
                                intervention = self._maybe_request_market_intervention(
                                    job=job,
                                    cities=cities,
                                    city=city,
                                    pending=pending,
                                    missing=missing,
                                    wait_reason="market_gold_eta",
                                    eta_seconds=gold_wait,
                                    market_detail=extra_inputs or {},
                                    base_snapshot=base_snapshot,
                                )
                                if intervention:
                                    pending_recheck = self.get_system_setting_int(
                                        "construction_market_intervention_pending_recheck_seconds",
                                        30 * 60,
                                    )
                                    self.log(
                                        jid,
                                        "info",
                                        (
                                            f"{pending['city_name']} com intervenção de mercado "
                                            f"{intervention.get('status')}; recheck em {pending_recheck}s"
                                        ),
                                    )
                                    self._last_missing_skip_reason = None
                                    return pending_recheck, False, {
                                        "market_wait_reason": "buyer_below_min_gold",
                                        "market_intervention_request_id": intervention.get("request_id"),
                                        "market_intervention_status": intervention.get("status"),
                                    }, False
                                self._last_missing_skip_reason = None
                                return max(MIN_RECHECK_SECONDS, gold_wait + FINISH_BUFFER_SECONDS), False, {
                                    "market_wait_reason": "buyer_below_min_gold",
                                }, False
                except Exception as exc:
                    self.log(jid, "warn", f"Mercado interno falhou: {exc}")

            if donor_wait:
                intervention = self._maybe_request_market_intervention(
                    job=job,
                    cities=cities,
                    city=city,
                    pending=pending,
                    missing=missing,
                    wait_reason="donor_eta",
                    eta_seconds=donor_wait,
                    market_detail=None,
                    base_snapshot=base_snapshot,
                )
                if intervention:
                    pending_recheck = self.get_system_setting_int(
                        "construction_market_intervention_pending_recheck_seconds",
                        30 * 60,
                    )
                    self.log(
                        jid,
                        "info",
                        (
                            f"{pending['city_name']} com intervenção de mercado "
                            f"{intervention.get('status')}; recheck em {pending_recheck}s"
                        ),
                    )
                    self._last_missing_skip_reason = None
                    self._last_arrival_seconds = _shortest(wait_seconds, donor_wait)
                    return pending_recheck, False, {
                        "resource_wait_reason": "donor_eta",
                        "market_intervention_request_id": intervention.get("request_id"),
                        "market_intervention_status": intervention.get("status"),
                    }, False
                self._last_missing_skip_reason = None
                self._last_arrival_seconds = _shortest(wait_seconds, donor_wait)
                return max(MIN_RECHECK_SECONDS, donor_wait + FINISH_BUFFER_SECONDS), False, {
                    "resource_wait_reason": "donor_eta",
                }, False

        if wait_seconds:
            intervention = self._maybe_request_market_intervention(
                job=job,
                cities=cities,
                city=city,
                pending=pending,
                missing=missing,
                wait_reason="local_eta",
                eta_seconds=wait_seconds,
                market_detail=None,
                base_snapshot=base_snapshot,
            )
            if intervention:
                pending_recheck = self.get_system_setting_int(
                    "construction_market_intervention_pending_recheck_seconds",
                    30 * 60,
                )
                self.log(
                    jid,
                    "info",
                    (
                        f"{pending['city_name']} com intervenção de mercado "
                        f"{intervention.get('status')}; recheck em {pending_recheck}s"
                    ),
                )
                self._last_missing_skip_reason = None
                self._last_arrival_seconds = wait_seconds
                return pending_recheck, False, {
                    "resource_wait_reason": "local_eta",
                    "market_intervention_request_id": intervention.get("request_id"),
                    "market_intervention_status": intervention.get("status"),
                }, False
            self._last_missing_skip_reason = None
            return max(MIN_RECHECK_SECONDS, wait_seconds + FINISH_BUFFER_SECONDS), False, {
                "resource_wait_reason": "local_eta",
            }, False

        self.log(
            jid,
            "warn",
            f"{pending['city_name']} sem recurso suficiente para {pending['building_name']} e sem ETA local confiavel"
            f" | falta: {_format_costs(missing)}",
        )
        self._last_missing_skip_reason = "resource_stall_no_eta"
        return TRANSPORT_RECHECK_SECONDS, False, None, True

    # Resource index mapping matching game_client constants
    _RESOURCE_KEY_TO_IDX = {"wood": 0, "wine": 1, "marble": 2, "glas": 3, "sulfur": 4}

    def _live_missing_before_market(
        self,
        *,
        job: dict[str, Any],
        city: dict[str, Any],
        pending: dict[str, Any],
        missing: dict[str, int],
    ) -> dict[str, int] | None:
        """What is really missing, from the city's stock in the game (None = could not read).

        `missing` came from the snapshot stock; the difference between the snapshot
        and the game is applied to it. The real stock also goes to the snapshot, so
        the next cycle and the panels stop working with the old numbers.
        """
        jid = job["job_id"]
        ga_id = job.get("game_account_id")
        city_id = _to_int(city.get("id"), 0)
        if not ga_id or city_id <= 0:
            return None
        try:
            creds = self.resolve_credentials(job["account_id"], {}, game_account_id=ga_id)
            if not creds:
                return None
            client = self.get_or_login_game_client(jid, job["account_id"], ga_id, creds)
            live_stock = _live_city_stock_from_game(client, city_id)
            self.save_game_client(ga_id, client)
        except Exception as exc:
            self.log(jid, "warn", f"Nao foi possivel conferir o estoque real de {pending['city_name']} antes do mercado: {exc}")
            return None
        if not live_stock:
            return None

        snapshot_stock = _city_stock(city)
        live_missing = {
            key: max(0, _to_int(missing.get(key), 0) + _to_int(snapshot_stock.get(key), 0) - _to_int(live_stock.get(key), 0))
            if _to_int(missing.get(key), 0) > 0 else 0
            for key in RESOURCE_KEYS
        }
        changed = [
            f"{key}: snapshot {_to_int(snapshot_stock.get(key), 0)} -> jogo {_to_int(live_stock.get(key), 0)}"
            for key in RESOURCE_KEYS
            if _to_int(missing.get(key), 0) > 0 and _to_int(snapshot_stock.get(key), 0) != _to_int(live_stock.get(key), 0)
        ]
        if changed:
            self.log(jid, "info", f"Estoque real de {pending['city_name']} difere do snapshot | {' | '.join(changed)}")
        try:
            self.hub.patch_snapshot_resources(
                str(ga_id),
                city_id,
                resources={
                    "wood": _to_int(live_stock.get("wood"), 0),
                    "wine": _to_int(live_stock.get("wine"), 0),
                    "marble": _to_int(live_stock.get("marble"), 0),
                    "crystal": _to_int(live_stock.get("glas", live_stock.get("crystal")), 0),
                    "sulfur": _to_int(live_stock.get("sulfur"), 0),
                },
            )
        except Exception as exc:
            self.log(jid, "warn", f"Nao foi possivel gravar o estoque real de {pending['city_name']} no snapshot: {exc}")
        return live_missing

    def _try_cover_with_internal_market(
        self,
        *,
        jid: str,
        ga_id: str,
        target_city: dict[str, Any],
        pending: dict[str, Any],
        missing: dict[str, int],
        level_rows: list[dict[str, Any]],
        base_snapshot: dict[str, Any] | None = None,
    ) -> tuple[int | None, dict[str, Any] | None, str | None]:
        """Create internal market orders for the missing resources.

        Finds the account's branchOffice city, fetches offers, calculates a buffered
        buy amount (next level + 1 extra if possible, else ×1.20), buys the cheapest
        offers in order, then transports to the target city if needed.

        Returns the estimated ETA in seconds until resources arrive, or None on failure.
        """
        target_city_id = _to_int(target_city.get("id"))
        next_level = _to_int(pending.get("next_level"), 1)
        level_rows_sorted = sorted(level_rows, key=lambda r: _to_int(r.get("level"), 0))
        next_rows = [r for r in level_rows_sorted if _to_int(r.get("level"), 0) >= next_level]
        costs_after = self._normalize_costs((next_rows[1].get("costs") or {}) if len(next_rows) > 1 else {})

        created_any = False
        for resource_key, needed in missing.items():
            if needed <= 0:
                continue
            resource_idx = self._RESOURCE_KEY_TO_IDX.get(resource_key)
            if resource_idx is None:
                continue

            extra = costs_after.get(resource_key, 0)
            buy_amount = needed + extra if extra > 0 else math.ceil(needed * 1.20)
            # one minimum for every order: a purchase of a few dozen units costs a
            # whole market round trip for nothing (N-84)
            min_batch = max(1, self.get_system_setting_int("internal_market_min_batch", INTERNAL_MARKET_MIN_BATCH))
            buy_amount = max(buy_amount, min_batch)
            try:
                order = self.hub.create_market_order(
                    game_account_id=ga_id,
                    resource_idx=resource_idx,
                    amount=buy_amount,
                    unit_price=0,
                    preferred_buyer_city_id=target_city_id,
                    target_city_id=target_city_id,
                    source_job_id=jid,
                    source_action_code=1002,
                    source_reason="construction_missing_resources",
                    reason_detail=(
                        f"{pending['city_name']} | {pending['building_name']} | "
                        f"missing {resource_key}={needed} for level {next_level}"
                    ),
                    missing_resource_keys=resource_key,
                )
            except Exception as exc:
                self.log(jid, "warn", f"Nao foi possivel criar ordem interna para {resource_key}: {exc}")
                continue

            granted = _to_int((order or {}).get("amount"), buy_amount) if order and order.get("ok") else 0
            if not order or not order.get("ok"):
                error_code = str((order or {}).get("error") or "").strip()
                detail = str((order or {}).get("detail") or "").strip()
                reason_map = {
                    "buyer_below_min_gold": "ouro abaixo do market_min_gold",
                    "buyer_without_branch_office": "sem cidade compradora com Branch Office",
                    "no_visible_market_city": "sem cidade compradora com alcance de mercado para o vendedor",
                    "no_seller": "sem vendedor elegivel",
                    "existing_active_order": "ja existe ordem ativa para esta cidade/recurso",
                }
                self.log(
                    jid,
                    "warn",
                    f"Mercado interno indisponivel para {resource_key} "
                    f"(cidade={pending['city_name']}, falta={needed}, pedido={buy_amount}, "
                    f"motivo={reason_map.get(error_code, error_code or 'falha desconhecida')}"
                        f"{f', detalhe={detail}' if detail else ''})",
                )
                if error_code == "buyer_below_min_gold":
                    return None, self._parse_market_detail(detail), error_code
                if error_code == "existing_active_order":
                    return TRANSPORT_RECHECK_SECONDS, {"existing_order": detail}, error_code
                continue

            created_any = True
            self.log(
                jid,
                "info",
                f"Mercado interno: ordem {order.get('order_id')} criada para {resource_key} "
                f"x{granted} em {pending['city_name']} (faltando {needed}"
                + (f"; pedido {buy_amount}, o vendedor so comporta {granted} agora" if granted < buy_amount else "")
                + ")",
            )

        if not created_any:
            return None, None, None

        self.log(
            jid,
            "info",
            f"Mercado interno solicitado para {pending['city_name']}; aguardando compra e possivel redistribuicao",
        )
        return TRANSPORT_RECHECK_SECONDS, {"last_market_order_requested_at": int(time.time())}, None

    def _public_market_state(self, job: dict[str, Any]) -> dict[str, Any]:
        """N-350: the account's general and internal market terms, asked once per cycle (an old hub: {})."""
        state = getattr(self, "_public_market", None)
        if state is None:
            try:
                terms = self.hub.get_public_market_terms(str(job.get("game_account_id") or "")) or {}
            except Exception as exc:
                logger.debug("[%s] general market terms not read: %s", job.get("job_id"), exc)
                terms = {}
            state = self._public_market = {"terms": terms}
        return state

    def _try_cover_with_public_market(
        self,
        *,
        job: dict[str, Any],
        cities: list[dict[str, Any]],
        target_city: dict[str, Any],
        pending: dict[str, Any],
        missing: dict[str, int],
    ) -> tuple[int | None, dict[str, Any] | None]:
        """N-350 Mercado geral, for an account open to it on the market page: ask the hub for an order per missing
        resource -- what the level lacks, up to what the next two levels lack, at least 5.000, never more than the
        warehouse holds. The purchase job (812) buys it in as many trips as the free ships need.
        Returns (seconds to wait, inputs) while an order is open, or (None, None)."""
        jid = job["job_id"]
        if not self._public_market_state(job)["terms"].get("open"):
            return None, None
        name = str(pending.get("city_name") or _city_name(target_city))
        city_id = _to_int(target_city.get("id"), 0)
        next_level = _to_int(pending.get("next_level"), 1)
        rows = sorted(pending.get("level_rows") or [], key=lambda r: _to_int(r.get("level"), 0))
        following = [r for r in rows if _to_int(r.get("level"), 0) > next_level]
        costs_after = self._normalize_costs((following[0].get("costs") or {}) if following else {})
        stock = _city_stock(target_city)
        capacity = max(0, _to_int(target_city.get("warehouse_capacity"), 0))
        labels = {"wood": "madeira", "wine": "vinho", "marble": "marmore", "glas": "cristal", "sulfur": "enxofre"}
        reasons = {"closed": "conta fechada para o mercado geral", "no_branch_office": "conta sem Posto Comercial",
                   "cooldown": "compra parada ha pouco", "invalid": "pedido invalido"}
        waiting: list[str] = []
        for key in RESOURCE_KEYS:
            need = _to_int(missing.get(key), 0)
            if need <= 0:
                continue
            target = max(need + max(0, costs_after.get(key, 0)), PUBLIC_MARKET_MIN_ORDER)
            if capacity:
                target = max(need, min(target, capacity - _to_int(stock.get(key), 0)))
            try:
                order = self.hub.create_public_market_order(
                    game_account_id=str(job.get("game_account_id") or ""), target_city_id=city_id,
                    resource_idx=self._RESOURCE_KEY_TO_IDX[key], amount_needed=need, amount_target=target,
                    source_job_id=jid, purpose=f"{pending.get('building_name') or ''} Lv {next_level}".strip(),
                ) or {}
            except Exception as exc:
                self.log(jid, "warn", f"[{name}] Mercado geral: pedido de {labels[key]} nao feito ({exc})")
                continue
            if order.get("ok"):
                if order.get("created"):
                    waiting.append(f"{labels[key]} {target:,}".replace(",", "."))
                elif order.get("joined"):
                    waiting.append(f"{labels[key]} (junto da compra que ja esta em andamento)")
                else:
                    waiting.append(f"{labels[key]} (em andamento)")
            else:
                error = str(order.get("error") or "")
                detail = str(order.get("detail") or "")
                self.log(jid, "info", f"[{name}] Mercado geral sem compra de {labels[key]}: "
                         f"{reasons.get(error, error or 'recusado')}" + (f" ({detail})" if detail else ""))
        if not waiting:
            return None, None
        self.log(jid, "info", f"[{name}] Mercado geral: comprando {', '.join(waiting)} para {pending.get('building_name')} "
                 f"Lv {next_level}; o plano espera a carga")
        return TRANSPORT_RECHECK_SECONDS, {"last_public_market_order_at": int(time.time())}

    MAX_TRANSPORT_DONORS = 3

    def _spawn_transport_cover(
        self,
        *,
        job_id: str,
        cities: list[dict[str, Any]],
        target_city: dict[str, Any],
        pending: dict[str, Any],
        missing: dict[str, int],
        support_by_city: dict[str, dict[str, int]],
        reserved_by_city: dict[str, dict[str, dict[str, int]]] | None = None,
        game_account_id: str = "",
        freighter_threshold: int = 30000,
        transport_round_to: int = 100,
    ) -> bool:
        """What the level that can't start lacks, and the level after it, each with when it is needed (N-317)."""
        reserved_by_city = reserved_by_city or {}
        self._small_surplus_skipped = {}
        self._resting_donors = []
        stock = _city_stock(target_city)
        next_level = int(pending["next_level"])
        levels: list[tuple[str, dict[str, int], int]] = []
        for row in pending.get("level_rows") or []:
            level = _to_int(row.get("level"), 0)
            if level < next_level:
                continue
            costs = self._normalize_costs(row.get("costs") or {})
            if level == next_level:
                # the live shortfall wins over the plan's costs (the preview may hide a resource), but only for what is
                # really missing: lifting a resource the city has to "stock" made the next level look short of it
                # (200 wood asked by cities holding 66k, back and forth - N-363)
                costs = {key: max(costs[key], stock.get(key, 0) + _to_int(missing.get(key), 0))
                         if _to_int(missing.get(key), 0) > 0 else costs[key] for key in RESOURCE_KEYS}
            levels.append((f"Lv {level}", costs, max(0, _to_int(row.get("adjusted_seconds"), 0))))
            if len(levels) >= RESERVATION_WINDOW_LEVELS:
                break
        if not levels:
            return False
        target_name = str(pending.get("city_name") or _city_name(target_city))
        portions = self._transport_portions(
            job_id=job_id, cities=cities, city=target_city, levels=levels, support_by_city=support_by_city,
            round_to=transport_round_to, city_name=target_name, building_name=str(pending.get("building_name") or ""),
        )
        if not portions:
            return False
        return self._cover_transport_need(
            job_id=job_id,
            cities=cities,
            target_city=target_city,
            target_name=target_name,
            portions=portions,
            support_by_city=support_by_city,
            reserved_by_city=reserved_by_city,
            game_account_id=game_account_id,
            freighter_threshold=freighter_threshold,
            transport_round_to=transport_round_to,
        )

    @staticmethod
    def _fastest_ship_seconds(cities: list[dict[str, Any]], city: dict[str, Any]) -> int:
        """N-317: the soonest a merchant ship sent now from another city could arrive (estimate)."""
        target_id = str(city.get("id") or "")
        best: int | None = None
        for other in cities:
            if str(other.get("id") or "") == target_id:
                continue
            seconds = route_travel_seconds(other, city)
            if seconds is not None and (best is None or seconds < best):
                best = seconds
        return best if best is not None else UNKNOWN_SHIP_SECONDS

    def _support_arriving_by(self, city_id: str, seconds: int, support_by_city: dict[str, dict[str, int]],
                             *, own_ships: bool = False) -> dict[str, int]:
        """N-317: the plan's own shipments to city_id that arrive within `seconds` (input field names). Support whose
        timing the cycle doesn't know (no entry for it) counts as arriving now, as before.
        N-462: with `own_ships` every merchant shipment counts, whenever it arrives: one still waiting for a ship is
        ahead of any other asked now, so asking again brings nothing sooner and only piles up in the queue."""
        entries = (getattr(self, "_support_entries_by_city", None) or {}).get(str(city_id)) or []
        cities = getattr(self, "_cycle_cities", None) or []
        known = _empty_resource_map()
        out = _empty_resource_map()
        for entry in entries:
            resources = entry.get("resources") if isinstance(entry.get("resources"), dict) else {}
            arrives = (own_ships and not entry.get("use_freighters")) or _support_arrival_seconds(entry, cities) <= seconds
            for field in out:
                amount = _to_int(resources.get(field), 0)
                known[field] += amount
                if arrives:
                    out[field] += amount
        total = support_by_city.get(str(city_id)) or {}
        for field in out:
            out[field] += max(0, _to_int(total.get(field), 0) - known[field])
        return out

    def _support_wake_seconds(self, city_id: str, seconds: int) -> int | None:
        """N-317: when the last of the plan's shipments arriving within `seconds` gets there; with none that soon,
        when the first merchant ship does (N-462). None: none known."""
        entries = (getattr(self, "_support_entries_by_city", None) or {}).get(str(city_id)) or []
        cities = getattr(self, "_cycle_cities", None) or []
        arrivals = [(_support_arrival_seconds(entry, cities), bool(entry.get("use_freighters"))) for entry in entries]
        soon = [value for value, _freighter in arrivals if value <= seconds]
        if soon:
            return max(soon)
        return min((value for value, freighter in arrivals if not freighter), default=None)

    def _warn_warehouse(self, job_id: str, city_name: str, label: str, key: str, cost: int, capacity: int) -> None:
        warned = getattr(self, "_warehouse_warned", None)
        if warned is None:
            warned = self._warehouse_warned = set()
        if (city_name, label, key) in warned:
            return
        warned.add((city_name, label, key))
        self.log(
            job_id,
            "warn",
            (
                f"Armazem de {city_name} nao comporta {label}: precisa {cost:,} de {key} e cabe {capacity:,}. "
                "Esse recurso nao e pedido; aumente o armazem antes desse nivel"
            ),
        )

    def _transport_portions(
        self,
        *,
        job_id: str,
        cities: list[dict[str, Any]],
        city: dict[str, Any],
        levels: list[tuple[str, dict[str, int], int]],
        support_by_city: dict[str, dict[str, int]],
        round_to: int,
        city_name: str = "",
        building_name: str = "",
        min_first: int = 1,
    ) -> list[tuple[int, str, dict[str, int]]]:
        """N-317: [(seconds until needed, level label, what to bring)] for the next levels of a city, in build order.

        A level needs its resources when it can start: when the city's construction slot is free and, if it lacks
        something, not before a merchant ship sent now arrives. A shipment already on its way counts only for the
        levels that start after it arrives (a freighter hours away is for the levels ahead, never for the one that
        could start now), so nothing is asked twice for the same level. Nothing is brought beyond what the warehouse
        holds; a level that costs more than the warehouse holds is reported instead of asked for."""
        city_id = str(city.get("id") or "")
        city_name = city_name or _city_name(city)
        stock = _city_stock(city)
        capacity = max(0, _to_int(city.get("warehouse_capacity"), 0))
        ship_seconds = self._fastest_ship_seconds(cities, city)
        start = _city_busy_seconds(city)
        cumulative = {key: 0 for key in RESOURCE_KEYS}
        consumed = {key: 0 for key in RESOURCE_KEYS}
        requested = {key: 0 for key in RESOURCE_KEYS}
        portions: list[tuple[int, str, dict[str, int]]] = []
        for index, (label, costs, duration) in enumerate(levels):
            label_full = f"{building_name} {label}".strip()
            horizon = max(start, ship_seconds) + ARRIVAL_TOLERANCE_SECONDS
            arrived = self._support_arriving_by(city_id, horizon, support_by_city, own_ships=True)
            minimum = max(1, min_first if index == 0 else round_to)
            need = {key: 0 for key in RESOURCE_KEYS}
            lacking = False
            for key in RESOURCE_KEYS:
                cost = max(0, _to_int(costs.get(key), 0))
                cumulative[key] += cost
                held = stock.get(key, 0) + arrived[SNAPSHOT_RESOURCE_TO_INPUT[key]] + requested[key]
                short = max(0, cumulative[key] - held)
                if short <= 0:
                    continue
                lacking = True
                if capacity > 0:
                    if cost > capacity:
                        self._warn_warehouse(job_id, city_name, label_full, key, cost, capacity)
                        continue
                    # what the city holds when a ship sent now unloads: everything brought so far minus only what
                    # levels already started by then have spent (a level waiting for cargo hasn't spent anything)
                    short = min(short, max(0, capacity - (held - consumed[key])))
                if short >= minimum:
                    need[key] = short
                    requested[key] += short
            if any(need.values()):
                portions.append((start, label_full, need))
            level_start = max(start, ship_seconds) if lacking else start
            if level_start < ship_seconds:
                for key in RESOURCE_KEYS:
                    consumed[key] += max(0, _to_int(costs.get(key), 0))
            start = level_start + max(0, int(duration or 0))
        return portions

    def _arrival_worth_waiting(
        self,
        *,
        client: Any,
        city_id: str,
        need: dict[str, int],
        support_by_city: dict[str, dict[str, int]],
        horizon_seconds: int | None = None,
    ) -> tuple[int | None, str]:
        """N-312: (seconds to wait, why) when a transport arriving soon brings something still missing beyond what the
        plan itself already counts on; (None, why) when nothing on its way changes the request. What is coming and
        for what is known (the game lists each transport's cargo), so a transport with other resources, or the plan's
        own shipments already counted, don't hold the request. N-317: "soon" is before a merchant ship sent now would
        arrive; a freighter hours away is for the levels ahead and never holds the level that can start."""
        arrivals = incoming_cargo_to_city(client, city_id)
        if not arrivals:
            return None, ""
        horizon = UNKNOWN_SHIP_SECONDS + ARRIVAL_TOLERANCE_SECONDS if horizon_seconds is None else int(horizon_seconds)
        plan_soon = self._support_arriving_by(city_id, horizon, support_by_city)
        soon = [(wait, cargo) for wait, cargo in arrivals if wait <= horizon]
        soon_total = {key: sum(cargo.get(key, 0) for _w, cargo in soon) for key in RESOURCE_KEYS}
        self._extra_arriving = {key: max(0, soon_total[key] - plan_soon[SNAPSHOT_RESOURCE_TO_INPUT[key]]) for key in RESOURCE_KEYS}
        waits = []
        for wait, cargo in soon:
            for key in RESOURCE_KEYS:
                field = SNAPSHOT_RESOURCE_TO_INPUT[key]
                if _to_int(need.get(key), 0) > 0 and cargo.get(key, 0) > 0 and soon_total[key] > plan_soon[field]:
                    waits.append(wait)
                    break
        if waits:
            return max(60, min(waits)), ""
        lacking = ", ".join(key for key in RESOURCE_KEYS if _to_int(need.get(key), 0) > 0)
        coming = sorted({key for _w, cargo in arrivals for key, amount in cargo.items() if amount > 0})
        return None, (f"{len(arrivals)} transporte(s) a caminho ({', '.join(coming) or 'sem carga lida'}) "
                      f"nao trazem o que falta ({lacking}) a tempo")

    def _cover_transport_need(
        self,
        *,
        job_id: str,
        cities: list[dict[str, Any]],
        target_city: dict[str, Any],
        target_name: str,
        portions: list[tuple[int, str, dict[str, int]]],
        support_by_city: dict[str, dict[str, int]],
        reserved_by_city: dict[str, dict[str, dict[str, int]]],
        game_account_id: str,
        freighter_threshold: int,
        transport_round_to: int,
    ) -> bool:
        """Pick donor cities for what the portions need and spawn the shipments. True when something was sent.
        N-317: each donor's share is split over the portions in build order, so the earliest level is served first
        and each part keeps when it is needed (it decides between merchant ship and freighter)."""
        transport_need = {key: sum(_to_int(need.get(key), 0) for _d, _l, need in portions) for key in RESOURCE_KEYS}
        # N-45: pick a primary donor exactly as before — a single donor that fully
        # (or mostly) covers the need behaves identically to before this note. Only
        # when it DOESN'T fully cover do we fall back to additional donor cities
        # (up to MAX_TRANSPORT_DONORS total) for the remainder, instead of giving up
        # on whatever the single best donor couldn't supply.
        target_id = str(target_city.get("id"))
        resting = [city for city in cities if _out_of_action_points(city) and str(city.get("id")) != target_id
                   and self._score_donor_candidate(city, transport_need, reserved_by_city) > 0]
        if resting:
            self._resting_donors = [_city_name(city) for city in resting]
            self._resting_donor_ids = [str(city.get("id")) for city in resting]
            self.log(job_id, "info", f"{target_name}: {', '.join(self._resting_donors)} sem pontos de ação; não envia agora")
            cities = [city for city in cities if not _out_of_action_points(city)]
        remaining_need = dict(transport_need)
        used_donor_ids: set[str] = set()
        contributions: list[tuple[dict[str, Any], dict[str, int]]] = []
        setting = getattr(self, "get_system_setting_int", None)
        min_partial = max(0, setting("construction_min_partial_shipment", TRANSPORT_MIN_PARTIAL_DEFAULT)
                          if setting else TRANSPORT_MIN_PARTIAL_DEFAULT)
        small: dict[str, int] = {}
        self._small_surplus_skipped = small

        primary_donor = self._pick_donor_city(
            cities=cities,
            target_city_id=target_id,
            needed=remaining_need,
            reserved_by_city=reserved_by_city,
        )
        tried: set[str] = set()
        if primary_donor is not None:
            tried.add(str(primary_donor.get("id") or ""))
            taken = self._take_donor_contribution(
                primary_donor, remaining_need, reserved_by_city, transport_round_to, min_partial, small,
            )
            if taken:
                contributions.append((primary_donor, taken))
                used_donor_ids.add(str(primary_donor.get("id") or ""))
                for key, amount in taken.items():
                    remaining_need[key] = max(0, remaining_need[key] - amount)

        if any(amount > 0 for amount in remaining_need.values()) and len(contributions) < self.MAX_TRANSPORT_DONORS:
            fallback_candidates = sorted(
                (
                    city for city in cities
                    if str(city.get("id") or "") not in used_donor_ids | tried
                    and str(city.get("id") or "") != target_id
                ),
                key=lambda city: self._score_donor_candidate(city, remaining_need, reserved_by_city),
                reverse=True,
            )
            for candidate in fallback_candidates:
                if len(contributions) >= self.MAX_TRANSPORT_DONORS:
                    break
                if not any(amount > 0 for amount in remaining_need.values()):
                    break
                taken = self._take_donor_contribution(
                    candidate, remaining_need, reserved_by_city, transport_round_to, min_partial, small,
                )
                if not taken:
                    continue
                contributions.append((candidate, taken))
                used_donor_ids.add(str(candidate.get("id") or ""))
                for key, amount in taken.items():
                    remaining_need[key] = max(0, remaining_need[key] - amount)

        if not contributions:
            self.log(job_id, "warn", f"Nenhuma cidade doadora com sobra util para {target_name}")
            return False

        multi_donor = len(contributions) > 1
        still_wanted = [dict(need) for _d, _l, need in portions]
        for donor, amounts in contributions:
            left = dict(amounts)
            parts: list[tuple[int, dict[str, int]]] = []
            for (deadline, _label, _need), wanted in zip(portions, still_wanted):
                part: dict[str, int] = {}
                for key in RESOURCE_KEYS:
                    take = min(left.get(key, 0), _to_int(wanted.get(key), 0))
                    if take > 0:
                        part[key] = take
                        left[key] -= take
                        wanted[key] -= take
                if part:
                    parts.append((deadline, part))
            extra = {key: amount for key, amount in left.items() if amount > 0}     # the rounding up
            if extra:
                if parts:
                    for key, amount in extra.items():
                        parts[-1][1][key] = parts[-1][1].get(key, 0) + amount
                else:
                    parts.append((portions[0][0], extra))
            self._dispatch_transport_shipment(
                job_id=job_id,
                donor=donor,
                target_city=target_city,
                parts=parts,
                support_by_city=support_by_city,
                game_account_id=game_account_id,
                freighter_threshold=freighter_threshold,
                covered_levels=len(portions),
                multi_donor=multi_donor,
            )
        return True

    @staticmethod
    def _score_donor_candidate(
        city: dict[str, Any],
        needed: dict[str, int],
        reserved_by_city: dict[str, dict[str, dict[str, int]]],
    ) -> int:
        """Combined available surplus (after each resource's own reserve guard)
        across every resource still needed — shared by _pick_donor_city and the
        N-45 multi-donor fallback so both rank candidates the same way."""
        stock = _city_stock(city)
        city_reserved = reserved_by_city.get(str(city.get("id") or ""), {})
        score = 0
        for key, amount in needed.items():
            if amount <= 0:
                continue
            reserved_local = max(0, int((city_reserved.get(key) or {}).get("reserved_local", 0) or 0))
            score += max(0, stock.get(key, 0) - reserved_local - DONOR_RESERVE_DEFAULT)
        return score

    @staticmethod
    def _take_donor_contribution(
        donor: dict[str, Any],
        remaining_need: dict[str, int],
        reserved_by_city: dict[str, dict[str, dict[str, int]]],
        round_to: int,
        min_partial: int = 0,
        small: dict[str, int] | None = None,
    ) -> dict[str, int]:
        """How much of ``remaining_need`` this donor can spare, per resource.

        A share that does not finish the need and is below ``min_partial`` is not sent (it goes to ``small``): the
        donor keeps gathering instead of shipping a few dozen units every cycle.

        N-46: the amount is rounded UP to the nearest ``round_to`` (0 disables)
        so shipments don't look like an exact-need bot transfer — but never past
        what the donor can actually spare (its real surplus always wins).
        """
        donor_stock = _city_stock(donor)
        donor_reserved = reserved_by_city.get(str(donor.get("id") or ""), {})
        taken: dict[str, int] = {}
        for key in RESOURCE_KEYS:
            need = remaining_need.get(key, 0)
            if need <= 0:
                continue
            reserved_local = max(0, int((donor_reserved.get(key) or {}).get("reserved_local", 0) or 0))
            available = max(0, donor_stock.get(key, 0) - reserved_local - DONOR_RESERVE_DEFAULT)
            if available <= 0:
                continue
            amount = min(need, available)
            if amount < need and amount < min_partial:
                if small is not None:
                    small[key] = small.get(key, 0) + int(amount)
                continue
            if round_to > 0:
                rounded = ((amount + round_to - 1) // round_to) * round_to
                amount = min(rounded, available)
            if amount > 0:
                taken[key] = int(amount)
        return taken

    def _dispatch_transport_shipment(
        self,
        *,
        job_id: str,
        donor: dict[str, Any],
        target_city: dict[str, Any],
        support_by_city: dict[str, dict[str, int]],
        game_account_id: str,
        freighter_threshold: int,
        amounts: dict[str, int] | None = None,
        parts: list[tuple[int, dict[str, int]]] | None = None,
        needed_in_seconds: int = 0,
        covered_levels: int = 1,
        multi_donor: bool = False,
    ) -> None:
        """Spawn the ac=2 job(s) for one donor's share of a transport (N-45/N-46).

        N-317: parts = [(seconds until needed, {resource: amount})]. Free merchant ships carry first, the most
        urgent part first. What they can't take goes by freighter only when the freighter arrives before that part
        is needed (a level further ahead); otherwise it goes by merchant ship too and waits for ships to come back.
        A freighter is never used just for the overflow of something needed now."""
        if parts is None:
            parts = [(max(0, int(needed_in_seconds or 0)), dict(amounts or {}))]
        fields = ("wood", "wine", "marble", "crystal", "sulfur")
        snap = self._get_snapshot(job_id, str(game_account_id or "")) if game_account_id and hasattr(self, "_get_snapshot") else None
        base_snap = (snap or {}).get("base_snapshot") or {}
        free_freighters = int(base_snap.get("free_freighters") or 0)
        merchant_cap, freighter_cap = account_ship_capacity(base_snap)   # N-347: with the Workshop's cargo levels
        freighter_threshold = max(0, _to_int(freighter_threshold, 30000))
        if getattr(self, "_merchants_left", None) is None:
            self._merchants_left = max(0, _to_int(base_snap.get("free_transporters"), 0)
                                       - self.ships_held(job_id, str(game_account_id or "")))
        room = self._merchants_left * merchant_cap

        merchant_cargo = {field: 0 for field in fields}
        freighter_cargo = {field: 0 for field in fields}
        freighter_deadline: int | None = None
        for deadline, part in sorted(parts, key=lambda item: item[0]):
            rest = {field: 0 for field in fields}
            for key, amount in part.items():
                field = SNAPSHOT_RESOURCE_TO_INPUT.get(key, key)
                if field in rest:
                    rest[field] += max(0, _to_int(amount, 0))
            for field in fields:
                take = min(rest[field], room)
                if take > 0:
                    merchant_cargo[field] += take
                    rest[field] -= take
                    room -= take
            rest_total = sum(rest.values())
            if rest_total <= 0:
                continue
            trip = shipment_seconds(donor, target_city, rest_total, freighters=True) if free_freighters > 0 else None
            in_time = trip is not None and trip <= deadline
            bucket = freighter_cargo if in_time else merchant_cargo
            for field in fields:
                bucket[field] += rest[field]
            if in_time:
                freighter_deadline = deadline if freighter_deadline is None else min(freighter_deadline, deadline)

        jobs: list[tuple[dict[str, int], bool]] = []
        if any(freighter_cargo.values()):
            cargo = {field: amount for field, amount in freighter_cargo.items() if amount > 0}
            for chunk, use_freighters in split_shipment(cargo, threshold=freighter_threshold, free_freighters=free_freighters,
                                                       freighter_capacity=freighter_cap) or [(cargo, False)]:
                if use_freighters:
                    jobs.append((dict(chunk), True))
                else:                     # under the freighter threshold: merchant ship
                    for field, amount in chunk.items():
                        merchant_cargo[field] += int(amount or 0)
        merchant_cargo = {field: amount for field, amount in merchant_cargo.items() if amount > 0}
        if merchant_cargo:
            jobs.insert(0, (merchant_cargo, False))
            used = -(-sum(merchant_cargo.values()) // merchant_cap)
            self._merchants_left = max(0, self._merchants_left - used)

        target_key = str(target_city.get("id") or "")
        entries = getattr(self, "_support_entries_by_city", None)
        if entries is None:
            entries = self._support_entries_by_city = {}
        ship_etas = getattr(self, "_ship_eta_by_city", None)
        if ship_etas is None:
            ship_etas = self._ship_eta_by_city = {}
        now = int(time.time())
        bits = []
        sent = {field: 0 for field in fields}
        for chunk, use_freighters in jobs:
            chunk_payload = {
                "from_city": str(donor.get("id")),
                "from_city_name": _city_name(donor),
                "to_city": str(target_city.get("id")),
                "to_city_name": _city_name(target_city),
                "transport_load_percent": "100",
                "confirm_arrival": True,
                "confirmation_margin_minutes": 2,
                "use_freighters": use_freighters,
                "construction_support": True,      # N-437: not retried by itself, the plan picks again
                **chunk,
            }
            if use_freighters and freighter_deadline is not None:
                chunk_payload["needed_by_ts"] = now + int(freighter_deadline)   # the transport runner checks the real ETA
            self.hub.spawn_job(job_id, action_code=2, inputs=chunk_payload)
            if donor.get("action_points_current") is not None:
                donor["action_points_current"] = max(0, _to_int(donor["action_points_current"], 0) - 1)
            total = sum(chunk.values())
            eta = shipment_seconds(donor, target_city, total, freighters=use_freighters)
            if eta is None:
                eta = NEVER_IN_TIME_SECONDS if use_freighters else UNKNOWN_SHIP_SECONDS
            if target_key:
                entries.setdefault(target_key, []).append({
                    "from_city": str(donor.get("id")),
                    "to_city": target_key,
                    "use_freighters": use_freighters,
                    "resources": {field: int(chunk.get(field, 0) or 0) for field in fields},
                    "arrival_seconds": eta,
                })
                if not use_freighters:
                    ship_etas[target_key] = max(ship_etas.get(target_key, 0), eta)
            for field in fields:
                sent[field] += int(chunk.get(field, 0) or 0)
            eta_text = f" (~{_format_duration(eta)})" if eta < NEVER_IN_TIME_SECONDS else ""
            bits.append(f"{'cargueiro' if use_freighters else 'navio'} {total:,}{eta_text}")

        if covered_levels == 1:
            cover_label = "Remessa criada para cobrir o proximo nivel: "
        else:
            cover_label = f"Remessa criada para cobrir ate {covered_levels} niveis: "
        if multi_donor:
            cover_label = "[doador multiplo] " + cover_label
        self.log(
            job_id,
            "info",
            (
                f"{cover_label}"
                f"{_city_name(donor)} ({donor.get('id')}) -> "
                f"{_city_name(target_city)} ({target_city.get('id')})"
                + (f" | {' + '.join(bits)}" if bits else "")
            ),
        )
        if target_key:
            support_by_city.setdefault(target_key, _empty_resource_map())
            for field in fields:
                support_by_city[target_key][field] += sent[field]
        _apply_local_city_resource_debit(
            donor,
            {
                "wood": sent["wood"],
                "wine": sent["wine"],
                "marble": sent["marble"],
                "glas": sent["crystal"],
                "sulfur": sent["sulfur"],
            },
        )

    def _get_open_construction_support(self, job_id: str) -> dict[str, dict[str, int]]:
        support_by_city: dict[str, dict[str, int]] = {}
        self._support_entries_by_city = {}      # N-317: each shipment, to know when it arrives
        try:
            payload = self.hub.get_construction_support(job_id)
        except Exception as exc:
            self.log(job_id, "warn", f"Nao foi possivel consultar suporte de construcao ja aberto: {exc}")
            return support_by_city

        entries = payload.get("entries") if isinstance(payload, dict) else []
        if not isinstance(entries, list):
            return support_by_city

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            to_city = str(entry.get("to_city") or "").strip()
            if not to_city:
                continue
            resources = entry.get("resources") if isinstance(entry.get("resources"), dict) else {}
            if not resources:
                continue
            bucket = support_by_city.setdefault(to_city, _empty_resource_map())
            for field in ("wood", "wine", "marble", "crystal", "sulfur"):
                bucket[field] += _to_int(resources.get(field), 0)
            self._support_entries_by_city.setdefault(to_city, []).append(entry)
        return support_by_city

    @staticmethod
    def _pick_donor_city(
        *,
        cities: list[dict[str, Any]],
        target_city_id: str,
        needed: dict[str, int],
        reserved_by_city: dict[str, dict[str, dict[str, int]]] | None = None,
    ) -> dict[str, Any] | None:
        best_city = None
        best_score = 0
        reserved_by_city = reserved_by_city or {}
        for city in cities:
            if str(city.get("id")) == str(target_city_id):
                continue
            score = ConstructionPlanRunner._score_donor_candidate(city, needed, reserved_by_city)
            if score > best_score:
                best_score = score
                best_city = city
        return best_city if best_score > 0 else None

    @classmethod
    def _uncovered_wait(cls, cities, city, missing: dict[str, int]) -> int | None:
        """N-428: when the resources nothing on its way brings will be there, made in the city or in another one
        (None = nothing is left uncovered, or nobody makes it)."""
        return _shortest(cls._estimate_local_wait_seconds(city, missing), cls._estimate_donor_wait_seconds(
            cities=cities, target_city_id=str(city.get("id") or ""), needed=missing))

    @staticmethod
    def _estimate_local_wait_seconds(city: dict[str, Any], missing: dict[str, int]) -> int | None:
        production = _city_prod_per_hour(city)
        waits: list[int] = []
        for key, amount in missing.items():
            if amount <= 0:
                continue
            rate = production.get(key, 0)
            if rate <= 0:
                continue
            waits.append(int((amount / rate) * 3600))
        if not waits:
            return None
        return max(waits)

    @staticmethod
    def _estimate_donor_wait_seconds(
        *,
        cities: list[dict[str, Any]],
        target_city_id: str,
        needed: dict[str, int],
    ) -> int | None:
        waits: list[int] = []
        donors = [city for city in cities if str(city.get("id") or "") != str(target_city_id)]
        for key, amount in needed.items():
            if amount <= 0:
                continue
            available_now = 0
            production_per_hour = 0
            for donor in donors:
                stock = _city_stock(donor)
                prod = _city_prod_per_hour(donor)
                available_now += max(0, stock.get(key, 0) - DONOR_RESERVE_DEFAULT)
                production_per_hour += max(0, prod.get(key, 0))
            if available_now >= amount:
                waits.append(0)
                continue
            missing_after_now = amount - available_now
            if production_per_hour <= 0:
                continue
            waits.append(int((missing_after_now / production_per_hour) * 3600))
        if not waits:
            return None
        return max(waits)

    @staticmethod
    def _parse_market_detail(detail: str) -> dict[str, int]:
        parsed: dict[str, int] = {}
        for key in ("available_gold", "min_gold", "current_gold", "committed_gold"):
            match = re.search(rf"{key}=(-?\d+)", str(detail or ""))
            if match:
                parsed[key] = _to_int(match.group(1), 0)
        return parsed

    @staticmethod
    def _estimate_market_gold_wait_seconds(*, base_snapshot: dict[str, Any], detail: dict[str, Any]) -> int | None:
        available_gold = _to_int(detail.get("available_gold"), 0)
        min_gold = _to_int(detail.get("min_gold"), 0)
        deficit = max(0, min_gold - available_gold)
        if deficit <= 0:
            return 0
        # N-76: the whole sum of the game's gold tooltip, bonuses included
        net_income = net_gold_income(base_snapshot)
        if net_income <= 0:
            return None
        return int((deficit / net_income) * 3600)

    @staticmethod
    def _resource_idx_to_snapshot_key(resource_idx: int) -> str:
        return {
            0: "wood",
            1: "wine",
            2: "marble",
            3: "glas",
            4: "sulfur",
        }.get(int(resource_idx), "wood")

    def _should_request_market_intervention(self, wait_reason: str, eta_seconds: int) -> bool:
        eta_seconds = max(0, int(eta_seconds or 0))
        getter = getattr(self, "get_system_setting_int", None)
        if not callable(getter):
            getter = lambda _key, default: default
        if wait_reason == "market_gold_eta":
            threshold_hours = getter(
                "construction_market_intervention_gold_eta_hours",
                24,
            )
        else:
            threshold_hours = getter(
                "construction_market_intervention_resource_eta_hours",
                12,
            )
        return eta_seconds >= max(1, int(threshold_hours)) * 3600

    def _remaining_reserved_by_city(
        self,
        *,
        cities: list[dict[str, Any]],
        plan_steps: list[dict[str, Any]],
    ) -> dict[str, dict[str, int]]:
        reserved: dict[str, dict[str, int]] = {}
        for step in plan_steps:
            city_id = str(step.get("city_id") or "").strip()
            if not city_id:
                continue
            city = _find_city(cities, city_id)
            if city is None:
                continue
            target_level = _to_int(step.get("target_level"), 0)
            current_level, _, _ = self._resolve_step_state(city, step)
            if target_level > 0 and current_level >= target_level:
                continue
            bucket = reserved.setdefault(city_id, {key: 0 for key in RESOURCE_KEYS})
            raw_reserved = step.get("reserved_local") or {}
            for key in RESOURCE_KEYS:
                bucket[key] += _to_int(raw_reserved.get(key), 0)
        return reserved

    def _prefetch_window_transport(
        self,
        *,
        job: dict[str, Any],
        client: Any,
        cities: list[dict[str, Any]],
        plan_steps: list[dict[str, Any]],
        support_by_city: dict[str, dict[str, int]],
        cost_overrides: dict[tuple[str, int], dict[str, int]],
    ) -> bool:
        """N-310: at the end of a cycle, ask now for what each city still lacks for the next two levels of the
        plan, instead of only when a level can't be started — so the next work doesn't wait for the ships.
        N-317: each level's part carries when it is needed (a freighter only for a level it reaches in time), what
        is on its way counts only for the levels it arrives before, and the warehouse limits what is brought.
        A city with a transport arriving soon that brings what is missing waits for it."""
        jid = job["job_id"]
        inputs = job.get("inputs") or {}
        if not bool(inputs.get("auto_transport", True)):
            return False
        reserved = self._build_live_construction_reservations(
            cities=cities, plan_steps=plan_steps, support_by_city=support_by_city, cost_overrides=cost_overrides,
        )
        round_to = max(0, _to_int(inputs.get("transport_round_to", 100), 100))
        city_ids: list[str] = []
        for step in plan_steps:
            city_id = str(step.get("city_id") or "").strip()
            if city_id and city_id not in city_ids:
                city_ids.append(city_id)
        dispatched = False
        for city_id in city_ids:
            city = _find_city(cities, city_id)
            if city is None:
                continue
            name = _city_name(city)
            window = self._construction_window_levels(
                cities=cities, city=city, city_id=city_id, plan_steps=plan_steps, cost_overrides=cost_overrides,
            )
            levels = []
            for step, level, costs in window:
                row = self._find_level_row(step, level) or {}
                label = f"{step.get('building_name') or step.get('building_id') or ''} Lv {level}".strip()
                levels.append((label, costs, max(0, _to_int(row.get("adjusted_seconds"), 0))))
            portions = self._transport_portions(
                job_id=jid, cities=cities, city=city, levels=levels, support_by_city=support_by_city,
                round_to=round_to, city_name=name, min_first=round_to,
            )
            if not portions:
                continue
            horizon = max(portions[0][0], self._fastest_ship_seconds(cities, city)) + ARRIVAL_TOLERANCE_SECONDS
            try:
                incoming, _why = (self._arrival_worth_waiting(client=client, city_id=city_id, need=portions[0][2],
                                                              support_by_city=support_by_city, horizon_seconds=horizon)
                                  if client is not None else (None, ""))
            except Exception as exc:
                self.log(jid, "warn", f"[{name}] Nao foi possivel verificar transportes em rota: {exc}")
                continue
            if incoming:      # N-312: only an arrival that brings what is missing holds the request
                self.log(jid, "info", f"[{name}] Transporte chegando traz parte do que falta; pedido antecipado fica para depois")
                continue
            bits = "; ".join(
                f"{label}: " + ", ".join(f"{key}={amount}" for key, amount in need.items() if amount > 0)
                for _deadline, label, need in portions
            )
            self.log(jid, "info", f"[{name}] Falta para os proximos niveis do plano: {bits} | pedindo transporte agora")
            sent = self._cover_transport_need(
                job_id=jid,
                cities=cities,
                target_city=city,
                target_name=name,
                portions=portions,
                support_by_city=support_by_city,
                reserved_by_city=reserved,
                game_account_id=str(job.get("game_account_id") or ""),
                freighter_threshold=max(0, _to_int(inputs.get("freighter_threshold", 30000), 30000)),
                transport_round_to=round_to,
            )
            dispatched = dispatched or sent
        return dispatched

    def _construction_window_levels(
        self,
        *,
        cities: list[dict[str, Any]],
        city: dict[str, Any],
        city_id: str,
        plan_steps: list[dict[str, Any]],
        cost_overrides: dict[tuple[str, int], dict[str, int]],
    ) -> list[tuple[dict[str, Any], int, dict[str, int]]]:
        """N-309: [(step, level, costs)] of the next RESERVATION_WINDOW_LEVELS levels the plan will build in the
        city, in the order it builds them. A level being built right now is already paid, so the window starts
        after it, and it runs into the next step when this one ends."""
        strategy, ignored = getattr(self, "_reservation_queue", ("fifo", []))
        ignored_set = {_to_int(value, 0) for value in ignored or []}
        city_steps = sorted((step for step in plan_steps if str(step.get("city_id") or "").strip() == city_id
                             and _to_int(step.get("index"), 0) not in ignored_set), key=lambda step: _to_int(step.get("index"), 0))
        states = [(step, *self._resolve_step_state(city, step)) for step in city_steps]
        # N-446: each level is chosen as the plan will choose it once the one before is built: a priority counts up to
        # its level, and what comes after may be another building
        shadow, reached = dict(city), {}
        window: list[tuple[dict[str, Any], int, dict[str, int]]] = []
        while len(window) < RESERVATION_WINDOW_LEVELS:
            pending = {}
            for step, current_level, position, entry in states:
                index = _to_int(step.get("index"), 0)
                key = position if entry else f"step {index}"
                level = reached.get(key, current_level + (1 if entry and entry.get("is_upgrading") else 0))
                target_level = _to_int(step.get("target_level"), 0) or current_level + 1
                override = cost_overrides.get((city_id, index))
                for wanted in range(max(1, level + 1), target_level + 1):
                    row = self._find_level_row(step, wanted)
                    if override and wanted == current_level + 1:
                        costs = self._normalize_costs(override)
                    elif row is not None:
                        costs = self._normalize_costs(row.get("costs") or {})
                    else:
                        continue
                    pending[index] = ({**step, "current_level": level, "next_level": wanted}, step, key, wanted, costs)
                    break
            if not pending:
                break
            chosen = self._first_of(shadow, [item[0] for item in pending.values()], strategy, cities)
            _pending, step, key, wanted, costs = pending[_to_int(chosen.get("index"), 0)]
            window.append((step, wanted, costs))
            reached[key] = wanted
            left = {name: max(0, amount - costs.get(name, 0)) for name, amount in _city_stock(shadow).items()}
            shadow.update({("crystal" if name == "glas" else name): amount for name, amount in left.items()})
        return window

    def _build_live_construction_reservations(
        self,
        *,
        cities: list[dict[str, Any]],
        plan_steps: list[dict[str, Any]],
        support_by_city: dict[str, dict[str, int]] | None = None,
        cost_overrides: dict[tuple[str, int], dict[str, int]] | None = None,
    ) -> dict[str, dict[str, dict[str, int]]]:
        """{city_id: {resource: {"reserved_local", "shortfall"}}} for the next two levels the plan builds in each
        city (N-309). Before, only each step's next level counted, and nothing while the building was upgrading,
        so a city in the middle of a plan showed no reservation at all."""
        support_by_city = support_by_city or {}
        cost_overrides = cost_overrides or {}
        reservations: dict[str, dict[str, dict[str, int]]] = {}
        self._window_steps = {}          # N-446: for the hub, which tells the same two levels in the panel

        city_ids: list[str] = []
        for step in plan_steps:
            city_id = str(step.get("city_id") or "").strip()
            if city_id and city_id not in city_ids:
                city_ids.append(city_id)

        for city_id in city_ids:
            city = _find_city(cities, city_id)
            if city is None:
                continue
            window = self._construction_window_levels(
                cities=cities, city=city, city_id=city_id, plan_steps=plan_steps, cost_overrides=cost_overrides,
            )
            self._window_steps[city_id] = [[_to_int(step.get("index"), 0), level] for step, level, _costs in window]
            if not window:
                continue
            need = {key: 0 for key in RESOURCE_KEYS}
            for _step, _level, costs in window:
                for key in RESOURCE_KEYS:
                    need[key] += max(0, int(costs.get(key, 0) or 0))
            stock = _city_stock(city)
            support = support_by_city.get(city_id) or _empty_resource_map()
            city_bucket: dict[str, dict[str, int]] = {}
            for key in RESOURCE_KEYS:
                cost = need[key]
                if cost <= 0:
                    continue
                have = max(0, int(stock.get(key, 0) or 0))
                support_open = max(0, int(support.get(SNAPSHOT_RESOURCE_TO_INPUT[key], 0) or 0))
                city_bucket[key] = {
                    "reserved_local": min(cost, have),
                    "shortfall": max(0, cost - have - support_open),
                }
            if city_bucket:
                reservations[city_id] = city_bucket

        return reservations

    def _sync_live_construction_reservations(
        self,
        *,
        job_id: str,
        cities: list[dict[str, Any]],
        plan_steps: list[dict[str, Any]],
        support_by_city: dict[str, dict[str, int]] | None = None,
        cost_overrides: dict[tuple[str, int], dict[str, int]] | None = None,
    ) -> None:
        if not hasattr(self, "hub") or not callable(getattr(self.hub, "sync_construction_reservations", None)):
            return
        payload = self._build_live_construction_reservations(
            cities=cities,
            plan_steps=plan_steps,
            support_by_city=support_by_city,
            cost_overrides=cost_overrides,
        )
        try:
            self.hub.sync_construction_reservations(job_id=job_id, reservations=payload)
        except Exception as exc:
            self.log(job_id, "warn", f"Nao foi possivel sincronizar reservas de construcao: {exc}")

    def _best_buy_estimate(
        self,
        *,
        client,
        cities: list[dict[str, Any]],
        needed_resource_idx: int,
        needed_amount: int,
    ) -> dict[str, Any] | None:
        best: dict[str, Any] | None = None
        for city in cities:
            city_id = _to_int(city.get("id"), 0)
            bo_pos = _find_branch_office_position(city)
            if city_id <= 0 or bo_pos < 0:
                continue
            try:
                offers = client.get_market_offers(
                    buyer_city_id=city_id,
                    buyer_branchoffice_pos=bo_pos,
                    resource_idx=needed_resource_idx,
                )
            except Exception:
                continue
            if not offers:
                continue

            remaining = max(1, int(needed_amount))
            total_units = 0
            total_cost = 0
            for offer in offers:
                offer_amount = max(0, _to_int(offer.get("amount"), 0))
                unit_price = max(0, _to_int(offer.get("price_per_unit"), 0))
                if offer_amount <= 0 or unit_price <= 0:
                    continue
                take = min(remaining, offer_amount)
                total_units += take
                total_cost += take * unit_price
                remaining -= take
                if remaining <= 0:
                    break
            if total_units <= 0:
                continue
            unit_min = max(0, _to_int(offers[0].get("price_per_unit"), 0))
            unit_avg = max(0, math.ceil(total_cost / total_units))
            estimate = {
                "buyer_city_id": city_id,
                "buyer_city_name": _city_name(city),
                "buyer_branchoffice_pos": bo_pos,
                "unit_min": unit_min,
                "unit_avg": unit_avg,
                "cost_min": unit_min * int(needed_amount),
                "cost_avg": unit_avg * int(needed_amount),
                "covered_amount": total_units,
            }
            if best is None:
                best = estimate
                continue
            if estimate["cost_avg"] < best["cost_avg"]:
                best = estimate
        return best

    def _best_sell_intervention_candidate(
        self,
        *,
        client,
        cities: list[dict[str, Any]],
        reserved_by_city: dict[str, dict[str, int]],
        needed_resource_idx: int,
        available_gold: int,
        min_gold: int,
        buy_estimate: dict[str, Any],
    ) -> dict[str, Any] | None:
        from game_client.actions.market import CreateOfferAction

        required_balance_min = max(int(min_gold), int(buy_estimate.get("cost_min") or 0))
        required_balance_avg = max(int(min_gold), int(buy_estimate.get("cost_avg") or 0))
        best: dict[str, Any] | None = None
        limits_cache: dict[tuple[int, int], list[tuple[int, int]]] = {}

        for city in cities:
            city_id = _to_int(city.get("id"), 0)
            bo_pos = _find_branch_office_position(city)
            if city_id <= 0 or bo_pos < 0:
                continue
            city_stock = _city_stock(city)
            city_reserved = reserved_by_city.get(str(city_id), {})
            cache_key = (city_id, bo_pos)
            try:
                limits = limits_cache.get(cache_key)
                if limits is None:
                    limits = CreateOfferAction(client).get_price_limits(city_id, bo_pos)
                    limits_cache[cache_key] = limits
            except Exception:
                continue

            for resource_idx in range(5):
                if resource_idx == int(needed_resource_idx):
                    continue
                snapshot_key = self._resource_idx_to_snapshot_key(resource_idx)
                available_amount = max(
                    0,
                    int(city_stock.get(snapshot_key, 0))
                    - int(city_reserved.get(snapshot_key, 0))
                    - DONOR_RESERVE_DEFAULT,
                )
                if available_amount <= 0:
                    continue
                min_price, max_price = limits[resource_idx]
                target_price = max_price
                sale_gold_max = available_amount * target_price
                if sale_gold_max <= 0:
                    continue
                min_amount_for_avg = max(1, math.ceil(max(0, required_balance_avg - int(available_gold)) / max(1, target_price)))
                proposed_amount = min(available_amount, min_amount_for_avg)
                estimated_sale_gold = proposed_amount * target_price
                final_balance = int(available_gold) + estimated_sale_gold
                candidate = {
                    "sale_city_id": city_id,
                    "sale_city_name": _city_name(city),
                    "sale_branchoffice_pos": bo_pos,
                    "sale_resource_idx": resource_idx,
                    "sale_amount": proposed_amount,
                    "sale_price_min": min_price,
                    "sale_price_max": max_price,
                    "sale_price_target": target_price,
                    "estimated_sale_gold": estimated_sale_gold,
                    "can_fund_min": final_balance >= required_balance_min,
                    "can_fund_avg": final_balance >= required_balance_avg,
                }
                if not (candidate["can_fund_min"] or candidate["can_fund_avg"]):
                    continue
                if best is None:
                    best = candidate
                    continue
                sort_key = (
                    int(candidate["can_fund_avg"]),
                    int(candidate["can_fund_min"]),
                    candidate["estimated_sale_gold"],
                )
                best_key = (
                    int(best["can_fund_avg"]),
                    int(best["can_fund_min"]),
                    best["estimated_sale_gold"],
                )
                if sort_key > best_key:
                    best = candidate
        return best

    def _maybe_request_market_intervention(
        self,
        *,
        job: dict[str, Any],
        cities: list[dict[str, Any]],
        city: dict[str, Any],
        pending: dict[str, Any],
        missing: dict[str, int],
        wait_reason: str,
        eta_seconds: int,
        market_detail: dict[str, Any] | None,
        base_snapshot: dict[str, Any],
    ) -> dict[str, Any] | None:
        if not self._should_request_market_intervention(wait_reason, eta_seconds):
            return None
        if not callable(getattr(self, "resolve_credentials", None)):
            return None
        if not callable(getattr(self, "get_or_login_game_client", None)):
            return None
        if not hasattr(self, "hub") or not callable(getattr(self.hub, "request_market_intervention", None)):
            return None

        ga_id = str(job.get("game_account_id") or "").strip()
        aid = str(job.get("account_id") or "").strip()
        if not ga_id or not aid:
            return None

        needed_resource_key = ""
        needed_amount = 0
        for key, amount in sorted(missing.items(), key=lambda item: int(item[1]), reverse=True):
            if int(amount) > 0:
                needed_resource_key = key
                needed_amount = int(amount)
                break
        if not needed_resource_key or needed_amount <= 0:
            return None
        needed_resource_idx = self._RESOURCE_KEY_TO_IDX.get(needed_resource_key)
        if needed_resource_idx is None:
            return None

        available_gold = _to_int((market_detail or {}).get("available_gold"), _to_int(base_snapshot.get("gold"), 0))
        min_gold = _to_int((market_detail or {}).get("min_gold"), 0)

        creds = self.resolve_credentials(aid, job.get("inputs") or {}, game_account_id=ga_id)
        if not creds:
            return None

        client = None
        try:
            client = self.get_or_login_game_client(job["job_id"], aid, ga_id, creds)
            buy_estimate = self._best_buy_estimate(
                client=client,
                cities=cities,
                needed_resource_idx=needed_resource_idx,
                needed_amount=needed_amount,
            )
            if not buy_estimate:
                self.log(job["job_id"], "info", f"{pending['city_name']} sem visibilidade de compra suficiente para proposta de intervenção")
                return None
            if available_gold >= max(int(min_gold), int(buy_estimate.get("cost_avg") or 0)):
                return None

            reserved_by_city = self._remaining_reserved_by_city(
                cities=cities,
                plan_steps=self._normalized_plan(job.get("inputs") or {}),
            )
            sell_candidate = self._best_sell_intervention_candidate(
                client=client,
                cities=cities,
                reserved_by_city=reserved_by_city,
                needed_resource_idx=needed_resource_idx,
                available_gold=available_gold,
                min_gold=min_gold,
                buy_estimate=buy_estimate,
            )
            if not sell_candidate:
                self.log(job["job_id"], "info", f"{pending['city_name']} sem excedente vendável para intervenção de mercado")
                return None

            payload = {
                "wait_reason": wait_reason,
                "eta_seconds": int(eta_seconds),
                "city_id": _to_int(city.get("id"), 0),
                "city_name": str(pending.get("city_name") or _city_name(city)),
                "building_name": str(pending.get("building_name") or ""),
                "needed_resource_idx": int(needed_resource_idx),
                "needed_amount": int(needed_amount),
                "available_gold": int(available_gold),
                "min_gold": int(min_gold),
                "estimated_buy_unit_min": int(buy_estimate["unit_min"]),
                "estimated_buy_unit_avg": int(buy_estimate["unit_avg"]),
                "estimated_buy_cost_min": int(buy_estimate["cost_min"]),
                "estimated_buy_cost_avg": int(buy_estimate["cost_avg"]),
                **sell_candidate,
            }
            response = self.hub.request_market_intervention(
                game_account_id=ga_id,
                source_job_id=str(job.get("job_id") or ""),
                payload=payload,
            )
            if response.get("ok"):
                self.log(
                    job["job_id"],
                    "info",
                    (
                        f"Intervenção de mercado registrada para {pending['city_name']} "
                        f"| request={response.get('request_id')} | created={response.get('created')} | sent={response.get('sent')}"
                    ),
                )
                return response
            return None
        finally:
            if client is not None:
                self.save_game_client(ga_id, client)

