"""Agent API — save combat reports from the raid runner."""
from __future__ import annotations

import logging
from datetime import datetime

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import GameAccount
from apps.piracy.flow import GAME_TZ
from core.auth.backends import AgentTokenAuthentication
from core.auth.permissions import IsAgent

from ..models import CombatReport
from ..services import farm_value

logger = logging.getLogger(__name__)


def _flag(raw) -> bool:
    return str(raw).strip().lower() in ("1", "true", "yes", "on") if not isinstance(raw, bool) else raw


class CombatReportSaveView(APIView):
    """POST /api/agent/combat/reports/

    Upserts a combat report from the raid runner.
    Payload fields (all optional except combat_id and game_account_id):
        game_account_id, combat_id, combat_type, result, combat_date,
        total_rounds, source_city_id, source_city_name, target_city_id,
        target_city_name, target_owner, target_owner_id,
        loot_json, attacker_losses, defender_losses,
        summary_html, detailed_html
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def post(self, request):
        data = request.data
        game_account_id = str(data.get("game_account_id") or "").strip()
        combat_id_raw   = data.get("combat_id")

        if not combat_id_raw:
            return Response({"error": "combat_id required."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            combat_id = int(combat_id_raw)
        except (TypeError, ValueError):
            return Response({"error": "combat_id must be integer."}, status=status.HTTP_400_BAD_REQUEST)

        ga = None
        if game_account_id:
            try:
                ga = GameAccount.objects.get(pk=game_account_id)
            except GameAccount.DoesNotExist:
                pass

        # Parse combat_date: the reports carry the game's clock (N-418)
        combat_date = None
        date_raw = str(data.get("combat_date") or "").strip()
        if date_raw:
            for fmt in ("%d.%m.%Y %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
                try:
                    combat_date = datetime.strptime(date_raw, fmt).replace(tzinfo=GAME_TZ)
                    break
                except ValueError:
                    continue

        # Partial update: só sobrescreve campos que vêm no payload.
        # Permite chamada secundária pra atualizar só loot quando o parser primário falha.
        existing = CombatReport.objects.filter(combat_id=combat_id).first()

        def _get(key, default, transform=lambda x: x):
            raw = data.get(key)
            if raw is None or raw == "":
                return getattr(existing, key, default) if existing else default
            return transform(raw)

        loot_json_in = data.get("loot_json")
        loot_json = loot_json_in if isinstance(loot_json_in, dict) and loot_json_in else (
            existing.loot_json if existing else {}
        )
        total_loot_in = data.get("total_loot")
        total_loot = int(total_loot_in) if total_loot_in not in (None, "", 0) else (
            existing.total_loot if existing else sum(int(v or 0) for v in (loot_json or {}).values())
        )

        defaults = {
            "game_account":     ga if ga else (existing.game_account if existing else None),
            "combat_type":      _get("combat_type", "land", lambda x: str(x).strip()),
            "result":           _get("result", "", lambda x: str(x).strip()),
            "combat_date":      combat_date if combat_date else (existing.combat_date if existing else None),
            "total_rounds":     _get("total_rounds", 1, lambda x: int(x)),
            "source_city_id":   _get("source_city_id", "", lambda x: str(x).strip()),
            "source_city_name": _get("source_city_name", "", lambda x: str(x).strip()),
            "target_city_id":   _get("target_city_id", "", lambda x: str(x).strip()),
            "target_city_name": _get("target_city_name", "", lambda x: str(x).strip()),
            "target_owner":     _get("target_owner", "", lambda x: str(x).strip()),
            "target_owner_id":  _get("target_owner_id", "", lambda x: str(x).strip()),
            "loot_json":        loot_json,
            "total_loot":      total_loot,
            "attacker_losses": data.get("attacker_losses") or (existing.attacker_losses if existing else {}),
            "defender_losses": data.get("defender_losses") or (existing.defender_losses if existing else {}),
            "summary_html":    str(data.get("summary_html") or (existing.summary_html if existing else "")),
            "detailed_html":   str(data.get("detailed_html") or (existing.detailed_html if existing else "")),
        }
        # N-109: the agent may deliver only the rounds it had not sent yet
        if existing and data.get("detailed_html") and _flag(data.get("append_rounds")):
            from ..services.intake import merge_rounds

            defaults["detailed_html"] = merge_rounds(existing.detailed_html, str(data.get("detailed_html")))

        obj, created = CombatReport.objects.update_or_create(
            combat_id=combat_id,
            defaults=defaults,
        )

        logger.info(
            "CombatReport %s %s (combat_id=%s result=%s loot=%s)",
            "criado" if created else "atualizado",
            obj.pk, combat_id, obj.result, total_loot,
        )

        # N-109: read the pages and tell what is new (the newest round, or the outcome), once
        from ..services.intake import take_in

        finished = data.get("finished")
        announced = take_in(obj, silent=_flag(data.get("silent")), finished=None if finished is None else _flag(finished))
        if obj.finished and obj.game_account_id and obj.target_city_id:
            from time import time_ns
            from django.core.cache import cache
            from django.db import transaction
            from apps.worldintel.views import _targets_version_key
            key = _targets_version_key(obj.game_account.account.organization)
            transaction.on_commit(lambda: cache.set(key, time_ns(), 86400))

        return Response(
            {"ok": True, "combat_report_id": str(obj.pk), "created": created, "finished": obj.finished,
             "rounds": obj.total_rounds, "announced": announced},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class CombatRecommendView(APIView):
    """POST /api/agent/combat/recommend/

    Fonte única de simulação de combate. Usa apps.espionage.services.battle_land
    (mesmo simulador do alerta Telegram).

    Payload:
        enemy_units:        {"303": 162, ...} ou {303: 162, ...}
        available_units:    {"303": 100, ...} (tropas disponíveis no atacante)
        wall_level:         int (default 15)
        town_hall_level:    int (default 1) — define field slots
        attacker_upgrades:  {unit_id: {offensive: N, defensive: N}}
        defender_upgrades:  {unit_id: {offensive: N, defensive: N}}
        max_loss_pct:       float (default 30.0)
        reserve_pct:        float (default 50.0) — % extra além do mínimo (linha+reserva)

    Resposta:
        {
            "can_win": bool,
            "recommended": {unit_id: qty},
            "simulation": {winner, rounds, attacker_survivors_pct, ...}
        }
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def post(self, request):
        from apps.espionage.services.battle_land import recommend_attack_force

        def _coerce_units(raw) -> dict:
            return {int(k): int(v) for k, v in (raw or {}).items() if int(v or 0) > 0}

        def _coerce_upgrades(raw) -> dict:
            out = {}
            for k, v in (raw or {}).items():
                if isinstance(v, dict):
                    out[int(k)] = {
                        "offensive": int(v.get("offensive", 0) or 0),
                        "defensive": int(v.get("defensive", 0) or 0),
                    }
            return out

        try:
            enemy_units = _coerce_units(request.data.get("enemy_units"))
            available = _coerce_units(request.data.get("available_units"))
        except (TypeError, ValueError) as exc:
            return Response({"error": f"invalid units: {exc}"}, status=status.HTTP_400_BAD_REQUEST)

        wall_level       = int(request.data.get("wall_level") or 15)
        town_hall_level  = int(request.data.get("town_hall_level") or 1)
        attacker_upgrades = _coerce_upgrades(request.data.get("attacker_upgrades"))
        defender_upgrades = _coerce_upgrades(request.data.get("defender_upgrades"))
        max_loss_pct     = float(request.data.get("max_loss_pct") or 30.0)
        reserve_pct      = float(request.data.get("reserve_pct") or 25.0)

        rec = recommend_attack_force(
            available_units=available,
            defender_units=enemy_units,
            attacker_upgrades=attacker_upgrades,
            defender_upgrades=defender_upgrades,
            town_hall_level=town_hall_level,
            wall_level=wall_level,
            max_loss_pct=max_loss_pct,
        )

        # Aplica reserva: envia linha+reserva (default 50% extra) clampado ao disponível
        recommended_raw = rec.get("recommended") or {}
        if reserve_pct > 0 and recommended_raw:
            multiplier = 1.0 + (reserve_pct / 100.0)
            recommended = {}
            for uid, qty in recommended_raw.items():
                have = available.get(uid, 0)
                recommended[uid] = min(have, int(qty * multiplier))
            rec["recommended"] = recommended

        # Piso rígido para saque terrestre: se houver linha/siege disponível,
        # nunca recomendar menos que 30 frente + 6 cerco.
        recommended_final = dict(rec.get("recommended") or {})
        if available:
            current_front = sum(int(recommended_final.get(uid, 0) or 0) for uid in (303, 308, 302, 315))
            current_siege = sum(int(recommended_final.get(uid, 0) or 0) for uid in (305, 306, 307))
            if current_front < 30:
                for uid in (303, 308, 302, 315):
                    have = int(available.get(uid, 0) or 0)
                    if have > 0:
                        extra_needed = 30 - current_front
                        recommended_final[uid] = min(have, int(recommended_final.get(uid, 0) or 0) + extra_needed)
                        current_front = sum(int(recommended_final.get(x, 0) or 0) for x in (303, 308, 302, 315))
                        break
            if current_siege < 6:
                for uid in (305, 306, 307):
                    have = int(available.get(uid, 0) or 0)
                    if have > 0:
                        extra_needed = 6 - current_siege
                        recommended_final[uid] = min(have, int(recommended_final.get(uid, 0) or 0) + extra_needed)
                        current_siege = sum(int(recommended_final.get(x, 0) or 0) for x in (305, 306, 307))
                        break
        rec["recommended"] = {uid: qty for uid, qty in recommended_final.items() if int(qty or 0) > 0}

        # Sanitiza pra JSON (keys int → str)
        sim = rec.get("simulation") or {}
        return Response({
            "can_win":     bool(rec.get("can_win")),
            "recommended": {str(k): v for k, v in (rec.get("recommended") or {}).items()},
            "simulation": {
                "winner":               sim.get("winner"),
                "rounds":               sim.get("rounds"),
                "field_level":          sim.get("field_level"),
                "attacker_survivors_pct": sim.get("attacker_survivors_pct"),
                "defender_survivors_pct": sim.get("defender_survivors_pct"),
                "attacker_losses":      {str(k): v for k, v in (sim.get("attacker_losses") or {}).items()},
                "defender_losses":      {str(k): v for k, v in (sim.get("defender_losses") or {}).items()},
                "details":              sim.get("details") or {},
            },
            "note": rec.get("note", ""),
        })


