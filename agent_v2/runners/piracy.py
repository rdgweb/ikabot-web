"""
Piracy runners — action 17 (PiracyMissionRunner) and 1018 (CollectPiracyRunner).

Action codes:
    17    piracy_mission   (recurring)
    1018  collect_piracy   (legacy/internal recurring helper)
"""

from __future__ import annotations

import html
import logging
import math
import random
import time
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from core.runner_registry import register_runner
from game_client.actions.demolish import DemolishBuildingAction
from game_client.exceptions import CaptchaRequiredError, FortressUnread
from runners.base import BaseRunner, RunnerResult
from runners.misc import fetch_city_payload, fetch_owned_cities

logger = logging.getLogger(__name__)

# Mission duration map: buildingLevel → duration in seconds
_MISSION_DURATIONS: dict[int, int] = {
    1: 150,
    3: 450,
    5: 900,
    7: 1800,
    9: 3600,
    11: 7200,
    13: 14400,
    15: 28800,
    17: 57600,
}
CAPTCHA_RESCHEDULE = 5 * 60       # 5 min — best-effort captcha handling
CAPTCHA_MAX_RESCHEDULE = 60 * 60  # 1 h — ceiling of the back-off when captchas keep failing
ERROR_RESCHEDULE = 10 * 60        # 10 min — generic error back-off
MISSION_BUFFER = 60               # seconds of extra buffer after mission completes
COLLECT_INTERVAL = 8 * 3600       # 8 h — legacy collect runner interval
# N-441: what the settlers take for the fortress of the colony (a new town stores no more than 2,500 of each)
COLONY_GOODS = {1: {"wood": 700, "marble": 400}, 2: {"wood": 1800, "marble": 1000}}
COLONY_CITIZENS = 40
COLONY_COST = {"wood": 1250, "gold": 9000}      # to found it, besides the goods
NO_FORTRESS_RESCHEDULE = 60 * 60
UNREAD_RESCHEDULE, UNREAD_TIMES = 5 * 60, 3     # N-467: the fortress without its numbers is an error only when it goes on
FORTRESS_POSITION = 17
FORTRESS_RECHECK = 60
RESOURCE_WORDS = {"wood": "madeira", "marble": "mármore", "gold": "ouro"}
PROTECTED = "amigo, aliado ou conta ligada"
OLD_TOKEN = "WRONG_REQUEST_ID"                  # the game: the page this order came from is no longer the current one
RAIDABLE = 2                     # the island's mark of a fortress within reach; 1 and 6: it has one, out of reach; none: no fortress
NO_MARK = "a fortaleza não está mais lá"
ON_THE_WAY = "recursos a caminho"
# N-470: above the level the settlers pay for, the goods come from the other towns
STORE = (2500, 10500, 18900, 27950)             # what a town stores of each, by the level of its warehouse
SUPPLY_SHIPS_WAIT = 30 * 60
CONVERT_LEAST_CREW = 200         # a conversion of this crew ends before a mission of half an hour
TARGETED_TZ = ZoneInfo("America/Cuiaba")


class FortressMoved(Exception):
    """N-467: there is no fortress in the city of the job any more; `town` has it now ("" when no city has)."""

    def __init__(self, town: str = "", name: str = "", level: int = 0, left: int = 0):
        super().__init__(town)
        self.town, self.name, self.level, self.left = town, name, level, left


def _captcha_backoff_seconds(streak: int) -> int:
    """5, 10, 20, 40, 60 min...: a solver that is down must not be hammered (N-83)."""
    steps = max(0, min(int(streak or 1) - 1, 10))
    return min(CAPTCHA_RESCHEDULE * (2 ** steps), CAPTCHA_MAX_RESCHEDULE)


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except Exception:
        return default


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _mission_level_for_time(inputs: dict, now_hour: int) -> int:
    """Return mission level based on current hour and day/night configuration."""
    try:
        day_start = int(inputs.get("day_start_hour") or 8)
        day_end   = int(inputs.get("day_end_hour")   or 22)
        day_level = int(inputs.get("day_mission_level") or 7)
        night_level = int(inputs.get("night_mission_level") or 13)
    except (ValueError, TypeError):
        return 7

    if day_start <= day_end:
        is_day = day_start <= now_hour < day_end
    else:
        # wraps midnight (e.g. day_start=22, day_end=8)
        is_day = now_hour >= day_start or now_hour < day_end

    return day_level if is_day else night_level


SWITCH_TOLERANCE = 15 * 60   # N-224: a mission may end this long after the day/night switch (the ship comes back a bit late)


def _seconds_to_switch(inputs: dict, now: datetime) -> int | None:
    """N-224: seconds until the day/night period of schedule_by_time changes; None without two periods."""
    try:
        day_start = int(inputs.get("day_start_hour") or 8) % 24
        day_end = int(inputs.get("day_end_hour") or 22) % 24
    except (ValueError, TypeError):
        return None
    if day_start == day_end:
        return None
    best = None
    for hour in (day_start, day_end):
        moment = now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if moment <= now:
            moment = moment + timedelta(days=1)
        left = int((moment - now).total_seconds())
        best = left if best is None else min(best, left)
    return best


def _fitting_level(level: int, fortress_level: int, seconds_left: int | None) -> int | None:
    """N-224: the biggest mission (up to the configured level and what the fortress allows) that ends by the period
    switch, give or take SWITCH_TOLERANCE; None when not even the shortest fits (then the job waits for the switch)."""
    available = sorted((lvl for lvl in _MISSION_DURATIONS if lvl <= min(level, fortress_level)), reverse=True) or [1]
    if seconds_left is None:
        return available[0]
    for lvl in available:
        if _MISSION_DURATIONS.get(lvl, 0) <= seconds_left + SWITCH_TOLERANCE:
            return lvl
    return None


