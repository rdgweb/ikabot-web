"""
Military runners — troop/fleet training, combat operations, and unit improvements.

Action codes:
    15    train_troops
     7    train_fleet
    11    send_troops
    12    attack
    13    pillage
    1203  upgrade_units   (Workshop / Oficina do Inventor)
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any


def _parse_int(v, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default

from core.runner_registry import register_runner
from runners.base import BaseRunner, RunnerResult
from sessions.game_session_service import LoginCooldownActive
from services.resource_transport import change_current_city, fetch_city_state, incoming_cargo_to_city

logger = logging.getLogger(__name__)

# Seconds to add as buffer after an improvement timer fires before rechecking
_FINISH_BUFFER = 90


# Fallback recheck interval when gold is insufficient or state is unclear (30 min)
_GOLD_RECHECK = 30 * 60
# Minimum reschedule interval
_MIN_RECHECK = 5 * 60

# N-419: nothing chosen can start until a building level or a research: no point in looking every half hour
_BLOCKED_RECHECK = 6 * 3600


def _to_int(raw: Any, default: int = 0) -> int:
    try:
        return int(float(raw))
    except Exception:
        return default


def _collect_improvement_levels(
    improvements: list[dict[str, Any]],
    target: dict[str, dict[str, int]],
) -> None:
    """Merge current_level per unit+branch into `target`.

    target shape: {str(unit_id): {"offensive": N, "defensive": N}}
    Only updates a key if the new value is >= existing (never downgrades).
    """
    for imp in improvements:
        uid = str(imp.get("unit_id") or imp.get("id") or "")
        if not uid:
            continue
        upgrade_type = str(imp.get("branch") or imp.get("upgrade_type") or "offensive").lower()
        current_lv = _to_int(imp.get("current_level"), -1)
        if current_lv < 0:
            continue
        if uid not in target:
            target[uid] = {}
        existing = target[uid].get(upgrade_type, -1)
        if current_lv > existing:
            target[uid][upgrade_type] = current_lv


def workshop_reading(state: dict[str, Any], city_id: Any, city_name: str) -> dict[str, Any] | None:
    """N-347: what the panel shows of the Workshop -- every unit and branch, with level, effect and the next level."""
    units = state.get("units") or {}
    if not units:
        return None
    from datetime import datetime, timezone
    return {"read_at": datetime.now(timezone.utc).isoformat(), "city_id": city_id, "city_name": city_name, "units": units}


def levels_from_units(units: dict[str, Any]) -> dict[str, dict[str, int]]:
    """{unit_id: {branch: level}} -- attack/defence, and the cargo of the merchant ship and the freighter."""
    out: dict[str, dict[str, int]] = {}
    for uid, unit in (units or {}).items():
        for branch in (unit or {}).get("branches") or []:
            if isinstance(branch, dict) and branch.get("key"):
                out.setdefault(str(uid), {})[str(branch["key"])] = _to_int(branch.get("level"), 0)
    return out


def workshop_label(imp: dict[str, Any]) -> str:
    """N-347: "Fundeiro - Dano 5" -- which improvement the held crystal is for."""
    unit = str(imp.get("unit_name") or "").strip()
    stat = str(imp.get("upgrade_type_desc") or "").strip()
    level = _to_int(imp.get("next_level"), 0)
    if unit and stat and level:
        return f"{unit} - {stat} {level}"
    return str(imp.get("name") or "Oficina")


# N-419: the form's units by the game's own id. The name the game shows changes with the language and the accents
# ("Carabineiro", "Aríete", "Girocóptero" and "Balão-Bombardeiro" were never found by name).
WORKSHOP_UNIT_IDS = {
    "hoplita": 303, "gigante": 308, "lanceiro": 315, "espadachim": 302, "fundeiro": 301, "arqueiro": 313,
    "atirador": 304, "ariete": 307, "catapulta": 306, "morteiro": 305, "girocoptero": 312, "balao": 309,
    "lancachamas": 211, "ariete_vapor": 216, "trieme": 210, "barco_balista": 213, "barcocatapulta": 214,
    "barcomorteiro": 215, "lanca_foguetes": 217, "submergivel": 212, "lancha_rapida": 218, "porta_balaos": 219,
    "barco_mercante": 201, "cargueiro": 204,
}
_UNIT_KEYS = {uid: key for key, uid in WORKSHOP_UNIT_IDS.items()}
_BRANCH_FIELDS = (("offensive", "attack_max"), ("defensive", "defense_max"), ("capacity", "capacity_max"))


def unit_limits(unit_targets: list[Any]) -> dict[str, dict[str, int | None]]:
    """{unit key: {branch: highest level}} from the form: 0 = up to the last level, -1 = branch not chosen.
    Older jobs had one max_level for the whole unit (None = no limit)."""
    out: dict[str, dict[str, int | None]] = {}
    for target in unit_targets or []:
        if not isinstance(target, dict):
            continue
        key = str(target.get("key") or "").strip().lower()
        if not key:
            continue
        if any(field in target for _, field in _BRANCH_FIELDS):
            out[key] = {branch: -1 if target.get(field) in ("", None) else max(0, _to_int(target.get(field), 0))
                        for branch, field in _BRANCH_FIELDS}
        else:
            legacy = max(0, _to_int(target.get("max_level"), 0)) or None
            out[key] = {"offensive": legacy, "defensive": legacy, "capacity": -1}
    return out


def what_is_left(units: dict[str, Any], unit_filter: dict[str, dict[str, int | None]] | None) -> dict[str, list[str]]:
    """N-419: among the chosen branches (all of them when unit_filter is None), the ones that can start now ("ready"),
    the ones the game does not allow yet ("blocked") and the chosen units the Workshop does not show ("missing").
    Nothing in the three = every chosen branch is at its limit."""
    left: dict[str, list[str]] = {"ready": [], "blocked": [], "missing": []}
    keys = [_UNIT_KEYS.get(_to_int(uid)) for uid in units] if unit_filter is None else list(unit_filter)
    for key in [k for k in keys if k]:
        unit = units.get(str(WORKSHOP_UNIT_IDS.get(key, 0)))
        limits = None if unit_filter is None else unit_filter[key]
        if not unit:
            if any(limit is None or limit >= 0 for limit in (limits or {}).values()):
                left["missing"].append(key)
            continue
        for branch in unit.get("branches") or []:
            limit = 0 if limits is None else limits.get(str(branch.get("key")), -1)
            nxt = branch.get("next")
            if (limit is not None and limit < 0) or not nxt or (limit and _to_int(branch.get("level")) >= limit):
                continue
            name = f"{unit.get('name')} {str(branch.get('stat') or '').lower()}".strip()
            left["blocked" if nxt.get("blocked") else "ready"].append(name)
    return left


def _duration_human(seconds: int) -> str:
    seconds = max(0, int(seconds or 0))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        m, s = divmod(seconds, 60)
        return f"{m}min" if s == 0 else f"{m}min {s}s"
    if seconds < 86400:
        h, rem = divmod(seconds, 3600)
        m = rem // 60
        return f"{h}h" if m == 0 else f"{h}h {m}min"
    d, rem = divmod(seconds, 86400)
    h = rem // 3600
    return f"{d}d" if h == 0 else f"{d}d {h}h"


def _parse_eta_seconds(raw: Any) -> int:
    text = str(raw or "").strip()
    if not text:
        return 0
    colon = re.fullmatch(r"(?:(\d+):)?(\d{1,2}):(\d{2})", text)
    if colon:
        h = _to_int(colon.group(1), 0)
        m = _to_int(colon.group(2), 0)
        s = _to_int(colon.group(3), 0)
        return h * 3600 + m * 60 + s
    total = 0
    for value, unit in re.findall(r"(\d+)\s*([dhms])", text.lower()):
        ivalue = _to_int(value)
        if unit == "d":
            total += ivalue * 86400
        elif unit == "h":
            total += ivalue * 3600
        elif unit == "m":
            total += ivalue * 60
        elif unit == "s":
            total += ivalue
    return total


def _movement_remaining_seconds(md: dict[str, Any], now: float | None = None) -> int:
    event_time = _to_int(md.get("event_time"), 0)
    if event_time > 0:
        current = time.time() if now is None else now
        return max(0, int(event_time - current))
    return _parse_eta_seconds(md.get("remaining_time") or md.get("duration") or "")


def _movement_matches_expected(md: dict[str, Any], expected: dict[str, Any]) -> bool:
    origin = str((md.get("origin") or {}).get("name") or "").strip().lower()
    target = str((md.get("target") or {}).get("name") or "").strip().lower()
    expected_origin = str(expected.get("from_city_name") or "").strip().lower()
    expected_target = str(expected.get("to_city_name") or "").strip().lower()
    if expected_origin and origin != expected_origin:
        return False
    if expected_target and target != expected_target:
        return False
    return True


_COST_KEYS = ("citizens", "wood", "wine", "marble", "crystal", "sulfur")
_COST_LABELS = {"citizens": "cidadãos", "wood": "madeira", "wine": "vinho", "marble": "mármore", "crystal": "cristal",
                "sulfur": "enxofre"}


def _training_capacity(train_state: dict[str, Any] | None) -> dict[str, Any] | None:
    """N-332: what a city can pay for right now, from its barracks/shipyard reading — the free citizens and stock the
    game sends with the page and each unit's cost there. None when the reading lacks either: no cap, as before."""
    state = train_state or {}
    budget = state.get("resources")
    units: dict[int, dict[str, Any]] = {}
    for unit in state.get("units") or []:
        uid = _to_int((unit or {}).get("unit_id"))
        if uid:
            units[uid] = {
                "costs": {key: _to_int(unit.get(key)) for key in _COST_KEYS if _to_int(unit.get(key)) > 0},
                "max": _to_int(unit.get("max_build")) if unit.get("has_slider") else None,
                "used": 0,
            }
    if not units or not isinstance(budget, dict) or not budget:
        return None
    return {"budget": {key: max(0, _to_int(budget.get(key))) for key in _COST_KEYS}, "units": units}


def _fill_costs(capacities: dict[int, dict[str, Any]], known: dict[str, dict[str, int]]) -> None:
    """N-398: a unit a city showed without its cost takes the cost another city of the account showed, so an order
    the city cannot pay is never sent again and again."""
    for capacity in capacities.values():
        for uid, info in (capacity or {}).get("units", {}).items():
            if not info.get("costs"):
                info["costs"] = dict(known.get(str(uid)) or {})


def _refusal_key(units: dict) -> str:
    return ",".join(f"{_to_int(uid)}:{_to_int(qty)}" for uid, qty in sorted(units.items(), key=lambda kv: _to_int(kv[0])))


