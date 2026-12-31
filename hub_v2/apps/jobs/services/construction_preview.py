from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import requests

from apps.game.models import AccountSnapshot
from core.catalogs import BUILDING_CATALOG, get_building_info


IKA_TOOLS_URL = "https://ika-tools.com/"
RESOURCE_KEYS = ("wood", "wine", "marble", "glas", "sulfur")
RESOURCE_LABELS = {
    "wood": "Madeira",
    "wine": "Vinho",
    "marble": "Mármore",
    "glas": "Cristal",
    "sulfur": "Enxofre",
}
RESOURCE_ICON_MAP = {
    "wood": "game/resources/icon_wood.png",
    "wine": "game/resources/icon_wine.png",
    "marble": "game/resources/icon_marble.png",
    "glas": "game/resources/icon_glass.png",
    "sulfur": "game/resources/icon_sulfur.png",
}
BUILDING_TO_IKA_TOOLS = {
    "academy": "academy",
    "alchemist": "alchemistsTower",
    "architect": "architectsOffice",
    "barracks": "barracks",
    "blackMarket": "blackMarket",
    "carpentering": "carpenter",
    "chronos_forge": "chronos_forge",
    "dump": "depot",
    "dockyard": "dockyard",
    "embassy": "embassy",
    "fireworker": "fireworkTestArea",
    "forester": "forestersHouse",
    "glassblowing": "glassblower",
    "gods_shrine": "gods_shrine",
    "shrineOfOlympus": "gods_shrine",
    "governorsResidence": "governorsResidence",
    "hideout": "hideout",
    "safehouse": "hideout",
    "museum": "museum",
    "optician": "optician",
    "palace": "palace",
    "pirateFortress": "pirateFortress",
    "marineChartArchive": "seaChartArchive",
    "shipyard": "shipyard",
    "stonemason": "stonemason",
    "tavern": "tavern",
    "temple": "temple",
    "townHall": "townHall",
    "wall": "townWall",
    "port": "tradingPort",
    "branchOffice": "tradingPost",
    "marketplace": "tradingPost",
    "warehouse": "warehouse",
    "winePress": "winePress",
    "winegrower": "winegrower",
    "vineyard": "winePress",
    "workshop": "workshop",
}
REDUCER_BUILDINGS = {
    "wood": "carpentering",
    "wine": "vineyard",
    "marble": "architect",
    "glas": "optician",
    "sulfur": "fireworker",
}
# the only buildings a city may have more than one of
MULTI_INSTANCE_BUILDINGS = {"warehouse", "dump", "port"}
BUILDING_ALIASES = {
    "governorsResidence": "palaceColony",
    "palaceColony": "governorsResidence",
    "chronos_forge": "chronosForge",
    "chronosForge": "chronos_forge",
    "marketplace": "branchOffice",
    "branchOffice": "marketplace",
    "hideout": "safehouse",
    "safehouse": "hideout",
}


@dataclass
class ConstructionPreview:
    building_id: str
    building_name: str
    building_icon: str | None
    city_name: str
    current_level: int
    target_level: int
    research_reduction: int
    build_time_reduction: str
    chronos_level: int
    chronos_reduction: float
    reducer_levels: dict[str, int]
    simulated_reducer_levels: dict[str, int]
    final_chronos_level: int
    final_chronos_reduction: float
    totals: dict[str, int]
    missing: dict[str, int]
    available: dict[str, int]
    base_seconds: int
    adjusted_seconds: int
    level_rows: list[dict[str, Any]]
    notes: list[str]


@dataclass
class ConstructionPlanPreview:
    steps: list[dict[str, Any]]
    totals: dict[str, int]
    reserved_local: dict[str, int]
    missing: dict[str, int]
    base_seconds: int
    adjusted_seconds: int
    notes: list[str]
    external: dict[str, Any] | None = None   # N-308: filled by build_external_supply for the form preview


def _parse_int(raw: Any, default: int = 0) -> int:
    try:
        return int(float(str(raw)))
    except (TypeError, ValueError):
        return default


def _canonical_building_id(building_id: str) -> str:
    raw = str(building_id or "").strip()
    if raw == "palaceColony":
        return "governorsResidence"
    if raw == "chronosForge":
        return "chronos_forge"
    if raw == "safehouse":
        return "hideout"
    if raw == "branchOffice":
        return "marketplace"
    return raw


def _building_ids_to_match(building_id: str) -> set[str]:
    raw = str(building_id or "").strip()
    if not raw:
        return set()
    ids = {raw}
    alias = BUILDING_ALIASES.get(raw)
    if alias:
        ids.add(alias)
    canonical = _canonical_building_id(raw)
    if canonical:
        ids.add(canonical)
        alias = BUILDING_ALIASES.get(canonical)
        if alias:
            ids.add(alias)
    return {value for value in ids if value}


def _building_key_from_position(city: dict[str, Any], position: str | int) -> tuple[str, int]:
    wanted = _parse_int(position, default=-1)
    for item in city.get("buildings") or []:
        if _parse_int(item.get("position"), default=-2) != wanted:
            continue
        return _canonical_building_id(str(item.get("building") or "").strip()), _parse_int(item.get("level"))
    return "", 0


