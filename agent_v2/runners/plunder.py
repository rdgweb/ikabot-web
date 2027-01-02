"""
Runner de Saque de Cidade (ac=1008) — RaidCityRunner.

Máquina de estados baseada em polling do Military Advisor:

  Phase "send":
    1. Auto-selecionar cidade de origem se não especificada
    2. Enviar blockade (se configurado) + plunder terrestre
    3. Parsear ETA de chegada do scatteredUnitsSidebar
    4. Reagendar para ETA + buffer (fase "check_battle")

  Phase "check_battle":
    5. Fetch militaryAdvisor → has_active_battle?
    6. Se sim → reagendar +15min (ciclo de batalha)
    7. Se não → batalha resolvida → buscar relatório de combate
    8. Parsear saque real (loot dict)
    9. Se derrota → encerrar ou tentar com mais tropas
    10. Se vitória → checar multi_trip e recursos restantes → "send" ou encerrar

Inputs:
    source_city_id          str  — cidade de origem (auto-selecionada se vazio)
    target_city_id          str  — cidade alvo (obrigatório)
    island_id               str  — ilha da cidade alvo (obrigatório)
    units                   dict — {unit_id: qty}; vazio = auto
    transporters            int  — navios mercantes (0 = live count)
    needs_blockade          bool — enviar blockade antes do plunder
    blockade_fleet_units    dict — {ship_id: qty} para blockade (vazio = auto)
    multi_trip              bool — continuar após vitória
    max_trips               int  — limite de viagens
    min_resources_to_continue int — parar se recursos < X
    # Internos (gerenciados pelo runner)
    _phase                  str  — "send" | "check_battle" | "wait_movements"
    _trips_done             int  — contador de viagens
    _travel_seconds         int  — ETA em segundos (calculado na 1ª viagem)
    _eta_timestamp          str  — "DD.MM.YYYY H:MM:SS" do advisor
    _source_city_id         str  — cidade escolhida automaticamente
"""

from __future__ import annotations

import json
import logging
import math
import time
from typing import Any, NamedTuple

from core.runner_registry import register_runner
from runners.base import BaseRunner, RunnerResult
from services import raid_naval as sea
from services.target_presence import says_city_not_found, says_on_vacation, target_left
from services.combat import (
    format_battle_summary,
    pick_minimum_siege,
    recommend_army,
)

logger = logging.getLogger(__name__)

BATTLE_CYCLE_SECONDS  = 15 * 60   # cada ciclo de batalha = 15 min
RETURN_MIRACLE_LEAD = 120
BATTLE_BUFFER = 120
USUAL_LOADING = 35 * 60      # N-434: from the arrival to the loot on board
UNREAD_TRIPS = 2             # N-473: trips in a row without a report before the raid leaves this target
RETURN_BUFFER_SECONDS = 5  * 60   # buffer após estimativa de retorno
# Small transshipment routes need merchant ships even when a freighter is available.
class ShipPlan(NamedTuple):
    share: int
    protected: int
    troops: int
    total: int
    reserve: int
    transporting: int
    other_out: int
    departure: int

    def available(self, free):
        # Never credit more than confirmed transports or the actual ships missing
        # from the form. A different raid at sea is not a distribution trip.
        credit = min(self.reserve, self.transporting, max(0, self.total - free - self.other_out))
        return max(0, free - self.protected + credit)


STORAGE_FULL_SHARE = 0.90          # the trip waits when its loot would take a resource past this share of the warehouse
STORAGE_WAIT_SECONDS = 30 * 60
STORAGE_MAX_WAITS = 8              # 4 h waiting for room, then the trip goes anyway (what fits is kept)
RESOURCE_KEYS = ("wood", "wine", "marble", "crystal", "sulfur")
NO_SHIPS_RECHECK_SECONDS = 30 * 60  # no ship at sea known: look again in this long
TRANSSHIP_MIN = 2000               # a route smaller than this is not worth a trip
TRANSSHIP_MAX_ROUTES = 5
TRANSSHIP_FREIGHTER_MIN = 30000    # from this load a free freighter carries it
NOT_FOUND_TRIES       = 3
REFUSED_TRIES         = 3
NO_ACTION_POINTS_WAIT = 15 * 60
ERROR_RESCHEDULE      = 5  * 60


def garrison_text(inputs: dict) -> str:
    """N-343: what the hub knew of the target's garrison - the report's date and link when it spied it."""
    report = inputs.get("garrison_report") or {}
    wall = inputs.get("wall_level")
    wall_txt = f", muralha {wall} ({inputs.get('wall_source')})" if wall and inputs.get("wall_source") else ""
    if not report:
        return f"Guarnição do alvo desconhecida (sem espionagem){wall_txt}"
    state = "vazia" if report.get("empty", True) else "com tropas"
    return f"Guarnição {state}, espionada em {report.get('date') or '?'}{wall_txt}"


def garrison_link(inputs: dict) -> str:
    """" - /espionage/?..." at the end of the line: the hub's log shows it as the link to the report."""
    url = (inputs.get("garrison_report") or {}).get("url") or ""
    return f" - {url}" if url else ""


def _parse_units(raw) -> dict[int, int]:
    """Parse units from dict (str or int keys) → {int(unit_id): qty}."""
    if not raw:
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return {}
    return {int(k): int(v) for k, v in raw.items() if int(v) > 0}


def _parse_int(value, default=0) -> int:
    try:
        return int(value) if value is not None and str(value).strip() != "" else default
    except (TypeError, ValueError):
        return default


def _loot_by_resource(loot: dict) -> dict[str, int]:
    """N-378: {wood|wine|marble|crystal|sulfur: amount} from a loot or spy reading keyed by name or game id."""
    ids = {"0": "wood", "resource": "wood", "1": "wine", "2": "marble", "3": "crystal", "4": "sulfur",
           "glass": "crystal", "madeira": "wood", "vinho": "wine", "mármore": "marble", "marmore": "marble", "cristal": "crystal",
           "enxofre": "sulfur"}
    out: dict[str, int] = {}
    for key, value in (loot or {}).items():
        name = str(key).strip().lower()
        name = name if name in RESOURCE_KEYS else ids.get(name)
        try:
            amount = int(float(value or 0))
        except (TypeError, ValueError):
            continue
        if name and amount > 0:
            out[name] = out.get(name, 0) + amount
    return out


