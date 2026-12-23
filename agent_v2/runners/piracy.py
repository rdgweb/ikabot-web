"""
Piracy runners — action 17 (PiracyMissionRunner) and 1018 (CollectPiracyRunner).

Action codes:
    17    piracy_mission   (recurring)
    1018  collect_piracy   (legacy/internal recurring helper)
"""

from __future__ import annotations

import logging
import random
import time
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from core.runner_registry import register_runner
from game_client.exceptions import CaptchaRequiredError
from runners.base import BaseRunner, RunnerResult
from runners.misc import detect_founded_city, fetch_city_payload, fetch_owned_cities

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
_MISSION_CAPTURE_POINTS: dict[int, int] = {
    1: 115,
    3: 276,
    5: 442,
    7: 707,
    9: 1131,
    11: 1810,
    13: 2896,
    15: 4634,
    17: 7414,
}

CAPTCHA_RESCHEDULE = 5 * 60       # 5 min — best-effort captcha handling
CAPTCHA_MAX_RESCHEDULE = 60 * 60  # 1 h — ceiling of the back-off when captchas keep failing
ERROR_RESCHEDULE = 10 * 60        # 10 min — generic error back-off
MISSION_BUFFER = 60               # seconds of extra buffer after mission completes
COLLECT_INTERVAL = 8 * 3600       # 8 h — legacy collect runner interval
TARGETED_RECHECK = 60
# N-211 (22/11): the month's plan founds a temporary colony to reach a target out of the fortress's reach — off for now
PLAN_COLONY = False
TARGETED_ROOM_RETRY = 6 * 3600   # no room for a colony / colonize refused: look again later, missions go on
TARGETED_TZ = ZoneInfo("America/Cuiaba")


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


def _clear_targeted_state(inputs: dict[str, Any]) -> dict[str, Any]:
    """The special cycle's keys emptied (N-218, 23/11: the hub MERGES the rescheduled inputs into the job's, so a key
    left out kept its old value — Totem went back to "wait_abandon" every 30 s and never to its missions)."""
    cleaned = dict(inputs or {})
    for key in list(cleaned.keys()):
        if key.startswith("_targeted_"):
            cleaned[key] = None
    return cleaned