def _seconds_from_duration(value: str) -> int:
    text = str(value or "").strip()
    if not text or text == "-":
        return 0
    total = 0
    for token in text.split():
        if token.endswith("s"):
            total += _parse_int(token[:-1])
        elif token.endswith("m"):
            total += _parse_int(token[:-1]) * 60
        elif token.endswith("h"):
            total += _parse_int(token[:-1]) * 3600
        elif token.endswith("D"):
            total += _parse_int(token[:-1]) * 86400
        elif token.endswith("M"):
            total += _parse_int(token[:-1]) * 30 * 86400
        elif token.endswith("Y"):
            total += _parse_int(token[:-1]) * 365 * 86400
    return total


def _format_duration(seconds: int) -> str:
    if seconds <= 0:
        return "-"
    parts: list[str] = []
    remaining = int(seconds)
    units = [
        ("Y", 365 * 86400),
        ("M", 30 * 86400),
        ("D", 86400),
        ("h", 3600),
        ("m", 60),
        ("s", 1),
    ]
    for suffix, scale in units:
        if remaining < scale:
            continue
        amount = remaining // scale
        remaining %= scale
        parts.append(f"{amount}{suffix}")
        if len(parts) >= 3:
            break
    return " ".join(parts) if parts else "0s"


def _js_object_array_to_python(raw: str) -> list[dict[str, Any]]:
    jsonish = re.sub(r"([{,])([A-Za-z_][A-Za-z0-9_]*):", r'\1"\2":', raw)
    jsonish = re.sub(
        r"(?<=:|\[|,)\s*0x[0-9A-Fa-f]+",
        lambda m: str(int(m.group(0).strip(), 16)),
        jsonish,
    )
    return json.loads(f"[{jsonish}]")


def _extract_js_array(source: str, var_name: str) -> str | None:
    marker = f"{var_name}=["
    start = source.find(marker)
    if start < 0:
        return None
    i = start + len(marker)
    depth = 1
    in_string = False
    escaped = False
    quote_char = ""
    chunks: list[str] = []
    while i < len(source):
        ch = source[i]
        if in_string:
            chunks.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote_char:
                in_string = False
        else:
            if ch in ("'", '"'):
                in_string = True
                quote_char = ch
                chunks.append(ch)
            elif ch == "[":
                depth += 1
                chunks.append(ch)
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    return "".join(chunks)
                chunks.append(ch)
            else:
                chunks.append(ch)
        i += 1
    return None


def _extract_json_parse_array(source: str, var_name: str) -> str | None:
    match = re.search(rf"\b{re.escape(var_name)}=JSON\.parse\('((?:\\.|[^'])*)'\)", source)
    if not match:
        return None
    raw = match.group(1).strip()
    # The content is already valid JSON (e.g. '[{"level":1,...}]').
    # Strip the outer brackets so the caller can re-wrap via _js_object_array_to_python,
    # which matches the format returned by _extract_js_array.
    if raw.startswith("[") and raw.endswith("]"):
        return raw[1:-1]
    return None


@lru_cache(maxsize=1)
def fetch_ika_tools_tables() -> dict[str, list[dict[str, Any]]]:
    home = requests.get(IKA_TOOLS_URL, timeout=20)
    home.raise_for_status()
    match = re.search(r'src="\./assets/(index-[^"]+\.js)"', home.text)
    if not match:
        raise RuntimeError("ika_tools_bundle_not_found")

    bundle_url = f"{IKA_TOOLS_URL}assets/{match.group(1)}"
    js = requests.get(bundle_url, timeout=30)
    js.raise_for_status()
    source = js.text

    mapping_match = re.search(r"const rl=\{(.*?)\},E1=", source, re.DOTALL)
    if not mapping_match:
        raise RuntimeError("ika_tools_mapping_not_found")

    tables: dict[str, list[dict[str, Any]]] = {}
    for match in re.finditer(r"([A-Za-z0-9_]+):([A-Za-z0-9_]+)", mapping_match.group(1)):
        slug = match.group(1).strip()
        var_name = match.group(2).strip()
        raw_array = _extract_js_array(source, var_name)
        if not raw_array:
            raw_array = _extract_json_parse_array(source, var_name)
        if not raw_array:
            continue
        try:
            # _extract_js_array returns content starting with '[' but missing
            # the final ']'. The bundle uses unquoted JS keys so json.loads
            # fails; strip the leading '[' and let _js_object_array_to_python
            # quote the keys and re-wrap with '[...]'.
            inner = raw_array.lstrip()
            if inner.startswith("["):
                inner = inner[1:]
            tables[slug] = _js_object_array_to_python(inner)
        except Exception:
            continue

    if not tables:
        raise RuntimeError("ika_tools_tables_empty")
    return tables


def get_ika_tools_tables() -> dict[str, list[dict[str, Any]]]:
    """N-346: the table kept in the hub first (when the option is on); ika-tools only when it is missing or broken."""
    from apps.jobs.services.building_tables import load_building_tables, local_tables_enabled

    if local_tables_enabled():
        kept = load_building_tables(BUILDING_TO_IKA_TOOLS.values())
        if kept:
            return kept
    return fetch_ika_tools_tables()