def _fit_order(capacity: dict[str, Any] | None, order: dict) -> tuple[dict[int, int], dict[int, int]]:
    """Split an order into what the city pays now and what is left, spending that city's capacity. A unit its
    barracks did not list is left to the game (the check after training tells whether it went in)."""
    if not capacity:
        return {_to_int(uid): _to_int(qty) for uid, qty in order.items() if _to_int(qty) > 0}, {}
    budget = capacity["budget"]
    fits: dict[int, int] = {}
    left: dict[int, int] = {}
    for uid_raw, qty_raw in order.items():
        uid, qty = _to_int(uid_raw), _to_int(qty_raw)
        if not uid or qty <= 0:
            continue
        info = capacity["units"].get(uid)
        if info is None:
            fits[uid] = qty
            continue
        can = qty
        for key, cost in info["costs"].items():
            can = min(can, budget.get(key, 0) // cost)
        if info.get("max") is not None:
            can = min(can, info["max"] - info["used"])
        can = max(0, can)
        if can:
            for key, cost in info["costs"].items():
                budget[key] = budget.get(key, 0) - can * cost
            info["used"] += can
            fits[uid] = can
        if qty > can:
            left[uid] = qty - can
    return fits, left


def _shortage(capacity: dict[str, Any] | None, order: dict) -> str:
    """What a city lacks for an order, e.g. "40 cidadãos, 1.200 enxofre" ("" when unknown or nothing lacks)."""
    if not capacity:
        return ""
    need: dict[str, int] = {}
    for uid, qty in order.items():
        for key, cost in ((capacity["units"].get(_to_int(uid)) or {}).get("costs") or {}).items():
            need[key] = need.get(key, 0) + cost * _to_int(qty)
    parts = []
    for key in _COST_KEYS:
        lack = need.get(key, 0) - capacity["budget"].get(key, 0)
        if lack > 0:
            parts.append(f"{lack:,}".replace(",", ".") + f" {_COST_LABELS[key]}")
    return ", ".join(parts)


def _affordable(capacity: dict[str, Any] | None, uid: int, wanted: int) -> int | None:
    """How many of a unit a city pays now without spending its capacity; None when its reading lacked the costs."""
    if not capacity:
        return None
    import copy

    fits, _left = _fit_order(copy.deepcopy(capacity), {uid: wanted})
    return fits.get(uid, 0)


def _split_by_capacity(remaining: dict, capacities: dict[int, dict[str, Any] | None]) -> tuple[dict[int, dict[int, int]], dict[int, int]]:
    """N-349 (Distribuir): each unit's remaining quantity split across the cities in proportion to what each pays now
    (free citizens and stock), never more than a city pays; units in order, each spending the capacity it took. A city
    whose reading lacked the costs takes an even part of what the known ones cannot pay (the game decides, as before).
    Returns ({city: {unit: qty}}, {unit: qty no city takes now})."""
    plan: dict[int, dict[int, int]] = {}
    leftover: dict[int, int] = {}
    cities = list(capacities)
    for uid_raw, need_raw in remaining.items():
        uid, need = _to_int(uid_raw), _to_int(need_raw)
        if not uid or need <= 0:
            continue
        # the whole of what each city pays (not capped at the need): the parts follow the real capacity
        caps = {city: _affordable(capacities[city], uid, 10 ** 9) for city in cities}
        known = {city: cap for city, cap in caps.items() if cap}
        unknown = [city for city, cap in caps.items() if cap is None]
        total = sum(known.values())
        shares: dict[int, int] = {}
        if total >= need:
            exact = {city: need * cap / total for city, cap in known.items()}
            shares = {city: int(value) for city, value in exact.items()}
            for city in sorted(known, key=lambda c: exact[c] - shares[c], reverse=True)[:need - sum(shares.values())]:
                shares[city] += 1
        else:
            shares = dict(known)
            rest = need - total
            for index, city in enumerate(unknown):
                shares[city] = rest // len(unknown) + (1 if index < rest % len(unknown) else 0)
        for city, qty in shares.items():
            if qty <= 0:
                continue
            if capacities[city]:
                _fit_order(capacities[city], {uid: qty})            # spends what this city took
            plan.setdefault(city, {})[uid] = qty
        given = sum(q for q in shares.values() if q > 0)
        if need > given:
            leftover[uid] = need - given
    return plan, leftover


def _lacking(capacities: dict[int, dict[str, Any] | None], order: dict) -> str:
    """What the cities together lack for an order, by the unit costs they read: "cidadãos, enxofre" ("" if unknown)."""
    have: dict[str, int] = {}
    costs: dict[int, dict[str, int]] = {}
    for capacity in capacities.values():
        if not capacity:
            continue
        for key, value in capacity["budget"].items():
            have[key] = have.get(key, 0) + max(0, value)
        for uid, info in capacity["units"].items():
            costs.setdefault(uid, info.get("costs") or {})
    need: dict[str, int] = {}
    for uid, qty in order.items():
        for key, cost in costs.get(_to_int(uid), {}).items():
            need[key] = need.get(key, 0) + cost * _to_int(qty)
    return ", ".join(_COST_LABELS[key] for key in _COST_KEYS if need.get(key, 0) > have.get(key, 0))


def _queued_by_unit(train_state: dict[str, Any] | None) -> dict[str, int]:
    out: dict[str, int] = {}
    for entry in (train_state or {}).get("training_queue") or []:
        uid, qty = str(entry.get("unit_id") or ""), _to_int(entry.get("quantity"), 0)
        if uid and qty > 0:
            out[uid] = out.get(uid, 0) + qty
    return out


def _not_queued(before: dict[str, int], after: dict[str, int], ordered: dict) -> dict[int, int]:
    """N-332: the part of an order the barracks queue does not show after training (the game refused it)."""
    missing: dict[int, int] = {}
    for uid, qty in ordered.items():
        grew = after.get(str(uid), 0) - before.get(str(uid), 0)
        if grew < _to_int(qty):
            missing[_to_int(uid)] = _to_int(qty) - max(0, grew)
    return missing


def unit_names_by_id() -> dict[int, str]:
    """Unit id -> the name the military view writes ("303" -> "Hoplita"), so what the agent patches into the
    snapshot reads like what Verificar Status reads (N-145: the hub-only core.catalogs is not in the agent)."""
    try:
        from game_client.unit_stats import UNIT_STATS

        names = {int(uid): str(stats.get("name") or uid) for uid, stats in UNIT_STATS.items()}
    except Exception:
        names = {}
    try:
        from core.catalogs import TRAINING_UNITS          # present only where the hub's catalog is installed
    except Exception:
        return names
    for units in TRAINING_UNITS.values():
        for unit in units:
            names.setdefault(int(unit["id"]), unit["name"])
    return names

@register_runner(1203)
class UpgradeUnitsRunner(BaseRunner):
    """Automatically research unit improvements in the Workshop (Oficina do Inventor).

    Iterates all cities that have a Workshop building (optionally restricted
    to a specific city via ``city_id`` input).  For each city:
      - If an improvement is already in progress → records the remaining time.
      - If no improvement is in progress and improvements are available → starts
        the first matching one (respecting unit_targets filter and max_level).
      - If no improvements remain → logs completion for that city.

    The job reschedules itself for the shortest remaining timer across all
    cities (plus a small buffer).  If all cities are complete, the job ends
    successfully.

    Inputs (all optional):
        city_id             (str)          — restrict to a single city.
        unit_targets        (list[dict])   — [{"key": "hoplita", "attack_max": 5, "defense_max": null}, ...]
                                             empty list or omit = process everything.
        target_all          (bool)         — True if unit_targets is empty (upgrade all).
        min_crystal_reserve (int)          — skip city if crystal stock < this value.
        min_gold_reserve    (int)          — skip city if gold < this value.
        priority_mode       (str)          — offensive_first | defensive_first | shortest_first | cheapest_first
    """

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        ga_id = job.get("game_account_id")
        inputs = dict(job.get("inputs") or {})

        if not ga_id:
            return RunnerResult(success=False, data={"error": "missing_game_account"})

        # ── Parse user preferences ──
        unit_targets: list[dict[str, Any]] = list(inputs.get("unit_targets") or [])
        target_all: bool = bool(inputs.get("target_all")) or len(unit_targets) == 0
        min_crystal: int = max(0, _to_int(inputs.get("min_crystal_reserve"), 0))
        min_gold: int = max(0, _to_int(inputs.get("min_gold_reserve"), 0))
        priority_mode = str(inputs.get("priority_mode") or "offensive_first").strip() or "offensive_first"
        if priority_mode not in {"offensive_first", "defensive_first", "shortest_first", "cheapest_first"}:
            priority_mode = "offensive_first"

        unit_filter = {} if target_all else unit_limits(unit_targets)

        # ── Resolve target cities from snapshot ──
        snapshot = self._get_snapshot(jid, ga_id)
        if snapshot is None:
            self.log(jid, "warn", "Snapshot indisponivel; aguardando refresh")
            self._ensure_status_refresh(jid, ga_id)
            return RunnerResult(success=True, reschedule_seconds=_MIN_RECHECK, data={"status": "waiting_snapshot"})

        workshop_cities = self._find_workshop_cities(snapshot, inputs)
        if not workshop_cities:
            city_filter = str(inputs.get("city_id") or "").strip()
            if city_filter:
                self.log(jid, "error", f"Cidade {city_filter} nao tem Oficina do Inventor no snapshot")
                return RunnerResult(success=False, data={"error": "workshop_not_found"})
            self.log(jid, "info", "Nenhuma cidade com Oficina do Inventor encontrada no snapshot")
            return RunnerResult(success=True, data={"status": "no_workshop"})

        creds = self.resolve_credentials(aid, {}, game_account_id=ga_id)
        if not creds:
            return RunnerResult(success=False, data={"error": "missing_credentials"})

        try:
            client = self.get_or_login_game_client(jid, aid, ga_id, creds)
        except Exception as exc:
            self.log(jid, "error", f"Falha ao obter sessao de jogo: {exc}")
            return RunnerResult(success=False, data={"error": str(exc)})

        wait_seconds_per_city: list[int] = []
        # N-419: what each Workshop is researching, so that two cities never pick the same branch
        now_ts = int(time.time())
        running = {str(cid): entry for cid, entry in (inputs.get("workshop_running") or {}).items()
                   if isinstance(entry, dict) and _to_int(entry.get("until")) > now_ts}
        waiting_on: list[str] = []
        # N-347: crystal held in each Workshop city for the improvement it waits on (the panel and the transports see it)
        reservations: dict[str, dict[str, Any]] = {}
        started: list[dict[str, Any]] = []
        completed_cities: list[str] = []
        failed: list[dict[str, Any]] = []

        # Accumulated improvement levels across all workshop cities → saved to snapshot once
        accumulated_levels: dict[str, dict[str, int]] = {}
        reading: dict[str, Any] | None = None   # N-347: the full Workshop reading for the panel

        for city_id, city_name, position in workshop_cities:
            try:
                self.log(jid, "info", f"[{city_name}] Verificando Oficina do Inventor (pos={position})")
                change_current_city(client, city_id)
                state = client.get_workshop_state(city_id, position)
                city_snapshot = self._get_city_snapshot(snapshot, city_id)
                current_crystal = _to_int(
                    (city_snapshot.get("resources") or {}).get("crystal"),
                    _to_int(city_snapshot.get("crystal"), 0),
                )

                # ── Collect current improvement levels from this workshop ──
                _collect_improvement_levels(state.get("improvements") or [], accumulated_levels)
                for uid, branch_levels in levels_from_units(state.get("units") or {}).items():
                    accumulated_levels.setdefault(uid, {}).update(branch_levels)
                reading = workshop_reading(state, city_id, city_name) or reading

                current_gold = _to_int(state.get("gold"), 0)

                if state.get("in_progress"):
                    remaining = _to_int(state.get("remaining_seconds"), _GOLD_RECHECK)
                    remaining_text = str(state.get("remaining_text") or _duration_human(remaining))
                    self.log(
                        jid, "info",
                        f"[{city_name}] Melhoria em andamento — restam {remaining_text} ({remaining}s)",
                    )
                    wait_seconds_per_city.append(max(_MIN_RECHECK, remaining + _FINISH_BUFFER))
                    continue

                running.pop(str(city_id), None)

                # ── Gold reserve check (applies to whole city) ──
                if min_gold > 0 and current_gold < min_gold:
                    self.log(
                        jid, "info",
                        f"[{city_name}] Ouro insuficiente ({current_gold} < reserva {min_gold}); pulando",
                    )
                    wait_seconds_per_city.append(_GOLD_RECHECK)
                    continue

                improvements = list(state.get("improvements") or [])

                # ── First chosen improvement that can start and that no other city is researching ──
                busy = {(_to_int(entry.get("unit_id")), str(entry.get("branch")))
                        for cid, entry in running.items() if cid != str(city_id)}
                free = [imp for imp in improvements if (_to_int(imp.get("unit_id")), str(imp.get("branch"))) not in busy]
                chosen = self._pick_improvement(free, unit_filter, target_all, city_name, jid, priority_mode)

                if chosen is None:
                    left = what_is_left(state.get("units") or {}, None if target_all else unit_filter)
                    if state.get("partial") or not state.get("units"):
                        self.log(jid, "info", f"[{city_name}] Leitura da Oficina incompleta; tentando de novo mais tarde")
                        wait_seconds_per_city.append(_GOLD_RECHECK)
                    elif left["ready"]:
                        until = min((_to_int(entry.get("until")) for entry in running.values()), default=0)
                        self.log(jid, "info", f"[{city_name}] O que falta ja esta em pesquisa em outra cidade; aguardando")
                        wait_seconds_per_city.append(max(_MIN_RECHECK, until - now_ts) if until else _GOLD_RECHECK)
                    elif left["blocked"] or left["missing"]:
                        names = left["blocked"] or left["missing"]
                        self.log(jid, "info", f"[{city_name}] {len(names)} melhoria(s) escolhida(s) o jogo ainda nao libera "
                                              f"(nivel da Oficina ou pesquisa): {', '.join(names[:4])}"
                                              + (f" e mais {len(names) - 4}" if len(names) > 4 else ""))
                        waiting_on = names
                        wait_seconds_per_city.append(_BLOCKED_RECHECK)
                    else:
                        self.log(jid, "info", f"[{city_name}] Todas as melhorias escolhidas ja foram pesquisadas")
                        completed_cities.append(city_name)
                    continue

                imp_id = _to_int(chosen.get("id"), 0)
                imp_name = str(chosen.get("name") or f"Melhoria #{imp_id}")
                imp_gold = _to_int(chosen.get("gold_cost"), 0)
                imp_crystal = _to_int(chosen.get("crystal_cost"), 0)
                imp_duration = _to_int(chosen.get("duration_seconds"), 0)
                imp_duration_text = str(chosen.get("duration_text") or _duration_human(imp_duration))
                imp_upgrade_type = str(chosen.get("upgrade_type") or "offensive")
                if imp_crystal > 0:
                    reservations[str(city_id)] = {"city_name": city_name, "crystal": imp_crystal,
                                                  "label": workshop_label(chosen)}

                # N-347: gold is the account's; crystal must be in this city -- what is missing comes from the others
                if imp_gold and current_gold - imp_gold < min_gold:
                    self.log(jid, "info", f"[{city_name}] {imp_name}: ouro {current_gold:,} nao cobre {imp_gold:,}"
                                          + (f" mantendo a reserva {min_gold:,}" if min_gold else "") + "; aguardando")
                    wait_seconds_per_city.append(_GOLD_RECHECK)
                    continue
                try:
                    live_crystal = int(fetch_city_state(client, city_id).available_resources.get("crystal", current_crystal))
                except Exception:
                    live_crystal = current_crystal
                missing = imp_crystal + min_crystal - live_crystal
                if missing > 0:
                    wait = self._bring_crystal(jid, client, ga_id, snapshot, city_id, city_name, missing, min_crystal, imp_name)
                    wait_seconds_per_city.append(wait)
                    continue

                self.log(
                    jid, "info",
                    f"[{city_name}] Iniciando: {imp_name} "
                    f"(id={imp_id}, ouro={imp_gold}, cristal={imp_crystal}, duracao={imp_duration_text})",
                )
                client.start_workshop_improvement(
                    city_id,
                    position,
                    imp_id,
                    upgrade_type=imp_upgrade_type,
                )

                # N-419: the game answers the same way when it refuses; only the Workshop says whether it started
                after = client.get_workshop_state(city_id, position)
                if not after.get("in_progress"):
                    self.log(jid, "warn", f"[{city_name}] O jogo nao iniciou {imp_name}; tentando de novo mais tarde")
                    failed.append({"city_id": city_id, "city_name": city_name, "error": "not_started"})
                    wait_seconds_per_city.append(_GOLD_RECHECK)
                    continue
                reservations.pop(str(city_id), None)   # started: the crystal is spent, nothing held any more
                left_seconds = _to_int(after.get("remaining_seconds"), 0) or imp_duration
                running[str(city_id)] = {"unit_id": _to_int(chosen.get("unit_id")), "branch": str(chosen.get("branch") or ""),
                                         "until": int(time.time()) + left_seconds}
                imp_duration = left_seconds

                started.append({
                    "city_id": city_id,
                    "city_name": city_name,
                    "improvement_id": imp_id,
                    "improvement_name": imp_name,
                    "gold_cost": imp_gold,
                    "crystal_cost": imp_crystal,
                    "duration_seconds": imp_duration,
                })
                recheck = max(_MIN_RECHECK, imp_duration + _FINISH_BUFFER) if imp_duration > 0 else _GOLD_RECHECK
                wait_seconds_per_city.append(recheck)
                self.log(jid, "info", f"[{city_name}] Melhoria iniciada; proximo check em {_duration_human(recheck)}")

            except Exception as exc:
                logger.warning("UpgradeUnitsRunner: falha em %s (city=%s): %s", jid, city_name, exc)
                self.log(jid, "warn", f"[{city_name}] Erro ao processar Oficina: {exc}")
                failed.append({"city_id": city_id, "city_name": city_name, "error": str(exc)})
                wait_seconds_per_city.append(_GOLD_RECHECK)

        self.save_game_client(ga_id, client)

        # ── Persist improvement levels to snapshot ──
        if accumulated_levels:
            try:
                existing = self._get_snapshot(jid, ga_id) or {}
                merged = dict(existing.get("base_snapshot", {}).get("unit_improvements", {}))
                # Deep-merge: keep existing levels for units not seen in this run
                for uid, branch_data in accumulated_levels.items():
                    if uid not in merged:
                        merged[uid] = {}
                    merged[uid].update(branch_data)
                patch: dict[str, Any] = {"unit_improvements": merged}
                if reading:
                    patch["workshop"] = reading
                self.hub.patch_snapshot_base(ga_id, patch)
            except Exception as exc:
                logger.warning("UpgradeUnitsRunner: falha ao salvar unit_improvements: %s", exc)

        # ── Decide what to do next ──
        if not wait_seconds_per_city and completed_cities:
            self.log(jid, "info", "Oficina concluida: todas as melhorias escolhidas ja foram pesquisadas")
            return RunnerResult(
                success=True,
                data={
                    "status": "complete",
                    "completed_cities": completed_cities,
                    "started": started,
                },
            )

        next_wait = min(wait_seconds_per_city) if wait_seconds_per_city else _GOLD_RECHECK
        self.log(
            jid, "info",
            f"Proximo ciclo em {_duration_human(next_wait)} | "
            f"iniciadas={len(started)}, completas={len(completed_cities)}, erros={len(failed)}",
        )
        return RunnerResult(
            success=True,
            reschedule_seconds=next_wait,
            reschedule_inputs={"workshop_reservations": reservations, "workshop_running": running},
            data={
                "status": "running",
                "waiting_on": waiting_on,
                "started": started,
                "completed_cities": completed_cities,
                "failed": failed,
            },
        )

    # ── Helpers ──

    _CRYSTAL_MIN_SEND = 500

    def _bring_crystal(self, jid: str, client: Any, ga_id: str, snapshot: dict[str, Any], city_id: Any, city_name: str,
                       missing: int, keep: int, imp_name: str) -> int:
        """N-347: ask the other cities for the crystal this Workshop lacks, within what each can spare (its own
        construction reservation and the job's crystal reserve stay). Returns how long to wait before the next look."""
        try:
            on_way = sum(int(cargo.get("glas", 0)) for _, cargo in incoming_cargo_to_city(client, city_id))
            eta = min((secs for secs, cargo in incoming_cargo_to_city(client, city_id) if cargo.get("glas")), default=0)
        except Exception:
            on_way, eta = 0, 0
        if on_way >= missing:
            self.log(jid, "info", f"[{city_name}] {imp_name}: {on_way:,} de cristal ja a caminho; aguardando a chegada")
            return max(_MIN_RECHECK, eta + _FINISH_BUFFER)
        # N-419: a transport still waiting for ships is not on its way yet; asking again would send the crystal twice
        try:
            asked = sum(_to_int((entry.get("resources") or {}).get("crystal"))
                        for entry in (self.hub.get_transport_support(jid) or {}).get("entries") or []
                        if str(entry.get("to_city")) == str(city_id) and not entry.get("monitor_mode"))
        except Exception as exc:  # noqa: BLE001 - not knowing what was asked, wait instead of asking twice
            self.log(jid, "warn", f"Transportes pedidos indisponiveis: {exc}")
            return _GOLD_RECHECK
        if on_way + asked >= missing:
            self.log(jid, "info", f"[{city_name}] {imp_name}: {asked:,} de cristal ja pedidos, esperando barcos")
            return _GOLD_RECHECK
        need = missing - on_way - asked
        try:
            reserved = (self.hub.get_construction_reservations(game_account_id=ga_id) or {}).get("reservations") or {}
        except Exception as exc:  # noqa: BLE001 - without the reservations, the donors keep only the job's reserve
            self.log(jid, "warn", f"Reservas de construcao indisponiveis: {exc}")
            reserved = {}
        cities = snapshot.get("cities") or []
        if isinstance(cities, dict):
            cities = list(cities.values())
        donors = []
        for city in cities:
            if not isinstance(city, dict) or str(city.get("id")) == str(city_id):
                continue
            stock = _to_int((city.get("resources") or {}).get("crystal"), _to_int(city.get("crystal"), 0))
            bucket = reserved.get(str(city.get("id"))) or {}
            hold = _to_int(bucket.get("glas", bucket.get("crystal", 0)), 0) + keep
            spare = stock - hold
            if spare >= self._CRYSTAL_MIN_SEND:
                donors.append((spare, str(city.get("id")), str(city.get("name") or city.get("id"))))
        donors.sort(reverse=True)
        sent = 0
        for spare, donor_id, donor_name in donors:
            if sent >= need:
                break
            amount = min(spare, need - sent)
            if amount < min(self._CRYSTAL_MIN_SEND, need - sent):
                continue
            self.hub.spawn_job(jid, action_code=2, inputs={
                "from_city": donor_id, "to_city": str(city_id), "crystal": int(amount),
                "transport_load_percent": "100", "confirm_arrival": True,
            })
            sent += amount
            self.log(jid, "info", f"[{city_name}] {imp_name}: pedindo {amount:,} de cristal de {donor_name}")
        if not sent:
            self.log(jid, "info", f"[{city_name}] {imp_name}: faltam {need:,} de cristal e nenhuma cidade tem sobrando"
                                  " (fora reservas); aguardando")
            return _GOLD_RECHECK
        if sent < need:
            self.log(jid, "info", f"[{city_name}] {imp_name}: so {sent:,} de {need:,} de cristal disponivel nas outras cidades")
        return _GOLD_RECHECK

    def _pick_improvement(
        self,
        improvements: list[dict[str, Any]],
        unit_filter: dict[str, dict[str, int | None]],
        target_all: bool,
        city_name: str,
        job_id: str,
        priority_mode: str,
    ) -> dict[str, Any] | None:
        """Return the first improvement that passes all filters, or None."""
        for imp in self._prioritize_improvements(improvements, priority_mode):
            if _to_int(imp.get("id"), 0) <= 0:
                continue
            imp_name = str(imp.get("name") or "").strip()
            imp_upgrade_type = str(imp.get("upgrade_type") or "offensive").strip().lower() or "offensive"

            # Unit filter
            if not target_all:
                matched_key = _UNIT_KEYS.get(_to_int(imp.get("unit_id"))) or self._match_unit_key(imp_name, unit_filter)
                if matched_key not in unit_filter:
                    continue
                branch_limits = unit_filter[matched_key]
                limit = branch_limits.get(str(imp.get("branch") or imp_upgrade_type), -1)
                if limit is not None and limit < 0:
                    continue   # this branch was not chosen for the unit
                max_lv = limit or 0   # None (older jobs) or 0 = no limit
                current_lv = _to_int(imp.get("current_level"), -1)
                if max_lv > 0 and current_lv >= max_lv:
                    self.log(
                        job_id, "info",
                        f"[{city_name}] {imp_name} — nivel {current_lv} >= limite {max_lv}; pulando",
                    )
                    continue
                if max_lv > 0 and current_lv < 0:
                    # Fallback only when the payload does not expose current_level.
                    lv_match = re.search(r"[Nn][íi]vel\s+(\d+)|[Ll]evel\s+(\d+)", imp_name)
                    if lv_match:
                        current_lv = _to_int(lv_match.group(1) or lv_match.group(2), 0)
                        if current_lv >= max_lv:
                            self.log(
                                job_id, "info",
                                f"[{city_name}] {imp_name} — nivel {current_lv} >= limite {max_lv}; pulando",
                            )
                            continue

            return imp

        return None

    @staticmethod
    def _prioritize_improvements(improvements: list[dict[str, Any]], priority_mode: str) -> list[dict[str, Any]]:
        priority_mode = str(priority_mode or "offensive_first").strip().lower() or "offensive_first"

        def branch_rank(imp: dict[str, Any], offensive_first: bool) -> int:
            upgrade_type = str(imp.get("upgrade_type") or "offensive").strip().lower()
            if offensive_first:
                return 0 if upgrade_type == "offensive" else 1
            return 0 if upgrade_type == "defensive" else 1

        if priority_mode == "defensive_first":
            return sorted(improvements, key=lambda imp: (branch_rank(imp, False), _to_int(imp.get("duration_seconds"), 0)))
        if priority_mode == "shortest_first":
            return sorted(
                improvements,
                key=lambda imp: (
                    _to_int(imp.get("duration_seconds"), 0),
                    branch_rank(imp, True),
                    _to_int(imp.get("gold_cost"), 0) + _to_int(imp.get("crystal_cost"), 0),
                ),
            )
        if priority_mode == "cheapest_first":
            return sorted(
                improvements,
                key=lambda imp: (
                    _to_int(imp.get("gold_cost"), 0) + _to_int(imp.get("crystal_cost"), 0),
                    _to_int(imp.get("duration_seconds"), 0),
                    branch_rank(imp, True),
                ),
            )
        return sorted(improvements, key=lambda imp: (branch_rank(imp, True), _to_int(imp.get("duration_seconds"), 0)))

    @staticmethod
    def _match_unit_key(imp_name: str, unit_filter: dict[str, int]) -> str | None:
        """Return the matching unit_filter key for an improvement name, or None."""
        lower = imp_name.lower()
        # Extract unit name (before " - ") to avoid "catapulta" matching "barco catapulta"
        unit_part = lower.split(" - ")[0].strip() if " - " in lower else lower
        # Exact match first
        for key in unit_filter:
            if key.lower() == unit_part:
                return key
        # Starts-with match (handles "Hoplita: Ataque Nivel 3" style names)
        for key in unit_filter:
            k = key.lower()
            if unit_part.startswith(k + " ") or unit_part.startswith(k + ":"):
                return key
        # Alias map for common name variations (matched against unit_part, not full string)
        aliases = {
            "hoplita": ["hoplite", "hoplita"],
            "espadachim": ["swordsman", "espadachim"],
            "arqueiro": ["archer", "arqueiro"],
            "fundeiro": ["slinger", "fundeiro"],
            "lanceiro": ["spearman", "lanceiro"],
            "atirador": ["gunsman", "atirador"],
            "lancachamas": ["flamethrower", "lança-chamas", "lancachamas"],
            "catapulta": ["catapult", "catapulta"],
            "morteiro": ["mortar", "morteiro"],
            "gigante": ["steam giant", "gigante a vapor", "gigante"],
            "girocoptero": ["gyrocopter", "girocoptero"],
            "ariete": ["ram ship", "navio ariete", "ariete"],
            "trieme": ["trireme", "trirreme", "trieme"],
            "barcocatapulta": ["catapult ship", "barco catapulta"],
            "balao": ["balloon", "balão"],
            "barcomorteiro": ["mortar ship", "barco morteiro"],
            "submergivel": ["submarine", "submergivel", "submergível"],
            "ariete_vapor": ["steam ram", "ariete a vapor", "aríete a vapor"],
            "barco_balista": ["ballista ship", "barco balista"],
            "lancha_rapida": ["paddle gunboat", "lancha rapida", "lancha rápida"],
            "lanca_foguetes": ["rocket ship", "lança-foguetes"],
            "porta_balaos": ["tender", "porta-balões", "porta balaos"],
            "barcoreparador": ["repair ship", "barco reparador"],
            "barco_mercante": ["merchant ship", "trade ship", "barco mercante", "navio mercante", "mercante"],
            "cargueiro": ["freighter", "navio cargueiro", "cargueiro"],
        }
        for key, alias_list in aliases.items():
            if key not in unit_filter:
                continue
            for alias in alias_list:
                a = alias.lower()
                if a == unit_part or unit_part.startswith(a + " ") or unit_part.startswith(a + ":"):
                    return key
        return None

    def _get_snapshot(self, job_id: str, game_account_id: str) -> dict[str, Any] | None:
        try:
            return self.hub.get_snapshot(game_account_id=game_account_id)
        except Exception as exc:
            self.log(job_id, "warn", f"Nao foi possivel obter snapshot: {exc}")
            return None

    @staticmethod
    def _get_city_snapshot(snapshot: dict[str, Any], city_id: int) -> dict[str, Any]:
        cities = snapshot.get("cities") or []
        if isinstance(cities, dict):
            cities = list(cities.values())
        for city in cities:
            if not isinstance(city, dict):
                continue
            if _to_int(city.get("id"), 0) == int(city_id):
                return city
        return {}

    def _ensure_status_refresh(self, job_id: str, game_account_id: str | None = None) -> None:
        """Spawn a check_status job if one is not already running."""
        try:
            self.ensure_status_refresh(job_id, game_account_id=game_account_id)
        except LoginCooldownActive:
            raise
        except Exception:
            pass

    @staticmethod
    def _find_workshop_cities(
        snapshot: dict[str, Any],
        inputs: dict[str, Any],
    ) -> list[tuple[int, str, int]]:
        """Return (city_id, city_name, building_position) for cities with a Workshop."""
        city_filter = str(inputs.get("city_id") or "").strip()
        results: list[tuple[int, str, int]] = []

        cities = snapshot.get("cities") or []
        if isinstance(cities, dict):
            cities = list(cities.values())

        for city in cities:
            if not isinstance(city, dict):
                continue
            city_id = _to_int(city.get("id"), 0)
            city_name = str(city.get("name") or city_id)
            if city_filter and str(city_id) != city_filter:
                continue

            for building in city.get("buildings") or []:
                building_type = str(building.get("building") or "").strip()
                if building_type != "workshop":
                    continue
                position = _to_int(building.get("position"), 0)
                if position >= 0:
                    results.append((city_id, city_name, position))
                break  # only one workshop per city

        return results


@register_runner(1005)
class TrainUnitsRunner(BaseRunner):
    """Train troops or fleet — one-time or maintain-garrison policy.

    Inputs:
        city_id         str     city with barracks/shipyard
        building_type   str     "troops" | "fleet"
        position        int     building slot position
        mode            str     "once" | "maintain"
        units           dict    {unit_id_str: quantity} — train these amounts
        target_garrison dict    {unit_id_str: target_count} — maintain mode targets
        recheck_minutes int     interval for maintain mode (default 120)
    """

    KEEP_WAITS = (10 * 60, 20 * 60, 40 * 60, 3600, 2 * 3600)     # after each failure in a row; then every 2 h
    KEEP_NOTICE_AT = 4                                          # one notice, on this failure in a row
    KEEP_SETUP_ERRORS = ("missing_city_id", "no_cities", "no_building_found", "no_units", "missing_credentials")

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        """N-384: a Manter never ends because one cycle failed (login, hub or game away). It tries again after a
        growing wait and says so once; the next cycle reads garrison and queue again, so nothing is ordered twice."""
        inputs = job.get("inputs") or {}
        if str(inputs.get("mode") or "once").strip() != "maintain":
            return self._run(job)
        from core.cancellation import JobCancelled

        jid = job["job_id"]
        try:
            result = self._run(job)
        except (LoginCooldownActive, JobCancelled):
            raise
        except Exception as exc:
            self.log(jid, "warn", f"Ciclo do Manter interrompido: {exc}")
            result = RunnerResult(success=False, data={"error": str(exc)})
        error = str((result.data or {}).get("error") or "")
        if result.success or error in self.KEEP_SETUP_ERRORS:
            if result.success and result.reschedule_seconds and inputs.get("_keep_failures"):
                result.reschedule_inputs = {k: v for k, v in (result.reschedule_inputs or inputs).items() if k != "_keep_failures"}
            return result
        failures = _to_int(inputs.get("_keep_failures")) + 1
        wait = self.KEEP_WAITS[min(failures, len(self.KEEP_WAITS)) - 1]
        self.log(jid, "warn", f"Manter continua: nova tentativa em {wait // 60} min ({failures}ª falha seguida)")
        return RunnerResult(success=failures != self.KEEP_NOTICE_AT, reschedule_seconds=wait,
                            reschedule_inputs={**(result.reschedule_inputs or inputs), "_keep_failures": failures},
                            data={**(result.data or {}), "status": "keep_retry", "failures": failures})

    def _run(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        ga_id = job.get("game_account_id")
        inputs = job.get("inputs") or {}

        city_id = _to_int(inputs.get("city_id"))
        building_type = str(inputs.get("building_type") or "troops").strip()
        position = _to_int(inputs.get("position"), 0)
        mode = str(inputs.get("mode") or "once").strip()
        maintain_scope = str(inputs.get("maintain_scope") or "local").strip()
        recheck_minutes = max(30, _to_int(inputs.get("recheck_minutes"), 120))

        self._raid_away = (job.get("raid_away") or {}) if building_type == "troops" else {}
        self._track_raid_training = (mode == "maintain" and building_type == "troops"
                                     and bool(job.get("track_raid_training")))
        replacement = inputs.get("raid_replacement") and mode == "once" and building_type == "troops"
        pending = False

        if mode == "distribute":
            return self._distribute(jid, aid, ga_id, inputs, building_type, recheck_minutes)

        # Multi-city maintain: selected_custom or selected_uniform
        if mode == "maintain" and maintain_scope in ("selected_custom", "selected_uniform"):
            return self._maintain_multi_city(jid, aid, ga_id, inputs, building_type, maintain_scope, recheck_minutes)

        if not city_id:
            self.log(jid, "error", 'city_id obrigatorio para modo local')
            return RunnerResult(success=False, data={"error": "missing_city_id"})

        creds = self.resolve_credentials(aid, inputs, game_account_id=ga_id)
        if not creds:
            self.log(jid, "error", 'Credenciais nao encontradas')
            return RunnerResult(success=False, data={"error": "missing_credentials"})

        client = self.get_or_login_game_client(jid, aid, ga_id, creds)

        try:
            # Auto-detect building position from snapshot if not provided
            if not position:
                try:
                    snap = self.hub.get_snapshot(game_account_id=ga_id)
                    bname = 'shipyard' if building_type == 'fleet' else 'barracks'
                    for city in (snap or {}).get('cities') or []:
                        if _to_int(city.get('id')) == city_id:
                            for b in city.get('buildings') or []:
                                if str(b.get('building') or '').strip() == bname:
                                    position = _to_int(b.get('position'))
                                    if position:
                                        self.log(jid, 'info', f'Posicao {bname} detectada: {position}')
                                        break
                            break
                except Exception:
                    pass
            if not position:
                bname = 'estaleiro' if building_type == 'fleet' else 'quartel'
                self.log(jid, 'error', f'Nenhum {bname} encontrado na cidade {city_id}')
                return RunnerResult(success=False, data={"error": "no_building_found"})

            # Fetch train options from game.
            state = client.fetch_barracks_state(city_id, position, building_type)
            units_in_game = {str(u["unit_id"]): u for u in state.get("units", [])}
            stationed_counts: dict[str, int] = {}
            if mode == "maintain":
                try:
                    stationed = client.fetch_stationed_units(city_id, building_type)
                    stationed_counts = {
                        str(uid): _to_int(qty)
                        for uid, qty in (stationed.get("counts") or {}).items()
                        if _to_int(qty) > 0
                    }
                except Exception as exc:
                    self.log(jid, "warn", f"Erro ao buscar guarnicao -- usando estado do edificio ({exc})")
            # Use snapshot occupation data (more reliable than HTML parse)
            occupied = False
            try:
                snap = self.hub.get_snapshot(game_account_id=ga_id)
                for city in (snap or {}).get('cities') or []:
                    if _to_int(city.get('id')) == city_id:
                        occupied = bool(city.get('city_occupied'))
                        break
            except Exception:
                occupied = state.get("occupied", False)

            if occupied:
                self.log(jid, 'warn', f'Cidade {city_id} ocupada -- custo dobrado para treinar')

            if mode == "maintain":
                # Build train order based on deficit vs target
                target_garrison: dict[str, int] = {}
                raw_target = inputs.get("target_garrison") or {}
                if isinstance(raw_target, dict):
                    target_garrison = {str(k): _to_int(v) for k, v in raw_target.items()}

                to_train: dict[int, int] = {}
                queued_now = _queued_by_unit(state)   # N-332: what is already in the queue counts, or each cycle reorders it
                for unit_id_str, target_qty in target_garrison.items():
                    if target_qty <= 0:
                        continue
                    current = _to_int(
                        stationed_counts.get(
                            unit_id_str,
                            (units_in_game.get(unit_id_str) or {}).get("current_count"),
                        ),
                        0,
                    ) + queued_now.get(unit_id_str, 0)
                    current += self._raid_away.get(str(city_id), {}).get(unit_id_str, 0)
                    deficit = max(0, target_qty - current)
                    if deficit > 0:
                        to_train[int(unit_id_str)] = deficit

                if not to_train:
                    self.log(jid, "info", f"Guarnição já no alvo — próxima verificação em {recheck_minutes}min")
                    self.save_game_client(ga_id or aid, client)
                    return RunnerResult(
                        success=True,
                        reschedule_seconds=recheck_minutes * 60,
                        reschedule_inputs=inputs,
                        data={"status": "at_target"},
                    )
            else:
                # One-time: train exactly what was specified
                raw_units = inputs.get("units") or {}
                to_train = {int(k): _to_int(v) for k, v in raw_units.items() if _to_int(v) > 0}

            if replacement:
                # The Hub debits confirmed Manter orders, including other training cities,
                # even after a replacement has been queued and is waiting for resources.
                remaining = self.hub.raid_training(jid)["remaining"]
                if not remaining:
                    self.log(jid, "info", "Reposição já coberta. Nenhuma ordem adicional.")
                    return RunnerResult(success=True)
                if units_in_game:
                    unavailable = set(remaining) - set(units_in_game)
                    if unavailable:
                        self.log(jid, "warn", f"Unidades indisponíveis no quartel: {sorted(unavailable)}")
                        remaining = {k: v for k, v in remaining.items() if k in units_in_game}
                        if not remaining:
                            return RunnerResult(success=False, data={"error": "units_unavailable"})
                fits, _ = _fit_order(_training_capacity(state), remaining)
                if not fits:
                    self.log(jid, "info", "Reposição do saque aguarda recursos no quartel.")
                    return RunnerResult(success=True, reschedule_seconds=1800, reschedule_inputs=inputs)
                reserved = self.hub.raid_training(jid, units=fits)
                to_train = {int(k): v for k, v in reserved["order"].items()}
                pending = reserved["pending"]
                if not to_train:
                    return RunnerResult(success=True, reschedule_seconds=1800 if pending else 0,
                                        reschedule_inputs=inputs)

            if not to_train:
                self.log(jid, "warn", "Nenhuma unidade para treinar")
                self.save_game_client(ga_id or aid, client)
                return RunnerResult(success=False, data={"error": "no_units"})

            # Log what we're training — combine game state names + static catalog fallback
            unit_names = {str(u["unit_id"]): u["name"] for u in state.get("units", []) if u.get("unit_id")}
            # Fallback: catalog with numeric ID -> name (e.g. "303" -> "Hoplita")
            for uid, name in unit_names_by_id().items():
                unit_names.setdefault(str(uid), name)
            summary = ", ".join(
                f"{unit_names.get(str(uid), uid)} x{qty}"
                for uid, qty in to_train.items()
            )
            if mode == "maintain":
                # N-332: train what the city pays now (free citizens and stock); the rest waits for the next check
                capacity = _training_capacity(state)
                fits, left = _fit_order(capacity, to_train)
                if left:
                    lack = _shortage(capacity, left)
                    left_summary = ", ".join(f"{unit_names.get(str(uid), uid)} x{qty}" for uid, qty in left.items())
                    self.log(jid, "info", f"Para {left_summary} faltam {lack or 'recursos'} -- completa na proxima verificacao")
                if not fits:
                    self.save_game_client(ga_id or aid, client)
                    return RunnerResult(
                        success=True,
                        reschedule_seconds=recheck_minutes * 60,
                        reschedule_inputs=inputs,
                        data={"status": "waiting_resources", "missing": {str(k): v for k, v in left.items()}},
                    )
                to_train = fits
                summary = ", ".join(f"{unit_names.get(str(uid), uid)} x{qty}" for uid, qty in to_train.items())
            self.log(jid, "info", f"Treinando: {summary}")

            queued_before = _queued_by_unit(state)
            self._reserve_maintenance(jid, city_id, to_train)
            result = client.train_units(city_id, position, to_train, building_type)
            refused: dict[int, int] = {}
            try:
                after = client.fetch_barracks_state(city_id, position, building_type)
                refused = _not_queued(queued_before, _queued_by_unit(after), to_train)
            except Exception as exc:
                self.log(jid, "warn", f"Treino enviado, mas a fila nao foi lida -- {exc}")
            self._release_refused(jid, city_id, refused)
            self.save_game_client(ga_id or aid, client)
            if refused:
                names = ", ".join(f"{unit_names.get(str(uid), uid)} x{qty}" for uid, qty in refused.items())
                self.log(jid, "warn", f"O jogo nao aceitou {names} -- a fila nao mostra a ordem")
                if mode != "maintain":
                    return RunnerResult(success=False, data={"error": "not_queued", "refused": {str(k): v for k, v in refused.items()}})
            else:
                self.log(jid, "info", f"Treino iniciado: {summary}")

            if mode == "maintain":
                return RunnerResult(
                    success=True,
                    reschedule_seconds=recheck_minutes * 60,
                    reschedule_inputs=inputs,
                    data={"status": "trained", "units": to_train},
                )
            if pending:
                return RunnerResult(success=True, reschedule_seconds=1800, reschedule_inputs=inputs,
                                    data={"units_trained": to_train})
            return RunnerResult(success=True, data={"units_trained": to_train})

        except Exception as exc:
            self.log(jid, "error", f"Treino falhou: {exc}")
            self.save_game_client(ga_id or aid, client)
            return RunnerResult(success=False, data={"error": str(exc)})

    def _reserve_maintenance(self, jid, city_id, units):
        if getattr(self, "_track_raid_training", False):
            receipt = self.hub.raid_training(jid, city_id=str(city_id), units=units)
            if not receipt.get("registered"):
                raise RuntimeError("Ordem do Manter já registrada ou sem confirmação do Hub.")

    def _release_refused(self, jid, city_id, refused):
        if refused and getattr(self, "_track_raid_training", False):
            self.hub.raid_training(jid, city_id=str(city_id), units=refused, rejected=True)

    def _distribute(self, jid, aid, ga_id, inputs, building_type, recheck_minutes):
        """N-349 (Distribuir): train a total across the chosen cities, each taking a part in proportion to what it
        pays now; what no city pays yet waits and is completed on the next checks, until the total is ordered.
        inputs: city_ids, units {unit: total}, distributed_done {unit: already ordered} (carried between runs)."""
        total = {str(k): _to_int(v) for k, v in (inputs.get("units") or {}).items() if _to_int(v) > 0}
        done = {str(k): _to_int(v) for k, v in (inputs.get("distributed_done") or {}).items() if _to_int(v) > 0}
        remaining = {uid: qty - done.get(uid, 0) for uid, qty in total.items() if qty - done.get(uid, 0) > 0}
        catalog = unit_names_by_id()

        def summary(units):
            return ", ".join(f"{catalog.get(_to_int(uid), uid)} x{qty}" for uid, qty in units.items() if _to_int(qty) > 0)

        if not remaining:
            self.log(jid, "info", f"Distribuicao concluida: {summary(total)}")
            return RunnerResult(success=True, data={"status": "complete", "units": total})

        bname = "shipyard" if building_type == "fleet" else "barracks"
        snap = self.hub.get_snapshot(game_account_id=ga_id)
        names: dict[int, str] = {}
        positions: dict[int, int] = {}
        for city in (snap or {}).get("cities") or []:
            cid = _to_int(city.get("id"))
            names[cid] = str(city.get("name") or cid)
            for building in city.get("buildings") or []:
                if str(building.get("building") or "").strip() == bname and _to_int(building.get("position")):
                    positions[cid] = _to_int(building.get("position"))
                    break
        city_ids = [cid for cid in (_to_int(c) for c in inputs.get("city_ids") or []) if cid in positions]
        if not city_ids:
            label = "estaleiro" if building_type == "fleet" else "quartel"
            self.log(jid, "error", f"Nenhuma das cidades escolhidas tem {label}")
            return RunnerResult(success=False, data={"error": "no_building_found"})

        creds = self.resolve_credentials(aid, inputs, game_account_id=ga_id)
        if not creds:
            self.log(jid, "error", "Credenciais nao encontradas")
            return RunnerResult(success=False, data={"error": "missing_credentials"})
        client = self.get_or_login_game_client(jid, aid, ga_id, creds)
        try:
            capacities: dict[int, dict[str, Any] | None] = {}
            before: dict[int, dict[str, int]] = {}
            offered: set[int] = set()
            for cid in city_ids:
                time.sleep(0.25)
                try:
                    state = client.fetch_barracks_state(cid, positions[cid], building_type)
                except Exception as exc:
                    self.log(jid, "warn", f"{names.get(cid, cid)}: {bname} nao lido -- fica fora desta rodada ({exc})")
                    continue
                capacities[cid] = _training_capacity(state)
                before[cid] = _queued_by_unit(state)
                offered.update(_to_int(u.get("unit_id")) for u in state.get("units") or [] if u.get("unit_id"))

            unavailable = {uid: qty for uid, qty in remaining.items() if offered and _to_int(uid) not in offered}
            if unavailable:
                # no city offers the unit (not researched / not built here): waiting would never complete it
                self.log(jid, "error", f"Nenhuma cidade escolhida oferece {summary(unavailable)} -- fica fora da distribuicao")
                for uid in unavailable:
                    remaining.pop(uid, None)
                    total.pop(uid, None)
            if not remaining:
                self.save_game_client(ga_id or aid, client)
                return RunnerResult(success=False, data={"error": "units_unavailable", "units": unavailable})

            plan, leftover = _split_by_capacity(remaining, capacities)
            for cid, order in plan.items():
                time.sleep(0.25)
                try:
                    client.train_units(cid, positions[cid], order, building_type)
                    after = client.fetch_barracks_state(cid, positions[cid], building_type)
                    refused = _not_queued(before.get(cid, {}), _queued_by_unit(after), order)
                except Exception as exc:
                    self.log(jid, "warn", f"{names.get(cid, cid)}: treino nao enviado -- {exc}")
                    continue
                accepted = {uid: qty - refused.get(uid, 0) for uid, qty in order.items() if qty - refused.get(uid, 0) > 0}
                for uid, qty in accepted.items():
                    done[str(uid)] = done.get(str(uid), 0) + qty
                if accepted:
                    self.log(jid, "info", f"{names.get(cid, cid)}: treinando {summary(accepted)}")
                if refused:
                    self.log(jid, "warn", f"{names.get(cid, cid)}: o jogo nao aceitou {summary(refused)} -- tenta de novo na proxima verificacao")
            self.save_game_client(ga_id or aid, client)

            missing = {uid: qty - done.get(uid, 0) for uid, qty in total.items() if qty - done.get(uid, 0) > 0}
            progress = {uid: done.get(uid, 0) for uid in total}
            next_inputs = {**inputs, "units": total, "distributed_done": progress}
            if not missing:
                self.log(jid, "info", f"Distribuicao concluida: {summary(total)}")
                return RunnerResult(success=True, data={"status": "complete", "units": total})
            lack = _lacking(capacities, leftover) if leftover else ""
            self.log(jid, "info", f"Faltam {summary(missing)}" + (f" (falta {lack})" if lack else "")
                     + f" -- completa na proxima verificacao, em {recheck_minutes} min")
            return RunnerResult(
                success=True,
                reschedule_seconds=recheck_minutes * 60,
                reschedule_inputs=next_inputs,
                data={"status": "waiting_resources", "done": progress, "missing": missing},
            )
        except LoginCooldownActive:
            raise
        except Exception as exc:
            self.log(jid, "error", f"Distribuicao falhou: {exc}")
            self.save_game_client(ga_id or aid, client)
            return RunnerResult(success=False, data={"error": str(exc)})

    def _patch_snapshot_city_garrisons(
        self,
        *,
        job_id: str,
        account_id: str,
        game_account_id: str | None,
        snapshot: dict[str, Any],
        city_ids: list[int],
        live_city_ids: set[int],
        city_current: dict[int, dict[str, int]],
        building_type: str,
        catalog: dict[int, str],
        city_names: dict[int, str],
    ) -> None:
        if not live_city_ids:
            return

        military = dict((snapshot or {}).get("military") or {})
        raw_by_city = military.get("by_city") or []
        unit_bucket = "fleet" if building_type == "fleet" else "troops"
        target_city_ids = {cid for cid in city_ids if cid in live_city_ids}
        if not target_city_ids:
            return

        seen: set[int] = set()
        changed = False
        by_city: list[Any] = []

        for entry in raw_by_city:
            item = dict(entry) if isinstance(entry, dict) else entry
            if not isinstance(item, dict):
                by_city.append(item)
                continue
            city_id = _to_int(item.get("city_id"), 0)
            if city_id not in target_city_ids:
                by_city.append(item)
                continue

            seen.add(city_id)
            current_counts = {
                catalog.get(_to_int(uid), str(uid)): _to_int(qty)
                for uid, qty in (city_current.get(city_id) or {}).items()
                if _to_int(qty) > 0
            }
            if dict(item.get(unit_bucket) or {}) != current_counts:
                changed = True
                item[unit_bucket] = current_counts
            if not item.get("city_name") and city_names.get(city_id):
                changed = True
                item["city_name"] = city_names[city_id]
            by_city.append(item)

        for city_id in target_city_ids - seen:
            changed = True
            by_city.append(
                {
                    "city_id": city_id,
                    "city_name": city_names.get(city_id, str(city_id)),
                    "fleet": {
                        catalog.get(_to_int(uid), str(uid)): _to_int(qty)
                        for uid, qty in (city_current.get(city_id) or {}).items()
                        if unit_bucket == "fleet" and _to_int(qty) > 0
                    },
                    "troops": {
                        catalog.get(_to_int(uid), str(uid)): _to_int(qty)
                        for uid, qty in (city_current.get(city_id) or {}).items()
                        if unit_bucket == "troops" and _to_int(qty) > 0
                    },
                }
            )

        if not changed:
            return

        military["by_city"] = by_city
        try:
            self.hub.update_snapshot(
                account_id,
                {
                    "base_snapshot": (snapshot or {}).get("base_snapshot") or {},
                    "cities": (snapshot or {}).get("cities") or [],
                    "military": military,
                    "source_job_id": job_id,
                },
                game_account_id=game_account_id,
            )
            self.log(job_id, "info", f"Snapshot militar atualizado com guarnicao real ({unit_bucket})")
        except Exception as exc:
            self.log(job_id, "warn", f"Snapshot militar nao atualizado com guarnicao real: {exc}")

    def _fit_train_plan(self, jid, train_plan, trainable_city_ids, city_capacity, city_names, catalog):
        """N-332: trim each city's order to what it pays now (free citizens and stock); what does not fit goes to the
        other cities of the Manter with room, in order. Returns the new plan and what no city can take this round."""
        def summary(units):
            return ', '.join(f'{catalog.get(_to_int(uid), uid)} x{qty}' for uid, qty in units.items())

        fitted: dict[int, dict[int, int]] = {}

        def add(city_id, units):
            bucket = fitted.setdefault(city_id, {})
            for uid, qty in units.items():
                bucket[uid] = bucket.get(uid, 0) + qty

        overflow: dict[int, int] = {}
        for city_id in trainable_city_ids:
            order = train_plan.get(city_id) or {}
            if not order:
                continue
            capacity = city_capacity.get(city_id)
            fits, left = _fit_order(capacity, order)
            if fits:
                add(city_id, fits)
            if left:
                for uid, qty in left.items():
                    overflow[uid] = overflow.get(uid, 0) + qty
                name = city_names.get(city_id, str(city_id))
                lack = _shortage(capacity, left)
                now = f'cabe {summary(fits)} agora' if fits else 'nada cabe agora'
                self.log(jid, 'info', f'{name}: {now}; para {summary(left)} faltam {lack or "recursos"} -- o resto vai para outra cidade')
        unplaced: dict[int, int] = {}
        for uid, qty in overflow.items():
            for city_id in trainable_city_ids:
                if qty <= 0:
                    break
                fits, left = _fit_order(city_capacity.get(city_id), {uid: qty}) if city_capacity.get(city_id) else ({}, {uid: qty})
                if fits:
                    add(city_id, fits)
                    self.log(jid, 'info', f'{city_names.get(city_id, str(city_id))}: treinando {summary(fits)} a mais para redistribuir depois')
                qty = left.get(uid, 0)
            if qty > 0:
                unplaced[uid] = qty
        if unplaced:
            self.log(jid, 'warn', f'Nenhuma cidade tem cidadaos/recursos livres para {summary(unplaced)} agora -- tenta de novo na proxima verificacao')
        return fitted, unplaced

    def _save_unit_costs(self, jid, game_account_id, building_type, unit_costs) -> None:
        """N-332: each unit's cost as this account's barracks/shipyard shows it (citizens included), for the
        Manter efetivo form to show what a target consumes."""
        if not game_account_id or not unit_costs:
            return
        key = "unit_costs_fleet" if building_type == "fleet" else "unit_costs_troops"
        try:
            self.hub.patch_snapshot_base(str(game_account_id), {key: {"read_at": int(time.time()), "units": unit_costs}})
        except Exception as exc:
            logger.debug("unit costs not saved for job %s: %s", jid, exc)

    def _save_training_queue(self, jid, game_account_id, snapshot, building_type, city_queue, catalog, now=None) -> None:
        """N-329: what is in each city's barracks (or shipyard) queue, for the game panel's Military tab.

        Only this job opens those pages (the city's military view, which Verificar Status reads, does not show the
        queue), so it keeps the queue in the snapshot with each order's end time: the panel counts down from it with
        no new reading. The troops job and the fleet job each own their key; a city not read this round keeps what
        was there until its orders end.
        """
        if not game_account_id or not city_queue:
            return
        import time as _time

        now = int(now if now is not None else _time.time())
        key = "training_queue_fleet" if building_type == "fleet" else "training_queue_troops"
        previous = (((snapshot or {}).get("base_snapshot") or {}).get(key) or {}).get("cities") or {}
        cities: dict[str, list[dict[str, Any]]] = {}
        for cid, entries in (previous.items() if isinstance(previous, dict) else []):
            kept = [e for e in entries or [] if isinstance(e, dict) and _to_int(e.get("ends_at")) > now]
            if kept:
                cities[str(cid)] = kept
        for city_id, entries in city_queue.items():
            rows = []
            for entry in entries or []:
                unit_id = _to_int(entry.get("unit_id"))
                quantity = _to_int(entry.get("quantity"))
                remaining = _to_int(entry.get("remaining_seconds"))
                if unit_id and quantity > 0 and remaining > 0:
                    rows.append({
                        "unit": catalog.get(unit_id, str(unit_id)),
                        "unit_id": unit_id,
                        "quantity": quantity,
                        "order": _to_int(entry.get("order"), 1),
                        "ends_at": now + remaining,
                    })
            if rows:
                cities[str(city_id)] = rows
            else:
                cities.pop(str(city_id), None)
        try:
            self.hub.patch_snapshot_base(str(game_account_id), {key: {"read_at": now, "cities": cities}})
        except Exception as exc:
            self.log(jid, "warn", f"Fila de treino nao enviada ao painel: {exc}")

    def _handle_surplus(self, jid, inputs, surplus, city_target_map, city_current, city_names, catalog, ga_id=None) -> list:
        """N-159: what is left in each city after the targets — every unit above its target, and every unit the city
        has no target for (the city keeps only what was asked).

        surplus_mode "keep" (default) leaves it; "gather" moves it to the main army; "gather_dismiss" moves what is at
        least surplus_min_pct% of the city's target and dismisses (ac=1204) the smaller rest. A unit without a target
        in the city is always moved, never dismissed (there is no target to measure it against). The main army is
        consolidate_city_id or, when empty, the city with the most troops in the last reading — the same city for the
        troops job and the fleet job. The main army's city is never a donor.
        """
        mode = str(inputs.get("surplus_mode") or "keep")
        if mode not in ("gather", "gather_dismiss"):
            return []
        main_raw = str(inputs.get("consolidate_city_id") or "").strip()
        if main_raw == "black_market":
            main = self._black_market_city(ga_id, city_target_map)
            if not main:
                self.log(jid, "warn", "Excedente: nenhuma cidade com Mercado Negro; nada movido.")
                return []
        else:
            main = _to_int(main_raw) or self._largest_army_city(ga_id, city_target_map)
        if not main:
            self.log(jid, "warn", "Excedente: sem exército principal (nenhuma cidade com tropas); nada movido.")
            return []
        min_pct = max(1, min(100, _to_int(inputs.get("surplus_min_pct"), 20)))
        main_name = city_names.get(main, str(main))
        # N-194: the troops reserved by the account's barbarian jobs (the assault team) stay where they are
        reserved: dict = {}
        farm_towns: set = set()
        try:
            answer = self.hub.get_troop_reservations(ga_id or "") or {}
            reserved = answer.get("reserved") or {}
            # N-194 (16/11): the troops a barbarian job moved to an island's town are its army there; gathering them
            # sent them straight back to Liberado all day
            farm_towns = {str(t) for t in answer.get("farm_towns") or []}
        except Exception as exc:  # noqa: BLE001 - without the list nothing reserved is known: nothing is gathered
            self.log(jid, "warn", f"Excedente: reservas não lidas ({exc}); nada movido nesta volta.")
            return []
        moves = []
        for donor_id, donor_surplus in surplus.items():
            if donor_id == main or str(donor_id) in farm_towns:
                continue
            gather, dismiss = {}, {}
            kept = reserved.get(str(donor_id)) or {}
            for uid_str, qty in (donor_surplus or {}).items():
                qty = _to_int(qty) - _to_int(kept.get(str(uid_str)))
                if qty <= 0:
                    continue
                target_qty = _to_int((city_target_map.get(donor_id) or {}).get(uid_str))
                if mode == "gather_dismiss" and target_qty > 0 and qty * 100 < min_pct * target_qty:
                    dismiss[uid_str] = qty
                else:
                    gather[uid_str] = qty
            donor_name = city_names.get(donor_id, str(donor_id))
            if gather:
                try:
                    self.hub.spawn_job(jid, action_code=1202, inputs={"from_city_id": donor_id, "to_city_id": main, "units": gather, "from_maintain": True})
                    summary = ", ".join(f"{catalog.get(_to_int(uid), uid)} x{qty}" for uid, qty in gather.items())
                    self.log(jid, "info", f"Excedente: {donor_name} -> exército principal {main_name} | {summary}")
                    moves.append({"from": donor_id, "to": main, "units": gather})
                except Exception as exc:
                    self.log(jid, "warn", f"Excedente: envio {donor_name} -> {main_name} falhou -- {exc}")
            if dismiss:
                try:
                    self.hub.spawn_job(jid, action_code=1204, inputs={"dismiss": {str(donor_id): dismiss}, "confirm": True})
                    summary = ", ".join(f"{catalog.get(_to_int(uid), uid)} x{qty}" for uid, qty in dismiss.items())
                    self.log(jid, "info", f"Excedente: dispensando em {donor_name} (menos de {min_pct}% do alvo) | {summary}")
                except Exception as exc:
                    self.log(jid, "warn", f"Excedente: dispensa em {donor_name} falhou -- {exc}")
        return moves

    @staticmethod
    def _training_allowance(city_ids, city_target_map, city_current, city_queued) -> dict[str, int]:
        """N-162: per unit, how many the account still lacks across these cities: the sum of the targets minus what
        is already there or being trained in any of them (a city trains for the ones without a barracks)."""
        need: dict[str, int] = {}
        have: dict[str, int] = {}
        for city_id in city_ids:
            for uid, qty in (city_target_map.get(city_id) or {}).items():
                need[str(uid)] = need.get(str(uid), 0) + _to_int(qty)
            for source in (city_current.get(city_id) or {}, city_queued.get(city_id) or {}):
                for uid, qty in source.items():
                    have[str(uid)] = have.get(str(uid), 0) + _to_int(qty)
        return {uid: max(0, total - have.get(uid, 0)) for uid, total in need.items()}

    def _largest_army_city(self, ga_id, city_target_map) -> int:
        """The city with the most troops in the account's last military reading (one answer for the troops job and
        the fleet job, so both gather in the same place); among the cities of this Manter."""
        try:
            snapshot = self.hub.get_snapshot(game_account_id=ga_id) or {}
        except Exception:
            snapshot = {}
        totals = {}
        for city in ((snapshot.get("military") or {}).get("by_city") or []):
            cid = _to_int(city.get("city_id"))
            if cid in city_target_map:
                totals[cid] = sum(_to_int(q) for q in (city.get("troops") or {}).values())
        if not totals or max(totals.values()) <= 0:
            return 0
        return max(sorted(totals), key=lambda cid: totals[cid])

    def _black_market_city(self, ga_id, city_target_map) -> int:
        """City with a Black Market in the last reading. With more than one, the one with the largest army."""
        try:
            snapshot = self.hub.get_snapshot(game_account_id=ga_id) or {}
        except Exception:
            snapshot = {}
        bm_ids = []
        for city in snapshot.get("cities") or []:
            if any(str((b or {}).get("building") or "") == "blackMarket" for b in city.get("buildings") or []):
                cid = _to_int(city.get("id"))
                if cid:
                    bm_ids.append(cid)
        if not bm_ids:
            return 0
        if len(bm_ids) == 1:
            return bm_ids[0]
        totals = {cid: 0 for cid in bm_ids}
        for city in ((snapshot.get("military") or {}).get("by_city") or []):
            cid = _to_int(city.get("city_id"))
            if cid in totals:
                totals[cid] = sum(_to_int(q) for q in (city.get("troops") or {}).values())
        return max(sorted(totals), key=lambda cid: totals[cid])

    def _maintain_multi_city(self, jid, aid, ga_id, inputs, building_type, maintain_scope, recheck_minutes):
        """Maintain garrison across multiple cities (selected_custom or selected_uniform)."""
        city_ids = [_to_int(c) for c in (inputs.get('city_ids') or []) if _to_int(c)]
        uniform_target = {str(k): _to_int(v) for k, v in (inputs.get('target_garrison') or {}).items() if _to_int(v) > 0}
        city_targets_raw = inputs.get('city_targets') or {}
        bname = 'shipyard' if building_type == 'fleet' else 'barracks'

        if not city_ids:
            self.log(jid, 'error', 'Nenhuma cidade selecionada')
            return RunnerResult(success=False, data={"error": "no_cities"})

        creds = self.resolve_credentials(aid, inputs, game_account_id=ga_id)
        if not creds:
            return RunnerResult(success=False, data={"error": "missing_credentials"})

        client = self.get_or_login_game_client(jid, aid, ga_id, creds)

        try:
            snap = self.hub.get_snapshot(game_account_id=ga_id)
            city_list = (snap or {}).get('cities') or []

            # Build city_id -> {name, position} from snapshot for cities that can train.
            city_meta = {}
            city_names = {}
            for city in city_list:
                cid = _to_int(city.get('id'))
                city_names[cid] = str(city.get('name') or cid)
                for b in city.get('buildings') or []:
                    if str(b.get('building') or '').strip() == bname:
                        pos = _to_int(b.get('position'))
                        if pos:
                            city_meta[cid] = {'name': str(city.get('name') or cid), 'position': pos}
                        break

            catalog = unit_names_by_id()

            import time as _time

            # Phase 1: fetch current stationed counts for all cities. Barracks/shipyard
            # pages describe training options, not reliable garrison distribution.
            city_current: dict[int, dict[str, int]] = {}
            city_target_map: dict[int, dict[str, int]] = {}
            city_live_ok: set[int] = set()

            # Build snapshot garrison map as fallback for live cityMilitary reads.
            snap_military = {}
            city_queued: dict[int, dict[str, int]] = {}
            city_queue: dict[int, list[dict[str, Any]]] = {}    # N-329: the queue as read, for the panel
            city_capacity: dict[int, dict[str, Any]] = {}       # N-332: free citizens/stock and unit costs per city
            unit_costs: dict[str, dict[str, int]] = {}
            occupied_costs: dict[str, dict[str, int]] = {}
            occupied_ids = {_to_int(c.get('id')) for c in city_list if c.get('city_occupied')}
            queue_wait_seconds: list[int] = []
            for bc in ((snap or {}).get('military') or {}).get('by_city') or []:
                if not isinstance(bc, dict):
                    continue
                cid = _to_int(bc.get('city_id'))
                if cid:
                    troop_fleet = bc.get('fleet' if building_type == 'fleet' else 'troops') or {}
                    # Convert name-keyed to catalog-id-keyed using catalog already built above
                    name_to_id = {v: str(k) for k, v in catalog.items()} if catalog else {}
                    snap_military[cid] = {name_to_id.get(k, k): _to_int(v) for k, v in troop_fleet.items()}

            for city_id in city_ids:
                target = dict(uniform_target)
                if maintain_scope == 'selected_custom':
                    raw = city_targets_raw.get(str(city_id)) or {}
                    if raw:
                        target = {str(k): _to_int(v) for k, v in raw.items() if _to_int(v) > 0}
                city_target_map[city_id] = target

                try:
                    _time.sleep(0.25)
                    state = client.fetch_stationed_units(city_id, building_type)
                    city_current[city_id] = {
                        str(uid): _to_int(qty)
                        for uid, qty in (state.get('counts') or {}).items()
                        if _to_int(qty) > 0
                    }
                    city_live_ok.add(city_id)
                except Exception as exc:
                    city_name = city_names.get(city_id, str(city_id))
                    self.log(jid, 'warn', f'{city_name}: erro ao buscar guarnicao -- usando snapshot ({exc})')
                    city_current[city_id] = snap_military.get(city_id, {})

                meta = city_meta.get(city_id)
                if meta:
                    try:
                        _time.sleep(0.25)
                        train_state = client.fetch_barracks_state(city_id, meta['position'], building_type)
                        city_queue[city_id] = list(train_state.get('training_queue') or [])
                        capacity = _training_capacity(train_state)
                        if capacity:
                            city_capacity[city_id] = capacity
                            # an occupied city pays double: its costs only if no free city showed the unit. The
                            # snapshot's occupation, as elsewhere here: the barracks page's notice is not reliable
                            bucket = occupied_costs if city_id in occupied_ids else unit_costs
                            for uid, info in capacity['units'].items():
                                if info['costs']:
                                    bucket.setdefault(str(uid), dict(info['costs']))
                        for entry in train_state.get('training_queue') or []:
                            uid_str = str(entry.get('unit_id') or '')
                            qty = _to_int(entry.get('quantity'), 0)
                            if uid_str and qty > 0:
                                queued = city_queued.setdefault(city_id, {})
                                queued[uid_str] = queued.get(uid_str, 0) + qty
                                remaining = _to_int(entry.get('remaining_seconds'), 0)
                                if remaining > 0:
                                    queue_wait_seconds.append(remaining)
                    except Exception as exc:
                        city_name = city_names.get(city_id, str(city_id))
                        self.log(jid, 'warn', f'{city_name}: erro ao buscar fila de treino -- ignorando fila ({exc})')
                else:
                    city_name = city_names.get(city_id, str(city_id))
                    self.log(jid, 'info', f'{city_name}: sem {bname} -- pode receber redistribuicao, mas nao treinar')

            self._save_unit_costs(jid, ga_id, building_type, {**occupied_costs, **unit_costs})
            _fill_costs(city_capacity, {**occupied_costs, **unit_costs})

            self._patch_snapshot_city_garrisons(
                job_id=jid,
                account_id=aid,
                game_account_id=ga_id,
                snapshot=snap or {},
                city_ids=city_ids,
                live_city_ids=city_live_ok,
                city_current=city_current,
                building_type=building_type,
                catalog=catalog,
                city_names=city_names,
            )

            # Count away units like queued units only for planning, never as movable garrison.
            for cid in city_ids:
                for uid, qty in getattr(self, "_raid_away", {}).get(str(cid), {}).items():
                    queued = city_queued.setdefault(cid, {})
                    queued[uid] = queued.get(uid, 0) + qty

            # Phase 2: compute surplus and deficit per city per unit
            # surplus[city_id][uid_str] = how many above target
            # deficit[city_id][uid_str] = how many below target
            surplus: dict[int, dict[str, int]] = {}
            deficit: dict[int, dict[str, int]] = {}
            for city_id in city_ids:
                target = city_target_map.get(city_id, {})
                current = city_current.get(city_id, {})
                surplus[city_id] = {}
                deficit[city_id] = {}
                # Surplus: current > target for any unit type
                for uid_str, cur_qty in current.items():
                    tgt_qty = _to_int(target.get(uid_str), 0)
                    if cur_qty > tgt_qty and tgt_qty >= 0:
                        surplus[city_id][uid_str] = cur_qty - tgt_qty
                # Deficit: target > current
                for uid_str, tgt_qty in target.items():
                    cur_qty = _to_int(current.get(uid_str), 0) + _to_int(city_queued.get(city_id, {}).get(uid_str), 0)
                    if tgt_qty > cur_qty:
                        deficit[city_id][uid_str] = tgt_qty - cur_qty

            # Phase 3: redistribute surplus to deficit cities through action 1202.
            transfers_done = []
            for donor_id, donor_surplus in surplus.items():
                if not donor_surplus:
                    continue
                for recv_id, recv_deficit in deficit.items():
                    if recv_id == donor_id or not recv_deficit:
                        continue
                    to_move = {}
                    for uid_str, needed in list(recv_deficit.items()):
                        available = donor_surplus.get(uid_str, 0)
                        move_qty = min(needed, available)
                        if move_qty > 0:
                            to_move[uid_str] = move_qty
                    if not to_move:
                        continue
                    try:
                        self.hub.spawn_job(
                            jid,
                            action_code=1202,
                            inputs={
                                'from_city_id': donor_id,
                                'to_city_id': recv_id,
                                'units': to_move,
                                'from_maintain': True,
                            },
                        )
                        for uid_str, move_qty in to_move.items():
                            donor_surplus[uid_str] = donor_surplus.get(uid_str, 0) - move_qty
                            recv_deficit[uid_str] = recv_deficit.get(uid_str, 0) - move_qty
                            if recv_deficit[uid_str] <= 0:
                                del recv_deficit[uid_str]
                        summary = ', '.join(f'{catalog.get(_to_int(uid), uid)} x{qty}' for uid, qty in to_move.items())
                        donor_name = city_names.get(donor_id, str(donor_id))
                        recv_name = city_names.get(recv_id, str(recv_id))
                        self.log(jid, 'info', f'Job 1202 criado para redistribuir: {donor_name} -> {recv_name} | {summary}')
                        transfers_done.append({'from': donor_id, 'to': recv_id, 'units': to_move})
                    except Exception as exc:
                        self.log(jid, 'warn', f'Transferencia {donor_id}->{recv_id} falhou -- {exc}')

            # N-159: what is left over after covering the cities short of their targets
            transfers_done.extend(self._handle_surplus(jid, inputs, surplus, city_target_map, city_current, city_names, catalog, ga_id))

            if transfers_done:
                try:
                    self.hub.spawn_job(
                        jid,
                        action_code=13,
                        inputs={
                            "probe_key": "post_redistribution",
                            "trigger": "after_1202_dispatch",
                            "retime_followup_action_code": 1005,
                            "expected_movements": [
                                {
                                    "from_city_id": item.get("from"),
                                    "to_city_id": item.get("to"),
                                    "from_city_name": city_names.get(_to_int(item.get("from")), str(item.get("from"))),
                                    "to_city_name": city_names.get(_to_int(item.get("to")), str(item.get("to"))),
                                    "units": item.get("units") or {},
                                }
                                for item in transfers_done
                            ],
                        },
                        delay_seconds=45,
                    )
                    self.log(jid, 'info', 'Job 13 criado para capturar movimentos apos redistribuicao')
                except Exception as exc:
                    self.log(jid, 'warn', f'Nao foi possivel criar job 13 para movimentos: {exc}')
                # Transfers already reduced the receiving city's deficit. Total stock
                # is unchanged, so the account allowance still caps the remaining orders.
                self.log(jid, 'info', f'{len(transfers_done)} redistribuição(ões) agendada(s). Conferindo faltas restantes.')

            # Phase 4: train remaining deficit
            trained_any = False
            at_target = []
            errors = []
            train_plan: dict[int, dict[int, int]] = {}
            trainable_city_ids = [city_id for city_id in city_ids if city_meta.get(city_id)]
            extra_train_cursor = 0

            def add_to_train_plan(city_id: int, units: dict[str, int]) -> None:
                if not units:
                    return
                bucket = train_plan.setdefault(city_id, {})
                for uid_str, qty in units.items():
                    uid = _to_int(uid_str)
                    amount = _to_int(qty)
                    if uid and amount > 0:
                        bucket[uid] = bucket.get(uid, 0) + amount

            # N-162: never train more than the account lacks as a whole. A city without a barracks/shipyard is
            # trained for in another city and served later; until then its units sit in that city's queue (or in its
            # garrison as surplus), and each cycle used to order them again (Juggernaut81: 3 x 50 Lança-Chamas).
            allowance = self._training_allowance(city_ids, city_target_map, city_current, city_queued)
            waiting: dict[str, int] = {}
            for city_id in city_ids:
                remaining_deficit = dict(deficit.get(city_id, {}))
                for uid_str in list(remaining_deficit):
                    granted = min(remaining_deficit[uid_str], allowance.get(uid_str, 0))
                    allowance[uid_str] = allowance.get(uid_str, 0) - granted
                    if granted < remaining_deficit[uid_str]:
                        waiting[uid_str] = waiting.get(uid_str, 0) + remaining_deficit[uid_str] - granted
                    if granted > 0:
                        remaining_deficit[uid_str] = granted
                    else:
                        del remaining_deficit[uid_str]
                if not remaining_deficit:
                    at_target.append(city_id)
                    continue
                if city_meta.get(city_id):
                    add_to_train_plan(city_id, remaining_deficit)
                    continue
                if not trainable_city_ids:
                    city_name = city_names.get(city_id, str(city_id))
                    self.log(jid, 'warn', f'{city_name}: deficit restante sem {bname} para treinar -- necessario mais excesso em outras cidades')
                    continue
                production_city = trainable_city_ids[extra_train_cursor % len(trainable_city_ids)]
                extra_train_cursor += 1
                add_to_train_plan(production_city, remaining_deficit)
                city_name = city_names.get(city_id, str(city_id))
                producer_name = city_names.get(production_city, str(production_city))
                summary = ', '.join(f'{catalog.get(_to_int(uid), uid)} x{qty}' for uid, qty in remaining_deficit.items())
                self.log(jid, 'info', f'{city_name}: deficit sem {bname}; treinando excedente em {producer_name} para redistribuir depois | {summary}')

            if waiting:
                summary = ', '.join(f'{catalog.get(_to_int(uid), uid)} x{qty}' for uid, qty in waiting.items())
                self.log(jid, 'info', f'Ja treinado ou na fila para cobrir a falta (aguardando chegar/redistribuir): {summary}')

            # N-332: each city trains what it can pay now; the rest is trained in another city of this Manter with
            # room and reaches the short one through the redistribution above (as for cities without a barracks).
            train_plan, unplaced = self._fit_train_plan(jid, train_plan, trainable_city_ids, city_capacity, city_names, catalog)

            now_ts = int(time.time())
            refusals = {key: value for key, value in (inputs.get('_refused_orders') or {}).items()
                        if isinstance(value, dict) and _to_int(value.get('until')) > now_ts}
            for city_id in trainable_city_ids:
                meta = city_meta.get(city_id)
                to_train = train_plan.get(city_id, {})
                if not to_train:
                    continue
                # N-398: the very same order refused before waits longer each time (up to a day) instead of going out
                # on every cycle; a different order is tried at once
                before_refusal = refusals.get(str(city_id)) or {}
                if before_refusal.get('order') == _refusal_key(to_train) and _to_int(before_refusal.get('next')) > now_ts:
                    self.log(jid, 'info', f'{meta["name"]}: pedido recusado pelo jogo há pouco; tenta de novo em '
                                          f'{_duration_human(_to_int(before_refusal.get("next")) - now_ts)}')
                    continue
                try:
                    _time.sleep(0.4)
                    summary = ', '.join(f'{catalog.get(uid, uid)} x{qty}' for uid, qty in to_train.items())
                    self.log(jid, 'info', f'{meta["name"]}: treinando {summary}')
                    self._reserve_maintenance(jid, city_id, to_train)
                    answer = client.train_units(city_id, meta['position'], to_train, building_type)
                    said = str((answer or {}).get('said') or '') if isinstance(answer, dict) else ''
                    accepted = True
                    refused = {}
                    try:
                        _time.sleep(0.25)
                        train_state = client.fetch_barracks_state(city_id, meta['position'], building_type)
                        previous_queue = city_queue.get(city_id, [])
                        city_queue[city_id] = list(train_state.get('training_queue') or [])
                        for entry in train_state.get('training_queue') or []:
                            remaining = _to_int(entry.get('remaining_seconds'), 0)
                            if remaining > 0:
                                queue_wait_seconds.append(remaining)
                        # N-332: the game may refuse without an error; only what shows up in the queue was trained
                        before = _queued_by_unit({"training_queue": previous_queue})
                        refused = _not_queued(before, _queued_by_unit(train_state), to_train)
                        if refused:
                            accepted = len(refused) < len(to_train) or any(refused[uid] < _to_int(to_train.get(uid)) for uid in refused)
                            lack = _shortage(_training_capacity(train_state), refused)
                            names = ', '.join(f'{catalog.get(uid, uid)} x{qty}' for uid, qty in refused.items())
                            self.log(jid, 'warn', f'{meta["name"]}: o jogo nao aceitou {names} -- a fila do {bname} nao mostra a ordem' + (f' (faltam {lack})' if lack else '') + (f' | resposta do jogo: {said}' if said else ''))
                            errors.append(str(city_id))
                            if not accepted:
                                tries = _to_int(before_refusal.get('tries')) + 1 if before_refusal.get('order') == _refusal_key(to_train) else 1
                                wait = min(24 * 3600, 2 * 3600 * 2 ** (tries - 1))
                                refusals[str(city_id)] = {'order': _refusal_key(to_train), 'tries': tries,
                                                          'next': now_ts + wait, 'until': now_ts + wait + 24 * 3600}
                        if accepted:
                            refusals.pop(str(city_id), None)
                    except Exception as eta_exc:
                        self.log(jid, 'warn', f'{meta.get("name", city_id)}: treino iniciado, mas ETA da fila nao foi lido -- {eta_exc}')
                    self._release_refused(jid, city_id, refused)
                    trained_any = trained_any or accepted
                except Exception as exc:
                    self.log(jid, 'warn', f'{meta.get("name", city_id)}: treino falhou -- {exc}')
                    errors.append(str(city_id))

            self.save_game_client(ga_id or aid, client)
            self._save_training_queue(jid, ga_id, snap or {}, building_type, city_queue, catalog)

            if at_target:
                self.log(jid, 'info', f'{len(at_target)} cidade(s) no alvo')
            if queue_wait_seconds:
                wait_seconds = max(300, min(queue_wait_seconds) + 90)
                self.log(jid, 'info', f'Fila de treino detectada -- proxima verificacao em {_duration_human(wait_seconds)}')
            else:
                wait_seconds = recheck_minutes * 60
            if not trained_any and not transfers_done and not errors and not unplaced:
                if queue_wait_seconds:
                    self.log(jid, 'info', 'Sistema aguardando conclusao da fila de treino')
                else:
                    self.log(jid, 'info', f'Sistema equilibrado -- proxima verificacao em {recheck_minutes}min')

            next_inputs = {key: value for key, value in inputs.items() if key != '_refused_orders'}
            if refusals:
                next_inputs['_refused_orders'] = refusals
            return RunnerResult(
                success=True,
                reschedule_seconds=wait_seconds,
                reschedule_inputs=next_inputs,
                data={
                    "status": "trained" if trained_any else ("redistribution_scheduled" if transfers_done else ("waiting_resources" if unplaced else "at_target")),
                    "at_target": at_target,
                    "transfers": len(transfers_done),
                    "errors": errors,
                },
            )
        except Exception as exc:
            self.log(jid, 'error', f'Treino multi-cidade falhou: {exc}')
            return RunnerResult(success=False, data={"error": str(exc)})


@register_runner(1202)
class StationUnitsRunner(BaseRunner):
    """Station troops from one city to garrison another.

    Inputs:
        from_city_id    int    source city
        to_city_id      int    destination city
        units           dict   {unit_id_str: quantity}
    """

    def _patch_snapshot_after_station(
        self,
        *,
        job_id: str,
        account_id: str,
        game_account_id: str | None,
        from_city_id: int,
        units: dict[int, int],
        scope: str,
        catalog: dict[int, str],
    ) -> None:
        if not game_account_id or not units:
            return
        try:
            snapshot = self.hub.get_snapshot(game_account_id=game_account_id)
        except Exception as exc:
            self.log(job_id, "warn", f"Snapshot militar nao lido apos movimentacao: {exc}")
            return
        if not snapshot:
            return

        military = dict(snapshot.get("military") or {})
        by_city_raw = military.get("by_city") or []
        unit_bucket = "fleet" if scope == "fleet" else "troops"
        changed = False
        by_city = []

        for entry in by_city_raw:
            item = dict(entry) if isinstance(entry, dict) else entry
            if not isinstance(item, dict):
                by_city.append(item)
                continue
            if _to_int(item.get("city_id")) != from_city_id:
                by_city.append(item)
                continue

            counts = dict(item.get(unit_bucket) or {})
            for uid, qty in units.items():
                name = catalog.get(_to_int(uid), str(uid))
                current = _to_int(counts.get(name), 0)
                new_value = max(0, current - _to_int(qty))
                if current != new_value:
                    changed = True
                    if new_value:
                        counts[name] = new_value
                    else:
                        counts.pop(name, None)
            item[unit_bucket] = counts
            by_city.append(item)

        if not changed:
            return

        military["by_city"] = by_city
        try:
            self.hub.update_snapshot(
                account_id,
                {
                    "base_snapshot": snapshot.get("base_snapshot") or {},
                    "cities": snapshot.get("cities") or [],
                    "military": military,
                    "source_job_id": job_id,
                },
                game_account_id=game_account_id,
            )
            self.log(job_id, "info", f"Snapshot militar ajustado: saida de {from_city_id} ({unit_bucket})")
        except Exception as exc:
            self.log(job_id, "warn", f"Snapshot militar nao atualizado apos movimentacao: {exc}")

    SHIPS_RETRY_SECONDS = 15 * 60

    def _wait_ships(self, jid: str, inputs: dict[str, Any], reason: str) -> RunnerResult:
        """N-403: no merchant ship for the troops is a wait, not an error. The Manter sends its own again at its next
        check (a retry here would send them twice); any other move tries again by itself."""
        if inputs.get("from_maintain"):
            self.log(jid, "info", f"{reason} O Manter confere de novo na próxima verificação.")
            return RunnerResult(success=True, data={"status": "waiting_ships"})
        self.log(jid, "info", f"{reason} Nova tentativa em {_duration_human(self.SHIPS_RETRY_SECONDS)}.")
        return RunnerResult(success=True, reschedule_seconds=self.SHIPS_RETRY_SECONDS, reschedule_inputs=dict(inputs),
                            data={"status": "waiting_ships"})

    def _ships_short(self, jid: str, ga_id: str | None, snap: dict | None, units: dict[int, int],
                     from_city: int, to_city: int) -> str:
        """Why the troops cannot load now: the ships the raids keep are not theirs (same island needs none)."""
        from game_client.actions.barbarians import calculate_transporters
        islands = {_to_int(c.get("id")): _to_int(c.get("island_id")) for c in (snap or {}).get("cities") or []}
        if islands.get(from_city) and islands.get(from_city) == islands.get(to_city):
            return ""
        held = self.ships_held(jid, ga_id)
        if not held:
            return ""
        free = _to_int(((snap or {}).get("base_snapshot") or {}).get("free_transporters"))
        need = calculate_transporters(units)
        usable = max(0, free - held)
        return "" if usable >= need else f"Tropas precisam de {need} mercante(s) e há {usable} fora da reserva dos saques."

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        ga_id = job.get("game_account_id")
        inputs = job.get("inputs") or {}

        from_city = _to_int(inputs.get("from_city_id"))
        to_city = _to_int(inputs.get("to_city_id"))
        raw_units = inputs.get("units") or {}
        units = {int(k): _to_int(v) for k, v in raw_units.items() if _to_int(v) > 0}

        if not from_city or not to_city:
            self.log(jid, "error", "from_city_id e to_city_id obrigatórios")
            return RunnerResult(success=False, data={"error": "missing_cities"})
        if not units:
            self.log(jid, "error", "Nenhuma unidade selecionada")
            return RunnerResult(success=False, data={"error": "no_units"})

        creds = self.resolve_credentials(aid, inputs, game_account_id=ga_id)
        if not creds:
            self.log(jid, "error", "Credenciais não encontradas")
            return RunnerResult(success=False, data={"error": "missing_credentials"})

        client = self.get_or_login_game_client(jid, aid, ga_id, creds)
        try:
            # Get destination island_id from snapshot (required for deployArmy)
            to_island_id = 0
            snap = None
            try:
                snap = self.hub.get_snapshot(game_account_id=ga_id)
                for city in (snap or {}).get('cities') or []:
                    if _to_int(city.get('id')) == to_city:
                        to_island_id = _to_int(city.get('island_id'))
                        break
            except Exception:
                pass

            # Separate troops (300-399) and fleet (200-299)
            troop_units = {uid: qty for uid, qty in units.items() if 300 <= uid < 400}
            fleet_units = {uid: qty for uid, qty in units.items() if 200 <= uid < 300}

            results = []
            max_eta = 0

            # N-377: stationing in another player's town is dealing with that player (own towns pass straight through)
            blocked = self.interaction_gate(jid, ga_id, city_id=str(to_city))
            if blocked:
                if blocked.get('permanent'):
                    return RunnerResult(success=False, data={'error': 'interaction_same_group'})
                return RunnerResult(success=True, reschedule_seconds=blocked['wait_seconds'], reschedule_inputs=dict(inputs))

            # Resolve unit names from catalog
            catalog = unit_names_by_id()

            if troop_units:
                short = self._ships_short(jid, ga_id, snap, troop_units, from_city, to_city)
                if short:
                    self.save_game_client(ga_id or aid, client)
                    return self._wait_ships(jid, inputs, short)
                summary = ', '.join(f'{catalog.get(uid, uid)} x{qty}' for uid, qty in troop_units.items())
                self.log(jid, 'info', f'Estacionando tropas [{summary}] de {from_city} -> {to_city}')
                result = client.station_units(from_city, to_city, troop_units, scope='troops', to_island_id=to_island_id)
                self._patch_snapshot_after_station(
                    job_id=jid,
                    account_id=aid,
                    game_account_id=ga_id,
                    from_city_id=from_city,
                    units=troop_units,
                    scope='troops',
                    catalog=catalog,
                )
                eta = _to_int((result or {}).get('eta_seconds'), 0)
                if eta:
                    max_eta = max(max_eta, eta)
                    self.log(jid, 'info', f'Tropas chegam em {_duration_human(eta)}')
                results.append('tropas')

            if fleet_units:
                summary = ', '.join(f'{catalog.get(uid, uid)} x{qty}' for uid, qty in fleet_units.items())
                self.log(jid, 'info', f'Estacionando frotas [{summary}] de {from_city} -> {to_city}')
                result = client.station_units(from_city, to_city, fleet_units, scope='fleet', to_island_id=to_island_id)
                self._patch_snapshot_after_station(
                    job_id=jid,
                    account_id=aid,
                    game_account_id=ga_id,
                    from_city_id=from_city,
                    units=fleet_units,
                    scope='fleet',
                    catalog=catalog,
                )
                eta = _to_int((result or {}).get('eta_seconds'), 0)
                if eta:
                    max_eta = max(max_eta, eta)
                    self.log(jid, 'info', f'Frotas chegam em {_duration_human(eta)}')
                results.append('frotas')

            self.save_game_client(ga_id or aid, client)
            if results:
                self.interaction_sent(jid, ga_id, 'other', city_id=str(to_city))
            label = ', '.join(results)
            if max_eta:
                self.log(jid, 'info', f'Movimentacao iniciada: {label} | ETA {_duration_human(max_eta)}')
                root_job_id = str(job.get("root_job_id") or "")
                if root_job_id:
                    try:
                        self.hub.retime_root_followup_job(
                            root_job_id=root_job_id,
                            action_code=1005,
                            delay_seconds=max(300, max_eta + 90),
                            exclude_job_id=jid,
                        )
                    except Exception as exc:
                        self.log(jid, 'warn', f'Nao foi possivel adiantar rechecagem do treino: {exc}')
            else:
                self.log(jid, 'info', f'Movimentacao iniciada: {label}')
            return RunnerResult(success=True, data={"from": from_city, "to": to_city, "island": to_island_id, "units": units, "eta_seconds": max_eta})
        except Exception as exc:
            if self.is_ip_sharing_refusal(exc):
                wait = self.interaction_refused(jid, ga_id, str(exc), city_id=str(inputs.get("to_city_id") or ""))
                self.save_game_client(ga_id or aid, client)
                return RunnerResult(success=True, reschedule_seconds=wait, reschedule_inputs=dict(inputs))
            if "não têm espaço suficiente" in str(exc):
                self.save_game_client(ga_id or aid, client)
                return self._wait_ships(jid, inputs, "Sem mercantes livres para levar as tropas.")
            self.log(jid, "error", f"Estacionamento falhou: {exc}")
            self.save_game_client(ga_id or aid, client)
            return RunnerResult(success=False, data={"error": str(exc)})


# Action 15 is now SpyRunner (see runners/spy.py).


@register_runner(7)
class TrainFleetRunner(BaseRunner):
    """Legacy stub — use TrainUnitsRunner (1005) with building_type=fleet instead."""

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        return RunnerResult(success=False, data={"error": "use_action_1005"})


@register_runner(11)
class SendTroopsRunner(BaseRunner):
    """Send troops from one city to another (reinforcement or garrison)."""

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        inputs = job.get("inputs", {})
        self.log(jid, "info", "SendTroops — use StationUnitsRunner (1202) for garrison")
        return RunnerResult(success=False, data={"error": "use_action_1202"})


@register_runner(12)
class AttackRunner(BaseRunner):
    """Launch an attack against an enemy city.

    Inputs:
        source_city_id  — origin city
        target_city_id  — enemy city to attack
        units           — dict of {unit_type: quantity}
        ships           — dict of {ship_type: quantity} (optional)
    """

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        inputs = job.get("inputs", {})

        self.log(jid, "info", f"Launching attack for account {aid}")

        try:
            client = self.get_game_session(aid)

            # TODO: call client.attack(source, target, units, ships)
            # source_city_id = inputs["source_city_id"]
            # target_city_id = inputs["target_city_id"]
            # units          = inputs["units"]
            # ships          = inputs.get("ships", {})
            # client.attack(source_city_id, target_city_id, units, ships)

            self.save_game_session(aid, client)
            self.log(jid, "info", "Attack launched")

            return RunnerResult(success=True)

        except Exception as exc:
            self.log(jid, "error", f"Attack failed: {exc}")
            return RunnerResult(success=False, data={"error": str(exc)})


@register_runner(13)
class MilitaryMovementsRunner(BaseRunner):
    """Captura estado do conselheiro militar — movimentos, batalhas, portos ocupados.

    Salva resultado no hub via update_military_movements para que outros runners
    (raid alert, etc.) possam consultar quem está em movimento sem precisar
    fazer login na conta.

    Inputs (todos opcionais):
        city_id  — cidade a abrir (default: primeira do snapshot)

    Recurring por padrão (intervalo configurável; default 10min).
    """

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        ga_id = job.get("game_account_id") or ""
        inputs = job.get("inputs") or {}
        probe_key = str(inputs.get("probe_key") or "").strip()

        creds = self.resolve_credentials(aid, inputs, game_account_id=ga_id)
        if not creds:
            self.log(jid, "error", "Credenciais não encontradas")
            return RunnerResult(success=False, data={"error": "missing_credentials"})

        try:
            client = self.get_or_login_game_client(jid, aid, ga_id, creds)

            # Resolver cidade a abrir (qualquer uma da conta serve)
            city_id = inputs.get("city_id")
            if not city_id:
                try:
                    snap = self.hub.get_snapshot(game_account_id=ga_id) or {}
                    cities = snap.get("cities") or []
                    if cities:
                        city_id = cities[0].get("id")
                except Exception:
                    pass
            if not city_id:
                self.log(jid, "warn", "Sem cidade no snapshot — abortando")
                return RunnerResult(success=False, reschedule_seconds=600)

            advisor = client.fetch_military_advisor(int(city_id))
            self.save_game_client(ga_id, client)

            details = advisor.get("movement_details") or []
            self.log(jid, "info", f"Total de movimentos ativos: {len(details)}")
            expected_movements = inputs.get("expected_movements") or []
            if not isinstance(expected_movements, list):
                expected_movements = []
            eta_candidates: list[int] = []
            for md in details:
                origin = (md.get("origin") or {}).get("name") or "?"
                target = (md.get("target") or {}).get("name") or "?"
                target_player = (md.get("target") or {}).get("avatarName") or ""
                mission = md.get("mission") or "?"
                eta = md.get("event_date") or "?"
                cargo = md.get("cargo") or {}
                fleet = md.get("fleet") or {}
                troops = md.get("troops") or {}
                parts = []
                if cargo:  parts.append(f"carga={cargo}")
                if fleet:  parts.append(f"frota={fleet}")
                if troops: parts.append(f"tropas={troops}")
                eta_seconds = _movement_remaining_seconds(md)
                matches_expected = bool(expected_movements) and any(
                    _movement_matches_expected(md, expected)
                    for expected in expected_movements
                    if isinstance(expected, dict)
                )
                if eta_seconds > 0 and not md.get("is_returning") and (fleet or troops) and matches_expected:
                    eta_candidates.append(eta_seconds)
                arrow = "←" if md.get("is_returning") else "→"
                self.log(jid, "info",
                    f"  [{mission}] {origin} {arrow} {target} ({target_player}) "
                    f"chega={eta} falta={_duration_human(eta_seconds)} | " + " | ".join(parts))

            movements = {
                "captured_at":         int(time.time()),
                "time_now":            int(advisor.get("time_now") or 0),
                "read_by":             "advisor",
                "has_active_battle":   bool(advisor.get("has_active_battle")),
                "port_occupied":       bool(advisor.get("port_occupied")),
                "eta_timestamp":       advisor.get("eta_timestamp"),
                "ships_moving":        int(advisor.get("ships_moving") or 0),
                "movements":           advisor.get("movements") or [],
                "movement_details":    advisor.get("movement_details") or [],
                "movements_html":      advisor.get("movements_html") or "",
                "occupied_ports_html": advisor.get("occupied_ports_html") or "",
            }
            try:
                self.hub.update_military_movements(ga_id, movements, probe_key=probe_key)
            except Exception as exc:
                self.log(jid, "warn", f"Falha ao salvar movimentos no hub: {exc}")

            self.log(jid, "info",
                     f"Movimentos OK: batalha={movements['has_active_battle']} "
                     f"porto_ocupado={movements['port_occupied']} "
                     f"barcos_em_mov={movements['ships_moving']}")

            retime_action = _to_int(inputs.get("retime_followup_action_code"), 0)
            root_job_id = str(job.get("root_job_id") or "")
            if retime_action and root_job_id and eta_candidates:
                delay_seconds = max(300, max(eta_candidates) + 90)
                try:
                    result = self.hub.retime_root_followup_job(
                        root_job_id=root_job_id,
                        action_code=retime_action,
                        delay_seconds=delay_seconds,
                        exclude_job_id=jid,
                    )
                    if result.get("updated"):
                        self.log(jid, "info", f"Proximo {retime_action} adiantado para {_duration_human(delay_seconds)} apos ETA de movimento")
                    else:
                        self.log(jid, "warn", f"Nao encontrei follow-up {retime_action} para adiantar: {result.get('reason')}")
                except Exception as exc:
                    self.log(jid, "warn", f"Falha ao adiantar follow-up {retime_action}: {exc}")
            elif retime_action and root_job_id and expected_movements:
                self.log(jid, "warn", f"Nenhum movimento esperado encontrado para retimar follow-up {retime_action}")

            return RunnerResult(success=True)

        except Exception as exc:
            self.log(jid, "error", f"Falha no advisor militar: {exc}")
            return RunnerResult(success=False, data={"error": str(exc)})


@register_runner(1204)
class DismissUnitsRunner(BaseRunner):
    """N-154: Dispensar Unidades — dismiss troops and ships of one or more cities (irreversible).

    Inputs:
        dismiss   dict|str  {city_id: {unit_id: quantity}}; troops are 3xx, ships 2xx
        confirm   bool      the operator confirmed it cannot be undone (nothing happens without it)
    Never dismisses more than the city has: each quantity is capped by the city's current count.
    """

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        import json as _json

        jid = job["job_id"]
        aid = job["account_id"]
        ga_id = job.get("game_account_id")
        inputs = job.get("inputs") or {}
        if not inputs.get("confirm"):
            self.log(jid, "error", "Dispensa não confirmada no formulário: nada foi feito.")
            return RunnerResult(success=False, data={"error": "not_confirmed"})
        raw = inputs.get("dismiss") or {}
        if isinstance(raw, str):
            try:
                raw = _json.loads(raw or "{}")
            except ValueError:
                raw = {}
        plan: dict[int, dict[int, int]] = {}
        for city, units in (raw or {}).items():
            chosen = {_to_int(uid): _to_int(qty) for uid, qty in (units or {}).items() if _to_int(qty) > 0}
            if _to_int(city) and chosen:
                plan[_to_int(city)] = chosen
        if not plan:
            self.log(jid, "error", "Nenhuma unidade escolhida para dispensar.")
            return RunnerResult(success=False, data={"error": "no_units"})

        creds = self.resolve_credentials(aid, inputs, game_account_id=ga_id)
        if not creds:
            self.log(jid, "error", "Credenciais não encontradas")
            return RunnerResult(success=False, data={"error": "missing_credentials"})
        client = self.get_or_login_game_client(jid, aid, ga_id, creds)
        names = unit_names_by_id()
        done: dict[str, dict[str, int]] = {}
        failed = 0
        for city_id, units in plan.items():
            for kind, wanted in (("troops", {u: q for u, q in units.items() if 300 <= u < 400}),
                                 ("fleet", {u: q for u, q in units.items() if 200 <= u < 300})):
                if not wanted:
                    continue
                try:
                    have = (client.fetch_stationed_units(city_id, building_type=kind) or {}).get("counts") or {}
                    capped = {u: min(q, int(have.get(u, 0) or 0)) for u, q in wanted.items()}
                    capped = {u: q for u, q in capped.items() if q > 0}
                    if not capped:
                        self.log(jid, "warn", f"Cidade {city_id}: nenhuma das unidades escolhidas está na cidade ({kind}).")
                        continue
                    client.dismiss_units(city_id, capped, building_type=kind)
                    after = (client.fetch_stationed_units(city_id, building_type=kind) or {}).get("counts") or {}
                    gone = {u: int(have.get(u, 0) or 0) - int(after.get(u, 0) or 0) for u in capped}
                    text = ", ".join(f"{gone[u]}× {names.get(u, u)}" for u in capped)
                    self.log(jid, "info", f"Cidade {city_id}: dispensado {text}")
                    done.setdefault(str(city_id), {}).update({str(u): gone[u] for u in capped})
                except Exception as exc:  # noqa: BLE001 - one city failing does not stop the others
                    failed += 1
                    self.log(jid, "error", f"Cidade {city_id}: falha ao dispensar ({kind}): {exc}")
        return RunnerResult(success=failed == 0 and bool(done), data={"dismissed": done})


@register_runner(1205)
class ReadWorkshopRunner(UpgradeUnitsRunner):
    """N-347: read the Workshop once (improvements are the account's, any Workshop city shows them all) and keep
    the levels, the cargo of the merchant ship/freighter and the next level of each branch in the snapshot.
    check_status asks for it when the last reading is older than a week."""

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        ga_id = job.get("game_account_id")
        if not ga_id:
            return RunnerResult(success=False, data={"error": "missing_game_account"})
        snapshot = self._get_snapshot(jid, ga_id)
        if snapshot is None:
            return RunnerResult(success=False, data={"error": "snapshot_unavailable"})
        cities = self._find_workshop_cities(snapshot, {})
        if not cities:
            self.log(jid, "info", "Nenhuma cidade com Oficina do Inventor")
            return RunnerResult(success=True, data={"status": "no_workshop"})
        creds = self.resolve_credentials(aid, {}, game_account_id=ga_id)
        if not creds:
            return RunnerResult(success=False, data={"error": "missing_credentials"})
        client = self.get_or_login_game_client(jid, aid, ga_id, creds)
        city_id, city_name, position = cities[0]
        change_current_city(client, city_id)
        state = client.get_workshop_state(city_id, position)
        self.save_game_client(ga_id, client)
        reading = workshop_reading(state, city_id, city_name)
        if not reading:
            self.log(jid, "warn", f"[{city_name}] Oficina sem unidades na leitura")
            return RunnerResult(success=False, data={"error": "empty_reading"})
        levels = levels_from_units(reading["units"])
        merged = dict(((snapshot.get("base_snapshot") or {}).get("unit_improvements")) or {})
        for uid, branch_levels in levels.items():
            merged.setdefault(uid, {}).update(branch_levels)
        self.hub.patch_snapshot_base(ga_id, {"unit_improvements": merged, "workshop": reading})
        self.log(jid, "info", f"[{city_name}] Oficina lida: {len(reading['units'])} unidades")
        return RunnerResult(success=True, data={"status": "read", "units": len(reading["units"])})