@register_runner(1008)
class RaidCityRunner(BaseRunner):
    """Ataca e saqueia cidade inimiga. Máquina de estados via Military Advisor."""

    def _log_simulation_rounds(self, jid: str, sim: dict | None) -> None:
        sim = sim or {}
        details = sim.get("details") or {}
        rounds = details.get("rounds") or []
        if not isinstance(rounds, list) or not rounds:
            return
        self.log(
            jid,
            "info",
            f"[Raid][Sim] winner={sim.get('winner')} rounds={sim.get('rounds')} "
            f"survive={sim.get('attacker_survivors_pct')}% field={sim.get('field_level')}",
        )
        for item in rounds:
            if not isinstance(item, dict):
                continue
            self.log(
                jid,
                "info",
                "[Raid][Sim] "
                f"R{item.get('round')}: "
                f"A P={item.get('attacker_principal', 0)} F={item.get('attacker_flanks', 0)} "
                f"D P={item.get('defender_principal', 0)} F={item.get('defender_flanks', 0)} "
                f"wall={item.get('wall_hp', 0)}",
            )

    def execute(self, job: dict[str, Any]) -> RunnerResult:
        jid    = job["job_id"]
        aid    = str(job.get("account_id") or "").strip()
        ga_id  = str(job.get("game_account_id") or "").strip()
        inputs = job.get("inputs") or {}

        target_city_id = str(inputs.get("target_city_id") or "").strip()
        island_id      = str(inputs.get("island_id")      or "").strip()
        if not target_city_id or not island_id:
            self.log(jid, "error", "target_city_id e island_id são obrigatórios.")
            return RunnerResult(success=False)

        phase = str(inputs.get("_phase") or "send").strip()
        rules = job.get("miracle_rules") or {}
        if inputs.get("_recovered"):
            inputs = self._pick_up(jid, ga_id, aid, inputs, phase)
            if isinstance(inputs, RunnerResult):
                return inputs
            phase = str(inputs.get("_phase") or "send")

        # Also recover old jobs that interpreted the end of loading as the
        # arrival home. Never send again while the previous load is travelling.
        if (phase == "send" and inputs.get("_last_loot") and inputs.get("_trips_done")
                and inputs.get("_shipped_trip") != inputs["_trips_done"]):
            return self._phase_wait_movements(jid, ga_id, aid, {**inputs, "_phase": "wait_movements",
                                                                "_return_pending": True}, rules)
        if phase == "wait_blockade":
            if not inputs.get("_naval_sent") and inputs.get("_blockade_origin"):
                # Old jobs can already have an independent manual attack in flight.
                try:
                    source = inputs["_blockade_origin"]
                    advisor = self._get_client(jid, ga_id, aid, inputs).fetch_military_advisor(int(source))
                    if any(m.get("is_own") and (m.get("troops") or m.get("army_amount"))
                           and target_city_id in {str((m.get(k) or {}).get("cityId")) for k in ("origin", "target")}
                           for m in advisor["movement_details"]):
                        return self._naval_stop(jid, "Já há tropas em movimento para esta cidade.")
                except Exception:
                    return self._naval_stop(jid, "Não foi possível conferir movimentos da espera anterior.")
            phase = "send"
            inputs = {**inputs, "_phase": phase}
        if inputs.get("raid_position") and phase == "send":
            if inputs.get("raid_paused"):
                return RunnerResult(success=True, reschedule_seconds=120, reschedule_inputs=inputs)
            if inputs.get("raid_skip"):
                if inputs.get("needs_blockade") and inputs.get("_blockade_origin"):
                    return RunnerResult(success=True, reschedule_seconds=30,
                                        reschedule_inputs={**inputs, "_phase": "recall_fleet"})
                return self._next_target(jid, inputs)
        if phase == "check_battle":
            if _parse_int(inputs.get("_poseidon_eta")) > 0:
                return self._prepare_return(jid, ga_id, aid, inputs, job.get("miracle_rules") or {})
            return self._phase_check_battle(jid, ga_id, aid, inputs, rules)
        elif phase == "wait_movements":
            return self._phase_wait_movements(jid, ga_id, aid, inputs, rules)
        elif phase == "recall_fleet":
            return self._phase_recall_fleet(jid, ga_id, aid, inputs)
        else:
            return self._phase_send(jid, ga_id, aid, inputs,
                                    miracles=job.get("miracle_rules") or {})

    # ══════════════════════════════════════════════════════════════════════════
    # PHASE: send — selecionar tropas, enviar plunder + blockade, agendar check
    # ══════════════════════════════════════════════════════════════════════════

    def _pick_up(self, jid, ga_id, aid, inputs, phase):
        """N-473: the run before this one was cut in the middle, or its queue was resumed. Before anything is sent, the
        movements of the game tell where the army is. Returns the inputs to go on with, or when to look again."""
        clean = {**inputs, "_recovered": 0}
        if phase not in ("send", "check_battle", "wait_blockade"):
            return clean
        target, now = str(inputs["target_city_id"]), int(time.time())
        again = RunnerResult(success=True, reschedule_seconds=ERROR_RESCHEDULE, reschedule_inputs=inputs)
        try:
            source = str(inputs.get("_source_city_id") or inputs.get("source_city_id") or "")
            if not source:
                source = str(next(c["id"] for c in self._get_snapshot(jid, ga_id).get("cities") or [] if c.get("id")))
            client = self._get_client(jid, ga_id, aid, inputs)
            advisor = client.fetch_military_advisor(int(source))
            details = advisor.get("movement_details")
            if (not isinstance(details, list) or any(not isinstance(m, dict) or "is_returning" not in m for m in details)
                    or not details and (advisor.get("ships_moving") or advisor.get("movements"))):
                raise ValueError("incomplete movements")
        except Exception as exc:  # noqa: BLE001 - nothing leaves without this reading
            self.log(jid, "warn", f"[Raid] Movimentos não lidos ({type(exc).__name__}). Nada sai antes disso. Nova tentativa em 5 min.")
            return again
        mine = [m for m in details if m.get("is_own")
                and target in {str((m.get(k) or {}).get("cityId") or (m.get(k) or {}).get("id")) for k in ("origin", "target")}]
        armies = [m for m in mine if "plunder" in (m.get("mission"), m.get("mission_key"))]
        if len(armies) > 1 or (phase != "check_battle" and not armies and mine):
            self.log(jid, "info", "[Raid] Há tropas suas em movimento para esta cidade. Nova conferência em 5 min.")
            return again
        battle = {**clean, "_phase": "check_battle", "_late": 1, "_poseidon_eta": 0}
        if not armies:
            if phase == "check_battle":
                return battle
            self.log(jid, "info", "[Raid] Nenhuma tropa a caminho deste alvo. O saque segue do porto.")
            return clean
        army = armies[0]
        if phase != "check_battle":                      # it had left: the run was cut before telling it
            own = "target" if army["is_returning"] else "origin"
            home = str((army.get(own) or {}).get("cityId") or (army.get(own) or {}).get("id") or source)
            fleet = army.get("fleet") if isinstance(army.get("fleet"), dict) else {}
            before = [str(i) for i in inputs.get("_previous_reports") or []]
            if inputs.get("_return_combat"):
                before.append(str(inputs["_return_combat"]))
            if not army["is_returning"]:
                try:
                    before = [str(row["combat_id"]) for row in client.fetch_combat_reports(int(home), limit=10)]
                except Exception as exc:  # noqa: BLE001
                    self.log(jid, "warn", f"[Raid] Sem referência dos combates anteriores ({type(exc).__name__}).")
                    return again
            battle.update(_source_city_id=home, _loot_origin=home, _previous_reports=before, _report_attempts=0, _storage_waits=0,
                          _refused=0, _transporters_sent=_parse_int(fleet.get("transport"), _parse_int(inputs.get("_transporters_sent"))))
        if army["is_returning"]:
            self.log(jid, "info", "[Raid] A tropa já está voltando deste alvo.")
            return battle
        eta = _parse_int(army.get("event_time"))
        if advisor.get("time_now"):
            eta -= _parse_int(advisor["time_now"]) - now
        delay = max(60, eta - now + BATTLE_BUFFER)
        self.log(jid, "info", f"[Raid] A tropa já está a caminho. Verificando batalha em {delay//60}min {delay%60}s.")
        return RunnerResult(success=True, reschedule_seconds=delay, reschedule_inputs={**battle, "_late": 0})

    def _configured_force(self, jid, client, snap, source, inputs, trips):
        """Re-read the actual garrison. The previous trip's units are evidence, not a manual order."""
        from game_client.unit_stats import UNIT_STATS

        rule = inputs["raid_policy"]
        minimum = _parse_units(rule["units"])
        choices = [source] if source else []
        if not source or rule["shortage"] == "other":
            for city in snap.get("cities") or []:
                cid = str(city.get("id") or "")
                if cid.isdigit() and cid not in choices and not city.get("city_occupied"):
                    choices.append(cid)
        if not minimum:
            raise ValueError("Configuração de tropas vazia")
        unreadable = False
        names = {str(c.get("id")): c.get("name") or str(c.get("id")) for c in snap.get("cities") or []}
        for cid in choices:
            try:
                stationed = client.fetch_stationed_units(int(cid), "troops")
                available = _parse_units(stationed["counts"])
            except Exception as exc:
                self.log(jid, "warn", f"[Raid] Não consegui confirmar a guarnição de {cid}: {exc}")
                unreadable = True
                continue
            force = minimum.copy()
            if not trips:
                recommendation = _parse_units(inputs.get("recommended_units"))
                enemy = _parse_units(inputs.get("enemy_units"))
                if enemy and not recommendation:
                    result = self.hub.recommend_combat_force(
                        enemy_units=enemy, available_units=available, wall_level=_parse_int(inputs.get("wall_level"), 1),
                        town_hall_level=_parse_int(inputs.get("city_level"), 1),
                        attacker_upgrades=inputs.get("attacker_upgrades") or {},
                        defender_upgrades=inputs.get("defender_upgrades") or {})
                    recommendation = _parse_units(result.get("recommended"))
                    if not recommendation or result.get("can_win") is False:
                        self.log(jid, "warn", f"[Raid] Simulação sem força viável em {cid}.")
                        continue
                for uid, n in recommendation.items():
                    force[uid] = max(force.get(uid, 0), n)
            missing = [f"{qty - available.get(uid, 0)} × {UNIT_STATS.get(uid, {}).get('name', uid)}"
                       for uid, qty in force.items() if available.get(uid, 0) < qty]
            if not missing:
                if source and cid != source:
                    self.log(jid, "info", f"[Raid] Origem alternativa: {names.get(cid, cid)} em vez de {names.get(source, source)}.")
                self.log(jid, "info", f"[Raid] {garrison_text(inputs)}. Origem {cid}, composição validada: {force}")
                return cid, force
            self.log(jid, "warn", f"[Raid] Faltam em {names.get(cid, cid)}: {', '.join(missing)}.")
        if unreadable:
            raise ValueError("Guarnição não confirmada")
        return None

    def _short_raid(self, jid, inputs, trips):
        if trips and inputs["raid_policy"]["shortage"] == "stop":
            self.log(jid, "info", "[Raid] Efetivo insuficiente. Encerrando viagens restantes.")
            if inputs.get("_blockade_origin"):
                return RunnerResult(success=True, reschedule_seconds=60,
                                    reschedule_inputs={**inputs, "_phase": "recall_fleet"})
            return self._next_target(jid, inputs)
        self.log(jid, "info", "[Raid] Aguardando tropas. Nova verificação em 5 minutos.")
        return RunnerResult(success=True, reschedule_seconds=300, reschedule_inputs=inputs)

    def _phase_send(self, jid: str, ga_id: str, aid: str, inputs: dict, *, miracles=None) -> RunnerResult:
        if inputs.get("_ships_retry"):
            inputs = {**inputs, "_ships_retry": None}
        miracles = miracles or {}
        target_city_id = str(inputs.get("target_city_id") or "").strip()
        island_id      = str(inputs.get("island_id")      or "").strip()
        multi_trip     = str(inputs.get("multi_trip", "true")).lower() not in {"false", "0", "no"}
        max_trips      = _parse_int(inputs.get("max_trips"), 10)
        min_res_cont   = _parse_int(inputs.get("min_resources_to_continue"), 0)
        trips_done     = _parse_int(inputs.get("_trips_done"), 0)
        source_city_id = str(inputs.get("_source_city_id") or inputs.get("source_city_id") or "").strip()

        if trips_done >= max_trips:
            self.log(jid, "info", f"[Raid] Limite {max_trips} viagens atingido. Encerrando.")
            return self._next_target(jid, inputs)

        snap  = self._get_snapshot(jid, ga_id)
        units = _parse_units(inputs.get("units") or {})

        # N-435: a full load supersedes the old stock estimate for this city only.
        from services.resource_transport import account_ship_capacity
        ship_capacity = account_ship_capacity(snap.get("base_snapshot"))[0]
        previous = inputs.get("_raid_load") or {}
        repeat_full = trips_done > 0 and previous.get("city") == target_city_id and previous.get("full")
        if trips_done and not previous and inputs.get("_last_loot") and inputs.get("_transporters_sent"):
            # Jobs already returning when the agent is upgraded have no per-trip snapshot.
            amount = sum(int(v or 0) for v in inputs["_last_loot"].values())
            repeat_full = amount * 10 >= int(inputs["_transporters_sent"]) * ship_capacity * 9
            previous = {"amount": amount}
        intel = None
        if trips_done and (repeat_full or min_res_cont > 0):
            intel = self._check_remaining_resources(jid, ga_id, target_city_id)
            if (repeat_full and previous.get("at") and intel and intel["resources"]
                    and intel["resources_at"] > previous["at"]):
                repeat_full = False
                if self._left(intel, 0) == 0:
                    self.log(jid, "info", "[Raid] Espionagem posterior ao saque indica saldo zerado. Encerrando.")
                    return self._next_target(jid, inputs)
                # Without a consolidated balance, all previous trips predate this reading.
                if intel["remaining"] is None:
                    intel["remaining"] = intel["resources"]
                self.log(jid, "info", "[Raid] Nova espionagem de recursos após o saque. Recalculando pelo saldo.")
        if trips_done > 0 and min_res_cont > 0 and not repeat_full:
            left = self._left(intel, _parse_int(inputs.get("_looted_total"), 0)) if intel and intel.get("total") else None
            if left is not None and left < min_res_cont:
                self.log(jid, "info",
                         f"[Raid] Restam cerca de {left:,} no alvo, mínimo {min_res_cont:,}. "
                         f"Encerrando após {trips_done} viagem(ns).")
                return self._next_target(jid, inputs)

        policy = inputs.get("raid_policy")
        try:
            client = self._get_client(jid, ga_id, aid, inputs)
        except Exception as exc:
            self.log(jid, "error", f"[Raid] Falha de sessão: {exc}")
            return RunnerResult(success=bool(policy), reschedule_seconds=ERROR_RESCHEDULE,
                                reschedule_inputs=inputs if policy else None)
        left = self._read_target(jid, ga_id, client, inputs)
        if left:
            return self._target_lost(jid, ga_id, inputs, left)
        last_origin = source_city_id
        if policy:
            try:
                chosen = self._configured_force(jid, client, snap, source_city_id, inputs, trips_done)
            except Exception as exc:
                self.log(jid, "warn", f"[Raid] Falha na validação das tropas: {exc}")
                return RunnerResult(success=True, reschedule_seconds=ERROR_RESCHEDULE, reschedule_inputs=inputs)
            if not chosen:
                return self._short_raid(jid, inputs, trips_done)
            source_city_id, units = chosen
            inputs = {**inputs, "_source_city_id": source_city_id, "_loot_origin": inputs.get("_loot_origin") or last_origin}

        # Auto-selecionar cidade de origem
        if not source_city_id:
            sel = self._auto_select_source_city(jid, snap, units, inputs)
            if not sel:
                self.log(jid, "error", "[Raid] Sem cidade/tropas disponíveis.")
                return RunnerResult(success=False, reschedule_seconds=ERROR_RESCHEDULE)
            source_city_id = sel["city_id"]
            if not units:
                units = sel["units"]
            self.log(jid, "info",
                     f"[Raid] Origem: {sel.get('city_name', source_city_id)} "
                     f"tropas={sum(units.values())} mercantes={sel.get('merchants',0)}")

        available = self._get_available_units(jid, snap, source_city_id)
        if not units:
            # Viagem 2+: cidade já foi limpa na 1ª — força mínima (30 Hop + 6 Mort)
            # Apenas pra carregar mais saque e manter pressão sobre muralha.
            if trips_done > 0:
                units = {}
                hop = available.get(303, 0)
                mort = available.get(305, 0)
                if hop > 0:
                    units[303] = min(hop, 30)
                if mort > 0:
                    units[305] = min(mort, 6)
                if not units:
                    self.log(jid, "warn", "[Raid] Viagem 2+: sem 30 Hop/6 Mort. Recalc.")
                    units = self._auto_calculate_units(jid, inputs, available)
                else:
                    self.log(jid, "info",
                        f"[Raid] Viagem {trips_done+1}: força mínima (cidade já limpa): {units}")
            else:
                units = self._auto_calculate_units(jid, inputs, available)
            if not units:
                self.log(jid, "error", "[Raid] Sem tropas para enviar.")
                return RunnerResult(success=False, reschedule_seconds=ERROR_RESCHEDULE)

        # Plan from the quota, never from the cached number of free ships. Only
        # the game's final plunder form can authorize a departure.
        requested = _parse_int(inputs.get("transporters"), 0)
        plan = self._ship_plan(jid, snap, units, requested)
        if not plan:
            return self._wait_for_ships(jid, ga_id, inputs, source_city_id)
        share = plan.share
        if repeat_full:
            self.log(jid, "info", f"[Raid] Carga anterior cheia ({previous['amount']:,}). Cota integral de {share} mercantes.")
        elif requested > 0:
            self.log(jid, "info", f"[Raid] Limite manual de {requested} mercantes. Cota disponível de {share}.")
        elif intel is None:
            intel = self._check_remaining_resources(jid, ga_id, target_city_id)

        def size(capacity):
            if repeat_full or requested > 0 or not intel:
                return share
            return self._size_transporters(jid, ga_id, target_city_id, units, share,
                                           _parse_int(inputs.get("_looted_total"), 0),
                                           intel=intel, capacity=capacity)

        transporters = size(ship_capacity)
        retry = None

        def check_ships(free, capacity=None):
            nonlocal retry, ship_capacity, transporters
            if capacity and capacity > 0 and capacity != ship_capacity:
                ship_capacity = capacity
                transporters = size(ship_capacity)
            minimum = max(plan.troops, min(transporters, (plan.departure * share + 99) // 100))
            if type(free) is not int or free < 0:
                self.log(jid, "warn", "[Raid] Não foi possível confirmar os mercantes livres na tela. Aguardando.")
                return 0
            available = plan.available(free)
            retry = {"source": str(jid), "free": free, "minimum": minimum, "held": plan.protected - plan.reserve}
            take = min(available, transporters)
            self.log(jid, "info", f"[Raid] Tela do jogo: {free} livres, {free - available} protegidos, "
                                  f"{available} utilizáveis. Reserva {plan.reserve}, cota {share}, mínimo {minimum} ({plan.departure}%). "
                                  + (f"Envio de {take}." if take >= minimum else "Aguardando mercantes."))
            return take if take >= minimum else 0


        if transporters > 0:
            waiting = self._storage_gate(jid, ga_id, client, snap, source_city_id, target_city_id, transporters, inputs,
                                         outgoing=None, full_load=bool(repeat_full))
            if waiting is not None:
                return waiting

        # N-377: another character sharing IP with this one dealing with the same player -> the game refuses
        blocked = self.interaction_gate(jid, ga_id, city_id=target_city_id, attack=True)
        if blocked:
            if blocked.get("permanent"):
                return RunnerResult(success=False, data={"error": f"interaction_{blocked['code']}"})
            return RunnerResult(success=True, reschedule_seconds=blocked["wait_seconds"], reschedule_inputs={**inputs})

        # Re-evaluate after a policy selected another city, including on later trips.
        land = sea.same_island(snap, source_city_id, island_id)
        if land and inputs.get("needs_blockade"):
            self.log(jid, "info", "[Raid] Mesma ilha. Saque terrestre direto, sem bloqueio naval.")
        window = None
        if inputs.get("needs_blockade") and not land:
            inputs = {**inputs, "_source_city_id": source_city_id}
            if not any(str(c.get("id")) == source_city_id and str(c.get("island_id") or "") not in ("", "0")
                       for c in snap.get("cities") or []):
                return self._naval_stop(jid, "Ilha de origem não confirmada.")
            decision = self._naval_gate(jid, client, inputs)
            if isinstance(decision, RunnerResult):
                return decision
            inputs, window = decision
        # A confirmed temporary opening never means that the fleet was destroyed.
        if inputs.get("needs_blockade") and not land and window is None:
            blockade_fleet = _parse_units(inputs.get("blockade_fleet_units") or {})
            if not blockade_fleet:
                blockade_fleet = self._auto_select_fleet(jid, snap, source_city_id)
            if not blockade_fleet:
                return self._naval_stop(jid, "Sem frota disponível para o bloqueio.")
            try:
                # 1. Pegar ETA da frota ANTES de enviar (do HTML do form de blockade)
                fleet_travel_secs = 0
                bv = {}
                try:
                    bv = client.fetch_blockade_view(
                        from_city_id=int(source_city_id),
                        to_city_id=int(target_city_id),
                        island_id=int(island_id),
                    )
                    fleet_travel_secs = bv.get("travel_seconds", 0)
                    if fleet_travel_secs:
                        self.log(jid, "info",
                                 f"[Raid] ETA frota (do form): {fleet_travel_secs//60}min {fleet_travel_secs%60}s")
                except Exception as exc:
                    self.log(jid, "warn", f"[Raid] Falha ao ler ETA blockade: {exc}")

                fleet_ready = fleet_travel_secs or "sendFleetOnBlockade" in ((bv or {}).get("html") or "")
                if fleet_ready and miracles.get("fleet_miracles"):
                    from .miracle_speed import before_attack
                    if before_attack(self, client, snap, jid, aid, ga_id, miracles["fleet_miracles"], fleet=True):
                        try:
                            refreshed = client.fetch_blockade_view(
                                from_city_id=int(source_city_id), to_city_id=int(target_city_id), island_id=int(island_id))
                            if not refreshed.get("html"):
                                raise ValueError("Formulário de bloqueio ausente")
                            fleet_travel_secs = refreshed.get("travel_seconds") or fleet_travel_secs
                        except Exception:
                            self.log(jid, "warn", "[Raid] Sem confirmação da origem após o templo. Aguardando.")
                            return RunnerResult(success=True, reschedule_seconds=300, reschedule_inputs=inputs)
                # 2. Enviar blockade (fetch_blockade_view já navega para a cidade)
                sent = int(time.time())
                client.blockade_fleet(
                    from_city_id=int(source_city_id),
                    to_city_id=int(target_city_id),
                    island_id=int(island_id),
                    fleet_units=blockade_fleet,
                )
                self.interaction_sent(jid, ga_id, "attack", city_id=target_city_id)
                # 20/12: the form's number is the transport ships' time, not the warships' (Manitoba: the form
                # said 11h13, the fleet arrived in 5h36 and the port was checked 5 h late). The arrival the
                # military advisor shows for the fleet just sent is the real one.
                real = self._blockade_arrival_secs(client, source_city_id, target_city_id)
                if real:
                    if fleet_travel_secs and abs(real - fleet_travel_secs) > 60:
                        self.log(jid, "info", f"[Raid] Chegada real da frota: {real//60}min {real%60}s "
                                              f"(o formulário dizia {fleet_travel_secs//60}min).")
                    fleet_travel_secs = real
                fleet_wait = (fleet_travel_secs + 120) if fleet_travel_secs > 30 else (5 * 60)
                naval_eta = int(time.time()) + real if real else sent + fleet_travel_secs
                if sea.can_coordinate(inputs):
                    # Re-read both forms on wake-up. Never authorize early dispatch on this estimate alone.
                    try:
                        trip = int(client.fetch_plunder_view(int(source_city_id), int(target_city_id),
                                                             int(island_id)).get("travel_seconds") or 0)
                    except Exception:
                        trip = 0
                    fleet_wait = max(15, real + sea.LEAD - trip) if real and trip else 30
                    if real and trip:
                        self.log(jid, "info", f"[Raid] Frota em {real // 60} min, tropas em {trip // 60} min. "
                                 f"Revalidar saída em {fleet_wait // 60} min para chegar 10 min após a frota.")
                self.log(jid, "info",
                         f"[Raid] ⚓ Blockade enviado: {blockade_fleet}. "
                         f"Verificando porto em {fleet_wait//60}min.")
                return RunnerResult(
                    success=True,
                    reschedule_seconds=fleet_wait,
                    reschedule_inputs={
                        **inputs,
                        "_phase": "wait_blockade",
                        "_blockade_origin": source_city_id,
                        "_naval_sent": sent, "_naval_eta": naval_eta, "_naval_seen": bool(real), "_naval_checks": 0, "_naval_read": False,
                        "_source_city_id": source_city_id,
                        "units": {str(k): v for k, v in units.items()},
                    },
                )
            except Exception as exc:
                if self.is_ip_sharing_refusal(exc):
                    wait = self.interaction_refused(jid, ga_id, str(exc), city_id=target_city_id)
                    return RunnerResult(success=True, reschedule_seconds=wait, reschedule_inputs={**inputs})
                if says_on_vacation(str(exc)):
                    return self._target_lost(jid, ga_id, inputs, "target_vacation")
                return self._naval_stop(jid, f"Falha ao confirmar envio da frota ({type(exc).__name__}).")

        if window in ("expected", "scatter") or (policy and policy["replenish"] != "off"):
            inputs = {**inputs, "_timing_only": not (policy and policy["replenish"] != "off")}
            # A stale report against this same town must never generate a second order.
            try:
                previous = client.fetch_combat_reports(int(source_city_id), limit=10)
                inputs["_previous_reports"] = [str(row["combat_id"]) for row in previous]
            except Exception as exc:
                self.log(jid, "warn", f"[Raid] Sem referência dos combates anteriores: {exc}. Aguardando.")
                return RunnerResult(success=True, reschedule_seconds=ERROR_RESCHEDULE, reschedule_inputs=inputs)
            inputs["_report_attempts"] = 0
        # Enviar plunder
        options = {"check_ships": check_ships}
        if inputs.get("needs_blockade"):
            def check_route(function, duration):
                if function == "sendArmyPlunderLand":
                    return None
                if land or function != "sendArmyPlunderSea" or window is None:
                    return self._naval_stop(jid, "Rota divergente da ilha de origem.")
                if window == "clear":
                    return None
                confirmed = window == "scatter"
                now = int(time.time())
                start = inputs["_scatter_at"] if confirmed else inputs["_naval_eta"]
                delay = sea.dispatch_delay(now, duration, start, confirmed=confirmed)
                if delay is None:
                    if not duration or not confirmed:
                        return self._naval_stop(jid, "Chegada fora da janela segura ou duração não confirmada.")
                    return self._renew_naval(jid, inputs, now)
                if delay:
                    return self._naval_wait(jid, inputs, delay, "Sincronizando chegada da tropa com a frota.")
                self.log(jid, "info", "[Raid] Chegada dentro da dispersão confirmada." if confirmed else
                         "[Raid] Envio antecipado. Frota a caminho, dispersão prevista e ainda não confirmada.")
                return None
            options["check_route"] = check_route
        ready_at, sea_note = [], {}
        from .miracle_speed import POSEIDON, ask_hub, before_attack, names_to_activate, note_of, settle, tell_hub
        if miracles.get("troop_miracles"):
            def before_troops(travel=0):
                # N-434: the hub compares this departure with the character's next ones; without its answer, as before
                names = list(miracles["troop_miracles"])
                answer = ask_hub(self, jid, "raid_out", travel, ships=share) if POSEIDON in names else None
                sea_note["normal"] = travel
                if answer:
                    sea_note.update(note_of(answer))
                    if answer.get("state") == "active":
                        sea_note["normal"] = round(travel * (1 + float(answer.get("effect") or 1)))
                    elif answer.get("state") == "regen":
                        ready_at.append(int(time.time()) + _parse_int(answer.get("left")))
                    elif answer.get("state") == "kept":
                        self.log(jid, "info", f"[Raid] Poseidon {answer.get('reason')}.")
                    if POSEIDON not in names_to_activate(answer):
                        names.remove(POSEIDON)
                done = []
                touched = before_attack(self, client, snap, jid, aid, ga_id, names, on_regen=ready_at.append, done=done)
                if answer or done:
                    settle(sea_note, names, done)
                return touched
            options["before_sea_raid"] = before_troops
        try:
            plunder_result = client.plunder_land(
                **options,
                from_city_id=int(source_city_id),
                to_city_id=int(target_city_id),
                island_id=int(island_id),
                units=units,
                transporters=share,
            )
            if plunder_result.get("naval_hold") is not None:
                return plunder_result["naval_hold"]
            if plunder_result.get("waiting_ships"):
                return self._wait_for_ships(jid, ga_id, {**inputs, "_ships_retry": retry}, source_city_id)
        except Exception as exc:
            if self.is_ip_sharing_refusal(exc):
                wait = self.interaction_refused(jid, ga_id, str(exc), city_id=target_city_id)
                return RunnerResult(success=True, reschedule_seconds=wait, reschedule_inputs={**inputs})
            text = str(exc).lower()
            if trips_done == 0 and ("barcos mercantes disponíveis" in text or "não têm espaço suficiente" in text):
                return self._wait_for_ships(jid, ga_id, inputs, source_city_id)
            if says_city_not_found(str(exc)):
                return self._target_not_found(jid, ga_id, client, inputs)
            if says_on_vacation(text):
                return self._target_lost(jid, ga_id, inputs, "target_vacation")
            if str(exc).startswith("Game error:") and "não têm espaço suficiente" not in text:
                return self._refused(jid, ga_id, inputs, str(exc))
            self.log(jid, "error", f"[Raid] Plunder falhou: {exc}")
            if trips_done > 0 and "barcos de comércio não têm espaço suficiente" in str(exc).lower():
                self.log(
                    jid,
                    "info",
                    "[Raid] Falha por falta de mercantes na viagem seguinte. "
                    "Migrando para sincronização por movimentos.",
                )
                return self._schedule_wait_movements(
                    jid=jid,
                    ga_id=ga_id,
                    inputs=inputs,
                    source_city_id=source_city_id,
                    target_city_id=target_city_id,
                    trips_done=trips_done,
                    delay_seconds=90,
                )
            return RunnerResult(success=False, reschedule_seconds=ERROR_RESCHEDULE)

        self.interaction_sent(jid, ga_id, "pillage", city_id=target_city_id)
        sent_ships = int((plunder_result or {}).get("transporters") or transporters)
        transporters = sent_ships
        self.log(jid, "info", f"[Raid] Viagem {trips_done+1}/{max_trips} | alvo={target_city_id} | "
                              f"tropas={dict(units)} | transportadores={sent_ships} × {ship_capacity} ({sent_ships * ship_capacity:,} cap)")
        # N-343: the panel's free ships drop now, as a transport's do (the next full reading brings them back)
        if sent_ships > 0:
            try:
                self.hub.patch_snapshot_ships(str(ga_id), delta_transporters=-sent_ships)
            except Exception as exc:
                self.log(jid, "warn", f"[Raid] Navios não descontados no painel: {exc}")

        # ETA das tropas — vem do retorno do plunder_land (parseado do form ANTES do envio)
        travel_seconds = int((plunder_result or {}).get("travel_seconds") or 0)
        # A previous trip's ETA is never a reason to spend a miracle.
        now = int(time.time())
        eta = now + travel_seconds
        prepare = bool(ready_at and ready_at[0] < eta - 10 and travel_seconds > RETURN_MIRACLE_LEAD)
        if not travel_seconds:
            travel_seconds = _parse_int(inputs.get("_travel_seconds"), 0)
        if travel_seconds:
            self.log(jid, "info",
                     f"[Raid] Tempo de viagem das tropas: {travel_seconds//60}min {travel_seconds%60}s")

        if not land and (plunder_result or {}).get("travel_seconds"):
            tell_hub(self, jid, "raid_out", sea_note, origin_id=source_city_id, target_id=target_city_id, ships=sent_ships,
                     seconds=travel_seconds, normal_seconds=sea_note.get("normal") or 0)

        # Agendar check_battle: tempo de ida + 2min buffer (chegada → início da batalha)
        check_delay = max(travel_seconds + BATTLE_BUFFER, 300)
        self.log(jid, "info",
                 f"[Raid] Exército enviado. Verificando batalha em {check_delay//60}min {check_delay%60}s.")
        if prepare:
            check_delay = max(eta - RETURN_MIRACLE_LEAD, ready_at[0]) - now
            self.log(jid, "info", f"[Raid] Poseidon regenerando. Conferir a volta em {check_delay}s.")
        return RunnerResult(
            success=True,
            reschedule_seconds=int(check_delay),
            reschedule_inputs={
                **inputs,
                "_phase":           "check_battle",
                "_land_route":      land,
                "_poseidon_eta":    eta if prepare else 0,
                "_loot_origin":     source_city_id,
                "_trips_done":      trips_done,
                "_travel_seconds":  travel_seconds,
                "_normal_travel":   sea_note.get("normal") or travel_seconds,
                "_sea_note":        {},
                "_transporters_sent": transporters,
                "_merchant_capacity": ship_capacity,
                "_storage_waits":   0,
                "_refused":         0,
                "_source_city_id":  source_city_id,
                "units":            {str(k): v for k, v in units.items()},
            },
        )

    # ══════════════════════════════════════════════════════════════════════════
    # PHASE: recall_fleet — chamar frota de volta após raids concluídos
    # ══════════════════════════════════════════════════════════════════════════

    def _phase_recall_fleet(self, jid: str, ga_id: str, aid: str, inputs: dict) -> RunnerResult:
        source_city_id = str(inputs.get("_source_city_id") or inputs.get("source_city_id") or "").strip()
        target_city_id = str(inputs.get("target_city_id") or "").strip()

        source_city_id = inputs.get("_blockade_origin") or source_city_id
        self.log(jid, "info",
                 f"[Raid] Chamando frota de volta do porto bloqueado ({target_city_id}).")
        try:
            client = self._get_client(jid, ga_id, aid, inputs)
            result = client.recall_blockade_fleet(
                source_city_id=int(source_city_id),
                enemy_city_id=int(target_city_id),
            )
            if result.get("ok"):
                self.log(jid, "info",
                         f"[Raid] ✓ Frota chamada de volta. Passos: {result.get('steps')}")
                return self._next_target(jid, inputs)
            else:
                self.log(jid, "warn",
                         f"[Raid] Falha ao chamar frota: {result.get('error')}. "
                         f"Passos: {result.get('steps')}. Precisará ser chamada manualmente.")
        except Exception as exc:
            self.log(jid, "warn", f"[Raid] Erro ao chamar frota: {exc}")

        return self._next_target(jid, inputs)

    # ══════════════════════════════════════════════════════════════════════════
    # PHASE: wait_blockade — aguardar porto ser ocupado antes de enviar plunder
    # ══════════════════════════════════════════════════════════════════════════

    def _naval_stop(self, jid, reason):
        self.log(jid, "error", f"[Raid] {reason} Saque interrompido para revisão.")
        return RunnerResult(success=False, data={"error": "naval_unconfirmed", "reason": reason})

    def _naval_wait(self, jid, inputs, delay, reason, *, count=False):
        checks = int(inputs.get("_naval_checks") or 0) + int(count)
        if checks >= sea.MAX_CHECKS:
            return self._naval_stop(jid, reason)
        self.log(jid, "info", f"[Raid] {reason} Nova leitura em {delay}s.")
        return RunnerResult(success=True, reschedule_seconds=max(1, int(delay)),
                            reschedule_inputs={**inputs, "_phase": "wait_blockade", "_naval_checks": checks})

    def _renew_naval(self, jid, inputs, now):
        # The defenders are still away: sending a fleet now could find an empty port.
        trip = int(inputs.get("_trips_done", 0))
        if inputs.get("_renew_for_trip") == trip:
            return self._naval_stop(jid, "Não foi possível sincronizar esta viagem após renovar a dispersão.")
        inputs = {**inputs, "_renew_for_trip": trip}
        delay = max(1, inputs["_scatter_at"] + sea.SCATTER + 30 - now)
        return self._naval_wait(jid, inputs, delay, "A próxima chegada ultrapassa a margem de 10 min. Renovar a dispersão.")

    def _naval_gate(self, jid, client, inputs):
        """Return updated state and the clearance to check against the final form, or a terminal/wait result."""
        now = int(time.time())
        source = inputs.get("_blockade_origin") or inputs["_source_city_id"]
        target = inputs["target_city_id"]
        if inputs.get("_scatter_at"):
            if now < inputs["_scatter_at"] + sea.SCATTER:
                return inputs, "scatter"
            inputs = {**inputs, "_scatter_at": 0, "_blockade_origin": "", "_naval_checks": 0}
        if inputs.get("_fleet_destroyed"):
            return inputs, "clear"
        try:
            advisor = client.fetch_military_advisor(int(source))
            if any(m.get("is_own") and (m.get("army_amount") or m.get("troops"))
                   and str((m.get("target") or {}).get("cityId")) == str(target)
                   and not m.get("is_returning") for m in advisor.get("movement_details") or []):
                return self._naval_stop(jid, "Já há tropas próprias a caminho do alvo.")
            if sea.occupied(advisor, target):
                return {**inputs, "_naval_checks": 0}, "clear"
            eta = sea.fleet_eta(advisor, source, target, now)
            if not inputs.get("_blockade_origin"):
                if eta:
                    return self._naval_wait(jid, inputs, eta - now + 30, "Outra frota própria já segue ao alvo.", count=True)
                return inputs, None
            if eta:
                inputs = {**inputs, "_naval_eta": eta, "_naval_seen": True}
                if sea.can_coordinate(inputs) and inputs.get("_naval_sent"):
                    return inputs, "expected"
                return self._naval_wait(jid, inputs, eta - now + 30, "Frota a caminho do alvo.")
            if inputs.get("_naval_eta", 0) > now + 60 and not inputs.get("_naval_seen"):
                delay = min(900, inputs["_naval_eta"] - now + 30)
                return self._naval_wait(jid, inputs, delay, "Aguardando confirmação do trajeto naval.")
            result = sea.naval_result(client, inputs, now)
        except Exception as exc:
            return self._naval_wait(jid, inputs, 120, f"Falha na leitura naval ({type(exc).__name__}).", count=True)
        if not result:
            return self._naval_wait(jid, inputs, 120, "Sem confirmação naval para este porto.", count=True)
        status, fought = result
        if status == "ongoing":
            return self._naval_wait(jid, inputs, BATTLE_CYCLE_SECONDS, "Combate naval em andamento.", count=True)
        if status == "defeat":
            return self._naval_stop(jid, "Derrota naval confirmada.")
        cleared = {**inputs, "_blockade_origin": "", "_naval_checks": 0}
        if status == "destroyed":
            self.log(jid, "info", "[Raid] Baixas confirmam a destruição da frota conhecida.")
            return {**cleared, "_fleet_destroyed": True}, "clear"
        self.log(jid, "info", "[Raid] Dispersão confirmada pelo relatório. Janela de 4h com margem de 10 min.")
        if now >= fought + sea.SCATTER:
            return {**cleared, "_scatter_confirmed": True}, None
        return {**cleared, "_scatter_at": fought, "_scatter_confirmed": True}, "scatter"

    # ══════════════════════════════════════════════════════════════════════════
    # PHASE: check_battle — polling do Military Advisor após chegada
    # ══════════════════════════════════════════════════════════════════════════

    def _prepare_return(self, jid, ga_id, aid, inputs, rules):
        """One optional wake-up within check_battle. Never replay the send phase."""
        from .miracle_speed import POSEIDON, ask_hub, before_sea_raid, names_to_activate, note_of, settle

        eta = int(inputs["_poseidon_eta"])
        # Hub merges patches into existing inputs, so explicitly clear the marker.
        next_inputs = {**inputs, "_poseidon_eta": 0}
        try:
            if POSEIDON in (rules.get("troop_miracles") or []) and time.time() < eta:
                source = str(inputs["_source_city_id"])
                client = self._get_client(jid, ga_id, aid, inputs)
                advisor = client.fetch_military_advisor(int(source))
                matches = [
                    m for m in advisor.get("movement_details") or []
                    if m.get("is_own") and not m.get("is_returning")
                    and "plunder" in (m.get("mission"), m.get("mission_key"))
                    and str((m.get("origin") or {}).get("cityId")) == source
                    and str((m.get("target") or {}).get("cityId")) == str(inputs["target_city_id"])
                    and abs(_parse_int(m.get("event_time")) - eta) <= RETURN_MIRACLE_LEAD
                ]
                if len(matches) == 1 and time.time() < int(matches[0]["event_time"]):
                    eta = int(matches[0]["event_time"])
                    answer = ask_hub(self, jid, "raid_back", _parse_int(inputs.get("_normal_travel")),
                                     ships=_parse_int(inputs.get("_transporters_sent")), sails_at=eta + USUAL_LOADING)
                    if answer is None or POSEIDON in names_to_activate(answer):
                        done = []
                        before_sea_raid(self, client, self._get_snapshot(jid, ga_id), jid, aid, ga_id,
                                        return_eta=eta, done=done)
                        if done:
                            next_inputs["_sea_note"] = {**settle(note_of(answer), done, done), "at": int(time.time())}
                    else:
                        self.log(jid, "info", "[Raid] Poseidon guardado. Nova conferência no carregamento.")
                else:
                    self.log(jid, "info", "[Raid] Ida do saque não confirmada. Poseidon preservado.")
            else:
                self.log(jid, "info", "[Raid] Poseidon desativado para tropas ou chegada já prevista. Sem tentativa.")
        except Exception as exc:
            self.log(jid, "warn", f"[Raid] Falha ao conferir Poseidon ({type(exc).__name__}). Mantendo a batalha.")
        delay = max(eta + BATTLE_BUFFER, eta - _parse_int(inputs.get("_travel_seconds")) + 300) - int(time.time())
        if delay <= 0:
            return self._phase_check_battle(jid, ga_id, aid, next_inputs, rules)
        return RunnerResult(success=True, reschedule_seconds=delay, reschedule_inputs=next_inputs)

    def _phase_check_battle(self, jid: str, ga_id: str, aid: str, inputs: dict, rules=None) -> RunnerResult:
        source_city_id = str(inputs.get("_source_city_id") or inputs.get("source_city_id") or "").strip()
        target_city_id = str(inputs.get("target_city_id") or "").strip()
        trips_done     = _parse_int(inputs.get("_trips_done"), 0)
        travel_seconds = _parse_int(inputs.get("_travel_seconds"), 3600)
        multi_trip     = str(inputs.get("multi_trip", "true")).lower() not in {"false", "0", "no"}

        try:
            client = self._get_client(jid, ga_id, aid, inputs)
        except Exception as exc:
            self.log(jid, "error", f"[Raid] Falha de sessão em check_battle: {exc}")
            return RunnerResult(success=False, reschedule_seconds=ERROR_RESCHEDULE)

        try:
            advisor = client.fetch_military_advisor(int(source_city_id))
        except Exception as exc:
            self.log(jid, "warn", f"[Raid] Falha ao buscar advisor: {exc}. Retry em 5min.")
            return RunnerResult(success=True, reschedule_seconds=ERROR_RESCHEDULE, reschedule_inputs=inputs)

        # An anticipated dispatch is not proof of a naval victory. Collect the result
        # without ever replaying the land order if the report cannot be read.
        if (inputs.get("_naval_sent") and inputs.get("_blockade_origin")
                and not inputs.get("_naval_read") and not inputs.get("_land_route")):
            try:
                result = sea.naval_result(client, inputs, int(time.time()))
                if result and result[0] == "scatter":
                    inputs = {**inputs, "_scatter_at": result[1], "_scatter_confirmed": True,
                              "_blockade_origin": "", "_naval_read": True}
                    self.log(jid, "info", "[Raid] Dispersão confirmada na chegada. Margem de 10 min reservada.")
                elif result and result[0] == "defeat":
                    inputs = {**inputs, "_naval_lost": True}
                    self.log(jid, "warn", "[Raid] Derrota naval. Não haverá novo envio.")
            except Exception as exc:
                self.log(jid, "warn", f"[Raid] Sem leitura naval ({type(exc).__name__}). Conferindo a tropa.")
        has_battle = advisor.get("has_active_battle", False)
        eta_ts     = advisor.get("eta_timestamp")

        self.log(jid, "info",
                 f"[Raid] check_battle: batalha_ativa={has_battle} "
                 f"eta={eta_ts} porto_bloqueado={advisor.get('port_occupied',False)}")

        # Se ainda tem batalha ativa → reagendar +15min (ciclo de batalha)
        if has_battle:
            try:
                partial_report = self._find_latest_combat_report(
                    jid,
                    client,
                    source_city_id,
                    target_city_id,
                    ga_id=ga_id,
                )
                if partial_report:
                    self.log(
                        jid,
                        "info",
                        "[Raid] Relatório parcial atualizado durante a batalha: "
                        f"combatId={partial_report.get('combat_id')} "
                        f"rounds={partial_report.get('rounds') or 0}",
                    )
            except Exception as exc:
                self.log(jid, "warn", f"[Raid] Falha ao atualizar relatório parcial: {exc}")
            self.log(jid, "info", "[Raid] Batalha em andamento. Aguardando 15min (próximo ciclo).")
            return RunnerResult(
                success=True,
                reschedule_seconds=BATTLE_CYCLE_SECONDS,
                reschedule_inputs=inputs,
            )

        # Batalha resolvida — buscar relatório mais recente contra o alvo
        report = self._find_latest_combat_report(jid, client, source_city_id, target_city_id, ga_id=ga_id)
        attempts = _parse_int(inputs.get("_report_attempts"), 0)
        if "_previous_reports" in inputs and attempts < 3 and (
                not report or str(report.get("combat_id")) in inputs["_previous_reports"]):
            self.log(jid, "info", "[Raid] Aguardando relatório novo desta viagem.")
            return RunnerResult(success=True, reschedule_seconds=120,
                                reschedule_inputs={**inputs, "_report_attempts": attempts + 1})
        if report and "_previous_reports" in inputs:
            if str(report.get("combat_id")) in inputs["_previous_reports"]:
                self.log(jid, "warn", "[Raid] Relatório de outra viagem. Nenhuma reposição solicitada.")
                report = None
            elif report.get("combat_id") and not inputs.get("_timing_only"):
                try:
                    returning = self._find_returning_plunder_seconds(
                        movements=advisor, source_city_id=source_city_id, target_city_id=target_city_id,
                        sailing_estimate=travel_seconds)
                    outcome = self.hub.raid_training(jid, combat_id=report["combat_id"], returning=returning)
                    if outcome.get("retry") and attempts < 3:
                        return RunnerResult(success=True, reschedule_seconds=120,
                                            reschedule_inputs={**inputs, "_report_attempts": attempts + 1})
                    self.log(jid, "info", f"[Raid] {outcome.get('reason', 'Reposição verificada.')}")
                except Exception as exc:
                    self.log(jid, "warn", f"[Raid] Falha ao verificar reposição: {exc}. Reconsultando o relatório.")
                    return RunnerResult(success=True, reschedule_seconds=300, reschedule_inputs=inputs)
        if report:
            if report.get("army_lost"):
                self.log(jid, "warn",
                         f"[Raid] Derrota no combate {report.get('combat_id')}. "
                         f"Exército perdido. Encerrando.")
                return RunnerResult(success=False)

            loot = report.get("loot") or {}
            total_loot = report.get("total_loot", 0)
            looted_before = _parse_int(inputs.get("_looted_total"), 0)

            # Fallback: parser do combat HTML pode vir sem o bloco de loot.
            # Olha advisor militar — pega o movimento de PLUNDER VOLTANDO desse alvo.
            # No retorno: origin=cidade alvo (pilhada), target=nossa cidade (source).
            if not loot:
                try:
                    movs = advisor.get("movement_details") or []
                    candidates = []
                    for m in movs:
                        mtxt = (m.get("mission_text") or "").lower()
                        mclass = (m.get("mission") or "").lower()
                        is_plunder = ("plunder" in mclass or "saque" in mtxt or
                                      "pilhag" in mtxt or "plunder" in mtxt)
                        if not is_plunder:
                            continue
                        if not m.get("is_returning"):
                            continue
                        # No retorno, origin = alvo pilhado, target = source nossa
                        origin = m.get("origin") or {}
                        target = m.get("target") or {}
                        origin_cid = str(origin.get("id") or origin.get("cityId") or "")
                        target_cid = str(target.get("id") or target.get("cityId") or "")
                        if m.get("is_own") and {origin_cid, target_cid} == {str(target_city_id), str(source_city_id)}:
                            candidates.append(m)
                    if len(candidates) == 1:
                        # Usa o primeiro candidato (deveria ser único pra esse par origem/destino)
                        m = candidates[0]
                        cargo = m.get("cargo") or {}
                        if cargo:
                            loot = dict(cargo)
                            total_loot = sum(int(v or 0) for v in cargo.values())
                            self.log(jid, "info",
                                f"[Raid] Loot do advisor (combat HTML sem loot): {loot}")
                            try:
                                self.hub.save_combat_report(ga_id, {
                                    "combat_id": report.get("combat_id"),
                                    "loot_json": loot,
                                    "total_loot": total_loot,
                                })
                            except Exception:
                                pass
                    else:
                        self.log(jid, "info",
                            f"[Raid] Advisor sem movimento de plunder voltando "
                            f"de {target_city_id} pra {source_city_id}.")
                except Exception as _exc:
                    self.log(jid, "warn", f"[Raid] Falha fallback loot advisor: {_exc}")

            self.log(jid, "info",
                     f"[Raid] Vitória! combatId={report.get('combat_id')} "
                     f"rounds={report.get('rounds')} saque={loot} total={total_loot:,}")

            inputs = {**inputs, "_looted_total": looted_before + int(total_loot or 0)}
            inputs["_last_loot"] = _loot_by_resource(loot)     # N-378: this trip's loot only, shipped on once
            # Se navios cheios → provavelmente mais recursos → re-raid (cheios = os navios que foram)
            sent = _parse_int(inputs.get("_transporters_sent"), 0)
            if not sent:
                snap = self._get_snapshot(jid, ga_id)
                sent = self._get_transporters(snap, source_city_id, client=client, jid=jid)
            per_ship = _parse_int(inputs.get("_merchant_capacity"), 0)
            if per_ship <= 0:
                from services.resource_transport import account_ship_capacity
                per_ship = account_ship_capacity(self._get_snapshot(jid, ga_id).get("base_snapshot"))[0]
            capacity = sent * per_ship
            ships_full = capacity > 0 and int(total_loot or 0) * 10 >= capacity * 9
            inputs["_raid_load"] = {"city": target_city_id, "amount": int(total_loot or 0),
                                    "full": ships_full, "at": time.time()}
            self.log(jid, "info", f"[Raid] Carga {total_loot:,}/{capacity:,}. "
                                  + ("Cheia (≥90%)." if ships_full else "Parcial (<90%). Encerrando após a volta."))
        else:
            if attempts < 3:
                self.log(jid, "info", "[Raid] Aguardando o relatório da batalha.")
                return RunnerResult(success=True, reschedule_seconds=120,
                                    reschedule_inputs={**inputs, "_report_attempts": attempts + 1})
            self.log(jid, "warn", "[Raid] Sem relatório recente. Interrompendo sem enviar outra viagem.")

        if report:
            done = trips_done + 1
            again = multi_trip and not inputs.get("_naval_lost") and ships_full and done < _parse_int(inputs.get("max_trips"), 10)
            pending = {**inputs, "_phase": "wait_movements", "_trips_done": done, "_no_report": 0,
                       **({"_unconfirmed_until": 0} if inputs.get("_late") else {}),
                       "_return_pending": True, "_return_event": "", "_return_eta": 0,
                       "_loading_checks": 0, "_return_combat": report.get("combat_id"),
                       "_finish_target": not again, "_recall_after": bool(
                           inputs.get("_blockade_origin") and sea.occupied(advisor, target_city_id))}
            return self._return_step(jid, ga_id, pending, advisor, first=not inputs.get("_late"), client=client, aid=aid, rules=rules)

        # N-473: without a report nothing leaves until the army is home. A player who went on vacation with it at sea has
        # no battle at all: the queue goes on. The same when two trips in a row tell nothing.
        unread = _parse_int(inputs.get("_no_report")) + 1
        left = self._read_target(jid, ga_id, client, inputs)
        if left:
            self._tell_lost(jid, ga_id, inputs, left)
        elif unread >= UNREAD_TRIPS:
            self._raid_ended(jid, ga_id, inputs, "Roubo sem resultado", f"O jogo não mostrou a batalha em {UNREAD_TRIPS} viagens seguidas.")
        self.log(jid, "info", "[Raid] Esperando a tropa voltar antes do próximo passo.")
        return self._return_step(jid, ga_id, {
            **inputs, "_phase": "wait_movements", "_return_pending": True, "_return_event": "", "_return_eta": 0, "_loading_checks": 0,
            "_no_report": unread, "_finish_target": bool(left) or unread >= UNREAD_TRIPS,
            "_recall_after": bool(inputs.get("_blockade_origin") and sea.occupied(advisor, target_city_id) and left != "target_gone"),
        }, advisor, first=True, client=client, aid=aid, rules=rules)

    def _late_report(self, client, inputs) -> bool:
        """A battle against this city that was not in the list when the army left."""
        known = {str(i) for i in inputs.get("_previous_reports") or []}
        source = int(inputs.get("_source_city_id") or inputs["source_city_id"])
        return any(str(r.get("city_id_target")) == str(inputs["target_city_id"]) and str(r["combat_id"]) not in known
                   for r in client.fetch_combat_reports(source, limit=10))

    def _read_target(self, jid, ga_id, client, inputs):
        """N-422, as spying does (N-404): read the island before every departure, keep the map with it, and tell whether
        the city left it, changed owner or its player is on vacation. "" when it can be raided, or when the island
        could not be read."""
        city, island_id = str(inputs["target_city_id"]), str(inputs["island_id"])
        chosen = inputs.get("raid_target") or {}
        owner = str(inputs.get("target_owner_id") or (chosen.get("owner") if str(chosen.get("city")) == city else "") or "")
        island = {}
        try:
            island = client.fetch_island_by_id(island_id)
            if island:
                self.hub.refresh_island(ga_id, island)
        except Exception as exc:  # noqa: BLE001 - the raid goes on: the game still refuses a city that is gone
            self.log(jid, "warn", f"[Raid] Não foi possível conferir a ilha do alvo ({type(exc).__name__}).")
        return target_left(island, island_id, city, owner)

    def _tell_lost(self, jid, ga_id, inputs, left):
        why = {"target_gone": "A cidade não existe mais na ilha.", "target_owner_changed": "A cidade mudou de dono.",
               "target_vacation": "O jogador está de férias."}[left]
        self.log(jid, "info", f"[Raid] {why} Saque encerrado.")
        if left == "target_vacation":
            self._mark_vacation(jid, ga_id, inputs)
            self._raid_ended(jid, ga_id, inputs, "Alvo de férias", why)

    def _target_lost(self, jid, ga_id, inputs, left):
        self._tell_lost(jid, ga_id, inputs, left)
        return self._leave_target(jid, inputs, fleet=left != "target_gone")

    def _leave_target(self, jid, inputs, *, fleet=True):
        """Nothing more goes to this city: the fleet holding its port comes back, then the queue goes on."""
        if inputs.get("_blockade_origin") and fleet:
            return RunnerResult(success=True, reschedule_seconds=60, reschedule_inputs={**inputs, "_phase": "recall_fleet"})
        return self._next_target(jid, inputs)

    def _mark_vacation(self, jid, ga_id, inputs):
        """The whole player is on vacation: every city of theirs leaves the targets until an island shows them back."""
        owner = str(inputs.get("target_owner_id") or (inputs.get("raid_target") or {}).get("owner") or "")
        who = {"owner_id": owner} if owner else {"game_city_id": str(inputs["target_city_id"])}
        try:
            self.hub.update_city_state(**who, state="vacation", game_account_id=ga_id, reason="Raid: player on vacation")
        except Exception as exc:  # noqa: BLE001 - the raid ends anyway
            self.log(jid, "warn", f"[Raid] Não foi possível marcar as férias no mapa ({type(exc).__name__}).")

    def _raid_ended(self, jid, ga_id, inputs, title, why):
        """One notice when the raid ends before its time without being a failure of the job."""
        name = str((inputs.get("raid_target") or {}).get("name") or inputs.get("target_city_name") or "")
        trips = _parse_int(inputs.get("_trips_done"), 0)
        body = f"{why} Roubo encerrado" + (f" depois de {trips} viage{'m' if trips == 1 else 'ns'}." if trips else ", nenhuma tropa saiu.")
        if inputs.get("raid_queue"):
            body += " A fila segue para o próximo alvo."
        try:
            self.hub.send_notification(event="raid_ended", game_account_id=ga_id, title=f"{title}: {name}" if name else title, body=body)
        except Exception as exc:  # noqa: BLE001 - the log keeps it
            self.log(jid, "warn", f"[Raid] Aviso não enviado ({type(exc).__name__}).")

    def _refused(self, jid, ga_id, inputs, reason):
        """N-428: the game refused the departure. No action points left is a wait; anything else is tried a few times
        and ends the raid with the reason, instead of being repeated every 5 minutes for good."""
        reason = reason.removeprefix("Game error:").strip()
        if "pontos de ação" in reason.casefold():
            self.log(jid, "warn", f"[Raid] {reason}. Nova tentativa em 15 min.")
            return RunnerResult(success=True, reschedule_seconds=NO_ACTION_POINTS_WAIT, reschedule_inputs={**inputs})
        tries = _parse_int(inputs.get("_refused")) + 1
        if tries < REFUSED_TRIES:
            self.log(jid, "warn", f"[Raid] O jogo recusou o envio ({tries}/{REFUSED_TRIES}): {reason}. Nova tentativa em 5 min.")
            return RunnerResult(success=True, reschedule_seconds=ERROR_RESCHEDULE, reschedule_inputs={**inputs, "_refused": tries})
        self.log(jid, "error", f"[Raid] O jogo recusou o envio {tries} vezes: {reason}. Saque encerrado.")
        if not inputs.get("_blockade_origin") and not inputs.get("raid_queue"):
            return RunnerResult(success=False, data={"error": "refused"})
        self._raid_ended(jid, ga_id, inputs, "Roubo recusado pelo jogo", f"{reason}.")
        return self._leave_target(jid, inputs)

    def _target_not_found(self, jid, ga_id, client, inputs):
        """The game does not find the city although the island was not read, or still showed it."""
        left = self._read_target(jid, ga_id, client, inputs)
        if left:
            return self._target_lost(jid, ga_id, inputs, left)
        tries = _parse_int(inputs.get("_not_found")) + 1
        if tries < NOT_FOUND_TRIES:
            self.log(jid, "warn", f"[Raid] O jogo não encontrou a cidade-alvo ({tries}/{NOT_FOUND_TRIES}). Nova tentativa em 5 min.")
            return RunnerResult(success=True, reschedule_seconds=ERROR_RESCHEDULE, reschedule_inputs={**inputs, "_not_found": tries})
        self.log(jid, "warn", "[Raid] O jogo continua sem encontrar a cidade-alvo. Saque encerrado.")
        return self._next_target(jid, inputs)

    def _next_target(self, jid, inputs):
        if not inputs.get("raid_queue"):
            return RunnerResult(success=True)
        if inputs.get("raid_paused"):
            return RunnerResult(success=True, reschedule_seconds=120, reschedule_inputs={
                **inputs, "_phase": "send", "raid_skip": True, "_blockade_origin": ""})
        self.log(jid, "info", "[Raid] Revalidando a próxima cidade da fila.")
        # The Hub owns the confirmed list. Never carry combat or shipment state into another city.
        return RunnerResult(success=True, reschedule_seconds=30, reschedule_inputs={"_advance_raid": True})

    @staticmethod
    def _loading(m):
        text = str(m.get("mission_text") or "").casefold()
        return any(word in text for word in ("carregar", "carregando", "carregamento", "loading"))

    def _return_step(self, jid, ga_id, inputs, advisor, *, first=False, client=None, aid=None, rules=None):
        from .miracle_speed import POSEIDON, ask_hub, before_sea_raid, names_to_activate, note_of, settle, tell_hub
        home = str(inputs.get("_loot_origin") or inputs.get("_source_city_id") or inputs.get("source_city_id"))
        target = str(inputs["target_city_id"])
        event = str(inputs.get("_return_event") or "")
        now = int(time.time())
        details = (advisor or {}).get("movement_details")
        if (not isinstance(details, list) or any(not isinstance(m, dict) or "is_returning" not in m for m in details)
                or not details and (advisor.get("ships_moving") or advisor.get("movements"))):
            self.log(jid, "warn", "[Raid] Leitura incompleta. Aguardando confirmação do retorno.")
            return RunnerResult(success=True, reschedule_seconds=300, reschedule_inputs=inputs)
        try:
            self.hub.update_military_movements(ga_id, {**advisor, "read_by": "advisor", "captured_at": now})
        except Exception as exc:
            self.log(jid, "warn", f"[Raid] Não foi possível atualizar Movimentos ({type(exc).__name__}).")
        matches = []
        for m in details:
            if not m.get("is_returning") or not m.get("is_own") or m.get("mission") != "plunder":
                continue
            if event and str(m.get("event_id")) != event:
                continue
            ends = {str((m.get(k) or {}).get("cityId") or (m.get(k) or {}).get("id")) for k in ("origin", "target")}
            if ends != {home, target}:
                continue
            matches.append(m)
        if len(matches) > 1:
            self.log(jid, "warn", "[Raid] Mais de um saque na mesma rota. Aguardando nova leitura.")
            return RunnerResult(success=True, reschedule_seconds=300, reschedule_inputs=inputs)
        if matches:
            m = matches[0]
            loading = self._loading(m)
            eta = _parse_int(m.get("event_time"))
            if advisor.get("time_now"):
                eta -= _parse_int(advisor["time_now"]) - now
            delay = max(60, eta - now + (30 if loading else RETURN_BUFFER_SECONDS))
            checks = _parse_int(inputs.get("_loading_checks"))
            if (loading and checks < 2 and eta > now + 15 and m.get("event_id")
                    and POSEIDON in ((rules or {}).get("troop_miracles") or [])):
                ready, done = [], []
                self.log(jid, "info", "[Raid] Conferindo Poseidon durante o carregamento.")
                answer = ask_hub(self, jid, "raid_back", _parse_int(inputs.get("_normal_travel")),
                                 ships=_parse_int(inputs.get("_transporters_sent")), sails_at=eta)
                if answer is None or POSEIDON in names_to_activate(answer):
                    before_sea_raid(self, client, self._get_snapshot(jid, ga_id), jid, aid, ga_id,
                                    on_regen=ready.append, return_eta=eta, done=done)
                elif answer.get("state") == "regen":
                    ready.append(now + _parse_int(answer.get("left")))
                elif answer.get("reason"):
                    self.log(jid, "info", f"[Raid] Poseidon: {answer['reason']}.")
                if done:
                    inputs = {**inputs, "_sea_note": {**settle(note_of(answer), done, done), "at": now}}
                elif answer and not (inputs.get("_sea_note") or {}).get("activated"):
                    inputs = {**inputs, "_sea_note": note_of(answer)}
                checks += 1
                if ready and checks == 1 and ready[0] < eta - 15:
                    delay = max(ready[0] - now, eta - now - RETURN_MIRACLE_LEAD)
                else:
                    checks = 2
            loaded_at = _parse_int(inputs.get("_return_eta"))
            if not loading and inputs.get("_loading") and eta > loaded_at > 0 and not inputs.get("_land_route"):
                note = inputs.get("_sea_note") or {}
                tell_hub(self, jid, "raid_back", note, origin_id=target, target_id=home, seconds=eta - loaded_at,
                         ships=_parse_int(inputs.get("_transporters_sent")),
                         normal_seconds=_parse_int(inputs.get("_normal_travel")),
                         activated_ago=now - _parse_int(note.get("at")) if note.get("activated") else 0)
            stage = "Carregando o saque" if loading else "Navegando de volta"
            self.log(jid, "info", f"[Raid] {stage}. Conferir movimentos em {delay}s.")
            return RunnerResult(success=True, reschedule_seconds=delay, reschedule_inputs={
                **inputs, "_return_event": str(m.get("event_id") or ""), "_loading": loading,
                "_return_eta": eta, "_loading_checks": checks})
        if first or _parse_int(inputs.get("_return_eta")) > now or (inputs.get("_loading") and event):
            # The advisor can briefly omit an event while it changes from loading to sailing.
            delay = max(90, _parse_int(inputs.get("_return_eta")) - now + 30)
            return RunnerResult(success=True, reschedule_seconds=delay, reschedule_inputs={
                **inputs, "_loading": False, "_return_event": "",
                "_unconfirmed_until": max(now, _parse_int(inputs.get("_return_eta"))) +
                                      _parse_int(inputs.get("_travel_seconds"))})
        if _parse_int(inputs.get("_unconfirmed_until")) > now and not event:
            # Losing a movement during a transition is not proof of arrival.
            delay = min(1800 if inputs.get("_no_report") else 300, int(inputs["_unconfirmed_until"]) - now + 30)
            return RunnerResult(success=True, reschedule_seconds=delay, reschedule_inputs=inputs)
        done = inputs["_trips_done"]
        if inputs.get("_shipped_trip") != done and inputs.get("_last_loot"):
            snap = self._get_snapshot(jid, ga_id)
            if not snap.get("cities"):
                return RunnerResult(success=True, reschedule_seconds=300, reschedule_inputs=inputs)
            self._transship(jid, ga_id, snap, home, inputs)
        clean = {**inputs, "_sea_note": {}, "_return_pending": False, "_shipped_trip": done,
                 "_return_eta": 0, "_loading": False, "_return_event": "", "_unconfirmed_until": 0, "_late": 0}
        if inputs.get("_finish_target"):
            if inputs.get("_recall_after"):
                return RunnerResult(success=True, reschedule_seconds=60,
                                    reschedule_inputs={**clean, "_phase": "recall_fleet"})
            return self._next_target(jid, clean)
        return RunnerResult(success=True, reschedule_seconds=60, reschedule_inputs={**clean, "_phase": "send"})

    def _phase_wait_movements(self, jid: str, ga_id: str, aid: str, inputs: dict, rules=None) -> RunnerResult:
        if inputs.get("_return_pending") or (inputs.get("_last_loot") and
                inputs.get("_shipped_trip") != inputs.get("_trips_done")):
            try:
                client = self._get_client(jid, ga_id, aid, inputs)
                advisor = client.fetch_military_advisor(int(inputs.get("_loot_origin") or inputs.get("_source_city_id") or inputs["source_city_id"]))
            except Exception as exc:
                self.log(jid, "warn", f"[Raid] Sem confirmação do retorno ({type(exc).__name__}).")
                return RunnerResult(success=True, reschedule_seconds=300, reschedule_inputs=inputs)
            if inputs.get("_no_report"):
                try:
                    late = self._late_report(client, inputs)
                except Exception:  # noqa: BLE001 - it is looked for again on the next reading
                    late = False
                if late:
                    self.log(jid, "info", "[Raid] O relatório desta viagem chegou.")
                    return self._phase_check_battle(jid, ga_id, aid, {**inputs, "_phase": "check_battle", "_late": 1, "_report_attempts": 3}, rules)
            return self._return_step(jid, ga_id, {**inputs, "_return_pending": True}, advisor,
                                     client=client, aid=aid, rules=rules)

        source_city_id = str(inputs.get("_movement_source_city_id") or inputs.get("_source_city_id") or inputs.get("source_city_id") or "").strip()
        target_city_id = str(inputs.get("_movement_target_city_id") or inputs.get("target_city_id") or "").strip()
        movements_resp = self.hub.get_military_movements(ga_id) or {}
        movements = movements_resp.get("movements") or {}
        probe_key = str(inputs.get("_movement_probe_key") or "").strip()
        if probe_key:
            probes = movements.get("probes") or {}
            if isinstance(probes, dict) and isinstance(probes.get(probe_key), dict):
                movements = probes.get(probe_key) or movements

        secs = self._find_returning_plunder_seconds(
            movements=movements,
            source_city_id=source_city_id,
            target_city_id=target_city_id,
        )
        if secs > 60:
            self.log(
                jid,
                "info",
                f"[Raid] Movimentos confirmam saque carregando/voltando. "
                f"Próxima viagem em {secs//60}min {secs%60}s.",
            )
            next_inputs = {**inputs, "_phase": "send"}
            return RunnerResult(
                success=True,
                reschedule_seconds=int(secs + RETURN_BUFFER_SECONDS),
                reschedule_inputs=next_inputs,
            )

        self.log(
            jid,
            "info",
            "[Raid] Movimento de retorno não encontrado ou já encerrado. "
            "Tentando nova viagem em 60s.",
        )
        next_inputs = {**inputs, "_phase": "send"}
        return RunnerResult(success=True, reschedule_seconds=60, reschedule_inputs=next_inputs)

    def _schedule_wait_movements(
        self,
        *,
        jid: str,
        ga_id: str,
        inputs: dict,
        source_city_id: str,
        target_city_id: str,
        trips_done: int,
        delay_seconds: int = 90,
    ) -> RunnerResult:
        try:
            self.hub.spawn_job(
                jid,
                action_code=13,
                inputs={"city_id": source_city_id, "probe_key": jid},
                game_account_id=ga_id,
            )
        except Exception as exc:
            self.log(jid, "warn", f"[Raid] Falha ao spawnar movimentos (13): {exc}")
        next_inputs = {
            **inputs,
            "_phase": "wait_movements",
            "_trips_done": trips_done,
            "_movement_source_city_id": source_city_id,
            "_movement_target_city_id": target_city_id,
            "_movement_probe_key": jid,
        }
        return RunnerResult(success=True, reschedule_seconds=delay_seconds, reschedule_inputs=next_inputs)

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _get_snapshot(self, jid: str, ga_id: str) -> dict:
        try:
            return self.hub.get_snapshot(game_account_id=ga_id) or {}
        except Exception as exc:
            self.log(jid, "warn", f"[Raid] Falha ao obter snapshot: {exc}")
            return {}

    def _get_military_by_city(self, snap: dict) -> list[dict]:
        """Return by_city list from snapshot.military."""
        return (snap.get("military") or {}).get("by_city") or []

    # Name → unit_id map (from UNIT_STATS)
    _UNIT_NAME_TO_ID: dict[str, int] = {}

    @classmethod
    def _build_name_map(cls) -> None:
        if cls._UNIT_NAME_TO_ID:
            return
        try:
            from game_client.unit_stats import UNIT_STATS
            cls._UNIT_NAME_TO_ID = {
                str(v.get("name", "")): k
                for k, v in UNIT_STATS.items()
                if v.get("name")
            }
        except Exception:
            pass

    def _get_available_units(self, jid: str, snap: dict, city_id: str) -> dict[int, int]:
        """Extract available land units from snapshot.military.by_city.

        Handles both name-keyed ('Morteiro': 1) and id-keyed (305: 1) snapshots.
        """
        self._build_name_map()
        for city_mil in self._get_military_by_city(snap):
            if str(city_mil.get("city_id") or "") == str(city_id):
                troops = city_mil.get("troops") or {}
                result = {}
                for k, v in troops.items():
                    qty = int(v or 0)
                    if qty <= 0:
                        continue
                    try:
                        uid = int(k)
                    except (ValueError, TypeError):
                        # Name-based key → look up ID
                        uid = self._UNIT_NAME_TO_ID.get(str(k), 0)
                    if uid > 0:
                        result[uid] = result.get(uid, 0) + qty
                return result
        return {}

    def _get_transporters(self, snap: dict, city_id: str, client=None, jid: str = "") -> int:
        """Count available merchant ships.

        Merchant ships (transportadores) are a GLOBAL resource — not per-city.
        Use base_snapshot.free_transporters for the total available count.
        Live query via updateGlobalData as fallback.
        """
        # Global transporters from base_snapshot (most reliable)
        base = snap.get("base_snapshot") or {}
        free = int(base.get("free_transporters") or 0)
        if free > 0:
            if jid:
                self.log(jid, "info",
                         f"[Raid] Mercantes globais disponíveis: {free} / {base.get('max_transporters',0)}")
            return free

        # Live query fallback — fetch from game header
        if client is not None:
            try:
                # fetch any city page to get updateGlobalData with freeTransporters
                resp = client._request("GET", client._server_url,
                    params={"view": "city", "cityId": int(city_id),
                            "backgroundView": "city", "actionRequest": client._action_request,
                            "ajax": "1"}, timeout=15)
                data = resp.json()
                for entry in data:
                    if isinstance(entry, list) and entry[0] == "updateGlobalData" and isinstance(entry[1], dict):
                        ft = int(entry[1].get("freeTransporters") or 0)
                        if ft > 0:
                            if jid:
                                self.log(jid, "info", f"[Raid] Mercantes live (header): {ft}")
                            return ft
            except Exception as exc:
                if jid:
                    self.log(jid, "warn", f"[Raid] Falha ao buscar mercantes live: {exc}")

        return 0

    def _auto_calculate_units(
        self, jid: str, inputs: dict, available: dict[int, int]
    ) -> dict[int, int]:
        """Auto-calculate troops from spy intel stored in inputs."""
        enemy_units_raw = inputs.get("enemy_units") or {}
        enemy_units = _parse_units(enemy_units_raw)
        wall_level  = _parse_int(inputs.get("wall_level"), 1)

        if not enemy_units:
            # Intel completa/ausência de tropas detectadas:
            # usar um lote mínimo conservador, não todo o disponível.
            # Padrão desejado: 6 morteiros/catapulta/aríete + 50 linha de frente.
            result: dict[int, int] = {}

            # Artilharia (siege) — lote mínimo
            for uid in (305, 306, 307):  # Morteiro, Catapulta, Ariete
                have = available.get(uid, 0)
                if have > 0:
                    result[uid] = min(have, 6)
                    break

            # Linha de frente — OBRIGATÓRIA, com teto conservador de 30
            for uid in (303, 308, 302, 315):
                have = available.get(uid, 0)
                if have > 0:
                    result[uid] = result.get(uid, 0) + min(have, 30)
                    break

            self.log(jid, "warn", f"[Raid] {garrison_text(inputs)}. Usando lote mínimo (siege+frente): {result}{garrison_link(inputs)}")
            return result

        # Se inputs já trouxeram recommended_units (passado pelo callback Telegram
        # via _create_raid_job), usa direto — evita re-calcular e diverge da simulação.
        rec_from_input = inputs.get("recommended_units") or {}
        if rec_from_input:
            result = {int(uid): min(int(qty), available.get(int(uid), 0))
                      for uid, qty in rec_from_input.items() if int(qty) > 0}
            self._log_simulation_rounds(jid, inputs.get("simulation_preview") or {})
            self.log(jid, "info",
                     f"[Raid] Usando recomendação do callback: {result}")
            return {k: v for k, v in result.items() if v > 0}

        # Senão, chama hub pra usar fonte única (battle_land.recommend_attack_force)
        town_hall_level = _parse_int(inputs.get("city_level"), 1)
        atk_up = inputs.get("attacker_upgrades") or {}
        dfn_up = inputs.get("defender_upgrades") or {}
        try:
            r = self.hub.recommend_combat_force(
                enemy_units=enemy_units,
                available_units=available,
                wall_level=wall_level,
                town_hall_level=town_hall_level,
                attacker_upgrades=atk_up,
                defender_upgrades=dfn_up,
            )
            sim = r.get("simulation") or {}
            self._log_simulation_rounds(jid, sim)
            self.log(jid, "info",
                f"[Raid] Recomendação hub: {r.get('recommended')} "
                f"({'vitória' if r.get('can_win') else 'RISCO'}) "
                f"rounds={sim.get('rounds')} sobrevive={sim.get('attacker_survivors_pct')}%")
            result = {int(uid): min(int(qty), available.get(int(uid), 0))
                      for uid, qty in (r.get("recommended") or {}).items() if int(qty) > 0}
            return {k: v for k, v in result.items() if v > 0}
        except Exception as exc:
            self.log(jid, "warn",
                f"[Raid] Falha recommend hub ({exc}). Fallback: siege+frente.")
            # Fallback mínimo — siege + frente
            result: dict = {}
            for uid in (305, 306, 307):
                have = available.get(uid, 0)
                if have > 0:
                    result[uid] = min(have, 20)
                    break
            for uid in (303, 308):
                have = available.get(uid, 0)
                if have > 0:
                    result[uid] = result.get(uid, 0) + min(have, 50)
                    break
            return result

    def _auto_select_source_city(
        self, jid: str, snap: dict, explicit_units: dict, inputs: dict
    ) -> dict | None:
        """Pick best city with troops + merchants for the raid.

        Returns dict with city_id, city_name, units, merchants — or None if nothing viable.
        """
        enemy_units = _parse_units(inputs.get("enemy_units") or {})
        wall_level  = _parse_int(inputs.get("wall_level"), 15)

        from services.combat import recommend_army, pick_minimum_siege

        # city_name lookup from snap.cities
        city_names = {str(c.get("id","")): c.get("name","") for c in (snap.get("cities") or [])}

        by_city = self._get_military_by_city(snap)
        best = None
        best_score = -1

        for city_mil in by_city:
            cid = str(city_mil.get("city_id") or "")
            if not cid:
                continue

            army = self._get_available_units(jid, snap, cid)
            if not army:
                continue

            total_troops = sum(army.values())
            if total_troops <= 0:
                continue

            # Check has minimum siege
            has_siege = any(army.get(uid, 0) >= min_q for uid, min_q in [(305,6),(306,12),(307,18)])

            # Merchant ships from snapshot (live will be fetched separately)
            fleet = city_mil.get("fleet") or {}
            merchants = sum(int(fleet.get(str(uid), 0)) for uid in (201, 202, 204))

            # Score: prefer siege available, then most troops, then merchants
            score = (10000 if has_siege else 0) + total_troops + merchants * 5

            if score > best_score:
                if enemy_units:
                    rec = recommend_army(enemy_units, wall_level=wall_level, available_units=army)
                    if not rec["can_win_with_recommended"] and score < 5000:
                        continue

                best_score = score
                rec_units = explicit_units or (recommend_army(enemy_units, wall_level=wall_level, available_units=army)["recommended"] if enemy_units else army)
                # Clamp to available
                clamped = {k: min(v, army.get(k, 0)) for k, v in rec_units.items() if army.get(k, 0) > 0}
                best = {
                    "city_id":   cid,
                    "city_name": city_names.get(cid, cid),
                    "units":     clamped or army,
                    "merchants": merchants,
                }

        return best

    def _parse_eta_to_seconds(self, eta_str: str) -> int:
        """Convert 'DD.MM.YYYY H:MM:SS' from game to seconds from now."""
        import time as _time
        from datetime import datetime
        try:
            dt = datetime.strptime(eta_str.strip(), "%d.%m.%Y %H:%M:%S")
            now = datetime.now()
            diff = (dt - now).total_seconds()
            return max(0, int(diff))
        except Exception:
            return 0

    def _find_returning_plunder_seconds(
        self,
        *,
        movements: dict,
        source_city_id: str,
        target_city_id: str,
        sailing_estimate: int = 0,
    ) -> int:
        import time as _time

        details = movements.get("movement_details") or []
        if not isinstance(details, list):
            return 0

        now_ts = int(_time.time())
        best = 0
        for md in details:
            if not isinstance(md, dict):
                continue
            mission_text = str(md.get("mission_text") or "").lower()
            mission = str(md.get("mission") or "").lower()
            is_plunder = (
                "plunder" in mission
                or "saque" in mission_text
                or "pilhag" in mission_text
            )
            if not is_plunder or not md.get("is_returning") or not md.get("is_own", True):
                continue

            origin = md.get("origin") or {}
            target = md.get("target") or {}
            origin_cid = str(origin.get("id") or origin.get("cityId") or "")
            target_cid = str(target.get("id") or target.get("cityId") or "")
            pair = {origin_cid, target_cid}
            expected = {str(source_city_id), str(target_city_id)}
            if pair != expected:
                continue

            event_time = md.get("event_time")
            try:
                secs = max(0, int(float(event_time)) - now_ts)
            except Exception:
                secs = 0
            if secs <= 0:
                event_date = str(md.get("event_date") or "").strip()
                secs = self._parse_eta_to_seconds(event_date) if event_date else 0
            if self._loading(md):
                secs += sailing_estimate
            if secs > 0 and (best == 0 or secs < best):
                best = secs
        return best

    def _find_latest_combat_report(
        self, jid: str, client, source_city_id: str, target_city_id: str,
        ga_id: str = "",
    ) -> dict | None:
        """Find most recent combat report against target, fetch detail + detailed rounds, save to hub."""
        try:
            reports = client.fetch_combat_reports(int(source_city_id), limit=10)
        except Exception as exc:
            self.log(jid, "warn", f"[Raid] Falha ao buscar relatórios: {exc}")
            return None

        for r in reports:
            if str(r.get("city_id_target", "")) == str(target_city_id):
                combat_id = r["combat_id"]
                try:
                    detail = client.fetch_combat_report_detail(int(source_city_id), combat_id)
                    if not detail or sea.naval(detail):
                        continue  # a naval victory must never count as a plunder
                    detail["rounds"] = r.get("rounds", 0)
                except Exception as exc:
                    self.log(jid, "warn", f"[Raid] Falha ao buscar detalhe {combat_id}: {exc}")
                    return None  # unknown report type must not count as a land victory

                # Buscar relatório detalhado round por round
                detailed: dict = {}
                try:
                    detailed = client.fetch_combat_detailed_report(int(source_city_id), combat_id)
                    self.log(jid, "info",
                             f"[Raid] Relatório detalhado: {detailed.get('total_rounds',0)} round(s) "
                             f"perdas_atacante={detailed.get('attacker_losses')} "
                             f"perdas_defensor={detailed.get('defender_losses')}")
                except Exception as exc:
                    self.log(jid, "warn", f"[Raid] Falha relatório detalhado: {exc}")

                # Salvar no hub
                if ga_id:
                    try:
                        self.hub.save_combat_report(ga_id, {
                            "combat_id":        combat_id,
                            "combat_type":      "land",
                            "result":           r.get("result", ""),
                            "combat_date":      detail.get("date", ""),
                            "total_rounds":     r.get("rounds", 1),
                            "source_city_id":   source_city_id,
                            "target_city_id":   target_city_id,
                            "target_city_name": r.get("city_name", ""),
                            "target_owner":     r.get("owner_name", ""),
                            "loot_json":        detail.get("loot") or {},
                            "total_loot":       detail.get("total_loot", 0),
                            "attacker_losses":  detailed.get("attacker_losses") or {},
                            "defender_losses":  detailed.get("defender_losses") or {},
                            "summary_html":     detail.get("html", ""),
                            "detailed_html":    detailed.get("combined_html", ""),
                        })
                        self.log(jid, "info", f"[Raid] Relatório de combate {combat_id} salvo no hub.")
                    except Exception as exc:
                        self.log(jid, "warn", f"[Raid] Falha ao salvar relatório no hub: {exc}")

                # Propagar resultado real do relatório pro caller decidir
                # vitória vs derrota — antes só checava no fallback de exceção.
                detail["combat_id"] = combat_id
                detail["result"] = r.get("result", "")
                detail["army_lost"] = (r.get("result") == "defeat")
                return detail
        return None

    def _size_transporters(self, jid: str, ga_id: str, target_city_id: str, units: dict, free: int,
                           looted: int, *, intel=None, capacity=500) -> int:
        """The merchant ships for this trip: what the spied stock still there needs, or what the troops take,
        whichever is more, up to the free ones. Without a spy reading, all the free ones (as before)."""
        if intel is None:
            intel = self._check_remaining_resources(jid, ga_id, target_city_id)
        if not intel or not intel.get("total"):
            return free
        from game_client.actions.barbarians import calculate_transporters

        expected = self._left(intel, looted)
        needed = max(math.ceil(expected / capacity), calculate_transporters(units) if units else 1)
        if needed >= free:
            return free
        self.log(jid, "info", f"[Raid] Mercantes: {needed} da cota de {free} (saque esperado {expected:,}).")
        return needed

    @staticmethod
    def _left(intel: dict, looted: int) -> int:
        """What the raids left of the spied stock. The hub counts every account's raids since the reading (N-417);
        a hub that does not send it: the reading minus what this job took."""
        if isinstance(intel.get("remaining"), dict):
            return sum(int(v or 0) for v in intel["remaining"].values())
        return max(0, int(intel["total"]) - looted)

    def _check_remaining_resources(self, jid: str, ga_id: str, target_city_id: str) -> dict | None:
        """Query hub for latest spy intel and return total resources. None if unavailable."""
        try:
            intel = self.hub.get_latest_spy_intel(
                target_city_id=target_city_id,
                game_account_id=ga_id,
            )
            if not intel:
                return None
            resources = intel.get("resources") or {}
            total = sum(int(v) for v in resources.values() if v)
            return {"total": total, "resources": resources, "remaining": intel.get("remaining"),
                    "resources_at": float(intel.get("resources_at") or 0)}
        except Exception as exc:
            self.log(jid, "warn", f"[Raid] Falha ao verificar recursos restantes: {exc}")
            return None

    def _wait_for_ships(self, jid, ga_id, inputs, source_city_id) -> RunnerResult:
        """No merchant ship free: wait until the first of the character's ships at sea comes back (from the last
        movements reading), then try again. Not an error."""
        now = int(time.time())
        back = []
        try:
            details = ((self.hub.get_military_movements(ga_id) or {}).get("movements") or {}).get("movement_details") or []
        except Exception:  # noqa: BLE001 - without the reading it checks again in a while
            details = []
        for m in details:
            if not isinstance(m, dict) or not m.get("is_own", True):
                continue
            t = _parse_int(m.get("event_time"), 0)
            if t > now and (m.get("is_returning") or m.get("cargo") or "transport" in str(m.get("fleet") or "")):
                back.append(t)
        wait = (min(back) - now + RETURN_BUFFER_SECONDS) if back else NO_SHIPS_RECHECK_SECONDS
        wait = max(5 * 60, min(wait, 6 * 3600))
        self.log(jid, "info", "[Raid] Aguardando mercantes suficientes para a viagem.")
        return RunnerResult(success=True, reschedule_seconds=int(wait),
                            reschedule_inputs={**inputs, "_phase": "send", "_source_city_id": source_city_id})

    def _ship_plan(self, jid, snap, units, requested=0):
        """Quota, protected merchants and troop minimum. Never infer the quota from free ships."""
        from game_client.actions.barbarians import calculate_transporters
        try:
            answer = self.hub.get_raid_share(jid)
            raids = int(answer["raids"])
            if raids < 1 or (raids > 1 and "held_by_others" not in answer):
                raise ValueError("incomplete split")
            total = int(answer.get("total") or (snap.get("base_snapshot") or {}).get("max_transporters") or 0)
            if total <= 0:
                raise ValueError("unknown fleet")
            percent = int(answer.get("distribution_percent", 10 if total >= 20 else 0))
            departure = int(answer.get("departure_percent", 90))
            if not 0 <= percent <= 99 or not 1 <= departure <= 100:
                raise ValueError("invalid fleet policy")
            reserve = max(int(answer.get("reserve") or 0), (total * percent + 99) // 100)
            transporting = max(0, int(answer.get("transporting") or 0))
            other_out = max(0, int(answer.get("other_ships_out") or 0))
            share = min(int(answer.get("share") or total), (total - reserve) // raids)
            protected = reserve + max(0, int(answer.get("held_by_others") or 0))
        except Exception as exc:
            self.log(jid, "warn", f"[Raid] Cota de mercantes indisponível ({type(exc).__name__}). Aguardando.")
            return None
        if requested > 0:
            share = min(share, requested)
        troops = calculate_transporters(units) if units else 1
        if share < troops:
            self.log(jid, "info", f"[Raid] Cota de {share} mercantes insuficiente para as tropas ({troops}).")
            return None
        return ShipPlan(share, protected, troops, total, reserve, transporting, other_out, departure)


    def _city_storage(self, client, snap: dict, city_id: str) -> tuple[dict[str, int], dict[str, int]]:
        """The source city's stock and warehouse limit per resource: live from the game's header when it opens,
        else from the last reading."""
        current: dict[str, int] = {}
        limits: dict[str, int] = {}
        keys = {"resource": "wood", "1": "wine", "2": "marble", "3": "crystal", "4": "sulfur"}
        try:
            resp = client._request("GET", client._server_url, params={
                "view": "city", "cityId": int(city_id), "backgroundView": "city",
                "actionRequest": client._action_request, "ajax": "1"}, timeout=15)
            for entry in resp.json():
                if isinstance(entry, list) and len(entry) > 1 and entry[0] == "updateGlobalData" and isinstance(entry[1], dict):
                    gd = entry[1]
                    if gd.get("actionRequest"):
                        client._action_request = gd["actionRequest"]
                    header = gd.get("headerData") if isinstance(gd.get("headerData"), dict) else {}
                    cur = header.get("currentResources") if isinstance(header.get("currentResources"), dict) else {}
                    mx = header.get("maxResources") if isinstance(header.get("maxResources"), dict) else {}
                    for k, name in keys.items():
                        if k in cur:
                            current[name] = int(float(cur.get(k) or 0))
                        if k in mx:
                            limits[name] = int(float(mx.get(k) or 0))
                    break
        except Exception:  # noqa: BLE001 - the last reading is used instead
            pass
        for city in snap.get("cities") or []:
            if isinstance(city, dict) and str(city.get("id")) == str(city_id):
                cur = city.get("current_resources") if isinstance(city.get("current_resources"), dict) else {}
                mx = city.get("max_resources") if isinstance(city.get("max_resources"), dict) else {}
                for k, name in keys.items():
                    if name not in current and k in cur:
                        current[name] = int(float(cur.get(k) or 0))
                    if name not in limits:
                        limit = int(float(mx.get(k) or 0)) or int(city.get("warehouse_capacity") or 0)
                        if limit:
                            limits[name] = limit
                break
        return current, limits

    def _transship(self, jid, ga_id, snap, source_city_id, inputs) -> dict[str, int]:
        """N-378: what the last trip brought home goes on to the other cities right away, split by the room each one
        has (up to 90% of its warehouse). Big loads go by freighter when one is free; otherwise merchant ships, at
        most the ships kept out of the raids for this, so the raids keep theirs. Returns what was sent on."""
        loot = {k: int(v) for k, v in (inputs.get("_last_loot") or {}).items() if k in RESOURCE_KEYS and int(v or 0) > 0}
        if not loot:
            return {}
        keys = {"wood": "resource", "wine": "1", "marble": "2", "crystal": "3", "sulfur": "4"}
        rooms = []
        for city in snap.get("cities") or []:
            if not isinstance(city, dict) or not city.get("id") or str(city.get("id")) == str(source_city_id):
                continue
            cur = city.get("current_resources") if isinstance(city.get("current_resources"), dict) else {}
            mx = city.get("max_resources") if isinstance(city.get("max_resources"), dict) else {}
            room = {}
            for name, k in keys.items():
                limit = int(float(mx.get(k) or 0)) or int(city.get("warehouse_capacity") or 0)
                room[name] = max(0, int(limit * STORAGE_FULL_SHARE) - int(float(cur.get(k) or 0)))
            rooms.append((str(city.get("id")), str(city.get("name") or city.get("id")), room))
        if not rooms:
            return {}
        routes: dict[str, dict[str, int]] = {}
        for name, amount in loot.items():
            space = sum(r[2][name] for r in rooms)
            if space <= 0:
                continue
            send = min(amount, space)
            for cid, _, room in rooms:
                part = int(send * room[name] / space)
                if part > 0:
                    routes.setdefault(cid, {})[name] = part
        routes = {cid: res for cid, res in routes.items() if sum(res.values()) >= TRANSSHIP_MIN}
        if not routes:
            return {}
        biggest = sorted(routes, key=lambda cid: -sum(routes[cid].values()))[:TRANSSHIP_MAX_ROUTES]
        base = snap.get("base_snapshot") or {}
        free_freighters = int(base.get("free_freighters") or 0)
        try:
            answer = self.hub.get_raid_share(jid) or {}
        except Exception:  # noqa: BLE001
            answer = {}
        reserve = int(answer.get("reserve") or 0)
        names = {cid: name for cid, name, _ in rooms}
        sent: dict[str, int] = {}
        for cid in biggest:
            res = routes[cid]
            total = sum(res.values())
            freighters = free_freighters > 0 and total >= TRANSSHIP_FREIGHTER_MIN
            ships = 0 if freighters else max(1, reserve // len(biggest)) if reserve else 0
            try:
                self.hub.spawn_job(jid, action_code=2, inputs={
                    "from_city": str(source_city_id), "to_city": cid, "to_city_name": names.get(cid, cid),
                    "use_freighters": freighters, "max_ships": ships, "transport_load_percent": "100",
                    "confirm_arrival": True, "confirmation_margin_minutes": 2, "raid_transship": True, **res})
            except Exception as exc:  # noqa: BLE001 - the loot stays home; the warehouse check still guards it
                self.log(jid, "warn", f"[Raid] Baldeação para {names.get(cid, cid)} não criada: {exc}")
                continue
            for k, v in res.items():
                sent[k] = sent.get(k, 0) + v
        if sent:
            how = f"reserva de {reserve} mercantes, cargueiros para rotas a partir de {TRANSSHIP_FREIGHTER_MIN:,}"
            self.log(jid, "info", f"[Raid] Baldeação do saque: {sum(sent.values()):,} para {len(biggest)} cidade(s) ({how}).")
        return sent

    def _storage_gate(self, jid, ga_id, client, snap, source_city_id, target_city_id, transporters, inputs,
                      outgoing=None, full_load=False):
        """N-378: before a trip, does its loot fit in the source city? The loot is expected as the last trip's
        (or the spied stock), up to what the ships carry; what is being shipped on already counts as gone. When a
        resource would pass 90% of the warehouse the trip waits for room, checking every 30 min; after 4 h it goes
        anyway. None = go now."""
        shape = {k: int(v) for k, v in (inputs.get("_last_loot") or {}).items() if k in RESOURCE_KEYS and int(v or 0) > 0}
        if not shape:
            intel = self._check_remaining_resources(jid, ga_id, target_city_id) or {}
            shape = _loot_by_resource(intel.get("remaining") or intel.get("resources") or {})
        if not shape:
            return None
        from services.resource_transport import account_ship_capacity
        cap = transporters * account_ship_capacity(snap.get("base_snapshot"))[0]
        total = sum(shape.values())
        scale = cap / total if total else 0
        if not full_load:
            scale = min(1.0, scale)
        expected = {k: int(v * scale) for k, v in shape.items()}
        current, limits = self._city_storage(client, snap, source_city_id)
        for k, v in (outgoing or {}).items():
            current[k] = max(0, current.get(k, 0) - int(v))
        full = [k for k, v in expected.items()
                if limits.get(k) and current.get(k, 0) + v > limits[k] * STORAGE_FULL_SHARE]
        if not full:
            if inputs.get("_storage_waits"):
                self.log(jid, "info", "[Raid] Armazém com espaço de novo. Seguindo com o saque.")
            return None
        waits = _parse_int(inputs.get("_storage_waits"), 0)
        names = {"wood": "madeira", "wine": "vinho", "marble": "mármore", "crystal": "cristal", "sulfur": "enxofre"}
        detail = ", ".join(f"{names[k]} {current.get(k, 0):,}/{limits[k]:,}" for k in full)
        if waits >= STORAGE_MAX_WAITS:
            self.log(jid, "warn", f"[Raid] Armazém ainda cheio ({detail}) depois de {waits * STORAGE_WAIT_SECONDS // 3600} h; "
                                  "seguindo assim mesmo (o que não couber se perde).")
            return None
        self.log(jid, "info", f"[Raid] Armazém sem espaço para o próximo saque ({detail}). "
                              f"Nova checagem em {STORAGE_WAIT_SECONDS // 60}min.")
        return RunnerResult(success=True, reschedule_seconds=STORAGE_WAIT_SECONDS,
                            reschedule_inputs={**inputs, "_phase": "send", "_storage_waits": waits + 1,
                                               "_source_city_id": source_city_id})

    def _blockade_arrival_secs(self, client, source_city_id, target_city_id) -> int:
        try:
            advisor = client.fetch_military_advisor(int(source_city_id))
            now = int(time.time())
            return max(0, sea.fleet_eta(advisor, source_city_id, target_city_id, now) - now)
        except Exception:
            # Never repeat a successful dispatch when only the subsequent read failed.
            return 0

    def _auto_select_fleet(self, jid: str, snap: dict, city_id: str) -> dict[int, int]:
        """Auto-select all available combat fleet at source city for blockade."""
        self._build_name_map()
        merchant_ids = {201, 202, 204, 220}  # exclude transport/support ships
        for city_mil in self._get_military_by_city(snap):
            if str(city_mil.get("city_id") or "") == str(city_id):
                fleet = city_mil.get("fleet") or {}
                combat = {}
                for k, v in fleet.items():
                    qty = int(v or 0)
                    if qty <= 0:
                        continue
                    try:
                        uid = int(k)
                    except (ValueError, TypeError):
                        uid = self._UNIT_NAME_TO_ID.get(str(k), 0)
                    if uid > 0 and uid not in merchant_ids:
                        combat[uid] = combat.get(uid, 0) + qty
                return combat
        return {}

    def _get_client(self, jid: str, ga_id: str, aid: str = "", inputs: dict | None = None):
        """Get authenticated game client via BaseRunner's login flow."""
        creds = self.resolve_credentials(aid, inputs or {}, game_account_id=ga_id)
        if not creds:
            raise ValueError("Credenciais não encontradas para a conta")
        return self.get_or_login_game_client(jid, aid, ga_id, creds)