def _get_snapshot_city(game_account, city_id: str | int) -> dict[str, Any] | None:
    try:
        snapshot = AccountSnapshot.objects.get(game_account=game_account)
    except AccountSnapshot.DoesNotExist:
        return None
    cities = snapshot.cities
    if isinstance(cities, dict):
        cities = cities.get("cities", [])
    for city in cities or []:
        if str(city.get("id")) == str(city_id):
            return city
    return None


def _city_resource_stock(city: dict[str, Any]) -> dict[str, int]:
    return {
        "wood": _parse_int(city.get("wood")),
        "wine": _parse_int(city.get("wine")),
        "marble": _parse_int(city.get("marble")),
        "glas": _parse_int(city.get("crystal")),
        "sulfur": _parse_int(city.get("sulfur")),
    }


def _city_reducer_levels(city: dict[str, Any]) -> tuple[dict[str, int], int]:
    levels = {key: 0 for key in RESOURCE_KEYS}
    chronos_level = 0
    for item in city.get("buildings") or []:
        building_id = _canonical_building_id(str(item.get("building") or "").strip())
        level = _parse_int(item.get("level"))
        for resource_key, reducer_building in REDUCER_BUILDINGS.items():
            if building_id == reducer_building:
                levels[resource_key] = level
        if building_id == "chronos_forge":
            chronos_level = level
    return levels, chronos_level