@register_runner(17)
class PiracyMissionRunner(BaseRunner):
    """Send crew on a piracy mission from the pirate fortress.

    Recurring — reschedules to keep piracy running continuously.
    """

    def _select_mission_by_time(self, inputs: dict) -> int:
        return _mission_level_for_time(inputs, datetime.now(TARGETED_TZ).hour)

    @staticmethod
    def _stats_window(inputs: dict[str, Any], now: int) -> dict[str, int]:
        """N-170: the job's totals count from one moment. Without it (a workflow copied with old totals) both start
        again together, so missions and converted crew always cover the same period."""
        since = _to_int(inputs.get("piracy_stats_since"), 0)
        if since > 0:
            return {"piracy_stats_since": since,
                    "total_crew_converted": _to_int(inputs.get("total_crew_converted"), 0),
                    "total_missions_started": _to_int(inputs.get("total_missions_started"), 0)}
        return {"piracy_stats_since": now, "total_crew_converted": 0, "total_missions_started": 0}

    @staticmethod
    def _final_phase_left(inputs: dict[str, Any], now: int) -> int | None:
        """N-171: seconds until the piracy ranking turns when we are inside its final phase (the last N hours, set in
        the job), None otherwise. The time left is the one read with the ranking, counted down since that reading."""
        if not _to_bool(inputs.get("final_phase_enabled")):
            return None
        hours = max(1, _to_int(inputs.get("final_phase_hours"), 72))
        time_left = _to_int(inputs.get("piracy_highscore_time_left"), 0)
        read_at = _to_int(inputs.get("piracy_highscore_updated_at"), 0)
        if time_left <= 0 or read_at <= 0:
            return None
        left = time_left - max(0, now - read_at)
        return left if 0 < left <= hours * 3600 else None

    @staticmethod
    def _capture_gain_since_last_mission(inputs: dict[str, Any], capture_points: int) -> int:
        try:
            last_capture_points = int(inputs.get("last_capture_points") or 0)
        except (ValueError, TypeError):
            return 0
        try:
            last_time_remaining = int(inputs.get("last_time_remaining") or 0)
        except (ValueError, TypeError):
            last_time_remaining = 0

        if last_time_remaining <= 0:
            return 0
        gain = capture_points - last_capture_points
        return gain if gain > 0 else 0

    def _collect_highscore_state(
        self,
        jid: str,
        client,
        city_id: str,
        game_account_id: str,
    ) -> dict[str, Any]:
        try:
            ranking = client.get_piracy_highscore(city_id)
        except Exception as exc:
            self.log(jid, "warn", f"Falha ao ler ranking da pirataria: {exc}")
            return {}

        entries = list(ranking.get("entries") or [])
        trimmed_entries = entries[:10]
        self_avatar_id = str(ranking.get("self_avatar_id") or "").strip()
        own_entry = next(
            (
                entry for entry in entries
                if (
                    str(entry.get("target_city_id") or "") == str(city_id)
                    or (self_avatar_id and str(entry.get("avatar_id") or "") == self_avatar_id)
                )
            ),
            None,
        )
        state = {
            "piracy_highscore_entries": trimmed_entries,
            "piracy_highscore_time_left": int(ranking.get("highscore_time_left") or 0),
            "piracy_highscore_updated_at": int(time.time()),
            "piracy_highscore_avatar_id": self_avatar_id,
        }
        if own_entry:
            state["piracy_highscore_self"] = own_entry

        if game_account_id:
            try:
                self.hub.patch_snapshot_base(
                    game_account_id,
                    {
                        "piracy_highscore": {
                            "city_id": str(city_id),
                            "entries": trimmed_entries,
                            "time_left": int(ranking.get("highscore_time_left") or 0),
                            "updated_at": int(time.time()),
                            "self_entry": own_entry or {},
                            "self_avatar_id": self_avatar_id,
                        }
                    },
                )
            except Exception as exc:
                self.log(jid, "warn", f"Falha ao salvar ranking pirata no snapshot: {exc}")

        return state

    # ── N-211: the month's plan (champions) ──────────────────────────────────────────────────────────────────────

    def _plan_next(self, game_account_id: str, crew: int | None = None, points: int | None = None) -> dict[str, Any]:
        """What the hub's plan asks of this account now: whom to raid (an account of another lobby of the same
        organization, surely beaten, or a target added by hand), and how to convert: a champion converts all, the
        others keep their points and convert share_percent once every share_every_hours."""
        empty = {"route": None, "hold": False, "convert_all": False, "share_percent": 0, "share_every_hours": 24,
                 "crew_cap": None, "crew_floor": None, "route_at": 0, "base_cap": None, "bonus_max": 0, "bonus_full": 0,
                 "share_jitter": [0, 0], "preconvert_points": 0, "preconvert_target": "",
                 "convert_total": None, "convert_by": 0}
        try:
            data = (self.hub.get_piracy_next(game_account_id, crew, points) if crew is not None or points is not None
                    else self.hub.get_piracy_next(game_account_id)) or {}
        except Exception:
            # N-216 (23/11): with no answer the account may well be in a plan: keep the points this round (converting
            # by the job's own mode would spend what the plan keeps)
            return {**empty, "hold": True, "unreachable": True}
        route = data.get("route") if isinstance(data.get("route"), dict) else None
        cap, floor = data.get("crew_cap"), data.get("crew_floor")
        return {"route": route, "hold": bool(data.get("hold")), "convert_all": bool(data.get("convert_all")),
                "share_percent": max(0, min(100, _to_int(data.get("share_percent"), 0))),
                "share_every_hours": max(1, _to_int(data.get("share_every_hours"), 24)),
                "crew_cap": _to_int(cap) if cap is not None else None,
                "crew_floor": _to_int(floor) if floor is not None else None,
                "route_at": _to_int(data.get("route_at"), 0),
                "base_cap": _to_int(data.get("base_cap")) if data.get("base_cap") is not None else None,
                "bonus_max": max(0, _to_int(data.get("bonus_max"), 0)), "bonus_full": max(0, _to_int(data.get("bonus_full"), 0)),
                "share_jitter": list(data.get("share_jitter") or [0, 0])[:2],
                "preconvert_points": max(0, _to_int(data.get("preconvert_points"), 0)),
                "preconvert_target": str(data.get("preconvert_target") or ""),
                # N-263: the crew plan — points still to convert until its passer day (None: no such day ahead)
                "convert_total": max(0, _to_int(data.get("convert_total"), 0)) if data.get("convert_total") is not None else None,
                "convert_by": _to_int(data.get("convert_by"), 0)}

    def _direct_raid(self, jid: str, client, city_id: str, route: dict[str, Any]) -> dict[str, Any] | None:
        """The raid straight from the fortress (the target within its reach); None when the game does not send it."""
        try:
            raid = client.start_piracy_raid(source_city_id=city_id, destination_city_id=str(route.get("target_city_id") or ""),
                                            destination_island_id=str(route.get("target_island_id") or ""))
        except Exception as exc:
            if self.is_network_error(exc):
                raise
            if self.is_ip_sharing_refusal(exc):
                return {"ok": False, "ip_sharing_refused": True, "message": str(exc)}
            self.log(jid, "info", f"O assalto não saiu ({exc})")
            raid = {"ok": False}
        if raid.get("ok"):
            return raid
        # the game may not confirm in words: if the ship left, the raid went (never try again nor colonize then)
        try:
            state = client.get_piracy_state(city_id)
        except Exception as exc:
            if self.is_network_error(exc):
                raise
            state = {}
        left = _to_int(state.get("time_remaining"), 0)
        if left > 0:
            return {**raid, "ok": True, "time_remaining": left}
        return None

    def _start_mission(self, jid: str, client, city_id: str, level: int, game_account_id: str) -> dict[str, Any]:
        """N-456: an order just before (a colony that left) may leave the page with an old token, and the game refuses the
        mission for that alone. The fortress is read again and, with the ship still in port, the mission is asked once more."""
        result = client.start_piracy_mission(city_id, level, game_account_id=game_account_id)
        if result.get("success") or OLD_TOKEN not in str(result.get("message") or ""):
            return result
        try:
            away = _to_int((client.get_piracy_state(city_id) or {}).get("time_remaining"), 0)
        except Exception as exc:
            if self.is_network_error(exc):
                raise
            return result
        if away > 0:
            return {"success": True, "time_remaining": away, "message": ""}
        self.log(jid, "info", "A página da fortaleza estava vencida; tentando a missão de novo")
        return client.start_piracy_mission(city_id, level, game_account_id=game_account_id)

    def _fortress_state(self, jid: str, client, city_id: str, game_account_id: str = "") -> dict[str, Any]:
        """N-467: without a fortress in the city the page comes without its numbers: it was demolished there and built in
        another one (Guepardo, 01/01), and the job goes after it. With the fortress still there, the page is asked once more."""
        try:
            return client.get_piracy_state(city_id)
        except FortressUnread as exc:
            level, left = self._fortress(client, city_id)
            if not level:
                if left:
                    raise FortressMoved(city_id, "", 0, left) from exc
                self._find_fortress(jid, client, city_id, game_account_id)
            self.log(jid, "info", "A tela da fortaleza veio sem os dados; abrindo a cidade de novo" + (f" ({exc.came})" if exc.came else ""))
        self._open_city(jid, client, str(city_id))
        return client.get_piracy_state(city_id)

    def _find_fortress(self, jid: str, client, city_id: str, game_account_id: str) -> None:
        """Raises FortressMoved with the city that has the fortress. The hub names the cities founded only for a raid, whose
        small fortress is never this one; when it does not answer, nothing is changed."""
        known = self._tell(jid, game_account_id, "fortress_lost", city_id=str(city_id))
        if not known.get("ok"):
            return
        temporary, likely = {str(t) for t in known.get("temporary") or []}, [str(t) for t in known.get("likely") or []]
        towns = [c for c in fetch_owned_cities(client) if str(c.get("id")) not in temporary and str(c.get("id")) != str(city_id)]
        if not towns:
            return                                              # the list of the cities did not come: nothing can be said
        towns.sort(key=lambda c: likely.index(str(c["id"])) if str(c["id"]) in likely else len(likely))
        found = None
        for town in towns:
            level, left = self._fortress(client, str(town["id"]))
            if level or left:
                found = FortressMoved(str(town["id"]), str(town.get("name") or ""), level, left)
                break
        raise found or FortressMoved()

    def _follow_fortress(self, jid: str, game_account_id: str, city_id: str, moved: FortressMoved, inputs: dict[str, Any]) -> RunnerResult:
        """The next cycle is of the city that has the fortress now, when it is ready."""
        if not moved.town:
            self.log(jid, "warn", f"Nenhuma cidade da conta tem a fortaleza dos piratas; volto em {NO_FORTRESS_RESCHEDULE // 60} min")
            if not inputs.get("fortress_missing"):
                self._tell(jid, game_account_id, "fortress_at", city_id="")
            return RunnerResult(success=True, reschedule_seconds=NO_FORTRESS_RESCHEDULE, reschedule_inputs={"fortress_missing": True},
                                data={"status": "no_fortress"})
        wait = moved.left + FORTRESS_RECHECK if not moved.level else FORTRESS_RECHECK // 2
        if moved.town != str(city_id):
            self.log(jid, "info", f"A fortaleza agora está em {moved.name or moved.town} (cidade {moved.town}), nível {moved.level}; a pirataria segue por lá")
            self._tell(jid, game_account_id, "fortress_at", city_id=moved.town, level=moved.level, seconds=0 if moved.level else moved.left)
        if not moved.level:
            self.log(jid, "info", f"A fortaleza está em obra na cidade {moved.town}; volto em {wait // 60 + 1} min")
        return RunnerResult(success=True, reschedule_seconds=wait, reschedule_inputs={
            "city_id": moved.town, "fortress_missing": False, "fortress_unread": 0, "_hunt_home": ""}, data={"status": "fortress_moved"})

    def _open_city(self, jid: str, client, city_id: str) -> bool:
        """The game sends a raid from the city open in the session, whatever the order names (N-445)."""
        from services.resource_transport import open_city

        try:
            if open_city(client, city_id):
                return True
            why = "o jogo ficou em outra"
        except Exception as exc:
            if self.is_network_error(exc):
                raise
            why = str(exc)
        self.log(jid, "warn", f"A cidade {city_id} não abriu: {why}")
        return False

    @staticmethod
    def _bonus(points: int, plan: dict[str, Any]) -> int:
        """N-218: the crew strength the capture points held add (the game's total strength has it); 0 unknown."""
        top, full = plan.get("bonus_max") or 0, plan.get("bonus_full") or 0
        if not top or not full:
            return 0
        return top if points >= full else 0             # all or nothing (measured 25/11)

    @staticmethod
    def _conversion_seconds(state: dict[str, Any], crew: int) -> int:
        """How long the game takes to turn that crew into strength; the points leave when it ends."""
        return _to_int(state.get("conversion_time_base"), 0) + _to_int(state.get("conversion_time_per_unit"), 0) * max(0, crew)

    def _convert_checked(self, jid: str, client, city_id: str, crew: int, capture_points: int, factor: int,
                         state_inputs: dict[str, Any] | None = None) -> int:
        """N-263: converts and checks the game's answer — the crew really bought (0 when the game took no points: the
        account was raided just before, 26/11 Carcereiro). The points it is left with go to state_inputs, so the hub
        never shows points the account no longer has."""
        answer = client.convert_piracy_points(city_id, crew)
        answer = answer if isinstance(answer, dict) else {}
        after = None
        if _to_int(answer.get("complete_crew_points"), 0) > 0 or _to_int(answer.get("crew_points"), 0) > 0:
            after = _to_int(answer.get("capture_points"), 0)
        elif hasattr(client, "get_piracy_state"):
            try:
                after = _to_int((client.get_piracy_state(city_id) or {}).get("capture_points"), 0)
            except Exception as exc:
                if self.is_network_error(exc):
                    raise
                after = None
        if after is None:
            return crew                                     # the game said nothing: as asked
        spent = capture_points - after
        asked = crew * max(1, factor)
        if spent == 0:
            return crew                                     # N-441: accepted; the points only leave when it ends
        if state_inputs is not None:
            state_inputs["last_capture_points"] = after
        # a conversion takes exactly what was asked (the state was read seconds before): anything else is a raid
        if spent <= 0 or abs(spent - asked) > max(2 * factor, asked // 10):
            self.log(jid, "warn", f"A conversão não entrou — o jogo tem {after} pontos "
                                  f"(antes {capture_points}, pedidos {asked})")
            return 0
        return max(1, spent // max(1, factor))

    def _share_convert(self, jid: str, client, city_id: str, state: dict[str, Any], capture_points: int, percent: int,
                       crew_cap: int | None = None, plan: dict[str, Any] | None = None,
                       state_inputs: dict[str, Any] | None = None) -> int:
        """The occasional conversion of an account that keeps its points for the champion — never above the crew the
        hub allows it (its raider must still beat it). N-218: counted on the base crew (strength without the bonus of
        the points held), since when it is raided it holds points again. Returns the crew created."""
        plan = plan or {}
        factor = max(1, _to_int(state.get("conversion_factor"), 10))
        crew = int(capture_points * percent / 100) // factor
        base_cap = plan.get("base_cap")
        complete = _to_int(state.get("complete_crew_points"), 0)
        if base_cap is not None:
            base = complete - self._bonus(capture_points, plan)
            crew = min(crew, max(0, base_cap - base))
        elif crew_cap is not None:
            crew = min(crew, max(0, crew_cap - complete))
        if crew <= 0:
            if crew_cap is not None or base_cap is not None:
                self.log(jid, "info", "Plano do mês: sem conversão — a tripulação já está no máximo para ser roubada pela campeã/passagem")
            return 0
        crew = self._convert_checked(jid, client, city_id, crew, capture_points, factor, state_inputs)
        if crew:
            self.log(jid, "info", f"Plano do mês: convertidos {crew * factor} pontos em {crew} de tripulação; o resto fica para a campeã")
        return crew

    def _floor_convert(self, jid: str, client, city_id: str, state: dict[str, Any], capture_points: int, crew_floor: int,
                       plan: dict[str, Any] | None = None, state_inputs: dict[str, Any] | None = None) -> int:
        """A passer converts what it lacks to beat its origins. N-218: each 10 points give 1 of crew but take the bonus
        of the points away (below the bonus limit, 2 for every 1): the fewest points that reach the strength, never the
        base above the hub's limit; when no amount reaches it, nothing."""
        plan = plan or {}
        factor = max(1, _to_int(state.get("conversion_factor"), 10))
        complete = _to_int(state.get("complete_crew_points"), 0)
        base = complete - self._bonus(capture_points, plan)
        base_cap = plan.get("base_cap")
        need = None
        for crew in range(0, capture_points // factor + 1):
            if base_cap is not None and base + crew > base_cap:
                break
            if base + crew + self._bonus(capture_points - crew * factor, plan) >= crew_floor:
                need = crew
                break
        if not need:
            if need is None:
                self.log(jid, "info", f"Plano do mês: nem convertendo a tripulação chega a {crew_floor} para roubar as origens "
                                      f"(converter abaixo de {plan.get('bonus_full') or 0} pontos tira bônus)")
            return 0
        need = self._convert_checked(jid, client, city_id, need, capture_points, factor, state_inputs)
        if need:
            self.log(jid, "info", f"Plano do mês: convertidos {need * factor} pontos em {need} de tripulação para conseguir roubar as origens")
        return need

    def _report_route(self, jid: str, route_id: str, status: str, message: str = "", seconds: int | None = None) -> None:
        if not route_id:
            return
        try:
            if seconds:
                self.hub.report_piracy_route(route_id, status, message, seconds=seconds)
            else:
                self.hub.report_piracy_route(route_id, status, message)
        except Exception as exc:
            self.log(jid, "warn", f"Plano do mês: falha ao avisar o hub ({status}): {exc}")

    def _same_lobby(self, game_account_id: str, route: dict[str, Any]) -> bool:
        """Accounts of the same lobby never raid each other, whatever the plan says."""
        raider_lobby, target_lobby = str(route.get("raider_lobby") or ""), str(route.get("target_lobby") or "")
        if raider_lobby and raider_lobby == target_lobby:
            return True
        target = str(route.get("target_game_account_id") or "")
        try:
            config = self.get_agent_config()
        except Exception:
            return False
        for account in config.get("accounts") or []:
            ids = {str(ga.get("id") or "") for ga in account.get("game_accounts") or []}
            if str(game_account_id) in ids and target in ids:
                return True
        return False

    # ── N-441: the place in the ranking and the special cycle ────────────────────────────────────────────────────
    # The hub decides (it has the whole list of the day, the map and the other accounts); here each order is checked in
    # the game and carried out, and everything done is told back.

    @staticmethod
    def _until(wait: int, hunt: dict[str, Any]) -> int:
        """`wait`, or less when a colony needs something before that."""
        wake_at = _to_int(hunt.get("wake_at"), 0)
        return max(60, min(wait, wake_at - int(time.time()) + 30)) if wake_at else wait

    def _tell(self, jid: str, game_account_id: str, what: str, **data: Any) -> dict[str, Any]:
        try:
            return self.hub.piracy_report(game_account_id, jid, {"what": what, **data}) or {}
        except Exception as exc:
            self.log(jid, "warn", f"Ciclo especial: o hub não registrou ({what}): {exc}")
            return {}

    def _hunt_step(self, jid: str, client, game_account_id: str, city_id: str, state: dict[str, Any], inputs: dict[str, Any],
                   state_inputs: dict[str, Any], final_left: int | None, now: int) -> dict[str, Any]:
        """Asks the hub what to do and carries out the colonies' orders; the answer has the raid, the points to convert,
        when the ship should be in port and when to come back."""
        converting = _to_int(inputs.get("_hunt_convert_points"), 0) if _to_int(inputs.get("_hunt_convert_until"), 0) > now else 0
        state_inputs.update(_hunt_convert_points=converting,
                            _hunt_convert_until=_to_int(inputs.get("_hunt_convert_until"), 0) if converting else 0)
        # one mission at a time for the whole account, and a raid is one: the raid of a colony may not show in the fortress of the town
        until, lands = _to_int(inputs.get("_hunt_raid_until"), 0), _to_int(inputs.get("_hunt_raid_lands"), 0)
        if lands and now > lands + 120:
            until = 0                                           # from the town itself: after the landing the game tells it right
        ship_left = max(_to_int(state.get("time_remaining"), 0), until - now)
        asked = {"points": _to_int(state.get("capture_points"), 0), "crew": _to_int(state.get("complete_crew_points"), 0),
                 "converting": converting, "ship_left": ship_left, "fortress_level": _to_int(state.get("fortress_level"), 0),
                 "city_id": str(city_id), "final_phase": final_left is not None, "razes": True}
        raid = self._raid_result(jid, client, city_id, inputs.get("_hunt_raid_told"), now)
        if raid.get("result"):
            asked["raid"] = raid
        hunt: dict[str, Any] = {}
        for _turn in range(5):
            try:
                hunt = self.hub.piracy_step(game_account_id, jid, asked) or {}
            except Exception as exc:
                if _to_bool(inputs.get("place_control")) or _to_bool(inputs.get("hunt_enabled")):
                    self.log(jid, "warn", f"Ciclo especial: o hub não respondeu ({exc})")
                return {"unreachable": True, "ship_left": ship_left}
            if raid:
                state_inputs["_hunt_raid_told"] = None           # the hub knows it, or the ship is back and no message came
            changed = False
            for order in hunt.get("orders") or []:
                try:
                    changed = self._colony_order(jid, client, game_account_id, city_id, order, state_inputs) or changed
                except Exception as exc:
                    if self.is_network_error(exc):
                        raise
                    self.log(jid, "warn", f"Ciclo especial: {exc}")
            if not changed:
                break
        place = hunt.get("place")
        if place:
            state_inputs["piracy_place"] = place
            want = f" ({place['want']:,} pontos)".replace(",", ".") if place.get("want") else ""
            text = {"climb": "juntando pontos", "there": "no lugar", "above": "acima do lugar"}.get(str(place.get("state")), "")
            self.log(jid, "info", f"Lugar no ranking: {place.get('goal')}º{want}, {text}")
        elif inputs.get("piracy_place"):
            state_inputs["piracy_place"] = None
        return {**hunt, "ship_left": ship_left}

    def _raid_result(self, jid: str, client, city_id: str, told: Any, now: int) -> dict[str, Any]:
        """N-458: how the raid that is out ended: points that do not come in do not say whether the fight was lost or the
        player had none. {} while there is nothing to say; without "result" when the ship is back and the game said nothing."""
        if not isinstance(told, dict) or now < _to_int(told.get("lands"), 0):
            return {}
        avatar_id, name, found = str(told.get("avatar_id") or ""), told.get("player_name") or "?", None
        try:
            found = client.get_piracy_raid_result(city_id, str(told.get("city_id") or ""), avatar_id, _to_int(told.get("lands"), 0))
        except Exception as exc:
            if self.is_network_error(exc):
                raise
            self.log(jid, "warn", f"Resultado do assalto em {name} não lido: {exc}")
        if not found:
            return {"avatar_id": avatar_id} if now >= _to_int(told.get("back"), 0) else {}
        how = {"lost": "perdeu, a tripulação da fortaleza era mais forte", "empty": "ganhou, mas o jogador estava sem pontos"}
        self.log(jid, "info", f"Assalto em {name}: " + how.get(found["result"], f"trouxe {found['points']:,} pontos".replace(",", ".")))
        return {"avatar_id": avatar_id, **found}

    def _colony_order(self, jid: str, client, game_account_id: str, city_id: str, order: dict[str, Any],
                      state_inputs: dict[str, Any] | None = None) -> bool:
        """One order about a temporary colony; True when something changed (the hub is asked again)."""
        what = order.get("do")
        if what == "found":
            return self._found_colony(jid, client, game_account_id, city_id, order, state_inputs)
        colony_id, name = str(order.get("colony_id") or ""), order.get("player_name") or "?"
        if what == "look":
            town = self._colony_town(client, order)
            if not town:
                self.log(jid, "info", f"Colônia perto de {name}: ainda não apareceu")
                return False
            self.log(jid, "info", f"Colônia perto de {name} fundada (cidade {town})")
            return bool(self._tell(jid, game_account_id, "founded", colony_id=colony_id, town_id=town).get("ok"))
        town = str(order.get("town_id") or "")
        if what == "fortress":
            if order.get("costs"):
                return self._climb_order(jid, client, game_account_id, city_id, order, state_inputs)
            level, left, trouble = self._raise_fortress(jid, client, town, _to_int(order.get("level"), 1))
            self.log(jid, "info", f"Colônia perto de {name}: fortaleza nível {level} de {order.get('level')}"
                                  + (f", a próxima em {left // 60 + 1} min" if left else "") + (f" ({trouble})" if trouble else ""))
            return bool(self._tell(jid, game_account_id, "fortress", colony_id=colony_id, level=level, seconds=left, message=trouble).get("ok"))
        if what == "name":
            try:
                return self._name_colony(jid, client, game_account_id, order)
            finally:
                self._back_home(jid, client, city_id, state_inputs)
        if what == "raze":
            try:
                return self._raze_colony(jid, client, game_account_id, city_id, order)
            finally:
                self._back_home(jid, client, city_id, state_inputs)
        if what == "leave":
            return self._leave_colony(jid, client, game_account_id, city_id, order)
        if what == "workers":
            self._return_workers(jid, client, game_account_id, order)
            if str(order.get("city_id") or city_id) != str(city_id):
                self._back_home(jid, client, city_id, state_inputs)
        return False

    @staticmethod
    def _colony_town(client, order: dict[str, Any]) -> str:
        """The town in the place where the settlers were sent, when it is this account's and was not there before."""
        position, known = _to_int(order.get("position"), 0), {str(t) for t in order.get("known_towns") or []}
        owned = {str(_to_int(item.get("id"), 0)) for item in fetch_owned_cities(client)} - {"0"}
        if not position or not known or not owned:
            return ""
        for slot in client.fetch_island_by_id(order.get("island_id")).get("cities") or []:
            town = str(_to_int(slot.get("id"), 0))
            if _to_int(slot.get("position"), 0) == position and town in owned and town not in known:
                return town
        return ""

    @staticmethod
    def _fortress(client, town: str) -> tuple[int, int]:
        """(level of the pirate fortress, seconds until the level going up is ready)."""
        payload = fetch_city_payload(client, town) or {}
        places = list(payload.get("position") or [])
        there = places[FORTRESS_POSITION] if len(places) > FORTRESS_POSITION and isinstance(places[FORTRESS_POSITION], dict) else {}
        level = _to_int(there.get("level"), 0) if str(there.get("building") or "").startswith("pirateFortress") else 0
        going = _to_int(payload.get("underConstruction"), -1) == FORTRESS_POSITION
        return level, max(1, _to_int(payload.get("endUpgradeTime"), 0) - int(time.time())) if going else 0

    def _raise_fortress(self, jid: str, client, town: str, wanted: int) -> tuple[int, int, str]:
        """Builds the next level when nothing is going up: (level, seconds left, what the game said)."""
        level, left = self._fortress(client, town)
        if left or level >= wanted:
            return level, left, ""
        trouble = ""
        try:
            if level:
                client.upgrade(_to_int(town), FORTRESS_POSITION, current_level=level, template_view="pirateFortress")
            else:
                client.build(city_id=_to_int(town), building_type="pirateFortress", position=FORTRESS_POSITION)
        except Exception as exc:
            if self.is_network_error(exc):
                raise
            trouble = str(exc)[:200]
        level, left = self._fortress(client, town)
        return level, left, trouble or ("" if left or level >= wanted else "a obra não começou")

    def _name_colony(self, jid: str, client, game_account_id: str, order: dict[str, Any]) -> bool:
        """N-472: gives the colony the name chosen for its target; never to a town that was there before it."""
        town, name = str(order.get("town_id") or ""), str(order.get("name") or "").strip()
        known = {str(t) for t in order.get("known_towns") or []}
        if not _to_int(town, 0) or not name or not known or town in known:
            return False
        if not self._open_city(jid, client, town):
            return False
        client.rename_city(_to_int(town), name)
        done = html.unescape(str((fetch_city_payload(client, town) or {}).get("name") or "")).strip() == name
        self.log(jid, "info", f"Colônia perto de {order.get('player_name') or '?'}: " + (f"agora se chama '{name}'" if done else f"o jogo não aceitou o nome '{name}'"))
        return bool(self._tell(jid, game_account_id, "named", colony_id=str(order.get("colony_id") or ""), name=name, done=done).get("ok"))

    # ── N-470: the fortress of a colony above the level that the settlers pay for ──

    def _climb_order(self, jid: str, client, game_account_id: str, city_id: str, order: dict[str, Any], state_inputs: dict[str, Any] | None) -> bool:
        name, moved = order.get("player_name") or "?", []
        try:
            told = self._climb(jid, client, game_account_id, order, moved)
        finally:
            if moved:
                self._back_home(jid, client, city_id, state_inputs)
        level, left, trouble = told["level"], _to_int(told.get("seconds"), 0), told.get("message") or ""
        self.log(jid, "info", f"Colônia perto de {name}: fortaleza nível {level} de {order.get('level')}"
                              + (f", a próxima em {left // 60 + 1} min" if left and not trouble else "") + (f" ({trouble})" if trouble else ""))
        return bool(self._tell(jid, game_account_id, "fortress", colony_id=str(order.get("colony_id") or ""), **told).get("ok"))

    def _climb(self, jid: str, client, game_account_id: str, order: dict[str, Any], moved: list[str]) -> dict[str, Any]:
        """The next thing to do for the fortress: {"level", "seconds" until there is something to do again, "message"} and
        what else the hub has to know. Everything is read in the game at each visit: the works, the stock and what is on
        its way, so nothing is sent or built twice."""
        town, wanted = str(order.get("town_id") or ""), _to_int(order.get("level"), 1)
        level, left, works = self._colony_works(client, town)
        if left or level >= wanted:
            other = left and _to_int(works.get("underConstruction"), -1) != FORTRESS_POSITION
            return {"level": level, "seconds": left, **({"message": "armazém em obra"} if other else {})}
        if level < max(COLONY_GOODS):                           # the settlers brought what these take
            level, left, trouble = self._raise_fortress(jid, client, town, max(COLONY_GOODS))
            return {"level": level, "seconds": left, "message": trouble}
        state = self._city_goods(client, town)
        stock, space = state.available_resources, state.free_space
        moved.append(town)
        need, ahead = self._climb_costs(client, town, level, wanted, order["costs"])
        if all(stock[k] >= need[k] for k in need):
            level, left, trouble = self._raise_fortress(jid, client, town, level + 1)
            return {"level": level, "seconds": left, "message": trouble}
        before, now = _to_int(order.get("before"), 0), int(time.time())
        coming, told = self._on_the_way(client, town), _to_int(order.get("supply_until"), 0)
        if not coming and told > now:                           # the list of fleets did not open: nothing is sent twice
            return {"level": level, "seconds": told - now + 60, "message": ON_THE_WAY}
        on_way = {k: sum(cargo.get(k, 0) for _eta, cargo in coming) for k in need}
        lacking = {k: max(0, ahead[k] - stock[k] - on_way[k]) for k in ahead}
        if coming and all(stock[k] + on_way[k] >= need[k] for k in need):
            return {"level": level, "seconds": min(eta for eta, _cargo in coming) + 60, "message": ON_THE_WAY}
        # before anything else is spent: is the fortress still there?
        slot, trouble = self._target_now(client, game_account_id, order)
        if not trouble and not self._mark(slot):
            trouble = NO_MARK
        if trouble:
            return {"level": level, "message": trouble, "give_up": True, "gone": trouble == NO_MARK}
        short = next((k for k in need if need[k] > stock[k] + space[k]), "")
        if short or any(ahead[k] > stock[k] + space[k] for k in ahead):
            left, trouble = self._raise_store(jid, client, town, works, max(ahead.values()))
            if left:
                return {"level": level, "seconds": left, "message": "armazém em obra"}
            if short:                                           # without the store the next level never fits
                return {"level": level, "message": f"armazém: {trouble}"}
        urgent = {k: max(0, need[k] - stock[k] - on_way[k]) for k in need}
        return {"level": level, **self._send_goods(jid, client, game_account_id, order, lacking, urgent, coming, before - now if before else 0, moved)}

    def _colony_works(self, client, town: str) -> tuple[int, int, dict[str, Any]]:
        """(level of the fortress, seconds until the work going on ends, whatever it is, the town as the game shows it)."""
        payload = fetch_city_payload(client, town) or {}
        level = self._building(payload, "pirateFortress")[1]
        going = _to_int(payload.get("underConstruction"), -1) >= 0
        return level, max(1, _to_int(payload.get("endUpgradeTime"), 0) - int(time.time())) if going else 0, payload

    @staticmethod
    def _building(payload: dict[str, Any], kind: str) -> tuple[int, int]:
        """(position, level) of the building; (-1, 0) when the town has none."""
        for position, item in enumerate(payload.get("position") or []):
            if isinstance(item, dict) and (str(item.get("building") or "").split() or [""])[0] == kind:
                return position, _to_int(item.get("level"), 0)
        return -1, 0

    @staticmethod
    def _city_goods(client, town: str):
        from services.resource_transport import fetch_city_state

        return fetch_city_state(client, town)

    @staticmethod
    def _on_the_way(client, town: str) -> list[tuple[int, dict[str, int]]]:
        from services.resource_transport import incoming_cargo_to_city

        return incoming_cargo_to_city(client, town)

    @staticmethod
    def _mark(slot: dict[str, Any]) -> int:
        """The island's mark of a pirate fortress; the game only shows it to who has one."""
        actions = slot.get("actions")
        return _to_int(actions.get("piracy_raid"), 0) if isinstance(actions, dict) else 0

    def _climb_costs(self, client, town: str, level: int, wanted: int, costs: dict[str, Any]) -> tuple[dict[str, int], dict[str, int]]:
        """(what the next level takes, what all of them take). The next one as the game shows it; the others by the table,
        with the same discount and a little over."""
        table = {_to_int(n): {k: _to_int(c.get(k), 0) for k in ("wood", "marble")} for n, c in costs.items()}
        need = table[level + 1]
        shown = self._shown_cost(client, town)
        if shown and shown.get("wood"):
            need, listed = {k: shown.get(k, 0) for k in need}, need
            rate = {k: min(1.0, need[k] / listed[k]) if listed[k] else 1.0 for k in need}
        else:
            rate = {"wood": 1.0, "marble": 1.0}
        rest = {k: math.ceil(sum(table[n][k] for n in table if level + 1 < n <= wanted) * rate[k] * 1.02) for k in need}
        return need, {k: need[k] + rest[k] for k in need}

    @staticmethod
    def _shown_cost(client, town: str) -> dict[str, int]:
        from runners.city import _ensure_city_context, _extract_ajax_html, _parse_live_sidebar_costs

        _ensure_city_context(client, int(town))
        answer = client._request("GET", client._server_url, params={
            "view": "pirateFortress", "cityId": town, "position": str(FORTRESS_POSITION), "backgroundView": "city", "currentCityId": town, "ajax": "1"},
            headers={"Accept": "text/plain, */*; q=0.01", "X-Requested-With": "XMLHttpRequest"})
        return _parse_live_sidebar_costs(_extract_ajax_html(answer.text))

    def _raise_store(self, jid: str, client, town: str, payload: dict[str, Any], amount: int) -> tuple[int, str]:
        """One more level of the warehouse, when what has to come does not fit: (seconds, what the game said)."""
        position, level = self._building(payload, "warehouse")
        if level >= len(STORE) - 1 or STORE[level] >= amount:
            return 0, "já tem o nível que cabe"
        try:
            if level:
                client.upgrade(_to_int(town), position, current_level=level, template_view="warehouse")
            else:
                locked = {str(p) for p in payload.get("lockedPosition") or {}}
                position = next((p for p, item in enumerate(payload.get("position") or []) if p and str(p) not in locked and isinstance(item, dict)
                                 and str(item.get("building") or "").split() == ["buildingGround", "land"]), 0)
                if not position:
                    return 0, "sem terreno livre"
                client.build(city_id=_to_int(town), building_type="warehouse", position=position)
        except Exception as exc:
            if self.is_network_error(exc):
                raise
            return 0, str(exc)[:160]
        left = self._colony_works(client, town)[1]
        if left:
            self.log(jid, "info", f"Colônia: armazém nível {level + 1} em obra, pronto em {left // 60 + 1} min")
        return left, "" if left else "a obra não começou"

    def _send_goods(self, jid: str, client, game_account_id: str, order: dict[str, Any], lacking: dict[str, int], urgent: dict[str, int],
                    coming: list, seconds_left: int, moved: list[str]) -> dict[str, Any]:
        """What the levels lack, from the nearest towns that can spare it: above what the works hold, with the ships that no
        raid keeps. `urgent`: what the next level lacks; with fewer ships than that it waits."""
        from services.resource_transport import prepare_transport, submit_transport

        town, towns = str(order.get("town_id") or ""), [t for t in order.get("sources") or [] if _to_int(t.get("city_id"), 0)]
        try:
            kept = (self.hub.get_construction_reservations(game_account_id=game_account_id, city_ids=[str(t["city_id"]) for t in towns]) or {}).get("reservations") or {}
        except Exception as exc:
            self.log(jid, "warn", f"Reservas de construção não lidas, nada sai agora: {exc}")
            return {"message": "reservas de construção não lidas", "waiting": True, "seconds": SUPPLY_SHIPS_WAIT}
        sent, arrives, ships, late = {k: 0 for k in lacking}, 0, 0, False
        for source in towns:
            if not any(lacking.values()) or ships:
                break
            city = str(source["city_id"])
            state, held = self._city_goods(client, city), kept.get(city) or {}
            take = {k: min(lacking[k], max(0, state.available_resources[k] - _to_int(held.get(k), 0))) for k in lacking}
            if sum(take.values()) < 500:                        # not worth a ship
                continue
            moved.append(city)
            try:
                plan = prepare_transport(client, from_city_id=city, to_city_id=town, requested=take,
                                         held_ships=lambda free: self.ships_held(jid, game_account_id, free=free, for_colony=True))
                trip = _to_int(plan.eta.get("total_seconds"), 0)
                if seconds_left and trip >= seconds_left:
                    late = True
                    continue
                if plan.total_dispatched < sum(min(take[k], urgent.get(k, 0)) for k in take):
                    ships = -(-sum(take.values()) // max(1, plan.effective_ship_capacity))
                    break
                answer = submit_transport(client, plan)
            except Exception as exc:
                if self.is_network_error(exc):
                    raise
                self.log(jid, "warn", f"Recursos de {source.get('name') or 'uma cidade'} para a colônia não saíram: {exc}")
                continue
            if not answer.get("ok"):
                self.log(jid, "warn", f"Recursos de {source.get('name') or 'uma cidade'} para a colônia não saíram: o jogo recusou")
                continue
            arrives = max(arrives, trip)
            for key in lacking:
                sent[key] += plan.dispatched[key]
                lacking[key] -= plan.dispatched[key]
            self.log(jid, "info", f"Recursos para a colônia perto de {order.get('player_name') or '?'}: {plan.dispatched['wood']:,} de madeira e "
                                  .replace(",", ".") + f"{plan.dispatched['marble']:,} de mármore, de {source.get('name') or 'uma cidade'}; chegam em {trip // 60 + 1} min".replace(",", "."))
        if any(sent.values()):
            return {"seconds": min([arrives] + [eta for eta, _cargo in coming]) + 60, "supply": {**sent, "seconds": arrives}, "message": ON_THE_WAY}
        if ships:
            return {"message": f"esperando {ships} barcos mercantes livres", "waiting": True, "ships": ships, "seconds": SUPPLY_SHIPS_WAIT}
        if late:
            return {"message": "os recursos não chegam antes do fim da rodada", "give_up": True}
        if coming:
            return {"seconds": min(eta for eta, _cargo in coming) + 60, "message": ON_THE_WAY}
        return {"message": "nenhuma cidade tem recursos livres", "waiting": True, "seconds": SUPPLY_SHIPS_WAIT}

    def _found_colony(self, jid: str, client, game_account_id: str, city_id: str, order: dict[str, Any],
                      state_inputs: dict[str, Any] | None = None) -> bool:
        """Whatever happens, the town of the fortress is open again after that: the missions leave from it."""
        opened: list[str] = []
        try:
            return self._send_settlers(jid, client, game_account_id, city_id, order, opened)
        finally:
            if opened:
                self._back_home(jid, client, city_id, state_inputs)

    def _back_home(self, jid: str, client, city_id: str, state_inputs: dict[str, Any] | None) -> None:
        state_inputs = {} if state_inputs is None else state_inputs
        state_inputs["_hunt_home"] = str(city_id)               # when it does not open now, the next cycle opens it
        try:
            if self._open_city(jid, client, str(city_id)):
                state_inputs["_hunt_home"] = ""
        except Exception as exc:
            self.log(jid, "warn", f"A cidade principal não abriu de novo: {exc}")

    def _send_settlers(self, jid: str, client, game_account_id: str, city_id: str, order: dict[str, Any], opened: list[str]) -> bool:
        name = order.get("player_name") or "?"
        told = {k: order.get(k) for k in ("avatar_id", "player_name", "points", "target_city_id", "target_island_id")}

        def refuse(why: str, scope: str = "target", **more: Any) -> bool:
            """scope: "target", only this player is of no use now and the next one may be; "wait", ships or citizens that
            are on their way back; "account", nothing leaves from here for some time."""
            self.log(jid, "info", f"Colônia perto de {name} não saiu: {why}")
            answer = self._tell(jid, game_account_id, "not_founded", **told, message=why, scope=scope, **more)
            return scope == "target" and bool(answer.get("ok"))

        slot, trouble = self._target_now(client, game_account_id, order)
        if not trouble and order.get("check_mark") and not self._mark(slot):
            self.log(jid, "info", f"Colônia perto de {name} não saiu: {NO_MARK}")
            return bool(self._tell(jid, game_account_id, "not_founded", **told, message=NO_MARK, scope="target", gone=True).get("ok"))
        if not trouble:
            blocked = self.interaction_gate(jid, game_account_id, city_id=str(order.get("target_city_id") or ""), attack=True, allies=True)
            trouble = PROTECTED if blocked and blocked.get("permanent") else ""
        if trouble:
            return refuse(trouble)
        spot, position = None, 0
        for item in order.get("spots") or []:
            island = client.fetch_island_by_id(item.get("island_id"))
            position = next((_to_int(c.get("position"), 0) for c in island.get("cities") or []
                             if str(c.get("type") or "") in ("empty", "buildplace") and 0 < _to_int(c.get("position"), 0) < 17), 0)
            if position:
                spot = item
                break
        if not spot:
            return refuse("sem vaga nas ilhas perto do alvo")
        where = {"island_id": str(spot.get("island_id") or ""), "x": _to_int(spot.get("x")), "y": _to_int(spot.get("y")),
                 "position": position, "level": max(1, _to_int(spot.get("level"), 1))}
        goods = COLONY_GOODS[min(max(COLONY_GOODS), where["level"])]      # N-470: the next levels are paid by later shipments

        def ships_lacking(free: int, capacity: int = 0) -> int:
            """The ships to wait for: none when there are enough besides those kept for the raids."""
            needed = -(-sum(goods.values()) // (capacity or 500)) + 3
            return needed if free - self.ships_held(jid, game_account_id, free=free, for_colony=True) < needed else 0

        def look(town: str) -> dict[str, Any]:
            return client.get_colonization_preview(source_city_id=town, island_id=where["island_id"], position=position)

        # N-468: from the town nearest to the place that has all it takes; an older hub names none, and it is the fortress's
        cost = {key: goods.get(key, 0) + COLONY_COST.get(key, 0) for key in ("wood", "marble", "gold")}
        towns = [t for t in order.get("sources") or [] if _to_int(t.get("city_id"), 0)] or [{"city_id": str(city_id)}]
        towns.sort(key=lambda t: math.dist((_to_int(t.get("x")), _to_int(t.get("y"))), (where["x"], where["y"])))
        preview, source, stopped = None, "", []
        for town in towns:
            source, called = str(town["city_id"]), str(town.get("name") or "a cidade")
            if source != (opened[-1] if opened else str(city_id)):
                opened.append(source)
                if not self._open_city(jid, client, source):
                    stopped.append((called, "a cidade não abriu", "wait"))
                    continue
            citizens, refused = None, ""
            try:
                preview = look(source)
                stock = preview.get("stock") or {}
            except Exception as exc:
                if self.is_network_error(exc):
                    raise
                preview, refused, stock = None, str(exc)[:200], getattr(exc, "stock", None) or {}
                free, citizens = getattr(exc, "free_ships", None), getattr(exc, "citizens", None)
                lacking = ships_lacking(free) if free is not None else 0
                if lacking:                                     # the ships are the same for every town
                    return refuse(f"esperando {lacking} barcos mercantes livres", "wait", ships=lacking, **where)
            if stock.get("gold", cost["gold"]) < cost["gold"]:      # the gold is of the account
                return refuse(f"a conta tem {stock['gold']:,} de {cost['gold']:,} de ouro".replace(",", "."), "wait", **where)
            short = [f"{stock[key]:,} de {need:,} de {RESOURCE_WORDS[key]}".replace(",", ".") for key, need in cost.items()
                     if key in stock and stock[key] < need]
            if short:                                           # before anyone leaves the work for it
                preview = None
                stopped.append((called, "tem " + " e ".join(short), "wait"))
                continue
            if preview is None and (citizens is None or citizens >= COLONY_CITIZENS):
                stopped.append((called, refused, "account"))
                continue
            if preview is None:
                if not self._borrow_workers(jid, client, game_account_id, source, COLONY_CITIZENS - citizens):
                    stopped.append((called, f"esperando {COLONY_CITIZENS} cidadãos livres", "wait"))
                    continue
                try:
                    preview = look(source)
                except Exception as again:
                    if self.is_network_error(again):
                        raise
                    return refuse(str(again)[:200], "wait", **where)
            break
        for called, trouble, _scope in stopped if preview is not None else stopped[1:]:
            self.log(jid, "info", f"{called} não serve para fundar: {trouble}")
        if preview is None:
            called, trouble, scope = stopped[0]                     # the nearest one is what the person is told about
            waits = any(s == "wait" for *_rest, s in stopped)
            named = f"nenhuma cidade pode mandar agora; {called}, a mais perto, {trouble}" if len(towns) > 1 else \
                f"{called} {trouble}" if trouble.startswith("tem ") else trouble
            return refuse(named, "wait" if waits else scope, **where)
        seconds = _to_int(preview.get("loading_time_seconds"), 0) + _to_int(preview.get("travel_time_seconds"), 0)
        if seconds > _to_int(order.get("travel_hours"), 12) * 3600:
            return refuse(f"viagem de {seconds / 3600:.1f} h", **where)
        if order.get("before") and time.time() + seconds > _to_int(order["before"]):
            return refuse("não chega antes do fim da rodada", **where)
        free = _to_int(preview.get("transporters"), 0)
        lacking = ships_lacking(free, _to_int(preview.get("capacity_per_transport"), 0)) if free else 0
        if lacking:
            return refuse(f"esperando {lacking} barcos mercantes livres", "wait", ships=lacking, **where)
        known = [str(item["id"]) for item in fetch_owned_cities(client) if _to_int(item.get("id"), 0) > 0]
        if not known:
            return False
        # told before the settlers leave: the hub must know which towns were already there
        colony = self._tell(jid, game_account_id, "founding", **told, **where, seconds=seconds, known_towns=known).get("colony_id")
        if not colony:
            return False
        try:
            client.start_colonization(source_city_id=source, island_id=where["island_id"], position=position, resources=goods)
        except Exception as exc:
            if self.is_network_error(exc):
                raise                                           # it may have left: the hub looks for it when it should be there
            self._tell(jid, game_account_id, "failed", colony_id=colony, message=str(exc)[:200])
            self.log(jid, "warn", f"Colônia perto de {name} não saiu: {exc}")
            return False
        called = f", saindo de {town['name']}" if town.get("name") else ""
        points = f"{_to_int(order.get('points')):,} pontos".replace(",", ".") if _to_int(order.get("points")) else "fora da lista"
        self.log(jid, "info", f"Colônia a caminho de [{where['x']}:{where['y']}], perto de {name} ({points}); " + f"chega em {seconds // 60} min{called}")
        return True

    # ── N-443: citizens for the settlers, lent by those who gather ──

    @staticmethod
    def _workers(client, city_id: str):
        from services.city_workers import CityWorkers

        return CityWorkers(client, city_id)

    def _borrow_workers(self, jid: str, client, game_account_id: str, city_id: str, lacking: int) -> bool:
        """Takes from the sawmill, and then from the luxury good, only the workers that the settlers lack."""
        place, items, left = self._workers(client, city_id), [], lacking
        for resource in ("resource", "tradegood"):
            now = place.read(resource) if left > 0 else None
            take = min(left, now["current_workers"]) if now else 0
            if take > 0:
                items.append({"resource": resource, "before": now["current_workers"], "taken": take})
                left -= take
        if left > 0:
            return False
        # told before anyone leaves the work: whatever happens next, the hub knows what is to be put back
        if not self._tell(jid, game_account_id, "borrow", city_id=str(city_id), items=items).get("ok"):
            return False
        for item in items:
            place.read(item["resource"])
            place.set(item["resource"], item["before"] - item["taken"])
        self.log(jid, "info", f"{lacking} trabalhadores deixaram a coleta para completar os {COLONY_CITIZENS} cidadãos da colônia")
        return True

    def _return_workers(self, jid: str, client, game_account_id: str, order: dict[str, Any]) -> None:
        """Puts back who was taken as the city has free citizens again, never above what there was before."""
        place, still, back = self._workers(client, str(order.get("city_id") or "")), [], 0
        for item in order.get("items") or []:
            resource, before, taken = str(item.get("resource") or ""), _to_int(item.get("before"), 0), _to_int(item.get("taken"), 0)
            if resource not in ("resource", "tradegood"):
                continue
            now = place.read(resource)
            if not now:
                still.append({"resource": resource, "before": before, "taken": taken})
                continue
            rest = min(taken, before - now["current_workers"])
            give = max(0, min(rest, now["citizens"]))
            if give:
                place.set(resource, now["current_workers"] + give)
                # what the game shows is what counts
                moved = max(0, (place.read(resource) or now)["current_workers"] - now["current_workers"])
                back, rest = back + moved, rest - moved
            if rest > 0:
                still.append({"resource": resource, "before": before, "taken": rest})
        if back:
            left = sum(i["taken"] for i in still)
            self.log(jid, "info", f"{back} trabalhadores voltaram para a coleta" + (f", faltam {left}" if left else ""))
        self._tell(jid, game_account_id, "workers", colony_id=str(order.get("colony_id") or ""), items=still)

    def _raze_colony(self, jid: str, client, game_account_id: str, city_id: str, order: dict[str, Any]) -> bool:
        """N-481: takes the fortress of a temporary colony down level by level, so that nobody raids the account through it
        while it waits to be abandoned. Only in the very place where the settlers were sent, never in a town that was there
        before; each level is read again in the game."""
        town, known, name = str(order.get("town_id") or ""), {str(t) for t in order.get("known_towns") or []}, order.get("player_name") or "?"
        if not _to_int(town, 0) or not known or town in known or town == str(city_id) or self._colony_town(client, order) != town:
            self.log(jid, "error", f"SEGURANÇA: a cidade {town or '?'} não é uma colônia temporária")
            return False
        if not self._open_city(jid, client, town):
            return False
        level, going = self._fortress(client, town)
        before, said = level, "está em obra" if going else ""
        while level > 0 and not said:
            answers = DemolishBuildingAction(client).one_level(town, FORTRESS_POSITION, level)
            now = self._fortress(client, town)[0]
            if now >= level:
                said = " ".join(str(a.get("text") or "").strip() for a in answers)[:200] or "o jogo não deixou"
                break
            level = now
        self.log(jid, "warn" if said else "info", f"Colônia perto de {name}: " + (f"fortaleza não demolida, nível {level} ({said})" if said else "fortaleza demolida"))
        if said and (going or level == before):
            return False
        return bool(self._tell(jid, game_account_id, "razed", colony_id=str(order.get("colony_id") or ""), level=level).get("ok"))

    def _leave_colony(self, jid: str, client, game_account_id: str, city_id: str, order: dict[str, Any]) -> bool:
        """N-450: tells the hub when a temporary colony is no longer in the account; the job "Abandonar Colônia" abandons it."""
        town, known = str(order.get("town_id") or ""), {str(t) for t in order.get("known_towns") or []}
        colony_id = str(order.get("colony_id") or "")
        if not _to_int(town, 0) or not known or town in known or town == str(city_id):
            self.log(jid, "error", f"SEGURANÇA: a cidade {town or '?'} não é uma colônia temporária")
            return False
        if self._colony_gone(client, _to_int(town)):
            return bool(self._tell(jid, game_account_id, "gone", colony_id=colony_id).get("ok"))
        self.log(jid, "info", f"Colônia perto de {order.get('player_name') or '?'}: o abandono está no job Abandonar Colônia")
        return False

    def _target_now(self, client, game_account_id: str, target: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """(the town in the island read now, why it can no longer be raided). The hub keeps the island: what it says next
        of the player goes by the alliance of this moment (N-455), as with the spies and the raids."""
        wanted = str(target.get("target_city_id") or "")
        island = client.fetch_island_by_city_id(wanted) or {}
        if island.get("cities"):
            self.hub.refresh_island(game_account_id, island)
        slot = next((c for c in island.get("cities") or [] if str(c.get("id") or "") == wanted), None)
        if slot is None:
            return {}, "a cidade não está mais na ilha"
        if str(slot.get("state") or "").strip().lower() in ("umod", "vacation"):
            return slot, "entrou em férias"
        owner = str(slot.get("owner_id") or "")
        if owner and str(target.get("avatar_id") or "") and owner != str(target["avatar_id"]):
            return slot, "a cidade mudou de dono"
        return slot, ""

    def _hunt_raid(self, jid: str, client, game_account_id: str, raid: dict[str, Any], state: dict[str, Any],
                   state_inputs: dict[str, Any]) -> int:
        """Sends the raid the hub chose; seconds until it lands, 0 when it did not leave (the missions go on). Whatever
        happens, the town is opened again after that: the missions leave from it."""
        try:
            return self._send_hunt_raid(jid, client, game_account_id, raid, state, state_inputs)
        finally:
            if state_inputs.get("_hunt_home"):
                try:
                    if self._open_city(jid, client, state_inputs["_hunt_home"]):
                        state_inputs["_hunt_home"] = ""
                except Exception as exc:                        # the raid that left is already told: the next cycle opens it
                    self.log(jid, "warn", f"A cidade principal não abriu de novo: {exc}")

    def _send_hunt_raid(self, jid: str, client, game_account_id: str, raid: dict[str, Any], state: dict[str, Any],
                        state_inputs: dict[str, Any]) -> int:
        name, target = raid.get("player_name") or "?", str(raid.get("target_city_id") or "")
        slot, trouble = self._target_now(client, game_account_id, raid)
        code = self._mark(slot)
        told = {**raid, "crew": _to_int(state.get("complete_crew_points"), 0), "points_before": _to_int(state.get("capture_points"), 0),
                "converting": _to_int(state_inputs.get("_hunt_convert_points"), 0), "code": code}
        if not trouble and raid.get("check_mark") and not code:  # N-470: only the map named this town, and it has none now
            self.log(jid, "info", f"Assalto em {name} não saiu: {NO_MARK}")
            self._tell(jid, game_account_id, "not_founded", message=NO_MARK, scope="target", gone=True,
                       **{k: raid.get(k) for k in ("avatar_id", "player_name", "points", "target_city_id", "target_island_id")})
            return 0
        sent, source = None, str(raid.get("source_city_id") or "")
        home = str(state.get("city_id") or "")
        if not trouble:
            blocked = self.interaction_gate(jid, game_account_id, city_id=target, attack=True, allies=True)
            if blocked and not blocked.get("permanent"):
                return 0                                        # another character is dealing with that player: later
            trouble = PROTECTED if blocked else ""
        if not trouble:
            state_inputs["_hunt_home"] = home if home != source else ""
            if not self._open_city(jid, client, source):
                return 0                                        # nothing against the player: it is tried again
            sent = self._direct_raid(jid, client, source, raid)
            if sent and sent.get("ip_sharing_refused"):
                self.interaction_refused(jid, game_account_id, sent.get("message", ""), city_id=target)
                sent, trouble = None, "partilha de IP"
        if not sent:
            trouble = trouble or ("o jogo não deixou o assalto sair" if code == RAIDABLE else "fora do alcance da fortaleza")
            self.log(jid, "info", f"Assalto em {name} não saiu: {trouble}")
            self._tell(jid, game_account_id, "raid", **told, sent=False, message=trouble)
            return 0
        # the game counts one leg at a time: right after it leaves, only the way there (N-445)
        one_way, now = _to_int(sent.get("time_remaining"), 0) or int(max(10, 10 * float(raid.get("distance") or 0)) * 60), int(time.time())
        state_inputs.update(_hunt_raid_until=now + 2 * one_way, _hunt_raid_lands=now + one_way if home == source else 0,
                            last_time_remaining=2 * one_way,
                            _hunt_raid_told={"avatar_id": str(raid.get("avatar_id") or ""), "player_name": name, "city_id": target,
                                             "lands": now + one_way, "back": now + 2 * one_way})
        self.interaction_sent(jid, game_account_id, "piracy", city_id=target, until_ts=now + 2 * one_way + 600)
        self._tell(jid, game_account_id, "raid", **told, sent=True, seconds=2 * one_way, legs=2)
        points = f"{_to_int(raid.get('points')):,} pontos".replace(",", ".") if _to_int(raid.get("points")) else "fora da lista"
        self.log(jid, "info", f"Assalto em {name} ({points}, {raid.get('reason')}) "
                              + f"{'da colônia' if raid.get('colony_id') else 'da cidade'}; chega em {one_way // 60} min, volta em {2 * one_way // 60} min")
        return one_way

    def _final_convert(self, inputs: dict[str, Any], points: int, final_left: int, now: int, state_inputs: dict[str, Any]) -> int:
        """The last hours of the round: the chosen share of the points held when they began, and of what comes after."""
        percent = max(0, min(100, _to_int(inputs.get("final_phase_convert_percent"), 0)))
        ends = (now + final_left + 300) // 600 * 600
        if abs(_to_int(inputs.get("_final_round"), 0) - ends) > 3600:
            left = points * percent // 100
        else:
            # the points of a conversion that ended meanwhile left: they are no loss of what the mission brought
            ended = _to_int(inputs.get("_hunt_convert_points"), 0) if 0 < _to_int(inputs.get("_hunt_convert_until"), 0) <= now else 0
            left = (_to_int(inputs.get("_final_left"), 0)
                    + self._capture_gain_since_last_mission(inputs, points + ended) * percent // 100)
        state_inputs.update(_final_round=ends, _final_left=min(left, points))
        return min(left, points)

    def _convert_some(self, jid: str, client, city_id: str, wanted: int, points: int, state: dict[str, Any], now: int,
                      mission_level: int, state_inputs: dict[str, Any]) -> int:
        """Converts up to `wanted` points, no more than what ends while the next mission is out: the points only leave
        when the conversion ends, so a small lot at a time is safe sooner."""
        factor = max(1, _to_int(state.get("conversion_factor"), 10))
        if wanted < factor or _to_int(state_inputs.get("_hunt_convert_until"), 0) > now:
            return 0
        run = _MISSION_DURATIONS.get(_fitting_level(mission_level, max(1, _to_int(state.get("fortress_level"), 1)), None) or 1, 1800)
        each = max(1, _to_int(state.get("conversion_time_per_unit"), 0) or 7)
        lot = max(CONVERT_LEAST_CREW, (run - _to_int(state.get("conversion_time_base"), 0)) // each)
        try:
            crew = self._convert_checked(jid, client, city_id, min(min(wanted, points) // factor, lot), points, factor, state_inputs)
        except Exception as exc:
            if self.is_network_error(exc):
                raise
            self.log(jid, "warn", f"A conversão não saiu: {exc}")
            return 0
        if not crew:
            return 0
        seconds = self._conversion_seconds(state, crew)
        state_inputs.update(_hunt_convert_points=crew * factor, _hunt_convert_until=now + seconds,
                            total_crew_converted=_to_int(state_inputs.get("total_crew_converted"), 0) + crew)
        if state_inputs.get("_final_left"):
            state_inputs["_final_left"] = max(0, state_inputs["_final_left"] - crew * factor)
        self.log(jid, "info", f"Convertendo {crew * factor} pontos em {crew} de tripulação ({seconds // 60} min)")
        return crew

    @staticmethod
    def _colony_gone(client, city_id: int) -> bool:
        """True only when the game's town list was read and the temporary colony is not in it."""
        try:
            owned = fetch_owned_cities(client)
        except Exception:
            return False
        return bool(owned) and not any(_to_int(item.get("id")) == city_id for item in owned)

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        game_account_id = job.get("game_account_id", "")
        inputs = job.get("inputs") or {}
        if not isinstance(inputs, dict):
            inputs = {}

        city_id = str(inputs.get("city_id") or "").strip()
        if not city_id:
            self.log(jid, "error", "city_id obrigatorio para missao pirata")
            return RunnerResult(success=False, data={"error": "city_id_missing"})

        # Mission level: schedule_by_time overrides simple mission_level
        schedule_by_time = bool(inputs.get("schedule_by_time") or False)
        if schedule_by_time:
            mission_level = self._select_mission_by_time(inputs)
        else:
            try:
                mission_level = int(inputs.get("mission_level") or 7)
            except (ValueError, TypeError):
                mission_level = 7

        # Random wait before starting (anti-detection)
        try:
            max_random_wait = int(inputs.get("max_random_wait") or 0)
        except (ValueError, TypeError):
            max_random_wait = 0

        effective_level = mission_level  # may be updated inside try block
        convert_mode = str(inputs.get("convert_mode") or "all").strip().lower()
        try:
            convert_threshold = int(inputs.get("convert_threshold") or 0)
        except (ValueError, TypeError):
            convert_threshold = 0
        try:
            convert_percent = max(1, min(100, int(inputs.get("convert_percent") or 100)))
        except (ValueError, TypeError):
            convert_percent = 100

        creds = self.resolve_credentials(aid, inputs, game_account_id=game_account_id)
        if not creds:
            self.log(jid, "error", "Credenciais nao encontradas")
            return RunnerResult(
                success=False,
                reschedule_seconds=ERROR_RESCHEDULE,
                data={"error": "credentials_missing"},
            )

        _state_inputs: dict[str, Any] = {}
        try:
            client = self.get_or_login_game_client(jid, aid, game_account_id, creds)

            # Step 1: get current piracy state
            # the last raid left from a colony and the town did not open again
            lost_home = bool(inputs.get("_hunt_home")) and not self._open_city(jid, client, str(city_id))
            self.log(jid, "info", f"Lendo estado da fortaleza pirata na cidade {city_id}")
            state = self._fortress_state(jid, client, str(city_id), game_account_id)
            highscore_state = self._collect_highscore_state(jid, client, city_id, game_account_id)

            time_remaining = int(state.get("time_remaining") or 0)
            fortress_level = int(state.get("fortress_level") or 1)
            capture_points = int(state.get("capture_points") or 0)
            crew_points = int(state.get("crew_points") or 0)
            complete_crew_points = int(state.get("complete_crew_points") or 0)

            _state_inputs = {
                "last_capture_points": capture_points,
                "last_crew_points": crew_points,
                "last_complete_crew_points": complete_crew_points,
                "last_basic_crew_points": int(state.get("basic_crew_points") or 0),
                "last_conversion_time_base": int(state.get("conversion_time_base") or 0),
                "last_conversion_time_per_unit": int(state.get("conversion_time_per_unit") or 0),
                "last_fortress_level": fortress_level,
                "last_time_remaining": time_remaining,
                "last_state_updated_at": int(time.time()),
                "_hunt_home": str(city_id) if lost_home else "",
                "fortress_unread": 0,
                "fortress_missing": False,
                **highscore_state,
            }
            now_ts = int(time.time())
            # N-170: totals of one period, and the points each crew strength costs
            inputs = {**inputs, **self._stats_window(inputs, now_ts)}
            _state_inputs.update(
                piracy_stats_since=inputs["piracy_stats_since"],
                total_crew_converted=inputs["total_crew_converted"],
                total_missions_started=inputs["total_missions_started"],
                last_conversion_factor=int(state.get("conversion_factor") or 10),
            )
            # N-171: the last hours before the ranking turns gather capture points instead of crew strength
            final_left = self._final_phase_left({**inputs, **highscore_state}, now_ts)
            _state_inputs["piracy_final_phase_active"] = final_left is not None
            if final_left is not None:
                convert_mode = "never"
                final_level = _to_int(inputs.get("final_phase_mission_level"), 0)
                if final_level > 0:
                    mission_level = final_level
                self.log(jid, "info", f"Fase final do ranking (vira em {final_left // 3600}h{(final_left % 3600) // 60:02d}): "
                                      f"acumulando pontos de captura, sem converter")

            # N-441: the place in the ranking and the special cycle — the colonies are looked after with the ship out too
            hunt = self._hunt_step(jid, client, game_account_id, city_id, state, inputs, _state_inputs, final_left, now_ts)
            if hunt.get("ship_left", 0) > time_remaining:
                wait = self._until(hunt["ship_left"] + MISSION_BUFFER, hunt)
                self.log(jid, "info", f"Assalto da colônia em andamento, volta em {hunt['ship_left']}s; nenhuma missão até lá")
                self.save_game_client(game_account_id, client)
                return RunnerResult(success=True, reschedule_seconds=wait, reschedule_inputs={**_state_inputs, "last_time_remaining": hunt["ship_left"]},
                                    data={"status": "raid_out"})

            # Step 2: mission already active — wait for it
            if time_remaining > 0:
                wait = self._until(time_remaining + MISSION_BUFFER, hunt)
                self.log(
                    jid,
                    "info",
                    f"Missao pirata em andamento. Navio retorna em {time_remaining}s. "
                    f"Reagendando em {wait}s.",
                )
                self.save_game_client(game_account_id, client)
                return RunnerResult(success=True, reschedule_seconds=wait, reschedule_inputs=_state_inputs)

            # N-211: the month's plan. First the outcome of the last raid of the plan (the points it brought)...
            pending_route = str(inputs.get("_plan_route_id") or "")
            if pending_route:
                before = _to_int(inputs.get("_plan_points_before"), 0)
                won = capture_points > before
                self._report_route(jid, pending_route, "done" if won else "failed",
                                   f"pontos de captura {before} -> {capture_points}" + ("" if won else " (perdeu ou o alvo estava vazio)"))
                inputs = {**inputs, "_plan_route_id": "", "_plan_points_before": 0}
                _state_inputs.update(_plan_route_id="", _plan_points_before=0)
            # ...then how to convert: a champion all, the others keep their points and convert a share now and then
            plan = self._plan_next(game_account_id, complete_crew_points, capture_points)
            plan_convert = _to_int((plan.get("route") or {}).get("convert_points"), 0)
            if plan.get("unreachable"):
                self.log(jid, "warn", "Plano do mês: o hub não respondeu; não converto nesta rodada")
            if plan["convert_all"]:
                # the champion converts all to grow its crew, and gathers the points in its final phase (for the ranking)
                if final_left is None:
                    convert_mode = "all"
                else:
                    convert_mode = "never"
                    self.log(jid, "info", "Plano do mês: campeã na fase final — juntando os pontos, sem converter")
            elif plan["hold"] and plan_convert > 0:
                convert_mode = "never"                   # N-254: the raid's own conversion comes below
            elif plan["hold"]:
                convert_mode = "never"
                try:
                    converting_until = _to_int(inputs.get("_plan_convert_until"), 0)
                    created = 0
                    if converting_until > now_ts:
                        # N-218: the last conversion is still coming in (the strength read does not have it yet)
                        self.log(jid, "info", f"Plano do mês: conversão anterior ainda em andamento "
                                              f"({(converting_until - now_ts) // 60} min); não converto de novo")
                    elif plan.get("convert_total") is not None:
                        # N-263: the crew plan — a part at each mission, so the strength is there on its passer day
                        total = plan["convert_total"]
                        if total > 0 and capture_points > 0:
                            factor = max(1, _to_int(state.get("conversion_factor"), 10))
                            run = _MISSION_DURATIONS.get(_fitting_level(mission_level, fortress_level, None), 3600) + MISSION_BUFFER
                            left = max(1, _to_int(plan.get("convert_by"), 0) - now_ts)
                            part = total if left <= run else -(-total * run // left)
                            bonus_full = _to_int(plan.get("bonus_full"), 0)
                            if part < total and bonus_full and capture_points >= bonus_full > capture_points - part:
                                part = capture_points - bonus_full      # keep the bonus until the last part
                            created = min(-(-part // factor), capture_points // factor)
                            if created > 0:
                                created = self._convert_checked(jid, client, city_id, created, capture_points, factor, _state_inputs)
                            if created > 0:
                                self.log(jid, "info", f"Plano do mês: convertidos {created * factor} pontos em {created} de tripulação "
                                                      f"para vencer {plan.get('preconvert_target') or 'as origens'} "
                                                      f"(faltam {max(0, total - created * factor)} até "
                                                      f"{datetime.fromtimestamp(_to_int(plan.get('convert_by'), 0), TARGETED_TZ):%d/%m %H:%M})")
                    elif plan.get("preconvert_points") and capture_points > 0:
                        # N-255: a passer converts AHEAD, at its turn, the least that beats the origin it takes first
                        factor = max(1, _to_int(state.get("conversion_factor"), 10))
                        created = min(-(-plan["preconvert_points"] // factor), capture_points // factor)
                        if created > 0:
                            created = self._convert_checked(jid, client, city_id, created, capture_points, factor, _state_inputs)
                        if created > 0:
                            self.log(jid, "info", f"Plano do mês: turno de passagem — convertidos {created * factor} pontos em "
                                                  f"{created} de tripulação para vencer {plan.get('preconvert_target') or 'a origem'}")
                    elif plan["crew_floor"] and _to_int(state.get("complete_crew_points"), 0) < plan["crew_floor"] and capture_points > 0:
                        created = self._floor_convert(jid, client, city_id, state, capture_points, plan["crew_floor"], plan,
                                                      _state_inputs)
                    elif plan["share_percent"] > 0 and capture_points > 0:
                        # N-263: the day's share (drawn around the plan's: 3% -> 1-3%), a part at each mission
                        down, up = (list(plan.get("share_jitter") or [0, 0]) + [0, 0])[:2]
                        percent = random.randint(max(0, plan["share_percent"] - _to_int(down, 0)),
                                                 plan["share_percent"] + _to_int(up, 0))
                        run = _MISSION_DURATIONS.get(_fitting_level(mission_level, fortress_level, None), 3600) + MISSION_BUFFER
                        part = percent * min(run, plan["share_every_hours"] * 3600) / (plan["share_every_hours"] * 3600)
                        if part > 0:
                            created = self._share_convert(jid, client, city_id, state, capture_points, part,
                                                          plan["crew_cap"], plan, _state_inputs)
                    if created:
                        _state_inputs["_plan_convert_until"] = now_ts + self._conversion_seconds(state, created)
                except Exception as exc:
                    if self.is_network_error(exc):
                        raise
                    self.log(jid, "warn", f"Plano do mês: falha na conversão: {exc}")
            # ...then the raid the hub decided: straight from the fortress, a temporary colony when out of its reach
            route = plan["route"]
            if route and self._same_lobby(game_account_id, route):
                self.log(jid, "error", f"SEGURANCA: o plano pediu assalto em {route.get('player_name')}, do mesmo lobby; recusado")
                self._report_route(jid, str(route.get("route_id") or ""), "failed", "mesmo lobby")
                route = None
            if route and plan_convert > 0:
                # N-254: convert exactly what is missing to beat this target, wait for it to come in, then raid
                converting_until = _to_int(inputs.get("_plan_convert_until"), 0)
                name = route.get("player_name") or route.get("target_name") or "?"
                if converting_until <= now_ts:
                    factor = max(1, _to_int(state.get("conversion_factor"), 10))
                    crew = min(-(-plan_convert // factor), capture_points // factor)
                    created = self._convert_checked(jid, client, city_id, crew, capture_points, factor, _state_inputs) if crew > 0 else 0
                    if created > 0:
                        converting_until = now_ts + self._conversion_seconds(state, created)
                        _state_inputs["_plan_convert_until"] = converting_until
                        self.log(jid, "info", f"Plano do mês: convertidos {created * factor} pontos em {created} de tripulação "
                                              f"para vencer {name}; o roubo sai quando a conversão entrar")
                    else:
                        # N-263: nothing came in (no points left, or the game refused): the raid cannot be won now
                        self._report_route(jid, str(route.get("route_id") or ""), "failed", "conversão não entrou")
                        route = None
            if route and plan_convert > 0:
                wait = max(60, converting_until - now_ts + 60)
                # N-255: the ship does missions meanwhile — N-263: one after the other (back when each one ends,
                # never sleeping in port until the conversion is in)
                fit = _fitting_level(mission_level, fortress_level, wait) if wait >= _MISSION_DURATIONS[1] else None
                if fit is not None:
                    try:
                        started = client.start_piracy_mission(city_id, fit)
                        wait = _to_int(started.get("time_remaining"), _MISSION_DURATIONS.get(fit, 0)) + MISSION_BUFFER
                        self.log(jid, "info", f"Plano do mês: missão nível {fit} enquanto a conversão entra")
                    except Exception as exc:
                        if self.is_network_error(exc):
                            raise
                        self.log(jid, "warn", f"Plano do mês: missão durante a conversão não saiu: {exc}")
                self.log(jid, "info", f"Plano do mês: esperando a conversão para roubar {name} (volto em {wait // 60} min)")
                self.save_game_client(game_account_id, client)
                return RunnerResult(success=True, reschedule_seconds=wait, reschedule_inputs={**inputs, **_state_inputs},
                                    data={"status": "plan_converting", "route": str(route.get("route_id") or "")})
            if route:
                # N-377: another character sharing IP with this one dealing with the same player -> the game refuses
                blocked = self.interaction_gate(jid, game_account_id, city_id=str(route.get("target_city_id") or ""), attack=True)
                if blocked:
                    self.save_game_client(game_account_id, client)
                    return RunnerResult(success=True, reschedule_seconds=blocked["wait_seconds"],
                                        reschedule_inputs={**inputs, **_state_inputs},
                                        data={"status": "plan_interaction_wait", "route": str(route.get("route_id") or "")})
                if not self._open_city(jid, client, str(city_id)):
                    self.save_game_client(game_account_id, client)
                    return RunnerResult(success=True, reschedule_seconds=ERROR_RESCHEDULE, reschedule_inputs={**inputs, **_state_inputs},
                                        data={"status": "plan_city_closed", "route": str(route.get("route_id") or "")})
                raid = self._direct_raid(jid, client, city_id, route)
                if raid is not None and raid.get("ip_sharing_refused"):
                    wait = self.interaction_refused(jid, game_account_id, raid.get("message", ""),
                                                    city_id=str(route.get("target_city_id") or ""))
                    self.save_game_client(game_account_id, client)
                    return RunnerResult(success=True, reschedule_seconds=wait, reschedule_inputs={**inputs, **_state_inputs},
                                        data={"status": "plan_interaction_wait", "route": str(route.get("route_id") or "")})
                if raid is not None:
                    self.interaction_sent(jid, game_account_id, "piracy", city_id=str(route.get("target_city_id") or ""),
                                          until_ts=int(time.time()) + 2 * _to_int(raid.get("time_remaining"), 0) + 600
                                          if _to_int(raid.get("time_remaining"), 0) else None)
                    route_id = str(route.get("route_id") or "")
                    # N-445: what the game counts right after it leaves is the way there
                    self._report_route(jid, route_id, "sent", "assalto direto da fortaleza", seconds=_to_int(raid.get("time_remaining"), 0))
                    self.log(jid, "info", f"Plano do mês: assalto em {route.get('player_name') or route.get('target_name') or '?'} saiu da fortaleza")
                    self.save_game_client(game_account_id, client)
                    wait = max(FORTRESS_RECHECK, 2 * _to_int(raid.get("time_remaining"), 0) + MISSION_BUFFER)
                    return RunnerResult(
                        success=True,
                        reschedule_seconds=wait,
                        reschedule_inputs={**inputs, **_state_inputs, "_plan_route_id": route_id, "_plan_points_before": capture_points},
                        data={"status": "plan_raid_sent", "route": route_id},
                    )
                self.log(jid, "info", f"Plano do mês: {route.get('player_name') or route.get('target_name') or '?'} fora do alcance da "
                                      f"fortaleza; o hub escolhe outro")
                self._report_route(jid, str(route.get("route_id") or ""), "failed", "fora do alcance da fortaleza")

            # N-441: the raid of the special cycle, and only the points above the place wanted become crew (the month's
            # plan, when there is one, comes first)
            if not (plan["hold"] or plan["convert_all"]):
                if hunt.get("raid"):
                    lands = self._hunt_raid(jid, client, game_account_id, hunt["raid"], {**state, "city_id": city_id}, _state_inputs)
                    if lands:
                        self.save_game_client(game_account_id, client)
                        # back when it lands: the points come in then, and the ship takes as long to return
                        return RunnerResult(success=True, reschedule_seconds=self._until(lands + 90, hunt),
                                            reschedule_inputs=_state_inputs, data={"status": "raid_sent"})
                to_convert = _to_int(hunt.get("convert"), 0)
                if hunt.get("place") or to_convert or (hunt.get("unreachable") and _to_bool(inputs.get("place_control"))):
                    convert_mode = "never"
                if final_left is not None:
                    to_convert = self._final_convert(inputs, capture_points, final_left, now_ts, _state_inputs)
                self._convert_some(jid, client, city_id, to_convert, capture_points, state, now_ts, mission_level, _state_inputs)

            # Step 3: ship in port — optionally convert, then start new mission
            # a) convert capture points to crew based on mode
            mission_capture_gain = self._capture_gain_since_last_mission(inputs, capture_points)

            if convert_mode == "all":
                should_convert = capture_points > 0
                points_to_convert = capture_points
            elif convert_mode == "percent":
                should_convert = mission_capture_gain > 0
                points_to_convert = int(mission_capture_gain * convert_percent / 100)
            elif convert_mode == "threshold":
                should_convert = capture_points >= max(convert_threshold, 1)
                points_to_convert = capture_points
            else:
                should_convert = False
                points_to_convert = 0

            _total_crew_converted = int(_state_inputs.get("total_crew_converted") or 0)
            _total_missions = int(inputs.get("total_missions_started") or 0)

            if should_convert and points_to_convert > 0:
                conversion_factor = int(state.get("conversion_factor") or 10)
                crew_to_create = points_to_convert // conversion_factor
                if crew_to_create > 0:
                    if convert_mode == "percent":
                        self.log(
                            jid,
                            "info",
                            f"Convertendo {points_to_convert}/{mission_capture_gain} pontos do ganho da missao "
                            f"({convert_percent}%) em {crew_to_create} de forca da tripulacao",
                        )
                    else:
                        self.log(
                            jid,
                            "info",
                            f"Convertendo {points_to_convert} pontos de captura em "
                            f"{crew_to_create} de forca da tripulacao",
                        )
                    try:
                        client.convert_piracy_points(city_id, crew_to_create)
                        _total_crew_converted += crew_to_create
                        self.log(jid, "info", f"Convertidos {points_to_convert} pontos → {crew_to_create} força de tripulação (total acumulado: {_total_crew_converted})")
                        if convert_mode == "percent":
                            # Save post-conversion value so next run calculates gain relative
                            # to what actually remained in the game after converting.
                            _state_inputs["last_capture_points"] = capture_points - points_to_convert
                    except CaptchaRequiredError:
                        self.log(jid, "warn", "Captcha necessario na conversao de pontos. Reagendando em 5 min.")
                        self.save_game_client(game_account_id, client)
                        return RunnerResult(
                            success=False,
                            reschedule_seconds=CAPTCHA_RESCHEDULE,
                            data={"error": "captcha_convert"},
                        )
                    except Exception as exc:
                        self.log(jid, "warn", f"Conversao de pontos falhou (continuando): {exc}")
            elif convert_mode == "percent" and capture_points > 0:
                self.log(
                    jid,
                    "info",
                    "Sem ganho de missao confiavel desde a ultima coleta; pulando conversao percentual nesta rodada.",
                )

            # b) cap mission_level to what the fortress supports
            effective_level = mission_level
            if effective_level > fortress_level:
                # find the highest available level that doesn't exceed fortress_level
                available = sorted(
                    (lvl for lvl in _MISSION_DURATIONS if lvl <= fortress_level),
                    reverse=True,
                )
                effective_level = available[0] if available else 1
                self.log(
                    jid,
                    "info",
                    f"Nível da missão ajustado de {mission_level} para {effective_level} "
                    f"(fortaleza nível {fortress_level})",
                )

            # N-224: by day/night, the mission ends by the period switch — the biggest one that fits; none fits:
            # wait for the switch (a long night mission no longer runs into the day, nor a day one into the night)
            if schedule_by_time:
                left = _seconds_to_switch(inputs, datetime.now(TARGETED_TZ))
                fit = _fitting_level(effective_level, fortress_level, left)
                if fit is None:
                    wait = max(60, (left or 0) + 30)
                    self.log(jid, "info", f"Nenhuma missão termina antes da troca de período (em {wait // 60} min); "
                                          f"espero a troca")
                    self.save_game_client(game_account_id, client)
                    return RunnerResult(success=True, reschedule_seconds=wait, reschedule_inputs={**inputs, **_state_inputs},
                                        data={"status": "waiting_period_switch"})
                if fit != effective_level:
                    self.log(jid, "info", f"Missão nível {effective_level} passaria da troca de período (em {(left or 0) // 60} min); "
                                          f"mando a nível {fit}, a maior que cabe")
                    effective_level = fit

            # N-441: the ship in port when the next list comes out or the colony is ready
            free_at = _to_int(hunt.get("free_at"), 0)
            if now_ts < free_at < now_ts + _MISSION_DURATIONS.get(effective_level, 0):
                fit = _fitting_level(effective_level, fortress_level, free_at - now_ts)
                if fit is None:
                    wait = max(60, free_at - now_ts + 10)
                    self.log(jid, "info", f"Sem missão agora, para o assalto poder sair (volto em {wait}s)")
                    self.save_game_client(game_account_id, client)
                    return RunnerResult(success=True, reschedule_seconds=wait, reschedule_inputs={**inputs, **_state_inputs},
                                        data={"status": "waiting_raid"})
                if fit != effective_level:
                    self.log(jid, "info", f"Missão nível {fit}, para o navio estar livre às {datetime.fromtimestamp(free_at, TARGETED_TZ):%H:%M}")
                    effective_level = fit

            # N-211: a raid of the plan is due soon — no mission that would keep the ship away at that time
            route_at = _to_int(plan.get("route_at"), 0)
            mission_time = _MISSION_DURATIONS.get(effective_level, 0)
            if route_at and now_ts < route_at < now_ts + mission_time + MISSION_BUFFER:
                wait = max(60, route_at - now_ts + 30)
                self.log(jid, "info", f"Plano do mês: roubo marcado às {datetime.fromtimestamp(route_at, TARGETED_TZ):%H:%M}; "
                                      f"sem missão agora para o navio estar livre (volto em {wait // 60} min)")
                self.save_game_client(game_account_id, client)
                return RunnerResult(success=True, reschedule_seconds=wait, reschedule_inputs={**inputs, **_state_inputs},
                                    data={"status": "plan_waiting_raid", "route_at": route_at})

            # c) optional random wait before mission (anti-detection)
            if max_random_wait > 0:
                wait_secs = random.randint(0, max_random_wait)
                if wait_secs > 0:
                    self.log(jid, "info", f"Aguardando {wait_secs}s antes de iniciar (espera aleatória)")
                    time.sleep(wait_secs)

            # d) start the mission
            self.log(jid, "info", f"Iniciando missão pirata nível {effective_level}")
            result = self._start_mission(jid, client, city_id, effective_level, game_account_id)

            if not result.get("success"):
                self.log(
                    jid,
                    "warn",
                    f"Missão pirata não foi confirmada pelo jogo: "
                    f"{result.get('message') or 'mission_not_confirmed'}",
                )
                self.save_game_client(game_account_id, client)
                return RunnerResult(
                    success=False,
                    reschedule_seconds=ERROR_RESCHEDULE,
                    data={"error": result.get("message") or "mission_not_confirmed"},
                )

            # d) compute reschedule from actual time_remaining returned or mission duration
            new_time_remaining = int(result.get("time_remaining") or 0)
            if new_time_remaining > 0:
                wait = new_time_remaining + MISSION_BUFFER
            else:
                wait = _MISSION_DURATIONS.get(effective_level, 1800) + MISSION_BUFFER
                new_time_remaining = max(wait - MISSION_BUFFER, 1)

            _total_missions += 1
            booty = next((m for m in state.get("missions") or [] if isinstance(m, dict) and _to_int(m.get("buildingLevel"), 0) == effective_level), {})
            if booty:                                                # N-476: what the missions of the round bring
                self._tell(jid, game_account_id, "mission", level=effective_level, gold=_to_int(booty.get("gold"), 0), points=_to_int(booty.get("capturePoints"), 0))
            mission_msg = result.get("message") or "ok"
            self.log(
                jid,
                "info",
                f"Missão pirata iniciada (nível {effective_level}). "
                f"Reagendando em {wait}s. Total missões: {_total_missions}.",
            )
            wait = self._until(wait, hunt)

            self.save_game_client(game_account_id, client)
            return RunnerResult(
                success=True,
                reschedule_seconds=wait,
                reschedule_inputs={
                    **_state_inputs,
                    "last_time_remaining": new_time_remaining,
                    "total_missions_started": _total_missions,
                    "total_crew_converted": _total_crew_converted,
                    "captcha_fail_streak": 0,
                },
            )

        except CaptchaRequiredError as exc:
            # The mission flow already asked for fresh captchas and tried to solve
            # them. A captcha solved outside that flow is useless (the answer goes
            # with the capture request), so just back off — longer each time (N-83).
            streak = _to_int(inputs.get("captcha_fail_streak"), 0) + 1
            delay = _captcha_backoff_seconds(streak)
            self.log(
                jid,
                "warn",
                f"Captcha da pirataria não resolvido ({exc}). "
                f"Falha seguida nº {streak}; reagendando em {delay // 60} min.",
            )
            self.save_game_client(game_account_id, client)
            return RunnerResult(
                success=False,
                reschedule_seconds=delay,
                reschedule_inputs={"captcha_fail_streak": streak},
                data={"error": "captcha_unsolved", "captcha_fail_streak": streak},
            )
        except FortressMoved as moved:
            self.save_game_client(game_account_id, client)
            return self._follow_fortress(jid, game_account_id, str(city_id), moved, inputs)
        except FortressUnread as exc:
            times = _to_int(inputs.get("fortress_unread"), 0) + 1
            if times < UNREAD_TIMES:
                self.log(jid, "warn", f"A tela da fortaleza continuou sem os dados ({exc.came}); volto em {UNREAD_RESCHEDULE // 60} min")
            else:
                self.log(jid, "error", f"Missão pirata falhou: {exc}")
            self.save_game_client(game_account_id, client)
            return RunnerResult(success=times < UNREAD_TIMES, reschedule_seconds=UNREAD_RESCHEDULE if times < UNREAD_TIMES else ERROR_RESCHEDULE,
                                reschedule_inputs={"fortress_unread": times}, data={"error": "fortress_unread", "times": times})
        except Exception as exc:
            self.log(jid, "error", f"Missão pirata falhou: {exc}")
            return RunnerResult(
                success=False,
                reschedule_seconds=ERROR_RESCHEDULE,
                **({"reschedule_inputs": {"_hunt_home": _state_inputs["_hunt_home"]}} if _state_inputs.get("_hunt_home") else {}),
                data={"error": str(exc)},
            )


@register_runner(1018)
class CollectPiracyRunner(BaseRunner):
    """Collect loot from completed piracy missions.

    Recurring — reschedules to periodically sweep piracy rewards.

    Inputs:
        city_id — city with the pirate fortress
    """

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid = job["job_id"]
        aid = job["account_id"]
        game_account_id = job.get("game_account_id", "")
        inputs = job.get("inputs") or {}
        if not isinstance(inputs, dict):
            inputs = {}

        city_id = str(inputs.get("city_id") or "").strip()

        self.log(jid, "info", f"Verificando loot pirata para conta {aid}")

        creds = self.resolve_credentials(aid, inputs, game_account_id=game_account_id)
        if not creds:
            self.log(jid, "error", "Credenciais nao encontradas")
            return RunnerResult(
                success=False,
                reschedule_seconds=COLLECT_INTERVAL,
                data={"error": "credentials_missing"},
            )

        try:
            client = self.get_or_login_game_client(jid, aid, game_account_id, creds)

            if city_id:
                state = client.get_piracy_state(city_id)
                capture_points = int(state.get("capture_points") or 0)
                time_remaining = int(state.get("time_remaining") or 0)
                self.log(
                    jid,
                    "info",
                    f"Fortaleza pirata — pontos: {capture_points}, "
                    f"missao ativa: {time_remaining > 0} ({time_remaining}s restantes)",
                )
            else:
                self.log(jid, "info", "city_id nao fornecido — nada a coletar")

            self.save_game_client(game_account_id, client)
            return RunnerResult(success=True, reschedule_seconds=COLLECT_INTERVAL)

        except Exception as exc:
            self.log(jid, "error", f"Coleta pirata falhou: {exc}")
            return RunnerResult(
                success=False,
                reschedule_seconds=COLLECT_INTERVAL,
                data={"error": str(exc)},
            )