def _loot_gold(data: dict, values: dict) -> float:
    """What the village holds for one cycle, in gold (N-194): each resource by its value, plus the gold. Agents before
    0.1.168 send only the total (resources and gold together): it is read as resources at the average value."""
    if data.get("loot_by_resource"):
        return farm_value.loot_value(data.get("loot_by_resource"), float(data.get("loot_gold") or 0), values)
    return farm_value.loot_value(None, 0, values, total=float(data.get("loot") or 0))


class BarbarianPlanView(APIView):
    """POST /api/agent/combat/barbarians/plan/ (N-182) — the best army against a barbarian village, from the simulator.

    Body: game_account_id, level, wall_level, defenders ([[name, count]] as the village screen shows them, or
    {id: count}), available ({unit id: count} of the town). The account's upgrades come from its snapshot.
    Answer: can_win, army, prediction (rounds, morale at the end, losses, wall), training (what more of a unit
    would gain), unknown (defender names the simulator does not know yet), calibration (the adjustment in use).
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def post(self, request):
        from apps.combat.services import barbarian_learning, barbarian_planner

        data = request.data or {}
        ga = None
        try:
            ga = GameAccount._base_manager.filter(pk=str(data.get("game_account_id") or "")).first() if data.get("game_account_id") else None
        except Exception:  # noqa: BLE001 - a bad id fights without upgrades
            ga = None
        upgrades = {}
        if ga is not None:
            try:
                upgrades = {int(u): v for u, v in ((ga.snapshot.base_snapshot or {}).get("unit_improvements") or {}).items()
                            if str(u).isdigit() and isinstance(v, dict)}
            except Exception:  # noqa: BLE001 - an account without snapshot fights without upgrades
                upgrades = {}
        raw = data.get("defenders") or []
        if isinstance(raw, dict):
            defenders, unknown = {int(k): int(v) for k, v in raw.items()}, []
        else:
            defenders, unknown = barbarian_planner.defenders_from_names(raw)
        level = int(data.get("level") or 0)
        available = {int(k): int(v) for k, v in (data.get("available") or {}).items() if str(k).isdigit()}
        values = farm_value.resource_values(ga)
        try:
            per_round = barbarian_planner.round_value(_loot_gold(data, values), float(data.get("cycle_minutes") or 0))
            result = barbarian_planner.plan(available, defenders, wall_level=int(data.get("wall_level") or 0),
                                            field_level=barbarian_planner.field_for_level(level), upgrades=upgrades,
                                            per_round=per_round, train_seconds=data.get("train_seconds") or {},
                                            cycle_minutes=float(data.get("cycle_minutes") or 0),
                                            population=data.get("population") or {},
                                            unit_citizens_read=data.get("unit_citizens") or {},
                                            resource_values=values,
                                            journey=data.get("journey") or {}, weights=data.get("weights") or {},
                                            max_weight=data.get("max_weight"), min_units=int(data.get("min_units") or 0))
        except Exception as exc:  # noqa: BLE001 - the job falls back to waiting
            logger.warning("Barbarian plan failed", exc_info=True)
            return Response({"can_win": False, "army": {}, "note": f"simulador falhou: {exc}"}, status=status.HTTP_200_OK)
        result["army"] = {str(k): v for k, v in (result.get("army") or {}).items()}
        result["unknown"] = unknown
        # what training each unit again costs, for the job's farm book
        from core.catalogs import TRAINING_UNITS

        result["prices"] = {str(u["id"]): barbarian_planner.unit_price(u["id"]) for u in TRAINING_UNITS.get("troops", [])}
        result["citizen_value"] = barbarian_planner._FARM.get("citizen_value")
        result["resource_values"] = values
        # N-194: what each unit takes to train, for the job to see whether the loot pays its losses resource by resource
        result["unit_resources"] = {str(u["id"]): farm_value.unit_resources(u["id"]) for u in TRAINING_UNITS.get("troops", [])}
        result["defenders"] = {str(k): v for k, v in defenders.items()}
        calibration = barbarian_learning.active()
        result["calibration"] = {k: calibration.get(k) for k in ("attacker_pct", "defender_pct", "samples")}
        return Response(result)


class TroopReservationsView(APIView):
    """GET /api/agent/troops/reserved/?game_account_id=X[&exclude_job_id=Y] (N-194) — the troops no job may use or
    move, per city ({city_id: {unit_id: count}}: the assault team, kept by the Roubar Bárbaros jobs of the account),
    and the islands each other barbarian job already farms (so "todas as ilhas" skips them)."""

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def get(self, request):
        from apps.combat.services.reservations import account_reservations

        ga_id = str(request.query_params.get("game_account_id") or "")
        if not ga_id:
            return Response({"reserved": {}, "islands": {}})
        return Response(account_reservations(ga_id, exclude_job_id=str(request.query_params.get("exclude_job_id") or "")))


class BarbarianReinforceView(APIView):
    """POST /api/agent/combat/barbarians/reinforce/ (N-182) — a battle against a barbarian village under way: is it
    worth sending more, and what?

    Body: game_account_id, level, wall_level, round_html (the capture of the last round fought), available ({unit id:
    count} still in the town). Answer: send ({unit id: count}, empty when nothing helps), with / without (what the
    simulator expects either way), state (where the battle stands, read from the capture).
    """

    authentication_classes = [AgentTokenAuthentication]
    permission_classes = [IsAgent]

    def post(self, request):
        from apps.combat.services import barbarian_planner

        data = request.data or {}
        upgrades = {}
        ga = None
        try:
            ga = GameAccount._base_manager.filter(pk=str(data.get("game_account_id"))).first() if data.get("game_account_id") else None
            if ga is not None:
                upgrades = {int(u): v for u, v in ((ga.snapshot.base_snapshot or {}).get("unit_improvements") or {}).items()
                            if str(u).isdigit() and isinstance(v, dict)}
        except Exception:  # noqa: BLE001 - a bad id fights without upgrades
            upgrades = {}
        state = barbarian_planner.battle_state(str(data.get("round_html") or ""))
        if not state:
            return Response({"send": {}, "note": "Não consegui ler a rodada."})
        available = {int(k): int(v) for k, v in (data.get("available") or {}).items() if str(k).isdigit()}
        try:
            en_route = {int(k): int(v) for k, v in (data.get("en_route") or {}).items() if str(k).isdigit()}
            values = farm_value.resource_values(ga)
            per_round = barbarian_planner.round_value(_loot_gold(data, values), float(data.get("cycle_minutes") or 0))
            result = barbarian_planner.reinforce(state, available, wall_level=int(data.get("wall_level") or 0),
                                                 field_level=(state.get("field_level")
                                                              or barbarian_planner.field_for_level(int(data.get("level") or 0))),
                                                 upgrades=upgrades, en_route=en_route, per_round=per_round,
                                                 train_seconds=data.get("train_seconds") or {},
                                                 cycle_minutes=float(data.get("cycle_minutes") or 0),
                                                 population=data.get("population") or {},
                                                 unit_citizens_read=data.get("unit_citizens") or {},
                                                 resource_values=values)
        except Exception as exc:  # noqa: BLE001 - without an answer nothing is sent
            logger.warning("Barbarian reinforcement failed", exc_info=True)
            return Response({"send": {}, "note": f"simulador falhou: {exc}"})
        result["send"] = {str(k): v for k, v in (result.get("send") or {}).items()}
        result["state"] = {**{k: state[k] for k in ("round", "wall_standing", "wall_level", "morale")},
                           "attacker": {str(k): v for k, v in state["attacker"].items()},
                           "defender": {str(k): v for k, v in state["defender"].items()}}
        return Response(result)