def _cost_after_reduction(base: int, research_reduction: int, building_reduction: int) -> int:
    """N-357: the game truncates the discounted cost (Esconderijo 34: 72.324 x 0,46 = 33.269,04 -> 33.269 and
    35.141 x 0,46 = 16.164,86 -> 16.164); in whole numbers so an exact value never loses 1 to a float."""
    if base <= 0:
        return 0
    return max(0, int(base) * (100 - int(research_reduction) - int(building_reduction)) // 100)


def _adjusted_time(
    seconds: int,
    time_modifier: str,
    chronos_reduction: float,
    government_reduction: int = 0,
) -> int:
    # ika-tools stores construction rows at 3x-speed reference; restore the
    # real 1x base first, then apply world/government/Chronos reductions.
    value = float(seconds) * 3.0
    if time_modifier == ":3":
        value = value / 3.0
    else:
        value *= 1 - (_parse_int(time_modifier) / 100.0)
    if chronos_reduction > 0:
        value *= 1 - (chronos_reduction / 100.0)
    if government_reduction > 0:
        value *= 1 - (government_reduction / 100.0)
    return max(0, int(math.ceil(value)))


def _get_chronos_reduction(chronos_rows: list[dict[str, Any]], chronos_level: int) -> float:
    for row in chronos_rows:
        if _parse_int(row.get("level")) == chronos_level:
            return float(row.get("construction_time_reduction") or 0.0)
    return 0.0


def _get_city_building_levels(city: dict[str, Any]) -> dict[str, int]:
    levels: dict[str, int] = {}
    for item in city.get("buildings") or []:
        building_id = _canonical_building_id(str(item.get("building") or "").strip())
        if not building_id or building_id == "empty":
            continue
        levels[building_id] = _parse_int(item.get("level"))
    return levels


def _get_city_building_at_position(city: dict[str, Any], position: str | int) -> tuple[str, int]:
    wanted = _parse_int(position, default=-1)
    if wanted < 0:
        return "", 0
    for item in city.get("buildings") or []:
        if _parse_int(item.get("position"), default=-2) != wanted:
            continue
        return _canonical_building_id(str(item.get("building") or "").strip()), _parse_int(item.get("level"))
    return "", 0


def build_construction_preview(
    *,
    game_account,
    city_id: str | int,
    building_position: str | int | None = None,
    building_type: str | None = None,
    target_level: int,
    research_reduction: int = 14,
    build_time_reduction: str = "0",
    government_time_reduction: int = 0,
) -> ConstructionPreview | None:
    city = _get_snapshot_city(game_account, city_id)
    if not city:
        return None

    if building_position not in (None, ""):
        building_id, current_level = _building_key_from_position(city, building_position)
    else:
        building_id = _canonical_building_id(str(building_type or "").strip())
        current_level = int(_get_city_building_levels(city).get(building_id, 0))
    if not building_id:
        return None

    ika_key = BUILDING_TO_IKA_TOOLS.get(building_id)
    tables = get_ika_tools_tables()
    rows = tables.get(ika_key or "")
    if not rows:
        notes = [f"Sem tabela de custos mapeada para {building_id}."]
        return ConstructionPreview(
            building_id=building_id,
            building_name=get_building_info(building_id).get("name", building_id),
            building_icon=get_building_info(building_id).get("icon"),
            city_name=str(city.get("name") or ""),
            current_level=current_level,
            target_level=target_level,
            research_reduction=research_reduction,
            build_time_reduction=build_time_reduction,
            chronos_level=0,
            chronos_reduction=0.0,
            reducer_levels={key: 0 for key in RESOURCE_KEYS},
            simulated_reducer_levels={key: 0 for key in RESOURCE_KEYS},
            final_chronos_level=0,
            final_chronos_reduction=0.0,
            totals={key: 0 for key in RESOURCE_KEYS},
            missing={key: 0 for key in RESOURCE_KEYS},
            available=_city_resource_stock(city),
            base_seconds=0,
            adjusted_seconds=0,
            level_rows=[],
            notes=notes,
        )

    reducer_levels, chronos_level = _city_reducer_levels(city)
    simulated_reducer_levels = dict(reducer_levels)
    simulated_chronos_level = chronos_level
    chronos_rows = tables.get("chronos_forge") or []
    chronos_reduction = _get_chronos_reduction(chronos_rows, chronos_level)
    simulated_chronos_reduction = chronos_reduction

    desired_level = max(current_level + 1 if current_level > 0 else 1, _parse_int(target_level, default=1))
    level_rows = [
        row for row in rows
        if current_level < _parse_int(row.get("level")) <= desired_level
    ]

    totals = {key: 0 for key in RESOURCE_KEYS}
    available = _city_resource_stock(city)
    base_seconds = 0
    adjusted_seconds = 0
    normalized_rows: list[dict[str, Any]] = []

    for row in level_rows:
        row_costs: dict[str, int] = {}
        for resource_key in RESOURCE_KEYS:
            raw_value = row.get(resource_key)
            base_cost = _parse_int(raw_value) if raw_value is not None else 0
            reducer_level = simulated_reducer_levels.get(resource_key, 0)
            final_cost = _cost_after_reduction(base_cost, research_reduction, reducer_level)
            row_costs[resource_key] = final_cost
            totals[resource_key] += final_cost

        base_row_seconds = _seconds_from_duration(str(row.get("building_time") or ""))
        adjusted_row_seconds = _adjusted_time(
            base_row_seconds, build_time_reduction, simulated_chronos_reduction, government_time_reduction
        )
        base_seconds += base_row_seconds
        adjusted_seconds += adjusted_row_seconds
        normalized_rows.append({
            "level": _parse_int(row.get("level")),
            "costs": row_costs,
            "reducer_levels": dict(simulated_reducer_levels),
            "chronos_level": simulated_chronos_level,
            "chronos_reduction": simulated_chronos_reduction,
            "base_seconds": base_row_seconds,
            "adjusted_seconds": adjusted_row_seconds,
            "base_duration": _format_duration(base_row_seconds),
            "adjusted_duration": _format_duration(adjusted_row_seconds),
        })

        for resource_key, reducer_building in REDUCER_BUILDINGS.items():
            if building_id == reducer_building:
                simulated_reducer_levels[resource_key] = _parse_int(row.get("level"))
                break
        if building_id == "chronos_forge":
            simulated_chronos_level = _parse_int(row.get("level"))
            simulated_chronos_reduction = _get_chronos_reduction(chronos_rows, simulated_chronos_level)

    missing = {
        key: max(0, totals[key] - available.get(key, 0))
        for key in RESOURCE_KEYS
    }
    notes: list[str] = []
    if building_id in REDUCER_BUILDINGS.values() or building_id == "chronos_forge":
        notes.append("Simulação encadeada aplicada: níveis futuros usam os redutores e o Chronos resultantes das etapas anteriores.")
    if desired_level > (normalized_rows[-1]["level"] if normalized_rows else current_level):
        notes.append("A tabela externa não cobriu todos os níveis pedidos.")

    info = get_building_info(building_id)
    return ConstructionPreview(
        building_id=building_id,
        building_name=info.get("name", building_id),
        building_icon=info.get("icon"),
        city_name=str(city.get("name") or ""),
        current_level=current_level,
        target_level=desired_level,
        research_reduction=research_reduction,
        build_time_reduction=str(build_time_reduction or "0"),
        chronos_level=chronos_level,
        chronos_reduction=chronos_reduction,
        reducer_levels=reducer_levels,
        simulated_reducer_levels=simulated_reducer_levels,
        final_chronos_level=simulated_chronos_level,
        final_chronos_reduction=simulated_chronos_reduction,
        totals=totals,
        missing=missing,
        available=available,
        base_seconds=base_seconds,
        adjusted_seconds=adjusted_seconds,
        level_rows=normalized_rows,
        notes=notes,
    )


def build_construction_plan_preview(
    *,
    game_account,
    steps: list[dict[str, Any]],
    research_reduction: int = 14,
    build_time_reduction: str = "0",
    government_time_reduction: int = 0,
) -> ConstructionPlanPreview:
    tables = get_ika_tools_tables()
    chronos_rows = tables.get("chronos_forge") or []
    city_states: dict[str, dict[str, Any]] = {}
    totals = {key: 0 for key in RESOURCE_KEYS}
    reserved_local = {key: 0 for key in RESOURCE_KEYS}
    missing = {key: 0 for key in RESOURCE_KEYS}
    base_seconds = 0
    adjusted_seconds = 0
    preview_steps: list[dict[str, Any]] = []
    notes: list[str] = []

    for idx, step in enumerate(steps, start=1):
        city_id = str(step.get("city_id") or step.get("city") or "").strip()
        if not city_id:
            continue

        city_state = city_states.get(city_id)
        if not city_state:
            city = _get_snapshot_city(game_account, city_id)
            if not city:
                notes.append(f"Etapa {idx}: cidade {city_id} sem snapshot.")
                continue
            reducer_levels, chronos_level = _city_reducer_levels(city)
            city_state = {
                "city": city,
                "available": _city_resource_stock(city),
                "building_levels": _get_city_building_levels(city),
                "reducer_levels": dict(reducer_levels),
                "chronos_level": chronos_level,
                "chronos_reduction": _get_chronos_reduction(chronos_rows, chronos_level),
            }
            city_states[city_id] = city_state

        city = city_state["city"]
        building_id = _canonical_building_id(str(step.get("building_id") or step.get("building_type") or "").strip())
        if not building_id:
            if step.get("building_position") not in (None, ""):
                building_id, _ = _building_key_from_position(city, step.get("building_position"))
        if not building_id:
            notes.append(f"Etapa {idx}: edifício indefinido.")
            continue

        ika_key = BUILDING_TO_IKA_TOOLS.get(building_id)
        rows = tables.get(ika_key or "")
        if not rows:
            notes.append(f"Etapa {idx}: sem tabela de custos para {building_id}.")
            continue

        step_mode = str(step.get("mode") or "upgrade")
        if step_mode == "new":
            preferred_position = step.get("preferred_position")
            slot_building_id, slot_level = _get_city_building_at_position(city, preferred_position)
            current_level = slot_level if slot_building_id == building_id else 0
        else:
            building_position = step.get("building_position")
            if building_position not in (None, ""):
                slot_building_id, slot_level = _get_city_building_at_position(city, building_position)
                current_level = slot_level if slot_building_id == building_id else 0
            else:
                current_level = int(city_state["building_levels"].get(building_id, 0))
        asked_level = _parse_int(step.get("target_level"), 0)
        if asked_level > 0 and current_level >= asked_level:
            # N-185: already there. It used to become "current + 1" and the plan built a level more than asked
            # (Oculista 31 for 30, Academia 22 for 20). Kept in the plan, with nothing left to build.
            info = get_building_info(building_id)
            preview_steps.append({
                "index": idx, "city_id": city_id, "city_name": str(city.get("name") or city_id),
                "building_id": building_id, "building_name": info.get("name", building_id),
                "building_icon": info.get("icon"), "building_position": str(step.get("building_position") or ""),
                "mode": step_mode, "slot_types": list(step.get("slot_types") or []),
                "preferred_position": str(step.get("preferred_position") or ""),
                "from_level": current_level, "target_level": asked_level, "done": True,
                "totals": {key: 0 for key in RESOURCE_KEYS}, "reserved_local": {key: 0 for key in RESOURCE_KEYS},
                "missing": {key: 0 for key in RESOURCE_KEYS}, "base_seconds": 0, "adjusted_seconds": 0,
                "base_duration": _format_duration(0), "adjusted_duration": _format_duration(0), "level_rows": [],
            })
            continue
        target_level = max(current_level + 1 if current_level > 0 else 1, asked_level or 1)
        level_rows = [row for row in rows if current_level < _parse_int(row.get("level")) <= target_level]
        if not level_rows:
            notes.append(f"Etapa {idx}: nenhuma etapa calculada para {building_id} até {target_level}.")
            continue

        step_totals = {key: 0 for key in RESOURCE_KEYS}
        step_reserved_local = {key: 0 for key in RESOURCE_KEYS}
        step_missing = {key: 0 for key in RESOURCE_KEYS}
        step_base_seconds = 0
        step_adjusted_seconds = 0
        step_level_rows: list[dict[str, Any]] = []

        for row in level_rows:
            row_costs = {key: 0 for key in RESOURCE_KEYS}
            for resource_key in RESOURCE_KEYS:
                base_cost = _parse_int(row.get(resource_key)) if row.get(resource_key) is not None else 0
                reducer_level = int(city_state["reducer_levels"].get(resource_key, 0))
                final_cost = _cost_after_reduction(base_cost, research_reduction, reducer_level)
                row_costs[resource_key] = final_cost
                if final_cost <= 0:
                    continue
                step_totals[resource_key] += final_cost
                totals[resource_key] += final_cost
                local_commit = min(final_cost, int(city_state["available"].get(resource_key, 0)))
                if local_commit > 0:
                    city_state["available"][resource_key] -= local_commit
                    step_reserved_local[resource_key] += local_commit
                    reserved_local[resource_key] += local_commit
                if final_cost > local_commit:
                    shortfall = final_cost - local_commit
                    step_missing[resource_key] += shortfall
                    missing[resource_key] += shortfall

            base_row_seconds = _seconds_from_duration(str(row.get("building_time") or ""))
            adjusted_row_seconds = _adjusted_time(
                base_row_seconds,
                build_time_reduction,
                float(city_state["chronos_reduction"]),
                government_time_reduction,
            )
            step_base_seconds += base_row_seconds
            step_adjusted_seconds += adjusted_row_seconds
            step_level_rows.append({
                "level": _parse_int(row.get("level")),
                "costs": row_costs,
                "base_seconds": base_row_seconds,
                "adjusted_seconds": adjusted_row_seconds,
                "base_duration": _format_duration(base_row_seconds),
                "adjusted_duration": _format_duration(adjusted_row_seconds),
            })

            level_value = _parse_int(row.get("level"))
            city_state["building_levels"][building_id] = level_value
            for resource_key, reducer_building in REDUCER_BUILDINGS.items():
                if building_id == reducer_building:
                    city_state["reducer_levels"][resource_key] = level_value
                    break
            if building_id == "chronos_forge":
                city_state["chronos_level"] = level_value
                city_state["chronos_reduction"] = _get_chronos_reduction(chronos_rows, level_value)

        base_seconds += step_base_seconds
        adjusted_seconds += step_adjusted_seconds
        info = get_building_info(building_id)
        preview_steps.append({
            "index": idx,
            "city_id": city_id,
            "city_name": str(city.get("name") or city_id),
            "building_id": building_id,
            "building_name": info.get("name", building_id),
            "building_icon": info.get("icon"),
            "building_position": str(step.get("building_position") or ""),
            "mode": step_mode,
            "slot_types": list(step.get("slot_types") or []),
            "preferred_position": str(step.get("preferred_position") or ""),
            "from_level": current_level,
            "target_level": target_level,
            "totals": step_totals,
            "reserved_local": step_reserved_local,
            "missing": step_missing,
            "base_seconds": step_base_seconds,
            "adjusted_seconds": step_adjusted_seconds,
            "base_duration": _format_duration(step_base_seconds),
            "adjusted_duration": _format_duration(step_adjusted_seconds),
            "level_rows": step_level_rows,
        })

    if preview_steps:
        notes.append("Reserva local simulada: o plano consome o estoque atual da cidade entre as etapas, evitando contar o mesmo recurso duas vezes.")
    return ConstructionPlanPreview(
        steps=preview_steps,
        totals=totals,
        reserved_local=reserved_local,
        missing=missing,
        base_seconds=base_seconds,
        adjusted_seconds=adjusted_seconds,
        notes=notes,
    )


# ── N-308: what the other cities of the account can send, and what is really missing ──

WINE_GUARD_HOURS = 12           # the tavern keeps this many hours of wine in each city
DISTRIBUTE_ACTION = 3           # "Distribuir Recursos": its "Reserva mínima na origem" is what a giving city keeps
ORIGIN_RESERVE_DEFAULT = 50_000


def _origin_reserve(game_account) -> tuple[int, str]:
    """What each giving city keeps: the origin reserve of the account's own resource distribution, else its default.

    (The internal market's minimum stock is about selling to others; many accounts keep it very high, which
    would leave nothing to bring between their own cities.)
    """
    from apps.jobs.models import Job

    job = (Job.objects.filter(game_account=game_account, action_code=DISTRIBUTE_ACTION,
                              status__in=["queued", "scheduled", "running"])
           .order_by("-created_at").only("inputs_json").first())
    if job:
        try:
            value = json.loads(job.inputs_json or "{}").get("origin_reserve_stock")
            if value not in (None, ""):
                return max(int(value), 0), "da distribuição de recursos"
        except (TypeError, ValueError, AttributeError):
            pass
    return ORIGIN_RESERVE_DEFAULT, "padrão"
TRADEGOOD_KEY = {1: "wine", 2: "marble", 3: "glas", 4: "sulfur"}


def _snapshot_cities(game_account) -> list[dict[str, Any]]:
    snapshot = AccountSnapshot.objects.filter(game_account=game_account).first()
    cities = snapshot.cities if snapshot else []
    if isinstance(cities, dict):
        cities = cities.get("cities", [])
    return [city for city in (cities or []) if isinstance(city, dict) and city.get("id") is not None]


def _active_construction_reservations(game_account, exclude_job=None) -> dict[tuple[str, str], int]:
    from apps.jobs.models import ConstructionResourceReservation

    rows = ConstructionResourceReservation.objects.filter(game_account=game_account, status="active")
    if exclude_job is not None:
        rows = rows.exclude(job=exclude_job)
    reserved: dict[tuple[str, str], int] = {}
    for city_id, resource, amount in rows.values_list("city_id", "resource", "reserved_local_amount"):
        key = "glas" if resource == "crystal" else resource
        reserved[(str(city_id), key)] = reserved.get((str(city_id), key), 0) + max(int(amount or 0), 0)
    return reserved


def build_external_supply(game_account, plan_preview: ConstructionPlanPreview, exclude_job=None) -> dict[str, Any]:
    """Per resource, how much the account's cities can send to the plan right now, and what is left missing.

    A city may give what it has beyond: what this plan already takes from it (a city of the plan gives only
    what is left after its own steps), what other construction jobs have reserved there, the account's
    minimum stock per city (the same one the internal market keeps), and, for wine, the tavern's next hours.
    """
    min_stock, min_source = _origin_reserve(game_account)
    reserved = _active_construction_reservations(game_account, exclude_job=exclude_job)
    plan_use: dict[str, dict[str, int]] = {}
    for step in plan_preview.steps:
        used = plan_use.setdefault(str(step.get("city_id")), {key: 0 for key in RESOURCE_KEYS})
        for key in RESOURCE_KEYS:
            used[key] += int((step.get("reserved_local") or {}).get(key, 0) or 0)

    free_total = {key: 0 for key in RESOURCE_KEYS}
    rate_total = {key: 0.0 for key in RESOURCE_KEYS}
    rows: list[dict[str, Any]] = []
    for city in _snapshot_cities(game_account):
        city_id = str(city.get("id"))
        stock = _city_resource_stock(city)
        used = plan_use.get(city_id, {})
        wine_hour = max(_parse_int(city.get("wine_consumption")), 0)
        free: dict[str, int] = {}
        held: dict[str, int] = {}
        for key in RESOURCE_KEYS:
            other_jobs = reserved.get((city_id, key), 0)
            guard = wine_hour * WINE_GUARD_HOURS if key == "wine" else 0
            free[key] = max(stock[key] - int(used.get(key, 0)) - other_jobs - min_stock - guard, 0)
            held[key] = other_jobs
            free_total[key] += free[key]
        tradegood = _parse_int(city.get("produced_tradegood") or city.get("tradegood"), -1)
        rate_total["wood"] += float(city.get("resource_production_per_hour") or 0)
        lux_key = TRADEGOOD_KEY.get(tradegood)
        if lux_key:
            rate_total[lux_key] += float(city.get("tradegood_production_per_hour") or 0)
        rate_total["wine"] -= wine_hour
        rows.append({
            "city_id": city_id,
            "city_name": str(city.get("name") or city_id),
            "tradegood": lux_key or "",
            "in_plan": city_id in plan_use,
            "free": free,
            "held": {key: amount for key, amount in held.items() if amount > 0},
            "wine_guard": wine_hour * WINE_GUARD_HOURS,
            "gives": any(free.values()),
        })

    real = {key: max(int(plan_preview.missing.get(key, 0)) - free_total[key], 0) for key in RESOURCE_KEYS}
    covered = {key: min(free_total[key], int(plan_preview.missing.get(key, 0))) for key in RESOURCE_KEYS}
    when = []
    for key in RESOURCE_KEYS:
        if real[key] <= 0:
            continue
        rate = rate_total[key]
        when.append({"key": key, "duration": _format_duration(int(real[key] / rate * 3600)) if rate > 0 else ""})
    rows.sort(key=lambda row: (not row["gives"], row["in_plan"], row["city_name"].lower()))
    return {"free": free_total, "covered": covered, "real": real, "rows": rows, "when": when,
            "min_stock": min_stock, "min_source": min_source}


# ── N-309: what a construction plan holds in each city — the next two levels it will build ──

RESERVATION_WINDOW_LEVELS = 2   # the same two levels the agent already brings resources for


def plan_building_entry(city: dict[str, Any], step: dict[str, Any]) -> dict[str, Any] | None:
    """The building of the step in the city snapshot (by its slot, or by type when the step has none).

    N-444: a new building may have gone up on another slot than the planned one; of the ones a city has only one of,
    the one that stands there is the step's."""
    new = str(step.get("mode") or "upgrade") == "new"
    position = step.get("preferred_position") if new else step.get("building_position")
    elsewhere = None
    wanted_ids = _building_ids_to_match(_canonical_building_id(str(step.get("building_id") or "")))
    for item in city.get("buildings") or []:
        raw = str(item.get("building") or "").strip()
        if raw not in wanted_ids and _canonical_building_id(raw) not in wanted_ids:
            continue
        if position not in (None, "") and _parse_int(item.get("position"), -2) != _parse_int(position, -1):
            elsewhere = elsewhere or item
            continue
        return item
    return elsewhere if new and not wanted_ids & MULTI_INSTANCE_BUILDINGS else None


def _city_steps(steps: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    by_city: dict[str, list[dict[str, Any]]] = {}
    for step in steps or []:
        if not isinstance(step, dict) or step.get("done"):
            continue
        city_id = str(step.get("city_id") or "").strip()
        if city_id:
            by_city.setdefault(city_id, []).append(step)
    return by_city


def _levels_to_build(city: dict[str, Any], city_steps: list[dict[str, Any]], told: Any) -> list[tuple[str, int, dict]]:
    """[(building name, level, costs)] of every level the plan still pays in the city, in the order it builds them.

    N-446: a step put first is first only up to the level chosen for it. The rest goes as the agent said in its last cycle
    (`told`: [[step, level]], it weighs time and resources), then in the order of the plan."""
    ranks = {(_parse_int(item[0]), _parse_int(item[1])): rank for rank, item in enumerate(told or [])
             if isinstance(item, (list, tuple)) and len(item) == 2} if isinstance(told, (list, tuple)) else {}
    found = []
    for step in city_steps:
        entry = plan_building_entry(city, step) if city else None
        current = _parse_int(entry.get("level")) if entry else _parse_int(step.get("from_level"))
        upgrading = bool(entry and (entry.get("is_upgrading") or entry.get("isBusy")))
        target, index, order = (_parse_int(step.get(key)) for key in ("target_level", "index", "priority_order"))
        until = (_parse_int(step.get("priority_level")) or target) if order > 0 else 0
        name = str(step.get("building_name") or step.get("building_id") or "")
        rows = {_parse_int(row.get("level")): row for row in step.get("level_rows") or [] if isinstance(row, dict)}
        for level in range(current + (2 if upgrading else 1), target + 1):
            if level in rows:
                key = (0, order, index, level) if level <= until else (1, ranks.get((index, level), len(ranks)), index, level)
                found.append((key, name, level, rows[level].get("costs") or {}))
    return [item[1:] for item in sorted(found, key=lambda item: item[0])]


def construction_window(steps: list[dict[str, Any]], cities: list[dict[str, Any]],
                        levels: int = RESERVATION_WINDOW_LEVELS, told: Any = None) -> dict[str, dict[str, Any]]:
    """{city_id: {"cost", "remaining", "parts", "city_name"}} for the plan steps against the cities' snapshot.

    `cost`: the next `levels` levels the plan will build in the city (a level being built now is already
    paid, so it starts after it; it may run into the next step). `remaining`: every level still to pay
    until the end of the plan. `parts`: [(building name, first level, last level)] of the window. `told`:
    {city_id: [[step, level]]}, the `window_steps` the agent leaves in the plan's inputs.
    """
    told = told if isinstance(told, dict) else {}
    city_by_id = {str(city.get("id")): city for city in cities or [] if isinstance(city, dict)}
    out: dict[str, dict[str, Any]] = {}
    for city_id, city_steps in _city_steps(steps).items():
        city = city_by_id.get(city_id) or {}
        cost = {key: 0 for key in RESOURCE_KEYS}
        remaining = {key: 0 for key in RESOURCE_KEYS}
        parts: list[list[Any]] = []
        for taken, (name, level, costs) in enumerate(_levels_to_build(city, city_steps, told.get(city_id))):
            for key in RESOURCE_KEYS:
                amount = max(_parse_int(costs.get(key)), 0)
                remaining[key] += amount
                if taken < levels:
                    cost[key] += amount
            if taken < levels:
                if parts and parts[-1][0] == name and parts[-1][2] == level - 1:
                    parts[-1][2] = level
                else:
                    parts.append([name, level, level])
        if any(cost.values()) or any(remaining.values()):
            out[city_id] = {"cost": cost, "remaining": remaining, "parts": parts,
                            "city_name": str(city.get("name") or city_steps[0].get("city_name") or city_id)}
    return out


def window_label(parts: list[list[Any]]) -> str:
    """From the level it will have to the one being paid for: "Santuário 21→23", "Santuário 29→30 · Armazém novo→1"."""
    return " · ".join(f"{name} {first - 1 if first > 1 else 'novo'}→{last}" for name, first, last in parts or [])


def window_reservations(steps: list[dict[str, Any]], cities: list[dict[str, Any]],
                        support_by_city: dict[str, dict[str, int]] | None = None) -> dict[str, dict[str, dict[str, int]]]:
    """{city_id: {resource: {"reserved_local", "shortfall"}}}: the window against what the city has
    (counted once per city), less what is already on its way."""
    city_by_id = {str(city.get("id")): city for city in cities or [] if isinstance(city, dict)}
    support_by_city = support_by_city or {}
    out: dict[str, dict[str, dict[str, int]]] = {}
    for city_id, window in construction_window(steps, cities).items():
        stock = _city_resource_stock(city_by_id.get(city_id) or {})
        support = support_by_city.get(city_id) or {}
        bucket = {}
        for key in RESOURCE_KEYS:
            need = window["cost"][key]
            if need <= 0:
                continue
            local = min(need, max(stock.get(key, 0), 0))
            bucket[key] = {"reserved_local": local,
                           "shortfall": max(need - local - max(_parse_int(support.get(key)), 0), 0)}
        if bucket:
            out[city_id] = bucket
    return out


ACTIVE_TRANSPORT_STATUSES = ("queued", "scheduled", "running")


def plan_support_in_transit(root_ids) -> dict[str, dict[str, dict[str, int]]]:
    """N-313: {root_id: {city_id: {resource: amount}}} the construction plans sent and that hasn't arrived yet —
    the plan's own transports (ac=2 in its tree), sent or about to be. Crystal as "glas"."""
    from apps.jobs.models import Job

    out: dict[str, dict[str, dict[str, int]]] = {}
    roots = [r for r in root_ids if r]
    if not roots:
        return out
    for root_id, raw in (Job.objects.filter(root_job_id__in=roots, action_code=2, status__in=ACTIVE_TRANSPORT_STATUSES)
                         .values_list("root_job_id", "inputs_json")):
        try:
            inputs = json.loads(raw or "{}") if isinstance(raw, str) else (raw or {})
        except ValueError:
            continue
        mode = str(inputs.get("monitor_mode") or "").strip()
        if mode and mode != "arrival_check":
            continue
        source = inputs.get("sent_resources") if mode == "arrival_check" else inputs
        source = source if isinstance(source, dict) else {}
        city_id = str(inputs.get("to_city") or "").strip()
        if not city_id:
            continue
        bucket = out.setdefault(str(root_id), {}).setdefault(city_id, {})
        for key in ("wood", "wine", "marble", "crystal", "sulfur"):
            try:
                amount = int(source.get(key) or (source.get("glas") if key == "crystal" else 0) or 0)
            except (TypeError, ValueError):
                amount = 0
            if amount > 0:
                store = "glas" if key == "crystal" else key
                bucket[store] = bucket.get(store, 0) + amount
    return out