def _server_key(server_id: str) -> str:
    return str(server_id or "").strip().lower()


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
        return _mission_level_for_time(inputs, datetime.now().hour)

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

    def _targeted_cycle_due(self, inputs: dict[str, Any]) -> bool:
        if not _to_bool(inputs.get("enable_targeted_cycle")):
            return False
        interval_days = max(1, _to_int(inputs.get("targeted_interval_days"), 7))
        after_hour = max(0, min(23, _to_int(inputs.get("targeted_after_hour"), 16)))
        now_local = datetime.now(TARGETED_TZ)
        if now_local.hour < after_hour:
            return False
        if _to_int(inputs.get("targeted_retry_after"), 0) > time.time():
            return False
        last_ts = _to_int(inputs.get("last_targeted_cycle_at"), 0)
        if last_ts <= 0:
            return True
        return (time.time() - last_ts) >= interval_days * 86400

    def _colony_room(self, game_account_id: str) -> tuple[int, int] | None:
        """(towns, towns the palace allows) from the hub snapshot; the palace of level N holds N + 1 towns.
        None when the snapshot does not say."""
        try:
            snapshot = self.hub.get_snapshot(game_account_id=game_account_id) or {}
        except Exception:
            return None
        cities = [c for c in (snapshot.get("cities") or []) if isinstance(c, dict)]
        palace = 0
        for city in cities:
            for building in city.get("buildings") or []:
                if isinstance(building, dict) and str(building.get("building") or "") == "palace":
                    palace = max(palace, _to_int(building.get("level"), 0))
        if not cities or not palace:
            return None
        return len(cities), palace + 1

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
            self.log(jid, "info", f"Plano do mês: o assalto direto não saiu ({exc})")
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

    @staticmethod
    def _bonus(points: int, plan: dict[str, Any]) -> int:
        """N-218: the crew strength the capture points held add (the game's total strength has it); 0 unknown."""
        top, full = plan.get("bonus_max") or 0, plan.get("bonus_full") or 0
        if not top or not full:
            return 0
        return top if points >= full else 0             # all or nothing (measured 25/11)

    @staticmethod
    def _conversion_seconds(state: dict[str, Any], crew: int) -> int:
        """How long the game takes to turn that crew into strength (the points leave at once, the crew comes in)."""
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
        if state_inputs is not None:
            state_inputs["last_capture_points"] = after
        # a conversion takes exactly what was asked (the state was read seconds before): anything else is a raid
        if spent <= 0 or abs(spent - asked) > max(2 * factor, asked // 10):
            self.log(jid, "warn", f"Plano do mês: a conversão não entrou — o jogo tem {after} pontos "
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

    def _out_of_reach(self, jid: str, client, route: dict[str, Any], game_account_id: str):
        """The plan's target is out of the fortress's reach: (target_entry, colony_spot) to found a temporary colony
        near it, or None. N-211 (22/11): Rodrigo does not want temporary colonies for now (PLAN_COLONY off): the route
        goes back to the hub as failed and the hub draws someone else."""
        name = route.get("player_name") or route.get("target_name")
        if PLAN_COLONY:
            self.log(jid, "info", f"Plano do mês: {name} fora do alcance da fortaleza; tentando pela colônia temporária")
            return self._planned_pair(jid, client, route, game_account_id)
        self.log(jid, "info", f"Plano do mês: {name} fora do alcance da fortaleza; sem colônia temporária (desligada), "
                              f"o hub escolhe outro")
        self._report_route(jid, str(route.get("route_id") or ""), "failed", "fora do alcance da fortaleza")
        return None

    def _planned_pair(self, jid: str, client, route: dict[str, Any], game_account_id: str):
        """(target_entry, colony_spot) for the plan's route, or None (reported to the hub as failed)."""
        route_id = str(route.get("route_id") or "")
        name = str(route.get("player_name") or route.get("target_name") or "?")
        if self._same_lobby(game_account_id, route):
            self.log(jid, "error", f"SEGURANCA: o plano pediu assalto em {name}, do mesmo lobby; recusado")
            self._report_route(jid, route_id, "failed", "mesmo lobby")
            return None
        target_city_id = str(route.get("target_city_id") or "")
        if not target_city_id:
            self._report_route(jid, route_id, "failed", "sem a cidade da fortaleza do alvo")
            return None
        spot = self._find_colony_spot(client, target_city_id)
        if not spot:
            self.log(jid, "info", f"Plano do mês: sem vaga para colônia perto de {name}")
            self._report_route(jid, route_id, "failed", "sem vaga para a colônia perto do alvo")
            return None
        self.log(jid, "info", f"Plano do mês: pegar os pontos de {name} (semana {route.get('week')}, etapa {route.get('stage')})")
        entry = {"player_name": name, "target_city_id": target_city_id, "target_island_id": str(route.get("target_island_id") or ""),
                 "score": 10 ** 9, "_route_id": route_id, "_route_keep": _to_int(route.get("stage")) == 1}
        return entry, spot

    def _player_marks(self, game_account_id: str) -> tuple[set[str], set[str]]:
        """(possible multi accounts, piracy targets picked by hand), names casefolded; empty when the hub fails."""
        try:
            marks = self.hub.get_player_marks(game_account_id) or {}
        except Exception:
            return set(), set()
        return ({str(n).strip().casefold() for n in marks.get("multi") or []},
                {str(n).strip().casefold() for n in marks.get("pirate_target") or []})

    def _protected_owner_names(self, game_account_id: str, current_player_name: str) -> set[str]:
        protected = {str(current_player_name or "").strip().lower()}
        try:
            config = self.get_agent_config()
        except Exception:
            return {name for name in protected if name}

        target_server = ""
        for account in config.get("accounts") or []:
            for ga in account.get("game_accounts") or []:
                if str(ga.get("id") or "") == str(game_account_id or ""):
                    target_server = _server_key(str(ga.get("server_id") or ""))
                    break
            if target_server:
                break

        for account in config.get("accounts") or []:
            for ga in account.get("game_accounts") or []:
                if target_server and _server_key(str(ga.get("server_id") or "")) != target_server:
                    continue
                name = str(ga.get("name") or ga.get("player_name") or "").strip().lower()
                if name:
                    protected.add(name)
        return {name for name in protected if name}

    def _protected_targets(self, game_account_id: str, current_player_name: str) -> tuple[set[str], set[str]]:
        protected_names = self._protected_owner_names(game_account_id, current_player_name)
        protected_city_ids: set[str] = set()
        try:
            config = self.get_agent_config()
        except Exception:
            return protected_names, protected_city_ids

        target_server = ""
        same_server_ids: list[str] = []
        for account in config.get("accounts") or []:
            for ga in account.get("game_accounts") or []:
                if str(ga.get("id") or "") == str(game_account_id or ""):
                    target_server = _server_key(str(ga.get("server_id") or ""))
                    break
            if target_server:
                break

        for account in config.get("accounts") or []:
            for ga in account.get("game_accounts") or []:
                ga_id = str(ga.get("id") or "").strip()
                if not ga_id:
                    continue
                if target_server and _server_key(str(ga.get("server_id") or "")) != target_server:
                    continue
                same_server_ids.append(ga_id)
                for raw_name in (ga.get("name"), ga.get("player_name")):
                    name = str(raw_name or "").strip().lower()
                    if name:
                        protected_names.add(name)

        for ga_id in same_server_ids:
            try:
                snapshot = self.hub.get_snapshot(game_account_id=ga_id)
            except Exception:
                continue
            if not isinstance(snapshot, dict):
                continue
            base_snapshot = snapshot.get("base_snapshot") or {}
            for raw_name in (
                base_snapshot.get("player_name"),
                base_snapshot.get("name"),
                base_snapshot.get("account_name"),
            ):
                name = str(raw_name or "").strip().lower()
                if name:
                    protected_names.add(name)
            for city in snapshot.get("cities") or []:
                city_id = str(city.get("id") or city.get("city_id") or "").strip()
                if city_id:
                    protected_city_ids.add(city_id)
        return {name for name in protected_names if name}, protected_city_ids

    def _within_active_foundation_limit(self, client, *, limit: int, game_account_id: str = "", piracy_city_id: int | str = 0) -> bool:
        if limit <= 0:
            return True
        snapshot_city_ids: set[int] = set()
        if game_account_id:
            try:
                snap = self.hub.get_snapshot(game_account_id=game_account_id)
                for c in (snap.get("cities") or []):
                    cid = _to_int(c.get("id") or c.get("city_id"), 0)
                    if cid > 0:
                        snapshot_city_ids.add(cid)
            except Exception:
                pass
        own_cities = fetch_owned_cities(client)
        if snapshot_city_ids:
            extra = [c for c in own_cities if _to_int(c.get("id"), 0) > 0 and _to_int(c.get("id"), 0) not in snapshot_city_ids]
            return len(extra) < limit
        # fallback: sem snapshot, conta cidades com pirateFortress excluindo a cidade pirata permanente
        skip_city = str(_to_int(piracy_city_id)) if piracy_city_id else ""
        active_colonies = 0
        for city in own_cities:
            city_id = _to_int(city.get("id"), 0)
            if city_id <= 0 or (skip_city and str(city_id) == skip_city):
                continue
            try:
                payload = fetch_city_payload(client, city_id)
            except Exception:
                continue
            if bool(payload.get("isCapital")):
                continue
            if len(payload.get("position") or []) > 17:
                pos17 = (payload.get("position") or [])[17] or {}
                if str(pos17.get("building") or "") == "pirateFortress":
                    active_colonies += 1
        return active_colonies < limit

    def _read_player_scores(self, client, city_id: str) -> tuple[str, dict[str, int]]:
        payload = fetch_city_payload(client, city_id)
        owner_id = str(payload.get("ownerId") or payload.get("owner_id") or "").strip()
        island = client.fetch_island_by_city_id(city_id)
        score = island.get("avatar_scores", {}).get(owner_id) or {}
        return owner_id, {
            "total_score": _to_int(score.get("building_score")) + _to_int(score.get("research_score")) + _to_int(score.get("army_score")),
            "general_score": _to_int(score.get("army_score")),
        }

    def _target_scores_for_entry(self, client, entry: dict[str, Any]) -> tuple[dict[str, Any], dict[str, int]]:
        island = client.fetch_island_by_city_id(entry.get("target_city_id") or "")
        target_city = next(
            (
                city for city in (island.get("cities") or [])
                if str(city.get("id") or "") == str(entry.get("target_city_id") or "")
            ),
            None,
        )
        if not target_city:
            raise RuntimeError("target_city_not_found")
        owner_id = str(target_city.get("owner_id") or "").strip()
        score = island.get("avatar_scores", {}).get(owner_id) or {}
        return target_city, {
            "total_score": _to_int(score.get("building_score")) + _to_int(score.get("research_score")) + _to_int(score.get("army_score")),
            "general_score": _to_int(score.get("army_score")),
        }

    def _choose_targeted_entry_with_spot(
        self,
        jid: str,
        client,
        *,
        city_id: str,
        game_account_id: str,
        highscore_state: dict[str, Any],
        inputs: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """Return (target_entry, colony_spot) for the first valid candidate that has a free slot."""
        entries = list(highscore_state.get("piracy_highscore_entries") or [])
        self_entry = highscore_state.get("piracy_highscore_self") or {}
        self_avatar_id = str(highscore_state.get("piracy_highscore_avatar_id") or "")
        self_place = _to_int(self_entry.get("place"), 0)
        max_gap = max(1, _to_int(inputs.get("target_max_score_gap"), 5))
        require_lower_total = _to_bool(inputs.get("target_require_lower_total_score"))
        require_lower_general = _to_bool(inputs.get("target_require_lower_general_score"))
        protected_names, protected_city_ids = self._protected_targets(
            game_account_id,
            str(client.account_info.get("player_name") or ""),
        )
        # N-174/N-175: players marked in the hub — picked by hand come first, possible multi accounts never
        multi, picked = self._player_marks(game_account_id)
        only_picked = _to_bool(inputs.get("targeted_only_marked"))

        own_owner_id, own_scores = self._read_player_scores(client, city_id)
        candidates: list[tuple[int, int, int, dict[str, Any]]] = []
        for entry in entries:
            avatar_id = str(entry.get("avatar_id") or "")
            target_city_id = str(entry.get("target_city_id") or "")
            if not target_city_id or target_city_id == city_id or (self_avatar_id and avatar_id == self_avatar_id):
                continue
            if target_city_id in protected_city_ids:
                self.log(jid, "info", f"Alvo {entry.get('player_name')} é uma conta sua; pulando")
                continue
            player = str(entry.get("player_name") or "").strip().casefold()
            if player in multi:
                self.log(jid, "info", f"Alvo {entry.get('player_name')} marcado como possível multi conta; pulando")
                continue
            is_picked = player in picked
            if only_picked and not is_picked:
                continue
            place_gap = abs(_to_int(entry.get("place")) - self_place) if self_place > 0 else 0
            if self_place > 0 and place_gap > max_gap and not is_picked:
                continue
            try:
                target_city, target_scores = self._target_scores_for_entry(client, entry)
            except Exception:
                continue
            owner_name = str(target_city.get("owner_name") or "").strip().lower()
            if owner_name and owner_name in protected_names:
                self.log(jid, "info", f"Alvo {entry.get('player_name')} é uma conta sua; pulando")
                continue
            if owner_name and owner_name.casefold() in multi:
                continue
            if str(target_city.get("state") or "").strip().lower() == "umod":
                self.log(jid, "info", f"Alvo {entry.get('player_name')} em ferias; pulando")
                continue
            actions = target_city.get("actions") or {}
            if isinstance(actions, dict):
                raid_available = _to_int(actions.get("piracy_raid"), 0) > 0
            else:
                raid_available = "piracy_raid" in actions
            if not raid_available:
                continue
            if require_lower_total and target_scores["total_score"] >= own_scores["total_score"]:
                self.log(jid, "info", f"Alvo {entry.get('player_name')} tem pontos gerais maiores (total); pulando")
                continue
            if require_lower_general and target_scores["general_score"] >= own_scores["general_score"]:
                self.log(jid, "info", f"Alvo {entry.get('player_name')} tem mais pontos de generais; pulando")
                continue
            weight = abs(_to_int(entry.get("score")) - _to_int(self_entry.get("score")))
            enriched = {
                **entry,
                "target_owner_id": str(target_city.get("owner_id") or ""),
                "target_owner_name": str(target_city.get("owner_name") or ""),
                "target_total_score": target_scores["total_score"],
                "target_general_score": target_scores["general_score"],
                "own_total_score": own_scores["total_score"],
                "own_general_score": own_scores["general_score"],
                "own_owner_id": own_owner_id,
                "place_gap": place_gap,
            }
            candidates.append((0 if is_picked else 1, place_gap, weight, enriched))

        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], item[1], item[2], str(item[3].get("player_name") or "")))
        for _, _, _, enriched in candidates:
            spot = self._find_colony_spot(client, str(enriched.get("target_city_id") or ""))
            if spot:
                self.log(jid, "info",
                         f"Alvo escolhido: {enriched.get('player_name')} (lugar {enriched.get('place')}, "
                         f"{enriched.get('score')} pts no ranking; pontos gerais {enriched['target_total_score']:,} contra "
                         f"{enriched['own_total_score']:,} seus; generais {enriched['target_general_score']:,} contra "
                         f"{enriched['own_general_score']:,}); colônia na ilha {spot.get('island_id')} pos {spot.get('position')}"
                         .replace(",", "."))
                return enriched, spot
            self.log(jid, "info", f"Sem slot livre para alvo {enriched.get('player_name')}; tentando proximo candidato")
        return None

    def _targeted_convert_capture_points(
        self,
        jid: str,
        client,
        *,
        city_id: int,
        inputs: dict[str, Any],
    ) -> None:
        state = client.get_piracy_state(str(city_id))
        capture_points = _to_int(state.get("capture_points"), 0)
        if capture_points <= 0:
            return
        convert_mode = str(inputs.get("targeted_convert_mode") or "all").strip().lower()
        if convert_mode == "never":
            self.log(jid, "info", f"Ciclo especial: mantendo {capture_points} pontos sem converter antes do abandono")
            return
        if convert_mode == "percent":
            percent = max(1, min(100, _to_int(inputs.get("targeted_convert_percent"), 100)))
            points_to_convert = int(capture_points * percent / 100)
        else:
            points_to_convert = capture_points
        conversion_factor = max(1, _to_int(state.get("conversion_factor"), 10))
        crew_to_create = points_to_convert // conversion_factor
        if crew_to_create <= 0:
            return
        client.convert_piracy_points(str(city_id), crew_to_create)
        self.log(
            jid,
            "info",
            f"Ciclo especial: convertidos {points_to_convert} pontos em {crew_to_create} de tripulação antes do abandono",
        )

    def _targeted_eta_viable(
        self,
        *,
        preview: dict[str, Any],
        target_entry: dict[str, Any],
        inputs: dict[str, Any],
    ) -> tuple[bool, str]:
        colony_eta = _to_int(preview.get("loading_time_seconds")) + _to_int(preview.get("travel_time_seconds"))
        max_travel_hours = _to_int(inputs.get("targeted_max_travel_hours"), 12)
        if max_travel_hours > 0 and colony_eta > max_travel_hours * 3600:
            return False, f"Viagem muito longa ({colony_eta / 3600:.1f}h > {max_travel_hours}h max)"
        if not _to_bool(inputs.get("target_require_eta_efficiency", True)):
            return True, ""
        compare_level = _to_int(inputs.get("targeted_compare_mission_level"), 17)
        if compare_level not in _MISSION_DURATIONS:
            compare_level = 17
        mission_duration = _MISSION_DURATIONS.get(compare_level, _MISSION_DURATIONS[17])
        mission_capture = _MISSION_CAPTURE_POINTS.get(compare_level, _MISSION_CAPTURE_POINTS[17])
        target_score = _to_int(target_entry.get("score"))
        if colony_eta <= mission_duration:
            return True, ""
        if target_score > mission_capture:
            return True, ""
        return False, (
            f"ETA da colonia ({colony_eta}s) pior que missao nv {compare_level} "
            f"({mission_duration}s / {mission_capture} pts) para alvo {target_score}"
        )

    def _start_mission_if_idle(self, jid: str, client, city_id: str, state: dict, inputs: dict) -> int:
        """Start piracy mission on main city if ship is idle during a targeted cycle phase.

        Returns seconds until mission completes, or 0 if ship is already traveling or failed.
        """
        time_remaining = _to_int(state.get("time_remaining"), 0)
        if time_remaining > 0:
            return time_remaining
        schedule_by_time = _to_bool(inputs.get("schedule_by_time"))
        level = _mission_level_for_time(inputs, datetime.now().hour) if schedule_by_time else _to_int(inputs.get("mission_level"), 7)
        fortress_level = _to_int(state.get("fortress_level"), 1)
        available = sorted((lvl for lvl in _MISSION_DURATIONS if lvl <= fortress_level), reverse=True)
        effective_level = min(level, available[0] if available else 1)
        if schedule_by_time:
            fit = _fitting_level(effective_level, fortress_level, _seconds_to_switch(inputs, datetime.now()))
            if fit is None:
                return 0                                 # N-224: nothing ends before the period switch
            effective_level = fit
        try:
            result = client.start_piracy_mission(city_id, effective_level)
            new_remaining = _to_int(result.get("time_remaining"), _MISSION_DURATIONS.get(effective_level, 1800))
            self.log(jid, "info", f"Missao pirata iniciada (nivel {effective_level}) durante ciclo especial; retorna em {new_remaining}s")
            return new_remaining
        except Exception as exc:
            self.log(jid, "warn", f"Falha ao iniciar missao pirata durante ciclo especial: {exc}")
            return 0

    def _find_colony_spot(self, client, target_city_id: str) -> dict[str, Any] | None:
        target_island = client.fetch_island_by_city_id(target_city_id)
        islands_to_check = [target_island]
        try:
            x = _to_int(target_island.get("x"))
            y = _to_int(target_island.get("y"))
            nearby = client.fetch_island_area(max(0, x - 1), max(0, y - 1), x + 1, y + 1)
            for item in nearby:
                island_id = str(item.get("island_id") or "")
                if not island_id or island_id == str(target_island.get("island_id") or ""):
                    continue
                islands_to_check.append(client.fetch_island_by_id(island_id))
        except Exception:
            pass

        for island in islands_to_check:
            for slot in island.get("cities") or []:
                if str(slot.get("type") or "").strip() not in {"empty", "buildplace"}:
                    continue
                position = _to_int(slot.get("position"))
                if position <= 0 or position == 17:
                    continue
                return {
                    "island_id": str(island.get("island_id") or ""),
                    "island_name": str(island.get("name") or ""),
                    "coord_x": _to_int(island.get("x")),
                    "coord_y": _to_int(island.get("y")),
                    "position": position,
                    "adjacent": str(island.get("island_id") or "") != str(target_island.get("island_id") or ""),
                }
        return None

    def _pirate_fortress_ready(self, client, city_id: int | str) -> tuple[bool, int]:
        payload = fetch_city_payload(client, city_id)
        positions = list(payload.get("position") or [])
        if len(positions) > 17:
            fortress = positions[17] or {}
            if str(fortress.get("building") or "") == "pirateFortress":
                if _to_int(payload.get("underConstruction"), -1) == 17:
                    return False, max(0, _to_int(payload.get("endUpgradeTime")) - int(time.time()))
                return True, 0
        under_construction = _to_int(payload.get("underConstruction"), -1)
        if under_construction == 17:
            return False, max(0, _to_int(payload.get("endUpgradeTime")) - int(time.time()))
        return False, 0

    @staticmethod
    def _colony_gone(client, city_id: int) -> bool:
        """True only when the game's town list was read and the temporary colony is not in it."""
        try:
            owned = fetch_owned_cities(client)
        except Exception:
            return False
        return bool(owned) and not any(_to_int(item.get("id")) == city_id for item in owned)

    def _abandon_temp_colony(self, jid: str, client, game_account_id: str, city_id: int) -> RunnerResult | None:
        if city_id <= 0:
            self.log(jid, "error", f"SEGURANCA: tentativa de abandonar city_id invalido ({city_id}) bloqueada")
            return RunnerResult(success=False, data={"error": "abandon_invalid_city_id", "city_id": city_id})
        try:
            client.abandon_colony(city_id, game_account_id=game_account_id)
        except Exception as exc:
            self.log(jid, "warn", f"Abandono da colonia falhou por enquanto: {exc}")
            return RunnerResult(
                success=True,
                reschedule_seconds=TARGETED_RECHECK,
                data={"status": "abandon_retry", "city_id": city_id},
            )

        remaining = fetch_owned_cities(client)
        if any(_to_int(item.get("id")) == city_id for item in remaining):
            self.log(jid, "info", "Pedido de abandono enviado; cidade ainda visivel, aguardando confirmacao")
            return RunnerResult(
                success=True,
                reschedule_seconds=TARGETED_RECHECK,
                data={"status": "abandon_pending", "city_id": city_id},
            )
        return None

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

        try:
            client = self.get_or_login_game_client(jid, aid, game_account_id, creds)

            # Step 1: get current piracy state
            self.log(jid, "info", f"Lendo estado da fortaleza pirata na cidade {city_id}")
            state = client.get_piracy_state(city_id)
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

            targeted_phase = str(inputs.get("_targeted_phase") or "").strip().lower()
            if targeted_phase:
                target_city_id = str(inputs.get("_targeted_target_city_id") or "").strip()
                target_island_id = str(inputs.get("_targeted_target_island_id") or "").strip()
                colony_island_id = str(inputs.get("_targeted_colony_island_id") or "").strip()
                colony_position = _to_int(inputs.get("_targeted_colony_position"), 0)
                temp_city_id = _to_int(inputs.get("_targeted_temp_city_id"), 0)

                if targeted_phase == "wait_colony":
                    founded_city = detect_founded_city(
                        client,
                        known_city_ids=list(inputs.get("_targeted_known_city_ids") or []),
                        island_id=colony_island_id,
                        position=colony_position,
                        owner_name=str(client.account_info.get("player_name") or ""),
                    )
                    if not founded_city:
                        self.log(jid, "info", "Aguardando a fundacao da colonia temporaria")
                        mission_remaining = self._start_mission_if_idle(jid, client, city_id, state, inputs)
                        recheck = min(mission_remaining + MISSION_BUFFER, 15 * 60) if mission_remaining > 0 else 15 * 60
                        self.save_game_client(game_account_id, client)
                        return RunnerResult(
                            success=True,
                            reschedule_seconds=recheck,
                            reschedule_inputs={**inputs, **_state_inputs},
                            data={"status": "waiting_temp_colony"},
                        )
                    temp_city_id = _to_int(founded_city.get("id"), 0)
                    inputs = {
                        **inputs,
                        "_targeted_phase": "wait_fortress",
                        "_targeted_temp_city_id": temp_city_id,
                    }
                    self.log(jid, "info", f"Colonia temporaria detectada: {founded_city.get('name') or temp_city_id} ({temp_city_id})")
                    targeted_phase = "wait_fortress"

                if targeted_phase == "wait_fortress":
                    if temp_city_id <= 0:
                        self.log(jid, "warn", "Cidade temporaria ausente; limpando ciclo especial")
                        return RunnerResult(
                            success=True,
                            reschedule_seconds=30,
                            reschedule_inputs={**_clear_targeted_state(inputs), **_state_inputs},
                        )

                    fortress_ready, wait_left = self._pirate_fortress_ready(client, temp_city_id)
                    if not fortress_ready:
                        if wait_left <= 0:
                            self.log(jid, "info", f"Construindo fortaleza pirata na colonia {temp_city_id}")
                            client.build(city_id=temp_city_id, building_type="pirateFortress", position=17)
                            wait_left = TARGETED_RECHECK
                        else:
                            self.log(jid, "info", f"Fortaleza pirata em construcao na colonia {temp_city_id}; faltam {wait_left}s")
                        mission_remaining = self._start_mission_if_idle(jid, client, city_id, state, inputs)
                        fortress_wait = min(wait_left + MISSION_BUFFER, 3600)
                        recheck = min(mission_remaining + MISSION_BUFFER, fortress_wait) if mission_remaining > 0 else fortress_wait
                        self.save_game_client(game_account_id, client)
                        return RunnerResult(
                            success=True,
                            reschedule_seconds=max(recheck, TARGETED_RECHECK),
                            reschedule_inputs={**inputs, **_state_inputs, "_targeted_phase": "wait_fortress"},
                            data={"status": "waiting_pirate_fortress", "temp_city_id": temp_city_id},
                        )

                    self.log(jid, "info", f"Fortaleza pronta na colonia {temp_city_id}; executando raid em {target_city_id}")
                    blocked = self.interaction_gate(jid, game_account_id, city_id=target_city_id, attack=True)
                    if blocked:
                        self.save_game_client(game_account_id, client)
                        return RunnerResult(success=True, reschedule_seconds=blocked["wait_seconds"],
                                            reschedule_inputs={**inputs, **_state_inputs},
                                            data={"status": "targeted_interaction_wait", "temp_city_id": temp_city_id})
                    try:
                        raid = client.start_piracy_raid(
                            source_city_id=temp_city_id,
                            destination_city_id=target_city_id,
                            destination_island_id=target_island_id,
                        )
                    except Exception as exc:
                        if not self.is_ip_sharing_refusal(exc):
                            raise
                        wait = self.interaction_refused(jid, game_account_id, str(exc), city_id=target_city_id)
                        self.save_game_client(game_account_id, client)
                        return RunnerResult(success=True, reschedule_seconds=wait, reschedule_inputs={**inputs, **_state_inputs},
                                            data={"status": "targeted_interaction_wait", "temp_city_id": temp_city_id})
                    self.interaction_sent(jid, game_account_id, "piracy", city_id=target_city_id,
                                          until_ts=int(time.time()) + _to_int(raid.get("time_remaining"), 0) + 600
                                          if _to_int(raid.get("time_remaining"), 0) else None)
                    raid_wait = max(TARGETED_RECHECK, _to_int(raid.get("time_remaining"), 0) + MISSION_BUFFER)
                    self._report_route(jid, str(inputs.get("_targeted_route_id") or ""), "sent", f"assalto saiu da colônia {temp_city_id}",
                                       seconds=_to_int(raid.get("time_remaining"), 0) // 2)
                    self.save_game_client(game_account_id, client)
                    return RunnerResult(
                        success=True,
                        reschedule_seconds=raid_wait,
                        reschedule_inputs={
                            **inputs,
                            **_state_inputs,
                            "_targeted_phase": "wait_abandon",
                            "_targeted_temp_city_id": temp_city_id,
                        },
                        data={"status": "targeted_raid_started", "temp_city_id": temp_city_id, "raid": raid},
                    )

                if targeted_phase == "wait_abandon":
                    if temp_city_id <= 0:
                        return RunnerResult(
                            success=True,
                            reschedule_seconds=30,
                            reschedule_inputs={**_clear_targeted_state(inputs), **_state_inputs, "last_targeted_cycle_at": int(time.time())},
                            data={"status": "targeted_cycle_complete"},
                        )
                    try:
                        temp_state = client.get_piracy_state(str(temp_city_id))
                        temp_remaining = _to_int(temp_state.get("time_remaining"), 0)
                    except Exception:
                        temp_remaining = 0
                    if temp_remaining > 0:
                        self.log(jid, "info", f"Assalto em andamento na colonia {temp_city_id}; abandono depois de {temp_remaining}s")
                        mission_remaining = self._start_mission_if_idle(jid, client, city_id, state, inputs)
                        recheck = min(mission_remaining + MISSION_BUFFER, temp_remaining + MISSION_BUFFER) if mission_remaining > 0 else temp_remaining + MISSION_BUFFER
                        self.save_game_client(game_account_id, client)
                        return RunnerResult(
                            success=True,
                            reschedule_seconds=recheck,
                            reschedule_inputs={**inputs, **_state_inputs, "_targeted_phase": "wait_abandon"},
                            data={"status": "waiting_assault_end", "temp_city_id": temp_city_id},
                        )
                    # N-211 (22/11): the colony may be gone already (abandoned by hand): asking the game to abandon a
                    # town that is not there failed every minute ("form not found") and kept the job from its missions
                    if self._colony_gone(client, temp_city_id):
                        self.log(jid, "info", f"Colonia temporaria {temp_city_id} ja nao e da conta; ciclo especial concluido")
                        self._report_route(jid, str(inputs.get("_targeted_route_id") or ""), "done", "colônia já abandonada")
                        cleaned = _clear_targeted_state(inputs)
                        cleaned["last_targeted_cycle_at"] = int(time.time())
                        self.save_game_client(game_account_id, client)
                        return RunnerResult(
                            success=True,
                            reschedule_seconds=30,
                            reschedule_inputs={**cleaned, **_state_inputs},
                            data={"status": "targeted_cycle_complete", "temp_city_id": temp_city_id},
                        )
                    known_ids_set = {_to_int(x) for x in (inputs.get("_targeted_known_city_ids") or [])}
                    if known_ids_set and temp_city_id in known_ids_set:
                        self.log(jid, "error", f"SEGURANCA: temp_city_id {temp_city_id} esta nos IDs originais — abandono bloqueado para proteger cidades permanentes")
                        return RunnerResult(
                            success=False,
                            data={"error": "abandon_safety_blocked", "temp_city_id": temp_city_id, "known_ids": list(known_ids_set)},
                        )
                    try:
                        keep = _to_bool(inputs.get("_targeted_route_keep"))
                        self._targeted_convert_capture_points(
                            jid, client, city_id=temp_city_id,
                            inputs={**inputs, "targeted_convert_mode": "never"} if keep else inputs)
                    except Exception as exc:
                        self.log(jid, "warn", f"Falha ao converter pontos do ciclo especial antes do abandono: {exc}")
                    abandon_pending = self._abandon_temp_colony(jid, client, game_account_id, temp_city_id)
                    if abandon_pending is not None:
                        self.save_game_client(game_account_id, client)
                        return RunnerResult(
                            success=abandon_pending.success,
                            reschedule_seconds=abandon_pending.reschedule_seconds,
                            reschedule_inputs={**inputs, **_state_inputs, "_targeted_phase": "wait_abandon"},
                            data=abandon_pending.data,
                        )
                    self.log(jid, "info", f"Colonia temporaria {temp_city_id} abandonada; ciclo especial concluido")
                    self._report_route(jid, str(inputs.get("_targeted_route_id") or ""), "done", "assalto feito e colônia abandonada")
                    cleaned = _clear_targeted_state(inputs)
                    cleaned["last_targeted_cycle_at"] = int(time.time())
                    self.save_game_client(game_account_id, client)
                    return RunnerResult(
                        success=True,
                        reschedule_seconds=30,
                        reschedule_inputs={**cleaned, **_state_inputs},
                        data={"status": "targeted_cycle_complete", "temp_city_id": temp_city_id},
                    )

            # Step 2: mission already active — wait for it
            if time_remaining > 0:
                wait = time_remaining + MISSION_BUFFER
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
            planned_pair = None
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
                raid = self._direct_raid(jid, client, city_id, route)
                if raid is not None and raid.get("ip_sharing_refused"):
                    wait = self.interaction_refused(jid, game_account_id, raid.get("message", ""),
                                                    city_id=str(route.get("target_city_id") or ""))
                    self.save_game_client(game_account_id, client)
                    return RunnerResult(success=True, reschedule_seconds=wait, reschedule_inputs={**inputs, **_state_inputs},
                                        data={"status": "plan_interaction_wait", "route": str(route.get("route_id") or "")})
                if raid is not None:
                    self.interaction_sent(jid, game_account_id, "piracy", city_id=str(route.get("target_city_id") or ""),
                                          until_ts=int(time.time()) + _to_int(raid.get("time_remaining"), 0) + 600
                                          if _to_int(raid.get("time_remaining"), 0) else None)
                    route_id = str(route.get("route_id") or "")
                    # N-263: the ship lands about halfway through the time it takes to come back
                    self._report_route(jid, route_id, "sent", "assalto direto da fortaleza",
                                       seconds=_to_int(raid.get("time_remaining"), 0) // 2)
                    self.log(jid, "info", f"Plano do mês: assalto em {route.get('player_name') or route.get('target_name') or '?'} saiu da fortaleza")
                    self.save_game_client(game_account_id, client)
                    wait = max(TARGETED_RECHECK, _to_int(raid.get("time_remaining"), 0) + MISSION_BUFFER)
                    return RunnerResult(
                        success=True,
                        reschedule_seconds=wait,
                        reschedule_inputs={**inputs, **_state_inputs, "_plan_route_id": route_id, "_plan_points_before": capture_points},
                        data={"status": "plan_raid_sent", "route": route_id},
                    )
                planned_pair = self._out_of_reach(jid, client, route, game_account_id)
            room = self._colony_room(game_account_id) if (planned_pair or self._targeted_cycle_due(inputs)) else None
            if room and room[0] >= room[1]:
                # no free town slot: the game has no colonize form; the special cycle waits and the missions go on
                self.log(jid, "info", f"Ciclo especial adiado: a conta tem {room[0]} cidades e o palácio permite "
                                      f"{room[1]}; sem vaga para a colônia. Sigo com as missões.")
                inputs = {**inputs, "targeted_retry_after": int(time.time()) + TARGETED_ROOM_RETRY}
                if planned_pair:
                    self._report_route(jid, planned_pair[0]["_route_id"], "failed", "sem vaga de cidade (palácio)")
                    planned_pair = None
            if planned_pair or self._targeted_cycle_due(inputs):
                result_pair = planned_pair or self._choose_targeted_entry_with_spot(
                    jid,
                    client,
                    city_id=city_id,
                    game_account_id=game_account_id,
                    highscore_state=highscore_state,
                    inputs=inputs,
                )
                if result_pair:
                    target_entry, colony_spot = result_pair
                else:
                    target_entry, colony_spot = None, None
                if target_entry and colony_spot:
                    # ── Fase: aguardar check_status antes de colonizar ──
                    pending_cs_id = str(inputs.get("_targeted_pending_check_status_id") or "").strip()
                    if pending_cs_id:
                        try:
                            cs_info = self.hub.get_job_info(pending_cs_id)
                        except Exception:
                            cs_info = {}
                        if not cs_info.get("finished"):
                            self.log(jid, "info", f"Aguardando check_status {pending_cs_id} concluir antes de colonizar")
                            self.save_game_client(game_account_id, client)
                            return RunnerResult(
                                success=True,
                                reschedule_seconds=60,
                                reschedule_inputs={**inputs, **_state_inputs},
                                data={"status": "waiting_check_status", "check_status_job_id": pending_cs_id},
                            )
                        inputs = {**inputs, "_targeted_pending_check_status_id": ""}
                    else:
                        spawned = self.ensure_status_refresh(
                            jid,
                            game_account_id=game_account_id,
                            message="Check status solicitado para atualizar snapshot antes de colonizar",
                        )
                        cs_id = str(spawned.get("new_job_id") or "").strip()
                        self.log(jid, "info", f"Disparando check_status {cs_id} para atualizar snapshot antes de colonizar")
                        self.save_game_client(game_account_id, client)
                        return RunnerResult(
                            success=True,
                            reschedule_seconds=60,
                            reschedule_inputs={**inputs, **_state_inputs, "_targeted_pending_check_status_id": cs_id},
                            data={"status": "waiting_check_status", "check_status_job_id": cs_id},
                        )
                    # ── Check_status concluído — snapshot fresco ──
                    # Revalida alvo: dump fresco da ilha do alvo confirma que não entrou em férias
                    try:
                        fresh_target_island = client.fetch_island_by_city_id(str(target_entry.get("target_city_id") or ""))
                        fresh_target_city = next(
                            (c for c in (fresh_target_island.get("cities") or [])
                             if str(c.get("id") or "") == str(target_entry.get("target_city_id") or "")),
                            None,
                        )
                        if fresh_target_city and str(fresh_target_city.get("state") or "").strip().lower() == "umod":
                            self.log(jid, "info", f"Alvo {target_entry.get('player_name')} entrou em ferias; abortando ciclo especial")
                            self._report_route(jid, str(target_entry.get("_route_id") or ""), "failed", "alvo em férias")
                            self.save_game_client(game_account_id, client)
                            return RunnerResult(
                                success=True,
                                reschedule_seconds=30 * 60,
                                reschedule_inputs={**inputs, **_state_inputs},
                                data={"status": "targeted_aborted_vacation", "target": target_entry},
                            )
                        # Revalida slot na ilha de destino (colônia)
                        fresh_colony_island = client.fetch_island_by_id(colony_spot["island_id"])
                        slot_still_free = any(
                            c.get("type") == "empty" and _to_int(c.get("position")) == int(colony_spot["position"])
                            for c in (fresh_colony_island.get("cities") or [])
                        )
                        if not slot_still_free:
                            self.log(jid, "warn", f"Slot pos {colony_spot['position']} na ilha {colony_spot['island_id']} foi ocupado; buscando novo slot")
                            new_spot = self._find_colony_spot(client, str(target_entry.get("target_city_id") or ""))
                            if new_spot:
                                colony_spot = new_spot
                                self.log(jid, "info", f"Novo slot encontrado: ilha {new_spot['island_id']} pos {new_spot['position']}")
                            else:
                                self.log(jid, "warn", "Nenhum slot disponivel nas ilhas proximas; adiando ciclo especial")
                                self._report_route(jid, str(target_entry.get("_route_id") or ""), "failed", "vaga da colônia ocupada")
                                self.save_game_client(game_account_id, client)
                                return RunnerResult(
                                    success=True,
                                    reschedule_seconds=30 * 60,
                                    reschedule_inputs={**inputs, **_state_inputs},
                                    data={"status": "targeted_aborted_slot_taken", "colony_spot": colony_spot},
                                )
                    except Exception as exc:
                        self.log(jid, "warn", f"Falha ao revalidar ilha antes de colonizar: {exc}; prosseguindo mesmo assim")
                    max_foundations = max(1, _to_int(inputs.get("targeted_max_active_foundations"), 1))
                    if not self._within_active_foundation_limit(client, limit=max_foundations, game_account_id=game_account_id, piracy_city_id=city_id):
                        self.log(jid, "info", f"Limite ativo de colonias temporarias atingido ({max_foundations}); adiando ciclo especial")
                        self._report_route(jid, str(target_entry.get("_route_id") or ""), "failed", "limite de colônias temporárias")
                        self.save_game_client(game_account_id, client)
                        return RunnerResult(
                            success=True,
                            reschedule_seconds=30 * 60,
                            reschedule_inputs={**inputs, **_state_inputs},
                            data={"status": "targeted_foundation_limit_reached", "limit": max_foundations},
                        )
                    try:
                        preview = client.get_colonization_preview(
                            source_city_id=city_id,
                            island_id=colony_spot["island_id"],
                            position=int(colony_spot["position"]),
                        )
                    except Exception as exc:  # noqa: BLE001 - the game refused the colony: missions must go on
                        if self.is_network_error(exc):
                            raise
                        preview = None
                        self.log(jid, "warn", f"Ciclo especial adiado: o jogo não abriu a colonização ({exc}). "
                                              f"Tento de novo em {TARGETED_ROOM_RETRY // 3600} h; sigo com as missões.")
                        inputs = {**inputs, "targeted_retry_after": int(time.time()) + TARGETED_ROOM_RETRY}
                        self._report_route(jid, str(target_entry.get("_route_id") or ""), "failed", "o jogo não abriu a colonização")
                    if preview is not None:
                        eta_ok, eta_reason = self._targeted_eta_viable(
                            preview=preview,
                            target_entry=target_entry,
                            inputs=inputs,
                        )
                        if not eta_ok:
                            self.log(jid, "info", f"Ciclo especial ignorado: {eta_reason}. Sigo com as missões.")
                            self._report_route(jid, str(target_entry.get("_route_id") or ""), "failed", eta_reason)
                            inputs = {**inputs, "targeted_retry_after": int(time.time()) + TARGETED_ROOM_RETRY}
                        else:
                            known_city_ids = [item["id"] for item in fetch_owned_cities(client)]
                            result = client.start_colonization(
                                source_city_id=city_id,
                                island_id=colony_spot["island_id"],
                                position=int(colony_spot["position"]),
                                resources={
                                    "wood": 2250,
                                    "marble": 2500,
                                },
                            )
                            wait_seconds = (
                                _to_int(preview.get("loading_time_seconds"))
                                + _to_int(preview.get("travel_time_seconds"))
                                + MISSION_BUFFER
                            )
                            self.log(
                                jid,
                                "info",
                                f"Ciclo especial iniciado contra {target_entry.get('player_name')} "
                                f"(cidade {target_entry.get('target_city_id')}) | colonia em {colony_spot['coord_x']}:{colony_spot['coord_y']} "
                                f"pos {colony_spot['position']} | chegada {preview.get('arrival_at_text') or '-'}",
                            )
                            self.save_game_client(game_account_id, client)
                            return RunnerResult(
                                success=True,
                                reschedule_seconds=max(wait_seconds, TARGETED_RECHECK),
                                reschedule_inputs={
                                    **inputs,
                                    **_state_inputs,
                                    "_targeted_phase": "wait_colony",
                                    "_targeted_target_city_id": str(target_entry.get("target_city_id") or ""),
                                    "_targeted_target_island_id": str(target_entry.get("target_island_id") or ""),
                                    "_targeted_colony_island_id": str(colony_spot["island_id"]),
                                    "_targeted_colony_position": int(colony_spot["position"]),
                                    "_targeted_known_city_ids": known_city_ids,
                                    "_targeted_target_player_name": str(target_entry.get("player_name") or ""),
                                    "_targeted_route_id": str(target_entry.get("_route_id") or ""),
                                    "_targeted_route_keep": bool(target_entry.get("_route_keep")),
                                    "_targeted_colonization_feedback": result.get("feedback") or [],
                                    "_targeted_colonization_arrival_at_text": preview.get("arrival_at_text") or "",
                                },
                                data={
                                    "status": "targeted_cycle_started",
                                    "target": target_entry,
                                    "colony_spot": colony_spot,
                                    "colonization": result,
                                },
                            )
                else:
                    self.log(jid, "info", "Nenhum alvo elegivel com slot livre no ranking pirata nesta rodada especial")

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

            _total_crew_converted = int(inputs.get("total_crew_converted") or 0)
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
                left = _seconds_to_switch(inputs, datetime.now())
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
            result = client.start_piracy_mission(
                city_id,
                effective_level,
                game_account_id=game_account_id,
            )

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
            mission_msg = result.get("message") or "ok"
            self.log(
                jid,
                "info",
                f"Missão pirata iniciada (nível {effective_level}). "
                f"Reagendando em {wait}s. Total missões: {_total_missions}.",
            )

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
                    "targeted_retry_after": _to_int(inputs.get("targeted_retry_after"), 0),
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
        except Exception as exc:
            self.log(jid, "error", f"Missão pirata falhou: {exc}")
            return RunnerResult(
                success=False,
                reschedule_seconds=ERROR_RESCHEDULE,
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
